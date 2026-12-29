"""
THE /decision ENDPOINT CONTRACT (POST /api/boardroom/{id}/decision, SYSTEM_MANUAL 8.19): a missing X-User-Id says where to send it.

    cd backend; python -m unittest tests.test_decision_contract

No network, no database, no model (the boardroom harness of tests/test_boardroom.py). PROVEN: an ABSENT X-User-Id is a 400 whose body names the header and says it is not read from the body; a user_id in the
body does not stand in for it; a WRONG owner is still a 404 (the security behaviour: another user's job looks like one that does not exist); a missing or wrong boardroom key is still a 401 and learns nothing
about the header; a malformed id keeps the shared require_actor message; every response code of the contract. NOT PROVEN: how a client renders the body.
"""

import contextlib
import io
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.api import boardroom  # noqa: E402
from app.orchestration import authority as au  # noqa: E402
from tests.test_boardroom import BOARD, BoardroomBase, verdict  # noqa: E402

SWITCH = au.ENABLE_ENV
EXPECTED = {"error": "missing_user_id", "message": "Send the job owner's user_id in the X-User-Id HTTP header, not in the request body."}
OWNER = {**BOARD, "X-User-Id": "user-1"}


class TheDecisionContractTests(BoardroomBase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(os.environ, {SWITCH: "true"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.gate_text = verdict(False, [{"type": "faithfulness", "detail": "an invented figure"}], "Not faithful.")

    async def waiting(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return await self.run_session()

    async def decide(self, job_id, body=None, headers=None):
        with contextlib.redirect_stdout(io.StringIO()):
            return await self.http.post(f"/api/boardroom/{job_id}/decision", json=body if body is not None else {"decision": "accept"}, headers=headers if headers is not None else OWNER)

    async def test_a_missing_user_id_header_is_a_400_that_says_to_use_the_header_not_the_body(self):
        job_id = await self.waiting()
        response = await self.decide(job_id, headers=BOARD)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {"detail": EXPECTED})  # FastAPI wraps an HTTPException detail: the repo's shape for every structured error (402, donations)
        self.assertEqual(response.json()["detail"]["error"], "missing_user_id")
        self.assertIn("X-User-Id HTTP header", response.json()["detail"]["message"])
        self.assertIn("not in the request body", response.json()["detail"]["message"])

    async def test_a_user_id_in_the_body_does_not_stand_in_for_the_header(self):
        job_id = await self.waiting()
        response = await self.decide(job_id, body={"decision": "accept", "user_id": "user-1"}, headers=BOARD)
        self.assertEqual((response.status_code, response.json()["detail"]["error"]), (400, "missing_user_id"))
        self.assertEqual(boardroom.boardroom_jobs[job_id].status, "pending_approval")  # nothing was decided

    async def test_an_empty_header_is_the_same_as_an_absent_one(self):
        job_id = await self.waiting()
        response = await self.decide(job_id, headers={**BOARD, "X-User-Id": ""})
        self.assertEqual((response.status_code, response.json()["detail"]["error"]), (400, "missing_user_id"))

    async def test_a_wrong_owner_is_still_a_404_not_a_400(self):
        job_id = await self.waiting()
        response = await self.decide(job_id, headers={**BOARD, "X-User-Id": "someone-else"})
        self.assertEqual((response.status_code, response.json()["detail"]), (404, "No such boardroom job."))
        self.assertEqual(boardroom.boardroom_jobs[job_id].status, "pending_approval")
    async def test_an_unknown_job_and_a_foreign_one_look_alike(self):
        foreign = await self.decide(await self.waiting(), headers={**BOARD, "X-User-Id": "someone-else"})
        missing = await self.decide("00000000-0000-4000-8000-000000000000")
        self.assertEqual((foreign.status_code, foreign.json()), (missing.status_code, missing.json()))

    async def test_a_missing_or_wrong_boardroom_key_is_a_401_and_never_reveals_the_header_hint(self):
        job_id = await self.waiting()
        for headers in ({}, {"X-User-Id": "user-1"}, {"X-Internal-Boardroom-Key": "wrong", "X-User-Id": "user-1"}):
            response = await self.decide(job_id, headers=headers)
            self.assertEqual(response.status_code, 401, headers)
            self.assertNotIn("missing_user_id", response.text)

    async def test_a_malformed_user_id_keeps_the_shared_require_actor_message(self):
        job_id = await self.waiting()
        response = await self.decide(job_id, headers={**BOARD, "X-User-Id": "bad id with spaces!"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"], "X-User-Id header has an invalid format.")

    async def test_the_documented_success_and_the_other_response_codes(self):
        job_id = await self.waiting()
        self.assertEqual((await self.decide(job_id, body={"decision": "approve"})).status_code, 422)  # invalid decision word
        ok = await self.decide(job_id, body={"decision": "accept", "comment": "Looks right."})
        self.assertEqual((ok.status_code, ok.json()["status"], ok.json()["decision"]), (200, "approved", "accepted"))
        self.assertEqual((await self.decide(job_id)).status_code, 409)  # already decided

    async def test_the_comment_limit_is_one_thousand_characters(self):
        job_id = await self.waiting()
        self.assertEqual((await self.decide(job_id, body={"decision": "refine", "comment": "x" * 1001})).status_code, 422)
        self.assertEqual((await self.decide(job_id, body={"decision": "refine", "comment": "x" * 1000})).status_code, 200)

    async def test_with_the_switch_off_the_endpoint_is_a_404_before_any_header_is_looked_at(self):
        job_id = await self.waiting()
        with mock.patch.dict(os.environ, {SWITCH: "false"}):
            response = await self.decide(job_id, headers=BOARD)
        self.assertEqual(response.status_code, 404)
        self.assertNotIn("missing_user_id", response.text)

    async def test_the_message_constant_is_what_the_task_specified(self):
        self.assertEqual(boardroom.MISSING_USER_ID, EXPECTED)


if __name__ == "__main__":
    unittest.main()
