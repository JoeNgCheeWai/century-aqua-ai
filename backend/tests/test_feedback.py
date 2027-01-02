"""
POST /api/feedback (app/api/feedback.py), the store behind it (app/governance/feedback_store.py) and memory/controller.calibrate_for_user_feedback: an end user's thumbs up or down on an
answer (Law 7, SYSTEM_MANUAL.md section 6.11).

    cd backend; python -m unittest tests.test_feedback

Groups. (1) the HTTP API with the store and the calibration replaced by fakes: the key gate, the user header, validation, the codes (201, 404, 409, 503), the canonical run_id, the comment
cleaned, and the proof that calibration runs AFTER the response is sent. (2) the calibration logic with the database replaced by a fake: who may be rated, which memories may move, the comment
as a memory, and that the CEO's path is unchanged. (3) the REAL local database (skipped unless it has the UserFeedback table and the memory columns; never Neon): one row per answer, 409
for the second, a race of eight requests with one winner, the scores moved once, only the pool and the rater's own memories, clamped at the limits, archived memories untouched.
Every row group 3 makes carries the TAG and is removed.
"""

import asyncio
import os
import sys
import unittest
import uuid
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.agents import memory_tools  # noqa: E402
from app.api import feedback as feedback_api  # noqa: E402
from app.governance import db, feedback_store  # noqa: E402
from app.main import app  # noqa: E402
from app.memory import controller as ctl  # noqa: E402
from tests.test_mission_control_api import LOCAL_URL, _sql  # noqa: E402

KEY = "cao-key-aaaaaaaa"
USER = "fb_user_1"
URL = "/api/feedback"
HEADERS = {"X-Internal-CAO-Key": KEY, "X-User-Id": USER}
SECRET = "sk-ant-api03-AbCdEf1234567890AbCdEf1234567890"


def env(**extra):
    return mock.patch.dict(os.environ, {"INTERNAL_CAO_KEY": KEY, **extra})


class Case(unittest.TestCase):
    """The API with the store and the calibration replaced: every call they get is kept in ``calls`` and ``scheduled``."""

    def setUp(self):
        self.calls, self.scheduled = [], []
        self.result = feedback_store.Recorded("created", "fid-1", "cao")

        async def record(run_id, rating, comment, user_id):
            self.calls.append((run_id, rating, comment, user_id))
            if isinstance(self.result, Exception):
                raise self.result
            return self.result

        async def calibrate(*args):
            self.scheduled.append(args)

        for patcher in (env(), mock.patch("builtins.print"), mock.patch.object(feedback_store, "record", record),
                        mock.patch.object(feedback_api.memory_controller, "calibrate_for_user_feedback", calibrate)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(app)

    def post(self, body=None, headers=HEADERS, **fields):
        return self.client.post(URL, json={"run_id": "7", "rating": "up", **fields} if body is None else body, headers=headers)

    def nothing_happened(self):
        self.assertEqual((self.calls, self.scheduled), ([], []))


class KeyGateTests(Case):
    def test_a_missing_or_wrong_key_is_401_and_nothing_is_stored(self):
        for headers in ({"X-User-Id": USER}, {**HEADERS, "X-Internal-CAO-Key": "wrong"}, {**HEADERS, "X-Internal-CAO-Key": ""}):
            self.assertEqual(self.post(headers=headers).status_code, 401, headers)
        self.nothing_happened()

    def test_the_key_is_checked_before_the_user_and_before_the_body(self):
        self.assertEqual(self.post(headers={}).status_code, 401)  # no key and no user: the key first
        self.assertEqual(self.post(body={"nonsense": 1}, headers={"X-User-Id": USER}).status_code, 401)  # an invalid body learns nothing without the key
        self.assertEqual(self.post(body={"nonsense": 1}, headers={**HEADERS, "X-Internal-CAO-Key": "wrong"}).status_code, 401)
        self.nothing_happened()

    def test_no_other_executives_key_opens_it(self):
        with env(INTERNAL_COO_KEY="coo-key", INTERNAL_CTO_KEY="cto-key", INTERNAL_ADMIN_KEY="admin-key"):
            for header, key in (("X-Internal-COO-Key", "coo-key"), ("X-Internal-CTO-Key", "cto-key"), ("X-Internal-Admin-Key", "admin-key")):
                self.assertEqual(self.post(headers={header: key, "X-User-Id": USER}).status_code, 401, header)
        self.nothing_happened()

    def test_with_no_key_on_the_server_it_is_503_and_fails_closed(self):
        with env(INTERNAL_CAO_KEY=""):
            self.assertEqual(self.post().status_code, 503)
            self.assertEqual(self.post(headers={"X-User-Id": USER}).status_code, 503)
        self.nothing_happened()


class UserHeaderTests(Case):
    def test_a_missing_or_unusable_user_is_400_and_nothing_is_stored(self):
        for user in (None, "", "unknown", "UNKNOWN", "pool", "Pool", " ", "bad id!", "x" * 101):
            headers = {"X-Internal-CAO-Key": KEY, **({} if user is None else {"X-User-Id": user})}
            self.assertEqual(self.post(headers=headers).status_code, 400, repr(user))
        self.nothing_happened()

    def test_the_store_gets_the_user_the_header_names(self):
        self.assertEqual(self.post(headers={**HEADERS, "X-User-Id": "someone.else@example.com"}).status_code, 201)
        self.assertEqual(self.calls[0][3], "someone.else@example.com")


class ValidationTests(Case):
    def test_a_missing_run_id_is_422(self):
        self.assertEqual(self.client.post(URL, json={"rating": "up"}, headers=HEADERS).status_code, 422)
        self.nothing_happened()

    def test_a_run_id_that_is_not_the_digits_of_an_audit_id_is_422(self):
        for bad in (None, "", " ", "abc", "1.5", "-3", "7; DROP TABLE x", "0x1f", "\u0663", "12345678901", True, 3.5, [], {}, ["7"]):
            self.assertEqual(self.post(run_id=bad).status_code, 422, repr(bad))
        self.nothing_happened()

    def test_the_rating_is_strictly_up_or_down(self):
        for bad in ("UP", "Up", "DOWN", "Down", "thumbs_up", "thumbs-up", "yes", "1", 1, 0, True, None, "", " up", "up ", "  down", ["up"], {"up": 1}):
            self.assertEqual(self.post(rating=bad).status_code, 422, repr(bad))
        self.assertEqual(self.client.post(URL, json={"run_id": "7"}, headers=HEADERS).status_code, 422)  # missing
        self.nothing_happened()

    def test_an_unknown_field_is_an_error_not_silently_dropped(self):
        for extra in ({"audit_id": 7}, {"user_id": "someone-else"}, {"Rating": "up"}):
            self.assertEqual(self.post(**extra).status_code, 422, extra)
        self.nothing_happened()

    def test_a_body_that_is_not_an_object_is_422(self):
        for body in ([], "up", 7, None):
            self.assertEqual(self.client.post(URL, json=body, headers=HEADERS).status_code, 422, repr(body))
        self.assertEqual(self.client.post(URL, content=b"not json", headers={**HEADERS, "Content-Type": "application/json"}).status_code, 422)
        self.assertEqual(self.client.post(URL, headers=HEADERS).status_code, 422)  # no body at all
        self.nothing_happened()

    def test_the_comment_has_a_limit_and_must_be_text(self):
        for bad in ("x" * 1001, 5, ["a"], {"a": 1}):
            self.assertEqual(self.post(comment=bad).status_code, 422, repr(bad)[:20])
        self.nothing_happened()
        self.assertEqual(self.post(comment="x" * 1000).status_code, 201)

    def test_a_422_never_echoes_the_comment_back(self):
        response = self.post(comment=SECRET + "y" * 1000)
        self.assertEqual(response.status_code, 422)
        self.assertNotIn(SECRET, response.text)


class RunIdTests(Case):
    def test_every_spelling_of_one_id_reaches_the_store_as_the_same_canonical_id(self):
        for spelling in ("7", " 7", "7 ", "07", "0007", 7):
            self.calls.clear()
            response = self.post(run_id=spelling)
            self.assertEqual(response.status_code, 201, repr(spelling))
            self.assertEqual((self.calls[0][0], response.json()["run_id"]), ("7", "7"), repr(spelling))  # so "07" cannot be a way round the one-per-answer rule


class ResponseTests(Case):
    def test_up_and_down_are_each_201_with_the_rating_and_the_id(self):
        for rating in ("up", "down"):
            self.result = feedback_store.Recorded("created", f"fid-{rating}", "cao")
            response = self.post(rating=rating, run_id="42")
            self.assertEqual(response.status_code, 201, rating)
            self.assertEqual(response.json(), {"status": "recorded", "feedback_id": f"fid-{rating}", "run_id": "42", "rating": rating})

    def test_a_duplicate_is_409_and_calibrates_nothing(self):
        self.result = feedback_store.Recorded("duplicate")
        self.assertEqual(self.post().status_code, 409)
        self.assertEqual(self.scheduled, [])  # the second rating of an answer never moves a score

    def test_an_answer_that_is_not_the_users_is_404_and_calibrates_nothing(self):
        self.result = feedback_store.Recorded("not_found")
        self.assertEqual(self.post().status_code, 404)
        self.assertEqual(self.scheduled, [])

    def test_the_store_being_unavailable_is_503_with_a_plain_reason_and_calibrates_nothing(self):
        for reason in ("database_not_configured", "migration_missing", "timeout", "database_error"):
            self.result = feedback_store.FeedbackUnavailable(reason)
            response = self.post()
            self.assertEqual(response.status_code, 503, reason)
            self.assertIn("unavailable", response.json()["detail"], reason)
        self.assertEqual(self.scheduled, [])


class CommentTests(Case):
    def test_the_comment_reaches_the_store_and_the_calibration_cleaned_of_secrets(self):
        self.assertEqual(self.post(comment=f"  too slow, my key is {SECRET}\x00 ok  ").status_code, 201)
        stored = self.calls[0][2]
        self.assertNotIn(SECRET, stored)
        self.assertNotIn("\x00", stored)
        self.assertTrue(stored.startswith("too slow") and stored.endswith("ok"))
        self.assertEqual(self.scheduled[0][3], stored)  # the memory step gets the same cleaned text the table holds

    def test_no_comment_or_a_blank_one_is_none(self):
        for comment in (None, "", "   ", "\n\t "):
            self.calls.clear()
            self.assertEqual(self.post(comment=comment).status_code, 201, repr(comment))
            self.assertIsNone(self.calls[0][2], repr(comment))

    def test_newlines_and_tabs_in_a_comment_are_kept(self):
        self.post(comment="line one\nline\ttwo")
        self.assertEqual(self.calls[0][2], "line one\nline\ttwo")


async def asgi_post(body: bytes, order: list):
    """Call the app directly and note WHEN the last byte of the response is sent, so it can be compared with when a background task runs."""
    sent = iter([{"type": "http.request", "body": body, "more_body": False}])
    disconnect = asyncio.Event()

    async def receive():
        try:
            return next(sent)
        except StopIteration:
            await disconnect.wait()
            return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.start":
            order.append(("status", message["status"]))
        elif message["type"] == "http.response.body" and not message.get("more_body"):
            order.append(("response_complete", None))

    headers = [(k.lower().encode(), v.encode()) for k, v in {**HEADERS, "content-type": "application/json"}.items()]
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "path": URL, "raw_path": URL.encode(), "query_string": b"", "headers": headers,
             "scheme": "http", "server": ("test", 80), "client": ("test", 1), "root_path": ""}
    await app(scope, receive, send)


class AfterTheResponseTests(Case):
    def test_calibration_is_given_the_winners_facts_exactly_once(self):
        self.assertEqual(self.post(run_id="09", rating="down", comment="wrong number").status_code, 201)
        self.assertEqual(self.scheduled, [(9, "down", USER, "wrong number")])

    def test_calibration_starts_only_after_the_whole_response_has_been_sent(self):
        """The order of events, not a timing: the body is complete BEFORE calibration starts, and calibration can still be running when the response is done."""
        order = []

        async def slow(*args):
            order.append(("calibration_start", None))
            await asyncio.sleep(0.2)
            order.append(("calibration_end", None))

        with mock.patch.object(feedback_api.memory_controller, "calibrate_for_user_feedback", slow):
            asyncio.run(asgi_post(b'{"run_id": "7", "rating": "up"}', order))
        self.assertEqual([name for name, _ in order], ["status", "response_complete", "calibration_start", "calibration_end"])
        self.assertEqual(order[0], ("status", 201))

    def test_a_calibration_that_explodes_cannot_change_a_response_already_sent(self):
        order = []

        async def boom(*args):
            raise RuntimeError("the memory layer is down")

        with mock.patch.object(feedback_api.memory_controller, "calibrate_for_user_feedback", boom):
            try:
                asyncio.run(asgi_post(b'{"run_id": "7", "rating": "up"}', order))
            except RuntimeError:
                pass  # Starlette re-raises a background task's error AFTER the response: the 201 is already out
        self.assertEqual([name for name, _ in order][:2], ["status", "response_complete"])
        self.assertEqual(order[0], ("status", 201))


# ================================================================================================ 2. THE CALIBRATION LOGIC (database replaced by a fake)
QUESTION = "dissolved oxygen threshold aeration shrimp ponds before sunrise"
BEARS = {"vectorId": "mem-" + "a" * 32, "title": "Dissolved oxygen threshold", "insight": "aeration shrimp"}
BEARS_TOO = {"vectorId": "mem-" + "b" * 32, "title": "Dissolved oxygen", "insight": "aeration shrimp ponds sunrise feed"}  # covers less of itself: ranked after BEARS
UNRELATED = {"vectorId": "mem-" + "c" * 32, "title": "Vaccine schedule", "insight": "tilapia lake virus screening"}


def audit(agent="cao", user=USER, query=QUESTION):
    return {"agentId": agent, "userId": user, "query": query}


class CalibrationCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.row, self.memories, self.db_calls, self.moved, self.saved = audit(), [BEARS, BEARS_TOO, UNRELATED], [], [], []
        self.db_error = None
        self.off = None

        async def run(function, *args, **kwargs):
            self.db_calls.append((function.__name__, args))
            if self.db_error:
                raise self.db_error
            return self.row, self.memories

        async def calibrate(signature, outcome, actor="ai_calibration", *, audit_id=None):
            self.moved.append((signature, outcome, actor, audit_id))
            return {"ok": True, "from": 0, "to": 1 if outcome == "approved" else -1, "changed": True}

        async def save(role, title, insight, context="", **kwargs):
            self.saved.append((role, title, insight, context, kwargs))
            return memory_tools.SaveResult("saved", "ok", "mem-x")

        async def switched_off(role):
            return self.off

        for patcher in (mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(db, "run", run), mock.patch.object(ctl, "calibrate", calibrate),
                        mock.patch.object(memory_tools, "save", save), mock.patch.object(memory_tools, "switched_off", switched_off)):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def feedback(self, rating="up", user=USER, comment=None, audit_id=7):
        return await ctl.calibrate_for_user_feedback(audit_id, rating, user, comment)


class WhoMayBeRatedTests(CalibrationCase):
    async def test_a_bad_rating_or_a_nobody_user_reaches_neither_the_database_nor_a_score(self):
        for rating, user in (("UP", USER), ("sideways", USER), (None, USER), (5, USER), ("up", "unknown"), ("up", "pool"), ("up", ""), ("up", None), ("down", " POOL ")):
            result = await self.feedback(rating, user)
            self.assertFalse(result["ok"], (rating, user))
            self.assertIn(result["reason"], ("bad_rating", "no_user"))
        self.assertEqual((self.db_calls, self.moved, self.saved), ([], [], []))

    async def test_an_answer_that_is_not_found_or_not_the_users_moves_nothing(self):
        self.row = None
        self.assertEqual((await self.feedback())["reason"], "not_found")
        self.row = audit(user="someone_else")
        result = await self.feedback(comment="this was really quite wrong")
        self.assertEqual((result["ok"], result["reason"], result["matched"]), (False, "not_owner", []))
        self.assertEqual((self.moved, self.saved), ([], []))  # not even the comment is kept as a memory

    async def test_no_database_is_a_quiet_no_op(self):
        with mock.patch.object(db, "is_configured", return_value=False):
            self.assertEqual((await self.feedback())["reason"], "database_not_configured")
        self.assertEqual(self.db_calls, [])

    async def test_the_query_is_asked_for_this_user_and_the_policy_candidate_limit(self):
        await self.feedback()
        self.assertEqual(self.db_calls[0], ("_feedback_rows_sync", (7, USER, ctl.POLICY["calibration"]["candidates"])))


class WhichMemoriesMoveTests(CalibrationCase):
    async def test_up_is_an_approval_and_down_a_rejection_on_the_memories_the_question_covers(self):
        up = await self.feedback("up")
        self.assertEqual((up["ok"], up["matched"]), (True, [BEARS["vectorId"], BEARS_TOO["vectorId"]]))  # best coverage first; the unrelated one never
        self.assertEqual([(m[1], m[2], m[3]) for m in self.moved], [("approved", "user_feedback", 7)] * 2)
        self.moved.clear()
        down = await self.feedback("down")
        self.assertEqual([m[1] for m in self.moved], ["rejected"] * 2)
        self.assertEqual([m["to"] for m in down["moved"]], [-1, -1])

    async def test_the_actor_is_not_the_ceos_so_the_two_sources_can_be_counted_apart(self):
        await self.feedback()
        self.assertNotEqual(self.moved[0][2], "ai_calibration")
        self.assertTrue(self.moved[0][2].startswith("user_feedback"))

    async def test_a_question_nothing_bears_on_is_ok_with_nothing_moved(self):
        self.row = audit(query="what is the weather like today")
        result = await self.feedback()
        self.assertEqual((result["ok"], result["matched"], result["moved"], self.moved), (True, [], [], []))

    async def test_at_most_max_memories_move(self):
        self.memories = [{"vectorId": f"mem-{i:032x}", "title": "Dissolved oxygen threshold", "insight": "aeration shrimp"} for i in range(8)]
        result = await self.feedback()
        self.assertEqual(len(result["matched"]), ctl.POLICY["calibration"]["max_memories"])

    async def test_a_missing_calibration_column_is_reported_and_stops(self):
        async def missing(signature, outcome, actor="x", *, audit_id=None):
            return {"ok": False, "reason": "calibration_column_missing"}

        with mock.patch.object(ctl, "calibrate", missing):
            result = await self.feedback()
        self.assertEqual((result["ok"], result["reason"], result["moved"]), (False, "calibration_column_missing", []))

    async def test_it_never_raises_on_a_timeout_or_a_database_error(self):
        for error, reason in ((asyncio.TimeoutError(), "timeout"), (RuntimeError("boom"), "database_error")):
            self.db_error = error
            result = await self.feedback(comment="a perfectly fine comment")
            self.assertEqual((result["ok"], result["reason"]), (False, reason))
        self.assertEqual((self.moved, self.saved), ([], []))


class CommentMemoryTests(CalibrationCase):
    async def test_a_comment_is_kept_as_a_memory_of_the_users_own(self):
        result = await self.feedback("down", comment="The threshold you gave is wrong for brackish water")
        self.assertEqual(result["comment_memory"], "saved")
        role, title, insight, context, kwargs = self.saved[0]
        self.assertEqual((role, insight), ("CAO", "The threshold you gave is wrong for brackish water"))
        self.assertEqual((kwargs["user_id"], kwargs["source_type"], kwargs["source_id"]), (USER, "user_interaction", "feedback-7"))  # the USER's, never the shared pool
        self.assertIn("thumbs down", title)
        self.assertIn("dissolved oxygen", context)  # says what the answer was about

    async def test_no_comment_saves_no_memory(self):
        for comment in (None, "", "   "):
            self.saved.clear()
            self.assertEqual((await self.feedback(comment=comment))["comment_memory"], "no_comment")
            self.assertEqual(self.saved, [])

    async def test_a_comment_too_short_to_mean_anything_is_not_made_a_memory(self):
        self.assertEqual((await self.feedback(comment="bad"))["comment_memory"], "too_short")
        self.assertEqual(self.saved, [])

    async def test_an_agent_with_no_memory_role_keeps_the_comment_in_the_table_only(self):
        self.row = audit(agent="cos")
        self.assertEqual((await self.feedback(comment="this advice was not useful at all"))["comment_memory"], "role_not_supported")
        self.assertEqual(self.saved, [])

    async def test_a_switched_off_agent_keeps_no_memory(self):
        self.off = memory_tools.SWITCHED_OFF
        self.assertEqual((await self.feedback(comment="this advice was not useful at all"))["comment_memory"], "switched_off")
        self.assertEqual(self.saved, [])

    async def test_a_failing_save_is_reported_not_raised_and_the_scores_still_moved(self):
        async def broken(*args, **kwargs):
            raise RuntimeError("pinecone is down")

        with mock.patch.object(memory_tools, "save", broken):
            result = await self.feedback(comment="this advice was not useful at all")
        self.assertEqual((result["ok"], result["comment_memory"], len(result["moved"])), (True, "failed", 2))


class CeoPathUnchangedTests(unittest.IsolatedAsyncioTestCase):
    """calibrate_for_audit (the CEO's approvals) behaves exactly as before: the feedback work added a sibling and touched nothing in it."""

    def setUp(self):
        self.row, self.moved = {"agentId": "cto", "query": "q", "humanAction": "Approved",
                                "authorizationRequest": {"action_summary": QUESTION, "impact": "aeration shrimp"}}, []

        async def run(function, *args, **kwargs):
            return self.row, [BEARS]

        async def calibrate(signature, outcome, actor="ai_calibration", *, audit_id=None):
            self.moved.append((signature, outcome, actor, audit_id))
            return {"ok": True, "from": 0, "to": 1, "changed": True}

        for patcher in (mock.patch.object(db, "is_configured", return_value=True), mock.patch.object(db, "run", run), mock.patch.object(ctl, "calibrate", calibrate)):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_an_approved_decision_still_moves_the_memory_under_the_ceos_actor(self):
        self.row["agentId"] = "cao"
        result = await ctl.calibrate_for_audit(7, "approved", "the-ceo")
        self.assertEqual((result["ok"], result["matched"], self.moved), (True, [BEARS["vectorId"]], [(BEARS["vectorId"], "approved", "ai_calibration:the-ceo", 7)]))

    async def test_it_still_refuses_a_decision_that_was_not_made(self):
        self.row["humanAction"] = "Pending"  # a chat answer's row: NOT a decision, which is exactly why user feedback needed a sibling method
        refused = await ctl.calibrate_for_audit(7, "approved", "the-ceo")
        self.assertEqual((refused["ok"], refused["reason"], self.moved), (False, "decision_mismatch", []))

    def test_the_two_paths_use_the_same_outcomes(self):
        self.assertEqual(ctl.OUTCOMES, {"approved": 1, "rejected": -1})
        self.assertEqual(ctl.FEEDBACK_OUTCOME, {"up": "approved", "down": "rejected"})
        self.assertEqual(set(ctl.FEEDBACK_OUTCOME.values()), set(ctl.OUTCOMES))


# ================================================================================================ 3. THE REAL LOCAL DATABASE (never Neon)
TAG = "fbtest"  # the userId / query prefix of every row group 3 makes, so cleanup is exact
RIVAL = TAG + "_rival"


def _ready():
    """The LOCAL database is reachable and has the UserFeedback table AND the memory columns this group uses."""
    if not LOCAL_URL:
        return False
    with mock.patch.dict(os.environ, {"GOVERNANCE_DATABASE_URL": LOCAL_URL}):
        try:
            _sql('SELECT "runId","rating","comment","userId","createdAt" FROM "UserFeedback" LIMIT 1')
            _sql('SELECT "calibrationScore","status","ownerId" FROM "ExecutiveMemory" LIMIT 1')
            return True
        except Exception:
            return False


REAL_DB = _ready()
NEEDS_DB = "needs the LOCAL database with the add_user_feedback, add_executive_memory_calibration_score and memory status/owner migrations applied. It never runs against Neon."


def _cleanup():
    _sql('DELETE FROM "UserFeedback" WHERE "userId" LIKE %s', (TAG + "%",))
    _sql('DELETE FROM "AdminAuditLog" WHERE "actorId" = %s AND "targetType" = %s AND "targetId" IN (SELECT "vectorId" FROM "ExecutiveMemory" WHERE "title" LIKE %s)',
         ("user_feedback", "ExecutiveMemory", TAG + "%"))
    _sql('DELETE FROM "ExecutiveMemory" WHERE "title" LIKE %s', (TAG + "%",))
    _sql('DELETE FROM "AgentAuditLog" WHERE "userId" LIKE %s', (TAG + "%",))


def _answer(user=TAG, agent="cao", query=TAG + " " + QUESTION):
    return _sql('INSERT INTO "AgentAuditLog" ("agentId","userId","query","response","constitutionalScore","sourcesCited","reasoningChain") '
                "VALUES (%s,%s,%s,'resp',90,CAST('{}' AS text[]),CAST('{}' AS text[])) RETURNING \"id\"", (agent, user, query))[0]["id"]


def _memory(title=TAG + " Dissolved oxygen threshold", insight="aeration shrimp", role="CAO", status="active", owner=None, score=0):
    vector = "mem-" + uuid.uuid4().hex
    _sql('INSERT INTO "ExecutiveMemory" ("id","vectorId","role","title","insight","status","ownerId","calibrationScore") VALUES (%s,%s,%s,%s,%s,%s,%s,%s)',
         (str(uuid.uuid4()), vector, role, title, insight, status, owner, score))
    return vector


def _score(vector):
    return _sql('SELECT "calibrationScore" FROM "ExecutiveMemory" WHERE "vectorId" = %s', (vector,))[0]["calibrationScore"]


def _feedback_rows(user=TAG):
    return _sql('SELECT "runId","rating","comment","userId" FROM "UserFeedback" WHERE "userId" = %s ORDER BY "createdAt"', (user,))


@unittest.skipUnless(REAL_DB, NEEDS_DB)
class RealDbCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.kept = []  # the comment memories the code tried to save

        async def save(role, title, insight, context="", **kwargs):
            self.kept.append((role, title, insight, kwargs))
            return memory_tools.SaveResult("saved", "ok", "mem-fake")

        async def never_reached(*args, **kwargs):
            raise AssertionError("a test reached OpenAI or Pinecone")

        # The LOCAL database only (never Neon), and NEVER the network: saving a memory embeds text with OpenAI and writes to Pinecone, so the save is replaced here, and the two clients
        # under it are made to fail loudly in case anything calls them another way.
        for patcher in (mock.patch("builtins.print"), mock.patch.dict(os.environ, {"GOVERNANCE_DATABASE_URL": LOCAL_URL, "INTERNAL_CAO_KEY": KEY}),
                        mock.patch.object(memory_tools, "save", save), mock.patch.object(memory_tools.embeddings, "generate_embedding", never_reached),
                        mock.patch.object(memory_tools.vector_db, "upsert_chunks", never_reached)):
            patcher.start()
            self.addCleanup(patcher.stop)
        _cleanup()
        self.addCleanup(_cleanup)
        self.headers = {"X-Internal-CAO-Key": KEY, "X-User-Id": TAG}

    async def post(self, run_id, rating="up", comment=None, headers=None):
        body = {"run_id": str(run_id), "rating": rating, **({} if comment is None else {"comment": comment})}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            return await client.post(URL, json=body, headers=headers or self.headers)


class RealStoreTests(RealDbCase):
    async def test_one_row_per_answer_and_a_second_is_a_409_that_changes_nothing(self):
        answer = _answer()
        first = await self.post(answer, "up", "first thoughts")
        self.assertEqual(first.status_code, 201, first.text)
        second = await self.post(answer, "down", "changed my mind")
        self.assertEqual(second.status_code, 409)
        rows = _feedback_rows()
        self.assertEqual([(r["runId"], r["rating"], r["comment"]) for r in rows], [(str(answer), "UP", "first thoughts")])  # the first one stands

    async def test_the_same_answer_spelled_another_way_is_still_the_same_answer(self):
        answer = _answer()
        self.assertEqual((await self.post(answer)).status_code, 201)
        for spelling in (f"0{answer}", f" {answer} "):
            self.assertEqual((await self.post(spelling)).status_code, 409, spelling)
        self.assertEqual(len(_feedback_rows()), 1)

    async def test_an_answer_that_does_not_exist_or_is_not_the_users_is_the_same_404(self):
        theirs = _answer(user=RIVAL)
        missing = _sql('SELECT COALESCE(MAX("id"),0) + 1000 AS n FROM "AgentAuditLog"')[0]["n"]
        self.assertEqual((await self.post(theirs)).status_code, 404)
        self.assertEqual((await self.post(missing)).status_code, 404)
        self.assertEqual((await self.post("2147483647")).status_code, 404)
        self.assertEqual((_feedback_rows(), _feedback_rows(RIVAL)), ([], []))  # nothing was written for anybody

    async def test_a_strangers_attempt_leaves_no_row_behind_to_lock_the_real_owner_out(self):
        theirs = _answer(user=RIVAL)
        self.assertEqual((await self.post(theirs)).status_code, 404)
        owner = await self.post(theirs, headers={"X-Internal-CAO-Key": KEY, "X-User-Id": RIVAL})
        self.assertEqual(owner.status_code, 201)

    async def test_eight_racing_requests_for_one_answer_have_exactly_one_winner(self):
        answer = _answer()
        responses = await asyncio.gather(*[self.post(answer, "up" if i % 2 else "down", f"racer {i}") for i in range(8)])
        self.assertEqual(sorted(r.status_code for r in responses), [201] + [409] * 7)
        self.assertEqual(len(_feedback_rows()), 1)

    async def test_a_comment_with_a_key_in_it_is_stored_masked(self):
        answer = _answer()
        self.assertEqual((await self.post(answer, "down", f"wrong, and my key is {SECRET}")).status_code, 201)
        self.assertNotIn(SECRET, _feedback_rows()[0]["comment"])
        for _ in range(50):  # the background task keeps the comment as a memory of the user's own, after the response
            if self.kept:
                break
            await asyncio.sleep(0.05)
        self.assertEqual(len(self.kept), 1)
        self.assertNotIn(SECRET, self.kept[0][2])  # the memory holds the masked text too
        self.assertEqual(self.kept[0][3]["user_id"], TAG)

    async def test_the_database_itself_refuses_a_second_row_and_a_bad_rating(self):
        answer = _answer()
        await self.post(answer)
        insert = 'INSERT INTO "UserFeedback" ("id","runId","rating","userId") VALUES (%s,%s,CAST(%s AS "FeedbackRating"),%s)'
        with self.assertRaises(Exception):
            _sql(insert, (str(uuid.uuid4()), str(answer), "DOWN", TAG))  # the unique runId, not just the endpoint, keeps it to one
        with self.assertRaises(Exception):
            _sql(insert, (str(uuid.uuid4()), "99999", "SIDEWAYS", TAG))  # the enum, not just the endpoint, keeps the rating to up or down


class RealCalibrationTests(RealDbCase):
    async def settle(self, answer, rating="up", comment=None, user=TAG):
        """What the background task does, run directly and awaited, so a test can look at the scores afterwards."""
        return await ctl.calibrate_for_user_feedback(answer, rating, user, comment)

    async def test_up_adds_one_and_down_takes_one_from_the_pool_memory_the_question_covers(self):
        pool = _memory()
        answer = _answer()
        self.assertEqual((await self.settle(answer, "up"))["moved"][0]["to"], 1)
        self.assertEqual(_score(pool), 1)
        self.assertEqual((await self.settle(answer, "down"))["moved"][0]["to"], 0)
        self.assertEqual(_score(pool), 0)

    async def test_the_whole_path_over_http_moves_the_score_once_and_writes_one_audit_row(self):
        pool = _memory()
        answer = _answer()
        self.assertEqual((await self.post(answer, "down")).status_code, 201)
        for _ in range(50):  # the background task runs after the 201; give it a moment
            if _score(pool) != 0:
                break
            await asyncio.sleep(0.05)
        self.assertEqual(_score(pool), -1)
        self.assertEqual((await self.post(answer, "down")).status_code, 409)
        await asyncio.sleep(0.3)
        self.assertEqual(_score(pool), -1)  # the 409 moved nothing
        rows = _sql('SELECT "details" FROM "AdminAuditLog" WHERE "action" = %s AND "actorId" = %s AND "targetId" = %s', ("memory_calibration", "user_feedback", pool))
        self.assertEqual(len(rows), 1)

    async def test_the_users_own_memory_moves_and_another_users_never_does(self):
        mine, theirs, pool = _memory(owner=TAG), _memory(owner=RIVAL), _memory()
        await self.settle(_answer(), "down")
        self.assertEqual((_score(mine), _score(pool), _score(theirs)), (-1, -1, 0))  # the rival's private memory is out of reach

    async def test_a_rivals_feedback_on_their_own_answer_cannot_reach_my_memory(self):
        mine = _memory(owner=TAG)
        await self.settle(_answer(user=RIVAL), "down", user=RIVAL)
        self.assertEqual(_score(mine), 0)

    async def test_rating_an_answer_given_to_somebody_else_moves_nothing(self):
        pool = _memory()
        result = await self.settle(_answer(user=RIVAL), "down", user=TAG)
        self.assertEqual((result["reason"], _score(pool)), ("not_owner", 0))

    async def test_only_active_memories_of_the_answering_agents_role_move(self):
        archived, held, other_role, live = _memory(status="archived"), _memory(status="probation"), _memory(role="COO"), _memory()
        await self.settle(_answer(agent="cao"), "up")
        self.assertEqual((_score(archived), _score(held), _score(other_role), _score(live)), (0, 0, 0, 1))

    async def test_an_unrelated_memory_does_not_move(self):
        unrelated = _memory(title=TAG + " Vaccine schedule", insight="tilapia lake virus screening")
        await self.settle(_answer(), "up")
        self.assertEqual(_score(unrelated), 0)

    async def test_the_score_is_clamped_at_the_policy_limits(self):
        top, bottom = _memory(score=ctl.POLICY["calibration"]["max"]), _memory(score=ctl.POLICY["calibration"]["min"])
        await self.settle(_answer(), "up")
        self.assertEqual(_score(top), ctl.POLICY["calibration"]["max"])
        await self.settle(_answer(), "down")
        self.assertEqual(_score(bottom), ctl.POLICY["calibration"]["min"])

    async def test_a_feedback_move_is_on_the_audit_log_under_its_own_actor_not_the_ceos(self):
        pool = _memory()
        await self.settle(_answer(), "up")
        actors = {r["actorId"] for r in _sql('SELECT "actorId" FROM "AdminAuditLog" WHERE "action" = %s AND "targetId" = %s', ("memory_calibration", pool))}
        self.assertEqual(actors, {"user_feedback"})
