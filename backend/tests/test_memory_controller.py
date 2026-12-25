"""
The MEMORY CONTROLLER (shadow mode): app/memory/controller.py.

    cd backend; python -m unittest tests.test_memory_controller

Four groups:
  1. PURE: the salience score, the policy table, the mode switch, the gates' decisions (no database, no network).
  2. SHADOW vs ENFORCE vs OFF: the same call, three modes. Shadow logs the verdict and changes NOTHING; enforce refuses; off logs nothing.
  3. THE KILL SWITCH: the REAL kill_switch.py on an in-memory stand-in for Postgres (FakePg from test_llm_executor_governance). A killed agent has no memory in
     EVERY mode (shadow, enforce and off), and an unreadable kill state fails closed.
  4. THE REAL LOCAL DATABASE (skipped unless the local `prisma dev` server has the add_executive_memory_status migration; never Neon): the status column, soft
     delete, probation, and the decision-log row (which must never hold the memory's text). Every row these tests make is removed.

Honest limits: the salience heuristic is judged here only on examples written by hand; whether its thresholds suit REAL executive traffic is exactly what shadow
mode is for, and these tests cannot show that. Pinecone and OpenAI are the in-memory fakes from test_executive_memory.
"""

import asyncio
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import exec_tools, memory_tools, registry  # noqa: E402
from app.governance import db, kill_switch, strategy_store  # noqa: E402
from app.memory import controller as ctl  # noqa: E402
from app.orchestration import orchestrator_agent as oa  # noqa: E402
from tests.test_executive_memory import FakeIndex, FakeOpenAI, fake_world  # noqa: E402
from tests.test_llm_executor_governance import GovernanceTestCase  # noqa: E402
from tests.test_mission_control_api import DB_READY, _sql  # noqa: E402

TAG = "memtest"  # every title the DB tests save starts with it (the same tag test_executive_memory cleans)
GOOD = {"title": "DO below 4.0 means no feed increase",
        "insight": "When dissolved oxygen is below 4.0 mg/L, do not increase the feed ration: fish cannot use it and the water gets worse.",
        "context": "The CEO set this rule after the pond 3 incident."}
ROUTINE = {"title": "Fixed a typo", "insight": "Fixed a typo in a comment.", "context": ""}
MODERATE = {"title": f"{TAG} belts", "insight": "Always check the belts weekly", "context": ""}
SAVED = SimpleNamespace(ok=True, status="saved", message="Saved to memory: 'x' (under CAO).", vector_id="mem-abc", step="", reason="")


def run(coro):
    return asyncio.run(coro)


def outcome():
    return SimpleNamespace(memory_saves=0, memory_searches=0)


def set_mode(value):
    return mock.patch.dict(os.environ, {ctl.MODE_ENV: value})


# ================================================================================================ 1. PURE
class SalienceTests(unittest.TestCase):
    def test_a_real_rule_with_a_number_and_a_reason_scores_high_and_is_active(self):
        s = ctl.salience(**GOOD)
        self.assertGreaterEqual(s.score, 0.8)
        self.assertEqual(s.band, "active")

    def test_a_routine_edit_scores_zero_and_is_rejected(self):
        s = ctl.salience(**ROUTINE)
        self.assertEqual((s.score, s.band), (0.0, "reject"))
        self.assertLess(s.features["routine_edit"], 0)

    def test_a_vague_short_note_is_below_the_floor(self):
        self.assertEqual(ctl.salience("Some things", "Maybe something might happen somehow.", "").band, "reject")

    def test_a_moderate_note_lands_on_probation(self):
        s = ctl.salience(MODERATE["title"], MODERATE["insight"], "")
        self.assertEqual(s.band, "probation")
        self.assertTrue(ctl.POLICY["write"]["reject_below"] <= s.score < ctl.POLICY["write"]["probation_below"])

    def test_the_score_is_always_between_zero_and_one_and_is_deterministic(self):
        for text in ("", "x" * 5000, "must never always " * 50, "typo comment lint " * 20):
            a, b = ctl.salience(text, text, text), ctl.salience(text, text, text)
            self.assertEqual(a.score, b.score)
            self.assertTrue(0.0 <= a.score <= 1.0)

    def test_it_never_fails_on_odd_input(self):
        self.assertEqual(ctl.salience(None, None, None).score, ctl.salience("", "", "").score)

    def test_the_bands_follow_the_policy_table_not_numbers_hidden_in_the_function(self):
        with mock.patch.dict(ctl.POLICY["write"], {"reject_below": 0.9, "probation_below": 1.01}):  # GOOD scores 1.0: now below the (raised) active line
            self.assertEqual(ctl.salience(**GOOD).band, "probation")
            self.assertEqual(ctl.salience(**ROUTINE).band, "reject")


class TitleLengthBiasTests(unittest.TestCase):
    """The score must not depend on how long the TITLE is. (It once did: 4+ title words earned 0.10, so one rule scored 0.55 or 0.45, active or probation.)"""

    RULE = "Always check the aerator belt tension weekly"
    TITLES = ("", "Belts", "memtest belts", "Aerator belt checks", "Check aerator belt tension weekly", "Please remember to check the aerator belt tension every single week")

    def test_the_same_insight_scores_the_same_whatever_the_title(self):
        scores = {title: ctl.salience(title, self.RULE, "").score for title in self.TITLES}
        self.assertEqual(len(set(scores.values())), 1, scores)

    def test_the_same_insight_lands_in_the_same_band_whatever_the_title(self):
        self.assertEqual({ctl.salience(t, self.RULE, "").band for t in self.TITLES}, {"active"})

    def test_the_two_word_and_the_four_word_title_case_from_the_brief(self):
        two, four = ctl.salience("memtest belts", self.RULE, ""), ctl.salience("Check aerator belt tension weekly", self.RULE, "")
        self.assertEqual((two.score, two.band), (four.score, four.band))
        self.assertEqual((two.score, two.band), (0.55, "active"))  # base 0.10 + detail 0.10 + one rule word 0.25 + specificity 0.10

    def test_there_is_no_title_feature_any_more_and_the_credit_is_for_the_insight(self):
        features = ctl.salience("A title that is long enough to have earned a bonus", self.RULE, "").features
        self.assertNotIn("specific_title", features)
        self.assertEqual(features["specific_content"], 0.1)

    def test_a_title_cannot_rescue_a_thin_insight_or_sink_a_good_one(self):
        thin = "Never overfeed"  # 2 words
        self.assertEqual(ctl.salience("", thin, "").score, ctl.salience("A long and very descriptive title for a thin note", thin, "").score)
        good = GOOD["insight"]
        self.assertEqual(ctl.salience("", good, GOOD["context"]).score, ctl.salience(GOOD["title"], good, GOOD["context"]).score)

    def test_an_insight_under_three_words_earns_no_specificity_credit(self):
        for insight in ("", "Never", "Never overfeed"):
            self.assertEqual(ctl.salience("x", insight, "").features["specific_content"], 0.0, insight)
        self.assertGreater(ctl.salience("x", "Never overfeed ponds", "").features["specific_content"], 0.0)  # three words: the minimum

    def test_the_credit_is_scaled_by_words_over_five_and_capped_at_full_credit(self):
        credit = lambda n: ctl.salience("x", " ".join(["word"] * n), "").features["specific_content"]  # noqa: E731
        self.assertEqual([credit(n) for n in (3, 4, 5, 6, 40)], [0.06, 0.08, 0.1, 0.1, 0.1])  # 0.10 x min(1, n / 5)
        self.assertEqual(credit(5), credit(500))

    def test_the_new_numbers_live_in_the_policy_table(self):
        self.assertEqual(ctl.POLICY["salience"], {"min_word_count": 3, "full_credit_words": 5, "specificity_weight": 0.10})
        with mock.patch.dict(ctl.POLICY["salience"], {"min_word_count": 6}):
            self.assertEqual(ctl.salience("x", self.RULE, "").features["specific_content"], 0.1)  # 7 words: still credited
            self.assertEqual(ctl.salience("x", "Check belts weekly now please", "").features["specific_content"], 0.0)  # 5 words: below 6

    def test_the_thresholds_and_the_other_weights_were_not_touched(self):
        self.assertEqual((ctl.POLICY["write"]["reject_below"], ctl.POLICY["write"]["probation_below"]), (0.30, 0.50))
        features = ctl.salience("x", GOOD["insight"], GOOD["context"]).features
        self.assertEqual({k: v for k, v in features.items() if k != "specific_content"},
                         {"base": 0.1, "detail": 0.2, "rule_language": 0.25, "quantity": 0.2, "reason_given": 0.15, "routine_edit": 0.0, "vague_wording": 0.0})

    def test_known_limit_words_IN_the_title_still_count_because_the_wording_scan_reads_title_and_insight_together(self):
        """Pinned on purpose, NOT endorsed: the fix removed the title's LENGTH from the score, not its CONTENT. A title that says 'always' or 'rule' still earns the
        rule-word credit, because many real memories put the rule in the title. Whether that should change is a scoring decision for after the shadow data."""
        plain = ctl.salience("Belt checks", self.RULE, "").features["rule_language"]
        with_rule_word = ctl.salience("Always remember the belt rule", self.RULE, "").features["rule_language"]
        self.assertEqual((plain, with_rule_word), (0.25, 0.3))

    def test_a_routine_edit_and_vague_wording_are_still_rejected_whatever_the_title(self):
        for title in ("", "A long descriptive title about nothing much at all"):
            self.assertEqual(ctl.salience(title, ROUTINE["insight"], "").band, "reject")
            self.assertEqual(ctl.salience(title, "Maybe something might happen somehow.", "").band, "reject")


class PolicyAndModeTests(unittest.TestCase):
    def test_the_tier_ladder_is_the_orchestrators(self):
        self.assertEqual(ctl.TIER_LEVELS, oa.TIER_HIERARCHY)

    def test_every_tier_the_policy_names_exists(self):
        self.assertTrue(set(ctl.POLICY["tiers"].values()) <= set(ctl.TIER_LEVELS))

    def test_the_writer_roles_are_exactly_the_roles_memory_tools_accepts(self):
        self.assertEqual(set(ctl.POLICY["roles"]), set(memory_tools.MEMORY_ROLES))

    def test_the_coo_is_never_its_own_reviewer_and_the_ceo_is_never_held_back(self):
        self.assertEqual(ctl.POLICY["roles"]["COO"]["review"], "ceo")
        self.assertTrue(ctl.POLICY["roles"]["CEO"]["bypass_salience"])

    def test_the_statuses_are_the_three_the_schema_documents(self):
        self.assertEqual(ctl.STATUSES, ("active", "probation", "archived"))
        schema = (BACKEND_DIR.parent / "frontend" / "prisma" / "schema.prisma").read_text(encoding="utf-8")
        self.assertIn('status       String   @default("active")', schema)

    def test_the_default_mode_is_shadow(self):
        env = {k: v for k, v in os.environ.items() if k != ctl.MODE_ENV}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(ctl.mode(), "shadow")

    def test_the_three_modes_are_read_and_anything_else_is_shadow_never_enforce(self):
        for raw, want in (("enforce", "enforce"), (" ENFORCE ", "enforce"), ("off", "off"), ("shadow", "shadow"), ("", "shadow"),
                          ("enforced", "shadow"), ("true", "shadow"), ("1", "shadow"), ("on", "shadow")):
            with set_mode(raw):
                self.assertEqual(ctl.mode(), want, raw)


class ReadGateTests(unittest.TestCase):
    def test_every_executive_clears_the_episodic_tier(self):
        for role in registry.AGENTS:
            self.assertEqual(ctl.decide_read(role, "ammonia is rising in the nursery tanks").action, "allow", role)

    def test_an_unknown_agent_is_blocked_fail_closed(self):
        d = ctl.decide_read("intern", "ammonia is rising in the nursery tanks")
        self.assertEqual((d.action, d.reasons), ("block", ["tier"]))

    def test_the_public_agent_is_below_the_episodic_tier(self):
        self.assertEqual(ctl.decide_read("dr_aqua", "ammonia is rising in the nursery tanks").reasons, ["tier"])

    def test_a_question_with_nothing_to_search_on_is_blocked(self):
        for q in ("", "   ", "hi", "ok the and", None, 42):
            self.assertEqual(ctl.decide_read("cao", q).reasons, ["no_query_words"], repr(q))

    def test_a_kind_of_memory_above_the_agents_tier_is_blocked(self):
        self.assertEqual(ctl.decide_read("coo", "a question about prediction models", "predictive").reasons, ["tier"])  # the COO is pro; predictive needs enterprise
        self.assertEqual(ctl.decide_read("cao", "a question about prediction models", "predictive").action, "allow")  # the CAO is enterprise


class JudgeHitTests(unittest.TestCase):
    NOW = ctl.datetime(2026, 12, 3)

    def hit(self, **kw):
        return {"id": "mem-1", "score": 0.8, "created_at": "2026-11-01T00:00:00+00:00", **kw}

    def test_a_good_active_note_is_served(self):
        self.assertEqual(ctl.judge_hit(self.hit(), {"mem-1": "active"}, self.NOW), [])

    def test_archived_and_probation_notes_are_not_served(self):
        self.assertEqual(ctl.judge_hit(self.hit(), {"mem-1": "archived"}, self.NOW), ["archived"])
        self.assertEqual(ctl.judge_hit(self.hit(), {"mem-1": "probation"}, self.NOW), ["probation"])

    def test_a_vector_with_no_postgres_row_is_an_orphan(self):
        self.assertEqual(ctl.judge_hit(self.hit(), {}, self.NOW), ["orphan_vector"])

    def test_unknown_statuses_do_not_invent_an_orphan(self):
        self.assertEqual(ctl.judge_hit(self.hit(), None, self.NOW), [])

    def test_a_weak_match_and_an_old_note_are_flagged(self):
        self.assertEqual(ctl.judge_hit(self.hit(score=0.1), {"mem-1": "active"}, self.NOW), ["low_score"])
        self.assertEqual(ctl.judge_hit(self.hit(created_at="2025-01-01T00:00:00+00:00"), {"mem-1": "active"}, self.NOW), ["stale"])

    def test_a_missing_or_garbled_date_never_makes_a_note_stale(self):
        for bad in (None, "", "not a date"):
            self.assertEqual(ctl.judge_hit(self.hit(created_at=bad), {"mem-1": "active"}, self.NOW), [])

    def test_the_age_limit_is_the_learning_loops(self):
        self.assertEqual(ctl.POLICY["read"]["max_age_days"], strategy_store.MAX_AGE_DAYS)


class WriteGateTests(unittest.TestCase):
    def gate(self, role, note):
        with mock.patch.object(db, "is_configured", return_value=False):
            return run(ctl.decide_write(role, note["title"], note["insight"], note["context"]))

    def with_rows(self, rows, role="CAO"):
        with mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(ctl, "_recent_sync", return_value=rows):
            return run(ctl.decide_write(role, GOOD["title"], GOOD["insight"], GOOD["context"]))

    def test_a_good_lesson_is_accepted(self):
        d = self.gate("CAO", GOOD)
        self.assertEqual((d.action, d.would_block, d.review_by), ("accept", False, "none"))

    def test_a_routine_note_would_be_rejected(self):
        d = self.gate("CTO", ROUTINE)
        self.assertEqual((d.action, d.reasons, d.would_block), ("reject", ["low_salience"], True))

    def test_a_moderate_note_goes_to_probation_with_its_reviewer(self):
        self.assertEqual(self.gate("CAO", MODERATE).action, "probation")
        self.assertEqual(self.gate("CAO", MODERATE).review_by, "coo")
        self.assertEqual(self.gate("COO", MODERATE).review_by, "ceo")  # the COO's own notes are reviewed by the CEO

    def test_the_ceo_is_never_held_back_by_salience(self):
        self.assertEqual(self.gate("CEO", ROUTINE).action, "accept")

    def test_an_unknown_writer_is_rejected(self):
        self.assertEqual(self.gate("INTERN", GOOD).reasons, ["unknown_role"])
        self.assertEqual(self.gate("", GOOD).reasons, ["unknown_role"])

    def test_the_role_is_case_insensitive(self):
        self.assertEqual(self.gate("cao", GOOD).action, "accept")

    def test_a_near_duplicate_is_rejected_and_names_what_it_matched(self):
        d = self.with_rows([{"id": "row-7", "vectorId": "mem-other", "title": GOOD["title"] + " now", "insight": GOOD["insight"]}])
        self.assertEqual((d.action, d.reasons, d.duplicate_of), ("reject", ["near_duplicate"], "row-7"))

    def test_an_exact_repeat_is_left_to_the_claim_not_rejected_here(self):
        own = memory_tools.vector_id("CAO", GOOD["title"], GOOD["insight"])
        d = self.with_rows([{"id": "row-1", "vectorId": own, "title": GOOD["title"], "insight": GOOD["insight"]}])
        self.assertEqual(d.action, "accept")
        self.assertIn("exact_duplicate_handled_by_claim", d.reasons)

    def test_a_different_lesson_is_not_a_duplicate(self):
        d = self.with_rows([{"id": "r", "vectorId": "mem-x", "title": "Ammonia limit", "insight": "Cut feeding when ammonia passes 0.5 mg/L in the nursery."}])
        self.assertEqual(d.action, "accept")

    def test_a_failing_duplicate_check_never_blocks_a_write(self):
        with mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(ctl, "_recent_sync", side_effect=RuntimeError("down")):
            d = run(ctl.decide_write("CAO", GOOD["title"], GOOD["insight"], GOOD["context"]))
        self.assertEqual(d.action, "accept")
        self.assertIn("dedup_unavailable", d.reasons)

    def test_jaccard_is_symmetric_and_bounded(self):
        a, b = "oxygen below four means no feed increase", "feed increase is bad when oxygen is below four"
        self.assertEqual(ctl.jaccard(a, b), ctl.jaccard(b, a))
        self.assertEqual(ctl.jaccard(a, a), 1.0)
        self.assertEqual(ctl.jaccard("", ""), 0.0)
        self.assertEqual(ctl.jaccard("alpha beta", "gamma delta"), 0.0)


# ================================================================================================ 2. SHADOW vs ENFORCE vs OFF
class ModesBase(unittest.TestCase):
    """memory_tools.handle and the kill-switch read are stubbed; the decision log is captured. Only the CONTROLLER's behaviour is under test."""

    def setUp(self):
        self.entries = []

        async def capture(role, store, target_id, entry, persist=True):
            self.entries.append(dict(entry, _role=role, _store=store, _persist=persist))

        self.tool = mock.AsyncMock(return_value=("ok text", True, "memory:save", 1))
        self.set_status = mock.AsyncMock(return_value={"ok": True})
        for patcher in (mock.patch.object(ctl, "_log", capture), mock.patch.object(memory_tools, "handle", self.tool),
                        mock.patch.object(memory_tools, "switched_off", mock.AsyncMock(return_value=None)),
                        mock.patch.object(ctl, "set_status", self.set_status),
                        mock.patch.object(db, "is_configured", return_value=False)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def save(self, note, role="cao"):
        return run(ctl.handle(role, "save_memory", dict(note), outcome()))

    def search(self, query, role="cao"):
        return run(ctl.handle(role, "search_memory", {"query": query}, outcome()))


class ShadowModeTests(ModesBase):
    def test_a_save_that_would_be_rejected_still_goes_through_and_the_verdict_is_logged(self):
        with set_mode("shadow"):
            result = self.save(ROUTINE)
        self.assertEqual(result, ("ok text", True, "memory:save", 1))  # the tool's own result, untouched
        self.tool.assert_awaited_once()
        (entry,) = self.entries
        self.assertEqual((entry["mode"], entry["decision"], entry["would_block"], entry["enforced"], entry["blocked"]), ("shadow", "reject", True, False, False))
        self.assertEqual(entry["reasons"], ["low_salience"])
        self.assertEqual(entry["salience"], 0.0)

    def test_a_search_that_would_be_blocked_still_runs(self):
        self.tool.return_value = ("notes", True, "memory:search", 2)
        with set_mode("shadow"):
            result = self.search("hi")
        self.assertEqual(result, ("notes", True, "memory:search", 2))
        self.tool.assert_awaited_once()
        self.assertEqual((self.entries[0]["would_block"], self.entries[0]["blocked"], self.entries[0]["reasons"]), (True, False, ["no_query_words"]))

    def test_nothing_is_held_on_probation_in_shadow(self):
        with set_mode("shadow"):
            self.save(MODERATE)
        self.set_status.assert_not_awaited()
        self.assertEqual(self.entries[0]["decision"], "probation")

    def test_a_good_save_is_logged_as_accepted_with_its_salience(self):
        with set_mode("shadow"):
            self.save(GOOD)
        e = self.entries[0]
        self.assertEqual((e["decision"], e["would_block"], e["band"]), ("accept", False, "active"))
        self.assertGreaterEqual(e["salience"], 0.8)

    def test_the_log_never_holds_the_text_of_the_memory(self):
        with set_mode("shadow"):
            self.save(GOOD)
            self.search("dissolved oxygen below 4.0 feed ration")
        blob = repr(self.entries)
        for secret in (GOOD["title"], GOOD["insight"], GOOD["context"], "dissolved oxygen below 4.0 feed ration"):
            self.assertNotIn(secret, blob)

    def test_a_broken_gate_never_stops_the_tool(self):
        with set_mode("shadow"), mock.patch.object(ctl, "decide_write", side_effect=RuntimeError("boom")), self.assertLogs("app.memory.controller", level="ERROR"):
            result = self.save(GOOD)
        self.assertEqual(result[1], True)
        self.assertEqual(self.entries[0]["reasons"], ["gate_error"])

    def test_with_memory_is_the_learning_loops_result_unchanged(self):
        loop = mock.AsyncMock(return_value=("system + block", 2))
        with set_mode("shadow"), mock.patch.object(strategy_store, "with_memory", loop):
            self.assertEqual(run(ctl.with_memory("system", "cao", "hi")), ("system + block", 2))  # even for a question the gate would block
        loop.assert_awaited_once_with("system", "cao", "hi")
        self.assertEqual((self.entries[0]["would_block"], self.entries[0]["blocked"], self.entries[0]["served"]), (True, False, 2))

    def test_an_allowed_learning_loop_read_is_console_only_and_a_would_block_read_is_persisted(self):
        loop = mock.AsyncMock(return_value=("system + block", 1))
        with set_mode("shadow"), mock.patch.object(strategy_store, "with_memory", loop):
            run(ctl.with_memory("system", "cao", "ammonia is rising in the nursery tanks"))  # allowed: one per answer, no audit row
            run(ctl.with_memory("system", "cao", "hi"))  # would be blocked: that is the information
            run(ctl.with_memory("system", "testbot", "hi"))  # not an executive: never persisted
        self.assertEqual([(e["decision"], e["_persist"]) for e in self.entries], [("allow", False), ("block", True), ("block", False)])

    def test_an_unrecognised_mode_behaves_as_shadow(self):
        with set_mode("enforced"):  # a typo
            self.save(ROUTINE)
        self.tool.assert_awaited_once()
        self.assertEqual(self.entries[0]["mode"], "shadow")


class EnforceModeTests(ModesBase):
    def test_a_routine_save_is_refused_with_a_plain_reason_and_the_tool_never_runs(self):
        with set_mode("enforce"):
            text, ok, target, rows = self.save(ROUTINE)
        self.assertFalse(ok)
        self.assertEqual((target, rows), ("memory:save", None))
        self.assertIn("Memory not saved", text)
        self.assertIn("routine or too vague", text)
        self.tool.assert_not_awaited()
        self.assertEqual((self.entries[0]["enforced"], self.entries[0]["blocked"]), (True, True))

    def test_a_moderate_save_is_saved_then_held_on_probation(self):
        async def saved(role, name, args, out):  # what memory_tools does on a real save: tell the hook
            await memory_tools._hook_saved(role, SAVED)
            return "Saved", True, "memory:save", 1

        self.tool.side_effect = saved
        with set_mode("enforce"):
            self.assertEqual(self.save(MODERATE)[1], True)
        self.set_status.assert_awaited_once()
        call = self.set_status.await_args
        self.assertEqual((call.args[0], call.args[1]), ("mem-abc", "probation"))
        self.assertTrue(self.entries[0]["held_on_probation"])

    def test_a_search_with_nothing_to_search_on_is_not_run(self):
        with set_mode("enforce"):
            text, ok, target, _ = self.search("hi")
        self.assertEqual((ok, target), (False, "memory:search"))
        self.assertIn("too little to search on", text)
        self.tool.assert_not_awaited()

    def test_a_good_save_and_a_good_search_are_untouched(self):
        with set_mode("enforce"):
            self.assertEqual(self.save(GOOD)[1], True)
            self.assertEqual(self.search("ammonia rising in the nursery tanks")[1], True)
        self.assertEqual(self.tool.await_count, 2)
        self.assertFalse(any(e["blocked"] for e in self.entries))

    def test_with_memory_is_skipped_for_an_agent_below_the_tier(self):
        loop = mock.AsyncMock(return_value=("system + block", 2))
        with set_mode("enforce"), mock.patch.object(strategy_store, "with_memory", loop):
            self.assertEqual(run(ctl.with_memory("system", "dr_aqua", "ammonia is rising in the nursery")), ("system", 0))
        loop.assert_not_awaited()


class OffModeTests(ModesBase):
    def test_off_changes_nothing_and_logs_nothing(self):
        with set_mode("off"):
            self.assertEqual(self.save(ROUTINE)[1], True)
            self.assertEqual(self.search("hi")[1], True)
        self.assertEqual(self.entries, [])
        self.assertEqual(self.tool.await_count, 2)


class CallSiteTests(unittest.TestCase):
    """The seven call sites reach the controller, and the controller's functions have the same signatures as the ones they stand in front of."""

    def read(self, *parts):
        return (BACKEND_DIR / "app" / Path(*parts)).read_text(encoding="utf-8")

    def test_the_four_agents_read_their_learning_loop_through_the_controller(self):
        for name in ("cao_agent", "coo_agent", "cmo_agent", "cto_agent"):
            src = self.read("agents", f"{name}.py")
            self.assertIn("memory_controller.with_memory(system, AGENT_ID, query)", src, name)
            self.assertNotIn("strategy_store.with_memory(", src, name)

    def test_the_tool_loops_reach_the_memory_tools_through_the_controller(self):
        self.assertIn("memory_controller.handle(role, name, args, outcome)", self.read("agents", "exec_tools.py"))
        self.assertIn("memory_controller.handle(AGENT_ID, block.name, args, memory_counts)", self.read("agents", "cto_agent.py"))
        for src in (self.read("agents", "exec_tools.py"), self.read("agents", "cto_agent.py")):
            self.assertNotIn("memory_tools.handle(", src)

    def test_an_approval_is_remembered_through_the_controller(self):
        src = self.read("api", "authorization.py")
        self.assertIn("memory_controller.save_approved_strategy(audit_id, actor)", src)
        self.assertNotIn("strategy_store.save_approved_strategy(", src)

    def test_the_signatures_are_unchanged(self):
        import inspect

        for ours, theirs in ((ctl.with_memory, strategy_store.with_memory), (ctl.handle, memory_tools.handle),
                             (ctl.save_approved_strategy, strategy_store.save_approved_strategy)):
            self.assertEqual(str(inspect.signature(ours)), str(inspect.signature(theirs)), ours.__name__)

    def test_the_executive_tool_loop_really_calls_the_controller(self):
        called = mock.AsyncMock(return_value=("a note", True, "memory:search", 1))
        block = SimpleNamespace(type="tool_use", id="tu_1", name="search_memory", input={"query": "ammonia rising nursery"})
        with mock.patch.object(ctl, "handle", called):
            result = run(exec_tools.handle_block("cao", block, exec_tools.ExecOutcome("cao")))
        called.assert_awaited_once()
        self.assertEqual(called.await_args.args[:3], ("cao", "search_memory", {"query": "ammonia rising nursery"}))
        self.assertEqual((result["content"], result["is_error"]), ("a note", False))

    def test_the_controller_never_deletes_a_memory(self):
        src = (BACKEND_DIR / "app" / "memory" / "controller.py").read_text(encoding="utf-8")
        self.assertNotIn("DELETE FROM", src.upper())
        self.assertNotIn("DROP ", src.upper())

    def test_the_ceo_directive_in_the_prompts_is_untouched(self):
        from app.prompts import exec_tools_prompt as prompts

        self.assertTrue(prompts.MEMORY_PROMPT.startswith("CONTINUOUS LEARNING: When a new operational rule, lesson learned, or critical insight is established"))
        self.assertIn("you MUST use the save_memory tool to record it for future reference", prompts.MEMORY_PROMPT)


# ================================================================================================ 3. THE KILL SWITCH (real kill_switch.py on FakePg)
class KillSwitchIntegrationTests(GovernanceTestCase):
    """A switched-off agent has NO memory, read or write, in every controller mode. Only the memory tools' own search and save are stubbed, to prove they are never reached."""

    def setUp(self):
        super().setUp()
        self.entries = []

        async def capture(role, store, target_id, entry, persist=True):
            self.entries.append(dict(entry, _role=role, _persist=persist))

        self.save = mock.AsyncMock(return_value=SAVED)
        self.search = mock.AsyncMock(return_value=SimpleNamespace(ok=True, hits=[], message="", step="", reason=""))
        self.loop = mock.AsyncMock(return_value=("system + block", 3))
        for patcher in (mock.patch.object(ctl, "_log", capture), mock.patch.object(memory_tools, "save", self.save), mock.patch.object(memory_tools, "search", self.search),
                        mock.patch.object(strategy_store, "with_memory", self.loop), mock.patch.object(memory_tools, "_log_sync", lambda *a: None)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def tool(self, role, name, **args):
        return run(ctl.handle(role, name, args, outcome()))

    def test_a_killed_agent_cannot_save_or_search_in_any_mode(self):
        self.kill("cao")
        for mode in ("shadow", "enforce", "off"):
            with set_mode(mode):
                saved = self.tool("cao", "save_memory", **GOOD)
                found = self.tool("cao", "search_memory", query="ammonia is rising in the nursery tanks")
            for text, ok, _, rows in (saved, found):
                self.assertEqual((text, ok, rows), (memory_tools.SWITCHED_OFF, False, None), mode)
        self.save.assert_not_awaited()
        self.search.assert_not_awaited()

    def test_a_killed_agent_gets_no_past_strategies_in_its_prompt_in_any_mode(self):
        self.kill("coo")
        for mode in ("shadow", "enforce", "off"):
            with set_mode(mode):
                self.assertEqual(run(ctl.with_memory("system", "coo", "ammonia is rising in the nursery")), ("system", 0), mode)
        self.loop.assert_not_awaited()

    def test_the_kill_switch_is_not_shadowed_it_is_logged_as_enforced_even_in_shadow(self):
        self.kill("cto")
        with set_mode("shadow"):
            self.tool("cto", "save_memory", **GOOD)
        (entry,) = self.entries
        self.assertEqual((entry["reasons"], entry["blocked"], entry["enforced"], entry["mode"]), (["kill_switch"], True, True, "shadow"))

    def test_memory_tools_handle_refuses_a_killed_agent_even_when_called_without_the_controller(self):
        self.kill("cmo")
        text, ok, target, _ = run(memory_tools.handle("cmo", "save_memory", dict(GOOD), outcome()))
        self.assertEqual((text, ok, target), (memory_tools.SWITCHED_OFF, False, "memory:save"))
        self.save.assert_not_awaited()

    def test_only_the_killed_agent_is_affected(self):
        self.kill("cao")
        with set_mode("shadow"):
            self.assertEqual(self.tool("coo", "save_memory", **GOOD)[1], True)
            self.assertEqual(run(ctl.with_memory("system", "cmo", "ammonia is rising in the nursery")), ("system + block", 3))

    def test_a_restored_agent_has_its_memory_back(self):
        self.kill("cao")
        run(kill_switch.restore_agent("cao", "admin_2"))
        with set_mode("enforce"):
            self.assertEqual(self.tool("cao", "save_memory", **GOOD)[1], True)

    def test_the_cto_path_is_covered_the_same_way(self):
        self.kill("cto")
        for mode in ("shadow", "enforce", "off"):
            with set_mode(mode):
                self.assertEqual(self.tool("cto", "search_memory", query="why does the kill switch reset the epoch")[0], memory_tools.SWITCHED_OFF, mode)
        self.search.assert_not_awaited()

    def test_an_unreadable_kill_state_fails_closed(self):
        self.pg.fail_kill_read = RuntimeError("connection reset")
        for mode in ("shadow", "enforce", "off"):
            with set_mode(mode), self.assertLogs("app.agents.memory_tools", level="ERROR"), self.assertLogs("app.governance.kill_switch", level="ERROR"):
                text, ok, _, _ = self.tool("cao", "save_memory", **GOOD)
            self.assertEqual((text, ok), (memory_tools.KILL_UNREADABLE, False), mode)
        self.save.assert_not_awaited()

    def test_a_slow_kill_state_read_also_fails_closed(self):
        async def never(ids):
            await asyncio.sleep(5)

        with set_mode("shadow"), mock.patch.object(kill_switch, "killed_agents", never), mock.patch.object(memory_tools, "KILL_TIMEOUT_SECONDS", 0.05), \
                self.assertLogs("app.agents.memory_tools", level="ERROR"):
            self.assertEqual(self.tool("cao", "save_memory", **GOOD)[0], memory_tools.KILL_UNREADABLE)

    def test_before_the_kill_migration_nobody_can_be_killed_so_memory_works(self):
        self.pg.fail_kill_read = RuntimeError({"C": "42703", "M": 'column "killedAt" does not exist'})
        with set_mode("shadow"), self.assertLogs("app.governance.kill_switch", level="WARNING"):
            self.assertEqual(self.tool("cao", "save_memory", **GOOD)[1], True)

    def test_an_approval_is_a_human_decision_and_is_remembered_even_for_a_killed_agent(self):
        self.kill("cao")
        stored = mock.AsyncMock(return_value="saved")
        with set_mode("enforce"), mock.patch.object(strategy_store, "save_approved_strategy", stored), mock.patch.object(ctl, "_audit_role", mock.AsyncMock(return_value="cao")):
            self.assertEqual(run(ctl.save_approved_strategy(7, "joe")), "saved")
        stored.assert_awaited_once_with(7, "joe")
        self.assertEqual((self.entries[-1]["decision"], self.entries[-1]["reasons"]), ("accept", ["human_approved"]))


class OutOfScopeRolesTests(unittest.TestCase):
    def test_a_role_that_is_not_an_executive_is_handed_to_memory_tools_unchanged(self):
        with set_mode("enforce"), mock.patch.object(memory_tools, "handle", mock.AsyncMock(return_value=("ERROR", False, "", None))) as tool:
            self.assertEqual(run(ctl.handle("intern", "save_memory", dict(GOOD), outcome())), ("ERROR", False, "", None))
        tool.assert_awaited_once()


# ================================================================================================ 4. THE REAL LOCAL DATABASE
NEEDS_DB = "needs the LOCAL prisma dev database with the add_executive_memory_status migration (never Neon)."


class WithDb(unittest.TestCase):
    """The fakes for OpenAI and Pinecone (the REAL embedding and vector_db code runs over them), the REAL local Postgres, and every row made here is removed before and after."""

    @classmethod
    def setUpClass(cls):
        if not DB_READY:
            raise unittest.SkipTest(NEEDS_DB)
        try:
            _sql('SELECT "status" FROM "ExecutiveMemory" LIMIT 1')
        except Exception:
            raise unittest.SkipTest(NEEDS_DB)

    def setUp(self):
        self.index, self.openai = FakeIndex(), FakeOpenAI()
        for patcher in fake_world(self.index, self.openai):
            patcher.start()
            self.addCleanup(patcher.stop)
        for reset in (memory_tools._reset_log_breaker, ctl._reset_log_breaker):
            reset()
            self.addCleanup(reset)
        self.first_log_id = _sql('SELECT COALESCE(MAX("id"),0) AS m FROM "AdminAuditLog"')[0]["m"]
        self._clean()
        self.addCleanup(self._clean)
        self.addCleanup(setattr, ctl, "_log_skip_until", 0.0)
        patcher = mock.patch("builtins.print")
        patcher.start()
        self.addCleanup(patcher.stop)

    def _clean(self):
        _sql('DELETE FROM "ExecutiveMemory" WHERE "title" LIKE %s', (f"{TAG}%",))
        _sql('DELETE FROM "AdminAuditLog" WHERE "id" > %s AND "action" IN (%s,%s,%s) AND "actorId" IN (%s,%s,%s,%s,%s)', (
            self.first_log_id, "executive_memory", "memory_decision", "memory_status_change", "ai_cao", "ai_coo", "ai_cto", "ai_cmo", "memtest_admin"))

    @staticmethod
    def rows():
        return _sql('SELECT * FROM "ExecutiveMemory" WHERE "title" LIKE %s ORDER BY "createdAt"', (f"{TAG}%",))

    def decisions(self):
        return _sql('SELECT "actorId","targetType","targetId","details" FROM "AdminAuditLog" WHERE "id" > %s AND "action" = %s ORDER BY "id"', (self.first_log_id, "memory_decision"))

    def tool(self, role, name, **args):
        return run(ctl.handle(role, name, args, outcome()))

    @staticmethod
    def note(n, **kw):
        return {"title": f"{TAG} DO below {n}.0 means no feed increase", "insight": GOOD["insight"].replace("4.0", f"{n}.0"), "context": GOOD["context"], **kw}


class StatusColumnTests(WithDb):
    def test_a_new_row_is_active_by_default(self):
        self.tool("cao", "save_memory", **self.note(4))
        (row,) = self.rows()
        self.assertEqual(row["status"], "active")

    def test_the_existing_save_path_still_names_no_status_column(self):
        import inspect

        self.assertNotIn("status", inspect.getsource(memory_tools._claim_sync))


class SoftDeleteTests(WithDb):
    def memory(self):
        self.tool("cao", "save_memory", **self.note(4))
        return self.rows()[0]

    def test_archive_sets_the_status_and_keeps_the_row(self):
        row = self.memory()
        out = run(ctl.archive(row["id"], "memtest_admin", "superseded by a newer rule"))
        self.assertEqual((out["ok"], out["changed"], out["previous"]), (True, True, "active"))
        (after,) = self.rows()
        self.assertEqual((after["status"], after["id"], after["insight"]), ("archived", row["id"], row["insight"]))  # kept, untouched except for the status

    def test_the_change_is_on_the_audit_record_with_who_and_why(self):
        row = self.memory()
        run(ctl.archive(row["id"], "memtest_admin", "superseded"))
        (log,) = _sql('SELECT "actorId","targetId","details" FROM "AdminAuditLog" WHERE "id" > %s AND "action" = %s', (self.first_log_id, "memory_status_change"))
        self.assertEqual((log["actorId"], log["targetId"]), ("memtest_admin", row["vectorId"][:60]))
        self.assertEqual((log["details"]["from"], log["details"]["to"], log["details"]["reason"]), ("active", "archived", "superseded"))

    def test_archiving_twice_changes_nothing_and_logs_once(self):
        row = self.memory()
        run(ctl.archive(row["id"], "memtest_admin"))
        self.assertFalse(run(ctl.archive(row["id"], "memtest_admin"))["changed"])
        self.assertEqual(len(_sql('SELECT 1 FROM "AdminAuditLog" WHERE "id" > %s AND "action" = %s', (self.first_log_id, "memory_status_change"))), 1)

    def test_promote_brings_a_memory_back(self):
        row = self.memory()
        run(ctl.archive(row["id"], "memtest_admin"))
        self.assertTrue(run(ctl.promote(row["id"], "memtest_admin", "reviewed"))["changed"])
        self.assertEqual(self.rows()[0]["status"], "active")

    def test_it_refuses_a_bad_status_a_missing_actor_and_an_unknown_memory(self):
        row = self.memory()
        self.assertEqual(run(ctl.set_status(row["id"], "deleted", "memtest_admin"))["reason"], "bad_status")
        for who in ("", "  ", None):
            self.assertEqual(run(ctl.set_status(row["id"], "archived", who))["reason"], "actor_required")
        self.assertEqual(run(ctl.archive("no-such-id", "memtest_admin"))["reason"], "not_found")
        self.assertEqual(self.rows()[0]["status"], "active")

    def test_a_memory_can_be_found_and_changed_by_its_vector_id(self):
        row = self.memory()
        self.assertTrue(run(ctl.archive(row["vectorId"], "memtest_admin", by_vector_id=True))["changed"])

    def test_nothing_in_the_controller_removes_a_row(self):
        row = self.memory()
        run(ctl.archive(row["id"], "memtest_admin"))
        self.assertEqual(len(self.rows()), 1)


class ProbationAndReadGateOnTheRealDbTests(WithDb):
    def search(self, query="oxygen below feed increase rule", mode="enforce"):
        with set_mode(mode):
            return self.tool("cao", "search_memory", query=query)

    def save_as(self, mode, note, role="cao"):
        with set_mode(mode):
            return self.tool(role, "save_memory", **note)

    def test_in_enforce_a_moderate_note_is_saved_on_probation_and_not_served(self):
        self.assertTrue(self.save_as("enforce", MODERATE)[1])
        (row,) = self.rows()
        self.assertEqual(row["status"], "probation")
        self.assertIn("No notes", self.search("belts weekly check")[0])  # held back from readers

    def test_in_shadow_the_same_note_stays_active_and_is_served(self):
        self.save_as("shadow", MODERATE)
        self.assertEqual(self.rows()[0]["status"], "active")
        self.assertIn("1 note(s)", self.search("belts weekly check", mode="shadow")[0])

    def test_an_archived_memory_is_served_in_shadow_and_hidden_in_enforce(self):
        self.save_as("shadow", self.note(4))
        run(ctl.archive(self.rows()[0]["id"], "memtest_admin"))
        self.assertIn("1 note(s)", self.search(mode="shadow")[0])  # shadow changes nothing
        self.assertIn("No notes", self.search(mode="enforce")[0])
        self.assertEqual(len(self.rows()), 1)  # ...and the row is still there

    def test_a_promoted_memory_is_served_again(self):
        self.save_as("enforce", MODERATE)
        run(ctl.promote(self.rows()[0]["id"], "memtest_admin", "reviewed"))
        self.assertIn("1 note(s)", self.search("belts weekly check")[0])

    def test_an_orphaned_vector_is_not_served_in_enforce_and_is_only_counted_in_shadow(self):
        self.save_as("shadow", self.note(4))
        _sql('DELETE FROM "ExecutiveMemory" WHERE "title" LIKE %s', (f"{TAG}%",))  # the row is gone, the vector stays: the orphan we hit before
        self.assertIn("1 note(s)", self.search(mode="shadow")[0])
        self.assertIn("No notes", self.search(mode="enforce")[0])
        decision = self.decisions()[-1]["details"]
        self.assertEqual((decision["mode"], decision["hit_drops"]), ("enforce", [["orphan_vector"]]))

    def test_a_near_duplicate_is_refused_in_enforce_and_only_logged_in_shadow(self):
        self.save_as("shadow", self.note(4))
        again = self.note(4, title=self.note(4)["title"] + " now")
        self.assertTrue(self.save_as("shadow", again)[1])
        self.assertEqual(len(self.rows()), 2)
        text, ok, _, _ = self.save_as("enforce", dict(again, title=again["title"] + " again"))
        self.assertFalse(ok)
        self.assertIn("near-identical", text)
        self.assertEqual(len(self.rows()), 2)

    def test_if_the_status_lookup_fails_the_notes_are_still_served(self):
        with mock.patch.object(ctl, "_statuses_sync", side_effect=RuntimeError({"C": "XX000", "M": "boom"})), self.assertLogs("app.memory.controller", level="WARNING"):
            self.save_as("shadow", self.note(4))
            self.assertIn("1 note(s)", self.search(mode="shadow")[0])


class DecisionLogOnTheRealDbTests(WithDb):
    def test_a_decision_is_one_audit_row_with_the_verdict_and_never_the_text(self):
        with set_mode("shadow"):
            self.tool("cao", "save_memory", **self.note(4))
            self.tool("cao", "save_memory", title=f"{TAG} typo", insight="Fixed a typo in a comment.", context="")
        rows = self.decisions()
        self.assertEqual(len(rows), 2)
        good, routine = rows[0]["details"], rows[1]["details"]
        self.assertEqual((good["decision"], routine["decision"], routine["would_block"], routine["enforced"]), ("accept", "reject", True, False))
        self.assertEqual((rows[0]["actorId"], rows[0]["targetType"]), ("ai_cao", "ExecutiveMemory"))
        everything = repr(rows)
        for text in (GOOD["context"], "Fixed a typo in a comment", "do not increase the feed ration"):
            self.assertNotIn(text, everything)
        self.assertEqual(len(self.rows()), 2)  # shadow: both were saved

    def test_a_search_decision_records_the_scores_and_what_enforcement_would_drop(self):
        with set_mode("shadow"):
            self.tool("cao", "save_memory", **self.note(4))
            run(ctl.archive(self.rows()[0]["id"], "memtest_admin"))
            self.tool("cao", "search_memory", query="oxygen below feed increase rule")
        search = [r["details"] for r in self.decisions() if r["details"]["op"] == "read"][-1]
        self.assertEqual((search["hits"], search["would_drop"], search["dropped"], search["hit_drops"]), (1, 1, 0, [["archived"]]))
        self.assertEqual(len(search["scores"]), 1)

    def test_an_approval_is_logged_with_its_role(self):
        audit_id = _sql('INSERT INTO "AgentAuditLog" ("agentId","userId","query","response","constitutionalScore","sourcesCited","reasoningChain","humanAction") '
                        "VALUES ('cao',%s,'q','r',90,CAST('{}' AS text[]),CAST('{}' AS text[]),CAST('Pending' AS \"HumanAction\")) RETURNING \"id\"", (TAG,))[0]["id"]
        try:
            with set_mode("shadow"):
                run(ctl.save_approved_strategy(audit_id, "memtest_admin"))  # still Pending, so the learning loop saves nothing: only the decision is logged
            (row,) = [r for r in self.decisions() if r["details"]["op"] == "write" and r["details"]["store"] == "approved_strategies"]
            self.assertEqual((row["actorId"], row["targetId"], row["details"]["reasons"]), ("ai_cao", str(audit_id), ["human_approved"]))
        finally:
            _sql('DELETE FROM "AdminAuditLog" WHERE "targetId" = %s AND "action" = %s', (str(audit_id), "memory_decision"))
            _sql('DELETE FROM "AgentAuditLog" WHERE "id" = %s', (audit_id,))

    def test_a_dead_log_never_blocks_a_memory_tool_and_opens_the_breaker(self):
        with set_mode("shadow"), mock.patch.object(ctl, "_log_sync", side_effect=RuntimeError("db down")), self.assertLogs("app.memory.controller", level="ERROR"):
            self.assertTrue(self.tool("cao", "save_memory", **self.note(4))[1])
            self.assertTrue(self.tool("cao", "save_memory", **self.note(5))[1])  # the breaker is open: no second failed write
        self.assertEqual(len(self.rows()), 2)
        self.assertGreater(ctl._log_skip_until, 0.0)


# ================================================================================================ 5. THE ORCHESTRATION MEMORY CONTROLLER (app/orchestration/memory_controller.py)
# Everything above tests app/memory/controller.py, the gate on the executives' own save_memory/search_memory calls. Everything BELOW tests the Chief of Staff's layer on top of it
# (write-gating by query type, consolidation into distilled rules, prediction resolution, epistemic weights) and its integration with the Phase 4 learning cycle and the Chief of
# Staff. No database, no network, no model: episodes, outcomes and the archiver are injected, and the params file is a temp file.
import json  # noqa: E402
import re  # noqa: E402
import tempfile  # noqa: E402
from datetime import datetime, timedelta  # noqa: E402

from app.orchestration import chief_of_staff as cos  # noqa: E402
from app.orchestration import memory_controller as mc  # noqa: E402
from app.orchestration import optimization_engine as oe  # noqa: E402
from tests.test_optimization_engine import row, runs  # noqa: E402,F401  (synthetic audit rows in the shape the CTO pilot writes)

T0 = datetime(2026, 12, 8, 12, 0, 0)
LESSON = {"title": "Pond 3 ammonia", "insight": "Pond 3 ammonia spikes follow evening feeds; an aeration fix resolved it twice because DO fell below 4 mg/L.", "context": "Seen on two incidents."}


def mem_mode(value="on", archive=None):
    env = {mc.MODE_ENV: value}
    if archive is not None:
        env[mc.ARCHIVE_ENV] = archive
    return mock.patch.dict(os.environ, env)


class FakePredictionStore:
    """
    An in-memory stand-in for app.governance.prediction_store (the real Postgres table), with the SAME functions MemoryController calls on
    ``self.predictions``. Lets every prediction test run with NO database, exactly as it did before predictions moved out of the JSON file
    (Dec 11, 2026). ``rows`` is {id: Prediction}, directly inspectable by a test the way the old JSON file's "predictions" section was.
    """

    def __init__(self):
        self.rows: dict[str, object] = {}

    def record_prediction(self, prediction):
        self.rows[prediction.id] = prediction
        return prediction.id

    def get_prediction(self, prediction_id):
        return self.rows.get(prediction_id)

    def get_open_predictions(self, agent_role=None):
        return [r for r in self.rows.values() if r.status == "open" and (agent_role is None or r.agent_role == agent_role)]

    def count_open_predictions(self):
        return sum(1 for r in self.rows.values() if r.status == "open")

    def get_predictions_due(self, before, statuses):
        return sorted((r for r in self.rows.values() if r.target_date <= before and r.status in statuses), key=lambda r: (r.target_date, r.id))

    def resolve_prediction(self, prediction_id, actual_value, status, context=None, now=None):
        row = self.rows.get(prediction_id)
        if row is None or row.status != "open":
            return False
        import dataclasses

        self.rows[prediction_id] = dataclasses.replace(row, status=status, actual_value=actual_value, context=context if context is not None else row.context)
        return True

    def update_context(self, prediction_id, context, confidence=None):
        row = self.rows.get(prediction_id)
        if row is None:
            return False
        import dataclasses

        self.rows[prediction_id] = dataclasses.replace(row, context=context, confidence=confidence if confidence is not None else row.confidence)
        return True

    def expire_prediction(self, prediction_id, context):
        row = self.rows.get(prediction_id)
        if row is None or row.status != "open":
            return False
        import dataclasses

        self.rows[prediction_id] = dataclasses.replace(row, status="expired", context=context)
        return True

    def get_prediction_stats(self):
        by_status, by_agent = {}, {}
        for row in self.rows.values():
            by_status[row.status] = by_status.get(row.status, 0) + 1
            by_agent[row.agent_role] = by_agent.get(row.agent_role, 0) + 1
        correct, incorrect = by_status.get("resolved_correct", 0), by_status.get("resolved_incorrect", 0)
        resolved = correct + incorrect
        return {"total": len(self.rows), "open": by_status.get("open", 0), "resolved_correct": correct, "resolved_incorrect": incorrect,
                "expired": by_status.get("expired", 0), "accuracy_rate": round(correct / resolved, 4) if resolved else None, "by_agent": by_agent}


class McHarness:
    """A MemoryController over a temp params file, with injected episodes, outcomes, archiver and prediction store, and an audit list."""

    def __init__(self, episodes=None, outcomes=None, archive_ok=True):
        self._folder = tempfile.TemporaryDirectory()
        self.store = oe.ParamStore(Path(self._folder.name) / "params.json")
        self.predictions = FakePredictionStore()
        self.audit, self.archived, self.episodes, self.outcomes, self.archive_ok = [], [], episodes or [], outcomes or {}, archive_ok
        self.controller = mc.MemoryController(store=self.store, episodes=lambda owner: self.episodes if owner == mc.POOL_USER_ID else [],
                                              outcome=lambda p: self.outcomes.get(p["id"]), archiver=self._archive, audit=self.audit.append,
                                              predictions=self.predictions, stale_episodes=lambda owner, now: [])  # no database, so no stale episodes unless a test says so

    def _archive(self, vector_id, actor, reason):
        self.archived.append((vector_id, actor, reason))
        return self.archive_ok

    def decisions(self):
        return [e["decision"] for e in self.audit]

    def close(self):
        self._folder.cleanup()


def episode(n, role="CAO", insight=None, title=None):
    return {"vectorId": f"mem-{n:032x}", "role": role, "title": title or "Pond 3 ammonia spike after evening feed", "context": "",
            "insight": insight or "Pond 3 ammonia spikes after the evening feed and an aeration fix resolved it", "createdAt": T0 - timedelta(days=30 - n)}


class WriteGateTests(unittest.TestCase):
    def test_routine_code_and_chitchat_never_reach_episodic_memory(self):
        for query_type in ("routine_code", "chitchat"):
            for agent in ("cto", "cao", "coo", "cmo", "cso"):
                self.assertFalse(mc.should_save_memory(query_type, agent, LESSON), (query_type, agent))
                self.assertFalse(mc.should_save_memory(query_type, agent), (query_type, agent))  # plan time too: no content is needed to know

    def test_factual_and_analytical_requests_do_not_write_either(self):
        for query_type in ("factual", "analytical"):
            self.assertFalse(mc.should_save_memory(query_type, "cao", LESSON), query_type)

    def test_a_strategic_request_may_write_a_real_lesson(self):
        self.assertTrue(mc.should_save_memory("strategic", "cao", LESSON))
        self.assertTrue(mc.should_save_memory("strategic", "coo"))  # plan time: no content yet
        self.assertTrue(mc.should_save_memory("strategic", "cao", {"title": "t", "insight": "Never feed shrimp after dark in summer because DO falls below 4 mg/L overnight."}))

    def test_a_strategic_request_still_cannot_save_routine_content(self):
        for content in ({"title": "Fixed a typo", "insight": "Fixed a typo in a comment.", "context": ""}, {"title": "", "insight": "   "}, {"title": "x", "insight": ""}, "", 7, [], {}):
            self.assertFalse(mc.should_save_memory("strategic", "cao", content), repr(content))

    def test_an_unknown_query_type_or_agent_fails_closed(self):
        for query_type in ("complex_code", "", None, 7, "STRATEGIC"):
            self.assertFalse(mc.should_save_memory(query_type, "cao", LESSON), repr(query_type))
        for agent in ("ceo", "", None, 5):
            self.assertFalse(mc.should_save_memory("strategic", agent, LESSON), repr(agent))

    def test_the_gate_never_raises_and_a_gate_fault_does_not_lose_a_strategic_lesson(self):
        with mock.patch.object(mc.ctl, "salience", side_effect=RuntimeError("boom")), self.assertLogs("app.orchestration.memory_controller", level="ERROR"):
            self.assertTrue(mc.should_save_memory("strategic", "cao", LESSON))  # fails OPEN, as the executives' own gate does
            self.assertFalse(mc.should_save_memory("routine_code", "cao", LESSON))  # but never opens for a routine request

    def test_a_blocked_write_logs_the_exact_line_the_brief_asks_for(self):
        h = McHarness()
        self.addCleanup(h.close)
        with self.assertLogs("app.orchestration.memory_controller", level="INFO") as logs:
            self.assertFalse(h.controller.should_save_memory("routine_code", "cto", LESSON))
        self.assertIn("Memory write gated by controller for query type: routine_code", "\n".join(logs.output))
        self.assertEqual(mc.GATE_LOG_MESSAGE.format(query_type="chitchat"), "Memory write gated by controller for query type: chitchat")

    def test_an_allowed_write_logs_nothing(self):
        h = McHarness()
        self.addCleanup(h.close)
        with self.assertNoLogs("app.orchestration.memory_controller", level="INFO"):
            self.assertTrue(h.controller.should_save_memory("strategic", "cao", LESSON))

    def test_the_gates_query_types_are_the_chief_of_staffs(self):
        self.assertEqual(mc.QUERY_TYPES, cos.QUERY_TYPES)
        self.assertEqual(mc.WRITE_ALLOWED_TYPES, {"strategic"})


class SourceWeightMathTests(unittest.TestCase):
    def test_accuracy_of_a_boolean_a_number_and_a_label(self):
        self.assertEqual((mc.score_prediction(True, True), mc.score_prediction(True, False)), (1.0, 0.0))
        self.assertEqual(mc.score_prediction(2.0, 2.0, 1.0), 1.0)
        self.assertEqual(mc.score_prediction(2.0, 2.5, 1.0), 0.5)  # half the tolerance off
        self.assertEqual(mc.score_prediction(2.0, 5.0, 1.0), 0.0)  # beyond the tolerance
        self.assertEqual((mc.score_prediction("Rise ", "rise"), mc.score_prediction("rise", "fall")), (1.0, 0.0))

    def test_an_outcome_that_cannot_be_compared_is_none_never_a_guess(self):
        for args in ((2.0, 2.0, None), (2.0, 2.0, 0), (2.0, 2.0, -1), (True, 1), (1, True), ("a", 1), (None, 1, 1), (2.0, "x", 1), (float("nan"), 1.0, 1), ("", "")):
            self.assertIsNone(mc.score_prediction(*args), args)

    def test_a_confident_miss_costs_more_than_a_hedged_one_and_the_step_is_bounded(self):
        confident, hedged = mc.adjusted_factor(1.0, 0.0, 90), mc.adjusted_factor(1.0, 0.0, 55)
        self.assertLess(confident, hedged)
        self.assertGreaterEqual(confident, 1.0 - mc.MISS_STEP)
        self.assertEqual(mc.adjusted_factor(1.0, 0.0, 100), round(1.0 - mc.MISS_STEP, 4))

    def test_a_hit_only_restores_a_discount_and_the_factor_stays_in_bounds(self):
        self.assertEqual(mc.adjusted_factor(1.0, 1.0, 90), 1.0)  # never above 1.0
        self.assertGreater(mc.adjusted_factor(0.8, 1.0, 90), 0.8)
        value = 1.0
        for _ in range(50):
            value = mc.adjusted_factor(value, 0.0, 100)
        self.assertEqual(value, mc.FACTOR_MIN)
        self.assertEqual(mc.adjusted_factor("junk", 0.0, None), mc.adjusted_factor(1.0, 0.0, None))

    def test_the_two_signals_combine_without_undoing_each_other(self):
        entry = mc.apply_component(None, reception=0.9)
        self.assertEqual((entry["reception_factor"], entry["prediction_factor"], entry["factor"]), (0.9, 1.0, 0.9))
        entry = mc.apply_component(entry, prediction=0.8)
        self.assertEqual((entry["reception_factor"], entry["prediction_factor"], entry["factor"]), (0.9, 0.8, 0.72))
        self.assertEqual(mc.apply_component(entry, reception=0.95)["prediction_factor"], 0.8)  # the reception update kept the prediction signal
        self.assertEqual(mc.apply_component({"factor": 0.85})["reception_factor"], 0.85)  # an entry from before the split counts as reception
        self.assertEqual(mc.apply_component({"reception_factor": 0.1, "prediction_factor": 0.1})["factor"], mc.FACTOR_MIN)

    def test_the_constants_agree_with_the_phase_4_engine(self):
        self.assertEqual((mc.FACTOR_MIN, mc.FACTOR_MAX, mc.FACTOR_STEP), (oe.SOURCE_FACTOR_MIN, oe.SOURCE_FACTOR_MAX, oe.MAX_SOURCE_STEP))


class PredictionTests(unittest.TestCase):
    def setUp(self):
        self.h = McHarness()
        self.addCleanup(self.h.close)
        self.c = self.h.controller
        self.due = T0 + timedelta(days=14)

    def record(self, **over):
        args = dict(user_id="u1", claim="Ammonia in pond 3 will stay under 1 mg/L", predicted=0.8, resolution_date=self.due, source_id="Blog X", tier="enterprise",
                    tolerance=0.5, metric={"kind": "water_quality", "parameter": "ammonia", "site": "pond 3"}, confidence_pct=90, agent_id="cao", now=T0)
        args.update(over)
        with mem_mode():
            return self.c.record_prediction(**args)

    def test_a_prediction_is_stored_with_a_resolution_date_and_a_measurable_outcome(self):
        pid = self.record()
        saved = self.h.predictions.rows[pid].context
        self.assertEqual((saved["status"], saved["predicted"], saved["tolerance"], saved["resolution_date"][:10], saved["source_id"]), ("open", 0.8, 0.5, "2026-12-22", "Blog X"))
        self.assertEqual(saved["metric"], {"kind": "water_quality", "parameter": "ammonia", "site": "pond 3"})
        self.assertIn("prediction_recorded", self.h.decisions())

    def test_a_prediction_that_cannot_be_measured_or_resolved_in_time_is_refused(self):
        for over in ({"tolerance": None}, {"tolerance": 0}, {"resolution_date": T0 - timedelta(days=1)}, {"resolution_date": T0}, {"resolution_date": "not a date"},
                     {"resolution_date": T0 + timedelta(days=mc.MAX_RESOLUTION_DAYS + 1)}, {"claim": " "}, {"source_id": None}, {"user_id": ""}, {"predicted": None},
                     {"predicted": " "}, {"metric": {"kind": "water_quality"}}):
            with self.assertRaises(mc.MemoryControlError, msg=str(over)):
                self.record(**over)

    def test_the_horizon_is_730_days_for_every_tier_but_3650_for_consultation_and_internal(self):  # Tier 4: 5 to 10 year forecasting (Doctrine 11.2)
        self.assertEqual((mc.MAX_RESOLUTION_DAYS, mc.MAX_RESOLUTION_DAYS_LONG), (730, 3650))
        for tier in ("consultation", "internal", " Consultation "):
            self.assertEqual(mc.max_resolution_days(tier), 3650, tier)
        for tier in ("enterprise", "pro", "free", "platinum", "", None, 5):
            self.assertEqual(mc.max_resolution_days(tier), 730, repr(tier))  # an unknown tier or none is the short horizon: it fails closed

    def test_a_consultation_prediction_can_be_recorded_with_a_3650_day_resolution_date(self):
        due = T0 + timedelta(days=3650)
        pid = self.record(tier="consultation", resolution_date=due)
        saved = self.h.predictions.rows[pid].context
        self.assertEqual((saved["status"], saved["tier"], saved["resolution_date"][:10]), ("open", "consultation", due.date().isoformat()))
        self.record(tier="consultation", resolution_date=T0 + timedelta(days=5 * 365))  # the five-year case the example query asks for

    def test_a_consultation_prediction_beyond_ten_years_is_refused(self):
        with self.assertRaises(mc.MemoryControlError) as caught:
            self.record(tier="consultation", resolution_date=T0 + timedelta(days=3651))
        self.assertIn("3650 days", str(caught.exception))

    def test_enterprise_keeps_the_730_day_limit_and_is_refused_a_five_year_date(self):
        self.record(tier="enterprise", resolution_date=T0 + timedelta(days=730))
        for days in (731, 5 * 365, 3650):
            with self.assertRaises(mc.MemoryControlError, msg=str(days)) as caught:
                self.record(tier="enterprise", resolution_date=T0 + timedelta(days=days))
            self.assertIn("730 days", str(caught.exception))

    def test_the_internal_console_may_forecast_as_far_as_consultation(self):
        self.record(tier="internal", resolution_date=T0 + timedelta(days=3650))

    def test_only_enterprise_consultation_and_the_internal_console_may_store_predictions(self):
        for tier in ("free", "pro", "platinum", None):
            with self.assertRaises(mc.MemoryControlError, msg=str(tier)):
                self.record(tier=tier)
        self.assertTrue(self.record(tier="consultation").startswith("pred-"))
        self.assertTrue(self.record(tier="internal", claim="Another pond will stay clean").startswith("pred-"))

    def test_the_queue_of_open_predictions_is_bounded(self):
        with mock.patch.object(mc, "MAX_OPEN_PREDICTIONS", 2):
            self.record()
            self.record()
            with self.assertRaises(mc.MemoryControlError):
                self.record()

    def test_resolving_returns_an_accuracy_score_after_the_date_and_stores_it(self):
        pid = self.record()
        with mem_mode():
            score = self.c.resolve_prediction(pid, 0.9, now=self.due + timedelta(days=1))  # off by 0.1 of a 0.5 tolerance
        self.assertEqual(score, 0.8)
        saved = self.c.get_prediction(pid)
        self.assertEqual((saved["status"], saved["accuracy"], saved["actual"], saved["weight_applied"]), ("resolved", 0.8, 0.9, False))

    def test_nothing_is_resolved_before_its_resolution_date(self):
        pid = self.record()
        with mem_mode(), self.assertRaises(mc.PredictionNotDue):
            self.c.resolve_prediction(pid, 0.9, now=self.due - timedelta(seconds=1))
        self.assertEqual(self.c.get_prediction(pid)["status"], "open")
        with mem_mode():
            self.assertEqual(self.c.resolve_prediction(pid, 0.8, now=self.due), 1.0)  # on the date itself it is due

    def test_a_prediction_resolves_once_and_an_unknown_id_is_an_error(self):
        pid = self.record()
        with mem_mode():
            first = self.c.resolve_prediction(pid, 0.8, now=self.due)
            again = self.c.resolve_prediction(pid, 99.0, now=self.due + timedelta(days=3))  # a later, different outcome changes nothing
            self.assertEqual((first, again), (1.0, 1.0))
            for bad in ("pred-nope", None, 5):
                with self.assertRaises(mc.UnknownPrediction):
                    self.c.resolve_prediction(bad, 1.0, now=self.due)

    def test_an_outcome_of_the_wrong_kind_leaves_the_prediction_open(self):
        pid = self.record()
        with mem_mode(), self.assertRaises(mc.MemoryControlError):
            self.c.resolve_prediction(pid, "high", now=self.due)
        self.assertEqual(self.c.get_prediction(pid)["status"], "open")

    def test_shadow_computes_but_stores_nothing_and_off_refuses(self):
        pid = self.record()
        with mem_mode("shadow"):
            self.assertEqual(self.c.resolve_prediction(pid, 0.8, now=self.due), 1.0)
            self.assertTrue(self.c.record_prediction("u1", "claim", True, self.due, "Blog X", tier="enterprise", now=T0).startswith("shadow-"))  # a shadow id, nothing stored
        self.assertEqual(self.c.get_prediction(pid)["status"], "open")
        with mem_mode("off"), self.assertRaises(mc.MemoryControlError):
            self.c.resolve_prediction(pid, 0.8, now=self.due)

    def test_only_predictions_past_their_date_are_due_oldest_first(self):
        early, late = self.record(resolution_date=T0 + timedelta(days=2)), self.record(resolution_date=T0 + timedelta(days=9))
        self.assertEqual(self.c.due_predictions(now=T0 + timedelta(days=1)), [])
        self.assertEqual([p["id"] for p in self.c.due_predictions(now=T0 + timedelta(days=3))], [early])
        self.assertEqual([p["id"] for p in self.c.due_predictions(now=T0 + timedelta(days=10))], [early, late])


class EpistemicWeightTests(unittest.TestCase):
    def setUp(self):
        self.h = McHarness()
        self.addCleanup(self.h.close)
        self.c = self.h.controller

    def update(self, source, accuracy, **over):
        args = dict(confidence_pct=90, tier="enterprise", prediction_id=None)
        args.update(over)
        with mem_mode():
            return self.c.update_epistemic_weight(source, accuracy, **args)

    def test_a_failed_prediction_lowers_the_sources_weight_and_a_confirmed_one_restores_it(self):
        miss = self.update("Blog X", 0.0)
        self.assertEqual((miss["applied"], miss["old_factor"], miss["new_factor"]), (True, 1.0, 0.91))  # 0.10 x (1 - 0) x 0.90
        self.assertEqual(self.c.source_factor("Blog X"), 0.91)
        hit = self.update("Blog X", 1.0)
        self.assertGreater(hit["new_factor"], hit["old_factor"])
        self.assertLessEqual(hit["new_factor"], 1.0)

    def test_a_high_confidence_claim_from_a_low_reliability_source_is_downgraded_after_failed_predictions(self):
        # BEFORE: the claim is stated at 90% (High), and the source has no learned history.
        before = mc.downgrade_claim(90, self.c.source_factor("Blog X"))
        self.assertEqual((before["effective_pct"], before["band_after"], before["downgraded"]), (90, "High", False))
        # Three of its confident predictions resolve and all fail.
        for n in range(3):
            self.update("Blog X", 0.0, confidence_pct=90, prediction_id=f"pred-{n}")
        factor = self.c.source_factor("Blog X")
        after = mc.downgrade_claim(90, factor)
        self.assertLess(factor, 0.75)
        self.assertEqual((after["claimed_pct"], after["band_before"], after["band_after"], after["downgraded"]), (90, "High", "Medium", True))
        self.assertLess(after["effective_pct"], 75)  # below the High band cutoff

    def test_a_hedged_miss_moves_the_weight_less_than_a_confident_one(self):
        hedged, sure = self.update("Hedger", 0.0, confidence_pct=55), self.update("Sure", 0.0, confidence_pct=95)
        self.assertLess(hedged["old_factor"] - hedged["new_factor"], sure["old_factor"] - sure["new_factor"])
        self.assertEqual((hedged["new_factor"], sure["new_factor"]), (0.945, 0.905))

    def test_the_same_prediction_moves_a_weight_only_once(self):
        first = self.update("Blog X", 0.0, prediction_id="pred-1")
        again = self.update("Blog X", 0.0, prediction_id="pred-1")
        self.assertEqual((first["applied"], again["applied"]), (True, False))
        self.assertEqual(self.c.source_factor("Blog X"), first["new_factor"])
        self.assertIn("already", again["reason"])

    def test_the_weight_never_leaves_its_bounds_and_never_rises_above_one(self):
        for n in range(60):
            self.update("Blog X", 0.0, confidence_pct=100, prediction_id=f"m{n}")
        self.assertEqual(self.c.source_factor("Blog X"), mc.FACTOR_MIN)
        for n in range(200):
            self.update("Good", 1.0, prediction_id=f"h{n}")
        self.assertEqual(self.c.source_factor("Good"), 1.0)

    def test_only_enterprise_consultation_and_the_internal_console_calibrate(self):
        for tier in ("free", "pro", "platinum", None):
            result = self.update("Blog X", 0.0, tier=tier)
            self.assertFalse(result["applied"], tier)
            self.assertIn("enterprise and consultation", result["reason"])
        self.assertEqual(self.c.source_factor("Blog X"), 1.0)
        self.assertTrue(self.update("Blog X", 0.0, tier="consultation")["applied"])
        self.assertTrue(self.update("Blog Y", 0.0, tier="internal")["applied"])

    def test_consolidation_and_rule_serving_stay_off_the_internal_tier(self):
        self.assertEqual(mc.FULL_MEMORY_TIERS, frozenset({"enterprise", "consultation"}))
        self.assertEqual(mc.PREDICTION_TIERS, mc.FULL_MEMORY_TIERS | {"internal"})
        self.assertFalse(mc.tier_allowed("internal"))
        self.assertTrue(mc.prediction_tier_allowed("internal"))

    def test_a_bad_score_or_source_changes_nothing_and_never_raises(self):
        for source, score in (("Blog X", None), ("Blog X", -0.1), ("Blog X", 1.5), ("Blog X", True), ("Blog X", "high"), ("", 0.0), (None, 0.0), ("Blog X", float("nan"))):
            self.assertFalse(self.update(source, score)["applied"], (source, score))
        self.assertEqual(self.c.source_factor("Blog X"), 1.0)

    def test_shadow_and_off_compute_or_refuse_but_store_nothing(self):
        with mem_mode("shadow"):
            result = self.c.update_epistemic_weight("Blog X", 0.0, confidence_pct=90, tier="enterprise")
        self.assertEqual((result["applied"], result["new_factor"]), (False, 0.91))
        self.assertEqual(self.c.source_factor("Blog X"), 1.0)
        with mem_mode("off"):
            self.assertFalse(self.c.update_epistemic_weight("Blog X", 0.0, tier="enterprise")["applied"])

    def test_the_decision_is_audited_with_the_numbers_and_never_text(self):
        self.update("Blog X", 0.0, prediction_id="pred-9")
        entry = next(e for e in self.h.audit if e["decision"] == "epistemic_weight_updated")
        self.assertEqual((entry["source"], entry["old_factor"], entry["new_factor"], entry["accuracy"], entry["claimed_confidence"]), ("Blog X", 1.0, 0.91, 0.0, 90))


class ConsolidationTests(unittest.TestCase):
    def setUp(self):
        self.h = McHarness(episodes=[episode(n) for n in range(1, 5)])
        self.addCleanup(self.h.close)
        self.c = self.h.controller

    def consolidate(self, mode_value="on", archive=None, tier="enterprise", user=mc.POOL_USER_ID):
        with mem_mode(mode_value, archive):
            return self.c.consolidate_episodes(user, tier=tier, now=T0)

    def rules(self):
        return json.loads(self.h.store.path.read_text(encoding="utf-8"))["rules"] if self.h.store.path.exists() else {}

    def test_similar_episodes_become_one_distilled_rule_and_the_raw_ones_are_untouched_by_default(self):
        report = self.consolidate()
        rules = list(self.rules().values())
        self.assertEqual(len(rules), 1)
        self.assertEqual((rules[0]["episodes"], rules[0]["status"], rules[0]["owner"], rules[0]["role"]), (4, "active", mc.POOL_USER_ID, "CAO"))
        self.assertIn("ammonia spikes after the evening feed", rules[0]["rule"])
        self.assertIn("distilled from 4 similar episodes", rules[0]["rule"])
        self.assertEqual(self.h.archived, [])  # the archive switch is off: the raw episodes are not even archived
        self.assertIn("NOT archived", report)
        self.assertIn("never deleted", report)

    def test_with_the_archive_switch_on_the_raw_episodes_are_archived_after_the_rule_is_saved(self):
        order = []
        self.h.controller._archiver = lambda sig, actor, reason: order.append(bool(self.rules())) or True
        report = self.consolidate(archive="on")
        self.assertEqual(order, [True] * 4)  # the rule was already on disk each time an episode was archived
        self.assertIn("4 raw episode(s) archived (kept, never deleted)", report)

    def test_archiving_is_a_soft_status_change_never_a_delete(self):
        self.consolidate(archive="on")
        self.assertEqual({a[0] for a in self.h.archived}, {episode(n)["vectorId"] for n in range(1, 5)})
        self.assertTrue(all(a[1] == "chief_of_staff" and a[2].startswith("consolidated into rule-") for a in self.h.archived))
        source = (BACKEND_DIR / "app" / "orchestration" / "memory_controller.py").read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"(?i)\bDELETE\s+FROM\b", source))  # no SQL DELETE anywhere in the module
        self.assertIn("ctl.archive(", source)  # it goes through the executives' soft archive

    def test_a_failed_archive_leaves_that_episode_active_and_the_rule_saved(self):
        h = McHarness(episodes=[episode(n) for n in range(1, 5)], archive_ok=False)
        self.addCleanup(h.close)
        with mem_mode("on", "on"):
            report = h.controller.consolidate_episodes(mc.POOL_USER_ID, tier="enterprise", now=T0)
        self.assertEqual(len(json.loads(h.store.path.read_text(encoding="utf-8"))["rules"]), 1)  # the rule stands
        self.assertIn("4 could not be archived and stay active", report)

    def test_a_retried_consolidation_refreshes_the_same_rule_and_does_not_duplicate_it(self):
        self.consolidate()
        self.consolidate()
        self.assertEqual(len(self.rules()), 1)
        self.assertEqual(mc.rule_id("p", ["b", "a"]), mc.rule_id("p", ["a", "b"]))  # the id depends on the episodes, not their order
        self.assertNotEqual(mc.rule_id("p", ["a"]), mc.rule_id("q", ["a"]))

    def test_a_few_or_dissimilar_episodes_distil_nothing(self):
        mixed = [episode(1), episode(2, insight="Fish feed price rose in March", title="Feed price"), episode(3, insight="The aerator belt wore out", title="Belt")]
        for episodes in ([episode(1), episode(2)], mixed):
            h = McHarness(episodes=episodes)
            self.addCleanup(h.close)
            with mem_mode():
                report = h.controller.consolidate_episodes(mc.POOL_USER_ID, tier="enterprise", now=T0)
            self.assertIn("nothing to distil", report)
            self.assertFalse(h.store.path.exists())

    def test_only_enterprise_and_consultation_consolidate(self):
        for tier in ("free", "pro", "internal", "platinum", None):
            self.assertIn("enterprise and consultation", self.consolidate(tier=tier), tier)
        self.assertEqual(self.rules(), {})
        self.assertIn("distilled 1 rule", self.consolidate(tier="consultation"))

    def test_shadow_saves_no_rule_and_archives_nothing_and_off_does_nothing(self):
        self.assertIn("WOULD distil", self.consolidate("shadow", archive="on"))
        self.assertEqual((self.rules(), self.h.archived), ({}, []))
        self.assertIn("switched off", self.consolidate("off"))
        self.assertIn("switched off", self.consolidate("nonsense"))  # a typo means off, never on
        self.assertEqual((self.rules(), self.h.archived), ({}, []))

    def test_a_tenant_is_never_handed_the_executive_pools_episodes(self):
        self.assertIn("nothing to distil", self.consolidate(user="tenant-a"))
        self.assertEqual(self.rules(), {})
        self.assertIn("no user", self.c.consolidate_episodes(None, tier="enterprise"))

    def test_a_persons_own_lessons_are_never_consolidated_or_archived(self):
        h = McHarness(episodes=[episode(n, role="CEO") for n in range(1, 6)])
        self.addCleanup(h.close)
        with mem_mode("on", "on"):
            self.assertIn("nothing to distil", h.controller.consolidate_episodes(mc.POOL_USER_ID, tier="enterprise", now=T0))
        self.assertEqual(h.archived, [])

    def test_a_broken_episode_source_never_raises(self):
        self.h.controller._episodes = lambda owner: 1 / 0
        with self.assertLogs("app.orchestration.memory_controller", level="ERROR"):
            self.assertIn("could not read", self.consolidate())

    def test_the_rule_quota_per_owner_is_bounded(self):
        with mock.patch.object(mc, "MAX_RULES_PER_OWNER", 0):
            self.assertIn("not saved", self.consolidate(archive="on"))
        self.assertEqual(self.h.archived, [])  # nothing is archived without a rule to stand in for it


class DistilledRulesAreWhatAgentsAreServedTests(unittest.TestCase):
    def setUp(self):
        self.h = McHarness(episodes=[episode(n) for n in range(1, 5)])
        self.addCleanup(self.h.close)
        with mem_mode("on"):
            self.h.controller.consolidate_episodes(mc.POOL_USER_ID, tier="enterprise", now=T0)

    def test_enterprise_and_consultation_are_served_the_rule_not_the_raw_episodes(self):
        with mem_mode():
            for tier in ("enterprise", "consultation"):
                served = self.h.controller.rules_for(tier)
                self.assertEqual(len(served), 1, tier)
                self.assertEqual(set(served[0]), {"id", "rule", "episodes", "role"})  # no raw vector ids, no raw text
                self.assertEqual(served[0]["episodes"], 4)

    def test_other_tiers_off_and_other_owners_are_served_nothing(self):
        with mem_mode():
            for tier in ("free", "pro", "internal", None):
                self.assertEqual(self.h.controller.rules_for(tier), [], tier)
            self.assertEqual(self.h.controller.rules_for("enterprise", owner="tenant-a"), [])
        with mem_mode("off"):
            self.assertEqual(self.h.controller.rules_for("enterprise"), [])

    def test_a_query_picks_the_matching_rule_and_the_limit_holds(self):
        with mem_mode():
            self.assertEqual(len(self.h.controller.rules_for("enterprise", query_words={"ammonia"})), 1)
            self.assertEqual(self.h.controller.rules_for("enterprise", query_words={"salinity"}), [])
            self.assertEqual(self.h.controller.rules_for("enterprise", limit=0), [])


class TheDailyLearningCycleResolvesPredictionsTests(unittest.TestCase):
    """optimization_engine.learn() calling the memory controller: only predictions past their resolution date, only the allowed tiers, weights into the shared params file."""

    def setUp(self):
        self.h = McHarness()
        self.addCleanup(self.h.close)
        self.audit = []
        self.engine = oe.OptimizationEngine(store=self.h.store, history=lambda: [], audit=self.audit.append, claims=lambda: {}, memory=self.h.controller)
        self.due = T0 + timedelta(days=5)

    def predict(self, **over):
        args = dict(user_id="u1", claim="Ammonia stays under 1 mg/L", predicted=0.8, resolution_date=self.due, source_id="Blog X", tier="enterprise", tolerance=0.5,
                    metric={"kind": "water_quality", "parameter": "ammonia"}, confidence_pct=90, now=T0)
        args.update(over)
        with mem_mode():
            return self.h.controller.record_prediction(**args)

    def cycle(self, when, optimizer_mode="on", memory_mode="on"):
        with mock.patch.dict(os.environ, {oe.MODE_ENV: optimizer_mode, mc.MODE_ENV: memory_mode}):
            return self.engine.learn(now=when)

    def stored(self):
        return json.loads(self.h.store.path.read_text(encoding="utf-8"))

    def test_a_failed_prediction_resolved_by_the_cycle_lowers_the_sources_weight_in_the_shared_file(self):
        pid = self.predict()
        self.h.outcomes[pid] = 3.0  # the farm data says ammonia was 3.0 mg/L: the prediction (0.8, tolerance 0.5) failed
        summary = self.cycle(self.due + timedelta(days=1))
        self.assertEqual((summary["memory"]["resolved"], summary["memory"]["weights_updated"]), (1, 1))
        saved = self.stored()
        self.assertEqual(self.h.predictions.rows[pid].context["status"], "resolved")
        self.assertTrue(self.h.predictions.rows[pid].context["weight_applied"])
        self.assertEqual((saved["sources"]["Blog X"]["prediction_factor"], saved["sources"]["Blog X"]["factor"]), (0.91, 0.91))
        self.assertIn("epistemic_weight_updated", self.h.decisions())  # the controller's own decision, with the numbers
        self.assertIn("memory_cycle", [e["decision"] for e in self.audit])  # and the engine's summary of the memory step

    def test_a_prediction_is_not_touched_before_its_resolution_date(self):
        pid = self.predict()
        self.h.outcomes[pid] = 3.0  # the data is already there, but the date has not passed
        summary = self.cycle(self.due - timedelta(hours=1))
        self.assertEqual((summary["memory"]["due"], summary["memory"]["resolved"]), (0, 0))
        self.assertEqual(self.h.predictions.rows[pid].status, "open")
        self.assertNotIn("Blog X", self.stored()["sources"])

    def test_with_no_outcome_data_the_prediction_waits_and_moves_nothing(self):
        pid = self.predict()
        summary = self.cycle(self.due + timedelta(days=1))
        self.assertEqual((summary["memory"]["due"], summary["memory"]["waiting_for_data"], summary["memory"]["resolved"]), (1, 1, 0))
        self.assertEqual(self.h.controller.get_prediction(pid)["status"], "open")
        self.assertEqual(self.h.controller.source_factor("Blog X"), 1.0)

    def test_a_prediction_that_never_gets_data_expires_without_moving_a_weight(self):
        pid = self.predict()
        summary = self.cycle(self.due + timedelta(days=mc.EXPIRE_AFTER_DAYS + 1))
        self.assertEqual(summary["memory"]["expired"], 1)
        self.assertEqual(self.h.controller.get_prediction(pid)["status"], "expired")
        self.assertEqual(self.h.controller.source_factor("Blog X"), 1.0)

    def test_a_confirmed_prediction_does_not_lower_the_weight_and_the_cycle_is_idempotent(self):
        pid = self.predict()
        self.h.outcomes[pid] = 0.8
        self.cycle(self.due + timedelta(days=1))
        again = self.cycle(self.due + timedelta(days=2))
        self.assertEqual((again["memory"]["due"], again["memory"]["resolved"]), (0, 0))  # already resolved and applied: nothing is due
        self.assertEqual(self.h.controller.source_factor("Blog X"), 1.0)

    def test_a_crash_between_resolving_and_weighting_is_finished_by_the_next_cycle(self):
        pid = self.predict()
        with mem_mode():
            self.h.controller.resolve_prediction(pid, 3.0, now=self.due + timedelta(hours=1))  # resolved, but the weight update never ran
        self.assertEqual(self.h.controller.source_factor("Blog X"), 1.0)
        self.assertEqual(self.cycle(self.due + timedelta(days=1))["memory"]["weights_updated"], 1)
        self.assertEqual(self.h.controller.source_factor("Blog X"), 0.91)
        self.cycle(self.due + timedelta(days=2))
        self.assertEqual(self.h.controller.source_factor("Blog X"), 0.91)  # and a third cycle does not apply it twice

    def test_a_prediction_stored_for_a_tier_that_may_not_calibrate_is_skipped(self):
        pid = self.predict()
        self.h.predictions.rows[pid].context["tier"] = "pro"  # a tampered or legacy entry
        self.h.outcomes[pid] = 3.0
        summary = self.cycle(self.due + timedelta(days=1))
        self.assertEqual((summary["memory"]["skipped_tier"], summary["memory"]["resolved"]), (1, 0))
        self.assertEqual(self.h.controller.source_factor("Blog X"), 1.0)

    def test_the_cycle_keeps_the_reception_and_prediction_signals_apart(self):
        self.engine._claims = lambda: {"Blog X": ["Rejected"] * 12 + ["Approved"] * 3}  # the Phase 4 reception signal
        pid = self.predict()
        self.h.outcomes[pid] = 3.0
        self.cycle(self.due + timedelta(days=1))
        entry = self.stored()["sources"]["Blog X"]
        self.assertEqual((entry["reception_factor"], entry["prediction_factor"]), (0.95, 0.91))
        self.assertEqual(entry["factor"], round(0.95 * 0.91, 4))

    def test_the_constraint_learning_does_not_wipe_the_memory_sections(self):
        pid = self.predict()
        self.h.store.update(lambda data: data["rules"].__setitem__("rule-x", {"id": "rule-x", "owner": mc.POOL_USER_ID, "status": "active", "rule": "r"}))
        self.engine._history = lambda: [row(rounds=1, cap=3) for _ in range(60)]
        self.cycle(self.due - timedelta(days=1))
        saved = self.stored()
        self.assertIn("rule-x", saved["rules"])
        self.assertIn(pid, self.h.predictions.rows)  # predictions live in Postgres (the fake store), not the JSON file, since Dec 11, 2026
        self.assertIn("routine_code", saved["constraints"])

    def test_shadow_in_either_controller_reports_but_changes_nothing(self):
        pid = self.predict()
        self.h.outcomes[pid] = 3.0
        for engine_mode, memory_mode in (("on", "shadow"), ("shadow", "on")):
            summary = self.cycle(self.due + timedelta(days=1), optimizer_mode=engine_mode, memory_mode=memory_mode)
            self.assertEqual((summary["memory"]["mode"], summary["memory"]["resolved"]), ("shadow", 0), (engine_mode, memory_mode))
        self.assertEqual(self.h.controller.get_prediction(pid)["status"], "open")

    def test_off_in_either_controller_skips_the_memory_step(self):
        pid = self.predict()
        self.h.outcomes[pid] = 3.0
        for engine_mode, memory_mode in (("off", "on"), ("on", "off")):
            summary = self.cycle(self.due + timedelta(days=1), optimizer_mode=engine_mode, memory_mode=memory_mode)
            self.assertEqual(summary.get("memory", {}).get("resolved", 0), 0, (engine_mode, memory_mode))
        self.assertEqual(self.h.controller.get_prediction(pid)["status"], "open")

    def test_a_failing_memory_step_never_costs_the_constraint_learning(self):
        self.h.controller.due_predictions = lambda *a, **k: 1 / 0
        with self.assertLogs("app.orchestration.optimization_engine", level="ERROR"):
            summary = self.cycle(self.due)
        self.assertTrue(summary["saved"])
        self.assertIn("memory_step_failed", [e["decision"] for e in self.audit])

    def test_the_cycle_consolidates_the_executive_pool_when_everything_is_on(self):
        self.h.episodes = [episode(n) for n in range(1, 5)]
        summary = self.cycle(T0)
        self.assertIn("distilled 1 rule", summary["memory"]["consolidation"])
        self.assertEqual(len(self.stored()["rules"]), 1)


class FakeRouter:
    """The Haiku routing client (the same shape as in test_chief_of_staff): answers a scripted label."""

    def __init__(self, reply):
        self.calls, self.reply = [], reply
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=self.reply)])


class TheChiefOfStaffGatesMemoryWritesBeforeAnyAgentRunsTests(unittest.TestCase):
    """orchestrate_request end to end with a REAL controller over a temp file; the routing model is a scripted fake and no agent is ever called."""

    def setUp(self):
        self.h = McHarness(episodes=[episode(n) for n in range(1, 5)])
        self.addCleanup(self.h.close)
        with mem_mode("on"):
            self.h.controller.consolidate_episodes(mc.POOL_USER_ID, tier="enterprise", now=T0)  # one distilled rule is on file
        patcher = mock.patch.object(mc, "get_controller", lambda: self.h.controller)
        patcher.start()
        self.addCleanup(patcher.stop)

    def plan(self, query, label, tier="enterprise", memory_mode="on"):
        with mem_mode(memory_mode), mock.patch.dict(os.environ, {oe.MODE_ENV: "off"}), mock.patch.object(cos, "_client", FakeRouter(label)), \
                mock.patch.object(cos, "_decomposer_client", FakeRouter('{"simple": true}')):
            return cos.orchestrate_request(query, tier)

    def test_a_routine_code_plan_is_gated_and_the_exact_log_line_is_written(self):
        with self.assertLogs("app.orchestration.memory_controller", level="INFO") as logs:
            p = self.plan("Fix the typo in the README heading", "routine_code")
        self.assertEqual((p["status"], p["selected_agents"]), ("ready", ["cto"]))
        self.assertIn("Memory write gated by controller for query type: routine_code", "\n".join(logs.output))  # the line the brief asks for
        self.assertNotIn("save_memory", p["constraints"]["allowed_tools"])
        self.assertNotIn("save_memory", p["constraints"]["tools_by_agent"]["cto"])
        self.assertIn("save_memory", p["constraints"]["disabled_tools"])
        # The Phase 1 tool policy had already switched save_memory off for routine_code, so the controller found nothing left to remove: the decision says so honestly.
        self.assertEqual((p["memory_gate"]["decision"], p["memory_gate"]["gated_agents"]), ("already_off", ["cto"]))

    def test_a_chitchat_or_factual_plan_is_gated_too(self):
        for label, query in (("chitchat", "thanks, that helps a lot today"), ("factual", "what is the ideal dissolved oxygen for tilapia ponds")):
            with self.assertLogs("app.orchestration.memory_controller", level="INFO") as logs:
                p = self.plan(query, label)
            self.assertIn(f"Memory write gated by controller for query type: {label}", "\n".join(logs.output))
            self.assertNotIn("save_memory", p["constraints"]["allowed_tools"], label)

    def test_a_strategic_plan_keeps_save_memory_and_logs_no_gate_line(self):
        with self.assertNoLogs("app.orchestration.memory_controller", level="INFO"):
            p = self.plan("5-year viability of a RAS farm in Vietnam", "strategic")
        self.assertEqual(p["memory_gate"]["decision"], "allowed")
        self.assertIn("save_memory", p["constraints"]["allowed_tools"])
        self.assertNotIn("save_memory", p["constraints"]["disabled_tools"])

    def test_a_gated_save_is_removed_from_a_plan_that_offered_it_for_only_the_agent_refused(self):
        base = cos.generate_execution_constraints("strategic", ["cao", "coo"])
        self.assertIn("save_memory", base["tools_by_agent"]["cao"])
        with mem_mode("on"), mock.patch.object(mc, "should_save_memory", side_effect=lambda qt, agent, content=None: agent != "cao"):
            constraints, record = cos._gate_memory("strategic", "enterprise", ["cao", "coo"], base, False)
        self.assertEqual((record["decision"], record["gated_agents"]), ("gated", ["cao"]))
        self.assertNotIn("save_memory", constraints["tools_by_agent"]["cao"])
        self.assertIn("save_memory", constraints["tools_by_agent"]["coo"])  # only the agent the controller said no to
        self.assertIn("save_memory", constraints["disabled_tools"])
        self.assertIn("save_memory", base["tools_by_agent"]["cao"])  # the input plan was not modified

    def test_shadow_decides_but_leaves_the_tools_alone_and_logs_no_gate_line(self):
        base = cos.generate_execution_constraints("strategic", ["cao", "coo"])
        with mem_mode("shadow"), mock.patch.object(mc, "should_save_memory", return_value=False), self.assertNoLogs("app.orchestration.memory_controller", level="INFO"):
            constraints, record = cos._gate_memory("strategic", "enterprise", ["cao", "coo"], base, False)
        self.assertEqual((record["decision"], constraints), ("shadow", base))

    def test_off_and_refused_plans_are_left_alone(self):
        self.assertEqual(self.plan("Fix the typo in the README heading", "routine_code", memory_mode="off")["memory_gate"]["decision"], "skipped")
        refused = self.plan("5-year viability of a RAS farm", "strategic", tier="pro")
        self.assertEqual((refused["status"], refused["memory_gate"]["decision"]), ("refused", "skipped"))

    def test_the_distilled_rules_ride_on_the_plan_for_enterprise_and_consultation_only(self):
        for tier in ("enterprise", "consultation"):
            p = self.plan("5-year viability of a RAS farm in Vietnam", "strategic", tier=tier)
            self.assertEqual(len(p["memory_gate"]["rules"]), 1, tier)
            self.assertEqual(set(p["memory_gate"]["rules"][0]), {"id", "rule", "episodes", "role"})
        self.assertEqual(self.plan("what is biofloc", "factual", tier="pro")["memory_gate"]["rules"], [])

    def test_a_broken_controller_never_breaks_a_plan(self):
        with mock.patch.object(mc, "get_controller", side_effect=RuntimeError("boom")), self.assertLogs("app.orchestration.chief_of_staff", level="ERROR"):
            p = self.plan("5-year viability of a RAS farm", "strategic")
        self.assertEqual((p["status"], p["memory_gate"]["decision"]), ("ready", "skipped"))
        self.assertIn("save_memory", p["constraints"]["allowed_tools"])  # the plan's tools stand

    def test_the_plan_is_plain_json_and_every_earlier_key_is_still_there(self):
        p = self.plan("5-year viability of a RAS farm in Vietnam", "strategic")
        json.dumps(p)
        for key in ("status", "query_type", "constraints", "confidence_score", "optimization", "memory_gate", "synthesis", "final_response", "execution_mode"):
            self.assertIn(key, p)


class TheModuleStaysIsolatedTests(unittest.TestCase):
    def test_no_agent_file_imports_it_and_it_calls_no_model(self):
        source = (BACKEND_DIR / "app" / "orchestration" / "memory_controller.py").read_text(encoding="utf-8")
        for name in ("anthropic", "llm_cache", "get_cto_answer", "cto_agent", "cao_agent", "memory_tools.save("):
            self.assertNotIn(name, source)
        for path in (BACKEND_DIR / "app" / "agents").glob("*.py"):
            self.assertNotIn("orchestration.memory_controller", path.read_text(encoding="utf-8", errors="ignore"), path.name)

    def test_it_is_a_separate_module_from_the_executives_controller(self):
        self.assertIsNot(mc, ctl)
        self.assertEqual(ctl.DEFAULT_MODE, "shadow")  # app/memory/controller.py keeps its own shadow default, untouched

    def test_the_default_modes_are_the_safe_ones(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(mc.MODE_ENV, None)
            os.environ.pop(mc.ARCHIVE_ENV, None)
            self.assertEqual(mc.mode(), "on")
            self.assertFalse(mc.archive_enabled())  # raw memories are never archived unless that is switched on separately
        for bad in ("enabled", "1", "true", "ONN"):
            with mock.patch.dict(os.environ, {mc.MODE_ENV: bad}):
                self.assertEqual(mc.mode(), "off", bad)  # a typo means off, never on

    def test_the_most_restrictive_mode_wins(self):
        self.assertEqual(mc.combine_modes("on", "on"), "on")
        self.assertEqual(mc.combine_modes("on", "shadow"), "shadow")
        self.assertEqual(mc.combine_modes("shadow", "off"), "off")
        self.assertEqual(mc.combine_modes("on", "typo"), "off")


if __name__ == "__main__":
    unittest.main()
