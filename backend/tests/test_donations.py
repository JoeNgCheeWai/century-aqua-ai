"""
Negative Design Space pipeline: POST /api/donations/negative (screener -> COO evaluation -> staging), the staging model and
store, and the orchestrator's data_donation routing.

    cd backend; python -m unittest tests.test_donations

No model is called and no network or database is reached: the staging store is replaced by an in-memory stand-in that enforces
the same UNIQUE signature, and the CEO notification is faked.
"""

import copy
import dataclasses
import os
import sys
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi.testclient import TestClient  # noqa: E402

from app.api import donations as donations_api  # noqa: E402
from app.data.data_collection import NegativeDonationSchema, automated_screener, generate_structured_signature  # noqa: E402
from app.governance import coo_governance, db, donation_store  # noqa: E402
from app.main import app  # noqa: E402
from app.models.donation import CHALLENGE_WINDOW_DAYS, NegativeDonationStaging, StagingStatus  # noqa: E402
from app.orchestration import orchestrator_agent as oa  # noqa: E402

KEY = "donations-key-aaaa"
HEADERS = {"X-Internal-Donations-Key": KEY, "X-User-Id": "user_test_1"}
URL = "/api/donations/negative"

BASE = {
    "context": {"species": "tilapia", "system_type": "cage", "salinity_ppt": 32, "temp_c": 29,
                "stocking_density_kg_m3": 18, "volume_m3": 500, "cycle_day": 47},
    "intervention": {"type": "feed_switch", "target": "Brand X", "duration_days": 14},
    "outcome": {"metric": "mortality", "baseline_value": 2.0, "observed_value": 5.0, "time_to_effect_days": 6, "measured_by": "manual"},
    "confounders": ["heavy_rain_day_44"],
    "consent_timestamp": "2026-12-01T10:00:00Z",
}


def payload(**changes):
    """A valid medium-risk donation, with dotted keys such as 'context.salinity_ppt' or top-level keys replaced."""
    data = copy.deepcopy(BASE)
    for path, value in changes.items():
        node = data
        parts = path.split(".")
        for part in parts[:-1]:
            node = node[part]
        node[parts[-1]] = value
    return data


class FakeStore:
    """Stands in for donation_store.save_staging: UNIQUE signature, ids from 1, every saved record kept."""

    def __init__(self, fail_with=None):
        self.records, self.fail_with = [], fail_with

    async def save_staging(self, record):
        if self.fail_with:
            raise self.fail_with
        if any(r.signature == record.signature for r in self.records):
            raise donation_store.DuplicateSignatureError(record.signature)
        saved = dataclasses.replace(record, id=len(self.records) + 1)
        self.records.append(saved)
        return saved


class DonationApiTestCase(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {"INTERNAL_DONATIONS_KEY": KEY})
        env.start()
        self.addCleanup(env.stop)
        self.store = FakeStore()
        for patcher in (
            mock.patch.object(donation_store, "save_staging", self.store.save_staging),
            mock.patch.object(donations_api.db, "is_configured", return_value=True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        notify = mock.patch.object(donations_api.ceo_notifications, "create", mock.AsyncMock(return_value=(7, "created")))
        self.notify = notify.start()
        self.addCleanup(notify.stop)
        self.client = TestClient(app)

    def post(self, body, headers=HEADERS):
        return self.client.post(URL, json=body, headers=headers)


class FullFlowTests(DonationApiTestCase):
    def test_a_valid_donation_goes_through_the_screener_and_the_coo_and_is_staged(self):
        with mock.patch.object(donations_api, "automated_screener", wraps=automated_screener) as screener, \
             mock.patch.object(donations_api, "evaluate_negative_donation", wraps=coo_governance.evaluate_negative_donation) as coo:
            response = self.post(payload())
        self.assertEqual(response.status_code, 201, response.text)
        screener.assert_called_once()
        coo.assert_called_once()
        body = response.json()
        self.assertEqual(body["status"], "accepted_to_staging")
        self.assertEqual(body["risk_level"], "medium")
        self.assertEqual(body["id"], 1)
        self.assertEqual(len(self.store.records), 1)

    def test_the_staged_row_carries_the_signature_status_risk_payout_and_the_full_donation(self):
        self.post(payload())
        (row,) = self.store.records
        donation = NegativeDonationSchema(**payload())
        self.assertEqual(row.signature, generate_structured_signature(donation))
        self.assertEqual(row.status, StagingStatus.STAGING)
        self.assertEqual(row.risk_level, "medium")
        self.assertEqual(row.donation_data, donation.model_dump(mode="json"))
        self.assertEqual(row.donation_data["confounders"], ["heavy_rain_day_44"])
        self.assertEqual(row.challenge_window_end - row.created_at, timedelta(days=CHALLENGE_WINDOW_DAYS))

    def test_the_response_has_the_payout_and_the_window_but_not_the_raw_donation(self):
        body = self.post(payload()).json()
        self.assertEqual(body["signature"], self.store.records[0].signature)
        self.assertEqual(body["token_payout"]["challenge_window_days"], 30)
        self.assertIn("immediate_credit", body["token_payout"])
        self.assertIn("challenge_window_end", body)
        self.assertNotIn("donation_data", body)
        self.assertNotIn("confounders", body)

    def test_the_flow_never_calls_a_model(self):
        with mock.patch("anthropic.AsyncAnthropic", side_effect=AssertionError("a model was called")), \
             mock.patch("anthropic.Anthropic", side_effect=AssertionError("a model was called")):
            self.assertEqual(self.post(payload()).status_code, 201)


class RejectionTests(DonationApiTestCase):
    def assert_rejected(self, response, reason):
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(response.json()["detail"], {"status": "rejected", "reason": reason})
        self.assertEqual(self.store.records, [])
        self.notify.assert_not_called()

    def test_salinity_above_the_plausibility_bound_is_rejected(self):
        self.assert_rejected(self.post(payload(**{"context.salinity_ppt": 46})), "Plausibility bound exceeded")

    def test_temperature_above_the_plausibility_bound_is_rejected(self):
        self.assert_rejected(self.post(payload(**{"context.temp_c": 36})), "Plausibility bound exceeded")

    def test_a_blank_confounder_is_rejected_by_the_screener(self):
        self.assert_rejected(self.post(payload(confounders=["   "])), "Missing confounders")

    def test_an_empty_confounders_list_never_reaches_the_screener(self):
        with mock.patch.object(donations_api, "automated_screener") as screener:
            response = self.post(payload(confounders=[]))
        self.assertEqual(response.status_code, 422)
        screener.assert_not_called()
        self.assertEqual(self.store.records, [])

    def test_a_missing_confounders_field_is_a_422(self):
        body = payload()
        del body["confounders"]
        self.assertEqual(self.post(body).status_code, 422)

    def test_the_screener_itself_rejects_missing_confounders_and_out_of_bounds_values(self):
        donation = NegativeDonationSchema(**payload())
        self.assertEqual(automated_screener(donation)["status"], "passed")
        empty = NegativeDonationSchema.model_construct(**{**donation.__dict__, "confounders": []})
        self.assertEqual(automated_screener(empty), {"status": "rejected", "reason": "Missing confounders"})
        hot = NegativeDonationSchema(**payload(**{"context.temp_c": 36}))
        self.assertEqual(automated_screener(hot)["reason"], "Plausibility bound exceeded")

    def test_a_rejected_donation_never_reaches_the_coo(self):
        with mock.patch.object(donations_api, "evaluate_negative_donation") as coo:
            self.post(payload(**{"context.salinity_ppt": 46}))
        coo.assert_not_called()


class CeoEscalationTests(DonationApiTestCase):
    HIGH_MORTALITY = {"outcome.observed_value": 12.0}

    def test_mortality_above_10_percent_returns_202_with_the_escalation_details(self):
        response = self.post(payload(**self.HIGH_MORTALITY))
        self.assertEqual(response.status_code, 202, response.text)
        body = response.json()
        self.assertEqual(body["status"], "pending_ceo_approval")
        self.assertEqual(body["risk_level"], "high")
        self.assertEqual(body["escalation"]["approver"], "ceo")
        self.assertIn("high mortality", body["escalation"]["reason"])
        self.assertEqual(body["signature"], generate_structured_signature(NegativeDonationSchema(**payload(**self.HIGH_MORTALITY))))

    def test_an_escalated_donation_is_recorded_as_pending_escalation_and_pays_nothing(self):
        body = self.post(payload(**self.HIGH_MORTALITY)).json()
        (row,) = self.store.records
        self.assertEqual(row.status, StagingStatus.PENDING_ESCALATION)
        self.assertEqual(row.token_payout_immediate, 0)
        self.assertEqual(row.risk_level, "high")
        self.assertEqual(row.signature, body["signature"])
        self.assertTrue(body["escalation"]["staged"])
        self.assertEqual(body["escalation"]["staging_status"], "pending_escalation")
        self.assertFalse(body["escalation"]["tokens_credited"])
        self.assertEqual(body["escalation"]["token_payout_immediate"], 0)
        self.assertNotIn("token_payout", body)

    def test_an_escalated_row_still_keeps_the_delayed_payout_and_the_full_donation(self):
        self.post(payload(**self.HIGH_MORTALITY))
        (row,) = self.store.records
        self.assertGreater(row.token_payout_delayed, 0)
        self.assertEqual(row.donation_data["outcome"]["observed_value"], 12.0)
        self.assertEqual(row.challenge_window_end - row.created_at, timedelta(days=CHALLENGE_WINDOW_DAYS))

    def test_the_donation_is_recorded_before_the_ceo_is_told(self):
        seen = []
        self.notify.side_effect = lambda *a, **k: seen.append(len(self.store.records)) or (7, "created")
        self.post(payload(**self.HIGH_MORTALITY))
        self.assertEqual(seen, [1])

    def test_if_the_escalated_donation_cannot_be_saved_the_ceo_is_not_told_and_it_is_a_503(self):
        self.store.fail_with = RuntimeError("db down")
        self.assertEqual(self.post(payload(**self.HIGH_MORTALITY)).status_code, 503)
        self.notify.assert_not_called()

    def test_resubmitting_an_escalated_donation_is_a_409_and_notifies_the_ceo_only_once(self):
        self.assertEqual(self.post(payload(**self.HIGH_MORTALITY)).status_code, 202)
        self.assertEqual(self.post(payload(**self.HIGH_MORTALITY)).status_code, 409)
        self.assertEqual(len(self.store.records), 1)
        self.notify.assert_awaited_once()

    def test_the_ceo_is_notified_in_app(self):
        body = self.post(payload(**self.HIGH_MORTALITY)).json()
        self.notify.assert_awaited_once()
        self.assertEqual(self.notify.await_args.args[1], "coo")  # the agent that escalated
        self.assertEqual(self.notify.await_args.args[5], "high")  # the risk level
        self.assertTrue(body["escalation"]["ceo_notified"])

    def test_the_response_says_so_when_the_ceo_could_not_be_notified(self):
        self.notify.return_value = (None, "the database is not configured, so the CEO could not be notified")
        response = self.post(payload(**self.HIGH_MORTALITY))
        self.assertEqual(response.status_code, 202)
        self.assertFalse(response.json()["escalation"]["ceo_notified"])

    def test_exactly_10_percent_is_not_escalated(self):
        self.assertEqual(self.post(payload(**{"outcome.observed_value": 10.0})).status_code, 201)

    def test_only_the_mortality_metric_escalates(self):
        self.assertEqual(self.post(payload(**{"outcome.observed_value": 12.0, "outcome.metric": "fcr"})).status_code, 201)

    def test_the_notification_does_not_contain_the_donation_notes(self):
        self.post(payload(**self.HIGH_MORTALITY, **{"intervention.notes": "secret farm detail xyz"}))
        self.assertNotIn("secret farm detail xyz", repr(self.notify.await_args))


class DuplicateSignatureTests(DonationApiTestCase):
    def test_the_same_donation_twice_is_a_409_and_is_stored_once(self):
        self.assertEqual(self.post(payload()).status_code, 201)
        second = self.post(payload())
        self.assertEqual(second.status_code, 409, second.text)
        self.assertEqual(second.json()["detail"]["status"], "duplicate")
        self.assertEqual(len(self.store.records), 1)

    def test_the_409_names_the_signature_and_no_payout_is_returned(self):
        self.post(payload())
        detail = self.post(payload()).json()["detail"]
        self.assertEqual(detail["signature"], self.store.records[0].signature)
        self.assertNotIn("token_payout", detail)

    def test_a_different_observed_value_is_a_different_donation(self):
        self.assertEqual(self.post(payload()).status_code, 201)
        self.assertEqual(self.post(payload(**{"outcome.observed_value": 6.0})).status_code, 201)
        self.assertEqual(len({r.signature for r in self.store.records}), 2)

    def test_the_signature_ignores_the_fields_it_does_not_cover(self):
        # confounders, evidence type and notes are not part of the signature, so changing them is still the same donation
        self.assertEqual(self.post(payload()).status_code, 201)
        again = payload(confounders=["a_different_confounder"], evidence_type="photo")
        self.assertEqual(self.post(again).status_code, 409)

    def test_the_real_store_turns_a_conflicting_insert_into_duplicate_signature_error(self):
        # The real SQL is ON CONFLICT DO NOTHING RETURNING id: a conflict returns no row, which must become the error.
        conn = FakeConnection(rows=[])
        with mock.patch.object(donation_store.db, "transaction", conn.transaction):
            with self.assertRaises(donation_store.DuplicateSignatureError):
                donation_store._insert_sync(make_record())
        self.assertIn('ON CONFLICT ("signature") DO NOTHING', conn.statements[0])

    def test_the_real_store_returns_the_new_id_and_writes_every_column(self):
        conn = FakeConnection(rows=[(42,)])
        record = make_record()
        with mock.patch.object(donation_store.db, "transaction", conn.transaction):
            self.assertEqual(donation_store._insert_sync(record), 42)
        sql, params = conn.executed[0]
        for column in ("signature", "donationData", "status", "riskLevel", "tokenPayoutImmediate", "tokenPayoutDelayed",
                       "createdAt", "challengeWindowEnd"):
            self.assertIn(f'"{column}"', sql)
        self.assertEqual(params[0], record.signature)
        self.assertEqual(params[2], "staging")
        self.assertEqual(params[3], record.risk_level)
        self.assertEqual((params[4], params[5]), (record.token_payout_immediate, record.token_payout_delayed))
        self.assertEqual(params[7] - params[6], timedelta(days=30))
        self.assertEqual(NegativeDonationSchema(**__import__("json").loads(params[1])), NegativeDonationSchema(**payload()))


class TokenPayoutTests(DonationApiTestCase):
    """payout = 50 base x scarcity (1.5 above 30 ppt, else 1.0) x verification x confidence x reputation (1.0); 20% now, 80% later."""

    def payout(self, **changes):
        response = self.post(payload(**changes))
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["token_payout"]

    def test_the_default_donation_pays_22_5_split_4_5_now_and_18_later(self):
        # 50 x 1.5 (32 ppt) x 0.3 (self_report) x 1.0 (medium confidence) x 1.0
        self.assertEqual(self.payout(), {"immediate_credit": 4.5, "delayed_credit": 18.0, "challenge_window_days": 30})

    def test_the_two_parts_always_add_up_to_the_total(self):
        paid = self.payout(evidence_type="photo")  # 50 x 1.5 x 0.6 = 45
        self.assertEqual((paid["immediate_credit"], paid["delayed_credit"]), (9.0, 36.0))
        self.assertEqual(paid["immediate_credit"] + paid["delayed_credit"], 45.0)

    def test_better_evidence_pays_more(self):
        totals = []
        for n, evidence in enumerate(("self_report", "logbook", "photo", "sensor_timeseries")):
            paid = self.payout(evidence_type=evidence, **{"outcome.observed_value": 3.0 + n})  # distinct signatures
            totals.append(paid["immediate_credit"] + paid["delayed_credit"])
        self.assertEqual(totals, [22.5, 37.5, 45.0, 75.0])  # 0.3, 0.5, 0.6, 1.0 x 75

    def test_operator_confidence_scales_the_payout(self):
        high = self.payout(operator_confidence="high")  # x 1.2
        self.assertEqual((high["immediate_credit"], high["delayed_credit"]), (5.4, 21.6))
        low = self.payout(operator_confidence="low", **{"outcome.observed_value": 6.0})  # x 0.8
        self.assertEqual((low["immediate_credit"], low["delayed_credit"]), (3.6, 14.4))

    def test_water_at_or_below_30_ppt_has_no_scarcity_bonus(self):
        paid = self.payout(**{"context.salinity_ppt": 30})  # 50 x 1.0 x 0.3 = 15
        self.assertEqual((paid["immediate_credit"], paid["delayed_credit"]), (3.0, 12.0))

    def test_the_caller_cannot_choose_their_reputation(self):
        body = payload()
        body["user_reputation"] = 100  # not part of the schema: ignored, never multiplied in
        self.assertEqual(self.post(body).json()["token_payout"]["immediate_credit"], 4.5)

    def test_the_stored_payout_matches_the_response(self):
        paid = self.payout()
        (row,) = self.store.records
        self.assertEqual((row.token_payout_immediate, row.token_payout_delayed), (paid["immediate_credit"], paid["delayed_credit"]))

    def test_the_coo_function_is_the_source_of_the_numbers(self):
        donation = NegativeDonationSchema(**payload())
        expected = coo_governance.evaluate_negative_donation(donation, 1.0)["token_payout"]
        self.assertEqual(self.post(payload()).json()["token_payout"], expected)


class AccessAndErrorTests(DonationApiTestCase):
    def test_no_key_configured_on_the_server_is_a_503_and_nothing_runs(self):
        with mock.patch.dict(os.environ, {"INTERNAL_DONATIONS_KEY": ""}), \
             mock.patch.object(donations_api, "automated_screener") as screener:
            self.assertEqual(self.post(payload()).status_code, 503)
        screener.assert_not_called()

    def test_a_missing_or_wrong_key_is_a_401(self):
        self.assertEqual(self.post(payload(), headers={}).status_code, 401)
        self.assertEqual(self.post(payload(), headers={"X-Internal-Donations-Key": "wrong"}).status_code, 401)
        self.assertEqual(self.store.records, [])

    def test_no_other_agent_key_opens_the_endpoint(self):
        env = {"INTERNAL_COO_KEY": "coo-key-aaaa", "INTERNAL_CAO_KEY": "cao-key-aaaa"}
        with mock.patch.dict(os.environ, env):
            for header, value in (("X-Internal-COO-Key", "coo-key-aaaa"), ("X-Internal-CAO-Key", "cao-key-aaaa")):
                self.assertEqual(self.post(payload(), headers={header: value}).status_code, 401)

    def test_a_bad_user_id_header_is_a_400(self):
        self.assertEqual(self.post(payload(), headers={**HEADERS, "X-User-Id": "bad id!"}).status_code, 400)

    def test_a_body_that_is_not_a_donation_is_a_422(self):
        self.assertEqual(self.post({"junk": True}).status_code, 422)
        self.assertEqual(self.post(payload(donation_type="positive_outcome")).status_code, 422)

    def test_values_outside_the_schema_ranges_are_a_422(self):
        self.assertEqual(self.post(payload(**{"context.salinity_ppt": 60})).status_code, 422)

    def test_the_database_not_being_configured_is_a_503_not_a_success(self):
        with mock.patch.object(donations_api.db, "is_configured", return_value=False):
            response = self.post(payload())
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.store.records, [])

    def test_a_database_failure_is_a_503_and_does_not_leak_the_error(self):
        self.store.fail_with = RuntimeError("password=hunter2 host=db.internal")
        response = self.post(payload())
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("hunter2", response.text)

    def test_a_coo_failure_is_a_500_and_nothing_is_staged(self):
        with mock.patch.object(donations_api, "evaluate_negative_donation", side_effect=ValueError("boom")):
            response = self.post(payload())
        self.assertEqual(response.status_code, 500)
        self.assertEqual(self.store.records, [])

    def test_an_unknown_coo_verdict_is_never_treated_as_an_acceptance(self):
        verdict = {"status": "something_new", "risk_level": "low", "token_payout": {}}
        with mock.patch.object(donations_api, "evaluate_negative_donation", return_value=verdict):
            response = self.post(payload())
        self.assertEqual(response.status_code, 500)
        self.assertEqual(self.store.records, [])

    def test_the_donation_is_never_written_to_the_logs(self):
        with self.assertLogs("app.api.donations", level="INFO") as logs:
            self.post(payload(**{"intervention.notes": "secret farm detail xyz"}))
        self.assertNotIn("secret farm detail xyz", "\n".join(logs.output))
        self.assertNotIn("Brand X", "\n".join(logs.output))


class OrchestratorDonationRoutingTests(unittest.TestCase):
    def setUp(self):
        self.orch = oa.OrchestratorV1()

    def test_a_payload_is_classified_as_a_data_donation_and_routed_to_the_endpoint(self):
        plan = self.orch.plan_orchestration("here is my data", "free", donation_payload=payload())
        self.assertEqual(plan["classification"]["query_type"], "data_donation")
        self.assertEqual(plan["execution_plan"]["route"], {"method": "POST", "path": "/api/donations/negative"})
        self.assertEqual(plan["status"], "planned")

    def test_no_agent_is_invoked_and_no_llm_inference_is_planned(self):
        plan = self.orch.plan_orchestration("here is my data", "internal", donation_payload=payload())
        self.assertEqual(plan["execution_plan"]["agents_in_order"], [])
        self.assertFalse(plan["execution_plan"]["llm_inference"])
        self.assertEqual(plan["execution_plan"]["constraints"]["max_output_tokens"], 0)
        self.assertEqual(plan["execution_plan"]["constraints"]["max_tool_rounds"], 0)

    def test_a_donation_is_never_downgraded_to_dr_aqua(self):
        for tier in ("free", "pro", "enterprise", "consultation", "internal", "unknown_tier"):
            plan = self.orch.plan_orchestration("here is my data", tier, donation_payload=payload())
            self.assertNotIn("dr_aqua", plan["execution_plan"]["agents_in_order"], tier)
            self.assertFalse(plan["refused"], tier)
            self.assertNotIn("DOWNGRADED", plan["classification"]["reasoning"], tier)

    def test_it_costs_nothing(self):
        plan = self.orch.plan_orchestration("here is my data", "free", donation_payload=payload())
        self.assertEqual(plan["cost_estimate"]["estimated_cost_usd"], 0.0)
        self.assertEqual(plan["cost_estimate"]["estimated_tokens"], 0)
        self.assertEqual(self.orch.cost_tracker.get_total_spend(), 0.0)

    def test_the_raw_payload_never_reaches_the_cost_log_or_the_plan(self):
        body = payload(**{"intervention.notes": "secret farm detail xyz"})
        plan = self.orch.plan_orchestration("secret farm detail xyz", "free", donation_payload=body)
        self.assertNotIn("secret farm detail xyz", repr(plan))
        self.assertNotIn("secret farm detail xyz", repr(self.orch.cost_tracker.orchestrations))

    def test_donation_text_with_code_keywords_is_still_a_donation_not_a_code_edit(self):
        plan = self.orch.plan_orchestration("code script market", "internal", donation_payload=payload())
        self.assertEqual(plan["classification"]["query_type"], "data_donation")
        self.assertIsNone(plan["graphify"])

    def test_a_text_submission_is_recognised_without_a_payload(self):
        for text in ("I want to donate data about a failed feed switch", "Submit a negative outcome from my cage farm",
                     "share a negative outcome: mortality rose after feed change"):
            with self.subTest(text=text):
                plan = self.orch.plan_orchestration(text, "free")
                self.assertEqual(plan["classification"]["query_type"], "data_donation")
                self.assertEqual(plan["execution_plan"]["agents_in_order"], [])

    def test_ordinary_questions_are_not_mistaken_for_donations(self):
        for text, expected in (("What is the optimal salinity for marine tilapia?", "factual"),
                               ("Add a comment to cto_prompt.py", "code_edit"),
                               ("What is a negative outcome in aquaculture trials?", "factual"),
                               ("Analyze the risks of switching to Brand X feed", "analytical")):
            with self.subTest(text=text):
                self.assertEqual(oa.classify_query(text, "internal").query_type, expected)

    def test_existing_routes_have_no_route_and_still_use_llm_agents(self):
        plan = self.orch.plan_orchestration("What is marine tilapia?", "free")
        self.assertIsNone(plan["execution_plan"]["route"])
        self.assertTrue(plan["execution_plan"]["llm_inference"])

    def test_a_destructive_phrase_inside_a_donation_does_not_raise_the_risk(self):
        plan = self.orch.plan_orchestration("delete the production database", "free", donation_payload=payload())
        self.assertEqual(plan["classification"]["risk_level"], "medium")  # the COO sets the real risk at the endpoint


class StagingModelAndMigrationTests(unittest.TestCase):
    MIGRATION = REPO_DIR / "frontend" / "prisma" / "migrations" / "20261202100000_add_negative_donation_staging" / "migration.sql"
    SCHEMA = REPO_DIR / "frontend" / "prisma" / "schema.prisma"

    def test_the_status_enum_has_staging_promoted_rejected_and_pending_escalation(self):
        self.assertEqual({s.value for s in StagingStatus}, {"staging", "promoted", "rejected", "pending_escalation"})

    def test_a_staged_row_gets_a_30_day_challenge_window_and_status_staging(self):
        record = make_record()
        self.assertEqual(record.status, StagingStatus.STAGING)
        self.assertEqual(record.challenge_window_end - record.created_at, timedelta(days=30))
        self.assertIsNone(record.id)

    def test_the_record_is_immutable(self):
        with self.assertRaises(dataclasses.FrozenInstanceError):
            make_record().status = StagingStatus.PROMOTED

    def test_the_migration_defines_every_required_column_the_unique_signature_and_the_enum(self):
        sql = self.MIGRATION.read_text(encoding="utf-8")
        self.assertIn("CREATE TYPE \"NegativeDonationStatus\" AS ENUM ('staging', 'promoted', 'rejected')", sql)
        for column in ('"id" SERIAL', '"signature" TEXT NOT NULL', '"donationData" JSONB NOT NULL', '"riskLevel" TEXT NOT NULL',
                       '"tokenPayoutImmediate" DOUBLE PRECISION NOT NULL', '"tokenPayoutDelayed" DOUBLE PRECISION NOT NULL',
                       '"createdAt" TIMESTAMP(3) NOT NULL', '"challengeWindowEnd" TIMESTAMP(3) NOT NULL', "DEFAULT 'staging'"):
            self.assertIn(column, sql)
        self.assertIn('CREATE UNIQUE INDEX "NegativeDonationStaging_signature_key"', sql)

    def test_the_migration_only_adds_things(self):
        from app.agents import plan_checks
        code = plan_checks._SQL_COMMENT.sub("", self.MIGRATION.read_text(encoding="utf-8"))
        self.assertIsNone(plan_checks._FORBIDDEN_SQL.search(code), "the migration must be strictly additive")

    def test_schema_prisma_has_the_matching_model(self):
        schema = self.SCHEMA.read_text(encoding="utf-8")
        self.assertIn("model NegativeDonationStaging", schema)
        self.assertIn("enum NegativeDonationStatus", schema)
        self.assertIn("signature            String                 @unique", schema)

    def test_the_column_names_the_store_writes_exist_in_the_migration(self):
        sql = self.MIGRATION.read_text(encoding="utf-8")
        for column in ("signature", "donationData", "status", "riskLevel", "tokenPayoutImmediate", "tokenPayoutDelayed",
                       "createdAt", "challengeWindowEnd"):
            self.assertIn(f'"{column}"', sql)
            self.assertIn(f'"{column}"', donation_store._INSERT)


def make_record(**changes):
    donation = NegativeDonationSchema(**payload(**changes))
    return NegativeDonationStaging.from_evaluation(
        donation, generate_structured_signature(donation), coo_governance.evaluate_negative_donation(donation, 1.0))


class FakeConnection:
    """A DB-API connection stand-in: records every statement and answers fetchall() with the rows it was given."""

    def __init__(self, rows):
        self.rows, self.executed = rows, []

    @property
    def statements(self):
        return [sql for sql, _ in self.executed]

    def transaction(self, *args, **kwargs):
        import contextlib

        @contextlib.contextmanager
        def manager():
            yield self
        return manager()

    def cursor(self):
        return self

    @property
    def description(self):
        return [("id",)] if self.rows else None

    def execute(self, sql, params=()):
        self.executed.append((sql, params))

    def fetchall(self):
        return self.rows
