"""
The secret and configuration auditor (scripts/audit_secrets.py): the Cyber Defender's Step 3 of 3.

    cd backend; python -m unittest tests.test_audit_secrets

No network, no real secret: every file is made in a temporary directory, and every fake secret below is BUILT FROM PIECES ("sk-" + ...) so that this file does not hold a whole one and the auditor does not
flag its own test. Groups:
  1. Detection: each secret type, with its severity, and what is NOT a secret (placeholders, names, env reads, allow-listed lines).
  2. Masking: the shape of a masked value, the context line, masking by position, and that no whole secret reaches the report or the screen.
  3. Exclusion and file handling: venv, __pycache__, node_modules, .git, *.pyc, *.log, binary and non-UTF-8 files, the local .env, progress lines.
  4. Configuration checks: CORS, debug, http://, localhost, missing authentication, and what is out of scope (tests, comments).
  5. .env.example validation and tracked .env files.
  6. The report (structure, severity grouping, the clean report) and the command line.

What these tests cannot show: that the patterns find every real secret. They are regexes over lines; the limits are written in the script's docstring and in every report.
"""

import contextlib
import io
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = BACKEND_DIR / "scripts"
for _path in (BACKEND_DIR, SCRIPTS_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import audit_secrets as a  # noqa: E402

NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
OPENAI = "sk-" + "Ab3dE6gH" + "9jK2mN5p" + "Q8sT1vX4"
NEON = "np" + "g_" + "Zk4Wq8Rt2Yx7"
AWS = "AK" + "IA" + "ABCD1234EFGH5678"
PASSWORD = "Tr0ub4dor" + "3xYzQ"  # audit_secrets: ignore (a fake, built from pieces)
TOKEN = "tk_live_" + "9fA3bC7dE1gH5jK8"  # audit_secrets: ignore (a fake, built from pieces)
BEARER = "eyJhbGciOiJIUzI1NiJ9" + ".a1b2c3d4e5f6"
PEM_HEAD = "-----BEGIN " + "RSA PRIVATE KEY" + "-----"
PEM_BODY = "MIIEowIBAAKCAQEA" * 3
ALL_SECRETS = (OPENAI, NEON, AWS, PASSWORD, TOKEN, BEARER, PEM_BODY)


def make_tree(files):
    """A temporary directory holding {relative path: text or bytes}; returns (the TemporaryDirectory, its Path)."""
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
    return tmp, root


def audit(files, tracked=(), excludes=a.DEFAULT_EXCLUDES, **kwargs):
    """run_audit over a temporary tree, with git's answer about tracked files scripted."""
    tmp, root = make_tree(files)
    with tmp, mock.patch.object(a, "tracked_env_files", return_value=list(tracked)):
        return a.run_audit(root, excludes, log=lambda m: None, **kwargs)


class DetectionTests(unittest.TestCase):
    def test_each_secret_type_is_found_with_its_severity(self):
        cases = (
            (f'api_key = "{OPENAI}"', "api_key", "high"), (f'API_KEY = "{OPENAI}"', "api_key", "high"), (f'client = Client("{OPENAI}")', "api_key", "high"), (f'NEON = "{NEON}"', "api_key", "high"),
            (f'db_password = "{PASSWORD}"', "password", "medium"), (f'PASSWORD = "{PASSWORD}"', "password", "medium"), (f'password = "{PASSWORD}"', "password", "medium"),
            (f'token = "{TOKEN}"', "token", "high"), (f'TOKEN = "{TOKEN}"', "token", "high"), (f'headers = {{"Authorization": "Bearer {BEARER}"}}', "token", "high"),
            (f'url = "postgres://admin:{PASSWORD}@db.internal.corp.io:5432/app"', "url_with_credentials", "critical"), (f'url = "mongodb://root:{PASSWORD}@mongo.corp.io/db"', "url_with_credentials", "critical"),
            (f'aws = "{AWS}"', "aws_key", "critical"),
        )
        for line, kind, severity in cases:
            with self.subTest(line=line[:30]):
                found = a.scan_text(line, "app/x.py")
                self.assertIn((kind, severity), [(f.kind, f.severity) for f in found], line[:40])

    def test_a_private_key_with_key_material_is_critical(self):
        for head in (PEM_HEAD, "-----BEGIN " + "PRIVATE KEY" + "-----"):
            found = a.scan_text(f"{head}\n{PEM_BODY}\n-----END PRIVATE KEY-----\n", "keys/server.pem")
            self.assertEqual([(f.kind, f.severity, f.line) for f in found], [("private_key", "critical", 1)])

    def test_a_private_key_header_with_no_key_material_is_only_a_low_marker(self):
        found = a.scan_text(f're.compile(r"{PEM_HEAD}")\n', "app/scan.py")
        self.assertEqual([(f.kind, f.severity) for f in found], [("private_key_marker", "low")])

    def test_the_line_number_is_the_line_of_the_secret(self):
        found = a.scan_text(f'import os\n\n# config\nAPI_KEY = "{OPENAI}"\n', "app/x.py")
        self.assertEqual([f.line for f in found], [4])

    def test_placeholders_names_and_env_reads_are_not_secrets(self):
        clean = (
            'api_key = "your-api-key-here"', 'API_KEY = "changeme"', 'password = "${DB_PASSWORD}"', 'PASSWORD = "<password>"', 'token = "xxxxxxxxxxxx"', 'db_password = "password"',
            'url = "postgresql://user:password@localhost:5432/dbname"', 'url = "postgres://u:p@localhost:1/db"', 'url = "postgresql://user:hunter2x@db.example.com:5432/prod"',
            'refresh_token = "refresh_token"', 'header = "X-Internal-Admin-Key"', 'api_key = os.getenv("OPENAI_API_KEY")', 'key = settings.api_key', 'password = request.form["password"]',
            'token = "short"', 'secret = "abc"', 'aws = "AKIAXXXXXXXXXXXXXXXX"',
        )
        for line in clean:
            with self.subTest(line=line):
                self.assertEqual(a.scan_text(line, "app/x.py"), [], line)

    def test_an_allow_listed_line_is_skipped(self):
        self.assertEqual(a.scan_text(f'KEY = "{OPENAI}"  # pragma: allowlist secret\n', "app/x.py"), [])
        self.assertEqual(a.scan_text(f'KEY = "{OPENAI}"  # audit_secrets: ignore\n', "app/x.py"), [])

    def test_two_secrets_on_one_line_are_both_found_once(self):
        found = a.scan_text(f'x = ("{OPENAI}", "{AWS}", "{OPENAI}")\n', "app/x.py")
        self.assertEqual(sorted(f.kind for f in found), ["api_key", "aws_key"])

    def test_findings_in_test_files_are_marked_and_counted_apart(self):
        result = audit({"tests/test_x.py": f'KEY = "{OPENAI}"\n', "app/y.py": f'KEY = "{OPENAI}"\n'})
        self.assertEqual(sorted((f.path, f.in_tests) for f in result.findings), [("app/y.py", False), ("tests/test_x.py", True)])
        self.assertEqual(a.counts(result)["in_tests"], 1)

    def test_a_very_long_line_is_bounded_and_fast(self):
        import time

        started = time.perf_counter()
        a.scan_text("x" * 2_000_000 + f' KEY = "{OPENAI}"', "app/min.js")
        a.scan_text('password = "' + "a" * 500_000, "app/x.py")
        self.assertLess(time.perf_counter() - started, 3.0)


class MaskingTests(unittest.TestCase):
    def test_the_mask_shows_first_4_and_last_4_of_a_long_secret_and_less_of_a_short_one(self):
        self.assertEqual(a.mask(OPENAI), OPENAI[:4] + "********" + OPENAI[-4:])
        self.assertEqual(a.mask("a" * 12), "aa" + "******" + "aa")  # 4 + 4 of 12 would reveal two thirds of it
        self.assertEqual(a.mask("short"), "********")
        self.assertEqual(a.mask(""), "********")

    def test_the_mask_is_a_fixed_width_so_the_length_is_not_given_away(self):
        self.assertEqual(len(a.mask("x" * 20)), len(a.mask("x" * 200)))

    def test_what_is_hidden_is_hidden_for_every_secret_type(self):
        for secret in ALL_SECRETS[:-1]:
            hidden = a.mask(secret)
            self.assertNotEqual(hidden, secret)
            self.assertNotIn(secret[4:-4], hidden)

    def test_the_context_line_has_the_secret_masked_and_the_rest_of_the_code_intact(self):
        found = a.scan_text(f'    api_key = "{OPENAI}"  # the key\n', "app/x.py")[0]
        self.assertNotIn(OPENAI, found.context)
        self.assertNotIn(OPENAI[4:-4], found.context)
        self.assertIn('api_key = "' + OPENAI[:4], found.context)
        self.assertEqual(found.masked, OPENAI[:4] + "********" + OPENAI[-4:])

    def test_a_short_password_is_masked_by_position_not_everywhere_it_appears(self):
        line = f'PASSWORD = "{PASSWORD[:9]}"  # {PASSWORD[:9]}'
        found = a.scan_text(line, "app/x.py")[0]
        self.assertNotIn(PASSWORD[:9], found.context.split("#")[0])
        self.assertIn("# " + PASSWORD[:9], found.context)  # the comment is not the secret: only the assigned value was masked

    def test_a_private_key_line_is_cut_after_its_header(self):
        found = a.scan_text(f"{PEM_HEAD}{PEM_BODY}\n", "k.pem")[0]
        self.assertNotIn(PEM_BODY, found.context)
        self.assertEqual(found.masked, "-----****-----")

    def test_no_whole_secret_is_in_the_report_or_on_the_screen(self):
        files = {"app/a.py": f'KEY = "{OPENAI}"\nNEON = "{NEON}"\nPASSWORD = "{PASSWORD}"\nTOKEN = "{TOKEN}"\nAWS = "{AWS}"\nH = "Bearer {BEARER}"\n'
                             f'U = "postgres://admin:{PASSWORD}@db.corp.io/x"\n', "keys/k.pem": f"{PEM_HEAD}\n{PEM_BODY}\n-----END-----\n"}
        report = a.build_report(audit(files), NOW)
        for secret in ALL_SECRETS:
            self.assertNotIn(secret, report)
        tmp, root = make_tree(files)
        out = io.StringIO()
        with tmp, mock.patch.object(a, "tracked_env_files", return_value=[]), contextlib.redirect_stdout(out):
            a.main(["--directory", str(root), "--output", str(root.parent / "audit_test_report.md")])
        (root.parent / "audit_test_report.md").unlink(missing_ok=True)
        for secret in ALL_SECRETS:
            self.assertNotIn(secret, out.getvalue())

    def test_a_secret_in_a_configuration_context_line_is_masked_too(self):
        result = audit({"app/m.py": f'URL = "http://admin:{PASSWORD}@prod.corp.io/x"  # insecure\n'})
        self.assertTrue(result.config_issues)  # insecure_http
        self.assertNotIn(PASSWORD, " ".join(c.context for c in result.config_issues))
        self.assertEqual([f.kind for f in result.findings], ["url_with_credentials"])  # and the password in an http:// URL is itself a finding
        self.assertNotIn(PASSWORD, a.build_report(result, NOW))


class ExclusionAndFileHandlingTests(unittest.TestCase):
    LEAK = f'KEY = "{OPENAI}"\n'

    def test_excluded_directories_and_file_types_are_never_scanned(self):
        files = {"venv/lib/x.py": self.LEAK, "__pycache__/y.py": self.LEAK, "node_modules/z/index.js": self.LEAK, ".git/config.txt": self.LEAK, "app/deep/__pycache__/m.py": self.LEAK,
                 "app/m.pyc": self.LEAK, "app/run.log": self.LEAK, "app/ok.py": self.LEAK}
        result = audit(files)
        self.assertEqual([f.path for f in result.findings], ["app/ok.py"])
        self.assertEqual(result.examined, 1)

    def test_a_directory_pattern_with_a_trailing_slash_and_an_extra_exclude_work(self):
        files = {"vendor/x.py": self.LEAK, "app/ok.py": self.LEAK}
        self.assertEqual(sorted(f.path for f in audit(files, excludes=(*a.DEFAULT_EXCLUDES, "vendor/")).findings), ["app/ok.py"])
        self.assertEqual(sorted(f.path for f in audit(files).findings), ["app/ok.py", "vendor/x.py"])

    def test_excluded_directories_are_not_even_entered(self):
        tmp, root = make_tree({"venv/a.py": "x", "app/b.py": "y"})
        with tmp:
            seen = [p.relative_to(root).as_posix() for p in a.iter_files(root, a.DEFAULT_EXCLUDES)]
        self.assertEqual(seen, ["app/b.py"])

    def test_binary_non_utf8_and_oversized_files_are_skipped_with_a_reason_and_never_crash(self):
        files = {"img/logo.png": b"\x89PNG\r\n" + self.LEAK.encode(), "data/blob.dat": b"abc\x00def" + self.LEAK.encode(), "data/undecodable.txt": b"\x81\x8d\x8f\x90\x9d " + self.LEAK.encode(), "app/ok.py": self.LEAK}
        result = audit(files)
        self.assertEqual([f.path for f in result.findings], ["app/ok.py"])
        self.assertEqual(dict(result.skipped), {"img/logo.png": "binary file type", "data/blob.dat": "binary content", "data/undecodable.txt": "not UTF-8, UTF-16 or cp1252 text"})

    def test_cp1252_text_is_read_not_skipped_because_windows_console_logs_are_saved_that_way(self):
        result = audit({"logs/run.txt": b"temp 32 \xb0C, caf\xe9 \x96 " + self.LEAK.encode("cp1252"), "app/ok.py": "x = 1\n"})
        self.assertEqual([f.path for f in result.findings], ["logs/run.txt"])
        self.assertEqual(result.skipped, [])
        with mock.patch.object(a, "MAX_FILE_BYTES", 10):
            self.assertIn("larger than", audit({"big.py": self.LEAK}).skipped[0][1])

    def test_utf16_text_is_read_as_text_because_windows_powershell_writes_it(self):
        import codecs

        files = {"notes/out.txt": self.LEAK.encode("utf-16"), "notes/out_be.txt": codecs.BOM_UTF16_BE + self.LEAK.encode("utf-16-be"), "app/ok.py": "x = 1\n"}
        result = audit(files)
        self.assertEqual(sorted(f.path for f in result.findings), ["notes/out.txt", "notes/out_be.txt"])
        self.assertEqual(result.skipped, [])  # neither is "binary content" any more

    def test_the_local_env_file_is_not_read_by_default_but_is_listed(self):
        files = {".env": f'OPENAI_API_KEY="{OPENAI}"\n', ".env.local": f'K="{OPENAI}"\n', "app/ok.py": "x = 1\n"}
        result = audit(files)
        self.assertEqual(result.findings, [])
        self.assertEqual(sorted(result.env_files_not_read), [".env", ".env.local"])
        self.assertTrue(audit(files, include_env=True).findings)

    def test_env_example_is_not_a_local_env_file(self):
        self.assertFalse(a.is_env_file(".env.example"))
        self.assertTrue(all(a.is_env_file(n) for n in (".env", ".env.local", ".env.production", "prod.env")))

    def test_the_report_file_itself_is_never_scanned(self):
        tmp, root = make_tree({"report.md": self.LEAK, "app/ok.py": "x = 1\n"})
        with tmp, mock.patch.object(a, "tracked_env_files", return_value=[]):
            result = a.run_audit(root, a.DEFAULT_EXCLUDES, skip_files=[root / "report.md"], log=lambda m: None)
        self.assertEqual((result.findings, result.examined), ([], 1))

    def test_progress_is_printed_every_10_files(self):
        lines = []
        tmp, root = make_tree({f"app/f{i:02}.py": "x = 1\n" for i in range(25)})
        with tmp, mock.patch.object(a, "tracked_env_files", return_value=[]):
            a.run_audit(root, a.DEFAULT_EXCLUDES, log=lines.append)
        self.assertEqual(len(lines), 2)
        self.assertIn("10 files", lines[0])
        self.assertIn("20 files", lines[1])

    def test_one_file_failing_is_reported_and_the_others_are_still_checked(self):
        real = a.scan_text

        def flaky(text, rel, in_tests=False):
            if rel == "app/bad.py":
                raise RuntimeError("boom")
            return real(text, rel, in_tests)

        with mock.patch.object(a, "scan_text", side_effect=flaky), self.assertLogs("audit_secrets", level="ERROR"):
            result = audit({"app/bad.py": self.LEAK, "app/ok.py": self.LEAK})
        self.assertEqual([f.path for f in result.findings], ["app/ok.py"])
        self.assertEqual(result.skipped, [("app/bad.py", "the check failed (RuntimeError)")])


class ConfigurationCheckTests(unittest.TestCase):
    def test_each_misconfiguration_is_found_with_a_recommendation(self):
        cases = (
            ('app.add_middleware(CORSMiddleware, allow_origins=["*"])', "cors_wildcard"), ('app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:3000"])', "cors_localhost"),
            ("DEBUG = True", "debug_mode"), ("app = FastAPI(debug=True)", "debug_mode"), ('API = "http://api.partner.io/v1"', "insecure_http"), ('DB_HOST = "localhost"', "hardcoded_localhost"),
            ('url = "http://127.0.0.1:8000/api"', "hardcoded_localhost"),
        )
        for code, kind in cases:
            with self.subTest(code=code):
                found = a.check_config(code + "\n", "app/main.py")
                self.assertIn(kind, [c.kind for c in found])
                self.assertTrue(all(c.recommendation and c.context and c.line == 1 for c in found))

    def test_what_is_fine_is_not_reported(self):
        for code in ("app.add_middleware(CORSMiddleware, allow_origins=ALLOWED_ORIGINS)", "DEBUG = False", 'debug = os.getenv("DEBUG") == "1"', 'url = "https://api.partner.io"',
                     'host = os.getenv("DB_HOST")', 'if host == "localhost":', 'LOCAL_HOSTS = ("localhost", "127.0.0.1")', "# DEBUG = True  (a comment)", 'NS = "http://www.w3.org/2000/svg"',
                     'DOC = "see http://example.com/docs"', "DEBUG = True  # audit_secrets: ignore"):
            with self.subTest(code=code):
                self.assertEqual(a.check_config(code + "\n", "app/main.py"), [], code)

    def test_a_localhost_default_next_to_an_env_read_is_listed_at_low_severity(self):
        found = a.check_config('HOST = os.getenv("HOST", "localhost")\nURL = "http://localhost:3000"\n', "app/x.py")
        self.assertEqual([(c.line, c.kind, c.severity) for c in found], [(1, "hardcoded_localhost", "low"), (2, "hardcoded_localhost", "medium")])

    def test_configuration_is_checked_in_production_code_only(self):
        bad = 'DEBUG = True\nURL = "http://localhost:3000"\n'
        for path in ("tests/test_x.py", "app/test_y.py", "scripts/run.py", "docs/x.py", "logs/x.py", "README.md", "app/data.json"):
            with self.subTest(path=path):
                self.assertEqual(a.check_config(bad, path), [])
        self.assertTrue(a.check_config(bad, "app/core/settings.py"))

    def test_an_endpoint_with_no_auth_is_reported_and_one_with_auth_is_not(self):
        code = ('@router.post("/api/danger")\nasync def danger(request):\n    return do_it(request)\n\n'
                '@router.get("/api/safe")\nasync def safe(x_internal_admin_key: str | None = Header(default=None)):\n    require_admin_key(x_internal_admin_key)\n    return 1\n\n'
                '@router.get("/api/dep")\nasync def dep(user=Depends(get_current_user)):\n    return 1\n\n'
                '@app.get("/api/health")\nasync def health():\n    return {"status": "ok"}\n\n'
                '@router.get("/api/open")\nasync def open_read():\n    return 1\n')
        found = a.check_missing_auth(code, "app/api/x.py")
        self.assertEqual([(c.kind, c.line, c.severity) for c in found], [("missing_auth", 1, "high"), ("missing_auth", 18, "medium")])  # a write is worse than a read
        self.assertIn("danger", found[0].context)

    def test_an_endpoint_can_be_marked_public_on_purpose(self):
        code = '@router.get("/api/public")  # audit_secrets: ignore (public on purpose)\nasync def public():\n    return 1\n'
        self.assertEqual(a.check_missing_auth(code, "app/api/x.py"), [])

    def test_a_router_with_router_level_dependencies_is_trusted(self):
        code = 'router = APIRouter(dependencies=[Depends(require_key)])\n\n@router.get("/api/x")\nasync def x():\n    return 1\n'
        self.assertEqual(a.check_missing_auth(code, "app/api/x.py"), [])

    def test_a_file_that_is_not_valid_python_is_not_a_crash(self):
        with self.assertLogs("audit_secrets", level="WARNING"):
            self.assertEqual(a.check_missing_auth('@router.get("/x")\ndef broken(:\n', "app/api/x.py"), [])


REAL_DB = "postgresql://neondb_owner:" + NEON + "@ep-cool-sky-123456.us-east-2.aws.neon.tech/neondb?sslmode=require"
GOOD_ENV_EXAMPLE = ("# the backend's settings\nDATABASE_URL=postgresql://user:password@localhost:5432/dbname\nOPENAI_API_KEY=\nANTHROPIC_API_KEY=your-key-here\nINTERNAL_ADMIN_KEY=change-me\n"
                    "PINECONE_API_KEY=<your pinecone key>\nALLOWED_ORIGINS=http://localhost:3000\nENABLE_X=true\n")


def validate(text):
    tmp, root = make_tree({".env.example": text})
    with tmp:
        return a.validate_env_example(root / ".env.example")


class EnvExampleTests(unittest.TestCase):
    def test_a_file_of_placeholders_is_clean(self):
        findings, info = validate(GOOD_ENV_EXAMPLE)
        self.assertEqual((findings, info["status"], info["variables"], info["urls_checked"]), ([], "clean", 7, 1))

    def test_a_real_database_url_in_env_example_is_critical_and_masked(self):
        findings, info = validate(f"DATABASE_URL={REAL_DB}\n")
        self.assertEqual([(f.kind, f.severity, f.line, f.path) for f in findings], [("env_example_secret", "critical", 1, ".env.example")])
        self.assertEqual(info["status"], "secrets")
        self.assertNotIn(NEON, findings[0].context + findings[0].masked)
        self.assertIn("neondb_owner", findings[0].context)  # the user name is not the secret; the password is

    def test_real_looking_keys_are_critical_whatever_the_variable_is_called(self):
        for line in (f"OPENAI_API_KEY={OPENAI}", f"SOME_VALUE={OPENAI}", f'ANTHROPIC_API_KEY="{OPENAI}"', f"AWS_ACCESS_KEY_ID={AWS}", f"INTERNAL_ADMIN_KEY={PASSWORD}{PASSWORD}"):
            with self.subTest(line=line[:25]):
                findings, _ = validate(line + "\n")
                self.assertEqual([f.severity for f in findings], ["critical"], line[:30])
                self.assertNotIn(line.split("=", 1)[1].strip('"'), findings[0].context)

    def test_empty_and_placeholder_values_and_comments_are_never_flagged(self):
        for line in ("OPENAI_API_KEY=", "OPENAI_API_KEY=''", "KEY=your-key-here", "PASSWORD=password", "# KEY=" + OPENAI, "DATABASE_URL=postgresql://user:password@localhost:5432/dbname",
                     "DATABASE_URL=postgresql://user:${DB_PASSWORD}@localhost/db", "TOKEN=<token>", "TOKEN=xxxxxxxxxxxxxxxxxxxx", f"KEY={OPENAI}  # pragma: allowlist secret"):
            with self.subTest(line=line[:30]):
                self.assertEqual(validate(line + "\n")[0], [])

    def test_a_missing_env_example_is_reported_in_the_report(self):
        result = audit({"app/ok.py": "x = 1\n"})
        self.assertEqual(result.env_example["status"], "missing")
        self.assertIn("does not exist", a.build_report(result, NOW))

    def test_a_real_secret_in_env_example_is_one_critical_finding_in_the_audit_and_not_two(self):
        result = audit({".env.example": f"DATABASE_URL={REAL_DB}\n"})
        self.assertEqual([(f.kind, f.severity) for f in result.findings], [("env_example_secret", "critical")])
        report = a.build_report(result, NOW)
        self.assertIn("CRITICAL", report)
        self.assertNotIn(NEON, report)

    def test_a_clean_env_example_says_so(self):
        result = audit({".env.example": GOOD_ENV_EXAMPLE})
        self.assertEqual(result.findings, [])
        self.assertIn("Placeholders only", a.build_report(result, NOW))

    def test_a_tracked_env_file_is_critical_and_its_contents_are_never_read(self):
        result = audit({".env": f'K="{OPENAI}"\n'}, tracked=[".env"])
        self.assertEqual([(f.kind, f.severity, f.path) for f in result.findings], [("env_file_tracked", "critical", ".env")])
        self.assertNotIn(OPENAI, a.build_report(result, NOW))

    def test_tracked_env_files_asks_git_and_ignores_templates(self):
        done = mock.Mock(returncode=0, stdout=".env.example\n.env\nconfig/.env.production\napp/main.py\n")
        with mock.patch.object(a.subprocess, "run", return_value=done):
            self.assertEqual(a.tracked_env_files(Path(".")), [".env", "config/.env.production"])
        with mock.patch.object(a.subprocess, "run", side_effect=FileNotFoundError):
            self.assertEqual(a.tracked_env_files(Path(".")), [])
        with mock.patch.object(a.subprocess, "run", return_value=mock.Mock(returncode=128, stdout="")):
            self.assertEqual(a.tracked_env_files(Path(".")), [])


class ReportTests(unittest.TestCase):
    FILES = {"app/a.py": f'KEY = "{OPENAI}"\nPASSWORD = "{PASSWORD}"\nAWS = "{AWS}"\nDEBUG = True\n', "app/b.py": f'TOKEN = "{TOKEN}"\n', "tests/test_c.py": f'KEY = "{OPENAI}"\n', ".env.example": GOOD_ENV_EXAMPLE}

    def test_the_report_has_every_section_in_order(self):
        report = a.build_report(audit(self.FILES), NOW)
        order = ["# Secret and Configuration Audit", "## Critical", "## High", "## Medium", "## Configuration Issues", "## .env.example", "## Summary"]
        positions = [report.index(heading) for heading in order]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("2026-12-13 12:00 UTC", report)

    def test_findings_are_grouped_under_their_severity(self):
        report = a.build_report(audit(self.FILES), NOW)
        critical, rest = report.split("## High")[0], report.split("## High")[1]
        high, medium = rest.split("## Medium")[0], rest.split("## Medium")[1].split("## Configuration")[0]
        self.assertIn("| aws_key |", critical)
        self.assertNotIn("| password |", critical + high)
        self.assertIn("| api_key |", high)
        self.assertIn("| token |", high)
        self.assertIn("| password |", medium)
        self.assertNotIn("| aws_key |", high + medium)

    def test_each_finding_row_has_path_line_type_masked_value_and_context(self):
        report = a.build_report(audit(self.FILES), NOW)
        row = next(line for line in report.splitlines() if line.startswith("| app/a.py") and "aws_key" in line)
        self.assertRegex(row, r"^\| app/a\.py \| 3 \| aws_key \| `AKIA\*{8}5678` \| `AWS = \"AKIA\*{8}5678\"` \|$")

    def test_configuration_issues_have_a_recommendation_column(self):
        report = a.build_report(audit(self.FILES), NOW)
        section = report.split("## Configuration Issues")[1].split("## .env.example")[0]
        self.assertIn("| File | Line | Issue | Severity | Context | Recommendation |", section)
        self.assertIn("debug_mode", section)
        self.assertIn("environment variable", section)

    def test_the_summary_counts_files_and_findings_by_severity(self):
        result = audit(self.FILES)
        summary = a.build_report(result, NOW).split("## Summary")[1]
        self.assertIn("Files examined: **4**", summary)
        self.assertIn("Critical 1, High 3, Medium 1, Low 0 (1 of them in test files)", summary)
        self.assertIn("Configuration issues: **1** (debug_mode 1)", summary)
        self.assertEqual(a.counts(result), {"critical": 1, "high": 3, "medium": 1, "low": 0, "in_tests": 1})

    def test_a_clean_codebase_says_no_secrets_found(self):
        result = audit({"app/ok.py": 'import os\nKEY = os.getenv("OPENAI_API_KEY")\nprint("hello")\n', ".env.example": GOOD_ENV_EXAMPLE})
        report = a.build_report(result, NOW)
        self.assertIn("**No secrets found.** No configuration issues found either.", report)
        self.assertEqual((result.findings, result.config_issues), ([], []))
        self.assertIn("Critical 0, High 0, Medium 0, Low 0", report)
        self.assertEqual(report.count("None found."), 4)  # critical, high, medium, configuration

    def test_configuration_issues_with_no_secrets_is_not_called_clean(self):
        report = a.build_report(audit({"app/m.py": "DEBUG = True\n", ".env.example": GOOD_ENV_EXAMPLE}), NOW)
        self.assertIn("**No secrets found.** Configuration issues were found", report)
        self.assertNotIn("No configuration issues found either", report)

    def test_skipped_files_and_unread_env_files_are_listed_so_a_gap_is_visible(self):
        report = a.build_report(audit({"img/a.png": b"\x89PNG", "data/x.dat": b"a\x00b", ".env": "K=1\n", "app/ok.py": "x = 1\n"}), NOW)
        self.assertIn("binary file type: 1", report)
        self.assertIn("binary content: 1", report)
        self.assertIn("Local env files not read", report)

    def test_a_pipe_or_backtick_in_a_line_cannot_break_the_table(self):
        result = audit({"app/a.py": f'x = "a | b `c`"; KEY = "{OPENAI}"\n'})
        row = next(line for line in a.build_report(result, NOW).splitlines() if line.startswith("| app/a.py"))
        self.assertEqual(row.replace("\\|", "").count("|"), 6)


class CommandLineTests(unittest.TestCase):
    def run_main(self, files, extra=()):
        tmp, root = make_tree(files)
        out = io.StringIO()
        with tmp, mock.patch.object(a, "tracked_env_files", return_value=[]), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            output = root.parent / "audit_cli_test.md"
            code = a.main(["--directory", str(root), "--output", str(output), *extra])
            text = output.read_text(encoding="utf-8") if output.exists() else None
            output.unlink(missing_ok=True)
        return code, out.getvalue(), text

    def test_it_writes_the_report_and_prints_a_summary_line(self):
        code, out, text = self.run_main({"app/a.py": f'KEY = "{OPENAI}"\n'})
        self.assertEqual(code, 0)  # findings do not change the exit code: the report is the result
        self.assertIn("Done: 1 files examined", out)
        self.assertIn("high 1", out)
        self.assertTrue(text.startswith("# Secret and Configuration Audit"))

    def test_the_exclude_option_adds_to_the_defaults(self):
        _, _, text = self.run_main({"vendor/x.py": f'KEY = "{OPENAI}"\n', "venv/y.py": f'KEY = "{OPENAI}"\n'}, ["--exclude", "vendor"])
        self.assertIn("No secrets found", text)
        self.assertIn("`vendor`", text)

    def test_include_env_reads_the_local_env_files(self):
        files = {".env": f'OPENAI_API_KEY="{OPENAI}"\n'}
        self.assertIn("No secrets found", self.run_main(files)[2])
        self.assertNotIn("No secrets found", self.run_main(files, ["--include-env"])[2])

    def test_a_missing_directory_is_exit_2_and_an_unwritable_report_is_exit_1(self):
        out = io.StringIO()
        with contextlib.redirect_stderr(out):
            self.assertEqual(a.main(["--directory", str(BACKEND_DIR / "no_such_dir_xyz")]), 2)
        tmp, root = make_tree({"app/a.py": "x = 1\n"})
        with tmp, mock.patch.object(a, "tracked_env_files", return_value=[]), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(out):
            self.assertEqual(a.main(["--directory", str(root), "--output", str(root / "no_dir" / "r.md")]), 1)

    def test_the_defaults_match_the_brief(self):
        args = a.build_parser().parse_args([])
        self.assertEqual((args.output, args.directory, args.exclude, args.include_env), (Path("secret_audit_report.md"), BACKEND_DIR, [], False))
        self.assertEqual(a.PROGRESS_EVERY, 10)
        for pattern in ("venv", "__pycache__", "node_modules", ".git", "*.pyc", "*.log"):
            self.assertIn(pattern, a.DEFAULT_EXCLUDES)


if __name__ == "__main__":
    unittest.main()
