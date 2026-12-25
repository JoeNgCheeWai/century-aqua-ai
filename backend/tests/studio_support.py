"""
Shared pieces for tests/test_studio.py: the scripted Anthropic client and the base TestCase (the sample data is in studio_sample.py).

What runs FOR REAL in the studio tests: the planner's validation, every chapter prompt, the cost estimate and the budget stop, the orchestration ledger, matplotlib, pandas, python-docx, ReportLab, the file
store and the HTTP routes (through a real FastAPI app). What is SCRIPTED: the Anthropic client, the database (the audit writer is replaced by a recorder) and the boardroom's job (a real Job object placed
in the real boardroom registry). No network, no model, no database.
"""

import os
import shutil
import sys
import tempfile
import unittest
import warnings
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

warnings.filterwarnings("ignore", category=FutureWarning)

from app.api import boardroom  # noqa: E402
from app.studio import audit, common, cost, llm, outline_schema, pipeline, registry, report_storage  # noqa: E402
from tests.studio_sample import QUESTION, SOURCE, chapter_text, outline_json  # noqa: E402

KEY = "studio-key-for-tests"
HEADERS = {"X-Internal-Studio-Key": KEY}


class FakeModel:
    """The Anthropic client: answers from the system prompt. The outline (the planner's SYSTEM) gets ``outline``; a chapter gets text. Every request is recorded."""

    def __init__(self, outline=None, fail_chapters=(), truncate_chapters=(), empty_chapters=(), fail_outline=False, tokens=(1500, 700)):
        self.outline = outline if outline is not None else outline_json()
        self.fail_chapters, self.truncate_chapters, self.empty_chapters = set(fail_chapters), set(truncate_chapters), set(empty_chapters)
        self.fail_outline, self.tokens, self.calls = fail_outline, tokens, []
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kw):
        user = kw["messages"][0]["content"]
        kind = "outline" if kw["system"] == outline_schema.SYSTEM else "chapter"
        number = int(user.split("Chapter ")[1].split(" of")[0]) if kind == "chapter" else 0
        self.calls.append({"kind": kind, "number": number, "system": kw["system"], "user": user, "max_tokens": kw["max_tokens"], "model": kw["model"]})
        if kind == "outline":
            if self.fail_outline:
                raise RuntimeError("SECRET provider outage")
            text, stop = self.outline, "end_turn"
        elif number in self.fail_chapters:
            raise RuntimeError("SECRET provider outage")
        elif number in self.empty_chapters:
            text, stop = "   ", "end_turn"
        else:
            title = user.split(f"Chapter {number} of")[1].split(": ", 1)[1].split("\n")[0]
            text, stop = chapter_text(title), "max_tokens" if number in self.truncate_chapters else "end_turn"
        usage = SimpleNamespace(input_tokens=self.tokens[0], output_tokens=self.tokens[1])
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason=stop, usage=usage)

    def of(self, kind):
        return [c for c in self.calls if c["kind"] == kind]


class StudioCase(unittest.IsolatedAsyncioTestCase):
    """A temp report folder, the studio switched on, an in-memory audit and a scripted model; all undone afterwards."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="studio_test_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.audits = []
        self.model = FakeModel()
        env = {"ENABLE_DEEPAQUA_STUDIO": "true", "STUDIO_MAX_COST": "", "STUDIO_REPORTS_DIR": self.tmp, "STUDIO_DEFAULT_REPORT_TYPE": "", "INTERNAL_STUDIO_KEY": KEY,
               "ENABLE_ORCHESTRATION_COST_TRACKING": "", "ENABLE_IMMUNE_SYSTEM": ""}

        async def fake_record(action, report_id, details):
            self.audits.append((action, report_id, {"report_id": report_id, **details}))  # as audit.record does
            return 300 + len(self.audits)

        for patcher in (mock.patch.dict(os.environ, env), mock.patch.object(llm, "_client", self.model), mock.patch.object(audit, "record", fake_record)):
            patcher.start()
            self.addCleanup(patcher.stop)
        registry.reports.clear()
        boardroom.boardroom_jobs.clear()
        self.addCleanup(registry.reports.clear)
        self.addCleanup(boardroom.boardroom_jobs.clear)
        self.store = report_storage.ReportStore(Path(self.tmp))

    def job(self, report_type="strategic_brief", user="user-1"):
        return report_storage.ReportJob(report_id=common.new_report_id(), user_id=user, user_tier="consultation", report_type=report_type, query=QUESTION,
                                        boardroom_session_id=common.new_report_id(), created_at=common.now(), estimate=cost.estimate_report_cost(report_type, len(SOURCE)))

    async def run_one(self, job=None, source=SOURCE, budget=None):
        job = job or self.job()
        await pipeline.run_report(job, source, self.store, budget_usd=budget)
        return job

    def actions(self):
        return [a[0] for a in self.audits]

    def rows(self, action):
        return [a[2] for a in self.audits if a[0] == action]
