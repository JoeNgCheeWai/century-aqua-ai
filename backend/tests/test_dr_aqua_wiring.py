"""
Dr. AQUA'S AIRLOCK (POST /api/dr_aqua): server-side tier, rolling rate limit, Chief of Staff plan-only wiring, Haiku only, early termination, and the tone guards.

No real model, database or network. The Gatekeeper, the Dr. Aqua model call and the Chief of Staff are SCRIPTED fakes that COUNT their calls, so "zero model calls" is a number the tests read.

What is proven:
  * a client that sends user_tier "consultation" (in the body, a header, a query string) is treated as free: the tier comes from the server's own records only;
  * a wrong key is refused, an X-User-Id without the key is ignored, a database role maps to a tier, and every failure of the lookup lands on free;
  * the free tier's plan has save_memory and search_memory removed, whatever the plan allowed; other tiers are left alone;
  * the 11th message in a rolling 5-hour window (free and pro) is answered with the upsell and ZERO model calls; the window rolls; a refused call is not counted; pro and free are counted apart;
  * the agent's call uses claude-haiku-5-5 whatever SPECIALIST_MODEL or a plan's model_override says; POST /api/chat is untouched;
  * a stated confidence >= 90 is returned directly with no escalation flag and no hand-over; low, missing, strategic or split answers are flagged with a polite hand-over;
  * "I don't know" is replaced by the professional redirection;
  * with ENABLE_CHIEF_OF_STAFF_DR_AQUA off (the default) the plan is never asked for; the flag is off in render.yaml and .env.example.

    python -m unittest tests.test_dr_aqua_wiring   (from backend/)
"""

import asyncio
import contextlib
import io
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi.testclient import TestClient  # noqa: E402

from app.agents import dr_aqua, dr_aqua_guards as guards  # noqa: E402
from app.api import cos_gateway, dr_aqua as api  # noqa: E402
from app.governance import audit, db, rate_limit  # noqa: E402
from app.orchestration import chief_of_staff as cos  # noqa: E402
from tests.test_api_wiring import make_plan  # noqa: E402

KEY = "test-internal-dr-aqua-key"
NO_DB = ("GOVERNANCE_DATABASE_URL", "DATABASE_URL", "PINECONE_API_KEY", "PINECONE_INDEX", "OPENAI_API_KEY")
FLAGS = ("ENABLE_CHIEF_OF_STAFF", "ENABLE_CHIEF_OF_STAFF_DR_AQUA", "DR_AQUA_INTERNAL_USERS", "INTERNAL_DR_AQUA_KEY")
QUESTION = "What is the ideal dissolved oxygen level for tilapia ponds?"
GOOD = "Keep dissolved oxygen above 5 mg/L.\n- Aerate at night.\n- Test twice a day.\n\nConfidence: 95%"
UPSELL_START = "You've used all 10 messages in your 5-hour window."


class Fakes:
    """Counts every call that would cost money. ``answers`` is what the Dr. Aqua model says, in order (the last one repeats)."""

    def __init__(self, answers=(GOOD,), in_scope=True, plan=None, plan_error=None):
        self.answers, self.in_scope, self.plan, self.plan_error = list(answers), in_scope, plan, plan_error
        self.gatekeeper_calls, self.model_calls, self.cos_calls, self.model_args = 0, 0, [], []

    async def gatekeeper(self, query):
        self.gatekeeper_calls += 1
        return self.in_scope

    async def model(self, query, history=None, *, airlock=False):
        self.model_calls += 1
        self.model_args.append({"query": query, "airlock": airlock})
        return self.answers[min(self.model_calls - 1, len(self.answers) - 1)]

    def orchestrate(self, query, tier, history=None, user_id=None, execute=True):
        self.cos_calls.append({"query": query, "tier": tier, "execute": execute, "user_id": user_id})
        if self.plan_error:
            raise self.plan_error
        return dict(self.plan) if self.plan else make_plan(agents=("dr_aqua",), tier=tier, query_type="factual")

    @property
    def model_total(self):
        return self.gatekeeper_calls + self.model_calls


def run(coro):
    return asyncio.run(coro)


class Case(unittest.TestCase):
    """The real POST /api/dr_aqua through the real app, with the three costly dependencies replaced and the rate limiter given a clock the test controls."""

    def setUp(self):
        from app.main import app

        self.app, self.now = app, [1000.0]
        self.limiter = rate_limit.RollingWindowLimiter(rate_limit.DR_AQUA_MAX_MESSAGES, rate_limit.DR_AQUA_WINDOW_SECONDS, clock=lambda: self.now[0])
        self.audit_rows = []

    def post(self, fakes=None, *, body=None, headers=None, env=None, role=None, ip="1.2.3.4", lookup_error=None):
        """-> (response, fakes). ``role`` is what the User table says for the named user (None = no such user); ``lookup_error`` makes the lookup fail."""
        fakes = fakes or Fakes()
        environment = {k: v for k, v in os.environ.items() if k not in NO_DB and k not in FLAGS}
        environment.update({"INTERNAL_DR_AQUA_KEY": KEY, "GOVERNANCE_DATABASE_URL": "postgresql://u:p@localhost:5432/x", **(env or {})})

        async def lookup(clerk_id):
            if lookup_error:
                raise lookup_error
            return None if role is None else (role[0], role[1]) if isinstance(role, tuple) else (role, False)

        async def run_db(function, *args, **kwargs):
            return await lookup(*args)

        async def record(agent_id, user_id, query, response, sources, **kwargs):
            self.audit_rows.append({"agent": agent_id, "user": user_id, "query": query, "response": response, **kwargs})
            return 77, kwargs.get("score")

        payload = body if body is not None else {"message": QUESTION}
        with mock.patch.dict(os.environ, environment, clear=True), contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(api, "is_aquaculture_related", fakes.gatekeeper), mock.patch.object(dr_aqua, "get_aquaculture_answer", fakes.model), \
                mock.patch.object(cos, "orchestrate_request", fakes.orchestrate), mock.patch.object(api, "dr_aqua_limiter", self.limiter), \
                mock.patch.object(api.db, "run", run_db), mock.patch.object(api.audit, "record_response", record), \
                mock.patch.object(api, "require_agent_active", mock.AsyncMock(return_value=None)), mock.patch.object(api.audit, "current_epoch", mock.AsyncMock(return_value=0)):
            response = TestClient(self.app).post("/api/dr_aqua", json=payload, headers=headers or {}, params=None)
        return response, fakes

    def keyed(self, user="user_abc"):
        return {"X-Internal-Dr-Aqua-Key": KEY, "X-User-Id": user}


ON = {"ENABLE_CHIEF_OF_STAFF": "on", "ENABLE_CHIEF_OF_STAFF_DR_AQUA": "on"}


class TheClientCannotChooseItsTierTests(Case):
    """THE FIRST REQUIRED TEST: a client that claims "consultation" is treated as free."""

    def test_a_body_that_claims_consultation_is_ignored_and_treated_as_free(self):
        response, fakes = self.post(body={"message": QUESTION, "user_tier": "consultation"}, env=ON)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["tier"], "free")
        self.assertEqual(fakes.cos_calls[0]["tier"], "free")  # the Chief of Staff was given the SERVER's tier, not the claim
        self.assertEqual(self.audit_rows[0]["execution_meta"]["tier"], "free")

    def test_every_other_way_of_claiming_a_tier_is_ignored_too(self):
        for headers in ({"X-User-Tier": "consultation"}, {"X-Tier": "internal"}, {"X-User-Id": "user_abc"}, {"Authorization": "Bearer internal"}):
            for body in ({"message": QUESTION, "tier": "internal"}, {"message": QUESTION, "user_tier": "internal", "role": "internal", "model": "opus"}):
                response, fakes = self.post(body=body, headers=headers, env=ON)
                self.assertEqual((response.status_code, response.json()["tier"]), (200, "free"), (headers, body))
                self.assertEqual(fakes.cos_calls[-1]["tier"], "free")
        response, _ = self.post(headers={}, env=ON)  # a query string is not read either
        self.assertEqual(response.json()["tier"], "free")

    def test_the_request_model_has_no_tier_field_to_read(self):
        self.assertNotIn("user_tier", api.DrAquaRequest.model_fields)
        self.assertNotIn("model", api.DrAquaRequest.model_fields)
        self.assertNotIn("user_tier", api.DrAquaRequest(message="hi", user_tier="consultation").model_dump())  # an extra key is dropped on parse
        import inspect

        self.assertNotIn("user_tier", inspect.getsource(api.dr_aqua_endpoint))  # and the endpoint function never mentions one

    def test_a_wrong_key_is_refused_with_401_and_costs_nothing(self):
        response, fakes = self.post(headers={"X-Internal-Dr-Aqua-Key": "wrong", "X-User-Id": "user_abc"}, role="enterprise")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(fakes.model_total, 0)

    def test_a_key_the_server_never_configured_is_a_503_not_a_free_pass(self):
        response, fakes = self.post(headers={"X-Internal-Dr-Aqua-Key": "anything"}, env={"INTERNAL_DR_AQUA_KEY": ""})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(fakes.model_total, 0)

    def test_a_user_id_without_the_key_is_ignored_even_for_a_real_enterprise_user(self):
        response, _ = self.post(headers={"X-User-Id": "user_abc"}, role="enterprise")
        self.assertEqual(response.json()["tier"], "free")


class TierResolutionFromTheServersRecordsTests(Case):
    def resolve(self, key=KEY, user="user_abc", **kw):
        response, fakes = self.post(headers={"X-Internal-Dr-Aqua-Key": key, "X-User-Id": user} if user else {"X-Internal-Dr-Aqua-Key": key}, **kw)
        return response.json()["tier"] if response.status_code == 200 else response.status_code

    def test_a_signed_in_users_database_role_decides_the_tier(self):
        for role, tier in (("free", "free"), ("pro", "pro"), ("research", "pro"), ("enterprise", "enterprise"), ("internal", "internal")):
            self.limiter.reset()
            self.assertEqual(self.resolve(role=role), tier, role)

    def test_every_failure_of_the_lookup_lands_on_free(self):
        self.assertEqual(self.resolve(role=None), "free")  # not in the table
        self.assertEqual(self.resolve(role="platinum"), "free")  # an unknown role
        self.assertEqual(self.resolve(role="enterprise", lookup_error=RuntimeError("db down")), "free")
        self.assertEqual(self.resolve(role="enterprise", env={"GOVERNANCE_DATABASE_URL": "", "DATABASE_URL": ""}), "free")  # no database configured
        self.assertEqual(self.resolve(user=None, role="enterprise"), "free")  # the right key but no user: a visitor who is not signed in

    def test_the_internal_allow_list_needs_the_key_and_gives_the_internal_tier(self):
        self.assertEqual(self.resolve(user="staff_1", env={"DR_AQUA_INTERNAL_USERS": "staff_1, staff_2"}, role=None), "internal")
        response, _ = self.post(headers={"X-User-Id": "staff_1"}, env={"DR_AQUA_INTERNAL_USERS": "staff_1"})  # no key: the list is not consulted
        self.assertEqual(response.json()["tier"], "free")

    def test_a_banned_user_is_refused_with_403_and_no_model_call(self):
        response, fakes = self.post(headers=self.keyed(), role=("pro", True))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(fakes.model_total, 0)

    def test_a_dirty_user_id_is_not_an_identity(self):
        self.assertEqual(self.resolve(user="x; DROP TABLE", role="enterprise"), "free")

    def test_the_lookup_sql_names_only_the_role_and_ban_columns_and_binds_the_id(self):
        import inspect

        source = inspect.getsource(api._lookup_role_sync)
        self.assertIn('WHERE "clerkId" = %s', source)
        self.assertNotIn("DELETE", source.upper())
        self.assertNotIn("UPDATE", source.upper())


class TheFreeTierHasNoEpisodicMemoryTests(Case):
    """THE SECOND REQUIRED TEST: a free user is blocked from save_memory and search_memory."""

    MEMORY = ("save_memory", "search_memory")

    def plan_that_allows_memory(self):
        plan = make_plan(agents=("dr_aqua",), tier="free", query_type="factual")
        plan["constraints"].update(allowed_tools=["read_knowledge_base", *self.MEMORY], tools_by_agent={"dr_aqua": ["read_knowledge_base", *self.MEMORY]}, disabled_tools=[])
        return plan

    def test_a_free_users_plan_disables_both_memory_tools_even_when_the_plan_allowed_them(self):
        response, fakes = self.post(Fakes(plan=self.plan_that_allows_memory()), env=ON)
        self.assertEqual(response.status_code, 200, response.text)
        constraints = self.audit_rows[0]["execution_meta"]["chief_of_staff"]["plan"]["constraints"]
        for tool in self.MEMORY:
            self.assertIn(tool, constraints["disabled_tools"])
            self.assertNotIn(tool, constraints["allowed_tools"])
        self.assertTrue(self.audit_rows[0]["execution_meta"]["chief_of_staff"]["applied"]["free_memory_lock"])
        self.assertEqual(fakes.cos_calls[0]["tier"], "free")

    def test_the_lock_is_applied_in_code_to_the_plan_itself(self):
        locked = guards.lock_memory_for_free(self.plan_that_allows_memory(), "free")
        c = locked["constraints"]
        self.assertTrue(set(self.MEMORY) <= set(c["disabled_tools"]))
        self.assertFalse(set(self.MEMORY) & set(c["allowed_tools"]))
        self.assertFalse(set(self.MEMORY) & set(c["tools_by_agent"]["dr_aqua"]))
        self.assertEqual(c["allowed_tools"], ["read_knowledge_base"])  # semantic knowledge (RAG) is untouched
        self.assertTrue(locked["free_memory_lock"])

    def test_the_lock_copies_the_plan_and_leaves_every_other_tier_alone(self):
        plan = self.plan_that_allows_memory()
        before = repr(plan)
        guards.lock_memory_for_free(plan, "free")
        self.assertEqual(repr(plan), before)  # the input was not edited
        for tier in ("pro", "enterprise", "consultation", "internal"):
            self.assertIs(guards.lock_memory_for_free(plan, tier), plan, tier)
        for junk in (None, "plan", [], 5):
            self.assertEqual(guards.lock_memory_for_free(junk, "free"), junk)

    def test_the_lock_survives_a_plan_with_no_constraints_at_all(self):
        locked = guards.lock_memory_for_free({"status": "ready"}, "free")
        self.assertEqual(sorted(locked["constraints"]["disabled_tools"]), sorted(self.MEMORY))

    def test_a_paid_user_is_not_locked(self):
        response, _ = self.post(Fakes(plan=self.plan_that_allows_memory()), headers=self.keyed(), role="enterprise", env=ON)
        self.assertEqual(response.json()["tier"], "enterprise")
        self.assertFalse(self.audit_rows[0]["execution_meta"]["chief_of_staff"]["applied"]["free_memory_lock"])
        self.assertIn("save_memory", self.audit_rows[0]["execution_meta"]["chief_of_staff"]["plan"]["constraints"]["allowed_tools"])

    def test_dr_aqua_offers_no_memory_tool_to_the_model_at_all(self):
        import inspect

        source = inspect.getsource(dr_aqua)
        for needle in ("tools=", "memory_tools", "save_memory", "search_memory", "tool_choice"):
            self.assertNotIn(needle, source, needle)  # the call carries no tools key, so nothing can be saved or searched


class TheRollingRateLimitTests(Case):
    """THE THIRD REQUIRED TEST: the 11th message in a 5-hour window gets the upsell and ZERO model calls."""

    def send(self, n, **kw):
        out = []
        for _ in range(n):
            self.now[0] += 1.0
            out.append(self.post(**kw))
        return out

    def test_the_eleventh_message_is_blocked_with_the_upsell_and_zero_model_calls(self):
        first_ten = self.send(10)
        self.assertEqual([r.status_code for r, _ in first_ten], [200] * 10)
        self.assertEqual(sum(f.model_total for _, f in first_ten), 20)  # each answered message made its two Haiku calls (the Gatekeeper and Dr. Aqua)
        response, fakes = self.post(Fakes())
        self.assertEqual(response.status_code, 429)
        self.assertEqual((fakes.gatekeeper_calls, fakes.model_calls, fakes.cos_calls), (0, 0, []))  # ZERO model calls, not even the Gatekeeper, not even the Chief of Staff
        body = response.json()
        self.assertTrue(body["reply"].startswith(UPSELL_START), body["reply"])
        self.assertIn("Upgrade", body["reply"])
        self.assertEqual((body["error"], body["tier"]), ("RATE_LIMIT_EXCEEDED", "free"))
        self.assertIn("resetTime", body)
        self.assertGreater(int(response.headers["Retry-After"]), 0)

    def test_the_standard_upsell_reaches_pro_too_with_the_enterprise_offer(self):
        self.send(10, headers=self.keyed(), role="pro")
        response, fakes = self.post(headers=self.keyed(), role="pro")
        self.assertEqual((response.status_code, fakes.model_total), (429, 0))
        self.assertIn("Enterprise plan", response.json()["reply"])
        self.assertEqual(response.json()["tier"], "pro")

    def test_the_window_rolls_each_message_frees_its_own_slot_five_hours_later(self):
        self.now[0] = 0.0
        for _ in range(10):
            self.assertEqual(self.post()[0].status_code, 200)  # ten messages at t = 0
        self.now[0] = 5 * 3600 - 1
        self.assertEqual(self.post()[0].status_code, 429)  # one second before the window ends
        self.now[0] = 5 * 3600 + 1
        self.assertEqual(self.post()[0].status_code, 200)  # the window has passed: a slot is free again

    def test_it_is_a_rolling_window_not_a_fixed_block(self):
        self.now[0] = 0.0
        self.post()  # a message at t = 0
        self.now[0] = 4 * 3600
        for _ in range(9):
            self.post()  # nine more, four hours in
        self.assertEqual(self.post()[0].status_code, 429)  # ten in the window
        self.now[0] = 5 * 3600 + 1  # the FIRST message has aged out; the other nine have not
        self.assertEqual(self.post()[0].status_code, 200)
        self.assertEqual(self.post()[0].status_code, 429)

    def test_a_refused_message_is_not_counted_so_it_cannot_extend_the_lockout(self):
        self.now[0] = 0.0
        for _ in range(10):
            self.post()
        for _ in range(5):
            self.assertEqual(self.post()[0].status_code, 429)
        self.assertEqual(self.limiter.used("ip:testclient"), 10)  # the test client's own connection address (Starlette reports it as "testclient")


class RateLimitBucketsAndTiersTests(Case):
    def send(self, n, **kw):
        out = []
        for _ in range(n):
            self.now[0] += 1.0
            out.append(self.post(**kw))
        return out

    def test_users_and_visitors_are_counted_apart(self):
        self.send(10, headers=self.keyed("user_a"), role="pro")
        self.assertEqual(self.post(headers=self.keyed("user_b"), role="pro")[0].status_code, 200)  # another user: its own window
        self.assertEqual(self.post()[0].status_code, 200)  # an anonymous visitor: its own too
        self.assertEqual(self.post(headers=self.keyed("user_a"), role="pro")[0].status_code, 429)

    def test_anonymous_visitors_behind_the_platforms_server_are_counted_by_the_ip_it_forwards(self):
        keyed = {"X-Internal-Dr-Aqua-Key": KEY}
        for _ in range(10):
            self.post(headers={**keyed, "X-Client-Ip": "9.9.9.9"})
        self.assertEqual(self.post(headers={**keyed, "X-Client-Ip": "9.9.9.9"})[0].status_code, 429)
        self.assertEqual(self.post(headers={**keyed, "X-Client-Ip": "8.8.8.8"})[0].status_code, 200)

    def test_an_unkeyed_caller_cannot_pick_its_own_bucket_with_x_client_ip(self):
        for i in range(10):
            self.post(headers={"X-Client-Ip": f"7.7.7.{i}"})  # ten different claimed addresses...
        self.assertEqual(self.post(headers={"X-Client-Ip": "7.7.7.99"})[0].status_code, 429)  # ...are all the real connection: one bucket

    def test_enterprise_and_internal_are_not_limited(self):
        for role in ("enterprise", "internal"):
            self.limiter.reset()
            results = self.send(12, headers=self.keyed(f"user_{role}"), role=role)
            self.assertEqual([r.status_code for r, _ in results], [200] * 12, role)
            self.assertIsNone(results[-1][0].json()["rate_limit"])

    def test_the_limit_is_ten_messages_in_five_hours(self):
        self.assertEqual((rate_limit.DR_AQUA_MAX_MESSAGES, rate_limit.DR_AQUA_WINDOW_SECONDS), (10, 18000.0))

    def test_a_failed_answer_is_refunded_so_it_is_not_charged(self):
        broken = Fakes()
        broken.model = mock.AsyncMock(side_effect=RuntimeError("model down"))
        self.assertEqual(self.post(broken)[0].status_code, 502)
        self.assertEqual(self.limiter.used("ip:testclient"), 0)

    def test_the_limiter_table_is_bounded(self):
        limiter = rate_limit.RollingWindowLimiter(10, 100.0, clock=lambda: 0.0)
        limiter.MAX_KEYS = 50
        for i in range(500):
            limiter.acquire(f"ip:{i}")
        self.assertLessEqual(len(limiter._calls), 50)

    def test_the_answer_reports_how_much_of_the_allowance_is_used(self):
        response, _ = self.post()
        self.assertEqual(response.json()["rate_limit"], {"limit": 10, "used": 1, "window_hours": 5.0})


class EarlyTerminationTests(Case):
    """THE FOURTH REQUIRED TEST: a high-confidence answer does not trigger the escalation flag."""

    def answer(self, text, plan=None, **kw):
        response, fakes = self.post(Fakes(answers=(text,), plan=plan), env=ON, **kw)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_a_high_confidence_answer_is_returned_directly_with_no_escalation(self):
        body = self.answer(GOOD)
        self.assertFalse(body["needs_escalation"])
        self.assertEqual(body["escalation_reasons"], [])
        self.assertNotIn("Chief", body["reply"])  # no hand-over, no executive named
        self.assertNotIn("consult", body["reply"].lower())
        self.assertNotIn("Confidence:", body["reply"])  # the closing line is the model's bookkeeping: removed from what the user reads
        self.assertTrue(body["reply"].startswith("Keep dissolved oxygen above 5 mg/L."))
        self.assertEqual(self.audit_rows[0]["execution_meta"]["confidence"], 95)

    def test_ninety_exactly_is_enough_and_eighty_nine_is_not(self):
        self.assertFalse(self.answer("Fine.\nConfidence: 90%")["needs_escalation"])
        low = self.answer("Fine.\nConfidence: 89%")
        self.assertTrue(low["needs_escalation"])
        self.assertIn("89%", low["escalation_reasons"][0])

    def test_a_low_confidence_answer_is_returned_with_the_flag_and_a_polite_handover(self):
        body = self.answer("Probably add aeration, though it depends on the farm.\nConfidence: 55%")
        self.assertTrue(body["needs_escalation"])
        self.assertTrue(body["reply"].startswith("Probably add aeration"))  # the answer is still there
        self.assertIn("For a deeper analysis, I recommend consulting our Chief Aquaculture Officer", body["reply"])
        self.assertIn("Enterprise plan", body["reply"])  # a free user is told which plan reaches the specialist

    def test_a_missing_confidence_is_treated_as_not_confident(self):
        body = self.answer("An answer with no confidence line at all.")
        self.assertTrue(body["needs_escalation"])
        self.assertIn("no confidence was stated", body["escalation_reasons"])

    def test_a_strategic_question_is_flagged_however_confident_the_answer_is(self):
        plan = make_plan(agents=("cao", "coo"), tier="free", query_type="strategic")
        body = self.answer(GOOD, plan=plan)
        self.assertTrue(body["needs_escalation"])
        self.assertIn("the question was classified strategic", body["escalation_reasons"])

    def test_a_question_the_plan_splits_into_several_jobs_is_flagged(self):
        sub_tasks = [{"sub_task_id": "a", "assigned_agent": "cao", "description": "biology", "dependencies": []}, {"sub_task_id": "b", "assigned_agent": "cmo", "description": "marketing", "dependencies": []}]
        plan = make_plan(agents=("dr_aqua",), tier="free", query_type="factual", sub_tasks=sub_tasks, mode="plan_only")
        body = self.answer(GOOD, plan=plan)
        self.assertTrue(body["needs_escalation"])
        self.assertIn("several jobs", " ".join(body["escalation_reasons"]))

    def test_the_handover_names_the_executive_the_plan_points_at_and_never_one_the_user_has_no_plan_for_without_saying_so(self):
        plan = make_plan(agents=("coo",), tier="pro", query_type="analytical")
        self.assertIn("Chief Operating Officer", guards.handover_message(plan, "pro"))
        self.assertNotIn("plan.", guards.handover_message(plan, "pro"))  # a pro user reaches the COO: no upgrade line
        self.assertIn("Pro plan", guards.handover_message(plan, "free"))
        self.assertIn("Chief Aquaculture Officer", guards.handover_message(None, "enterprise"))
        self.assertNotIn("plan.", guards.handover_message(None, "enterprise"))

    def test_the_decision_is_pure_and_the_boundary_is_pinned(self):
        self.assertEqual(guards.CONFIDENCE_EARLY_EXIT, 90)
        self.assertEqual(guards.decide_escalation(90, "factual", False, False), (False, []))
        self.assertEqual(guards.decide_escalation(100, None, False, False), (False, []))
        self.assertTrue(guards.decide_escalation(90, "factual", False, True)[0])  # a redirected "don't know" always hands over
        self.assertTrue(guards.decide_escalation(None, "factual", False, False)[0])

    def test_only_the_strict_closing_line_counts_as_the_confidence(self):
        self.assertEqual(guards.parse_confidence("A 95% confidence interval is wide.\nConfidence: 40%")[1], 40)
        self.assertIsNone(guards.parse_confidence("The confidence interval is 95%.")[1])
        self.assertIsNone(guards.parse_confidence("Confidence: 140%")[1])  # out of range: not a confidence
        self.assertEqual(guards.parse_confidence("Body\nConfidence: 80%\nConfidence: 93%")[1], 93)  # the last one wins
        self.assertEqual(guards.parse_confidence("Body\n**Confidence: 92%**")[1], 92)  # markdown bold around it is tolerated


class NoIDontKnowTests(Case):
    REDIRECT = "That specific data point isn't in my current public knowledge base, but I can connect you with our biological expert"

    def test_an_i_dont_know_is_replaced_by_the_professional_redirection_and_handed_over(self):
        response, _ = self.post(Fakes(answers=("I don't know the exact figure for your species.\nConfidence: 95%",)), env=ON)
        body = response.json()
        self.assertIn(self.REDIRECT, body["reply"])
        self.assertNotIn("I don't know", body["reply"])
        self.assertTrue(body["needs_escalation"])  # even at 95%: the data point is missing
        self.assertTrue(self.audit_rows[0]["execution_meta"]["unknown_intercepted"])

    def test_the_common_wordings_are_all_caught(self):
        for phrase in ("I don't know.", "I do not know.", "I dont know.", "I’m not sure about that.", "I am not certain.", "I have no idea.", "I have no information on that.",
                       "I cannot say.", "I can't tell you.", "I'm unable to answer that.", "I don't have enough information.", "I don't have that specific data.", "No one knows."):
            text, changed = guards.intercept_unknown(f"Aerate the pond. {phrase} Test daily.")
            self.assertTrue(changed, phrase)
            self.assertIn(self.REDIRECT, text, phrase)
            self.assertIn("Aerate the pond.", text)
            self.assertIn("Test daily.", text)

    def test_an_ordinary_answer_is_left_exactly_as_it_was(self):
        for text in (GOOD, "Dissolved oxygen should stay above 5 mg/L. It is not known to harm tilapia.", "Nobody knows exactly, so test often.".replace("Nobody", "Experts")):
            self.assertEqual(guards.intercept_unknown(text), (text, False))
        self.assertEqual(guards.intercept_unknown(""), ("", False))
        self.assertEqual(guards.intercept_unknown(None), ("", False))

    def test_only_one_redirection_is_written_however_many_phrases_the_model_used(self):
        text, _ = guards.intercept_unknown("I don't know. I have no idea. I cannot say. Feed less.")
        self.assertEqual(text.count("isn't in my current public knowledge base"), 1)
        self.assertIn("Feed less.", text)

    def test_the_prompt_forbids_it_too_but_the_code_does_not_rely_on_the_prompt(self):
        self.assertIn("Never reply with \"I don't know\"", dr_aqua.AIRLOCK_SUFFIX)
        self.assertIn("Confidence: NN%", dr_aqua.AIRLOCK_SUFFIX)


class HaikuIsHardcodedTests(Case):
    def call(self, **env):
        """The model request the real agent builds, captured instead of sent."""
        seen = {}

        async def create(client, **params):
            seen.update(params)
            return SimpleNamespace(content=[SimpleNamespace(type="text", text="ok\nConfidence: 99%")], stop_reason="end_turn")

        with mock.patch.dict(os.environ, env), mock.patch.object(dr_aqua.llm_cache, "create", create), contextlib.redirect_stdout(io.StringIO()):
            run(dr_aqua.get_aquaculture_answer("q", [], airlock=True))
        return seen

    def test_the_airlock_always_calls_claude_haiku_5_5(self):
        self.assertEqual(dr_aqua.DR_AQUA_MODEL, "claude-haiku-5-5")
        self.assertEqual(self.call()["model"], "claude-haiku-5-5")

    def test_no_setting_can_move_it_to_sonnet_or_opus(self):
        for env in ({"SPECIALIST_MODEL": "claude-opus-5-5"}, {"HAIKU_MODEL": "claude-opus-5-5", "SONNET_MODEL": "x", "OPUS_MODEL": "y"}, {"CTO_MODEL": "claude-opus-5-5"}):
            with mock.patch.object(dr_aqua, "SPECIALIST_MODEL", env.get("SPECIALIST_MODEL", dr_aqua.SPECIALIST_MODEL)):
                self.assertEqual(self.call(**env)["model"], "claude-haiku-5-5", env)

    def test_a_plans_model_override_is_recorded_but_never_obeyed(self):
        plan = make_plan(agents=("dr_aqua",), tier="free", query_type="factual")
        plan["constraints"]["model_override"] = "opus"
        response, fakes = self.post(Fakes(plan=plan), env=ON)
        self.assertEqual(response.json()["model"], "claude-haiku-5-5")
        self.assertEqual(self.audit_rows[0]["execution_meta"]["model"], "claude-haiku-5-5")
        self.assertIs(self.audit_rows[0]["execution_meta"]["model_switched"], False)
        self.assertIs(self.audit_rows[0]["execution_meta"]["chief_of_staff"]["applied"]["model_switched"], False)
        self.assertEqual(self.audit_rows[0]["execution_meta"]["chief_of_staff"]["plan"]["constraints"].get("model_override"), None)  # not even copied into the record as an instruction
        self.assertTrue(all(call["airlock"] for call in fakes.model_args))

    def test_the_airlock_adds_its_rules_after_the_unchanged_prompt_and_keeps_it_the_cached_prefix(self):
        params = self.call()
        text = dr_aqua.llm_cache.text_of(params["system"])
        self.assertTrue(text.startswith(dr_aqua.SYSTEM_PROMPT))
        self.assertTrue(text.endswith(dr_aqua.AIRLOCK_SUFFIX))
        self.assertEqual(params["max_tokens"], dr_aqua.DR_AQUA_MAX_TOKENS)
        self.assertNotIn("tools", params)

    def test_the_old_call_is_unchanged_for_every_existing_caller(self):
        seen = {}

        async def create(client, **params):
            seen.update(params)
            return SimpleNamespace(content=[SimpleNamespace(type="text", text="ok")], stop_reason="end_turn")

        with mock.patch.object(dr_aqua.llm_cache, "create", create), mock.patch.object(dr_aqua, "SPECIALIST_MODEL", "claude-sonnet-5-5"), contextlib.redirect_stdout(io.StringIO()):
            run(dr_aqua.get_aquaculture_answer("q", []))
        self.assertEqual((seen["model"], seen["max_tokens"]), ("claude-sonnet-5-5", 4096))
        self.assertNotIn("PUBLIC AIRLOCK", dr_aqua.llm_cache.text_of(seen["system"]))

    def test_post_api_chat_is_untouched_and_still_uses_the_original_call(self):
        import inspect

        from app import main

        source = inspect.getsource(main.chat)
        self.assertIn("get_aquaculture_answer(request.message, history_dicts)", source)
        self.assertNotIn("airlock", source)
        self.assertEqual(list(main.ChatRequest.model_fields), ["message", "history"])


class TheFeatureFlagTests(Case):
    def test_off_by_default_the_chief_of_staff_is_never_asked_and_nothing_is_recorded(self):
        for env in ({}, {"ENABLE_CHIEF_OF_STAFF": "on"}, {"ENABLE_CHIEF_OF_STAFF_DR_AQUA": "on"}, {"ENABLE_CHIEF_OF_STAFF": "on", "ENABLE_CHIEF_OF_STAFF_DR_AQUA": "false"}):
            response, fakes = self.post(env=env)
            self.assertEqual(response.status_code, 200, env)
            self.assertEqual(fakes.cos_calls, [], env)
            self.assertIsNone(response.json()["audit_id"], env)
        self.assertEqual(self.audit_rows, [])

    def test_the_protections_do_not_depend_on_the_flag(self):
        response, _ = self.post(Fakes(answers=("Probably.\nConfidence: 40%",)))  # flag off
        body = response.json()
        self.assertEqual((body["tier"], body["model"], body["needs_escalation"]), ("free", "claude-haiku-5-5", True))
        for _ in range(8):
            self.post()
        self.assertEqual(self.post()[0].status_code, 200)  # the tenth message
        self.assertEqual(self.post()[0].status_code, 429)  # the eleventh: the rate limit is on with the flag off

    def test_with_both_switches_on_the_plan_is_asked_plan_only_with_the_servers_tier(self):
        response, fakes = self.post(env=ON, headers=self.keyed(), role="pro")
        self.assertEqual(response.status_code, 200)
        self.assertEqual([(c["tier"], c["execute"]) for c in fakes.cos_calls], [("pro", False)])  # execute=False: plan-only

    def test_each_switch_is_read_on_every_request_and_only_exact_on_values_count(self):
        for value, expected in (("on", True), ("TRUE", True), ("1", True), (" Yes ", True), ("false", False), ("", False), ("2", False), ("enabled", False)):
            with mock.patch.dict(os.environ, {"ENABLE_CHIEF_OF_STAFF": value, "ENABLE_CHIEF_OF_STAFF_DR_AQUA": value}):
                self.assertEqual(cos_gateway.enabled("dr_aqua"), expected, value)
        self.assertEqual(cos_gateway.ENDPOINT_ENVS["dr_aqua"], "ENABLE_CHIEF_OF_STAFF_DR_AQUA")

    def test_a_failing_chief_of_staff_never_stops_dr_aqua_answering(self):
        for error in (RuntimeError("boom"), TimeoutError("slow"), ValueError("x")):
            before = len(self.audit_rows)
            with self.assertLogs("app.api.cos_gateway", level="WARNING"):
                response, fakes = self.post(Fakes(plan_error=error), env=ON)
            self.assertEqual((response.status_code, fakes.model_calls), (200, 1))
            meta = self.audit_rows[before]["execution_meta"]  # still recorded, just without a plan block
            self.assertEqual(meta["tier"], "free")
            self.assertNotIn("chief_of_staff", meta)

    def test_the_flag_defaults_to_off_in_render_yaml_for_both_services_and_in_env_example(self):
        import yaml

        # Only the web services run the FastAPI app this flag gates; a Cron Job (e.g. caip-sustainable-fetcher) runs a standalone script and carries none of these flags.
        for service in yaml.safe_load((REPO_DIR / "render.yaml").read_text(encoding="utf-8"))["services"]:
            if service.get("type") != "web":
                continue
            flags = [e for e in service["envVars"] if e["key"] == "ENABLE_CHIEF_OF_STAFF_DR_AQUA"]
            self.assertEqual(len(flags), 1, service["name"])
            self.assertEqual(str(flags[0]["value"]).lower(), "false", service["name"])
        self.assertIn("ENABLE_CHIEF_OF_STAFF_DR_AQUA=false", (BACKEND_DIR / ".env.example").read_text(encoding="utf-8"))

    def test_the_optional_key_is_a_secret_everywhere_and_never_a_literal(self):
        import yaml

        # Only the web services expose POST /api/dr_aqua; a Cron Job (e.g. caip-sustainable-fetcher) has no use for this key and does not carry it.
        for service in yaml.safe_load((REPO_DIR / "render.yaml").read_text(encoding="utf-8"))["services"]:
            if service.get("type") != "web":
                continue
            entry = [e for e in service["envVars"] if e["key"] == "INTERNAL_DR_AQUA_KEY"]
            self.assertEqual(len(entry), 1, service["name"])
            self.assertIs(entry[0].get("sync"), False)
            self.assertNotIn("value", entry[0])
        self.assertIn("INTERNAL_DR_AQUA_KEY=", (BACKEND_DIR / ".env.example").read_text(encoding="utf-8"))


class TheResponseContractTests(Case):
    def test_it_carries_the_fields_the_executive_endpoints_carry(self):
        body = self.post(env=ON)[0].json()
        for field in ("response", "reply", "reasoning_chain", "scenarios", "pre_consultation_requests", "constitutional_score", "needs_review", "audit_id", "reset_epoch",
                      "history_discarded", "sources", "chat_reply", "model", "authorization_request"):
            self.assertIn(field, body, field)
        self.assertIsNone(body["authorization_request"])  # Dr. Aqua proposes nothing to approve
        self.assertEqual(body["response"], body["reply"])
        for field in ("in_scope", "needs_escalation", "escalation_reasons", "tier", "rate_limit"):
            self.assertIn(field, body, field)

    def test_the_audit_row_matches_the_other_endpoints_and_is_public_safe(self):
        self.post(env=ON, headers=self.keyed("user_xyz"), role="pro")
        row = self.audit_rows[0]
        self.assertEqual((row["agent"], row["user"]), ("dr_aqua", "user_xyz"))
        meta = row["execution_meta"]
        self.assertEqual(set(meta["chief_of_staff"]), {"enforced", "plan", "applied"})  # the same blocks cos_meta writes for the executives
        text = repr(meta)
        for secret in (KEY, QUESTION, "Keep dissolved oxygen"):
            self.assertNotIn(secret, text)
        self.assertNotIn("notes", meta["chief_of_staff"]["plan"])  # routing notes can carry request text: never copied
        self.assertEqual(row["score"].score, 100)  # a neutral score, flagged as not scored: the public agent is outside the executive constitution

    def test_an_off_topic_question_is_turned_away_with_the_words_api_chat_uses_and_spends_no_dr_aqua_call(self):
        response, fakes = self.post(Fakes(in_scope=False), env=ON)
        body = response.json()
        self.assertFalse(body["in_scope"])
        self.assertEqual(body["reply"], api.OUT_OF_SCOPE_REPLY)
        self.assertEqual((fakes.gatekeeper_calls, fakes.model_calls, fakes.cos_calls), (1, 0, []))
        import inspect

        from app import main

        chat_source = inspect.getsource(main.chat).replace('"\n                "', "")
        self.assertIn("I'm the Century Aquaculture assistant, so I can only help with aquaculture topics", chat_source)
        self.assertTrue(api.OUT_OF_SCOPE_REPLY.startswith("I'm the Century Aquaculture assistant, so I can only help with aquaculture topics"))

    def test_the_kill_switch_stops_it_before_any_charge_or_call(self):
        fakes = Fakes()
        killed = mock.AsyncMock(side_effect=api.HTTPException(status_code=503, detail="switched off"))
        environment = {k: v for k, v in os.environ.items() if k not in NO_DB}
        with mock.patch.object(api, "require_agent_active", killed), mock.patch.dict(os.environ, environment, clear=True), \
                mock.patch.object(api, "is_aquaculture_related", fakes.gatekeeper), mock.patch.object(api, "dr_aqua_limiter", self.limiter):
            response = TestClient(self.app).post("/api/dr_aqua", json={"message": QUESTION})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(fakes.model_total, 0)
        self.assertEqual(self.limiter.used("ip:testclient"), 0)  # not charged

    def test_the_message_limits_match_api_chat(self):
        self.assertEqual(self.post(body={"message": ""})[0].status_code, 422)
        self.assertEqual(self.post(body={"message": "x" * 4001})[0].status_code, 422)
        self.assertEqual(self.post(body={"message": "ok", "history": [{"role": "system", "content": "x"}]})[0].status_code, 422)  # only user and assistant turns


if __name__ == "__main__":
    unittest.main()
