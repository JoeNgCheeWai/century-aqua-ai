"""
PER-USER MEMORY ISOLATION (backlog B-054; Doctrine 7.3: episodic memory is "filtered by user ID (privacy)").

    cd backend; python -m unittest tests.test_memory_user_isolation

Before this change a memory belonged to a ROLE, so any user's chat could read what another user's chat had taught the executives. Now a memory belongs to ONE user (ExecutiveMemory.ownerId, and
``user_id`` in the Pinecone metadata) or to the shared executive POOL (ownerId NULL, ``user_id`` "pool"). A search sees the caller's own memories plus the pool, never another user's.

No test reaches the network, OpenAI, Pinecone or Postgres. The REAL memory_tools, vector_db and controller run over the same FakeIndex and FakeOpenAI as test_executive_memory (the fake index
applies $eq, $in, $exists, $and and $or for real), with the database claim stubbed by an in-memory table. Groups:
  1. THE TWO REQUIRED CASES: user A's memory is invisible to user B; a "pool" memory is visible to both.
  2. The vector id, the Pinecone metadata and the Pinecone filter (what is asked of the index, and what is checked again in code if an index ignores its filter).
  3. The database: ownerId is written for a user and only then; the duplicate window is read per owner.
  4. The controller: the write gate's near-duplicate check is scoped by owner; "no user" is refused on a per-user tier; the read scope.
  5. The tool path (handle): the user is code's (the outcome), never the model's; through the controller too.
  6. The agents hand the user on, and the schema declares the column.
What these tests cannot show: that a real Pinecone index honours $exists on a vector written before this change (the fake does; Pinecone documents it), or that the ownerId migration has been
applied to a given database.
"""

import asyncio
import contextlib
import hashlib
import inspect
import os
import re
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents import cmo_agent, cso_agent, memory_tools  # noqa: E402
from app.governance import db, strategy_store  # noqa: E402
from app.memory import controller as ctl  # noqa: E402
from tests.test_executive_memory import DO_CONTEXT, DO_INSIGHT, DO_TITLE, FakeIndex, FakeOpenAI, fake_world, pool_filter  # noqa: E402

NOTE = {"title": f"isotest {DO_TITLE}", "insight": DO_INSIGHT, "context": DO_CONTEXT}
GOOD = {"title": "DO below 4.0 means no feed increase", "insight": DO_INSIGHT, "context": DO_CONTEXT}
QUERY = "oxygen below feed increase rule"
USER_A, USER_B = "user_A", "user_B"


def run(coro):
    return asyncio.run(coro)


class IsolationBase(unittest.TestCase):
    """The real tools over a fake index. ``self.rows`` is the ExecutiveMemory table: {vectorId: owner_id}, so a test can see who owns what the claim wrote."""

    def setUp(self):
        self.index, self.openai = FakeIndex(), FakeOpenAI()
        self.rows: dict[str, str | None] = {}
        self.claim_calls: list[dict] = []
        for patcher in (*fake_world(self.index, self.openai), mock.patch.object(memory_tools, "_claim_sync", self._claim), mock.patch.object(memory_tools, "_release_sync", lambda mid: None),
                        mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(memory_tools, "_log_sync", lambda *a: None), mock.patch("builtins.print")):
            patcher.start()
            self.addCleanup(patcher.stop)
        memory_tools._reset_log_breaker()
        self.addCleanup(memory_tools._reset_log_breaker)

    def _claim(self, memory_id, vid, role, title, insight, context, chat, source_type=None, source_id=None, owner_id=None):
        self.claim_calls.append({"vid": vid, "owner_id": owner_id})
        if vid in self.rows:
            return False
        self.rows[vid] = owner_id
        return True

    def save(self, user_id=None, role="CAO", note=NOTE):
        return run(memory_tools.save(role, note["title"], note["insight"], note["context"], user_id=user_id))

    def search(self, user_id=None, query=QUERY, role=None):
        return run(memory_tools.search(query, role, user_id))

    def titles(self, user_id=None):
        return [h["title"] for h in self.search(user_id).hits]


# ================================================================================================ 1. THE TWO REQUIRED CASES
class RequiredIsolationTests(IsolationBase):
    def test_a_memory_saved_for_user_a_is_found_by_user_a_and_not_by_user_b(self):
        self.assertEqual(self.save(USER_A).status, "saved")
        self.assertEqual(self.titles(USER_A), [NOTE["title"]])  # the owner finds it
        found = self.search(USER_B)
        self.assertTrue(found.ok)
        self.assertEqual(found.hits, [])  # user B gets 0 results: the only memory in the index is A's

    def test_user_b_never_sees_user_a_even_through_the_search_memory_wrapper_or_with_a_role_filter(self):
        self.save(USER_A)
        self.assertEqual(run(memory_tools.search_memory(QUERY, None, USER_B)), [])
        self.assertEqual(run(memory_tools.search_memory(QUERY, "CAO", USER_B)), [])
        self.assertEqual(len(run(memory_tools.search_memory(QUERY, "CAO", USER_A))), 1)

    def test_a_memory_saved_to_the_pool_is_found_by_both_users(self):
        self.assertEqual(self.save("pool").status, "saved")
        self.assertEqual(self.titles(USER_A), [NOTE["title"]])
        self.assertEqual(self.titles(USER_B), [NOTE["title"]])

    def test_none_blank_unknown_and_pool_are_all_the_pool(self):
        for n, who in enumerate((None, "", "   ", "unknown", "UNKNOWN", "pool", "Pool")):
            note = {**NOTE, "insight": NOTE["insight"] + f" variant {n}"}
            self.assertEqual(self.save(who, note=note).status, "saved", repr(who))
        self.assertEqual({meta["user_id"] for _, meta in self.index.data["executive_memory"].values()}, {"pool"})
        self.assertEqual(set(self.rows.values()), {None})  # every row is the pool's: ownerId NULL

    def test_a_users_own_memory_and_the_pool_are_both_served_to_that_user_and_only_the_pool_to_everyone_else(self):
        pool_note = {**NOTE, "title": "isotest pool rule: oxygen below four", "insight": "Shared rule: with oxygen below four never increase the feed ration at all."}
        self.save("pool", note=pool_note)
        self.save(USER_A)
        self.assertEqual(sorted(self.titles(USER_A)), sorted([NOTE["title"], pool_note["title"]]))
        self.assertEqual(self.titles(USER_B), [pool_note["title"]])
        self.assertEqual(self.titles(None), [pool_note["title"]])  # no user: the pool only
        self.assertEqual(self.titles("unknown"), [pool_note["title"]])

    def test_a_user_whose_id_is_a_prefix_or_a_case_variant_of_another_does_not_see_their_memory(self):
        self.save("user_A1")
        for other in ("user_A", "user_a1", "user_A12", "USER_A1"):
            self.assertEqual(self.titles(other), [], other)
        self.assertEqual(self.titles("user_A1"), [NOTE["title"]])



# ================================================================================================ 2. VECTOR ID, METADATA AND FILTER
class VectorIdTests(unittest.TestCase):
    def test_two_users_saving_the_same_lesson_get_different_vector_ids(self):
        a = memory_tools.vector_id("CAO", "t title", "an insight text", USER_A)
        b = memory_tools.vector_id("CAO", "t title", "an insight text", USER_B)
        self.assertNotEqual(a, b)
        self.assertEqual(a, memory_tools.vector_id("cao", "  T  Title ", "An   insight TEXT", USER_A))  # case and spacing still do not matter

    def test_the_owner_is_part_of_the_hash_user_id_plus_role_plus_title_plus_insight(self):
        expected = "mem-" + hashlib.sha256("|".join(("user:" + USER_A, "CAO", "t title", "an insight text")).encode()).hexdigest()[:32]
        self.assertEqual(memory_tools.vector_id("CAO", "t title", "an insight text", USER_A), expected)

    def test_a_pool_memory_keeps_exactly_the_id_it_always_had_so_nothing_already_saved_is_orphaned(self):
        legacy = "mem-" + hashlib.sha256("|".join(("CAO", "t title", "an insight text")).encode()).hexdigest()[:32]
        for who in (None, "", "unknown", "pool"):
            self.assertEqual(memory_tools.vector_id("CAO", "t title", "an insight text", who), legacy, repr(who))
        self.assertEqual(memory_tools.vector_id("CAO", "t title", "an insight text"), legacy)  # the old three-argument call is unchanged

    def test_a_user_and_the_pool_never_share_an_id(self):
        self.assertNotEqual(memory_tools.vector_id("CAO", "t title", "an insight text", USER_A), memory_tools.vector_id("CAO", "t title", "an insight text", "pool"))


class SaveMetadataAndDeduplicationTests(IsolationBase):
    def test_the_vector_carries_the_owner_or_pool_in_its_metadata(self):
        self.save(USER_A)
        self.save(None, note={**NOTE, "insight": NOTE["insight"] + " for the pool"})
        metas = [u["vectors"][0]["metadata"] for u in self.index.upserts]
        self.assertEqual([m["user_id"] for m in metas], [USER_A, "pool"])
        self.assertEqual((metas[0]["type"], metas[0]["role"]), ("executive_memory", "CAO"))  # the rest of the metadata is unchanged

    def test_the_same_lesson_from_two_users_is_two_memories_not_a_duplicate(self):
        first, second = self.save(USER_A), self.save(USER_B)
        self.assertEqual((first.status, second.status), ("saved", "saved"))
        self.assertNotEqual(first.vector_id, second.vector_id)
        self.assertEqual(len(self.index.upserts), 2)
        self.assertEqual(self.save(USER_A).status, "duplicate")  # the same user saving it twice is still deduplicated
        self.assertEqual(len(self.index.upserts), 2)

    def test_user_b_is_never_told_user_as_lesson_is_already_in_memory(self):
        self.save(USER_A)
        again = self.save(USER_B)
        self.assertEqual(again.status, "saved")
        self.assertNotIn("Already in memory", again.message)

    def test_a_malformed_user_id_is_rejected_not_quietly_saved_to_the_pool(self):
        for bad in ("a b", "a/b", "x" * 101, "a'; DROP TABLE x;--", "user\nA", 42, ["user_A"]):
            result = self.save(bad)
            self.assertEqual(result.status, "rejected", repr(bad))
            self.assertIn("user_id", result.message)
        self.assertEqual((self.index.upserts, self.claim_calls, self.openai.inputs), ([], [], []))  # nothing claimed, embedded or written



class FilterTests(IsolationBase):
    def test_a_users_search_asks_pinecone_for_their_own_memories_and_the_pool(self):
        self.search(USER_A)
        self.assertEqual(self.index.queries[-1]["filter"], {"$and": [{"type": {"$eq": "executive_memory"}},
                         {"$or": [{"user_id": {"$in": [USER_A, "pool"]}}, {"user_id": {"$exists": False}}]}]})

    def test_a_search_with_no_user_asks_for_the_pool_only(self):
        for who in (None, "unknown", "pool"):
            self.search(who)
            self.assertEqual(self.index.queries[-1]["filter"], pool_filter(), repr(who))

    def test_the_role_filter_and_the_user_filter_combine(self):
        self.search(USER_B, role="CTO")
        self.assertEqual(self.index.queries[-1]["filter"], {"$and": [{"type": {"$eq": "executive_memory"}}, {"role": {"$eq": "CTO"}},
                         {"$or": [{"user_id": {"$in": [USER_B, "pool"]}}, {"user_id": {"$exists": False}}]}]})

    def test_a_malformed_user_id_stops_the_search_it_never_widens_it(self):
        for bad in ("a b", "x" * 101, 7):
            result = self.search(bad)
            self.assertEqual((result.ok, result.hits), (False, []), repr(bad))
        self.assertEqual((self.index.queries, self.openai.inputs), ([], []))  # refused before anything was embedded or asked

    def test_a_misbehaving_index_that_ignores_the_filter_still_cannot_leak_another_users_memory(self):
        self.save(USER_A)
        self.save("pool", note={**NOTE, "title": "isotest pool note", "insight": NOTE["insight"] + " shared"})
        self.index.ignore_filters = True  # the index returns everything, whatever it was asked
        self.assertEqual(self.titles(USER_B), ["isotest pool note"])
        self.assertEqual(sorted(self.titles(USER_A)), sorted([NOTE["title"], "isotest pool note"]))

    def test_a_memory_saved_before_this_change_has_no_user_id_and_is_still_the_pools(self):
        self.save("pool")
        for _, meta in self.index.data["executive_memory"].values():
            del meta["user_id"]  # how every vector written before B-054 looks
        self.assertEqual(self.titles(USER_A), [NOTE["title"]])
        self.assertEqual(self.titles(None), [NOTE["title"]])
        self.index.ignore_filters = True
        self.assertEqual(self.titles(USER_B), [NOTE["title"]])  # and the code's own second check agrees



# ================================================================================================ 3. THE DATABASE
class FakeConn:
    """A Postgres connection that records its statements. ``fail_on`` maps a substring of the SQL to an exception to raise for it."""

    def __init__(self, rows=None, columns=("id",), fail_on=None):
        self.statements: list[tuple[str, tuple]] = []
        self.rows = rows or []
        self.fail_on = fail_on or {}
        self.description = [(name,) for name in columns]

    def cursor(self):
        return self

    def execute(self, sql, params=()):
        self.statements.append((sql, tuple(params)))
        for needle, error in self.fail_on.items():
            if needle in sql:
                raise error

    def fetchall(self):
        return [tuple(row.get(column[0]) for column in self.description) for row in self.rows]


def undefined_column():
    return RuntimeError({"C": "42703", "M": 'column "ownerId" does not exist'})


def fake_transaction(conn):
    @contextlib.contextmanager
    def transaction(*args, **kwargs):
        yield conn

    return transaction


class DatabaseTests(unittest.TestCase):
    def claim(self, conn, **kwargs):
        with mock.patch.object(db, "transaction", fake_transaction(conn)):
            return memory_tools._claim_sync("m1", "mem-1", "CAO", "t", "i", None, "chat", "user_interaction", None, **kwargs)

    def test_a_users_memory_is_inserted_with_its_owner(self):
        conn = FakeConn(rows=[{"id": "m1"}])
        self.assertTrue(self.claim(conn, owner_id=USER_A))
        sql, params = conn.statements[0]
        self.assertIn('"ownerId"', sql)
        self.assertEqual(params[-1], USER_A)
        self.assertEqual(sql.count("%s"), len(params))

    def test_a_pool_memory_is_inserted_without_the_owner_column_exactly_as_before(self):
        conn = FakeConn(rows=[{"id": "m1"}])
        self.claim(conn)
        self.assertNotIn("ownerId", conn.statements[0][0])  # so a database without the migration still saves pool memories

    def test_a_users_memory_is_never_written_without_its_owner_when_the_column_is_missing(self):
        conn = FakeConn(fail_on={"ownerId": undefined_column()})
        with self.assertRaises(RuntimeError):
            self.claim(conn, owner_id=USER_A)
        self.assertEqual(len(conn.statements), 1)  # no fallback insert that would have made it the pool's

    def test_save_passes_the_owner_to_the_claim_only_for_a_user(self):
        base = IsolationBase("save")
        base.setUp()
        self.addCleanup(base.doCleanups)
        base.save(USER_A)
        base.save("pool", note={**NOTE, "insight": NOTE["insight"] + " pool"})
        self.assertEqual([c["owner_id"] for c in base.claim_calls], [USER_A, None])

    def test_the_duplicate_window_reads_one_owners_rows_a_users_or_the_pools(self):
        for owner, needle, params in ((USER_A, '"ownerId" = %s', (USER_A, 200)), (None, '"ownerId" IS NULL', (200,))):
            conn = FakeConn(columns=("id", "vectorId", "title", "insight"))
            with mock.patch.object(db, "transaction", fake_transaction(conn)):
                ctl._recent_sync(200, owner)
            sql, got = conn.statements[0]
            self.assertIn(needle, sql, owner)
            self.assertEqual(got, params, owner)

    def test_the_old_one_argument_call_reads_the_pool(self):
        conn = FakeConn(columns=("id", "vectorId", "title", "insight"))
        with mock.patch.object(db, "transaction", fake_transaction(conn)):
            ctl._recent_sync(200)
        self.assertIn('"ownerId" IS NULL', conn.statements[0][0])

    def test_before_the_owner_migration_the_pools_window_still_works_but_a_users_cannot_be_scoped(self):
        conn = FakeConn(columns=("id", "vectorId", "title", "insight"), fail_on={"ownerId": undefined_column()})
        with mock.patch.object(db, "transaction", fake_transaction(conn)):
            self.assertEqual(ctl._recent_sync(200, None), [])  # fell back to the unscoped (all-pool) read
            self.assertNotIn("ownerId", conn.statements[-1][0])
            before = len(conn.statements)
            with self.assertRaises(RuntimeError):
                ctl._recent_sync(200, USER_A)  # no unscoped fallback: that would compare a user's lesson with every other user's
            self.assertEqual(len(conn.statements) - before, 1)

    def test_claim_sync_still_names_no_lifecycle_column(self):
        self.assertNotIn("status", inspect.getsource(memory_tools._claim_sync))  # the pin test_memory_controller already holds



# ================================================================================================ 4. THE CONTROLLER
class WriteGateTests(unittest.TestCase):
    """decide_write with a stub for the duplicate window that returns each owner's own rows only, as the scoped SQL does."""

    def setUp(self):
        self.table = [{"owner": USER_B, "id": "row-b", "vectorId": "mem-b", "title": GOOD["title"], "insight": GOOD["insight"]}]
        self.asked: list = []
        for patcher in (mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(ctl, "_recent_sync", self._recent)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _recent(self, limit, owner_id=None):
        self.asked.append(owner_id)
        return [r for r in self.table if r["owner"] == owner_id]

    def gate(self, user_id, tier="pro", role="CAO"):
        return run(ctl.decide_write(role, GOOD["title"], GOOD["insight"], GOOD["context"], user_tier=tier, user_id=user_id))

    def test_another_users_identical_lesson_is_not_a_near_duplicate(self):
        decision = self.gate(USER_A)
        self.assertEqual(decision.action, "accept")  # B's near-identical row is not in A's window
        self.assertIsNone(decision.duplicate_of)
        self.assertEqual(self.asked, [USER_A])

    def test_the_users_own_near_duplicate_is_still_rejected(self):
        self.table.append({"owner": USER_A, "id": "row-a", "vectorId": "mem-a", "title": GOOD["title"], "insight": GOOD["insight"] + " today"})
        decision = self.gate(USER_A)
        self.assertEqual((decision.action, decision.duplicate_of, decision.reasons), ("reject", "row-a", ["near_duplicate"]))

    def test_the_pools_rows_are_compared_only_for_a_pool_write(self):
        self.table.append({"owner": None, "id": "row-pool", "vectorId": "mem-pool", "title": GOOD["title"], "insight": GOOD["insight"] + " today"})
        self.assertEqual(self.gate(USER_A).action, "accept")
        self.assertEqual(self.gate("pool", tier=None).duplicate_of, "row-pool")
        self.assertEqual(self.asked, [USER_A, None])

    def test_the_exact_repeat_check_uses_the_owners_own_vector_id(self):
        own = memory_tools.vector_id("CAO", GOOD["title"], GOOD["insight"], USER_A)
        self.table.append({"owner": USER_A, "id": "row-a", "vectorId": own, "title": GOOD["title"], "insight": GOOD["insight"]})
        decision = self.gate(USER_A)
        self.assertEqual(decision.action, "accept")  # an exact repeat is the claim's to answer, not a rejection here
        self.assertIn("exact_duplicate_handled_by_claim", decision.reasons)

    def test_no_signed_in_user_is_refused_on_a_per_user_tier(self):
        for tier in ("pro", "enterprise", "consultation"):
            for who in (None, "", "unknown", "pool"):
                decision = self.gate(who, tier=tier)
                self.assertEqual((decision.action, decision.reasons), ("reject", ["no_user"]), (tier, who))
        self.assertEqual(self.asked, [])  # refused before any database read

    def test_a_tier_that_cannot_use_memory_is_refused_for_its_tier_first(self):
        for tier in ("free", "platinum"):
            self.assertEqual(self.gate(None, tier=tier).reasons, ["tier"], tier)

    def test_no_user_is_still_allowed_with_no_tier_and_on_the_internal_tier_which_share_the_pool(self):
        self.assertEqual(self.gate(None, tier=None).action, "accept")  # a call that carries no tier behaves exactly as before
        self.assertEqual(self.gate("unknown", tier="internal").action, "accept")

    def test_the_internal_tier_writes_to_the_pool_whatever_user_id_it_carries(self):
        self.assertEqual(self.gate("founder_1", tier="internal").action, "accept")
        self.assertEqual(self.asked, [None])  # the pool's window, not founder_1's

    def test_the_ceo_role_is_a_person_and_is_not_blocked_by_a_missing_user(self):
        self.assertEqual(self.gate(None, tier="pro", role="CEO").action, "accept")

    def test_the_new_parameter_is_keyword_only_and_optional_so_every_old_call_is_unchanged(self):
        self.assertEqual(run(ctl.decide_write("CAO", GOOD["title"], GOOD["insight"], GOOD["context"])).action, "accept")
        parameter = inspect.signature(ctl.decide_write).parameters["user_id"]
        self.assertEqual((parameter.kind, parameter.default), (inspect.Parameter.KEYWORD_ONLY, None))


class ReadGateTests(unittest.TestCase):
    def test_a_known_user_reads_their_own_notes_and_the_pool(self):
        decision = ctl.decide_read("cao", QUERY, user_tier="pro", user_id=USER_A)
        self.assertEqual((decision.action, decision.scope), ("allow", "user+pool"))

    def test_no_user_reads_the_pool_only_it_is_not_blocked(self):
        for who in (None, "", "unknown", "pool"):
            decision = ctl.decide_read("cao", QUERY, user_tier="pro", user_id=who)
            self.assertEqual((decision.action, decision.scope), ("allow", "pool"), repr(who))

    def test_the_internal_tier_reads_the_pool(self):
        self.assertEqual(ctl.decide_read("cao", QUERY, user_tier="internal", user_id="founder_1").scope, "pool")

    def test_the_tier_and_relevance_gates_are_unchanged_by_the_user(self):
        self.assertEqual(ctl.decide_read("cao", QUERY, user_tier="free", user_id=USER_A).reasons, ["tier"])
        self.assertEqual(ctl.decide_read("cao", "hi", user_tier="pro", user_id=USER_A).reasons, ["no_query_words"])
        self.assertEqual(ctl.decide_read("cao", "hi", user_tier="pro", user_id=USER_A).scope, "")

    def test_the_old_calls_are_unchanged(self):
        self.assertEqual(ctl.decide_read("cao", QUERY).action, "allow")
        self.assertEqual(ctl.decide_read("cao", QUERY, "episodic").action, "allow")
        with self.assertRaises(TypeError):
            ctl.decide_read("cao", QUERY, "episodic", "pro", USER_A)  # both new arguments are keyword-only



# ================================================================================================ 5. THE TOOL PATH
def outcome(user_id=USER_A, tier="pro"):
    return SimpleNamespace(memory_saves=0, memory_searches=0, user_id=user_id, user_tier=tier)


class HandleBase(IsolationBase):
    def setUp(self):
        super().setUp()
        for patcher in (mock.patch.object(memory_tools, "switched_off", mock.AsyncMock(return_value=None)), mock.patch.object(ctl, "_log", mock.AsyncMock()),
                        mock.patch.object(ctl, "_recent_sync", return_value=[]), mock.patch.object(ctl, "_statuses_sync", lambda ids: {i: "active" for i in ids}),
                        mock.patch.object(ctl, "_epistemic_sync", lambda ids: {})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def tool(self, who, name, tier="pro", via=memory_tools, **args):
        with mock.patch.dict(os.environ, {ctl.MODE_ENV: "shadow"}):
            return run(via.handle("cao", name, args, outcome(who, tier)))


class ToolPathTests(HandleBase):
    def test_a_save_through_the_tool_belongs_to_the_outcomes_user(self):
        text, ok, _, _ = self.tool(USER_A, "save_memory", **NOTE)
        self.assertTrue(ok, text)
        self.assertEqual(list(self.rows.values()), [USER_A])
        self.assertEqual(next(iter(self.index.data["executive_memory"].values()))[1]["user_id"], USER_A)

    def test_user_b_searching_through_the_tool_gets_no_notes_from_user_a(self):
        self.tool(USER_A, "save_memory", **NOTE)
        text, ok, _, rows = self.tool(USER_B, "search_memory", query=QUERY)
        self.assertEqual((ok, rows), (True, 0), text)
        self.assertNotIn(NOTE["title"], text)
        _, ok, _, rows = self.tool(USER_A, "search_memory", query=QUERY)
        self.assertEqual((ok, rows), (True, 1))

    def test_a_user_id_the_model_puts_in_its_arguments_is_ignored(self):
        self.tool(USER_A, "save_memory", **NOTE)
        text, ok, _, rows = self.tool(USER_B, "search_memory", query=QUERY, user_id=USER_A)  # B's model tries to read A's memory
        self.assertEqual(rows, 0, text)
        self.tool(USER_B, "save_memory", **{**NOTE, "insight": NOTE["insight"] + " b's own", "user_id": USER_A, "owner_id": USER_A})  # and to save into A's
        self.assertEqual(sorted(self.rows.values()), [USER_A, USER_B])

    def test_the_pool_is_searchable_by_every_user_through_the_tool(self):
        run(memory_tools.save("CEO", NOTE["title"], NOTE["insight"], NOTE["context"], user_id="pool"))
        for who in (USER_A, USER_B, "unknown"):
            self.assertEqual(self.tool(who, "search_memory", query=QUERY)[3], 1, who)


    def test_with_no_signed_in_user_a_save_is_refused_on_a_per_user_tier_in_every_mode_and_writes_nothing(self):
        for mode in ("off", "shadow", "enforce"):
            for who in (None, "unknown", ""):
                with mock.patch.dict(os.environ, {ctl.MODE_ENV: mode}):
                    for via in (memory_tools, ctl):
                        text, ok, target, _ = run(via.handle("cao", "save_memory", dict(NOTE), outcome(who, "pro")))
                        self.assertEqual((ok, target), (False, "memory:save"), (mode, who, via.__name__))
                        self.assertTrue(text.startswith("Memory not saved"), text)
        self.assertEqual((self.rows, self.index.upserts, self.openai.inputs), ({}, [], []))

    def test_with_no_signed_in_user_a_search_still_works_over_the_pool(self):
        run(memory_tools.save("CEO", NOTE["title"], NOTE["insight"], NOTE["context"], user_id="pool"))
        text, ok, _, rows = self.tool("unknown", "search_memory", query=QUERY)
        self.assertEqual((ok, rows), (True, 1), text)

    def test_the_internal_tier_is_the_founders_console_and_shares_the_pool(self):
        text, ok, _, _ = self.tool("founder_1", "save_memory", tier="internal", **NOTE)
        self.assertTrue(ok, text)
        self.assertEqual(list(self.rows.values()), [None])
        self.assertEqual(next(iter(self.index.data["executive_memory"].values()))[1]["user_id"], "pool")
        self.assertEqual(self.tool("founder_2", "search_memory", tier="internal", query=QUERY)[3], 1)

    def test_an_outcome_with_no_user_or_tier_behaves_exactly_as_before(self):
        text, ok, _, _ = run(memory_tools.handle("cao", "save_memory", dict(NOTE), SimpleNamespace(memory_saves=0, memory_searches=0)))  # what every existing caller's tests pass
        self.assertTrue(ok, text)
        self.assertEqual(run(memory_tools.handle("cao", "search_memory", {"query": QUERY}, SimpleNamespace(memory_saves=0, memory_searches=0)))[3], 1)


class ControllerPathTests(HandleBase):
    def test_user_a_saves_user_b_searches_through_the_controller_and_gets_nothing(self):
        text, ok, _, _ = self.tool(USER_A, "save_memory", via=ctl, **NOTE)
        self.assertTrue(ok, text)
        _, ok, _, rows = self.tool(USER_B, "search_memory", via=ctl, query=QUERY)
        self.assertEqual((ok, rows), (True, 0))
        self.assertEqual(self.tool(USER_A, "search_memory", via=ctl, query=QUERY)[3], 1)

    def test_the_write_gates_duplicate_window_is_asked_for_the_callers_owner(self):
        recent = mock.Mock(return_value=[])
        with mock.patch.object(ctl, "_recent_sync", recent):
            self.tool(USER_A, "save_memory", via=ctl, **NOTE)
        recent.assert_called_once_with(ctl.POLICY["write"]["dedup_window"], USER_A)

    def test_the_decision_log_records_the_scope_of_a_read_not_a_user_id(self):
        log = mock.AsyncMock()
        with mock.patch.object(ctl, "_log", log):
            self.tool(USER_A, "search_memory", via=ctl, query=QUERY)
        entry = log.await_args.args[3]
        self.assertEqual(entry["scope"], "user+pool")
        self.assertNotIn(USER_A, repr(entry))  # the audit row carries no user id

    def test_enforce_mode_refuses_the_no_user_save_with_the_plain_reason(self):
        with mock.patch.dict(os.environ, {ctl.MODE_ENV: "enforce"}):
            text, ok, target, _ = run(ctl.handle("cao", "save_memory", dict(NOTE), outcome("unknown", "pro")))
        self.assertEqual((ok, target), (False, "memory:save"))
        self.assertTrue(text.startswith("Memory not saved"), text)



# ================================================================================================ 6. THE AGENTS HAND THE USER ON, AND THE SCHEMA DECLARES THE COLUMN
class AgentWiringTests(unittest.TestCase):
    @staticmethod
    def source(name):
        return (BACKEND_DIR / "app" / "agents" / name).read_text(encoding="utf-8")

    def test_the_cao_and_coo_already_put_the_user_on_the_tool_loops_outcome(self):
        for name in ("cao_agent.py", "coo_agent.py"):
            self.assertIn("user_tier=user_tier, user_id=user_id", self.source(name), name)

    def test_the_cmo_hands_its_user_to_the_tool_loop(self):
        self.assertIn('user_id=user_id, **({"user_tier": user_tier} if user_tier else {})', self.source("cmo_agent.py"))
        self.assertEqual(inspect.signature(cmo_agent._create_with_tools).parameters["user_id"].default, "")

    def test_the_ctos_memory_counters_carry_the_user_and_the_tier_the_controller_reads(self):
        source = self.source("cto_agent.py")
        self.assertIn("memory_counts = SimpleNamespace(memory_saves=0, memory_searches=0, user_tier=user_tier, user_id=user_id)", source)
        self.assertIn('user_id=user_id, **({"user_tier": user_tier} if user_tier else {})', source)

    def test_the_cso_scopes_its_search_to_its_user(self):
        searched = mock.AsyncMock(return_value=SimpleNamespace(ok=True, hits=[], message="", step="", reason=""))
        caller = SimpleNamespace(user_id=USER_A, user_tier="enterprise")
        with mock.patch.object(memory_tools, "search", searched), mock.patch.object(memory_tools, "switched_off", mock.AsyncMock(return_value=None)), \
                mock.patch.dict(os.environ, {ctl.MODE_ENV: "shadow"}):
            run(cso_agent._memory_block("ammonia is rising in the nursery tanks", caller))
        searched.assert_awaited_once_with("ammonia is rising in the nursery tanks", None, USER_A)

    def test_the_cso_with_no_user_searches_the_pool_only(self):
        searched = mock.AsyncMock(return_value=SimpleNamespace(ok=True, hits=[], message="", step="", reason=""))
        with mock.patch.object(memory_tools, "search", searched), mock.patch.object(memory_tools, "switched_off", mock.AsyncMock(return_value=None)):
            run(cso_agent._memory_block("ammonia is rising in the nursery tanks", SimpleNamespace(user_id="unknown", user_tier="enterprise")))
        self.assertIsNone(searched.await_args.args[2])

    def test_the_cso_puts_its_user_on_the_outcome(self):
        self.assertIn("exec_tools.ExecOutcome(AGENT_ID, user_tier=user_tier, user_id=who)", self.source("cso_agent.py"))  # B-079: the end user's tier rides on it too, for the memory tools

    def test_with_memory_and_handle_keep_the_signatures_they_stand_in_front_of(self):
        self.assertEqual(str(inspect.signature(ctl.with_memory)), str(inspect.signature(strategy_store.with_memory)))
        self.assertEqual(str(inspect.signature(ctl.handle)), str(inspect.signature(memory_tools.handle)))


class SchemaTests(unittest.TestCase):
    SCHEMA = BACKEND_DIR.parent / "frontend" / "prisma" / "schema.prisma"

    def model(self):
        return re.search(r"model ExecutiveMemory \{(.*?)\n\}", self.SCHEMA.read_text(encoding="utf-8"), re.S).group(1)

    def test_the_model_has_a_nullable_owner_and_an_index_on_it(self):
        self.assertRegex(self.model(), r"ownerId\s+String\?\s*\n")
        self.assertRegex(self.model(), r"@@index\(\[ownerId\]\)")
        self.assertRegex(self.model(), r"@@index\(\[role, status\]\)")  # the existing index is kept

    def test_the_sql_the_code_writes_names_the_same_column_the_schema_declares(self):
        self.assertIn('"ownerId"', inspect.getsource(memory_tools._claim_sync))
        self.assertIn('"ownerId"', inspect.getsource(ctl._recent_sync))


if __name__ == "__main__":
    unittest.main()

