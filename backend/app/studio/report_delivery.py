"""
DeepAqua Studio, PHASE 5: delivery.

``complete`` ends a run that produced files: the job becomes ``completed`` (every chapter written) or ``partial`` (some chapters are placeholders; the Appendix lists them), its cost record is the ledger's
breakdown, and ONE ``report_generated`` AdminAuditLog row is written (Law 1). ``fail`` ends a run that produced nothing: a plain error, no files delivered, ONE ``report_failed`` row.
``download_links`` and ``view`` are what the API returns: links are RELATIVE routes (/api/studio/reports/<id>/download/docx|pdf), and a download needs the same key and the same user as the request that
made the report. A link on its own opens nothing. NEVER RAISES, except ``ReportFailed``, which the pipeline raises to say "nothing to deliver".
"""

from __future__ import annotations

from typing import Any

from app.studio import audit, common, report_storage

FORMATS = {"docx": ("final/report.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"), "pdf": ("final/report.pdf", "application/pdf")}


class ReportFailed(Exception):
    """Nothing deliverable was produced. The message is a plain sentence (it is shown to the user, so it never carries a model's or a provider's text)."""


def download_links(job: report_storage.ReportJob) -> dict[str, str]:
    return {fmt: f"/api/studio/reports/{job.report_id}/download/{fmt}" for fmt in FORMATS if fmt in job.files}


def cost_summary(job: report_storage.ReportJob) -> dict[str, Any]:
    """What the run cost, from the ledger's breakdown: ESTIMATED dollars, the calls, the tokens. Empty until the run ends."""
    c = job.cost or {}
    return {k: c.get(k) for k in ("total_cost_usd", "calls", "unpriced_models", "pricing_note") if k in c}


def view(job: report_storage.ReportJob) -> dict[str, Any]:
    """What the owner may see. Files are offered only for a completed or partial report."""
    out: dict[str, Any] = {"report_id": job.report_id, "status": job.status, "report_type": job.report_type, "title": job.title, "created_at": job.created_at, "started_at": job.started_at,
                           "finished_at": job.finished_at, "estimated_cost_usd": (job.estimate or {}).get("estimated_cost_usd"), "chapters": job.chapters, "assets": job.assets}
    if job.status in (report_storage.COMPLETED, report_storage.PARTIAL):
        out.update({"downloads": download_links(job), "files": job.files, "cost": cost_summary(job), "notes": job.notes})
    if job.status == report_storage.FAILED:
        out["error"] = job.error
    return out


async def complete(job: report_storage.ReportJob, store: report_storage.ReportStore, result: Any, *, chapters_written: int, chapters_total: int) -> None:
    job.files = {}
    if result.docx_bytes:
        job.files["docx"] = {"bytes": result.docx_bytes}
    if result.pdf_bytes:
        job.files["pdf"] = {"bytes": result.pdf_bytes, "pages": result.pdf_pages}
    job.status = report_storage.COMPLETED if chapters_written == chapters_total and not result.notes else report_storage.PARTIAL
    job.finished_at = common.now()
    store.save_status(job)
    await audit.record(audit.GENERATED, job.report_id, {"status": job.status, "report_type": job.report_type, "tier": job.user_tier, "user_id": job.user_id, "boardroom_session_id": job.boardroom_session_id,
                                                         "chapters_written": chapters_written, "chapters_total": chapters_total, "assets_built": sum(1 for a in job.assets if a.get("status") == "built"),
                                                         "files": job.files, "cost": cost_summary(job), "estimated_cost_usd": (job.estimate or {}).get("estimated_cost_usd"), "notes": job.notes,
                                                         "query_chars": len(job.query), "query_hash": common.digest(job.query), "started_at": job.started_at, "finished_at": job.finished_at})


async def fail(job: report_storage.ReportJob, store: report_storage.ReportStore, why: str, *, reason: str) -> None:
    """End a run with nothing to deliver. ``why`` is a plain sentence made by this package, never a model's or a provider's text."""
    job.status, job.finished_at, job.files = report_storage.FAILED, common.now(), {}
    job.error = f"The report could not be produced ({why}). No report was delivered."
    store.save_status(job)
    await audit.record(audit.FAILED, job.report_id, {"reason": reason, "report_type": job.report_type, "tier": job.user_tier, "user_id": job.user_id, "boardroom_session_id": job.boardroom_session_id,
                                                      "chapters": job.chapters, "cost": cost_summary(job), "started_at": job.started_at, "finished_at": job.finished_at})
