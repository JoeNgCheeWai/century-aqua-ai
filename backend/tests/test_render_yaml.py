"""
render.yaml: the production service, the STAGING service (caip-backend-staging) that watches the memory controller (enforce mode, like production), and the
caip-sustainable-fetcher Cron Job (backend/scripts/sustainable_fetcher.py).

    cd backend; python -m unittest tests.test_render_yaml

What this proves: the file parses; the three services are what the design doc (section K) and the Sustainable Fetcher docs say; staging's
environment variables are an exact copy of production's (so none can be forgotten or drift), with MEMORY_CONTROLLER_MODE=enforce and
COO_AUTO_APPROVAL off on BOTH; no secret has a literal value; production's definition was not pointed at the feature branch; the cron job is a
real Cron Job (not a web service a schedule could not run on) with a valid cron expression and no literal secret value.

What it does NOT prove, and cannot: that Render accepts the file (the official Blueprint schema was checked by hand, see the design doc: the file is valid and deliberately
broken copies are rejected; that check needs the jsonschema package and the network, so it is not part of this suite), that any service exists, or what database a deployed
staging service is pointed at (GOVERNANCE_DATABASE_URL is a dashboard secret, never in this file). Skipped if PyYAML is not installed (it is a dependency of PyMuPDF, not
a direct requirement of this project).
"""

import re
import sys
import unittest
import unittest.mock
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

DEAD_BRANCH = "feat/memory-controller"  # staging used to follow it; it is not on origin (git ls-remote --heads origin feat/memory-controller prints nothing)
STAGING_BRANCH = "main"
DELIBERATE_DIFFERENCES = ("PINECONE_NAMESPACE", "KNOWLEDGE_INGEST", "ENABLE_JIT_FETCH")  # the ONLY variables allowed to differ between production and staging (staging does not fetch until the owner has checked which index it writes to)
SECRETISH = re.compile(r"(_KEY|_SECRET|_TOKEN|_PIN|_PAT|DATABASE_URL)$")  # suffixes, so CAO_MAX_TOKENS (a number cap) is not mistaken for a secret


@unittest.skipIf(yaml is None, "PyYAML is not installed")
class RenderYamlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = (REPO_DIR / "render.yaml").read_text(encoding="utf-8")
        cls.doc = yaml.safe_load(cls.text)
        cls.services = {s["name"]: s for s in cls.doc["services"]}
        cls.main = cls.services["caip-backend"]
        cls.staging = cls.services["caip-backend-staging"]
        cls.cron = cls.services["caip-sustainable-fetcher"]

    @staticmethod
    def env(service):
        return {v["key"]: v for v in service["envVars"]}

    def test_there_are_exactly_three_services_with_unique_names(self):
        names = [s["name"] for s in self.doc["services"]]
        self.assertEqual(sorted(names), ["caip-backend", "caip-backend-staging", "caip-sustainable-fetcher"])
        self.assertEqual({s["type"] for s in self.doc["services"]}, {"web", "cron"})

    def test_there_are_exactly_two_web_services(self):
        web_names = sorted(s["name"] for s in self.doc["services"] if s["type"] == "web")
        self.assertEqual(web_names, ["caip-backend", "caip-backend-staging"])

    def test_staging_follows_main_because_the_memory_controller_branch_no_longer_exists(self):
        self.assertEqual(self.staging["branch"], STAGING_BRANCH)

    def test_neither_web_service_names_the_dead_branch_as_its_branch(self):
        for service in (self.main, self.staging):
            self.assertNotEqual(service["branch"], DEAD_BRANCH)
            self.assertNotIn(f"branch: {DEAD_BRANCH}", self.text)

    def test_production_is_locked_to_main_by_name(self):
        self.assertEqual(self.main["branch"], "main")
        self.assertNotIn(DEAD_BRANCH, repr(self.main))

    def test_production_keeps_its_own_auto_deploy_setting_and_staging_deploys_on_every_commit(self):
        self.assertIs(self.main["autoDeploy"], True)  # unchanged: production still redeploys on a push, now only to main
        self.assertEqual(self.staging["autoDeployTrigger"], "commit")
        self.assertNotIn("autoDeploy", self.staging)  # the deprecated field: only the new one, so the two cannot disagree
        self.assertNotIn("autoDeployTrigger", self.main)  # the deprecated field is production's, and the two are never mixed on one service

    def test_staging_builds_the_same_image_the_same_way(self):
        for field in ("type", "runtime", "dockerfilePath", "dockerContext", "plan", "healthCheckPath"):
            self.assertEqual(self.staging[field], self.main[field], field)
        for field in ("repo", "rootDir", "dockerCommand", "startCommand", "buildCommand", "domains", "region", "disk", "scaling", "numInstances"):
            self.assertNotIn(field, self.staging, field)  # nothing that would make it a different deployment

    def test_staging_has_every_environment_variable_production_has_in_the_same_order(self):
        self.assertEqual([v["key"] for v in self.staging["envVars"]], [v["key"] for v in self.main["envVars"]])

    def test_each_variable_is_identical_except_the_one_deliberate_difference(self):
        main, staging = self.env(self.main), self.env(self.staging)
        for key, var in main.items():
            if key in DELIBERATE_DIFFERENCES:
                continue
            self.assertEqual(staging[key], var, key)
        self.assertEqual({k for k in main if main[k] != staging[k]}, set(DELIBERATE_DIFFERENCES))

    def test_the_pinecone_namespaces_are_set_explicitly_and_differ(self):
        self.assertEqual(self.env(self.main)["PINECONE_NAMESPACE"], {"key": "PINECONE_NAMESPACE", "value": "executive_memory"})
        self.assertEqual(self.env(self.staging)["PINECONE_NAMESPACE"], {"key": "PINECONE_NAMESPACE", "value": "executive_memory_staging"})

    def test_staging_never_uses_the_namespace_production_uses_or_the_librarys_default(self):
        namespace = self.env(self.staging)["PINECONE_NAMESPACE"]["value"]
        self.assertNotEqual(namespace, self.env(self.main)["PINECONE_NAMESPACE"]["value"])
        self.assertNotIn(namespace, ("", "__default__"))

    def test_both_namespaces_are_names_the_code_accepts(self):
        from app.rag import vector_db

        for service in (self.main, self.staging):
            with unittest.mock.patch.dict("os.environ", {"PINECONE_NAMESPACE": self.env(service)["PINECONE_NAMESPACE"]["value"]}):
                self.assertEqual(vector_db.memory_namespace(), self.env(service)["PINECONE_NAMESPACE"]["value"], service["name"])

    def test_production_namespace_is_the_codes_default_so_nothing_moves_for_production(self):
        from app.rag import vector_db

        self.assertEqual(self.env(self.main)["PINECONE_NAMESPACE"]["value"], vector_db.DEFAULT_MEMORY_NAMESPACE)

    def test_the_memory_controller_is_in_enforce_mode_on_both_explicitly(self):
        for service in (self.main, self.staging):
            self.assertEqual(self.env(service)["MEMORY_CONTROLLER_MODE"]["value"], "enforce", service["name"])

    def test_coo_auto_approval_is_off_on_both(self):
        for service in (self.main, self.staging):
            self.assertEqual(self.env(service)["COO_AUTO_APPROVAL"]["value"], "off", service["name"])

    def test_no_secret_has_a_literal_value_anywhere(self):
        for service in self.doc["services"]:
            for var in service["envVars"]:
                if SECRETISH.search(var["key"]):
                    self.assertIs(var.get("sync"), False, (service["name"], var["key"]))
                    self.assertNotIn("value", var, (service["name"], var["key"]))

    def test_web_fetching_is_on_in_production_off_in_staging_and_not_on_the_cron_job(self):
        self.assertEqual(self.env(self.main)["KNOWLEDGE_INGEST"], {"key": "KNOWLEDGE_INGEST", "value": "true"})  # a quoted string: Render env values are strings
        self.assertEqual(self.env(self.staging)["KNOWLEDGE_INGEST"]["value"], "false")  # the knowledge base namespace is not split per service, so staging stays off
        self.assertNotIn("KNOWLEDGE_INGEST", self.env(self.cron))  # the PubMed cron job never reads it

    def test_the_database_staging_uses_is_not_decided_in_this_file(self):
        self.assertEqual(self.env(self.staging)["GOVERNANCE_DATABASE_URL"], {"key": "GOVERNANCE_DATABASE_URL", "sync": False})

    def test_the_admin_key_the_held_memory_endpoint_needs_is_a_secret_on_both(self):
        for service in (self.main, self.staging):
            self.assertEqual(self.env(service)["INTERNAL_ADMIN_KEY"], {"key": "INTERNAL_ADMIN_KEY", "sync": False})

    def test_every_variable_the_memory_controller_and_its_endpoint_read_is_in_the_file(self):
        names = set(self.env(self.staging))
        for needed in ("MEMORY_CONTROLLER_MODE", "COO_AUTO_APPROVAL", "GOVERNANCE_DATABASE_URL", "INTERNAL_ADMIN_KEY", "PINECONE_API_KEY", "PINECONE_INDEX", "PINECONE_NAMESPACE",
                       "OPENAI_API_KEY"):
            self.assertIn(needed, names, needed)

    def test_the_secret_matcher_finds_every_secret_in_the_file_and_nothing_that_is_a_plain_setting(self):
        secrets = {v["key"] for v in self.main["envVars"] if SECRETISH.search(v["key"])}
        self.assertTrue({"ANTHROPIC_API_KEY", "GITHUB_PAT", "ADMIN_PIN", "ADMIN_SESSION_SECRET", "GOVERNANCE_DATABASE_URL", "BLOB_READ_WRITE_TOKEN", "INTERNAL_ADMIN_KEY"} <= secrets)
        self.assertFalse({"CAO_MAX_TOKENS", "COO_MAX_TOKENS", "CTO_MAX_TOKENS", "CMO_MAX_TOKENS", "MEMORY_CONTROLLER_MODE", "COO_AUTO_APPROVAL"} & secrets)

    def test_the_file_still_uses_windows_line_endings_throughout(self):
        raw = (REPO_DIR / "render.yaml").read_bytes()
        self.assertEqual(raw.count(b"\n"), raw.count(b"\r\n"))

    def test_the_cron_job_is_a_real_cron_service_not_a_web_service(self):
        self.assertEqual(self.cron["type"], "cron")
        for forbidden in ("healthCheckPath", "startCommand", "autoDeploy", "autoDeployTrigger"):
            self.assertNotIn(forbidden, self.cron, forbidden)  # a cron job is a one-shot run, never a long-lived web process

    def test_the_cron_job_builds_from_the_same_dockerfile_as_the_backend(self):
        for field in ("dockerfilePath", "dockerContext"):
            self.assertEqual(self.cron[field], self.main[field], field)
        self.assertIn("dockerCommand", self.cron)
        self.assertNotIn("buildCommand", self.cron)  # docker builds never use buildCommand

    def test_the_cron_job_runs_the_sustainable_fetcher_script_once(self):
        self.assertIn("scripts/sustainable_fetcher.py", self.cron["dockerCommand"])
        self.assertIn("--once", self.cron["dockerCommand"])

    def test_the_cron_schedule_is_twice_weekly_tuesday_and_friday(self):
        minute, hour, day_of_month, month, day_of_week = self.cron["schedule"].split()
        self.assertEqual((minute, hour, day_of_month, month), ("0", "2", "*", "*"))
        self.assertEqual(set(day_of_week.split(",")), {"2", "5"})  # cron day-of-week: 2=Tuesday, 5=Friday

    def test_the_cron_job_has_its_own_env_vars_with_no_literal_secret(self):
        env = self.env(self.cron)
        for needed in ("ANTHROPIC_API_KEY", "HAIKU_MODEL", "GOVERNANCE_DATABASE_URL", "PINECONE_API_KEY", "PINECONE_INDEX", "OPENAI_API_KEY"):
            self.assertIn(needed, env, needed)
        for key, var in env.items():
            if SECRETISH.search(key):
                self.assertIs(var.get("sync"), False, key)
                self.assertNotIn("value", var, key)

    def test_the_design_doc_documents_the_staging_service(self):
        doc = (REPO_DIR / "backend" / "docs" / "memory_controller_design.md").read_text(encoding="utf-8")
        for needle in ("caip-backend-staging", "### K.", DEAD_BRANCH):  # the design doc is the record of why staging was made, so it still names that branch
            self.assertIn(needle, doc, needle)


if __name__ == "__main__":
    unittest.main()
