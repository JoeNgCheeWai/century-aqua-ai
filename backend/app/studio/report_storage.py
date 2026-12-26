"""
DeepAqua Studio, storage for one report's files and its job record.

LAYOUT   <reports_root>/<report_id>/{outline.json, status.json, chapters/<nn>_<slug>.md, assets/<id>.png|.md, final/report.docx, final/report.pdf}
SAFETY   a report id is a UUID (checked on every path), a file name is letters, digits, hyphens and underscores, and every path is resolved and checked to lie inside the report's own folder.
LIMIT    the root is the instance's own disk: on Render it is ephemeral. The job record is kept in memory (``reports``) with status.json as its copy on disk.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import unicodedata
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from app.studio import common

logger = logging.getLogger(__name__)

SUBDIRS = ("chapters", "assets", "final")
QUEUED, RUNNING, COMPLETED, PARTIAL, FAILED = "queued", "running", "completed", "partial", "failed"
ACTIVE = (QUEUED, RUNNING)
_SAFE_REL = re.compile(r"^[A-Za-z0-9_\-][A-Za-z0-9_\-.]*(/[A-Za-z0-9_\-][A-Za-z0-9_\-.]*)*$")


@dataclass
class ReportJob:
    report_id: str
    user_id: str
    user_tier: str
    report_type: str
    query: str
    boardroom_session_id: str
    status: str = QUEUED
    created_at: str = ""
    started_at: str | None = None
    finished_at: str | None = None
    error: str | None = None  # a plain, safe sentence: never an exception's text
    estimate: dict[str, Any] = field(default_factory=dict)
    cost: dict[str, Any] = field(default_factory=dict)  # the ledger's breakdown once the run ends (ESTIMATED dollars)
    title: str | None = None
    chapters: list[dict[str, Any]] = field(default_factory=list)  # {n, title, status, words, reason}
    assets: list[dict[str, Any]] = field(default_factory=list)  # {id, kind, status, reason}
    files: dict[str, Any] = field(default_factory=dict)  # {docx: {bytes}, pdf: {bytes, pages}}
    notes: list[str] = field(default_factory=list)


def slugify(title: Any, limit: int = 48) -> str:
    """A file-name slug: ASCII letters and digits joined by hyphens. Accents are folded ('Thi truong' from the Vietnamese). Never empty."""
    text = unicodedata.normalize("NFKD", str(title or "")).encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")[:limit].strip("-") or "chapter"


def chapter_filename(number: int, title: Any) -> str:
    return f"{int(number):02d}_{slugify(title)}.md"


class ReportStore:
    def __init__(self, root: Path | None = None) -> None:
        self.root = Path(root) if root is not None else common.reports_root()

    def dir_for(self, report_id: str) -> Path:
        if not common.valid_report_id(report_id):
            raise ValueError("not a report id")
        return self.root / report_id

    def create(self, report_id: str) -> Path:
        base = self.dir_for(report_id)
        for sub in SUBDIRS:
            (base / sub).mkdir(parents=True, exist_ok=True)
        return base

    def path(self, report_id: str, relative: str) -> Path:
        """The file at ``relative`` inside this report's folder. A name that is unsafe or escapes the folder is a ValueError."""
        base = self.dir_for(report_id).resolve()
        if not isinstance(relative, str) or not _SAFE_REL.match(relative) or ".." in relative:
            raise ValueError("not a safe file name")
        target = (base / relative).resolve()
        if base not in target.parents:
            raise ValueError("path leaves the report folder")
        return target

    def write_text(self, report_id: str, relative: str, text: str) -> Path:
        target = self.path(report_id, relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
        return target

    def write_bytes(self, report_id: str, relative: str, data: bytes) -> Path:
        target = self.path(report_id, relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return target

    def read_text(self, report_id: str, relative: str) -> str | None:
        try:
            return self.path(report_id, relative).read_text(encoding="utf-8")
        except (OSError, ValueError):
            return None

    def write_json(self, report_id: str, relative: str, value: Any) -> Path:
        return self.write_text(report_id, relative, common.json_text(value))

    def delete(self, report_id: str) -> None:
        shutil.rmtree(self.dir_for(report_id), ignore_errors=True)

    def save_status(self, job: ReportJob) -> None:
        """Copy the job record to status.json. NEVER RAISES: a disk problem is logged (the in-memory record is still right)."""
        try:
            self.write_json(job.report_id, "status.json", asdict(job))
        except Exception as exc:
            logger.error("studio: status.json for %s could not be written (%s)", job.report_id, type(exc).__name__)

    def load_status(self, report_id: str) -> ReportJob | None:
        try:
            data = json.loads(self.path(report_id, "status.json").read_text(encoding="utf-8"))
            return ReportJob(**{k: v for k, v in data.items() if k in ReportJob.__dataclass_fields__})
        except (OSError, ValueError, TypeError):
            return None
