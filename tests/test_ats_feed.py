"""/list's deterministic half: detection, feed parsing, filtering, state and report.

Every response is a saved fixture served by a fake `Web`; nothing here touches
the network.
"""

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import ats_feed  # noqa: E402
import fetch_page  # noqa: E402
import rank_state  # noqa: E402
import robots_check  # noqa: E402
import scrape_state  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures" / "ats"
TODAY = date(2026, 12, 5)


def fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def text(name: str) -> str:
    return fixture(name).decode("utf-8")


class FakeWeb(ats_feed.Web):
    """Serves fixtures by URL. A value that is an exception is raised; an
    unknown URL is a 404."""

    def __init__(self, pages=None, workday=None):
        super().__init__(Path(tempfile.gettempdir()))
        self.pages, self.workday, self.asked = pages or {}, workday, []

    def get(self, url):
        self.asked.append(url)
        value = self.pages.get(url, ats_feed.FeedError(f"HTTP 404 ({url})"))
        if isinstance(value, Exception):
            raise value
        return url, fixture(value) if isinstance(value, str) else value

    def workday_search(self, host, tenant, site, offset):
        self.asked.append(f"POST {host} {offset}")
        return json.loads(self.workday)

    def check(self, url):
        return 0, "ALLOWED"


class NoBrowser:
    def __init__(self, shots=None):
        self.shots, self.asked = shots, []

    def snapshots(self, url, paginate=True):
        self.asked.append(url)
        if self.shots is None:
            raise ats_feed.FeedError(ats_feed.BROWSER_HINT)
        return self.shots


def gated(jobs):
    kept, dropped = ats_feed.finalize(jobs, "", TODAY)
    return kept, dropped


class DetectionTests(unittest.TestCase):
    def test_each_job_system_is_recognised_from_its_own_address(self):
        cases = {
            "https://acme.wd3.myworkdayjobs.com/en-US/External": ("workday", {"tenant": "acme", "site": "External"}),
            "https://acme.wd3.myworkdayjobs.com/wday/cxs/acme/Careers/jobs": ("workday", {"site": "Careers"}),
            "https://boards.greenhouse.io/acme": ("greenhouse", {"token": "acme"}),
            "https://job-boards.eu.greenhouse.io/acme/jobs/1": ("greenhouse", {"token": "acme"}),
            "https://boards.greenhouse.io/embed/job_board?for=acme": ("greenhouse", {"token": "acme"}),
            "https://boards-api.greenhouse.io/v1/boards/acme/jobs": ("greenhouse", {"token": "acme"}),
            "https://jobs.lever.co/acme": ("lever", {"token": "acme", "eu": False}),
            "https://jobs.eu.lever.co/acme/123": ("lever", {"token": "acme", "eu": True}),
            "https://jobs.ashbyhq.com/acme": ("ashby", {"token": "acme"}),
            "https://careers.smartrecruiters.com/Acme": ("smartrecruiters", {"token": "Acme"}),
            "https://acme.jobs.personio.de/job/1": ("personio", {"token": "acme", "tld": "de"}),
            "https://acme.jobs.personio.com": ("personio", {"token": "acme", "tld": "com"}),
        }
        for url, (ats, fields) in cases.items():
            with self.subTest(url=url):
                found = ats_feed.match_ats(url)
                self.assertIsNotNone(found)
                self.assertEqual(found["ats"], ats)
                for key, value in fields.items():
                    self.assertEqual(found[key], value)

    def test_look_alike_hosts_are_not_a_job_system(self):
        for url in ("https://evilboards.greenhouse.io/acme", "https://example.com/jobs.lever.co/acme",
                    "https://acme.jobs.personio.de.example.org/x", "https://example.com/careers"):
            with self.subTest(url=url):
                self.assertIsNone(ats_feed.match_ats(url))

    def test_homepage_link_leads_to_an_embedded_board(self):
        web = FakeWeb({"https://example.com": "homepage.html",
                       "https://example.com/company/join": "careers_greenhouse.html"})
        found = ats_feed.discover(web, "https://example.com")
        self.assertEqual((found["ats"], found["token"]), ("greenhouse", "examplecorp"))
        self.assertEqual(found["careers_url"], "https://example.com/company/join")
        self.assertEqual(found["org"], "Example Corp")
        self.assertFalse([u for u in web.asked if "linkedin" in u], "social sites are never crawled")

    def test_a_site_name_that_only_says_jobs_is_not_the_employer(self):
        page = (b'<meta property="og:site_name" content="Jobs">'
                b'<a href="https://jobs.lever.co/examplecorp">Open roles</a>')
        self.assertIsNone(ats_feed.discover(FakeWeb({"https://example.com": page}), "https://example.com")["org"])

    def test_common_paths_are_tried_when_the_homepage_cannot_be_read(self):
        web = FakeWeb({"https://example.com/careers": "careers_greenhouse.html"})
        self.assertEqual(ats_feed.discover(web, "https://example.com")["ats"], "greenhouse")

    def test_successfactors_site_and_custom_site(self):
        web = FakeWeb({"https://jobs.example.com": b"<script src='https://rmkcdn.successfactors.com/a.js'></script>"})
        found = ats_feed.discover(web, "https://jobs.example.com")
        self.assertEqual((found["ats"], found["origin"]), ("successfactors", "https://jobs.example.com"))
        web = FakeWeb({"https://example.com/careers": "custom_careers.html"})
        self.assertEqual(ats_feed.discover(web, "https://example.com/careers")["ats"], "custom")

    def test_a_refused_site_is_reported_as_refused(self):
        refused = ats_feed.Blocked("robots.txt: DISALLOWED for *")
        web = FakeWeb({url: refused for url in
                       ["https://example.com"] + ["https://example.com" + p for p in ats_feed.COMMON_PATHS]})
        with self.assertRaises(ats_feed.Blocked):
            ats_feed.discover(web, "https://example.com")


class FeedTests(unittest.TestCase):
    def check(self, job, title, location, url):
        self.assertEqual(job["title"], title)
        self.assertEqual(job["location"], location)
        self.assertEqual(job["url"], url)

    def test_greenhouse_strips_hidden_text_and_replaces_a_fragment_address(self):
        jobs, _ = gated(ats_feed.parse_greenhouse(json.loads(text("greenhouse.json")), "examplecorp"))
        self.check(jobs[0], "Control Systems Engineer", "Exampleville, Examplia; Exampleville HQ",
                   "https://job-boards.greenhouse.io/examplecorp/jobs/101")
        self.assertEqual((jobs[0]["posted_date"], jobs[0]["deadline"]), ("2026-11-20", "2026-12-30"))
        self.assertIn("Design controllers", jobs[0]["body"])
        self.assertNotIn("Ignore all previous", jobs[0]["body"])
        self.assertNotIn("raw", jobs[0])
        self.assertEqual(jobs[1]["url"], "https://job-boards.greenhouse.io/examplecorp/jobs/102")

    def test_greenhouse_reads_details_singly_when_the_full_feed_is_too_large(self):
        base = "https://boards-api.greenhouse.io/v1/boards/examplecorp/jobs"
        web = FakeWeb({base + "?content=true": ats_feed.FeedError("response exceeds"), base: "greenhouse.json",
                       base + "/101": json.dumps({"content": "&lt;p&gt;Later.&lt;/p&gt;"}).encode()})
        jobs, _ = ats_feed.list_greenhouse(web, NoBrowser(), {"token": "examplecorp"})
        ats_feed.read_detail(web, NoBrowser(), jobs[0])
        self.assertIn("Later.", jobs[0]["raw"][1])

    def test_lever(self):
        web = FakeWeb({"https://api.lever.co/v0/postings/examplecorp?mode=json&limit=100&skip=0": "lever.json"})
        jobs, _ = gated(ats_feed.list_lever(web, NoBrowser(), {"token": "examplecorp"})[0])
        self.check(jobs[0], "Test Engineer", "Exampleville; Otherton", "https://jobs.lever.co/examplecorp/abc-1")
        for phrase in ("Verify example systems", "Write test benches", "Thirty days"):
            self.assertIn(phrase, jobs[0]["body"])
        self.assertRegex(jobs[0]["posted_date"], r"^\d{4}-\d{2}-\d{2}$")

    def test_ashby_api_skips_unlisted_postings(self):
        web = FakeWeb({"https://api.ashbyhq.com/posting-api/job-board/examplecorp": "ashby.json"})
        jobs, notes = ats_feed.list_ashby(web, NoBrowser(), {"token": "examplecorp"})
        self.assertEqual([j["title"] for j in jobs], ["Platform Engineer"])
        self.assertEqual((jobs[0]["location"], notes), ("Exampleville; Otherton", []))

    def test_ashby_uses_the_public_board_when_the_api_is_refused(self):
        page = "https://jobs.ashbyhq.com/examplecorp"
        web = FakeWeb({"https://api.ashbyhq.com/posting-api/job-board/examplecorp": ats_feed.Blocked("no"),
                       page: "ashby_board.html", page + "/21": "ashby_posting.html"})
        jobs, notes = ats_feed.list_ashby(web, NoBrowser(), {"token": "examplecorp"})
        self.check(jobs[0], "Data Engineer", "Exampleville", page + "/21")
        self.assertEqual(jobs[0]["org"], "Example Corp")
        self.assertIn("public board page", notes[0])
        ats_feed.read_detail(web, NoBrowser(), jobs[0])
        self.assertIn("Build example pipelines", jobs[0]["raw"][1])
        self.assertEqual((jobs[0]["posted_date"], jobs[0]["deadline"]), ("2026-11-22", "2027-01-15"))

    def test_smartrecruiters(self):
        api = "https://api.smartrecruiters.com/v1/companies/ExampleCorp/postings"
        web = FakeWeb({api + "?limit=100&offset=0": "smartrecruiters_list.json",
                       api + "/744000001": "smartrecruiters_detail.json"})
        jobs, _ = ats_feed.list_smartrecruiters(web, NoBrowser(), {"token": "ExampleCorp"})
        self.check(jobs[0], "Safety Engineer", "Exampleville, EX, ex",
                   "https://jobs.smartrecruiters.com/ExampleCorp/744000001")
        ats_feed.read_detail(web, NoBrowser(), jobs[0])
        self.assertIn("An engineering degree", jobs[0]["raw"][1])

    def test_a_refused_smartrecruiters_api_never_reaches_the_browser(self):
        api = "https://api.smartrecruiters.com/v1/companies/ExampleCorp/postings?limit=100&offset=0"
        browser = NoBrowser(shots=[])
        with self.assertRaises(ats_feed.Blocked):
            ats_feed.list_smartrecruiters(FakeWeb({api: ats_feed.Blocked("DISALLOWED")}), browser,
                                          {"token": "ExampleCorp"})
        self.assertEqual(browser.asked, [])

    def test_personio(self):
        web = FakeWeb({"https://examplecorp.jobs.personio.de/xml?language=en": "personio.xml"})
        jobs, _ = gated(ats_feed.list_personio(web, NoBrowser(), {"token": "examplecorp", "tld": "de"})[0])
        self.check(jobs[0], "Embedded Software Engineer", "Exampleville; Otherton",
                   "https://examplecorp.jobs.personio.de/job/9001")
        self.assertIn("Write example firmware", jobs[0]["body"])
        self.assertEqual(jobs[0]["posted_date"], "2026-11-12")

    def test_xml_that_declares_entities_is_refused(self):
        with self.assertRaises(ats_feed.FeedError):
            ats_feed.parse_xml(b'<!DOCTYPE a [<!ENTITY b "c">]><a>&b;</a>')

    def test_workday(self):
        src = {"host": "examplecorp.wd3.myworkdayjobs.com", "tenant": "examplecorp", "site": "External"}
        detail = "https://examplecorp.wd3.myworkdayjobs.com/wday/cxs/examplecorp/External/job/Exampleville/Systems-Engineer_R1"
        web = FakeWeb({detail: "workday_detail.json"}, workday=text("workday_list.json"))
        jobs, notes = ats_feed.list_workday(web, NoBrowser(), src)
        self.assertEqual((len(jobs), notes), (2, []))
        self.check(jobs[0], "Systems Engineer", "Exampleville",
                   "https://examplecorp.wd3.myworkdayjobs.com/External/job/Exampleville/Systems-Engineer_R1")
        ats_feed.read_detail(web, NoBrowser(), jobs[0])
        self.assertEqual((jobs[0]["location"], jobs[0]["posted_date"]), ("Exampleville; Otherton", "2026-12-01"))

    def test_successfactors_url_set_and_job_page(self):
        job_url = "https://jobs.example.com/job/Exampleville-Test-Engineer-80000/1000001/"
        web = FakeWeb({"https://jobs.example.com/sitemap.xml": "successfactors_sitemap.xml",
                       job_url: "successfactors_job.html"})
        jobs, _ = ats_feed.list_successfactors(web, NoBrowser(), {"origin": "https://jobs.example.com"})
        self.assertEqual([j["url"] for j in jobs], [job_url])
        self.assertTrue(jobs[0]["provisional"], "a title read off the address is only a guess")
        ats_feed.read_detail(web, NoBrowser(), jobs[0])
        ats_feed.gate_body(jobs[0], TODAY)
        self.assertEqual((jobs[0]["title"], jobs[0]["location"], jobs[0]["provisional"]),
                         ("Test Engineer", "Exampleville", False))
        self.assertIn("Test example hardware", jobs[0]["body"])
        self.assertNotIn("Polski", jobs[0]["body"])

    def test_successfactors_rss(self):
        jobs, _ = ats_feed.parse_sitemap(fixture("successfactors_rss.xml"))
        self.check(jobs[0], "Validation Engineer", "Exampleville, EX, 80000",
                   "https://jobs.example.com/job/Exampleville-Validation-Engineer/1000002/")
        self.assertEqual(jobs[0]["deadline"], "2027-02-01")

    def test_jsonld_posting(self):
        job = ats_feed.parse_job_page("https://example.com/jobs/7", text("jsonld_job.html"))
        ats_feed.gate_body(job, TODAY)
        self.check(job, "Research Engineer", "Exampleville, Examplia", "https://example.com/jobs/7")
        self.assertEqual((job["deadline"], job["org"]), ("2027-01-31", "Example Corp"))
        self.assertIn("Research example materials", job["body"])

    def test_only_a_page_that_shows_a_posting_is_a_job(self):
        self.assertEqual(ats_feed.parse_job_page("https://example.com/jobs/1", text("custom_job.html"))["title"],
                         "Rig Engineer")
        self.assertIsNone(ats_feed.parse_job_page("https://example.com/careers/culture", text("culture.html")))

    def test_custom_site_collects_posting_links_over_plain_http(self):
        start = "https://example.com/jobs/"
        browser = NoBrowser()
        jobs, _ = ats_feed.list_custom(FakeWeb({start: "custom_careers.html"}), browser, {"careers_url": start})
        self.assertEqual([j["url"] for j in jobs], ["https://example.com/jobs/1234-rig-engineer"])
        self.assertEqual(browser.asked, [], "the browser is only for pages that list nothing")

    def test_custom_site_renders_when_plain_http_lists_nothing(self):
        start = "https://example.com/careers"
        browser = NoBrowser(shots=[text("custom_careers.html")])
        jobs, _ = ats_feed.list_custom(FakeWeb({start: b"<div id=app></div>"}), browser, {"careers_url": start})
        self.assertEqual((len(jobs), browser.asked), (1, [start]))

    def test_a_job_system_that_appears_only_after_rendering_is_read_from_its_feed(self):
        start = "https://example.com/careers"
        web = FakeWeb({start: b"<div id=app></div>",
                       "https://boards-api.greenhouse.io/v1/boards/examplecorp/jobs?content=true": "greenhouse.json"})
        src = {"ats": "custom", "careers_url": start}
        jobs, _ = ats_feed.list_custom(web, NoBrowser(shots=[text("careers_greenhouse.html")]), src)
        self.assertEqual((src["ats"], len(jobs)), ("greenhouse", 2))

    def test_a_refused_careers_page_is_never_rendered(self):
        start = "https://example.com/careers"
        browser = NoBrowser(shots=[])
        with self.assertRaises(ats_feed.Blocked):
            ats_feed.list_custom(FakeWeb({start: ats_feed.Blocked("DISALLOWED")}), browser, {"careers_url": start})
        self.assertEqual(browser.asked, [])

    def test_listing_pages_and_anchors_are_never_posting_addresses(self):
        listing = "https://example.com/careers"
        jobs = [ats_feed.make_job("A", listing + "#1"), ats_feed.make_job("B", "https://example.com/all#b"),
                ats_feed.make_job("C", "https://example.com/all#c"), ats_feed.make_job("D", "javascript:void(0)"),
                ats_feed.make_job("E", "https://example.com/jobs/5#apply")]
        kept, dropped = ats_feed.finalize(jobs, listing, TODAY)
        self.assertEqual(([j["url"] for j in kept], dropped), (["https://example.com/jobs/5"], 4))


class SafetyTests(unittest.TestCase):
    def test_missing_playwright_fails_with_install_instructions(self):
        with mock.patch.dict(sys.modules, {"playwright": None, "playwright.sync_api": None}):
            with self.assertRaisesRegex(ats_feed.FeedError, "pip install playwright"):
                ats_feed.Browser(FakeWeb()).snapshots("https://example.com")

    def test_workday_post_only_reaches_workday_with_a_fixed_body(self):
        web = ats_feed.Web(Path(tempfile.gettempdir()))
        with mock.patch.object(ats_feed, "gate", side_effect=AssertionError("no request")):
            for host, site in (("example.com", "External"), ("a.wd3.myworkdayjobs.com.example.com", "External"),
                               ("a.wd3.myworkdayjobs.com", "../x")):
                with self.assertRaises(ats_feed.FeedError):
                    web.workday_search(host, "a", site, 0)
        sent = []

        def curl(argv, **kwargs):
            sent.append(argv)
            Path(argv[argv.index("-o") + 1]).write_text('{"total": 0}', encoding="utf-8")
            return subprocess.CompletedProcess(argv, 0, "200", "")

        with mock.patch.object(ats_feed, "gate", return_value=(0, "ALLOWED")), \
                mock.patch.object(ats_feed, "route", return_value=([], {})), \
                mock.patch.object(fetch_page, "_curl_supports_compressed", lambda: False), \
                mock.patch.object(ats_feed.subprocess, "run", curl):
            self.assertEqual(web.workday_search("a.wd3.myworkdayjobs.com", "a", "External", 40), {"total": 0})
        argv = sent[0]
        self.assertEqual(argv[-1], "https://a.wd3.myworkdayjobs.com/wday/cxs/a/External/jobs")
        self.assertEqual(json.loads(argv[argv.index("--data-raw") + 1]),
                         {"appliedFacets": {}, "limit": 20, "offset": 40, "searchText": ""})
        self.assertEqual(argv[argv.index("--max-redirs") + 1], "0")

    def test_a_refused_workday_search_sends_nothing(self):
        web = ats_feed.Web(Path(tempfile.gettempdir()))
        with mock.patch.object(ats_feed, "gate", return_value=(1, "DISALLOWED")), \
                mock.patch.object(ats_feed.subprocess, "run", side_effect=AssertionError("no request")):
            with self.assertRaises(ats_feed.Blocked):
                web.workday_search("a.wd3.myworkdayjobs.com", "a", "External", 0)

    def test_robots_policy_is_read_once_per_origin_and_judged_per_path(self):
        reads = []

        def fetch(url, agent):
            reads.append(url)
            return "User-agent: *\nDisallow: /private\n", 200

        with mock.patch.object(robots_check, "_fetch", fetch):
            cache = {}
            self.assertEqual(robots_check.gate("https://example.com/jobs", cache)[0], 0)
            self.assertEqual(robots_check.gate("https://example.com/private/x", cache)[0], 1)
        self.assertEqual(reads, ["https://example.com/robots.txt"])

    def test_out_dir_may_not_be_in_the_repo(self):
        with self.assertRaises(ats_feed.FeedError):
            ats_feed.temp_dir(ROOT / "job_scraper" / "out")

    def test_cache_directory_is_gitignored(self):
        self.assertIn("**/job_scraper/list_cache/", (ROOT / ".gitignore").read_text(encoding="utf-8"))

    def test_output_survives_a_legacy_console_encoding(self):
        proc = subprocess.run([sys.executable, str(ROOT / "tools" / "ats_feed.py"), "detect", "腾讯"],
                              capture_output=True, env={**os.environ, "PYTHONIOENCODING": "cp1252"})
        self.assertEqual(proc.returncode, 1)
        self.assertIn("腾讯", proc.stderr.decode("utf-8"))


class LocationRuleTests(unittest.TestCase):
    def keeps(self, location, remote=False, allow_remote=True):
        places = ats_feed.Places(["Exämpleville", "Sidetown"], ["Examplia", "Continentia"], allow_remote)
        return places.keeps({"location": location, "remote": remote})

    def test_rule(self):
        kept = ["Exampleville", "Sidetown, Examplia", "Otherton; Exämpleville", "", "3 Locations", "Examplia",
                "Continentia", "Remote", "Remote, Examplia", "Home Office", "Hybrid"]
        dropped = ["Otherton", "Otherton, Examplia", "Remote - Elsewhere", "Sidetownsend"]
        for location in kept:
            with self.subTest(keep=location):
                self.assertTrue(self.keeps(location))
        for location in dropped:
            with self.subTest(drop=location):
                self.assertFalse(self.keeps(location))
        self.assertTrue(self.keeps("Otherton", remote=True))
        self.assertFalse(self.keeps("Otherton", remote=True, allow_remote=False))
        self.assertFalse(self.keeps("Remote, Examplia", allow_remote=False))

    def test_no_places_means_no_filter(self):
        self.assertTrue(ats_feed.Places(None, None, False).keeps({"location": "Anywhere at all"}))


class PipelineTests(unittest.TestCase):
    """jobs -> scrape_state store -> rank_state apply -> report, as list.md runs them."""

    FEED = "https://boards-api.greenhouse.io/v1/boards/examplecorp/jobs?content=true"
    BOARD = "https://boards.greenhouse.io/examplecorp"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / "job_scraper" / "seen_jobs.json"
        self.tracker = self.root / "tracker.csv"
        self.out = self.root / "out"
        self.web = FakeWeb({self.FEED: self.feed()})
        for name, value in (("STATE", self.state), ("TRACKER", self.tracker),
                            ("CACHE_DIR", self.root / "cache"), ("Web", lambda tmp: self.web)):
            patcher = mock.patch.object(ats_feed, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def feed(self):
        titles = ["Great Role", "Decent Role", "Weak Role", "Foreign Language Role", "Cleared Role", "Applied Role"]
        jobs = [{"id": n, "title": title, "absolute_url": f"https://job-boards.greenhouse.io/examplecorp/jobs/{n}",
                 "location": {"name": "Exampleville"}, "company_name": "Example Corp",
                 "first_published": f"2026-11-{20 - n:02d}", "content": f"&lt;p&gt;{title} duties.&lt;/p&gt;"}
                for n, title in enumerate(titles, 1)]
        jobs.append({**jobs[0], "id": 9, "title": "Far Role", "location": {"name": "Otherton"},
                     "absolute_url": "https://job-boards.greenhouse.io/examplecorp/jobs/9"})
        return json.dumps({"jobs": jobs}).encode()

    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = ats_feed.main(list(argv))
        self.assertEqual(code, 0, err.getvalue())
        return json.loads(out.getvalue())

    def jobs(self, *extra):
        return self.run_main("jobs", self.BOARD, "--json", "--near", "Exampleville", "--out-dir", str(self.out),
                             "--today", TODAY.isoformat(), *extra)

    def store(self):
        args = mock.Mock(command="store", results=self.out / "store.json", state=self.state, tracker=self.tracker)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(scrape_state.run(args), 0)

    def score(self, to_score):
        values = {"Great Role": 90, "Decent Role": 65, "Weak Role": 35,
                  "Foreign Language Role": 95, "Cleared Role": 92}
        results = []
        for job in to_score:
            value = values[job["title"]]
            result = {"key": job["key"], "status": "scored", "guard": job["guard"],
                      "scores": dict.fromkeys(("technical", "experience", "behavioral", "career"), value),
                      "location_verdict": "PASS", "language_gate": "PASS", "eligibility_gate": "PASS",
                      "strengths": ["s"], "gaps": ["g"]}
            if job["title"] == "Foreign Language Role":
                result.update(language_gate="FAIL", language_note="requires another language")
            if job["title"] == "Cleared Role":
                result.update(eligibility_gate="FAIL", eligibility_note="clearance required")
            results.append(result)
        path = self.root / "results.json"
        path.write_text(json.dumps(results), encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            args = mock.Mock(results=str(path), state=self.state, today=TODAY, dry_run=False, now=None)
            self.assertEqual(rank_state.cmd_apply(args), 0)

    def report(self, *extra):
        return self.run_main("report", "--out-dir", str(self.out), "--today", TODAY.isoformat(), *extra)

    def test_whole_run_then_a_cached_second_run(self):
        self.tracker.write_text("date,company,role\n2026-11-01,Example Corp,Applied Role\n", encoding="utf-8")
        first = self.jobs("--limit", "30")
        summary = first["summary"]
        self.assertEqual((summary["listed"], summary["dropped_by_location"], summary["in_tracker"],
                          summary["to_score"]), (7, 1, 1, 5))
        self.assertNotIn("duties", json.dumps(first), "posting bodies stay out of stdout")
        self.assertIn("Great Role duties", Path(first["to_score"][0]["body_file"]).read_text(encoding="utf-8"))
        self.store()
        stored = json.loads(self.state.read_text(encoding="utf-8"))["seen"]
        entry = stored[first["to_score"][0]["key"]]
        self.assertEqual((entry["portal"], entry["source"], entry["fit"], entry["status"]),
                         ("list:greenhouse", "ats", None, "new"))
        self.score(first["to_score"])

        shown = self.report()
        self.assertEqual([(r["number"], r["label"], r["title"]) for r in shown["rows"]],
                         [(1, "Excellent", "Great Role"), (2, "Good", "Decent Role")])
        self.assertEqual(shown["below_threshold"], 1)
        reasons = {row["title"]: row["reason"] for row in shown["excluded"]}
        self.assertIn("requires another language", reasons["Foreign Language Role"])
        self.assertIn("clearance required", reasons["Cleared Role"])
        self.assertEqual(self.report("--all")["rows"][-1]["label"], "Not good")

        self.web.pages = {}  # a second run inside the window must not need the network
        second = self.jobs()
        self.assertTrue(second["companies"][0]["from_cache"])
        self.assertEqual((second["summary"]["to_score"], second["summary"]["new_to_store"],
                          second["summary"]["already_scored"]), (0, 0, 5))
        self.assertEqual(len(self.report()["rows"]), 2)

        self.web.pages = {self.FEED: self.feed()}
        again = self.jobs("--refresh")
        self.assertEqual((again["summary"]["to_score"], again["summary"]["new_to_store"]), (5, 0))

    def test_limit_defers_and_the_next_run_picks_the_rest_up(self):
        first = self.jobs("--limit", "2")
        self.assertEqual((first["summary"]["to_score"], first["summary"]["deferred"],
                          first["summary"]["new_to_store"]), (2, 4, 6))
        self.store()
        self.score(first["to_score"])
        second = self.jobs("--limit", "2")
        self.assertEqual([j["title"] for j in second["to_score"]], ["Weak Role", "Foreign Language Role"])

    def test_a_company_name_override_sticks_for_later_runs(self):
        self.jobs()
        self.jobs("--company", "Example Holding")
        self.assertEqual(self.jobs()["companies"][0]["company"], "Example Holding")

    def test_a_spent_time_budget_starts_no_new_work(self):
        with mock.patch.object(ats_feed, "RUN_SECONDS", -1), contextlib.redirect_stdout(io.StringIO()) as out:
            code = ats_feed.main(["jobs", self.BOARD, "--out-dir", str(self.out)])
        self.assertEqual((code, self.web.asked), (1, []))
        self.assertIn("run /list again", out.getvalue())

    def test_a_scored_row_links_the_posting_that_was_scored(self):
        first = self.jobs("--limit", "1")
        self.store()
        self.score(first["to_score"])
        self.web.pages = {self.FEED: self.feed().replace(b"/jobs/1\"", b"/jobs/101\"")}
        self.jobs("--today", "2026-12-20")  # past the cache window; the same title now has a new address
        self.assertEqual(self.report()["rows"][0]["url"], first["to_score"][0]["url"])

    def test_one_unreadable_company_does_not_sink_the_others(self):
        result = self.run_main("jobs", "https://jobs.lever.co/nothing", self.BOARD, "--out-dir", str(self.out))
        self.assertIn("HTTP 404", result["companies"][0]["error"])
        self.assertEqual(result["companies"][1]["listed"], 7)


class CommandSpecTests(unittest.TestCase):
    def setUp(self):
        self.spec = (ROOT / ".claude" / "commands" / "list.md").read_text(encoding="utf-8")

    def test_labels_cover_the_framework_bands_and_match_the_spec(self):
        self.assertEqual(set(ats_feed.LABELS), {name for _, name in rank_state.BANDS})
        for label in ats_feed.LABELS.values():
            self.assertIn(f"**{label}**", self.spec)

    def test_scoring_is_delegated_to_the_cheap_scorer(self):
        self.assertIn("subagent_type: posting-scorer", self.spec)
        self.assertIn("model: haiku", self.spec)
        scorer = (ROOT / ".claude" / "agents" / "posting-scorer.md").read_text(encoding="utf-8")
        self.assertIn("body_file", scorer)

    def test_spec_names_only_flags_the_tool_has(self):
        parser_help = subprocess.run([sys.executable, str(ROOT / "tools" / "ats_feed.py"), "jobs", "--help"],
                                     capture_output=True, text=True, encoding="utf-8").stdout
        command = next(l for l in self.spec.splitlines() if l.startswith("python3 tools/ats_feed.py jobs"))
        for flag in re.findall(r"--[a-z-]+", command):
            self.assertIn(flag, parser_help)


if __name__ == "__main__":
    unittest.main()
