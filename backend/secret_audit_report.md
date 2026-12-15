# Secret and Configuration Audit

_Generated 2026-12-13 09:17 UTC. Directory: `backend`. Every value below is masked: a secret is never written whole._

## Critical: private keys, AWS credentials, database URLs with passwords, leaked env files

| File | Line | Type | Value (masked) | Context (secrets masked) |
|---|---|---|---|---|
| tests/test_governance.py (test) | 279 | url_with_credentials | `********` | `local = db.parse_url("postgresql://u:********@localhost:51239/caip_local?sslmode=disable")` |
| tests/test_governance.py (test) | 286 | url_with_credentials | `********` | `db.parse_url("mysql://user:********@host/db")` |
| tests/test_memory_decision_report.py (test) | 208 | url_with_credentials | `********` | `with mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(report, "fetch_rows", side_effect=RuntimeError("boom postgres://u:********@...` |
| tests/test_memory_decision_report.py (test) | 225 | url_with_credentials | `********` | `with mock.patch.dict(os.environ, {"GOVERNANCE_DATABASE_URL": "postgresql://someuser:********@127.0.0.1:5999/mydb"}):` |

## High: API keys and tokens

| File | Line | Type | Value (masked) | Context (secrets masked) |
|---|---|---|---|---|
| tests/test_cso_endpoint.py (test) | 216 | api_key | `sk-a********2345` | `self.agent.side_effect = RuntimeError("boom sk-a********2345 and the query text")` |
| tests/test_cto_chat_403.py (test) | 35 | token | `gi******t_` | `TOKEN = "gi******t_" + "B" * 40` |
| tests/test_executive_memory.py (test) | 535 | api_key | `pcsk********2345` | `with mock.patch.dict(os.environ, {"PINECONE_API_KEY": "pcsk********2345"}):` |
| tests/test_fetch_scheduler.py (test) | 155 | api_key | `sk-a********3456` | `sweeps = Sweeps(RuntimeError("Authorization: Bearer sk-a********3456"))` |
| tests/test_image_tool.py (test) | 32 | api_key | `verc********XYZ_` | `FAKE_BLOB_TOKEN = "verc********XYZ_" + "q" * 30` |
| tests/test_read_file_tool.py (test) | 30 | token | `gi******t_` | `TOKEN = "gi******t_" + "A" * 40  # a fake token: the tests prove it never leaks into a result` |
| tests/test_setup_scripts.py (test) | 34 | api_key | `sk-p********7890` | `OAI_KEY = "sk-p********7890"` |
| tests/test_tools.py (test) | 30 | token | `gi******t_` | `TOKEN = "gi******t_" + "A" * 40  # a fake token: the tests prove it never leaks into a result` |
| tests/test_tools.py (test) | 280 | token | `gi******t_` | `for content in ("token = 'gi******t_" + "B" * 30 + "'", "ghp_" + "C" * 30, "sk-ant-" + "D" * 20, "-----BEGIN RSA PRIVATE KEY----- ...` |

## Medium: passwords and other credentials

| File | Line | Type | Value (masked) | Context (secrets masked) |
|---|---|---|---|---|
| tests/test_governance_boot_guard.py (test) | 30 | password | `s3******91` | `PASSWORD = "s3******91"` |

## Low: code that mentions a private key header (no key material)

| File | Line | Type | Value (masked) | Context (secrets masked) |
|---|---|---|---|---|
| tests/test_strategy_memory.py (test) | 47 | private_key_marker | `(header only)` | `for secret in ("sk-ant-" + "Z" * 30, "github_pat_" + "A" * 40, "ghp_" + "B" * 30, "-----BEGIN RSA PRIVATE KEY----- ...` |
| tests/test_tools.py (test) | 280 | private_key_marker | `(header only)` | `for content in ("token = 'gi******t_" + "B" * 30 + "'", "ghp_" + "C" * 30, "sk-ant-" + "D" * 20, "-----BEGIN RSA PRIVATE KEY----- ...` |

## Configuration Issues

| File | Line | Issue | Severity | Context | Recommendation |
|---|---|---|---|---|---|
| app/main.py | 213 | missing_auth | high | `@app.post("/api/chat", response_model=ChatResponse)  ->  chat()` | Guard the endpoint with the shared key check (for example require_admin_key) in its first lines, or make it public on purpose and add 'audit_secrets: ignore' with a comment saying why. |
| app/main.py | 178 | hardcoded_localhost | medium | `"ALLOWED_ORIGINS", "http://localhost:3000,http://127.0.0.1:3000"` | Read the address from an environment variable (a localhost fallback is fine for development only, and production must set the variable). |

## .env.example

Placeholders only: 67 variables checked, 0 URLs with credentials checked, none holds a real-looking secret.

## Summary

- Files examined: **459** (scanned as text: **458**; skipped: 0; local env files not read: 1)
- Excluded: `venv`, `.venv`, `__pycache__`, `node_modules`, `.git`, `.pytest_cache`, `.mypy_cache`, `*.pyc`, `*.log`
- Secret findings: **16**: Critical 4, High 9, Medium 1, Low 2 (16 of them in test files)
- Configuration issues: **2** (hardcoded_localhost 1, missing_auth 1)

Local env files not read (they hold secrets by design; --include-env reads them): `.env`

Limits: regex and line based; a secret split over lines, built from pieces or encoded is missed; the missing-authentication check is a heuristic; git history is not searched.
