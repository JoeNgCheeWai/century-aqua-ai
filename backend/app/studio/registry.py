"""
DeepAqua Studio, the in-memory registry of report jobs (like api/boardroom.py's ``boardroom_jobs``): a restart loses it, and status.json on disk is the copy a lookup falls back to.
"""

from __future__ import annotations

from app.studio import common
from app.studio.report_storage import ACTIVE, FAILED, ReportJob, ReportStore

MAX_REPORTS = 200  # jobs kept in memory; the oldest finished ones go first
reports: dict[str, ReportJob] = {}


def active_count() -> int:
    return sum(1 for job in reports.values() if job.status in ACTIVE)


def register(job: ReportJob) -> None:
    """Remember a job, dropping the OLDEST finished ones first when the registry is full. A job still queued or running is never dropped."""
    while len(reports) >= MAX_REPORTS:
        done = [j for j in reports.values() if j.status not in ACTIVE]
        if not done:
            break
        del reports[min(done, key=lambda j: j.created_at).report_id]
    reports[job.report_id] = job


def get_job(store: ReportStore, report_id: str) -> ReportJob | None:
    """The job from memory, else from status.json. A job found only on disk was not running in this process: one that says queued or running was cut off by a restart, so it is reported failed."""
    if not common.valid_report_id(report_id):
        return None
    job = reports.get(report_id)
    if job is not None:
        return job
    job = store.load_status(report_id)
    if job is not None and job.status in ACTIVE:
        job.status, job.error = FAILED, "The report was interrupted by a restart. No report was delivered."
    return job
