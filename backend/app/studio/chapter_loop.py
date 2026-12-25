"""
DeepAqua Studio, the chapter loop: chapters written IN ORDER (each is told what the ones before it said), each saved, audited and recorded on the job the moment it is done.

Two limits are enforced here, not hoped for: the cost budget (chapter_generator checks the ledger before each chapter) and a time budget (CHAPTER_DEADLINE_SECONDS: after it, the remaining chapters are
labelled placeholders). Law 4: a chapter that fails is a placeholder, and the loop goes on.
"""

from __future__ import annotations

import time
from typing import Any

from app.studio import audit, document_assembler, report_storage
from app.studio.chapter_generator import PLACEHOLDER, Chapter, write_chapter
from app.studio.chapter_prompt import placeholder

CHAPTER_DEADLINE_SECONDS = 1200.0  # after this the remaining chapters are placeholders


def chapter_cost(ledger: Any, number: int) -> dict[str, Any]:
    """The ledger's own figures for one chapter's call(s): {calls, tokens_in, tokens_out, cost_usd} (ESTIMATED dollars). Empty values when it made no call."""
    row = (ledger.get_breakdown().get("by_sub_task") or {}).get(f"chapter-{number:02d}") or {}
    return {k: row.get(k) for k in ("calls", "tokens_in", "tokens_out", "cost_usd")}


async def write_all(job: report_storage.ReportJob, outline: dict[str, Any], source: str, store: report_storage.ReportStore, ledger: Any, budget_usd: float) -> list[Chapter]:
    chapters: list[Chapter] = []
    deadline = time.monotonic() + CHAPTER_DEADLINE_SECONDS
    for index, spec in enumerate(outline["chapters"]):
        number = index + 1
        if time.monotonic() > deadline:
            reason = "the report's time limit was reached"
            chapter = Chapter(number, spec["title"], PLACEHOLDER, placeholder(reason), 0, reason, report_storage.chapter_filename(number, spec["title"]))
        else:
            chapter = await write_chapter(outline, index, source, job.query, chapters, budget_usd=budget_usd, spent_usd=ledger.get_total_cost())
        chapters.append(chapter)
        document_assembler.save_chapter(store, job.report_id, chapter)
        job.chapters.append({"n": number, "title": chapter.title, "status": chapter.status, "words": chapter.words, "reason": chapter.reason})
        await audit.record(audit.CHAPTER, job.report_id, {"chapter": number, "status": chapter.status, "words": chapter.words, "reason": chapter.reason, **chapter_cost(ledger, number)})
        store.save_status(job)
    return chapters
