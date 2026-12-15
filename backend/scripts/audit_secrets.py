"""
The SECRET AND CONFIGURATION AUDITOR (Cyber Defender, Step 3 of 3): hardcoded credentials, risky configuration and accidental secret leaks in the backend's own files.

    cd backend; python scripts/audit_secrets.py [--output secret_audit_report.md] [--directory .] [--exclude PATTERN ...] [--include-env]

THREE CHECKS, one Markdown report (Critical, High, Medium, Configuration Issues, .env.example, Summary):
  1. SECRETS in every text file: private keys, AWS keys, database URLs with a password (CRITICAL); API keys (sk-..., npg_...) and tokens (Bearer ..., token = "...") (HIGH); passwords (MEDIUM).
  2. CONFIGURATION in production Python (not tests, scripts, docs or logs): CORS "*" or localhost, debug mode, http:// URLs, hardcoded localhost, endpoints with no sign of an auth check.
  3. .env.example holds placeholders, never real values; and no real .env file is tracked by git. Either is CRITICAL.

MASKING. A secret is NEVER printed whole, in the report or on screen. 20+ characters: first 4 and last 4 shown. Shorter values show LESS (10-19: 2 and 2; under 10: nothing), because 4 + 4 of a 12 character
password is two thirds of it. The CONTEXT is the line of code with every secret on it masked, so it cannot leak what the value column hides. A private key line is cut after its header.

SKIPPED: venv, __pycache__, node_modules, .git, *.pyc, *.log (and --exclude patterns); binary files (extension or NUL byte), files over 2 MB, files that are not UTF-8, UTF-16 or cp1252 text: each counted and listed with its reason.
The local ``.env`` files are NOT read (holding secrets is their job and git ignores them); --include-env reads them. What IS checked about them is whether git TRACKS them. The report file is never scanned.

FALSE POSITIVES, handled on purpose: placeholders (your-key-here, changeme, ${VAR}, <...>, xxxx), identifier-like values (refresh_token) and a line with ``pragma: allowlist secret`` are not findings. Findings in test
files are reported but counted apart (usually fixtures).

LIMITS. Regex and line based: a secret split over lines, built from pieces or encoded is missed. The missing-authentication check is a HEURISTIC (an auth call in the handler's signature or first lines): an endpoint
guarded by middleware is reported, one with a decorative ``Depends`` is not. Git history is not searched: a secret removed from a file is still in the history.

Exit code: 0 the audit finished, 1 the report could not be written, 2 a bad directory. Findings do not change the exit code: the report is the result.
"""

from __future__ import annotations

import argparse
import codecs
import fnmatch
import logging
import re
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

BACKEND_DIR = Path(__file__).resolve().parent.parent
logger = logging.getLogger("audit_secrets")

DEFAULT_OUTPUT = "secret_audit_report.md"
PROGRESS_EVERY = 10
DEFAULT_EXCLUDES = ("venv", ".venv", "__pycache__", "node_modules", ".git", ".pytest_cache", ".mypy_cache", "*.pyc", "*.log")
MAX_FILE_BYTES = 2_000_000
MAX_LINE_CHARS = 5000  # a longer line (minified data) is cut before matching
MAX_CONTEXT_CHARS = 160
SNIFF_BYTES = 8192
BINARY_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ico", ".webp", ".pdf", ".zip", ".gz", ".tgz", ".tar", ".bz2", ".xz", ".7z", ".whl", ".egg", ".so", ".dll", ".dylib", ".exe", ".pyc", ".pyd",
                             ".woff", ".woff2", ".ttf", ".otf", ".eot", ".mp3", ".mp4", ".mov", ".avi", ".wav", ".sqlite", ".sqlite3", ".db", ".pkl", ".pickle", ".npy", ".npz", ".parquet", ".bin", ".onnx", ".pt", ".h5"})
SEVERITIES = ("critical", "high", "medium", "low")
SECRET_SEVERITY = {"private_key": "critical", "aws_key": "critical", "url_with_credentials": "critical", "env_example_secret": "critical", "env_file_tracked": "critical", "api_key": "high", "token": "high", "password": "medium"}  # audit_secrets: ignore
ALLOW_MARKERS = ("pragma: allowlist secret", "audit_secrets: ignore")
NON_PRODUCTION_DIRS = frozenset({"tests", "test", "logs", "docs", "scripts"})  # the configuration checks look at production code only
ENV_TEMPLATE_SUFFIXES = (".example", ".sample", ".template", ".dist")


@dataclass(frozen=True)
class Finding:
    path: str  # relative to the audited directory, with /
    line: int
    kind: str
    severity: str
    masked: str
    context: str  # the line with every secret on it masked
    in_tests: bool = False


@dataclass(frozen=True)
class ConfigIssue:
    path: str
    line: int
    kind: str
    severity: str
    context: str
    recommendation: str


@dataclass
class AuditResult:
    directory: str = ""
    examined: int = 0
    scanned: int = 0
    skipped: list[tuple[str, str]] = field(default_factory=list)  # (relative path, reason)
    findings: list[Finding] = field(default_factory=list)
    config_issues: list[ConfigIssue] = field(default_factory=list)
    env_files_not_read: list[str] = field(default_factory=list)
    env_example: dict[str, Any] = field(default_factory=dict)  # {"status", "variables", "urls_checked", "problems"}
    excludes: tuple[str, ...] = ()


# ----------------------------------------------------------------------------------------------------------------------------- masking
def mask(value: str) -> str:
    """A secret for display: first 4 and last 4 from 20 characters, first 2 and last 2 from 10, nothing shown under 10. Always 8 or 12 characters wide, so the length is not given away."""
    size = len(value)
    if size >= 20:
        return value[:4] + "*" * 8 + value[-4:]
    if size >= 10:
        return value[:2] + "*" * 6 + value[-2:]
    return "*" * 8


# ----------------------------------------------------------------------------------------------------------------------------- the secret patterns
_NAME = r"[\w.-]*"  # a variable or key name may carry a prefix (db_password, OPENAI_API_KEY, x-api-key)
_ASSIGN = r"[\"']?\s*(?::\s*[\w\[\], |.]+?\s*=|[:=])\s*"  # name, optional closing quote of a dict key, optional type annotation, then : or =
_VALUE = r"[\"']([^\"'\s]{%d,})[\"']"
_PEM = re.compile(r"-{5}BEGIN (?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY(?: BLOCK)?-{5}")
_PEM_BODY = re.compile(r"^[\s\"']*[A-Za-z0-9+/=]{40,}")
_AWS = re.compile(r"\b((?:AKIA|ASIA)[0-9A-Z]{16})\b")
_URL_CREDS = re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s:@/\"'`]+:([^\s@/\"'`]+)@")  # ANY scheme (postgres, mongodb, redis, amqp, ftp, http...): user:password@host is a credential in all of them
_KEY_PREFIXES = re.compile(r"\b(sk-[A-Za-z0-9_-]{20,}|npg_[A-Za-z0-9]{8,}|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{22,}|pcsk_[A-Za-z0-9_]{20,}|AIza[0-9A-Za-z_-]{35}|vercel_blob_rw_[A-Za-z0-9_-]{10,})")
_API_KEY = re.compile(rf"(?i)\b{_NAME}(?:api[_-]?key|apikey|secret[_-]?key|access[_-]?key|client[_-]?secret){_ASSIGN}{_VALUE % 8}")
_TOKEN = re.compile(rf"(?i)\b{_NAME}token{_ASSIGN}{_VALUE % 8}")
_BEARER = re.compile(r"\bBearer\s+([A-Za-z0-9._~+/=-]{20,})")
_PASSWORD = re.compile(rf"(?i)\b{_NAME}(?:password|passwd|pwd){_ASSIGN}{_VALUE % 4}")
_PLACEHOLDER_PARTS = ("your", "changeme", "change-me", "change_me", "example", "placeholder", "xxxx", "****", "<", ">", "${", "{{", "}}", "%s", "%(", "todo", "dummy", "fake", "redacted", "replace", "insert", "...", "\u2026", "-here", "_here")
_PLACEHOLDER_EXACT = frozenset({"password", "passwd", "pass", "pwd", "secret", "user", "username", "token", "key", "apikey", "api_key", "string", "value", "xxx", "none", "null", "true", "false", "undefined", "test", "dbname", "host"})
_IDENTIFIER = re.compile(r"^[A-Za-z]+(?:[_.:-][A-Za-z]+)+$")  # refresh_token, X-Internal-Admin-Key, PINECONE_API_KEY: a NAME, not a secret
_REPEATED = re.compile(r"^(.)\1{5,}$")


def is_placeholder(value: str) -> bool:
    """True for a value that is plainly not a real secret: a template, an env-var reference, a name, a repeated character, 'your-key-here'."""
    low = value.strip().lower()
    if not low or low in _PLACEHOLDER_EXACT or low.startswith("$") or _REPEATED.match(low) or _IDENTIFIER.match(value.strip()):
        return True
    if "{" in low and "}" in low:
        return True
    return any(part in low for part in _PLACEHOLDER_PARTS)


def _allowed(line: str) -> bool:
    low = line.lower()
    return any(marker in low for marker in ALLOW_MARKERS)


_URL_HOST = re.compile(r"[^/:?\s\"'`]+")
MIN_URL_PASSWORD_CHARS = 4  # a 1-3 character password (u:p@localhost in a test) cannot be a real credential


def _url_is_placeholder(password: str, after_at: str) -> bool:
    """A database URL whose password is a placeholder or too short to be real, or whose host is an example / template host (db.example.com, <host>, ${HOST}). 'npg_realpassword' is NOT a placeholder."""
    host = (_URL_HOST.match(after_at) or re.match("", "")).group(0).lower()
    return _strict_placeholder(password) or len(password) < MIN_URL_PASSWORD_CHARS or "example" in host or any(c in host for c in "<>{}$")


def _matches(line: str) -> list[tuple[str, str, int, int]]:
    """Every secret on one line as (kind, value, start, end). The POSITION is kept so masking never replaces a short value (a 1 character password) everywhere it appears on the line."""
    line = line[:MAX_LINE_CHARS]
    found = [("private_key", m.group(0), m.start(), m.end()) for m in _PEM.finditer(line)]
    found += [("aws_key", m.group(1), m.start(1), m.end(1)) for m in _AWS.finditer(line) if not is_placeholder(m.group(1))]
    found += [("url_with_credentials", m.group(1), m.start(1), m.end(1)) for m in _URL_CREDS.finditer(line) if not _url_is_placeholder(m.group(1), line[m.end():])]
    for regex, kind in ((_KEY_PREFIXES, "api_key"), (_API_KEY, "api_key"), (_BEARER, "token"), (_TOKEN, "token"), (_PASSWORD, "password")):
        for match in regex.finditer(line):
            value = match.group(1)
            if not is_placeholder(value) and not value.lower().startswith(("http://", "https://")):
                found.append((kind, value, match.start(1), match.end(1)))
    return found


def scan_line(line: str) -> list[tuple[str, str]]:
    """[(kind, the secret value)] on one line, most severe first, each value once. An allow-listed line yields nothing; a line over MAX_LINE_CHARS is cut first."""
    if _allowed(line):
        return []
    seen: set[str] = set()
    unique: list[tuple[str, str]] = []
    for kind, value, _, _ in sorted(_matches(line), key=lambda m: (SEVERITIES.index(SECRET_SEVERITY[m[0]]), m[2])):
        if value not in seen:
            seen.add(value)
            unique.append((kind, value))
    return unique


def _mask_spans(text: str, spans: Sequence[tuple[int, int]]) -> str:
    """``text`` with each (start, end) span masked, overlapping spans merged first. Works by POSITION, so the same characters elsewhere in the text are untouched."""
    merged: list[list[int]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    for start, end in reversed(merged):
        text = text[:start] + mask(text[start:end]) + text[end:]
    return text


def mask_line(line: str, matches: Sequence[tuple[str, str, int, int]]) -> str:
    """The line of code with every secret on it masked (by position), cut to MAX_CONTEXT_CHARS. Nothing after a private key header is shown."""
    text = _mask_spans(line[:MAX_LINE_CHARS], [(s, e) for kind, _, s, e in matches if kind != "private_key"]).strip()
    header = _PEM.search(text)
    if header:
        text = text[: header.end()] + (" ..." if len(text) > header.end() else "")
    return text if len(text) <= MAX_CONTEXT_CHARS else text[: MAX_CONTEXT_CHARS - 3] + "..."


def _is_key_body(lines: list[str], index: int, line: str) -> bool:
    """True when a private key header at lines[index] is followed by key material (on the same line or the next three), i.e. it is a key and not code ABOUT keys (a regex, a docstring)."""
    tail = line[_PEM.search(line).end():]
    return bool(_PEM_BODY.match(tail) or re.search(r"[A-Za-z0-9+/=]{40,}", tail) or any(_PEM_BODY.match(nxt) for nxt in lines[index + 1: index + 4]))


def scan_text(text: str, rel_path: str, in_tests: bool = False) -> list[Finding]:
    """Every secret in ``text``. A private key HEADER with no key material under it is ``private_key_marker``, severity low: it is code about keys, not a key, and is still listed."""
    lines = text.splitlines()
    out: list[Finding] = []
    for index, line in enumerate(lines):
        found = scan_line(line)
        context = mask_line(line, _matches(line)) if found else ""
        for kind, value in found:
            severity, shown = SECRET_SEVERITY[kind], mask(value)
            if kind == "private_key":
                if _is_key_body(lines, index, line):
                    shown = "-----****-----"
                else:
                    kind, severity, shown = "private_key_marker", "low", "(header only)"
            out.append(Finding(rel_path, index + 1, kind, severity, shown, context, in_tests))
    return out


# ----------------------------------------------------------------------------------------------------------------------------- walking the files
def _excluded(rel: Path, patterns: Sequence[str]) -> bool:
    """True when any part of the relative path (a directory name or the file name) matches a pattern, or the path does. 'venv/' and 'venv' mean the same."""
    parts = rel.parts
    for pattern in patterns:
        pattern = pattern.strip().rstrip("/\\")
        if pattern and (any(fnmatch.fnmatch(part, pattern) for part in parts) or fnmatch.fnmatch(rel.as_posix(), pattern)):
            return True
    return False


def iter_files(root: Path, patterns: Sequence[str]) -> Iterator[Path]:
    """Every file under ``root`` that is not excluded, sorted, using pathlib. Excluded directories are never entered (a venv holds tens of thousands of files)."""
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            entries = sorted(current.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            logger.warning("could not list %s (%s)", current.name, type(exc).__name__)
            continue
        for entry in entries:
            rel = entry.relative_to(root)
            if _excluded(rel, patterns) or entry.is_symlink():
                continue
            if entry.is_dir():
                stack.append(entry)
            elif entry.is_file():
                yield entry


def is_env_file(name: str) -> bool:
    """A local environment file (.env, .env.local, .env.production): it holds secrets by design. A template (.env.example) is NOT one."""
    low = name.lower()
    return (low == ".env" or low.startswith(".env.") or low.endswith(".env")) and not low.endswith(ENV_TEMPLATE_SUFFIXES)


def read_text(path: Path) -> tuple[str | None, str]:
    """(the text, "") or (None, why it was skipped). Binary by extension or by a NUL byte, over MAX_FILE_BYTES, not UTF-8, or unreadable: skipped and said so."""
    if path.suffix.lower() in BINARY_SUFFIXES:
        return None, "binary file type"
    try:
        size = path.stat().st_size
        if size > MAX_FILE_BYTES:
            return None, f"larger than {MAX_FILE_BYTES // 1_000_000} MB"
        raw = path.read_bytes()
    except OSError as exc:
        return None, f"unreadable ({type(exc).__name__})"
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):  # Windows PowerShell redirection writes UTF-16 text (full of NUL bytes): it is TEXT, and can hold a secret
        try:
            return raw.decode("utf-16"), ""
        except UnicodeDecodeError:
            return None, "not valid UTF-16 text"
    if b"\x00" in raw[:SNIFF_BYTES]:
        return None, "binary content"
    try:
        return raw.decode("utf-8-sig"), ""
    except UnicodeDecodeError:
        pass
    try:  # Windows console output and older editors save cp1252 (a degree sign, an en dash): still text, and a secret can sit in it, so it is read, not skipped
        return raw.decode("cp1252"), ""
    except UnicodeDecodeError:
        return None, "not UTF-8, UTF-16 or cp1252 text"


# ----------------------------------------------------------------------------------------------------------------------------- configuration checks
def is_production_path(rel_path: str) -> bool:
    """True for backend source that ships: a .py file outside tests, scripts, docs and logs, not named test_*. The configuration checks look only at these (a test may use http://localhost freely)."""
    parts = Path(rel_path).parts
    return rel_path.endswith(".py") and not any(part in NON_PRODUCTION_DIRS for part in parts[:-1]) and not parts[-1].startswith(("test_", "conftest")) and parts[-1] != "audit_secrets.py"


_CORS = re.compile(r"allow_origins\s*=\s*\[([^\]]*)\]")
_DEBUG = re.compile(r"\b(?:debug|DEBUG)\s*=\s*True\b")
_HTTP = re.compile(r"\bhttp://(?!localhost\b|127\.0\.0\.1\b|0\.0\.0\.0\b|testserver\b|\[::1\])([^\s\"'`)>\]]+)")
_HTTP_HARMLESS = re.compile(r"w3\.org|schemas?\.|xmlns|\bexample\.(?:com|org|net|test)\b|\.invalid\b|\.test\b")
_LOCALHOST = re.compile(r"\blocalhost\b|\b127\.0\.0\.1\b")
# localhost USED AS AN ADDRESS: in a URL (://localhost, @localhost), with a port (localhost:5432), or assigned / defaulted as a host value (host = "localhost", getenv("X", "localhost")). A comparison
# (host == "localhost"), a tuple of local host names and a sentence that mentions it are code ABOUT localhost, not a hardcoded address, and are not reported.
_LOCALHOST_ADDRESS = re.compile(r"(?:://|@)(?:localhost|127\.0\.0\.1)\b|\b(?:localhost|127\.0\.0\.1):\d{2,5}\b|\b\w*(?:host|url|addr|address|origin)\w*\s*[:=]\s*[\"'](?:localhost|127\.0\.0\.1)[\"']|(?:getenv|environ\.get)\([^)]*,\s*[\"'](?:localhost|127\.0\.0\.1)[\"']", re.I)
_ENV_READ = re.compile(r"os\.(?:getenv|environ)|environ\.get|getenv\(")
_AUTH_HINT = re.compile(r"(?i)\brequire_\w+|\bDepends\(\s*\w*(?:auth|key|user|token|admin|verify|require|current|security)\w*|\bx_internal_\w+|\b_gate\(|\bverify_\w+|\bauthenticate|\bauthorize|\bcheck_\w*(?:key|auth|token)\w*|\bapi_key\b|\bHTTPBearer\b|\bSecurity\(")
_PUBLIC_PATHS = frozenset({"/api/health", "/health", "/healthz", "/", "/docs", "/openapi.json"})
_AUTH_BODY_LINES = 14  # how far into a handler an auth call still counts as "its first lines"
_ROUTE_METHODS = frozenset({"get", "post", "put", "delete", "patch"})
RECOMMEND = {
    "cors_wildcard": "List the exact frontend origins (read from ALLOWED_ORIGINS); '*' lets any website call this API from a user's browser, and is invalid together with credentials.",
    "cors_localhost": "Read the allowed origins from the ALLOWED_ORIGINS environment variable and set the production URL there; a hardcoded localhost origin is a development setting.",
    "debug_mode": "Read the flag from an environment variable that defaults to off; debug mode can expose stack traces, internals and an interactive console.",
    "insecure_http": "Use https:// (TLS) for anything that leaves the machine; http:// sends data and credentials in clear text.",
    "hardcoded_localhost": "Read the address from an environment variable (a localhost fallback is fine for development only, and production must set the variable).",
    "missing_auth": "Guard the endpoint with the shared key check (for example require_admin_key) in its first lines, or make it public on purpose and add 'audit_secrets: ignore' with a comment saying why.",
}


def _config(path: str, line: int, kind: str, severity: str, text: str) -> ConfigIssue:
    return ConfigIssue(path, line, kind, severity, mask_context(text), RECOMMEND[kind])


def mask_context(text: str) -> str:
    """A configuration context line, with any secret that happens to be on it masked too (a URL with a password, a key): the report never holds one whole."""
    return mask_line(text, [] if _allowed(text) else _matches(text))


def check_config_lines(text: str, rel_path: str) -> list[ConfigIssue]:
    """The line-based configuration checks on one production file: CORS, debug mode, http://, hardcoded localhost. Comment lines and allow-listed lines are skipped."""
    out: list[ConfigIssue] = []
    for number, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or _allowed(line):
            continue
        cors = _CORS.search(line)
        if cors and re.search(r"[\"']\*[\"']", cors.group(1)):
            out.append(_config(rel_path, number, "cors_wildcard", "high", line))
        elif cors and _LOCALHOST.search(cors.group(1)):
            out.append(_config(rel_path, number, "cors_localhost", "medium", line))
        if _DEBUG.search(line):
            out.append(_config(rel_path, number, "debug_mode", "high", line))
        if any(not _HTTP_HARMLESS.search(m.group(0)) for m in _HTTP.finditer(line)):
            out.append(_config(rel_path, number, "insecure_http", "medium", line))
        if _LOCALHOST_ADDRESS.search(line) and not cors:
            out.append(_config(rel_path, number, "hardcoded_localhost", "low" if _ENV_READ.search(line) else "medium", line))
    return out


def check_missing_auth(text: str, rel_path: str) -> list[ConfigIssue]:
    """
    Endpoints (@router.get / @app.post ...) with no sign of an auth check. HEURISTIC, by reading the code (ast): the handler's signature and its first _AUTH_BODY_LINES lines must mention an auth call
    (require_*, Depends(...auth/key/user...), an x_internal_* header, _gate(...), verify_* ...). A file whose APIRouter has router-level ``dependencies=`` is skipped. Health checks are public on purpose.
    """
    import ast

    if not re.search(r"@\w+\.(?:get|post|put|delete|patch)\(", text) or re.search(r"APIRouter\([^)]*dependencies\s*=", text):
        return []
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        logger.warning("%s: not valid Python; its endpoints were not checked for authentication", rel_path)
        return []
    lines = text.splitlines()
    out: list[ConfigIssue] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for deco in node.decorator_list:
            func = deco.func if isinstance(deco, ast.Call) else None
            if not (isinstance(func, ast.Attribute) and func.attr in _ROUTE_METHODS and deco.args and isinstance(deco.args[0], ast.Constant) and isinstance(deco.args[0].value, str)):
                continue
            body_end = min(node.end_lineno or node.lineno, (node.body[0].lineno if node.body else node.lineno) + _AUTH_BODY_LINES)
            segment = "\n".join(lines[deco.lineno - 1: body_end])
            allowed = any(_allowed(lines[i]) for i in range(deco.lineno - 1, min(node.lineno + 1, len(lines))))
            if deco.args[0].value not in _PUBLIC_PATHS and not _AUTH_HINT.search(segment) and not allowed:
                out.append(_config(rel_path, deco.lineno, "missing_auth", "medium" if func.attr == "get" else "high", f"{lines[deco.lineno - 1].strip()}  ->  {node.name}()"))
    return out


def check_config(text: str, rel_path: str) -> list[ConfigIssue]:
    """Every configuration issue in one file; [] for anything that is not production Python."""
    if not is_production_path(rel_path):
        return []
    return check_config_lines(text, rel_path) + check_missing_auth(text, rel_path)


# ----------------------------------------------------------------------------------------------------------------------------- .env.example and tracked .env files
_ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")
_SECRET_NAME = re.compile(r"(?i)(?:key|secret|token|password|passwd|pwd|credential|dsn)")
_ANY_URL_CREDS = re.compile(r"\b[a-z][a-z0-9+.-]*://([^\s:@/]+):([^\s@/]+)@")
MIN_ENV_SECRET_CHARS = 16  # a value under this next to a secret-looking name is a placeholder or a flag, not a real key


def _env_value(raw: str) -> str:
    raw = raw.split(" #", 1)[0].strip()
    return raw[1:-1] if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'" else raw


def _strict_placeholder(value: str) -> bool:
    """is_placeholder WITHOUT the identifier rule: in a URL password or an env value, 'npg_realpassword' is a real-looking secret, not a name."""
    low = value.strip().lower()
    return not low or low in _PLACEHOLDER_EXACT or low.startswith("$") or bool(_REPEATED.match(low)) or ("{" in low and "}" in low) or any(part in low for part in _PLACEHOLDER_PARTS)


def validate_env_example(path: Path) -> tuple[list[Finding], dict[str, Any]]:
    """
    Is ``path`` (.env.example) all placeholders? Returns (findings, {"status": "missing" | "unreadable" | "clean" | "secrets", "variables", "urls_checked", "problems"}). A real-looking value is CRITICAL
    (``env_example_secret``): a URL with a non-placeholder password, a known key prefix (sk-, npg_, ghp_ ...), an AWS key, or a secret-named variable holding a long value that is no placeholder.
    A secret-named variable with an EMPTY or placeholder value is correct. The masked value is shown, never the value.
    """
    info: dict[str, Any] = {"status": "clean", "variables": 0, "urls_checked": 0, "problems": 0}
    if not path.is_file():
        return [], {**info, "status": "missing"}
    text, why = read_text(path)
    if text is None:
        return [], {**info, "status": "unreadable", "why": why}
    findings: list[Finding] = []
    for number, line in enumerate(text.splitlines(), start=1):
        match = _ENV_LINE.match(line)
        if not match or line.lstrip().startswith("#") or _allowed(line):
            continue
        key, value = match.group(1), _env_value(match.group(2))
        info["variables"] += 1
        secret = ""
        url = _ANY_URL_CREDS.search(value)
        if url:
            info["urls_checked"] += 1
            secret = "" if _strict_placeholder(url.group(2)) else url.group(2)
        if not secret:
            secret = next((v for kind, v in scan_line(value) if kind in ("aws_key", "api_key")), "")
        if not secret and value and _SECRET_NAME.search(key) and len(value) >= MIN_ENV_SECRET_CHARS and not _strict_placeholder(value) and not value.startswith(("http://", "https://")):
            secret = value
        if secret:
            info["problems"] += 1
            start = line.find(secret)  # masked by POSITION, like every other context line
            findings.append(Finding(path.name, number, "env_example_secret", "critical", mask(secret), mask_line(line, [("env_example_secret", secret, start, start + len(secret))]), False))
    info["status"] = "secrets" if info["problems"] else "clean"
    return findings, info


def tracked_env_files(root: Path) -> list[str]:
    """Local env files (.env, .env.production ...) that git TRACKS under ``root``: a real secret store committed to the repository. [] when git is unavailable or ``root`` is not in a repository."""
    try:
        done = subprocess.run(["git", "ls-files", "--", "."], cwd=root, capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("could not ask git which files are tracked (%s)", type(exc).__name__)
        return []
    if done.returncode != 0:
        return []
    return sorted(name for name in done.stdout.splitlines() if is_env_file(Path(name).name))


# ----------------------------------------------------------------------------------------------------------------------------- the audit
def _is_test_path(rel_path: str) -> bool:
    parts = Path(rel_path).parts
    return any(part in ("tests", "test") for part in parts[:-1]) or parts[-1].startswith("test_")


def run_audit(root: Path, excludes: Sequence[str] = DEFAULT_EXCLUDES, *, include_env: bool = False, skip_files: Sequence[Path] = (), log: Callable[[str], None] = print) -> AuditResult:
    """
    Audit every file under ``root``. Prints a progress line every PROGRESS_EVERY files. A file that cannot be read is skipped and listed with its reason, never a crash. ``skip_files`` (the report itself) is
    never scanned. The local .env files are listed as not read unless ``include_env``. NEVER RAISES for a file problem.
    """
    result = AuditResult(directory=root.name or str(root), excludes=tuple(excludes))
    skip = {p.resolve() for p in skip_files}
    for path in iter_files(root, excludes):
        rel = path.relative_to(root).as_posix()
        if path.resolve() in skip:
            continue
        result.examined += 1
        if result.examined % PROGRESS_EVERY == 0:
            log(f"  progress: {result.examined} files examined, {len(result.findings)} secrets and {len(result.config_issues)} configuration issues so far")
        if is_env_file(path.name) and not include_env:
            result.env_files_not_read.append(rel)
            continue
        text, why = read_text(path)
        if text is None:
            result.skipped.append((rel, why))
            logger.info("skipped %s (%s)", rel, why)
            continue
        result.scanned += 1
        try:
            if rel != ".env.example":  # that one has its own, stricter check below: scanning it here too would report a real value twice
                result.findings += scan_text(text, rel, _is_test_path(rel))
            result.config_issues += check_config(text, rel)
        except Exception as exc:  # a bug in one file's check must not lose the others
            result.skipped.append((rel, f"the check failed ({type(exc).__name__})"))
            logger.error("checking %s failed (%s)", rel, type(exc).__name__)
    found, info = validate_env_example(root / ".env.example")
    result.env_example = info
    result.findings += found
    for name in tracked_env_files(root):
        result.findings.append(Finding(name, 0, "env_file_tracked", "critical", "(file contents not read)", "git tracks this file: a real secrets file is in the repository", False))
    result.findings.sort(key=lambda f: (SEVERITIES.index(f.severity), f.path, f.line))
    result.config_issues.sort(key=lambda c: (SEVERITIES.index(c.severity), c.path, c.line))
    return result


# ----------------------------------------------------------------------------------------------------------------------------- the report
def counts(result: AuditResult) -> dict[str, int]:
    """Findings (secrets + .env.example + tracked env files) by severity, with the ones in test files also counted apart as ``in_tests``."""
    out = {name: 0 for name in SEVERITIES}
    out["in_tests"] = 0
    for finding in result.findings:
        out[finding.severity] += 1
        out["in_tests"] += finding.in_tests
    return out


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("`", "'").replace("\n", " ")


def _finding_table(items: list[Finding]) -> list[str]:
    lines = ["| File | Line | Type | Value (masked) | Context (secrets masked) |", "|---|---|---|---|---|"]
    for f in items:
        lines.append(f"| {_cell(f.path + (' (test)' if f.in_tests else ''))} | {f.line or '-'} | {f.kind} | `{_cell(f.masked)}` | `{_cell(f.context)}` |")
    return lines + [""]


_TITLES = {"critical": "Critical: private keys, AWS credentials, database URLs with passwords, leaked env files", "high": "High: API keys and tokens", "medium": "Medium: passwords and other credentials",
           "low": "Low: code that mentions a private key header (no key material)"}


def _env_example_section(info: dict[str, Any]) -> list[str]:
    status = info.get("status")
    if status == "missing":
        return ["**`.env.example` does not exist.** New developers have no template of the variables the backend needs.", ""]
    if status == "unreadable":
        return [f"`.env.example` could not be read ({info.get('why', 'unknown')}), so it was NOT validated.", ""]
    if status == "secrets":
        return [f"**CRITICAL: `.env.example` holds {info['problems']} real-looking value(s)** (listed under Critical above). Replace them with placeholders and rotate the real secrets.", ""]
    return [f"Placeholders only: {info.get('variables', 0)} variables checked, {info.get('urls_checked', 0)} URLs with credentials checked, none holds a real-looking secret.", ""]


def _summary(result: AuditResult) -> list[str]:
    total = counts(result)
    by_kind: dict[str, int] = {}
    for c in result.config_issues:
        by_kind[c.kind] = by_kind.get(c.kind, 0) + 1
    lines = ["## Summary", "", f"- Files examined: **{result.examined}** (scanned as text: **{result.scanned}**; skipped: {len(result.skipped)}; local env files not read: {len(result.env_files_not_read)})",
             f"- Excluded: `{'`, `'.join(result.excludes)}`",
             f"- Secret findings: **{sum(total[s] for s in SEVERITIES)}**: Critical {total['critical']}, High {total['high']}, Medium {total['medium']}, Low {total['low']} ({total['in_tests']} of them in test files)",
             f"- Configuration issues: **{len(result.config_issues)}**" + (f" ({', '.join(f'{k} {v}' for k, v in sorted(by_kind.items()))})" if by_kind else ""), ""]
    if result.skipped:
        reasons: dict[str, list[str]] = {}
        for rel, why in result.skipped:
            reasons.setdefault(why, []).append(rel)
        lines += ["Skipped files:", ""] + [f"- {why}: {len(rels)} ({', '.join(rels[:5])}{', ...' if len(rels) > 5 else ''})" for why, rels in sorted(reasons.items())] + [""]
    if result.env_files_not_read:
        lines += [f"Local env files not read (they hold secrets by design; --include-env reads them): {', '.join(f'`{n}`' for n in result.env_files_not_read)}", ""]
    return lines + ["Limits: regex and line based; a secret split over lines, built from pieces or encoded is missed; the missing-authentication check is a heuristic; git history is not searched.", ""]


def build_report(result: AuditResult, now: datetime | None = None) -> str:
    """The Markdown report: Critical, High, Medium (and Low when there is one), Configuration Issues, the .env.example check, then a Summary. Every value in it is masked; none is a whole secret."""
    now = now or datetime.now(timezone.utc)
    lines = ["# Secret and Configuration Audit", "", f"_Generated {now:%Y-%m-%d %H:%M} UTC. Directory: `{result.directory}`. Every value below is masked: a secret is never written whole._", ""]
    if not result.findings and not result.config_issues:
        lines += ["**No secrets found.** No configuration issues found either.", "", "That means the patterns matched nothing in the files scanned. It is not proof of safety: see the limits in the Summary.", ""]
    elif not result.findings:
        lines += ["**No secrets found.** Configuration issues were found: see below.", ""]
    for severity in SEVERITIES:
        group = [f for f in result.findings if f.severity == severity]
        if group or severity != "low":
            lines += [f"## {_TITLES[severity]}", ""] + (_finding_table(group) if group else ["None found.", ""])
    lines += ["## Configuration Issues", ""]
    if result.config_issues:
        lines += ["| File | Line | Issue | Severity | Context | Recommendation |", "|---|---|---|---|---|---|"]
        lines += [f"| {_cell(c.path)} | {c.line} | {c.kind} | {c.severity} | `{_cell(c.context)}` | {_cell(c.recommendation)} |" for c in result.config_issues] + [""]
    else:
        lines += ["None found.", ""]
    return "\n".join(lines + ["## .env.example", ""] + _env_example_section(result.env_example) + _summary(result))


# ----------------------------------------------------------------------------------------------------------------------------- the command line
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Scan the backend for hardcoded secrets and risky configuration, validate .env.example, and write a Markdown report (every secret masked).")
    parser.add_argument("--output", type=Path, default=Path(DEFAULT_OUTPUT), help=f"Where to save the Markdown report (default {DEFAULT_OUTPUT}).")
    parser.add_argument("--directory", type=Path, default=BACKEND_DIR, help="The directory to audit (default: the backend directory).")
    parser.add_argument("--exclude", action="append", default=[], metavar="PATTERN", help="An extra file or directory pattern to skip (repeatable), added to the defaults: " + ", ".join(DEFAULT_EXCLUDES))
    parser.add_argument("--include-env", action="store_true", help="Also read the local .env files (they are skipped by default).")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    root = args.directory.resolve()
    if not root.is_dir():
        print(f"error: {args.directory} is not a directory", file=sys.stderr)
        return 2
    excludes = (*DEFAULT_EXCLUDES, *args.exclude)
    print(f"Auditing {root} ...")
    result = run_audit(root, excludes, include_env=args.include_env, skip_files=[args.output])
    try:
        args.output.write_text(build_report(result), encoding="utf-8")
    except OSError as exc:
        print(f"error: the report could not be written ({type(exc).__name__})", file=sys.stderr)
        return 1
    total = counts(result)
    print(f"Done: {result.examined} files examined, {result.scanned} scanned. Secret findings: {sum(total[s] for s in SEVERITIES)} (critical {total['critical']}, high {total['high']}, medium {total['medium']}, "
          f"low {total['low']}); configuration issues: {len(result.config_issues)}. Report: {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
