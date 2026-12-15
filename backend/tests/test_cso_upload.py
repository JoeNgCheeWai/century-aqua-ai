"""
Tests for POST /api/cso/upload (app/api/cso_upload.py): the CEO hands a document to the CSO, which proposes it to the Century Internal RAG.

    cd backend; python -m unittest tests.test_cso_upload

No network, no OpenAI, no Pinecone, no database, no real model: the fakes are those of test_internal_rag.py and test_internal_rag_approval.py, and the kill-switch lookup is replaced. Proven:
CEO authentication (200 with the right key; 401 for a wrong, missing or any other role's key; 503 when unconfigured; checked BEFORE the body); a valid upload (a proposal at pending_co_review,
the right metadata, proposed by the CSO, nothing in the knowledge base yet); Pydantic validation (422); tool errors (400); the feature flag and the CSO's kill switch (503); and the whole path:
upload -> COO -> CAO -> CEO -> ingested -> a Tier 4 query returns it, a Tier 3 query returns nothing. NOT proven: a live deployment (the real key, the real Pinecone).
"""

import os
import unittest
from unittest import mock

from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.agents import cso_agent, internal_rag_tools as tools
from app.api import cso_upload, security
from app.governance import internal_rag_approval as ap
from app.governance import internal_rag_ingestor as ing
from app.main import app
from tests.test_internal_rag_approval import CONTENT, WorkflowCase, run

URL = "/api/cso/upload"
CEO_KEY = "ce0ce0ce0ce0ce0c" * 4
HEADERS = {security.CEO_KEY_HEADER: CEO_KEY}
BODY = {"content": CONTENT, "source": "marine_tilapia_article", "classification": "survival_rates", "sensitivity": "high"}
OTHER_KEYS = {"INTERNAL_CAO_KEY": ("X-Internal-CAO-Key", "cao-key"), "INTERNAL_COO_KEY": ("X-Internal-COO-Key", "coo-key"), "INTERNAL_CTO_KEY": ("X-Internal-CTO-Key", "cto-key"),
              "INTERNAL_CMO_KEY": ("X-Internal-CMO-Key", "cmo-key"), "INTERNAL_CSO_KEY": ("X-Internal-CSO-Key", "5c" * 32), "INTERNAL_COS_KEY": ("X-Internal-Cos-Key", "c0" * 32),
              "INTERNAL_ADMIN_KEY": ("X-Internal-Admin-Key", "admin-key"), "INTERNAL_FOUNDER_KEY": ("X-Internal-Founder-Key", "founder-key"),
              "INTERNAL_BOARDROOM_KEY": ("X-Internal-Boardroom-Key", "boardroom-key"), "INTERNAL_COUNCIL_KEY": ("X-Internal-Council-Key", "council-key")}


class UploadCase(WorkflowCase):
    """The workflow fakes (in-memory Pinecone, embeddings and audit), the CEO key set, and the kill-switch lookup replaced; everything undone after each test."""

    def setUp(self):
        super().setUp()
        self.killed = mock.AsyncMock(return_value=None)
        for patcher in (mock.patch.dict(os.environ, {"INTERNAL_CEO_KEY": CEO_KEY}), mock.patch.object(cso_upload, "require_agent_active", self.killed), mock.patch("builtins.print")):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(app)

    def post(self, headers=HEADERS, **overrides):
        body = {**BODY, **overrides}
        for key in [k for k, v in body.items() if v is ...]:  # ``field=...`` leaves a field OUT of the body
            del body[key]
        return self.client.post(URL, json=body, headers=headers)

    def nothing_was_created(self):
        self.assertEqual((ap.list_pending("COO"), self.index.calls, self.audit.of("internal_rag_ingestion")), ([], 0, []))


class CeoAuthenticationTests(UploadCase):
    def test_the_valid_ceo_key_is_200(self):
        response = self.post()
        self.assertEqual(response.status_code, 200, response.text)

    def test_a_wrong_key_is_401_and_nothing_is_created(self):
        for key in ("wrong", "x" * 64, CEO_KEY[:-1], CEO_KEY + "0", "A" * 64):
            self.assertEqual(self.post(headers={security.CEO_KEY_HEADER: key}).status_code, 401, key[:8])
        self.nothing_was_created()

    def test_a_missing_or_blank_key_is_401_and_nothing_is_created(self):
        for headers in ({}, {security.CEO_KEY_HEADER: ""}):
            self.assertEqual(self.post(headers=headers).status_code, 401, headers)
        self.nothing_was_created()

    def test_every_other_roles_key_is_401(self):
        with mock.patch.dict(os.environ, {env: value for env, (_, value) in OTHER_KEYS.items()}):
            for env, (header, value) in OTHER_KEYS.items():
                self.assertEqual(self.post(headers={header: value}).status_code, 401, env)  # the other key, in its own header
                self.assertEqual(self.post(headers={security.CEO_KEY_HEADER: value}).status_code, 401, env)  # the other key, in the CEO's header
        self.nothing_was_created()

    def test_the_ceo_key_opens_no_agent_endpoint_it_was_not_made_for(self):
        for path, body in (("/api/cso", {"query": "q", "user_tier": "enterprise"}), ("/api/cos", {"query": "q"}), ("/api/cao", {"message": "q"})):
            self.assertEqual(self.client.post(path, json=body, headers=HEADERS).status_code, 401, path)

    def test_an_unconfigured_server_key_is_503_and_fails_closed(self):
        for value in ("", None):
            env = {k: v for k, v in os.environ.items() if k != "INTERNAL_CEO_KEY"}
            if value is not None:
                env["INTERNAL_CEO_KEY"] = value
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(self.post().status_code, 503)
                self.assertEqual(self.post(headers={}).status_code, 503)
        self.nothing_was_created()

    def test_the_key_is_checked_before_the_body_so_an_unauthenticated_caller_learns_nothing(self):
        for body in ({}, {"content": ""}, {**BODY, "sensitivity": "critical"}, {"junk": 1}):
            self.assertEqual(self.client.post(URL, json=body).status_code, 401, body)
            self.assertEqual(self.client.post(URL, json=body, headers={security.CEO_KEY_HEADER: "wrong"}).status_code, 401, body)
        self.killed.assert_not_called()  # and nothing about the kill switch either

    def test_a_body_that_is_not_json_at_all_is_rejected_by_fastapi_before_the_key_is_read_and_creates_nothing(self):
        # FastAPI's own limit: the request body is parsed before any dependency runs. The caller learns only that its body is not JSON.
        for headers in ({"Content-Type": "application/json"}, {"Content-Type": "application/json", **HEADERS}):
            self.assertEqual(self.client.post(URL, content="not json at all", headers=headers).status_code, 422)
        self.nothing_was_created()

    def test_the_route_is_post_only_and_uses_the_existing_ceo_key(self):
        self.assertEqual(sorted(app.openapi()["paths"][URL]), ["post"])
        self.assertEqual((security.CEO_KEY_ENV, security.CEO_KEY_HEADER), ("INTERNAL_CEO_KEY", "X-Internal-CEO-Key"))
        self.assertEqual(self.client.get(URL, headers=HEADERS).status_code, 405)



class ValidUploadTests(UploadCase):
    def test_the_ceo_uploads_and_the_csos_proposal_is_created_at_pending_co_review(self):
        response = self.post()
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(set(body), {"proposal_id", "status", "message"})
        self.assertEqual(body["status"], "pending_co_review")
        self.assertEqual(body["message"], "Document received by CSO and proposed to Internal RAG")
        self.assertEqual(self.status(body["proposal_id"]), "pending_co_review")
        self.assertEqual([p["proposal_id"] for p in ap.list_pending("COO")], [body["proposal_id"]])

    def test_the_metadata_is_what_the_ceo_sent_and_the_proposer_is_the_cso(self):
        for sensitivity in ("high", "medium", "low"):
            with self.subTest(sensitivity=sensitivity):
                pid = self.post(sensitivity=sensitivity, source="farm_protocols", classification="water_treatment").json()["proposal_id"]
                proposal = ap.get_proposal(pid, include_content=True)
                self.assertEqual((proposal["metadata"]["source"], proposal["metadata"]["classification"], proposal["metadata"]["sensitivity"]),
                                 ("farm_protocols", "water_treatment", sensitivity))
                self.assertEqual((proposal["proposed_by"], proposal["sensitivity"], proposal["content"]), ("CSO", sensitivity, CONTENT))
                self.assertEqual(proposal["history"][0]["actor"], "CSO")

    def test_it_is_a_proposal_and_not_an_ingestion(self):
        self.post()
        self.assertEqual((self.index.calls, self.embedder.calls, self.audit.of("internal_rag_ingestion")), (0, [], []))

    def test_the_upload_is_audited_as_the_csos_proposal_with_labels_only(self):
        self.post(sensitivity="low", source="SECRET-SOURCE")
        (row,) = self.approval_rows()
        self.assertEqual((row["step"], row["actor_role"], row["decision"], row["to_status"], row["sensitivity"]), ("propose", "CSO", "propose", "pending_co_review", "low"))
        for secret in ("PROPRIETARY-FORMULA-X", "SECRET-SOURCE"):
            self.assertNotIn(secret, repr(self.audit.rows))

    def test_a_refused_upload_logs_sizes_and_a_label_but_never_the_text_or_the_source(self):
        with self.assertLogs("app.api.cso_upload", level="WARNING") as logs:
            response = self.post(content="   SECRET-DOC-TEXT   " + " " * 5, source="SECRET-SOURCE", sensitivity="low", classification="SECRET-CLASS")
            blank = self.post(content="    ")  # a blank document is refused by the workflow: this is the logged path
        self.assertEqual((response.status_code, blank.status_code), (200, 400))  # the first is a fine document; only the blank one is logged
        text = "\n".join(logs.output)
        for secret in ("SECRET-DOC-TEXT", "SECRET-SOURCE", "SECRET-CLASS", "PROPRIETARY-FORMULA-X"):
            self.assertNotIn(secret, text)
        self.assertIn("4 characters", text)

    def test_the_largest_allowed_document_and_labels_are_accepted(self):
        response = self.post(content="x" * 12000, source="s" * 100, classification="c" * 100)
        self.assertEqual(response.status_code, 200, response.text)

    def test_the_request_limits_are_the_workflows_limits(self):
        self.assertEqual(cso_upload.MAX_CONTENT_CHARS, ing.MAX_CONTENT_CHARS)  # so a too-long document is always a 422 here and never reaches the workflow


class ValidationTests(UploadCase):
    def assert_422(self, response, field):
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn(field, [part for error in response.json()["detail"] for part in error["loc"]])
        self.nothing_was_created()

    def test_empty_content_is_422(self):
        self.assert_422(self.post(content=""), "content")

    def test_content_over_12000_characters_is_422(self):
        self.assert_422(self.post(content="x" * 12001), "content")

    def test_an_empty_or_too_long_source_or_classification_is_422(self):
        self.assert_422(self.post(source=""), "source")
        self.assert_422(self.post(source="s" * 101), "source")
        self.assert_422(self.post(classification=""), "classification")
        self.assert_422(self.post(classification="c" * 101), "classification")

    def test_a_sensitivity_that_is_not_high_medium_or_low_is_422(self):
        for bad in ("critical", "", "HIGH", "High", "highest", "medium ", " low", "none", "high\n", "high|low"):
            with self.subTest(sensitivity=repr(bad)):
                self.assert_422(self.post(sensitivity=bad), "sensitivity")

    def test_a_missing_required_field_is_422(self):
        for field in ("content", "source", "classification", "sensitivity"):
            with self.subTest(field=field):
                self.assert_422(self.post(**{field: ...}), field)

    def test_a_wrong_type_or_no_body_is_422(self):
        for bad in (None, 5, ["a"], {"a": 1}):
            self.assertEqual(self.post(content=bad).status_code, 422, bad)
        self.assertEqual(self.client.post(URL, headers=HEADERS).status_code, 422)
        self.assertEqual(self.client.post(URL, json=[1, 2], headers=HEADERS).status_code, 422)
        self.nothing_was_created()

    def test_a_blank_content_that_pydantic_lets_through_is_a_400_from_the_tool_not_a_crash(self):
        response = self.post(content="   \n  ")  # one or more characters, so Pydantic accepts it; the workflow refuses a blank document
        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn("content", response.json()["detail"])
        self.nothing_was_created()

    def test_extra_fields_cannot_change_who_proposed_or_pre_approve(self):
        response = self.post(proposed_by="CEO", approved_by="CEO", status="approved", actor_role="CEO", tier=4)
        self.assertEqual(response.status_code, 200, response.text)
        proposal = ap.get_proposal(response.json()["proposal_id"])
        self.assertEqual((proposal["proposed_by"], proposal["status"]), ("CSO", "pending_co_review"))
        self.assertNotIn("approved_by", proposal["metadata"])



class ToolErrorTests(UploadCase):
    def test_a_refusal_from_the_csos_tool_is_a_400_carrying_its_message(self):
        refusal = {"proposal_id": "", "status": "", "error": "Too many proposals are open; decide some before proposing more."}
        with mock.patch.object(cso_upload, "receive_human_document", mock.AsyncMock(return_value=refusal)):
            response = self.post()
        self.assertEqual((response.status_code, response.json()["detail"]), (400, refusal["error"]))

    def test_the_endpoint_passes_exactly_the_four_fields_to_the_tool_and_nothing_else(self):
        spy = mock.AsyncMock(return_value={"proposal_id": "p-1", "status": "pending_co_review", "error": None})
        with mock.patch.object(cso_upload, "receive_human_document", spy):
            response = self.post(source="farm_protocols", classification="grow_out_data", sensitivity="medium")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(spy.await_args.args, ())
        self.assertEqual(spy.await_args.kwargs, {"content": CONTENT, "source": "farm_protocols", "classification": "grow_out_data", "sensitivity": "medium"})
        self.assertEqual(response.json(), {"proposal_id": "p-1", "status": "pending_co_review", "message": "Document received by CSO and proposed to Internal RAG"})

    def test_the_endpoint_calls_the_csos_real_tool(self):
        self.assertIs(cso_upload.receive_human_document, cso_agent.receive_human_document)

    def test_a_full_store_of_open_proposals_is_a_400_with_the_workflows_message(self):
        with mock.patch.object(ap, "MAX_PROPOSALS", 1):
            self.assertEqual(self.post().status_code, 200)
            response = self.post()
        self.assertEqual(response.status_code, 400)
        self.assertIn("Too many proposals", response.json()["detail"])
        self.assertEqual(len(ap.list_pending("COO")), 1)

    def test_an_unexpected_failure_in_the_tool_is_still_a_clean_400_and_leaks_no_text(self):
        boom = mock.AsyncMock(side_effect=RuntimeError("SECRET " + CONTENT))
        with mock.patch.object(ap, "propose_internal_document", boom), self.assertLogs(cso_agent.logger, level="ERROR") as logs:
            response = self.post()
        self.assertEqual(response.status_code, 400)
        for secret in ("SECRET", "PROPRIETARY-FORMULA-X"):
            self.assertNotIn(secret, response.text + "\n".join(logs.output))


class FeatureFlagAndKillSwitchTests(UploadCase):
    def test_with_the_feature_flag_off_the_endpoint_is_503_and_creates_nothing(self):
        for value in ("false", "off", "0", "no", "tru", "enabled?"):  # a typo is OFF too
            with self.subTest(flag=value), mock.patch.dict(os.environ, {"ENABLE_INTERNAL_RAG": value}):
                response = self.post()
                self.assertEqual(response.status_code, 503, response.text)
                self.assertIn("ENABLE_INTERNAL_RAG", response.json()["detail"])
        self.nothing_was_created()
        self.assertEqual(self.audit.rows, [])

    def test_the_flag_is_read_on_every_request_so_flipping_it_needs_no_restart(self):
        with mock.patch.dict(os.environ, {"ENABLE_INTERNAL_RAG": "false"}):
            self.assertEqual(self.post().status_code, 503)
        self.assertEqual(self.post().status_code, 200)
        with mock.patch.dict(os.environ, {"ENABLE_INTERNAL_RAG": ""}):  # unset or blank is ON, the default
            self.assertEqual(self.post().status_code, 200)

    def test_the_key_is_still_checked_first_when_the_flag_is_off(self):
        with mock.patch.dict(os.environ, {"ENABLE_INTERNAL_RAG": "false"}):
            self.assertEqual(self.post(headers={}).status_code, 401)  # an unauthenticated caller learns nothing about the switch
            self.assertEqual(self.post(headers={security.CEO_KEY_HEADER: "wrong"}).status_code, 401)
            self.assertEqual(self.post(sensitivity="critical").status_code, 422)  # and a bad body is still the body's error

    def test_a_switched_off_csos_kill_switch_is_503_and_creates_nothing(self):
        self.killed.side_effect = HTTPException(status_code=503, detail="AI_CSO is switched off (kill switch). No model call was made.")
        response = self.post()
        self.assertEqual((response.status_code, "AI_CSO" in response.json()["detail"]), (503, True))
        self.killed.assert_awaited_once_with("cso")
        self.nothing_was_created()

    def test_an_unreadable_kill_switch_fails_closed(self):
        with mock.patch.object(cso_upload, "require_agent_active", security.require_agent_active), \
                mock.patch("app.governance.kill_switch.killed_agents", mock.AsyncMock(side_effect=RuntimeError("db down"))):
            response = self.post()
        self.assertEqual(response.status_code, 503)
        self.nothing_was_created()



class IntegrationTests(UploadCase):
    def test_upload_then_the_whole_workflow_then_ingestion_then_a_tier_4_query_returns_it(self):
        pid = self.post().json()["proposal_id"]
        self.assertEqual((self.status(pid), self.index.calls), ("pending_co_review", 0))
        self.assertEqual(self.coo(pid)["status"], "pending_cao_validation")
        self.assertEqual(self.cao(pid)["status"], "pending_ceo_approval")
        self.assertEqual(self.index.calls, 0)  # still not in the knowledge base: a high-sensitivity document waits for the CEO
        self.assertEqual(self.ceo(pid)["status"], "approved")
        document_id = ap.get_proposal(pid)["document_id"]
        _, stored = self.index.namespaces["century_internal_rag"][document_id]
        self.assertEqual((stored["source"], stored["classification"], stored["sensitivity"], stored["proposed_by"], stored["approved_by"], stored["text"]),
                         ("marine_tilapia_article", "survival_rates", "high", "CSO", "CEO", CONTENT))
        self.assertEqual(list(self.index.namespaces), ["century_internal_rag"])  # never the public namespace

        for role in ("CTO", "COO", "CAO", "CSO", "CMO", "COS"):  # Tier 4: the uploaded document comes back
            results = run(ing.query_internal_rag("marine tilapia survival", role, 4))
            self.assertEqual([r["document_id"] for r in results], [document_id], role)
            self.assertEqual((results[0]["content"], results[0]["metadata"]["source"]), (CONTENT, "marine_tilapia_article"))
        found, ok = run(tools.handle("cto", "query_internal_rag", {"query": "marine tilapia survival"}, "internal"))
        self.assertEqual((ok, "PROPRIETARY-FORMULA-X" in found), (True, True))

    def test_a_tier_3_query_returns_nothing_and_never_touches_pinecone(self):
        pid = self.post(sensitivity="low").json()["proposal_id"]
        self.coo(pid)
        self.cao(pid)  # low sensitivity: approved at the CAO and ingested
        self.assertEqual(self.status(pid), "approved")
        self.index.queries.clear()
        self.embedder.calls.clear()
        for role in ("CTO", "COO", "CAO", "CSO"):
            self.assertEqual(run(ing.query_internal_rag("marine tilapia survival", role, 3)), [], role)
        for tier in (1, 2):
            self.assertEqual(run(ing.query_internal_rag("marine tilapia survival", "user", tier)), [])
        refused, ok = run(tools.handle("cao", "query_internal_rag", {"query": "marine tilapia survival"}, "enterprise"))
        self.assertEqual((ok, "PROPRIETARY-FORMULA-X" in refused), (False, False))
        self.assertEqual((self.index.queries, self.embedder.calls), ([], []))

    def test_the_audit_trail_shows_the_upload_every_gate_the_ingestion_and_both_kinds_of_query(self):
        pid = self.post().json()["proposal_id"]
        self.coo(pid)
        self.cao(pid)
        self.ceo(pid)
        run(ing.query_internal_rag("marine tilapia survival SECRET-QUERY", "CAO", 4))
        run(ing.query_internal_rag("marine tilapia survival SECRET-QUERY", "CAO", 3))
        self.assertEqual([(r["step"], r["actor_role"], r["to_status"]) for r in self.approval_rows()],
                         [("propose", "CSO", "pending_co_review"), ("coo_review", "COO", "pending_cao_validation"), ("cao_validate", "CAO", "pending_ceo_approval"),
                          ("ceo_approve", "CEO", "approved")])
        self.assertEqual(len(self.audit.of("internal_rag_ingestion")), 1)
        self.assertEqual([(r["details"]["tier"], r["details"]["access_granted"]) for r in self.audit.of("internal_rag_access")], [(4, True), (3, False)])
        for secret in ("PROPRIETARY-FORMULA-X", "SECRET-QUERY", "Checked against the harvest ledger"):
            self.assertNotIn(secret, repr(self.audit.rows))

    def test_a_medium_document_needs_no_ceo_and_a_rejected_one_never_gets_in(self):
        medium = self.post(sensitivity="medium").json()["proposal_id"]
        self.coo(medium)
        self.assertEqual(self.cao(medium)["status"], "approved")
        rejected = self.post(content="Rejected text").json()["proposal_id"]
        self.assertEqual(self.coo(rejected, approved=False)["status"], "rejected")
        self.assertEqual(len(self.index.namespaces["century_internal_rag"]), 1)


if __name__ == "__main__":
    unittest.main()

