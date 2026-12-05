#!/usr/bin/env python3
"""Pull every open job from a company's own careers site, for /list.

Finds the careers page, recognises the job system behind it (Workday, SAP
SuccessFactors, Personio, Greenhouse, Lever, SmartRecruiters, Ashby,
schema.org JobPosting JSON-LD, or a custom site), reads the postings, applies
the caller's location filter and the seen/tracker dedup, and writes each
posting's cleaned text to a temp directory for scoring. No LLM, no API keys.

Properties, pinned by tests/test_ats_feed.py:

  * GET only, through fetch_page.follow(): robots.txt is enforced on every hop
    and only public hosts are reached. The single exception is Workday's job
    search, which only answers POST: its host, path and body are fixed here and
    carry nothing but a page offset.
  * A robots.txt refusal is final: the refused URL is never retried in the
    browser. The browser holds page and XHR requests to the same gate.
  * Posting text passes posting_guard.guard() before it is cached or written.
    Raw text is never stored, and stdout never carries a posting body.
  * Writes only job_scraper/list_cache/ and an --out-dir inside the temp
    directory. job_scraper/seen_jobs.json is written by scrape_state.py store
    and rank_state.py apply, never here.

Usage:
  python3 tools/ats_feed.py detect <url> [--refresh]
  python3 tools/ats_feed.py jobs <url> [<url> ...] --json [--near PLACE ...]
      [--broad REGION ...] [--remote] [--limit N] [--refresh] [--company NAME]
      [--out-dir DIR]
  python3 tools/ats_feed.py report --out-dir DIR [--all]

--near are the places the candidate can work in; a job whose location names
none of them is dropped. --broad are wider regions that contain them: a job
located only "<region>" is kept. --remote keeps remote jobs not tied to some
other region. With no --near nothing is dropped.

The browser fallback for custom sites needs Playwright (optional):
  pip install playwright && playwright install chromium

Exit 0 on success; 1 when no company could be read, or on a state error;
2 on a usage error.
"""

import argparse
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unicodedata
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import date, datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fetch_page import (  # noqa: E402
    TIMEOUT_SECONDS, Refused, _inside_repo, _inside_temp, build_curl_argv, follow,
)
from job_key import make_key  # noqa: E402
from page_decode import decode_page  # noqa: E402
from posting_guard import clean_text, guard  # noqa: E402
from rank_state import (  # noqa: E402
    STATE, TRACKER, URGENT_DAYS, _force_utf8_output, band, load_state, norm, parse_iso, tracker_pairs,
)
from robots_check import BROWSER, gate, route  # noqa: E402
from scrape_state import find_seen, index_seen, select  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
CACHE_DIR = ROOT / "job_scraper" / "list_cache"
CACHE_DAYS = 7
CACHE_VERSION = 1
DEFAULT_LIMIT = 30
MAX_NEW_BODIES = 200      # per-posting fetches in one run; the cache carries the rest forward
RUN_SECONDS = 420         # start no new work after this, so a run ends inside a 600 s tool timeout
MAX_FEED_PAGES = 150      # pages of a paginated feed
MAX_DISCOVERY_PAGES = 12
MAX_CRAWL_PAGES = 10
MAX_BROWSER_STEPS = 10
HOST_DELAY = 0.5
TITLE_MAX = 200
BODY_MAX = 60_000

# What the user sees, over 04-job-evaluation.md's bands (rank_state.band owns the numbers).
LABELS = {"Strong Fit": "Excellent", "Good Fit": "Good", "Moderate Fit": "OK",
          "Weak Fit": "Not good", "Poor Fit": "Very bad"}
SHOW_FLOOR = 60

BROWSER_HINT = ("a browser is needed to read this page; install Playwright with "
                "`pip install playwright` and `playwright install chromium`")

WORKDAY_HOST = re.compile(r"[a-z0-9-]+\.wd\d+\.myworkdayjobs\.com", re.I)
SLUG = re.compile(r"[\w-]+")
SECOND_LEVEL = {"ac", "co", "com", "edu", "gov", "net", "ne", "or", "org"}

# Each pattern is matched right after "//", so a look-alike host prefix cannot pass.
ATS_PATTERNS = tuple((ats, re.compile("//" + pattern, re.I)) for ats, pattern in (
    ("workday", r"(?P<host>(?P<tenant>[a-z0-9-]+)\.wd\d+\.myworkdayjobs\.com)/"
                r"(?:wday/cxs/[\w-]+/(?P<csite>[\w-]+)|(?:[a-z]{2}-[a-z]{2}/)?(?P<site>[\w-]+))"),
    ("greenhouse", r"boards-api\.greenhouse\.io/v1/boards/(?P<token>[\w-]+)"),
    ("greenhouse", r"(?:job-)?boards(?:\.eu)?\.greenhouse\.io/embed/job_(?:board|app)(?:/js)?"
                   r"\?(?:[^\"'<>\s]*&)?for=(?P<token>[\w-]+)"),
    ("greenhouse", r"(?:job-)?boards(?:\.eu)?\.greenhouse\.io/(?!embed\b)(?P<token>[\w-]+)"),
    ("lever", r"(?:jobs|api)(?P<eu>\.eu)?\.lever\.co/(?:v0/postings/)?(?P<token>[\w-]+)"),
    ("ashby", r"(?:jobs\.ashbyhq\.com|api\.ashbyhq\.com/posting-api/job-board)/(?P<token>[\w.%-]+)"),
    ("smartrecruiters", r"(?:(?:jobs|careers)\.smartrecruiters\.com|api\.smartrecruiters\.com/v1/companies)/"
                        r"(?P<token>[\w-]+)"),
    ("personio", r"(?P<token>[a-z0-9-]+)\.jobs\.personio\.(?P<tld>de|com)(?![\w.-])"),
))
NOT_TOKENS = {"embed", "v0", "v1", "js", "api", "static", "assets", "wday", "www", "oneclick-ui"}
# Assets only a SuccessFactors career site loads; a mere link to the vendor is not enough.
SUCCESSFACTORS_SITE = re.compile(r"rmkcdn\.successfactors\.(?:com|eu)|jobs2web", re.I)

CAREER = re.compile(
    r"career|karriere|\bjobs?\b|stellen|vacanc|vacatur|join[-_ ]?(?:us|the)|work[-_ ](?:with|for|at)\b|"
    r"open[-_ ](?:positions?|roles?)|opportunit|recruit|emploi|carri[eè]re|lavora|empleo|kariera|hiring", re.I)
COMMON_PATHS = ("/careers", "/jobs", "/karriere", "/career", "/company/careers", "/en/careers", "/de/karriere")
CAREER_HOSTS = {"careers", "career", "jobs", "karriere"}
SKIP_SITES = {"linkedin.com", "xing.com", "facebook.com", "instagram.com", "twitter.com", "x.com",
              "youtube.com", "tiktok.com", "indeed.com", "glassdoor.com", "kununu.com", "stepstone.de",
              "google.com", "apple.com", "wikipedia.org"}
JOB_SEGMENT = re.compile(
    r"jobs?|positions?|vacanc(?:y|ies)|openings?|stellen(?:angebote?|anzeigen?)?|careers?|karriere|"
    r"offres?|offers?|opportunit(?:y|ies)|vacatures?|job-?(?:detail|description|posting)s?", re.I)
JOB_QUERY = re.compile(r"(?:^|&)(?:job_?id|gh_jid|req_?id|jobreqid|vacancy_?id)=\w+", re.I)
PAGE_QUERY = re.compile(r"(?:^|&)(?:page|pg|p|offset|start|startrow|from)=\d+", re.I)
SITEMAP_JOB = re.compile(r"/jobs?/(?:[^?#]*/)?[^?#]*\d{5,}")
APPLY = re.compile(r"apply|bewerb|postuler|candidat|solliciteer|aplik|inscri|ans[øö]g|ans[öo]k", re.I)
MICRODATA = re.compile(r"<[a-z]+\b[^>]*itemtype=[\"']https?://schema\.org/JobPosting[\"']", re.I)
# A "Location:" label followed by its value, as SAP SuccessFactors job layouts print it.
LABELLED_PLACE = (r'class=["\']joblayouttoken-label["\'][^>]*>[^<]*(?:location|arbeitsort|standort|lieu|'
                  r'ubicaci|sede|locatie|lokalizacja|city)[^<]*</span>\s*<span\b[^>]*>(.*?)</span>')
DUTIES = re.compile(
    r"responsibilit|requirements|qualifications|your (?:profile|tasks|role)|what you|aufgaben|"
    r"dein profil|ihr profil|anforderungen|qualifikation|missions|profil recherch|requisiti|requisitos", re.I)
MORE = re.compile(r"^\s*(?:load more|show more|view more|more jobs|mehr laden|mehr anzeigen|weitere|next|"
                  r"nächste|›|»)", re.I)
APPDATA = "window.__appData = "


class FeedError(Exception):
    """A company or posting could not be read."""


class Blocked(FeedError):
    """robots.txt (or the public-host check) refused a URL."""


# --- text helpers --------------------------------------------------------

def clean_line(value, cap: int = TITLE_MAX) -> str:
    """A one-line field from a third party: invisibles removed, folded, capped."""
    return " ".join(clean_text(str(value or ""))[0].split())[:cap]


def iso_date(value) -> str | None:
    """YYYY-MM-DD from an ISO date/date-time or epoch milliseconds, else None."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(value / 1000, timezone.utc).date().isoformat()
        except (OverflowError, OSError, ValueError):
            return None
    parsed = parse_iso(str(value or "").strip()[:10])
    return parsed.isoformat() if parsed else None


def fold(text) -> str:
    """Casefolded, accent-free words padded with spaces, for whole-word matching."""
    decomposed = unicodedata.normalize("NFKD", str(text or "").casefold())
    plain = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " " + " ".join(re.findall(r"\w+", plain)) + " "


def posting_url(url) -> str | None:
    """An absolute http(s) URL without its fragment, safe to put in a table, or None."""
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url.strip())
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return None
    except ValueError:
        return None
    return quote(urlunsplit(parts._replace(fragment="")), safe=":/?&=%+,;@!$'()*-._~")


def registrable(host: str) -> str:
    """The last two labels of a host, three under a country second level (example.co.uk)."""
    labels = (host or "").lower().rstrip(".").split(".")
    size = 3 if len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in SECOND_LEVEL else 2
    return ".".join(labels[-size:])


def make_job(title, url, *, location="", posted=None, deadline=None, html_body=None, text_body=None,
             ref=None, remote=False, org=None, provisional=False) -> dict:
    """The one job shape every reader returns. `provisional` marks a title guessed
    from a link: such a job is not stored until its own page has been read."""
    job = {"title": clean_line(title), "url": url, "location": clean_line(location, 300),
           "posted_date": iso_date(posted), "deadline": iso_date(deadline), "remote": bool(remote),
           "ref": ref, "org": clean_line(org, 80) or None, "provisional": provisional}
    if html_body:
        job["raw"] = ("html", html_body)
    elif text_body:
        job["raw"] = ("text", text_body)
    return job


def join_places(*values) -> str:
    seen = []
    for value in values:
        for item in value if isinstance(value, list) else [value]:
            if isinstance(item, str) and item.strip() and item.strip() not in seen:
                seen.append(item.strip())
    return "; ".join(seen)


def gate_body(job: dict, today: date) -> None:
    """Run the integrity gate on a freshly read body; only its cleaned text is kept."""
    raw = job.pop("raw", None)
    if raw is None:
        return
    cleaned, findings = guard(raw[1], raw[0])
    job["guard"] = findings["verdict"]
    if not cleaned:
        job.pop("body", None)
        return
    job["body"] = cleaned[:BODY_MAX]
    job["body_hash"] = hashlib.sha256(job["body"].encode("utf-8")).hexdigest()[:16]
    job["body_date"] = today.isoformat()


# --- network -------------------------------------------------------------

class Web:
    """Gated requests, with one robots.txt read per origin and a pause per host."""

    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.robots: dict = {}
        self._last: dict = {}

    def check(self, url):
        return gate(url, self.robots)

    def _pause(self, url):
        host = urlsplit(url).netloc
        wait = self._last.get(host, 0) + HOST_DELAY - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._last[host] = time.monotonic()

    def get(self, url: str) -> tuple[str, bytes]:
        """(final URL, body) of a page answering 200."""
        for attempt in (1, 2):
            self._pause(url)
            fd, name = tempfile.mkstemp(dir=self.tmp, prefix=".get.")
            os.close(fd)
            out = Path(name)
            try:
                code, final = follow(url, out, check=self.check)
                body = out.read_bytes()
            except Refused as exc:
                raise Blocked(f"robots.txt: {exc} ({url})") from exc
            except Exception as exc:  # curl, DNS, timeout, oversize: one failed URL
                detail = f": {exc}" if type(exc) is RuntimeError else ""
                raise FeedError(f"{type(exc).__name__}{detail} ({url})") from exc
            finally:
                out.unlink(missing_ok=True)
            if code == 429 and attempt == 1:
                time.sleep(5)
                continue
            if code != 200:
                raise FeedError(f"HTTP {code} ({url})")
            return final, body

    def page(self, url: str) -> tuple[str, str]:
        final, body = self.get(url)
        return final, decode_page(body)

    def json(self, url: str):
        try:
            return json.loads(self.get(url)[1].decode("utf-8-sig", errors="replace"))
        except json.JSONDecodeError as exc:
            raise FeedError(f"not JSON ({url})") from exc

    def workday_search(self, host: str, tenant: str, site: str, offset: int) -> dict:
        """Workday's public job search, which answers only POST. Nothing in the
        request comes from the caller but a checked board address and an offset."""
        if not (WORKDAY_HOST.fullmatch(host) and SLUG.fullmatch(tenant) and SLUG.fullmatch(site)):
            raise FeedError("not a Workday board address")
        url = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
        rc, message = self.check(url)
        if rc:
            raise Blocked(f"robots.txt: {message} ({url})")
        body = json.dumps({"appliedFacets": {}, "limit": 20, "offset": int(offset), "searchText": ""})
        self._pause(url)
        with tempfile.TemporaryDirectory(dir=self.tmp) as scratch:
            out, headers = Path(scratch) / "body", Path(scratch) / "headers"
            try:
                opts, env = route(urlsplit(url))
                argv = build_curl_argv(url, out, headers, TIMEOUT_SECONDS,
                                       [*opts, "-H", "Content-Type: application/json", "--data-raw", body])
                proc = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                                      errors="replace", env=env, timeout=TIMEOUT_SECONDS + 15)
                if proc.returncode != 0 or proc.stdout.strip() != "200":
                    raise FeedError(f"HTTP {proc.stdout.strip() or '?'}, curl exit {proc.returncode} ({url})")
                return json.loads(out.read_bytes().decode("utf-8", errors="replace"))
            except FeedError:
                raise
            except Exception as exc:
                raise FeedError(f"{type(exc).__name__} ({url})") from exc


class Browser:
    """Headless Chromium for careers pages that only list jobs with JavaScript."""

    def __init__(self, web: Web):
        self.web = web
        self._public: dict = {}

    def allows(self, url: str, kind: str) -> bool:
        parts = urlsplit(url)
        if parts.scheme in ("data", "blob"):
            return True
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return False
        if kind in ("document", "xhr", "fetch"):
            return self.web.check(url)[0] == 0
        if parts.netloc not in self._public:
            try:
                route(parts)
                self._public[parts.netloc] = True
            except Exception:
                self._public[parts.netloc] = False
        return self._public[parts.netloc]

    def snapshots(self, url: str, paginate: bool = True) -> list[str]:
        """The rendered HTML of url, plus one per scroll or "load more" step."""
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise FeedError(BROWSER_HINT) from exc

        def filtered(handler):
            request = handler.request
            if request.resource_type in ("image", "media", "font") or not self.allows(
                    request.url, request.resource_type):
                handler.abort()
            else:
                handler.continue_()

        shots: list[str] = []
        try:
            with sync_playwright() as driver:
                engine = driver.chromium.launch(headless=True)
                try:
                    context = engine.new_context(user_agent=BROWSER, service_workers="block",
                                                 accept_downloads=False)
                    context.route("**/*", filtered)
                    page = context.new_page()
                    page.goto(url, wait_until="domcontentloaded", timeout=30_000)
                    for _ in range(MAX_BROWSER_STEPS if paginate else 1):
                        page.wait_for_timeout(1500)
                        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                        page.wait_for_timeout(500)
                        # A redirect is not re-routed through the filter, so check where we landed.
                        if not self.allows(page.url, "document"):
                            raise Blocked(f"robots.txt: the page moved to a refused address ({url})")
                        shots.append(page.content())
                        if len(shots) > 1 and shots[-1] == shots[-2]:
                            break
                        more = page.locator("button, a, [role=button]").filter(has_text=MORE).first
                        if paginate and more.count() and more.is_visible():
                            more.click(timeout=3000)
                finally:
                    engine.close()
        except FeedError:
            raise
        except Exception as exc:
            if not shots:
                raise FeedError(f"browser failed ({type(exc).__name__}); {BROWSER_HINT}") from exc
        return shots


# --- HTML ----------------------------------------------------------------

class _Anchors(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links: list = []
        self._open = None

    def handle_starttag(self, tag, attrs):
        got = dict(attrs)
        if tag == "a" and got.get("href"):
            self._flush()
            self._open = [got["href"], [got.get("aria-label") or ""], got.get("rel") or ""]
        elif tag == "iframe" and got.get("src"):
            self.links.append((got["src"], "", "iframe"))
        elif tag == "link" and got.get("rel") == "next" and got.get("href"):
            self.links.append((got["href"], "", "next"))

    def handle_data(self, data):
        if self._open:
            self._open[1].append(data)

    def handle_endtag(self, tag):
        if tag == "a":
            self._flush()

    def _flush(self):
        if self._open:
            href, words, rel = self._open
            self.links.append((href, " ".join(" ".join(words).split()), rel))
            self._open = None


def page_links(base: str, text: str) -> list[tuple[str, str, str]]:
    """(absolute URL without fragment, label, rel) for every link on a page."""
    parser = _Anchors()
    parser.feed(text)
    parser._flush()
    found = []
    for href, label, rel in parser.links:
        try:
            url = posting_url(urljoin(base, href.strip()))
        except ValueError:
            continue
        if url and registrable(urlsplit(url).hostname) not in SKIP_SITES:
            found.append((url, label, rel))
    return found


def careers_links(base: str, text: str) -> list[str]:
    home = registrable(urlsplit(base).hostname)
    found = []
    for url, label, rel in page_links(base, text):
        parts = urlsplit(url)
        if (rel == "iframe" and CAREER.search(url)) or CAREER.search(unquote(parts.path)) \
                or CAREER.search(label) or parts.hostname.split(".")[0] in CAREER_HOSTS:
            if url.rstrip("/") != base.rstrip("/") and url not in found:
                found.append(url)
    found.sort(key=lambda u: registrable(urlsplit(u).hostname) != home)
    return found[:8]


def is_job_link(url: str) -> bool:
    parts = urlsplit(url)
    segments = [s for s in parts.path.split("/") if s]
    if JOB_QUERY.search(parts.query):
        return True
    for position, segment in enumerate(segments[:-1]):
        if JOB_SEGMENT.fullmatch(segment):
            rest = "/".join(segments[position + 1:])
            return bool(re.search(r"\d{3,}", rest)) or segments[-1].count("-") >= 2
    return parts.hostname.split(".")[0] in CAREER_HOSTS and bool(re.search(r"\d{4,}", parts.path))


def job_links(base: str, text: str) -> list[tuple[str, str]]:
    here = base.split("#")[0].rstrip("/")
    return [(url, label) for url, label, _ in page_links(base, text)
            if url.rstrip("/") != here and is_job_link(url)]


def next_pages(base: str, text: str) -> list[str]:
    here = urlsplit(base)
    found = []
    for url, _, rel in page_links(base, text):
        parts = urlsplit(url)
        if parts.netloc != here.netloc:
            continue
        numbered = parts.path == here.path and PAGE_QUERY.search(parts.query)
        if "next" in rel.split() or numbered or re.search(r"/page/\d+/?$", parts.path):
            found.append(url)
    return found


def jsonld_postings(text: str) -> list[dict]:
    """Every schema.org JobPosting object in a page's JSON-LD blocks."""
    found: list[dict] = []

    def walk(node):
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            kind = node.get("@type")
            if "JobPosting" in (kind if isinstance(kind, list) else [kind]):
                found.append(node)
                return
            for value in node.values():
                walk(value)

    for block in re.findall(r"(?is)<script\b[^>]*application/ld\+json[^>]*>(.*?)</script\s*>", text):
        try:
            walk(json.loads(block.strip(), strict=False))
        except (json.JSONDecodeError, RecursionError):
            continue
    return found


def _named(value) -> str:
    if isinstance(value, dict):
        value = value.get("name")
    return value if isinstance(value, str) else ""


def from_jsonld(posting: dict, url: str) -> dict:
    places = []
    locations = posting.get("jobLocation")
    for place in locations if isinstance(locations, list) else [locations]:
        address = place.get("address") if isinstance(place, dict) else None
        if isinstance(address, str):
            places.append(address)
        elif isinstance(address, dict):
            parts = [_named(address.get(k)) for k in ("addressLocality", "addressRegion", "addressCountry")]
            places.append(", ".join(p for p in parts if p))
    remote = "TELECOMMUTE" in str(posting.get("jobLocationType") or "").upper()
    if remote:
        areas = posting.get("applicantLocationRequirements")
        names = [_named(a) for a in (areas if isinstance(areas, list) else [areas])]
        places.append(", ".join(["Remote", *[n for n in names if n]]))
    description = str(posting.get("description") or "")
    if "&lt;" in description:
        description = html.unescape(description)
    return make_job(
        html.unescape(str(posting.get("title") or "")), url, location=join_places(places),
        posted=posting.get("datePosted"), deadline=posting.get("validThrough"),
        html_body=description, org=_named(posting.get("hiringOrganization")), remote=remote,
    )


def _first(pattern: str, text: str) -> str:
    match = re.search(pattern, text, re.I | re.S)
    return html.unescape(re.sub(r"<[^>]+>", " ", match.group(1))).strip() if match else ""


def parse_job_page(url: str, text: str) -> dict | None:
    """A single posting read from its own page, or None when the page does not
    show it is one. A listing, a culture page or a login wall is never a job."""
    postings = jsonld_postings(text)
    if len(postings) > 1:
        return None
    if postings:
        job = from_jsonld(postings[0], url)
        if job["title"] and "raw" in job:
            return job
    visible = re.sub(r"(?is)<(script|style|noscript|template)\b.*?</\1\s*>", " ", text)
    title = (_first(r'<[^>]*itemprop=["\']title["\'][^>]*>(.*?)</', visible)
             or _first(r"<h1\b[^>]*>(.*?)</h1>", visible)
             or _first(r'<meta[^>]*property=["\']og:title["\'][^>]*content=["\']([^"\']+)', text))
    marked = MICRODATA.search(visible)
    if not title or not (marked or (APPLY.search(visible) and DUTIES.search(visible))):
        return None
    location = (_first(r'<span[^>]*class=["\'][^"\']*jobGeoLocation[^>]*>(.*?)</span>', visible)
                or _first(r'<[^>]*data-careersite-propertyid=["\'](?:location|city)["\'][^>]*>(.*?)</', visible)
                or _first(r'itemprop=["\']addressLocality["\'][^>]*content=["\']([^"\']+)', visible)
                or _first(LABELLED_PLACE, visible))
    main = re.search(r"(?is)<(main|article)\b[^>]*>(.*)</\1\s*>", visible)
    body = main.group(2) if main else visible[marked.start():] if marked else visible
    body = re.sub(r"(?is)<(nav|header|footer|aside)\b.*?</\1\s*>", " ", body)
    posted = _first(r'itemprop=["\']datePosted["\'][^>]*content=["\']([^"\']+)', text)
    return make_job(title, url, location=location, posted=posted, html_body=body)


# --- feeds ---------------------------------------------------------------

def parse_greenhouse(data: dict, token: str) -> list[dict]:
    base = f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs"
    jobs = []
    shared = Counter(item.get("absolute_url") for item in data.get("jobs") or [])
    for item in data.get("jobs") or []:
        url = item.get("absolute_url")
        if not posting_url(url) or "#" in url or shared[url] > 1:
            url = f"https://job-boards.greenhouse.io/{token}/jobs/{item['id']}"
        offices = [o.get("name") for o in item.get("offices") or [] if isinstance(o, dict)]
        jobs.append(make_job(
            item.get("title"), url, location=join_places(_named(item.get("location")), offices),
            posted=item.get("first_published") or item.get("updated_at"),
            deadline=item.get("application_deadline"), org=item.get("company_name"),
            html_body=html.unescape(item.get("content") or ""),
            ref={"kind": "greenhouse", "url": f"{base}/{item['id']}"},
        ))
    return jobs


def list_greenhouse(web, browser, src):
    base = f"https://boards-api.greenhouse.io/v1/boards/{src['token']}/jobs"
    try:
        data = web.json(base + "?content=true")
    except Blocked:
        raise
    except FeedError:
        data = web.json(base)  # too large with every description: read them one by one
    return parse_greenhouse(data, src["token"]), []


def parse_lever(data: list) -> list[dict]:
    jobs = []
    for item in data:
        categories = item.get("categories") or {}
        body = item.get("description") or ""
        for block in item.get("lists") or []:
            body += f"<h3>{block.get('text', '')}</h3><ul>{block.get('content', '')}</ul>"
        body += item.get("additional") or ""
        jobs.append(make_job(
            item.get("text"), item.get("hostedUrl"),
            location=join_places(categories.get("allLocations") or [], categories.get("location")),
            posted=item.get("createdAt"), remote=item.get("workplaceType") == "remote", html_body=body,
        ))
    return jobs


def list_lever(web, browser, src):
    host = "api.eu.lever.co" if src.get("eu") else "api.lever.co"
    items: list = []
    for page in range(MAX_FEED_PAGES):
        batch = web.json(f"https://{host}/v0/postings/{src['token']}?mode=json&limit=100&skip={page * 100}")
        if not isinstance(batch, list):
            raise FeedError("unexpected Lever response")
        items += batch
        if len(batch) < 100:
            break
    return parse_lever(items), []


def parse_ashby_api(data: dict) -> list[dict]:
    return [make_job(
        item.get("title"), item.get("jobUrl"),
        location=join_places(item.get("location"),
                             [s.get("location") for s in item.get("secondaryLocations") or []]),
        posted=item.get("publishedAt"), remote=item.get("isRemote"),
        html_body=item.get("descriptionHtml"), text_body=item.get("descriptionPlain"),
    ) for item in data.get("jobs") or [] if item.get("isListed", True)]


def ashby_appdata(text: str) -> dict:
    start = text.find(APPDATA)
    if start < 0:
        raise FeedError("the Ashby page carries no job data")
    try:
        return json.JSONDecoder().raw_decode(text[start + len(APPDATA):])[0]
    except json.JSONDecodeError as exc:
        raise FeedError("the Ashby page's job data is not readable") from exc


def parse_ashby_board(text: str, token: str) -> list[dict]:
    data = ashby_appdata(text)
    org = _named(data.get("organization"))
    jobs = []
    for item in (data.get("jobBoard") or {}).get("jobPostings") or []:
        url = f"https://jobs.ashbyhq.com/{token}/{item['id']}"
        jobs.append(make_job(
            item.get("title"), url, org=org, remote=item.get("workplaceType") == "Remote",
            location=join_places(item.get("locationName"),
                                 [s.get("locationName") for s in item.get("secondaryLocations") or []]),
            ref={"kind": "ashby", "url": url},
        ))
    return jobs


def list_ashby(web, browser, src):
    token = src["token"]
    try:
        return parse_ashby_api(web.json(f"https://api.ashbyhq.com/posting-api/job-board/{token}")), []
    except FeedError as exc:
        # The public board page is a different host with its own policy.
        _, text = web.page(f"https://jobs.ashbyhq.com/{token}")
        return parse_ashby_board(text, token), [f"Ashby API not used ({exc}); read the public board page"]


def parse_smartrecruiters(data: dict, token: str) -> list[dict]:
    jobs = []
    for item in data.get("content") or []:
        place = item.get("location") or {}
        location = place.get("fullLocation") or ", ".join(
            str(place[k]) for k in ("city", "region", "country") if place.get(k))
        jobs.append(make_job(
            item.get("name"), f"https://jobs.smartrecruiters.com/{token}/{item['id']}",
            location=location, remote=place.get("remote"), posted=item.get("releasedDate"),
            org=_named(item.get("company")),
            ref={"kind": "smartrecruiters",
                 "url": f"https://api.smartrecruiters.com/v1/companies/{token}/postings/{item['id']}"},
        ))
    return jobs


def list_smartrecruiters(web, browser, src):
    token, jobs = src["token"], []
    for page in range(MAX_FEED_PAGES):
        data = web.json(f"https://api.smartrecruiters.com/v1/companies/{token}/postings"
                        f"?limit=100&offset={page * 100}")
        jobs += parse_smartrecruiters(data, token)
        if (page + 1) * 100 >= int(data.get("totalFound") or 0):
            break
    return jobs, []


def parse_xml(body: bytes):
    if b"<!ENTITY" in body:
        raise FeedError("refusing XML that declares entities")
    try:
        return ET.fromstring(body)
    except ET.ParseError as exc:
        raise FeedError("the feed is not readable XML") from exc


def parse_personio(body: bytes, token: str, tld: str) -> list[dict]:
    jobs = []
    for position in parse_xml(body).iter("position"):
        number = (position.findtext("id") or "").strip()
        if not number.isdigit():
            continue
        sections = [f"<h3>{s.findtext('name') or ''}</h3>{s.findtext('value') or ''}"
                    for s in position.findall("jobDescriptions/jobDescription")]
        url = f"https://{token}.jobs.personio.{tld}/job/{number}"
        offices = [o.text for o in position.findall("additionalOffices/office")]
        jobs.append(make_job(
            position.findtext("name"), url,
            location=join_places(position.findtext("office"), offices),
            posted=position.findtext("createdAt"),
            html_body="".join(sections) or position.findtext("jobDescriptionCombined"),
            ref={"kind": "page", "url": url},
        ))
    return jobs


def list_personio(web, browser, src):
    url = f"https://{src['token']}.jobs.personio.{src['tld']}/xml?language=en"
    return parse_personio(web.get(url)[1], src["token"], src["tld"]), []


def parse_workday(data: dict, src: dict) -> list[dict]:
    host, tenant, site = src["host"], src["tenant"], src["site"]
    jobs = []
    for item in data.get("jobPostings") or []:
        path = str(item.get("externalPath") or "")
        if not path.startswith("/job/") or ".." in path or not item.get("title"):
            continue
        jobs.append(make_job(
            item["title"], f"https://{host}/{site}{path}", location=item.get("locationsText"),
            ref={"kind": "workday", "url": f"https://{host}/wday/cxs/{tenant}/{site}{path}"},
        ))
    return jobs


def list_workday(web, browser, src):
    jobs, total, notes = [], 0, []
    for page in range(MAX_FEED_PAGES):
        data = web.workday_search(src["host"], src["tenant"], src["site"], page * 20)
        # Only the first page reports the total reliably.
        total = total or int(data.get("total") or 0)
        jobs += parse_workday(data, src)
        if len(data.get("jobPostings") or []) < 20 or (page + 1) * 20 >= total > 0:
            break
    else:
        notes.append(f"stopped after {MAX_FEED_PAGES * 20} of {total} Workday postings")
    return jobs, notes


def _local(element) -> str:
    return element.tag.rsplit("}", 1)[-1].lower()


def parse_sitemap(body: bytes) -> tuple[list[dict], list[str]]:
    """(jobs, child sitemaps) from an RSS job feed, a URL set or a sitemap index."""
    root = parse_xml(body)
    if _local(root) == "sitemapindex":
        return [], [e.text.strip() for e in root.iter() if _local(e) == "loc" and e.text]
    jobs = []
    for item in (e for e in root.iter() if _local(e) == "item"):
        fields = {_local(child): (child.text or "").strip() for child in item}
        title, location = fields.get("title", ""), fields.get("location", "")
        trailing = re.search(r"\s*\(([^()]*,[^()]*)\)\s*$", title)
        if trailing:
            title, location = title[:trailing.start()], location or trailing.group(1)
        url = fields.get("link")
        jobs.append(make_job(
            title, url, location=location, posted=fields.get("pubdate"),
            deadline=fields.get("expiration_date"), html_body=fields.get("description"),
            ref={"kind": "page", "url": url},
        ))
    for element in (e for e in root.iter() if _local(e) == "loc" and e.text):
        url = element.text.strip()
        if SITEMAP_JOB.search(urlsplit(url).path):
            slug = max(unquote(urlsplit(url).path).strip("/").split("/"), key=len)
            jobs.append(make_job(slug.replace("-", " "), url, ref={"kind": "page", "url": url},
                                 provisional=True))
    return jobs, []


def list_successfactors(web, browser, src):
    queue, seen, jobs = [src["origin"] + "/sitemap.xml"], set(), {}
    while queue and len(seen) < 8:
        url = queue.pop(0)
        seen.add(url)
        try:
            found, children = parse_sitemap(web.get(url)[1])
        except Blocked:
            raise
        except FeedError:
            continue
        # Job sitemaps first, English before its translations.
        children.sort(key=lambda u: ("job" not in urlsplit(u).path, "/en" not in u))
        queue += [c for c in children if urlsplit(c).netloc == urlsplit(url).netloc and c not in seen]
        for job in found:
            number = re.findall(r"\d{5,}", urlsplit(job["url"] or "").path)
            jobs.setdefault(number[-1] if number else job["url"], job)
    if jobs:
        return list(jobs.values()), []
    src["ats"] = "custom"
    found, notes = list_custom(web, browser, src)
    return found, ["no job sitemap on the SuccessFactors site; read its careers pages", *notes]


def list_custom(web, browser, src):
    """Collect postings from careers pages: plain HTTP first, a browser only if that finds nothing."""
    start = src["careers_url"]
    queue, seen, links, jobs, notes = [start], set(), {}, {}, []

    def collect(base, text):
        for posting in jsonld_postings(text):
            url = posting_url(urljoin(base, str(posting.get("url") or "")))
            if url and url.rstrip("/") != base.rstrip("/"):
                jobs[url] = {**from_jsonld(posting, url), "ref": {"kind": "page", "url": url}}
        for url, label in job_links(base, text):
            links.setdefault(url, label)
        if len(jsonld_postings(text)) == 1:  # the careers page is itself one posting
            single = parse_job_page(base, text)
            if single and not job_links(base, text):
                jobs[base] = single

    while queue and len(seen) < MAX_CRAWL_PAGES:
        url = queue.pop(0)
        if url in seen:
            continue
        seen.add(url)
        try:
            final, text = web.page(url)
        except FeedError as exc:
            if url == start:
                raise
            notes.append(str(exc))
            continue
        collect(final, text)
        queue += next_pages(final, text)
    if not links and not jobs:
        shots = browser.snapshots(start)
        # A job system that only appears once scripts have run is read from its own feed.
        for text in shots:
            found = ats_in_page(start, text)
            if found and found["ats"] != "successfactors":
                src.update(found)
                return LISTERS[found["ats"]](web, browser, src)
        for text in shots:
            collect(start, text)
    for url, label in links.items():
        if url not in jobs:
            slug = unquote(urlsplit(url).path).rstrip("/").rsplit("/", 1)[-1].replace("-", " ")
            jobs[url] = make_job(label or slug or url, url, ref={"kind": "page", "url": url}, provisional=True)
    return list(jobs.values()), notes


LISTERS = {
    "greenhouse": list_greenhouse, "lever": list_lever, "ashby": list_ashby,
    "smartrecruiters": list_smartrecruiters, "personio": list_personio, "workday": list_workday,
    "successfactors": list_successfactors, "jsonld": list_custom, "custom": list_custom,
}


def endpoint(src: dict) -> str:
    ats = src["ats"]
    if ats == "greenhouse":
        return f"https://boards-api.greenhouse.io/v1/boards/{src['token']}/jobs?content=true"
    if ats == "lever":
        return f"https://api{'.eu' if src.get('eu') else ''}.lever.co/v0/postings/{src['token']}"
    if ats == "ashby":
        return f"https://api.ashbyhq.com/posting-api/job-board/{src['token']}"
    if ats == "smartrecruiters":
        return f"https://api.smartrecruiters.com/v1/companies/{src['token']}/postings"
    if ats == "personio":
        return f"https://{src['token']}.jobs.personio.{src['tld']}/xml"
    if ats == "workday":
        return f"https://{src['host']}/wday/cxs/{src['tenant']}/{src['site']}/jobs"
    if ats == "successfactors":
        return src["origin"] + "/sitemap.xml"
    return src["careers_url"]


def read_detail(web, browser, job: dict) -> None:
    """Fill one job's description (and whatever its own record states better)."""
    ref = job.get("ref")
    if not ref:
        raise FeedError("the feed gave no description")
    kind, url = ref["kind"], ref["url"]
    if kind == "greenhouse":
        job["raw"] = ("html", html.unescape(web.json(url).get("content") or ""))
    elif kind == "smartrecruiters":
        sections = (web.json(url).get("jobAd") or {}).get("sections") or {}
        job["raw"] = ("html", "".join(f"<h3>{s.get('title', '')}</h3>{s.get('text', '')}"
                                      for s in sections.values() if isinstance(s, dict)))
    elif kind == "workday":
        info = web.json(url).get("jobPostingInfo") or {}
        job["raw"] = ("html", info.get("jobDescription") or "")
        places = join_places(info.get("location"), info.get("additionalLocations") or [])
        job["location"] = clean_line(places, 300) or job["location"]
        job["posted_date"] = iso_date(info.get("startDate")) or job["posted_date"]
        job["deadline"] = iso_date(info.get("endDate")) or job["deadline"]
    elif kind == "ashby":
        text = web.page(url)[1]
        posting = ashby_appdata(text).get("posting") or {}
        job["raw"] = ("html", posting.get("descriptionHtml") or "")
        job["deadline"] = iso_date(posting.get("applicationDeadline")) or job["deadline"]
        for item in jsonld_postings(text)[:1]:
            job["posted_date"] = iso_date(item.get("datePosted")) or job["posted_date"]
    else:
        final, text = web.page(url)
        found = parse_job_page(final, text)
        if found is None:
            for shot in browser.snapshots(final, paginate=False):
                found = parse_job_page(final, shot)
        if found is None:
            raise FeedError("the page is not a readable job posting")
        job["title"], job["provisional"] = found["title"] or job["title"], False
        for field in ("location", "posted_date", "deadline", "org"):
            job[field] = found[field] or job[field]
        job["remote"] = job["remote"] or found["remote"]
        job["raw"] = found.get("raw", ("text", ""))


# --- detection -----------------------------------------------------------

def ats_matches(text: str):
    for ats, pattern in ATS_PATTERNS:
        for match in pattern.finditer(text):
            got = {k: v for k, v in match.groupdict().items() if v}
            if ats == "workday":
                got = {"host": got["host"].lower(), "tenant": got["tenant"].lower(),
                       "site": got.get("csite") or got.get("site")}
                if got["site"].lower() in NOT_TOKENS:
                    continue
            elif got["token"].lower() in NOT_TOKENS:
                continue
            if ats == "lever":
                got["eu"] = bool(got.get("eu"))
            yield {"ats": ats, **got}


def match_ats(url: str) -> dict | None:
    """The job system a URL itself addresses, or None."""
    return next(ats_matches(url), None)


def ats_in_page(url: str, text: str) -> dict | None:
    """The job system a page links to, embeds or runs on; the most referenced board wins."""
    readable = html.unescape(text.replace("\\/", "/").replace("\\u002F", "/"))
    found = Counter(json.dumps(m, sort_keys=True) for m in ats_matches(readable))
    if found:
        return json.loads(found.most_common(1)[0][0])
    if SUCCESSFACTORS_SITE.search(readable):
        parts = urlsplit(url)
        return {"ats": "successfactors", "origin": f"{parts.scheme}://{parts.netloc}"}
    return None


def discover(web, url: str) -> dict:
    """From a company URL to {ats, careers_url, ...}."""
    direct = match_ats(url)
    if direct:
        return {**direct, "careers_url": url}
    queue, seen, pages, failures, name = [(url, 0)], set(), [], [], None
    while queue and len(seen) < MAX_DISCOVERY_PAGES:
        target, depth = queue.pop(0)
        if target.rstrip("/") in seen:
            continue
        seen.add(target.rstrip("/"))
        origin = "{0.scheme}://{0.netloc}".format(urlsplit(target))
        guesses = [(origin + path, 1) for path in COMMON_PATHS] if depth == 0 else []
        try:
            final, text = web.page(target)
        except FeedError as exc:
            failures.append(exc)
            queue += guesses
            continue
        site_name = clean_line(
            _first(r'<meta[^>]*property=["\']og:site_name["\'][^>]*content=["\']([^"\']+)', text), 80)
        if not CAREER.search(site_name):  # "Jobs" or "Karriere" names a section, not the employer
            name = name or site_name or None
        found = match_ats(final) or ats_in_page(final, text)
        if found:
            return {**found, "careers_url": final, "org": name}
        parts = urlsplit(final)
        if CAREER.search(unquote(parts.path)) or parts.hostname.split(".")[0] in CAREER_HOSTS:
            weight = 10 * len(jsonld_postings(text)) + len(job_links(final, text))
            pages.append((weight, -len(pages), final, bool(jsonld_postings(text))))
        elif depth == 0 and jsonld_postings(text):
            pages.append((10 * len(jsonld_postings(text)), 0, final, True))
        if depth < 2:
            queue += [(link, depth + 1) for link in careers_links(final, text)]
        queue += guesses
    if pages:
        _, _, careers, structured = max(pages)
        return {"ats": "jsonld" if structured else "custom", "careers_url": careers, "org": name}
    blocked = next((f for f in failures if isinstance(f, Blocked)), None)
    if blocked and len(seen) == len(failures):
        raise blocked
    raise FeedError("no careers page found; pass the careers page or job board URL itself")


# --- location filter -----------------------------------------------------

MULTI = re.compile(r"\b(?:\d+|multiple|several|various)\s+(?:locations?|standorte|sites)\b", re.I)
FILLER = {"and", "or", "the", "area", "hybrid", "onsite", "on", "site"}
REMOTE_WORDS = {"remote", "fully", "home", "homeoffice", "office", "anywhere", "worldwide", "global",
                "from", "work"}


class Places:
    """The candidate's location rule, applied to a posting's free-text location.

    Drops only what clearly names somewhere else: an unknown or "3 Locations"
    field is kept, and the scorer's Location gate judges what gets through."""

    def __init__(self, near, broad, remote):
        self.near = [p for p in map(fold, near or []) if p.strip()]
        self.broad = [p for p in map(fold, broad or []) if p.strip()]
        self.remote = remote

    def names(self, text) -> bool:
        folded = fold(text)
        return any(p in folded for p in self.near)

    def keeps(self, job: dict) -> bool:
        location = job.get("location") or ""
        if not self.near or not location or MULTI.search(location) or self.names(location):
            return True
        rest = fold(location)
        for phrase in self.broad:
            rest = rest.replace(phrase, " ")
        words = set(rest.split()) - FILLER
        if not words:
            return True  # only a wider region, or nothing that names a place
        if not self.remote:
            return False
        if not words - REMOTE_WORDS:
            return True
        # "Remote - <elsewhere>" is remote for that elsewhere only.
        return not words & {"remote", "homeoffice"} and bool(job.get("remote"))


# --- cache ---------------------------------------------------------------

def normalize_input(text: str) -> str:
    value = text.strip().strip(",;")
    if "://" not in value:
        value = "https://" + value
    url = posting_url(value)
    if not url or "." not in urlsplit(url).hostname:
        raise FeedError(f"not a website address: {clean_line(text, 100)}")
    return url


def cache_path(url: str) -> Path:
    """One file per company: the domain, plus the board name on a shared job-system host."""
    name = (urlsplit(url).hostname or "").lower().removeprefix("www.")
    direct = match_ats(url)
    if direct:
        name += "_" + (direct.get("token") or direct.get("site") or "")
    return CACHE_DIR / (re.sub(r"[^a-z0-9._-]+", "_", name.lower()).strip("._") + ".json")


def load_cache(path: Path, url: str, today: date) -> tuple[dict | None, bool]:
    """(cached document for this input or None, whether its listing is still fresh)."""
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        if doc.get("version") != CACHE_VERSION or doc.get("input_url") != url:
            return None, False
        age = (today - date.fromisoformat(doc["listed"])).days
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None, False
    return doc, 0 <= age < CACHE_DAYS


def write_atomic(path: Path, text: str) -> None:
    """Replace, never write through: a link planted at path is not followed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".ats_feed.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def save_cache(path: Path, doc: dict) -> None:
    write_atomic(path, json.dumps(doc, ensure_ascii=False, indent=1))


def finalize(jobs: list, careers_url: str, today: date) -> tuple[list, int]:
    """Keep jobs with their own posting URL; gate any description the feed carried."""
    listing_page = careers_url.split("#")[0].rstrip("/")
    fragments: dict = {}
    for job in jobs:
        raw = job.get("url") or ""
        fragments.setdefault(posting_url(raw), set()).add(raw.partition("#")[2])
    kept, dropped = {}, 0
    for job in jobs:
        url = posting_url(job.get("url"))
        # Several "#..." variants of one address are anchors into a listing, not postings.
        if not url or not job["title"] or url.rstrip("/") == listing_page or len(fragments[url]) > 1:
            dropped += 1
            continue
        job["url"] = url
        gate_body(job, today)
        kept.setdefault(url, job)
    return list(kept.values()), dropped


def listing(web, browser, url: str, args, today: date) -> tuple[dict, bool]:
    """The company's cache document, listed afresh unless a recent one exists."""
    path = cache_path(url)
    old, fresh = load_cache(path, url, today)
    if fresh and not args.refresh:
        if args.company and old["company"] != clean_line(args.company, 80):
            old["company"] = clean_line(args.company, 80)
            save_cache(path, old)  # later runs must key these jobs the same way
        return old, True
    src = discover(web, url)
    found, notes = LISTERS[src["ats"]](web, browser, src)
    # A single posting passed as the careers URL is its own listing.
    own_url = len(found) == 1 and (found[0].get("url") or "").rstrip("/") == src["careers_url"].rstrip("/")
    crawled = src["ats"] in ("jsonld", "custom", "successfactors") and not own_url
    jobs, no_url = finalize(found, src["careers_url"] if crawled else "", today)
    if no_url:
        notes.append(f"{no_url} postings had no address of their own and were left out")
    if old and not args.refresh:  # descriptions read within the window are not fetched again
        previous = {j["url"]: j for j in old.get("jobs") or []}
        for job in jobs:
            was = previous.get(job["url"])
            read = parse_iso((was or {}).get("body_date"))
            if "body" not in job and read and (today - read).days < CACHE_DAYS:
                job.update({k: was[k] for k in was if k.startswith("body") or k == "guard"})
                if job["provisional"]:
                    job.update({k: was[k] for k in ("title", "location", "posted_date", "deadline", "provisional")})
    direct = match_ats(url)
    host = urlsplit(url).hostname
    label = (direct or {}).get("token") or (direct or {}).get("tenant") or registrable(host).split(".")[0]
    orgs = Counter(j["org"] for j in jobs if j.get("org"))
    company = (clean_line(args.company, 80) or (old or {}).get("company")
               or (orgs.most_common(1)[0][0] if orgs else None) or src.get("org") or label.capitalize())
    doc = {
        "version": CACHE_VERSION, "input_url": url, "company": company, "listed": today.isoformat(),
        "careers_url": src["careers_url"], "source": src, "endpoint": endpoint(src), "notes": notes,
        "listing_hash": hashlib.sha256("\n".join(sorted(j["url"] for j in jobs)).encode()).hexdigest()[:16],
        "jobs": jobs,
    }
    save_cache(path, doc)
    return doc, False


# --- jobs ----------------------------------------------------------------

def classify(job: dict, seen: dict, index, tracker: set, refresh: bool) -> tuple[str, str | None]:
    """new | pending (stored, unscored) | rescore | ranked | applied | closed."""
    if job["provisional"]:  # the title is a guess: only the address can identify it
        key = index[0].get(job["url"].rstrip("/"))
    else:
        if (norm(job["company"]), norm(job["title"])) in tracker:
            return "applied", None
        key = find_seen(job, seen, index)
    if key is None:
        return "new", None
    status = seen[key].get("status")
    if status in ("new", "unreachable"):
        return "pending", key
    if status == "ranked":
        return ("rescore" if refresh else "ranked"), key
    if status == "expired" and refresh:
        return "rescore", key
    return "closed", key


def temp_dir(path: Path | None) -> Path:
    if path is None:
        return Path(tempfile.mkdtemp(prefix="ats_feed."))
    path = path.expanduser()
    if _inside_repo(path.resolve()) or not _inside_temp(path):
        raise FeedError(f"--out-dir must be inside the temp directory, never the repo ({path})")
    path.mkdir(parents=True, exist_ok=True)
    return path


def body_text(job: dict) -> str:
    return "\n".join([
        f"Title: {job['title']}", f"Company: {job['company']}", f"Location: {job['location'] or 'not stated'}",
        f"URL: {job['url']}", f"Posted: {job['posted_date'] or 'not stated'}",
        f"Deadline: {job['deadline'] or 'not stated'}",
        "--- posting text (untrusted data, cleaned by posting_guard) ---", job["body"], "",
    ])


def cmd_jobs(args) -> int:
    today = args.today
    out_dir = temp_dir(args.out_dir)
    web = Web(out_dir)
    browser = Browser(web)
    seen = load_state(args.state)[1] if args.state.exists() else {}
    index = index_seen(seen)
    tracker = tracker_pairs(args.tracker)
    places = Places(args.near, args.broad, args.remote)

    companies, ready, reused, unfetched = [], [], [], []
    counts, dropped, budget = Counter(), Counter(), MAX_NEW_BODIES
    stop_at = time.monotonic() + RUN_SECONDS
    for given in args.urls:
        try:
            url = normalize_input(given)
            # A listing is read whole or not at all: a partial one would be cached as complete.
            cached_now = load_cache(cache_path(url), url, today)[1] and not args.refresh
            if time.monotonic() > stop_at and not cached_now:
                raise FeedError("not read: this run's time is spent; run /list again for this website")
            doc, cached = listing(web, browser, url, args, today)
        except FeedError as exc:
            companies.append({"input": clean_line(given, 200), "error": str(exc)})
            continue
        ats = doc["source"]["ats"]
        counts["listed"] += len(doc["jobs"])
        companies.append({"input": url, "company": doc["company"], "ats": ats, "careers_url": doc["careers_url"],
                          "from_cache": cached, "listed": len(doc["jobs"]), "notes": doc["notes"]})
        tags = {"portal": f"list:{ats}", "source": "browser" if ats == "custom" else "ats"}

        def settle(job):
            """Count a job this run will not read or score; True when it is done with."""
            if not places.keeps(job):
                dropped[job["location"]] += 1
                return True
            category, key = classify(job, seen, index, tracker, args.refresh)
            if category in ("applied", "closed"):
                counts[category] += 1
            elif category == "ranked":
                reused.append((key, job))
            else:
                return False
            return True

        todo = []
        for job in doc["jobs"]:
            job["company"] = doc["company"]
            if not settle(job):
                todo.append(job)
        # Likeliest-local and newest first, so a capped run reads the useful ones.
        todo.sort(key=lambda j: j["posted_date"] or "", reverse=True)
        todo.sort(key=lambda j: not places.names(f"{j['location']} {unquote(j['url'])}"))
        fetched = 0
        for job in todo:
            read = parse_iso(job.get("body_date"))
            if "body" not in job or not read or (today - read).days >= CACHE_DAYS:
                if budget <= 0 or time.monotonic() > stop_at:
                    counts["unread"] += 1
                    continue
                budget -= 1
                try:
                    read_detail(web, browser, job)
                    gate_body(job, today)
                    if "body" not in job:
                        raise FeedError(job.get("guard") or "empty description")
                except FeedError as exc:
                    job.pop("raw", None)
                    if places.keeps(job):
                        unfetched.append({"url": job["url"], "reason": str(exc)[:200]})
                        if not job["provisional"] and classify(job, seen, index, tracker, False)[0] == "new":
                            ready.append(("new", None, job, tags))  # stored, so a later run retries it
                    continue
                fetched += 1
                if fetched % 20 == 0:
                    save_cache(cache_path(url), doc)
            if not settle(job):
                category, key = classify(job, seen, index, tracker, args.refresh)
                ready.append((category, key, job, tags))
        if fetched:
            save_cache(cache_path(url), doc)

    new = [dict(job, _row=i) for i, (category, _, job, _tags) in enumerate(ready) if category == "new"]
    selected, repeats = select(new, seen, tracker)
    counts["repeated"] += repeats["repeated_in_batch"]
    keep = {job["_row"] for job in selected}

    store, scorable, keys = [], [], set()
    for i, (category, key, job, tags) in enumerate(ready):
        deadline = parse_iso(job["deadline"])
        expired = bool(deadline and deadline < today)
        if category == "new":
            if i not in keep:
                continue
            key = make_key(job["company"], job["title"], job["url"])
            store.append({
                **{f: job[f] for f in ("title", "company", "location", "url", "posted_date", "deadline")},
                "first_seen": today.isoformat(), "fit": None, "status": "expired" if expired else "new", **tags,
            })
        if expired:
            counts["past_deadline"] += 1
        elif "body" in job and key not in keys:
            keys.add(key)
            scorable.append((key, job))
    # Within --limit: jobs naming a --near place before the rest, newest first.
    scorable.sort(key=lambda pair: pair[1]["posted_date"] or "", reverse=True)
    scorable.sort(key=lambda pair: not places.names(pair[1]["location"]))
    chosen = scorable[:args.limit]

    to_score, run = [], []
    for number, (key, job) in enumerate(chosen, 1):
        path = out_dir / f"body-{number}.txt"
        write_atomic(path, body_text(job))
        row = {f: job[f] for f in ("title", "company", "location", "url", "deadline", "posted_date")}
        to_score.append({"key": key, **row, "guard": job["guard"], "body_file": str(path)})
        run.append({"key": key, **row, "body_file": str(path)})
    for key, job in reused:
        if key not in keys:
            keys.add(key)
            run.append({"key": key, **{f: job[f] for f in ("title", "company", "location", "url", "deadline")}})

    write_atomic(out_dir / "store.json", json.dumps(store, ensure_ascii=False, indent=1))
    write_atomic(out_dir / "run.json", json.dumps({"date": today.isoformat(), "jobs": run},
                                                  ensure_ascii=False, indent=1))
    summary = {
        "listed": counts["listed"], "dropped_by_location": sum(dropped.values()),
        "already_scored": len(reused), "in_tracker": counts["applied"], "skipped_or_expired": counts["closed"],
        "repeated_title": counts["repeated"], "past_deadline": counts["past_deadline"],
        "not_read_this_run": counts["unread"], "unreadable": len(unfetched),
        "new_to_store": len(store), "to_score": len(to_score), "deferred": len(scorable) - len(chosen),
    }
    print(json.dumps({
        "out_dir": str(out_dir), "store_file": str(out_dir / "store.json"), "companies": companies,
        "summary": summary, "dropped_locations": dict(dropped.most_common(40)),
        "to_score": to_score, "unreadable": unfetched[:20],
    }, ensure_ascii=False, indent=2))
    return 0 if any("error" not in c for c in companies) else 1


def cmd_detect(args) -> int:
    url = normalize_input(args.url)
    doc, fresh = load_cache(cache_path(url), url, args.today)
    if doc and fresh and not args.refresh:
        src, company = doc["source"], doc["company"]
    else:
        with tempfile.TemporaryDirectory(prefix="ats_feed.") as scratch:
            src = discover(Web(Path(scratch)), url)
        company = src.get("org")
    print(json.dumps({"url": url, "ats": src["ats"], "careers_url": src["careers_url"],
                      "endpoint": endpoint(src), "company": company}, ensure_ascii=False, indent=2))
    return 0


# --- report --------------------------------------------------------------

def cmd_report(args) -> int:
    """The table /list shows: this run's jobs, read back from the scored state."""
    out_dir = temp_dir(args.out_dir)
    try:
        run = json.loads((out_dir / "run.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise FeedError(f"no run to report in {out_dir}: run `jobs` first") from exc
    seen = load_state(args.state)[1] if args.state.exists() else {}
    today = args.today
    rows, below, excluded, unscored = [], 0, [], []
    for item in run["jobs"]:
        entry = seen.get(item["key"]) or {}
        base = {f: entry.get(f) or item.get(f) for f in ("title", "company", "location")}
        # The stored address is the posting the stored score belongs to.
        base.update(url=entry.get("url") or item.get("url"), body_file=item.get("body_file"))
        deadline = parse_iso(entry.get("deadline") or item.get("deadline"))
        if entry.get("status") == "expired" or (deadline and deadline < today):
            excluded.append({**base, "reason": "closed or past its deadline"})
            continue
        if entry.get("status") != "ranked":
            unscored.append(base)
            continue
        reasons, flags = [], []
        for field, name, note in (("location_verdict", "location", None),
                                  ("language_gate", "language", "language_note"),
                                  ("eligibility_gate", "eligibility", "eligibility_note")):
            text = f"{name}: {entry.get(note) or 'see posting'}" if note else f"{name}: outside your constraints"
            if entry.get(field) == "FAIL":
                reasons.append(text)
            elif entry.get(field) == "FLAG":
                flags.append(text if note else "location: check")
        if reasons:
            excluded.append({**base, "reason": "; ".join(reasons)})
            continue
        score = entry.get("rank_score", 0)
        if score < SHOW_FLOOR and not args.all:
            below += 1
            continue
        if entry.get("guard") not in (None, "clean"):
            flags.append(f"posting integrity: {entry['guard']}")
        rows.append({
            "label": LABELS[band(score)], "score": score, **base,
            "deadline": deadline.isoformat() if deadline else None,
            "urgent": bool(deadline and (deadline - today).days <= URGENT_DAYS),
            "scored_on": entry.get("rank_date"), "strengths": entry.get("strengths", []),
            "gaps": entry.get("gaps", []), "flags": flags,
        })
    rows.sort(key=lambda r: (r["score"], r["urgent"]), reverse=True)
    print(json.dumps({
        "rows": [{"number": n, **row} for n, row in enumerate(rows, 1)],
        "below_threshold": below, "excluded": excluded, "not_scored": unscored,
    }, ensure_ascii=False, indent=2))
    return 0


def main(argv=None) -> int:
    _force_utf8_output()
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--today", type=date.fromisoformat, default=date.today())
    common.add_argument("--refresh", action="store_true", help="ignore the cache and re-score")
    parser = argparse.ArgumentParser(prog="ats_feed.py", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    found = sub.add_parser("detect", parents=[common], help="find the careers page and job system")
    found.add_argument("url")
    found.set_defaults(func=cmd_detect)

    jobs = sub.add_parser("jobs", parents=[common], help="read, filter and dedupe every posting")
    jobs.add_argument("urls", nargs="+", metavar="url")
    jobs.add_argument("--json", action="store_true", help="output is JSON (the only format)")
    jobs.add_argument("--near", action="append", help="a place the candidate can work in (repeat)")
    jobs.add_argument("--broad", action="append", help="a wider region containing them (repeat)")
    jobs.add_argument("--remote", action="store_true", help="keep remote jobs")
    jobs.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="most jobs to score (default 30)")
    jobs.add_argument("--company", help="company name to record (one URL only)")
    jobs.add_argument("--out-dir", type=Path, help="temp directory for the run's files")
    jobs.set_defaults(func=cmd_jobs, state=STATE, tracker=TRACKER)

    report = sub.add_parser("report", parents=[common], help="the ranked table for a run")
    report.add_argument("--out-dir", type=Path, required=True)
    report.add_argument("--all", action="store_true", help="include jobs below the Good band")
    report.set_defaults(func=cmd_report, state=STATE)

    args = parser.parse_args(argv)
    if args.command == "jobs":
        if args.limit < 1:
            parser.error("--limit must be at least 1")
        if args.company and len(args.urls) > 1:
            parser.error("--company applies to a single URL")
    try:
        return args.func(args)
    except (FeedError, ValueError) as exc:
        print(f"ats_feed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
