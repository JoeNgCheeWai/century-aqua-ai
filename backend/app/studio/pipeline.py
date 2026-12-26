"""
DeepAqua Studio, the PIPELINE: phases 1 to 4 for one report, under ONE orchestration ledger (Law 3), with every step in the audit trail (Law 1) and every failure degraded, not fatal (Law 4).

    outline (1 Sonnet call) -> chapters (1 call each, in order; chapter_loop.py) -> assets (local) -> assembly (local) -> delivery (report_delivery.py)

LIMITS THE RUN ENFORCES ITSELF: the report's cost budget (a chapter is written only while the ledger says one more fits; the rest become labelled placeholders) and a time budget for the chapters. A report
with NO written chapter is a failure and is not delivered; one with some is delivered as ``partial`` and its Appendix lists what is missing. No approval step here: the studio writes, the user decides.
"""

from __future__ import annotations

import asyncio
import logging

from app.orchestration import orchestration_ledger
from app.studio import audit, chapter_loop, common, document_assembler, document_planner, report_delivery, report_storage, report_types
from app.studio.asset_generator import generate_assets
from app.studio.chapter_generator import OK

logger = logging.getLogger(__name__)

REPORT_TIMEOUT_SECONDS = 1500.0  # the whole run, a safety net over the chapter deadline


async def _run(job: report_storage.ReportJob, source: str, store: report_storage.ReportStore, budget: float) -> None:
    rid = job.report_id
    with orchestration_ledger.run_ledger(rid) as ledger:
        outline = await document_planner.plan_outline(job.query, source, job.report_type, metadata={"tier": job.user_tier, "user_id": job.user_id, "report_id": rid})
        job.title = outline["title"]
        store.write_json(rid, "outline.json", outline)
        await audit.record(audit.OUTLINE, rid, {"chapters": len(outline["chapters"]), "assets": len(outline["assets"]), "fallback": bool(outline.get("fallback")),
                                                "fallback_reason": outline.get("fallback_reason"), "cost_usd": ledger.get_total_cost()})
        if outline.get("fallback"):
            job.notes.append("The planner's outline could not be used, so the standard outline for this report type was written instead.")
        chapters = await chapter_loop.write_all(job, outline, source, store, ledger, budget)
        assets = await asyncio.to_thread(generate_assets, outline, source)
        document_assembler.save_assets(store, rid, assets)
        job.assets = [{"id": a.id, "kind": a.kind, "status": a.status, "reason": a.reason} for a in assets]
        await audit.record(audit.ASSETS, rid, {"planned": len(outline["assets"]), "built": sum(1 for a in assets if a.status == "built"),
                                               "skipped": [{"id": a.id, "reason": a.reason} for a in assets if a.status != "built"]})
        job.cost = ledger.get_breakdown()
        written = sum(1 for c in chapters if c.status == OK)
        if not written:
            raise report_delivery.ReportFailed("no chapter could be written")
        result = await document_assembler.assemble(store, rid, outline, chapters, assets, report_types.label(job.report_type))
        await audit.record(audit.ASSEMBLY, rid, {"docx_bytes": result.docx_bytes, "pdf_bytes": result.pdf_bytes, "pdf_pages": result.pdf_pages, "notes": result.notes})
    job.notes.extend(result.notes)
    if not result.ok:
        raise report_delivery.ReportFailed("neither the Word file nor the PDF could be built")
    await report_delivery.complete(job, store, result, chapters_written=written, chapters_total=len(chapters))


async def run_report(job: report_storage.ReportJob, source: str, store: report_storage.ReportStore | None = None, *, budget_usd: float | None = None) -> None:
    """The background task: the whole report, under REPORT_TIMEOUT_SECONDS. Leaves the job completed, partial or failed. NEVER RAISES (an uncaught error is a failed job with a plain message)."""
    store = store or report_storage.ReportStore()
    budget = common.max_cost_usd() if budget_usd is None else budget_usd
    job.status, job.started_at = report_storage.RUNNING, common.now()
    store.save_status(job)
    try:
        store.create(job.report_id)
        await asyncio.wait_for(_run(job, source, store, budget), timeout=REPORT_TIMEOUT_SECONDS)
    except report_delivery.ReportFailed as exc:
        await report_delivery.fail(job, store, str(exc), reason="no_output")
    except asyncio.TimeoutError:
        await report_delivery.fail(job, store, "the report did not finish within its time limit", reason="timeout")
    except asyncio.CancelledError:
        job.status, job.error, job.finished_at = report_storage.FAILED, "The report was cancelled. No report was delivered.", common.now()
        raise
    except Exception as exc:  # only the type: the text can carry the question
        logger.error("studio %s: the report failed (%s)", job.report_id, type(exc).__name__)
        await report_delivery.fail(job, store, f"an internal error ({type(exc).__name__})", reason="error")
