"""
The dependency vulnerability scanner (scripts/scan_dependencies.py): the Cyber Defender's Step 1 of 3.

    cd backend; python -m unittest tests.test_scan_dependencies

No network: OSV is replaced by a fake session whose ``post`` returns scripted replies (sample records trimmed from real OSV answers for urllib3), and the pause between requests is set to 0. Groups:
  1. Parsing requirements.txt: comments, blank lines, version specifiers, extras, markers, options, odd and malformed lines.
  2. The OSV query: the request body (with and without a version), pagination, and every failure (timeout, bad status, bad JSON, retry).
  3. Extraction: the CVE id, severity, summary, affected and fixed versions.
  4. The report: the sections, the severity grouping, clean packages left out, and the honest "not scanned" section.
  5. The scan and the CLI: the pause, the progress lines, one package failing, a known-vulnerable old urllib3, exit codes.

What these tests cannot show: that live OSV answers as the fake does (the live run in the Step 1 report does that).
"""

import contextlib
import io
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = BACKEND_DIR / "scripts"
for _path in (BACKEND_DIR, SCRIPTS_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import requests  # noqa: E402

import scan_dependencies as sd  # noqa: E402

NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)

REQUIREMENTS = """# the backend's dependencies
fastapi==0.162.0

uvicorn==0.54.0   # the server
requests >= 2.0, < 3
pydantic[email]==2.14.3 ; python_version >= "3.9"
python-dotenv
-r other.txt
--index-url https://example.test/simple
git+https://example.test/pkg.git#egg=pkg
Some_Package==1.0.0
some-package==2.0.0
"""

# Trimmed from the real OSV answer for urllib3 1.26.4 (the fields the scanner reads, with real ids).
URLLIB3_HIGH = {
    "id": "GHSA-v845-jxx5-vc9f", "aliases": ["CVE-2023-43804", "PYSEC-2023-192"], "summary": "`Cookie` HTTP header isn't stripped on cross-origin redirects",
    "database_specific": {"severity": "HIGH"},
    "affected": [{"package": {"name": "urllib3", "ecosystem": "PyPI"}, "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "2.0.0"}, {"fixed": "2.0.6"}]},
                                                                                {"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "1.26.17"}]}]}],
}
URLLIB3_CRITICAL = {"id": "GHSA-crit-0001-aaaa", "aliases": ["CVE-2099-0001"], "summary": "Remote code execution", "database_specific": {"severity": "CRITICAL"},
                    "affected": [{"package": {"name": "urllib3"}, "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "1.26.5"}]}]}]}
URLLIB3_MODERATE = {"id": "GHSA-mod-0002-bbbb", "aliases": ["CVE-2099-0002"], "summary": "Header leak", "database_specific": {"severity": "MODERATE"},
                    "affected": [{"package": {"name": "urllib3"}, "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "1.0"}, {"fixed": "1.26.9"}]}]}]}
URLLIB3_UNRATED = {"id": "PYSEC-2021-108", "aliases": ["CVE-2021-33503"], "summary": "Catastrophic backtracking", "affected": [{"package": {"name": "urllib3"}, "versions": ["1.25.4", "1.25.5"]}]}


class FakeResponse:
    def __init__(self, payload=None, status=200, bad_json=False):
        self.status_code, self._payload, self._bad_json = status, payload if payload is not None else {}, bad_json

    def json(self):
        if self._bad_json:
            raise ValueError("not json")
        return self._payload


class FakeSession:
    """A stand-in for ``requests``: ``post`` plays back one scripted item per call (a response, or an exception to raise) and records every body sent."""

    def __init__(self, *script, default=None):
        self.script, self.default, self.bodies, self.urls = list(script), default, [], []

    def post(self, url, json=None, headers=None, timeout=None):
        self.urls.append(url)
        self.bodies.append(json)
        item = self.script.pop(0) if self.script else (self.default if self.default is not None else FakeResponse({}))
        if isinstance(item, Exception):
            raise item
        return item


def req(name="urllib3", version="1.26.4", line=1):
    return sd.Requirement(name=name, version=version, specifier=f"=={version}" if version else "", line=line)


class ParseRequirementsTests(unittest.TestCase):
    def setUp(self):
        self.reqs, self.bad = sd.parse_requirements(REQUIREMENTS)
        self.by_name = {r.name: r for r in self.reqs}

    def test_comments_blank_lines_options_and_urls_are_skipped_and_the_rest_read(self):
        self.assertEqual([r.name for r in self.reqs], ["fastapi", "uvicorn", "requests", "pydantic", "python-dotenv", "Some_Package"])
        self.assertEqual(self.bad, [])  # options and URLs name no PyPI package, but they are not "unreadable"

    def test_a_pinned_version_is_extracted(self):
        self.assertEqual((self.by_name["fastapi"].version, self.by_name["fastapi"].specifier), ("0.162.0", "==0.162.0"))
        self.assertEqual(self.by_name["uvicorn"].version, "0.54.0")  # the trailing comment is ignored

    def test_ranges_and_no_version_have_no_pinned_version(self):
        self.assertEqual((self.by_name["requests"].version, self.by_name["requests"].specifier), (None, ">=2.0,<3"))
        self.assertEqual((self.by_name["python-dotenv"].version, self.by_name["python-dotenv"].specifier), (None, ""))

    def test_extras_and_environment_markers_are_stripped(self):
        self.assertEqual((self.by_name["pydantic"].name, self.by_name["pydantic"].version), ("pydantic", "2.14.3"))

    def test_a_package_listed_twice_under_different_spellings_is_kept_once(self):
        self.assertIn("Some_Package", self.by_name)
        self.assertNotIn("some-package", self.by_name)
        self.assertEqual(self.by_name["Some_Package"].version, "1.0.0")  # the first one wins

    def test_line_numbers_are_kept(self):
        self.assertEqual(self.by_name["fastapi"].line, 2)

    def test_every_operator_is_understood(self):
        text = "a==1.0\nb>=1.0\nc<=2\nd~=1.4\ne!=1.5\nf>1\ng<3\nh===1.0\ni>=1,<2,!=1.5\n"
        reqs, bad = sd.parse_requirements(text)
        self.assertEqual((len(reqs), bad), (9, []))
        self.assertEqual({r.name: r.version for r in reqs}, {"a": "1.0", "b": None, "c": None, "d": None, "e": None, "f": None, "g": None, "h": "1.0", "i": None})

    def test_an_empty_or_comment_only_file_has_no_requirements(self):
        self.assertEqual(sd.parse_requirements(""), ([], []))
        self.assertEqual(sd.parse_requirements("# nothing\n\n   \n# at all\n"), ([], []))

    def test_windows_line_endings_and_a_trailing_backslash(self):
        reqs, bad = sd.parse_requirements("a==1.0\r\nb==2.0 \\\r\n")
        self.assertEqual(([r.name for r in reqs], bad), (["a", "b"], []))


class MalformedRequirementsTests(unittest.TestCase):
    def test_malformed_lines_are_listed_with_their_line_numbers_and_the_good_ones_still_read(self):
        text = "good==1.0\n==1.0\nbad pkg name==1.0\nalso-good>=2\nbroken==\nweird@@1.0\n"
        reqs, bad = sd.parse_requirements(text)
        self.assertEqual([r.name for r in reqs], ["good", "also-good"])
        self.assertEqual(len(bad), 4)
        self.assertTrue(bad[0].startswith("line 2:"))
        self.assertTrue(all("line" in b for b in bad))

    def test_binary_looking_garbage_never_raises(self):
        reqs, bad = sd.parse_requirements("\x00\x01\x02\n\U0001f600\n" + "x" * 5000)
        self.assertIsInstance(reqs, list)
        self.assertIsInstance(bad, list)

    def test_an_unreadable_line_is_reported_in_the_report_not_hidden(self):
        reqs, bad = sd.parse_requirements("good==1.0\n==oops\n")
        report = sd.render_report(sd.ScanResult([sd.PackageResult(reqs[0])], skipped_lines=bad), generated=NOW)
        self.assertIn("## Not Scanned", report)
        self.assertIn("line 2", report)


class QueryOsvTests(unittest.TestCase):
    def test_the_request_is_the_documented_post_with_the_package_and_ecosystem(self):
        session = FakeSession(FakeResponse({"vulns": [URLLIB3_HIGH]}))
        records = sd.query_osv(req(version=None), session)
        self.assertEqual(session.urls, ["https://api.osv.dev/v1/query"])
        self.assertEqual(session.bodies[0], {"package": {"name": "urllib3", "ecosystem": "PyPI"}})
        self.assertEqual(records, [URLLIB3_HIGH])

    def test_a_pinned_version_is_sent_so_only_its_own_vulnerabilities_come_back(self):
        session = FakeSession(FakeResponse({}))
        sd.query_osv(req(version="1.26.4"), session)
        self.assertEqual(session.bodies[0], {"package": {"name": "urllib3", "ecosystem": "PyPI"}, "version": "1.26.4"})

    def test_the_name_is_sent_in_osvs_normalised_form(self):
        session = FakeSession(FakeResponse({}))
        sd.query_osv(req(name="Python_Docx", version=None), session)
        self.assertEqual(session.bodies[0]["package"]["name"], "python-docx")

    def test_no_vulnerabilities_is_an_empty_list(self):
        self.assertEqual(sd.query_osv(req(), FakeSession(FakeResponse({}))), [])
        self.assertEqual(sd.query_osv(req(), FakeSession(FakeResponse({"vulns": None}))), [])

    def test_a_next_page_token_is_followed(self):
        session = FakeSession(FakeResponse({"vulns": [URLLIB3_HIGH], "next_page_token": "tok"}), FakeResponse({"vulns": [URLLIB3_CRITICAL]}))
        self.assertEqual(len(sd.query_osv(req(), session)), 2)
        self.assertEqual(session.bodies[1]["page_token"], "tok")

    def test_pagination_is_bounded(self):
        session = FakeSession(default=FakeResponse({"vulns": [], "next_page_token": "again"}))
        sd.query_osv(req(), session)
        self.assertEqual(len(session.bodies), sd.MAX_PAGES)


class QueryFailureTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(sd.time, "sleep")
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_timeout_is_retried_once_then_succeeds(self):
        session = FakeSession(requests.Timeout("slow"), FakeResponse({"vulns": [URLLIB3_HIGH]}))
        self.assertEqual(len(sd.query_osv(req(), session)), 1)
        self.assertEqual(len(session.bodies), 2)

    def test_a_persistent_failure_raises_osverror_with_only_the_type(self):
        for exc, expected in ((requests.Timeout("secret"), "Timeout"), (requests.ConnectionError("secret"), "ConnectionError"), (requests.RequestException("secret"), "RequestException")):
            with self.subTest(exc=expected):
                with self.assertRaises(sd.OSVError) as caught:
                    sd.query_osv(req(), FakeSession(exc, exc))
                self.assertEqual(str(caught.exception), expected)

    def test_a_5xx_and_a_429_are_retried_but_other_statuses_are_not(self):
        session = FakeSession(FakeResponse(status=503), FakeResponse({"vulns": []}))
        self.assertEqual(sd.query_osv(req(), session), [])
        self.assertEqual(len(session.bodies), 2)
        session = FakeSession(FakeResponse(status=404), FakeResponse({"vulns": []}))
        with self.assertRaises(sd.OSVError) as caught:
            sd.query_osv(req(), session)
        self.assertEqual((str(caught.exception), len(session.bodies)), ("HTTP 404", 1))
        with self.assertRaises(sd.OSVError) as caught:
            sd.query_osv(req(), FakeSession(FakeResponse(status=429), FakeResponse(status=429)))
        self.assertEqual(str(caught.exception), "HTTP 429")

    def test_a_reply_that_is_not_json_or_not_an_object_is_an_error(self):
        with self.assertRaises(sd.OSVError):
            sd.query_osv(req(), FakeSession(FakeResponse(bad_json=True)))
        with self.assertRaises(sd.OSVError):
            sd.query_osv(req(), FakeSession(FakeResponse(["not", "an", "object"])))


class ExtractionTests(unittest.TestCase):
    def test_the_cve_id_severity_summary_affected_and_fixed_are_extracted(self):
        v = sd.extract(URLLIB3_HIGH, "urllib3")
        self.assertEqual((v.id, v.cve, v.severity), ("GHSA-v845-jxx5-vc9f", "CVE-2023-43804", "HIGH"))
        self.assertEqual(v.summary, "`Cookie` HTTP header isn't stripped on cross-origin redirects")
        self.assertEqual(v.fixed, ("2.0.6", "1.26.17"))
        self.assertEqual(v.affected, "from 2.0.0 before 2.0.6; all versions before 1.26.17")

    def test_severity_labels_map_to_the_four_levels_and_moderate_is_medium(self):
        for label, expected in (("CRITICAL", "CRITICAL"), ("high", "HIGH"), ("MODERATE", "MEDIUM"), ("Medium", "MEDIUM"), ("LOW", "LOW")):
            self.assertEqual(sd.severity_of({"database_specific": {"severity": label}}), expected)

    def test_an_advisory_with_no_label_is_unknown_not_guessed(self):
        self.assertEqual(sd.severity_of(URLLIB3_UNRATED), "UNKNOWN")
        self.assertEqual(sd.severity_of({"severity": [{"type": "CVSS_V3", "score": "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H"}]}), "UNKNOWN")  # a vector is not turned into a label
        self.assertEqual(sd.severity_of({"database_specific": {"severity": "WEIRD"}}), "UNKNOWN")

    def test_without_a_cve_alias_the_advisory_id_is_used(self):
        self.assertEqual(sd.extract({"id": "GHSA-aaaa-bbbb-cccc", "aliases": ["PYSEC-1"]}, "x").cve, "GHSA-aaaa-bbbb-cccc")
        self.assertEqual(sd.extract({"id": "CVE-2020-1"}, "x").cve, "CVE-2020-1")

    def test_a_record_with_no_fix_says_so(self):
        record = {"id": "X-1", "affected": [{"package": {"name": "p"}, "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "1.2"}]}]}]}
        v = sd.extract(record, "p")
        self.assertEqual((v.fixed, v.affected), ((), "from 1.2, no fix published"))

    def test_last_affected_and_listed_versions_are_described(self):
        record = {"id": "X-2", "affected": [{"package": {"name": "p"}, "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "1.0"}, {"last_affected": "1.4"}]}]}]}
        self.assertEqual(sd.affected_text(record, "p"), "from 1.0 up to and including 1.4")
        listed = {"affected": [{"versions": [f"1.{n}" for n in range(12)]}]}
        self.assertEqual(sd.affected_text(listed, "p"), "1.0, 1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 1.7 and 4 more")
        self.assertEqual(sd.affected_text({}, "p"), "not stated")

    def test_a_long_summary_is_cut_and_a_missing_one_falls_back_to_the_details(self):
        long = sd.extract({"id": "X", "summary": "word " * 200}, "p").summary
        self.assertTrue(long.endswith("..."))
        self.assertLessEqual(len(long), sd.MAX_SUMMARY_CHARS + 3)
        self.assertEqual(sd.extract({"id": "X", "details": "From the details."}, "p").summary, "From the details.")
        self.assertEqual(sd.extract({"id": "X"}, "p").summary, "No summary published.")

    def test_withdrawn_and_idless_records_are_dropped_and_duplicates_kept_once_worst_first(self):
        records = [URLLIB3_MODERATE, {**URLLIB3_HIGH, "withdrawn": "2024-01-01"}, URLLIB3_CRITICAL, URLLIB3_CRITICAL, {"summary": "no id"}, URLLIB3_UNRATED]
        found = sd.vulnerabilities_of(records, "urllib3")
        self.assertEqual([v.severity for v in found], ["CRITICAL", "MEDIUM", "UNKNOWN"])


class ReportTests(unittest.TestCase):
    CRIT, HIGH, LOW = "## Critical Vulnerabilities (immediate action required)", "## High Severity (should fix soon)", "## Medium/Low Severity (plan to fix)"

    def result(self):
        return sd.ScanResult([
            sd.PackageResult(req("urllib3", "1.26.4"), sd.vulnerabilities_of([URLLIB3_CRITICAL, URLLIB3_HIGH, URLLIB3_MODERATE, URLLIB3_UNRATED], "urllib3")),
            sd.PackageResult(req("fastapi", "0.162.0")),  # clean: must not appear
            sd.PackageResult(req("requests", None)),
        ])

    def report(self, result=None, **kwargs):
        return sd.render_report(result or self.result(), generated=NOW, **kwargs)

    def section(self, report, heading):
        return report.split(heading)[1].split("\n## ")[0]

    def test_the_sections_are_in_the_agreed_order(self):
        headings = [line for line in self.report().splitlines() if line.startswith("## ")]
        self.assertEqual(headings, [self.CRIT, self.HIGH, self.LOW, "## Summary"])
        self.assertTrue(self.report().startswith("# Dependency Vulnerability Report"))
        self.assertTrue(self.report().endswith("\n"))

    def test_each_vulnerability_is_under_its_severity(self):
        report = self.report()
        critical, high, low = (self.section(report, h) for h in (self.CRIT, self.HIGH, self.LOW))
        self.assertIn("CVE-2099-0001", critical)
        self.assertNotIn("CVE-2023-43804", critical)
        self.assertIn("CVE-2023-43804", high)
        self.assertIn("CVE-2099-0002", low)
        self.assertIn("CVE-2021-33503", low)  # an unrated advisory is listed with the medium/low group, not dropped
        self.assertIn("carry no severity rating", report)

    def test_a_vulnerability_block_has_the_agreed_fields(self):
        high = self.section(self.report(), self.HIGH)
        self.assertIn("#### urllib3 1.26.4: CVE-2023-43804 (GHSA-v845-jxx5-vc9f)", high)
        self.assertIn("- **Severity:** HIGH", high)
        self.assertIn("- **Summary:** `Cookie` HTTP header isn't stripped on cross-origin redirects", high)
        self.assertIn("- **Affected versions:** from 2.0.0 before 2.0.6; all versions before 1.26.17", high)
        self.assertIn("- **Fixed in:** 2.0.6, 1.26.17", high)

    def test_a_package_with_no_vulnerabilities_is_not_in_the_report_body(self):
        body = self.report().split("## Summary")[0]
        self.assertNotIn("fastapi", body)
        self.assertNotIn("requests", body)

    def test_the_summary_counts_are_right(self):
        summary = self.section(self.report(), "## Summary")
        self.assertIn("**Packages scanned:** 3 of 3", summary)
        self.assertIn("**Packages with vulnerabilities:** 1", summary)
        self.assertIn("**Total vulnerabilities found:** 4", summary)
        self.assertIn("Critical: 1, High: 1, Medium: 1, Low: 0, Unrated: 1", summary)

    def test_unpinned_packages_are_named_with_the_caveat(self):
        self.assertIn("Not pinned to one version (1):** requests", self.report())

    def test_an_empty_severity_group_says_none_found(self):
        report = self.report(sd.ScanResult([sd.PackageResult(req("urllib3"), sd.vulnerabilities_of([URLLIB3_HIGH], "urllib3"))]))
        self.assertIn("_None found._", self.section(report, self.CRIT))
        self.assertIn("_None found._", self.section(report, self.LOW))

    def test_a_clean_scan_is_still_a_valid_report(self):
        report = self.report(sd.ScanResult([sd.PackageResult(req("fastapi", "0.162.0")), sd.PackageResult(req("uvicorn", "0.54.0"))]))
        self.assertIn("**Total vulnerabilities found:** 0", report)
        self.assertIn("No known vulnerabilities were found in the packages scanned", report)
        self.assertEqual(report.count("_None found._"), 3)

    def test_a_package_that_could_not_be_scanned_is_listed_never_called_clean(self):
        report = self.report(sd.ScanResult([sd.PackageResult(req("fastapi", "0.162.0")), sd.PackageResult(req("uvicorn", "0.54.0"), error="Timeout")]))
        self.assertIn("## Not Scanned", report)
        self.assertIn("`uvicorn`: OSV could not be queried (Timeout)", report)
        self.assertIn("**Packages scanned:** 1 of 2", report)
        self.assertNotIn("No known vulnerabilities were found", report)


class ScanTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(sd.time, "sleep")
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)
        self.logs = []

    def scan(self, session, requirements, **kwargs):
        with mock.patch.object(sd.logger, "error"):
            return sd.scan(requirements, session=session, log=self.logs.append, **kwargs)

    def test_an_old_urllib3_is_reported_with_its_cves_severities_and_fixes(self):
        """A known-vulnerable package: urllib3 1.26.4 (the OSV answer, trimmed to four real-shaped records)."""
        session = FakeSession(FakeResponse({"vulns": [URLLIB3_HIGH, URLLIB3_CRITICAL, URLLIB3_MODERATE, URLLIB3_UNRATED]}))
        result = self.scan(session, [req("urllib3", "1.26.4")])
        self.assertEqual(session.bodies[0], {"package": {"name": "urllib3", "ecosystem": "PyPI"}, "version": "1.26.4"})
        found = result.results[0].vulnerabilities
        self.assertEqual([(v.severity, v.cve) for v in found], [("CRITICAL", "CVE-2099-0001"), ("HIGH", "CVE-2023-43804"), ("MEDIUM", "CVE-2099-0002"), ("UNKNOWN", "CVE-2021-33503")])
        report = sd.render_report(result, generated=NOW)
        self.assertIn("1.26.17", report)
        self.assertIn("**Total vulnerabilities found:** 4", report)

    def test_every_package_is_queried_once_in_order(self):
        session = FakeSession()
        result = self.scan(session, [req(f"pkg{n}", "1.0", line=n) for n in range(7)])
        self.assertEqual([b["package"]["name"] for b in session.bodies], [f"pkg{n}" for n in range(7)])
        self.assertEqual((len(result.scanned), len(result.failed)), (7, 0))

    def test_a_pause_follows_every_request_but_the_last_one(self):
        self.scan(FakeSession(), [req(f"p{n}") for n in range(4)])
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [0.1, 0.1, 0.1])
        self.assertEqual(sd.REQUEST_DELAY_SECONDS, 0.1)

    def test_progress_is_printed_every_five_packages(self):
        self.scan(FakeSession(), [req(f"p{n}") for n in range(12)])
        self.assertEqual([line for line in self.logs if "progress" in line], ["  progress: 5/12 packages scanned, 0 vulnerabilities so far", "  progress: 10/12 packages scanned, 0 vulnerabilities so far"])

    def test_an_unreachable_osv_is_logged_and_the_scan_continues_with_the_other_packages(self):
        session = FakeSession(FakeResponse({}), requests.ConnectionError("down"), requests.ConnectionError("down"), FakeResponse({"vulns": [URLLIB3_HIGH]}))
        with mock.patch.object(sd.logger, "error") as error:
            result = sd.scan([req("a"), req("b"), req("urllib3")], session=session, log=self.logs.append)
        self.assertEqual([bool(r.error) for r in result.results], [False, True, False])
        self.assertEqual(result.results[1].error, "ConnectionError")
        self.assertEqual(len(result.results[2].vulnerabilities), 1)  # the package after the failure was still scanned
        error.assert_called_once()
        self.assertIn("continuing with the other packages", error.call_args.args[0])
        self.assertNotIn("down", str(error.call_args))  # the type, never the message

    def test_an_unexpected_error_on_one_package_never_stops_the_scan(self):
        with mock.patch.object(sd, "vulnerabilities_of", side_effect=[RuntimeError("bug"), []]):
            result = self.scan(FakeSession(FakeResponse({"vulns": [URLLIB3_HIGH]})), [req("a"), req("b")])
        self.assertEqual([r.error for r in result.results], ["RuntimeError", ""])

    def test_a_package_with_no_version_is_scanned_by_name_alone(self):
        session = FakeSession()
        self.scan(session, [req("requests", None)])
        self.assertEqual(session.bodies[0], {"package": {"name": "requests", "ecosystem": "PyPI"}})

    def test_the_pause_can_be_switched_off_for_tests(self):
        self.scan(FakeSession(), [req("a"), req("b")], delay=0)
        self.sleep.assert_not_called()


class CliTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(sd.time, "sleep")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def run_main(self, text, session):
        requirements = self.dir / "requirements.txt"
        if text is not None:
            requirements.write_text(text, encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        argv = ["--requirements", str(requirements), "--output", str(self.dir / "report.md")]
        with mock.patch.object(sd.requests, "post", session.post), mock.patch.object(sd.logger, "error"), mock.patch.object(sd.logger, "warning"), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = sd.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_a_scan_writes_the_report_and_exits_zero(self):
        code, out, _ = self.run_main("urllib3==1.26.4\nfastapi==0.162.0\n", FakeSession(FakeResponse({"vulns": [URLLIB3_HIGH]}), FakeResponse({})))
        self.assertEqual(code, 0)
        report = (self.dir / "report.md").read_text(encoding="utf-8")
        self.assertIn("CVE-2023-43804", report)
        self.assertNotIn("fastapi", report.split("## Summary")[0])
        self.assertIn("Scanned 2 of 2 package(s): 1 vulnerability found", out)

    def test_a_clean_scan_still_writes_a_report(self):
        code, _, _ = self.run_main("fastapi==0.162.0\n", FakeSession())
        self.assertEqual(code, 0)
        self.assertIn("No known vulnerabilities", (self.dir / "report.md").read_text(encoding="utf-8"))

    def test_an_osv_failure_is_exit_1_and_the_report_says_which_package_was_not_scanned(self):
        code, _, err = self.run_main("a==1.0\nb==2.0\n", FakeSession(requests.Timeout("x"), requests.Timeout("x"), FakeResponse({})))
        self.assertEqual(code, 1)
        self.assertIn("could not scan a: Timeout", err)
        report = (self.dir / "report.md").read_text(encoding="utf-8")
        self.assertIn("`a`: OSV could not be queried (Timeout)", report)
        self.assertIn("**Packages scanned:** 1 of 2", report)

    def test_a_malformed_line_is_skipped_reported_and_exit_1_while_the_rest_is_scanned(self):
        session = FakeSession()
        code, _, _ = self.run_main("good==1.0\n==oops\n", session)
        self.assertEqual((code, len(session.bodies)), (1, 1))
        self.assertIn("line 2", (self.dir / "report.md").read_text(encoding="utf-8"))

    def test_a_missing_or_empty_requirements_file_is_exit_2_and_nothing_is_queried(self):
        session = FakeSession()
        code, _, err = self.run_main(None, session)
        self.assertEqual(code, 2)
        self.assertIn("Cannot read", err)
        code, _, err = self.run_main("# only a comment\n", session)
        self.assertEqual(code, 2)
        self.assertIn("No package requirements", err)
        self.assertEqual(session.bodies, [])

    def test_an_unwritable_output_is_exit_1(self):
        requirements = self.dir / "requirements.txt"
        requirements.write_text("a==1.0\n", encoding="utf-8")
        err = io.StringIO()
        with mock.patch.object(sd.requests, "post", FakeSession().post), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = sd.main(["--requirements", str(requirements), "--output", str(self.dir)])  # a directory, not a file
        self.assertEqual(code, 1)
        self.assertIn("Cannot save the report", err.getvalue())

    def test_the_defaults_are_backend_requirements_and_dependency_report_md(self):
        args = sd.build_parser().parse_args([])
        self.assertEqual((args.requirements, args.output), (BACKEND_DIR / "requirements.txt", Path("dependency_report.md")))

    def test_the_real_requirements_file_parses_with_nothing_unreadable(self):
        reqs, bad = sd.parse_requirements((BACKEND_DIR / "requirements.txt").read_text(encoding="utf-8"))
        self.assertEqual(bad, [])
        self.assertGreaterEqual(len(reqs), 10)
        self.assertTrue(all(r.version for r in reqs))  # the project pins every dependency


if __name__ == "__main__":
    unittest.main()
