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


if __name__ == "__main__":
    unittest.main()
