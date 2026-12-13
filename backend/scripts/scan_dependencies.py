"""
The DEPENDENCY VULNERABILITY SCANNER (Cyber Defender, Step 1 of 3): which packages in requirements.txt have known vulnerabilities?

    cd backend; python scripts/scan_dependencies.py [--requirements requirements.txt] [--output report.md]

FLOW. Parse requirements.txt, ask OSV (https://api.osv.dev/v1/query, free, no key) about each package, and write a Markdown report: Critical, High, Medium/Low, then a Summary. A package with no
vulnerabilities is not listed. Every request is followed by REQUEST_DELAY_SECONDS of sleep, and progress is printed every PROGRESS_EVERY packages.

THE QUERY. A package pinned with ``==`` is asked about THAT VERSION (the body gains ``"version"``): without it OSV answers with every vulnerability the package ever had, most of them long fixed in the
version in use. A package with no pin (``>=``, ``~=``, no version at all) can only be asked by name, so the report says its findings may include ones its installed version already has fixed.

WHAT IS EXTRACTED per vulnerability: the CVE id (from the aliases; else the advisory's own id), the severity, the summary, the affected ranges and the fixed versions. The severity is the label the advisory
carries (GitHub's CRITICAL/HIGH/MODERATE/LOW, MODERATE read as MEDIUM). An advisory with no label (many PYSEC entries) is UNKNOWN and listed, unrated, with the Medium/Low group: it is NOT guessed, and
NOT dropped. LIMIT: a CVSS score is not computed from a vector.

FAILURES NEVER HIDE A PACKAGE. If OSV cannot be reached for one package (after one retry) the error is logged and the scan goes on with the others; the report then lists every package that could NOT be
scanned, in its own section, so "no vulnerabilities" is never claimed for a package nobody checked. A line of requirements.txt that cannot be read is skipped, logged and listed the same way.

Exit code: 0 the scan finished and every package was checked, 1 some package could not be checked, 2 the requirements file is missing or an argument is bad. Findings do not change the exit code: the report is the result.
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import requests

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

logger = logging.getLogger("scan_dependencies")

OSV_URL = "https://api.osv.dev/v1/query"
ECOSYSTEM = "PyPI"
USER_AGENT = "century-aqua-ai-dependency-scanner"
REQUEST_TIMEOUT_SECONDS = 30
REQUEST_DELAY_SECONDS = 0.1  # be respectful: a pause after every request
ATTEMPTS = 2  # one try and one retry on a timeout, a dropped connection, a 429 or a 5xx
RETRY_PAUSE_SECONDS = 2.0
MAX_PAGES = 20  # OSV can paginate; a bound so one package cannot loop forever
PROGRESS_EVERY = 5
DEFAULT_REQUIREMENTS = BACKEND_DIR / "requirements.txt"
DEFAULT_OUTPUT = "dependency_report.md"
MAX_SUMMARY_CHARS = 300
MAX_VERSIONS_LISTED = 8
SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "UNKNOWN")
_LABELS = {"CRITICAL": "CRITICAL", "HIGH": "HIGH", "MODERATE": "MEDIUM", "MEDIUM": "MEDIUM", "LOW": "LOW"}

_NAME = re.compile(r"^([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)\s*(\[[^\]]*\])?\s*(.*)$")
_PIN = re.compile(r"^===?\s*([A-Za-z0-9][A-Za-z0-9._+!-]*)$")
_SPEC = re.compile(r"^(?:(?:===|==|~=|!=|<=|>=|<|>)\s*[A-Za-z0-9][A-Za-z0-9._*+!-]*\s*,?\s*)+$")


class OSVError(Exception):
    """OSV could not answer for one package. The message carries only the exception type or the HTTP status, never a response body."""


@dataclass(frozen=True)
class Requirement:
    name: str  # as written in the file
    version: str | None  # the exact version when pinned with ==, else None
    specifier: str  # what followed the name ("==1.2.3", ">=1.0,<2", or "")
    line: int


@dataclass(frozen=True)
class Vulnerability:
    id: str  # the advisory's own id (GHSA-..., PYSEC-...)
    cve: str  # the CVE id when the advisory has one, else the id
    severity: str  # one of SEVERITIES
    summary: str
    affected: str  # the affected versions, in words
    fixed: tuple[str, ...]


@dataclass
class PackageResult:
    requirement: Requirement
    vulnerabilities: list[Vulnerability] = field(default_factory=list)
    error: str = ""  # why it could not be scanned; empty when it was


@dataclass
class ScanResult:
    results: list[PackageResult] = field(default_factory=list)
    skipped_lines: list[str] = field(default_factory=list)  # "line 4: ..." for every line that could not be read

    @property
    def scanned(self) -> list[PackageResult]:
        return [r for r in self.results if not r.error]

    @property
    def failed(self) -> list[PackageResult]:
        return [r for r in self.results if r.error]


def normalize_name(name: str) -> str:
    """The PEP 503 form of a package name (lower case, runs of - _ . become one -): what OSV indexes PyPI under."""
    return re.sub(r"[-_.]+", "-", name).lower()


# ---------------------------------------------------------------------------------------------------- requirements.txt
def parse_requirements(text: str) -> tuple[list[Requirement], list[str]]:
    """
    (the requirements, the lines that could not be read) from the text of a requirements.txt. Pure.

    Handled: comments (a whole line or after `` #``), blank lines, extras (``pkg[extra]==1.0``), environment markers (``; python_version < "3.9"``), version ranges, several specifiers, a package with no
    version, a trailing backslash. Skipped, and NOT counted as unreadable: pip options (``-r``, ``--index-url``...), URLs and local paths (they name no PyPI package). Anything else that is not a valid
    requirement is listed as unreadable with its line number. A package listed twice is kept once, the first time.
    """
    requirements: list[Requirement] = []
    unreadable: list[str] = []
    seen: set[str] = set()
    for number, raw in enumerate(text.splitlines(), start=1):
        line = re.sub(r"(^|\s)#.*$", "", raw).strip().rstrip("\\").strip()
        if not line or line.startswith("-") or "://" in line or line.startswith((".", "/", "~")):
            continue
        line = line.split(";", 1)[0].strip()  # an environment marker is not a version
        match = _NAME.match(line)
        if not match:
            unreadable.append(f"line {number}: {raw.strip()[:80]!r} is not a package requirement")
            continue
        name, _, rest = match.group(1), match.group(2), match.group(3).strip()
        if rest and not _SPEC.match(rest):
            unreadable.append(f"line {number}: {raw.strip()[:80]!r} has a version specifier that cannot be read")
            continue
        key = normalize_name(name)
        if key in seen:
            continue
        seen.add(key)
        pinned = _PIN.match(rest)
        requirements.append(Requirement(name=name, version=pinned.group(1) if pinned else None, specifier=rest.replace(" ", ""), line=number))
    return requirements, unreadable


# ---------------------------------------------------------------------------------------------------- OSV
def _post(body: dict[str, Any], session: Any) -> dict[str, Any]:
    """One OSV request, with one retry on a timeout, a dropped connection, a 429 or a 5xx. Raises OSVError (type or status only) when it still fails."""
    for attempt in range(ATTEMPTS):
        try:
            response = session.post(OSV_URL, json=body, headers={"User-Agent": USER_AGENT}, timeout=REQUEST_TIMEOUT_SECONDS)
            if response.status_code == 429 or response.status_code >= 500:
                raise OSVError(f"HTTP {response.status_code}")
            if response.status_code != 200:
                raise OSVError(f"HTTP {response.status_code}")
            data = response.json()
            if not isinstance(data, dict):
                raise OSVError("an unexpected reply")
            return data
        except OSVError as exc:
            retry = str(exc) == "HTTP 429" or str(exc).startswith("HTTP 5")  # a 4xx other than 429 will not change on a second try
            if not retry or attempt + 1 >= ATTEMPTS:
                raise
        except (requests.Timeout, requests.ConnectionError) as exc:
            if attempt + 1 >= ATTEMPTS:
                raise OSVError(type(exc).__name__) from exc
        except (requests.RequestException, ValueError) as exc:  # ValueError: the body was not JSON
            raise OSVError(type(exc).__name__) from exc
        time.sleep(RETRY_PAUSE_SECONDS)
    raise OSVError("no reply")  # unreachable: the loop returns or raises


def query_osv(requirement: Requirement, session: Any = None) -> list[dict[str, Any]]:
    """
    The raw OSV vulnerability records for one package: POST {"package": {"name", "ecosystem": "PyPI"}} (plus "version" when the requirement is pinned with ==), following OSV's
    ``next_page_token`` up to MAX_PAGES. Raises OSVError when OSV cannot answer.
    """
    session = session or requests
    body: dict[str, Any] = {"package": {"name": normalize_name(requirement.name), "ecosystem": ECOSYSTEM}}
    if requirement.version:
        body["version"] = requirement.version
    found: list[dict[str, Any]] = []
    for _ in range(MAX_PAGES):
        data = _post(body, session)
        vulns = data.get("vulns")
        found.extend(v for v in (vulns if isinstance(vulns, list) else []) if isinstance(v, dict))
        token = data.get("next_page_token")
        if not token:
            break
        body = {**body, "page_token": token}
    return found


# ---------------------------------------------------------------------------------------------------- extraction
def _squash(text: Any) -> str:
    return " ".join(str(text or "").split())


def severity_of(record: dict[str, Any]) -> str:
    """The advisory's severity label as one of SEVERITIES: GitHub's ``database_specific.severity`` (MODERATE is MEDIUM), else the record's own. UNKNOWN when it carries none. Never guessed from a CVSS vector."""
    for holder in (record.get("database_specific"), record):
        label = holder.get("severity") if isinstance(holder, dict) else None
        if isinstance(label, str) and label.strip().upper() in _LABELS:
            return _LABELS[label.strip().upper()]
    return "UNKNOWN"


def _events(record: dict[str, Any], package: str) -> list[dict[str, Any]]:
    """The range events of the record's ``affected`` entries for this package (all entries when none names it)."""
    entries = [a for a in record.get("affected") or [] if isinstance(a, dict)]
    named = [a for a in entries if isinstance(a.get("package"), dict) and normalize_name(str(a["package"].get("name", ""))) == normalize_name(package)]
    events: list[dict[str, Any]] = []
    for entry in named or entries:
        for rng in entry.get("ranges") or []:
            if isinstance(rng, dict) and rng.get("type") in ("ECOSYSTEM", "SEMVER"):
                events.extend(e for e in rng.get("events") or [] if isinstance(e, dict))
    return events


def fixed_versions(record: dict[str, Any], package: str) -> tuple[str, ...]:
    """The versions that fix the vulnerability (every ``fixed`` event), in the order given and without repeats. Empty when no fix is published."""
    return tuple(dict.fromkeys(str(e["fixed"]) for e in _events(record, package) if e.get("fixed")))


def affected_text(record: dict[str, Any], package: str) -> str:
    """The affected versions in words: each range as ``from X up to (not including) Y`` (``from X, no fix published`` when it has no fixed event); else up to MAX_VERSIONS_LISTED listed versions; else 'not stated'."""
    ranges: list[str] = []
    start: str | None = None  # the open range's first affected version; None when no range is open

    def opening() -> str:
        return "all versions" if start in ("", "0") else f"from {start}"

    for event in _events(record, package):
        if "introduced" in event:
            if start is not None:  # the previous range was never closed
                ranges.append(f"{opening()}, no fix published")
            start = str(event["introduced"])
        elif "fixed" in event:
            ranges.append(f"{opening()} before {event['fixed']}")
            start = None
        elif "last_affected" in event:
            ranges.append(f"{opening()} up to and including {event['last_affected']}")
            start = None
    if start is not None:
        ranges.append(f"{opening()}, no fix published")
    if ranges:
        return "; ".join(dict.fromkeys(ranges))
    listed = [str(v) for a in record.get("affected") or [] if isinstance(a, dict) for v in a.get("versions") or []]
    if listed:
        shown = ", ".join(listed[:MAX_VERSIONS_LISTED])
        return shown + (f" and {len(listed) - MAX_VERSIONS_LISTED} more" if len(listed) > MAX_VERSIONS_LISTED else "")
    return "not stated"


def extract(record: dict[str, Any], package: str) -> Vulnerability | None:
    """One OSV record as a Vulnerability; None when it has no id. The CVE id is the record's CVE alias (or its own id when it is a CVE), else the advisory id. Withdrawn records are skipped by the caller."""
    vuln_id = _squash(record.get("id"))
    if not vuln_id:
        return None
    candidates = [vuln_id, *(_squash(a) for a in record.get("aliases") or [] if isinstance(a, str))]
    cve = next((c for c in candidates if c.upper().startswith("CVE-")), vuln_id)
    summary = _squash(record.get("summary")) or _squash(record.get("details"))
    return Vulnerability(
        id=vuln_id, cve=cve, severity=severity_of(record), summary=(summary[:MAX_SUMMARY_CHARS].rstrip() + "...") if len(summary) > MAX_SUMMARY_CHARS else (summary or "No summary published."),
        affected=affected_text(record, package), fixed=fixed_versions(record, package),
    )


def vulnerabilities_of(records: list[dict[str, Any]], package: str) -> list[Vulnerability]:
    """The Vulnerabilities in OSV's records: withdrawn ones dropped, one per advisory id, worst severity first, then by CVE id. Pure."""
    seen: set[str] = set()
    found: list[Vulnerability] = []
    for record in records:
        if record.get("withdrawn"):
            continue
        vulnerability = extract(record, package)
        if vulnerability and vulnerability.id not in seen:
            seen.add(vulnerability.id)
            found.append(vulnerability)
    return sorted(found, key=lambda v: (SEVERITIES.index(v.severity), v.cve))


# ---------------------------------------------------------------------------------------------------- the scan
def scan(requirements: list[Requirement], *, session: Any = None, delay: float | None = None, log: Callable[[str], None] = print, unreadable: list[str] | None = None) -> ScanResult:
    """
    Ask OSV about every requirement, one at a time, pausing ``delay`` seconds (default REQUEST_DELAY_SECONDS) after each. NEVER RAISES: a package OSV cannot answer for is recorded with its error and the scan
    goes on. Prints progress every PROGRESS_EVERY packages.
    """
    pause = REQUEST_DELAY_SECONDS if delay is None else delay
    result = ScanResult(skipped_lines=list(unreadable or []))
    total = len(requirements)
    for number, requirement in enumerate(requirements, start=1):
        entry = PackageResult(requirement)
        try:
            entry.vulnerabilities = vulnerabilities_of(query_osv(requirement, session), requirement.name)
        except OSVError as exc:
            entry.error = str(exc)
            logger.error("OSV could not be queried for %s (%s); continuing with the other packages", requirement.name, exc)
        except Exception as exc:  # one package must never stop the scan
            entry.error = type(exc).__name__
            logger.error("scanning %s failed (%s); continuing with the other packages", requirement.name, type(exc).__name__)
        result.results.append(entry)
        if number % PROGRESS_EVERY == 0 and number < total:
            log(f"  progress: {number}/{total} packages scanned, {sum(len(r.vulnerabilities) for r in result.results)} vulnerabilities so far")
        if pause and number < total:
            time.sleep(pause)
    return result


# ---------------------------------------------------------------------------------------------------- the report
def _label(entry: PackageResult) -> str:
    requirement = entry.requirement
    return f"{requirement.name} {requirement.version}" if requirement.version else f"{requirement.name} (no pinned version: {requirement.specifier or 'any version'})"


def _vulnerability_block(entry: PackageResult, vulnerability: Vulnerability) -> list[str]:
    fixed = ", ".join(vulnerability.fixed) if vulnerability.fixed else "no fixed version published"
    cve = f"{vulnerability.cve} ({vulnerability.id})" if vulnerability.cve != vulnerability.id else vulnerability.id
    return [f"#### {_label(entry)}: {cve}", "",
            f"- **Severity:** {vulnerability.severity}", f"- **Summary:** {vulnerability.summary}", f"- **Affected versions:** {vulnerability.affected}", f"- **Fixed in:** {fixed}", ""]


def _group(entries: list[PackageResult], wanted: tuple[str, ...], empty: str) -> list[str]:
    out: list[str] = []
    for entry in entries:
        for vulnerability in entry.vulnerabilities:
            if vulnerability.severity in wanted:
                out += _vulnerability_block(entry, vulnerability)
    return out or [empty, ""]


def render_report(scan_result: ScanResult, *, requirements_path: str = "requirements.txt", generated: datetime | None = None) -> str:
    """The Markdown report: Critical, High, Medium/Low (with any unrated), then Summary, and the packages that could not be scanned. A package with no vulnerabilities is not listed. Pure."""
    generated = generated or datetime.now(timezone.utc)
    hit = [r for r in scan_result.scanned if r.vulnerabilities]
    count = {s: sum(1 for r in hit for v in r.vulnerabilities if v.severity == s) for s in SEVERITIES}
    total = sum(count.values())
    out = ["# Dependency Vulnerability Report", "", f"_Generated {generated.strftime('%Y-%m-%d %H:%M')} UTC from `{requirements_path}` using OSV (https://osv.dev)._", ""]
    out += ["## Critical Vulnerabilities (immediate action required)", ""] + _group(hit, ("CRITICAL",), "_None found._")
    out += ["## High Severity (should fix soon)", ""] + _group(hit, ("HIGH",), "_None found._")
    out += ["## Medium/Low Severity (plan to fix)", ""] + _group(hit, ("MEDIUM", "LOW", "UNKNOWN"), "_None found._")
    if count["UNKNOWN"]:
        out += [f"_{count['UNKNOWN']} of these carry no severity rating from the advisory (marked UNKNOWN); read each before deciding its priority._", ""]
    out += ["## Summary", "", f"- **Packages scanned:** {len(scan_result.scanned)} of {len(scan_result.results)}",
            f"- **Packages with vulnerabilities:** {len(hit)}", f"- **Total vulnerabilities found:** {total}",
            f"  - Critical: {count['CRITICAL']}, High: {count['HIGH']}, Medium: {count['MEDIUM']}, Low: {count['LOW']}, Unrated: {count['UNKNOWN']}"]
    unpinned = [r for r in scan_result.scanned if not r.requirement.version]
    if unpinned:
        names = ", ".join(r.requirement.name for r in unpinned)
        out.append(f"- **Not pinned to one version ({len(unpinned)}):** {names}. OSV was asked about the package as a whole, so findings for these may already be fixed in the version actually installed.")
    out.append("")
    if scan_result.failed or scan_result.skipped_lines:
        out += ["## Not Scanned", "", "_These were NOT checked, so nothing can be said about them. Run the scan again._", ""]
        out += [f"- `{r.requirement.name}`: OSV could not be queried ({r.error})" for r in scan_result.failed]
        out += [f"- {line}" for line in scan_result.skipped_lines]
        out.append("")
    elif not total:
        out += ["_No known vulnerabilities were found in the packages scanned._", ""]
    return "\n".join(out).rstrip() + "\n"


# ---------------------------------------------------------------------------------------------------- the CLI
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Scan requirements.txt for known vulnerabilities with the OSV database and write a Markdown report.")
    parser.add_argument("--requirements", type=Path, default=DEFAULT_REQUIREMENTS, help=f"The requirements file to scan (default {DEFAULT_REQUIREMENTS.name} in backend/).")
    parser.add_argument("--output", type=Path, default=Path(DEFAULT_OUTPUT), help=f"Where to save the Markdown report (default {DEFAULT_OUTPUT}).")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass
    try:
        text = args.requirements.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        print(f"Cannot read {args.requirements}: {type(exc).__name__}", file=sys.stderr)
        return 2
    requirements, unreadable = parse_requirements(text)
    for line in unreadable:
        logger.warning("requirements: %s; skipped", line)
    if not requirements:
        print(f"No package requirements found in {args.requirements}.", file=sys.stderr)
        return 2
    print(f"=== dependency scan: {len(requirements)} package(s) from {args.requirements} -> {args.output} ===")
    result = scan(requirements, unreadable=unreadable)
    report = render_report(result, requirements_path=str(args.requirements))
    try:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(report, encoding="utf-8")
    except OSError as exc:
        print(f"Cannot save the report to {args.output}: {type(exc).__name__}", file=sys.stderr)
        return 1
    found = sum(len(r.vulnerabilities) for r in result.results)
    print(f"Scanned {len(result.scanned)} of {len(result.results)} package(s): {found} vulnerabilit{'y' if found == 1 else 'ies'} found. Report saved to {args.output}")
    for entry in result.failed:
        print(f"  could not scan {entry.requirement.name}: {entry.error}", file=sys.stderr)
    return 1 if result.failed or unreadable else 0


if __name__ == "__main__":
    raise SystemExit(main())
