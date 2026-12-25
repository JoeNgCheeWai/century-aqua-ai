"""
DeepAqua Studio, PHASE 4: the document assembler.

Takes the chapters (markdown) and the assets, writes them to the report folder, and builds ``final/report.docx`` and ``final/report.pdf`` (docx_builder and pdf_builder share one markdown reader, so the two
files have the same structure). Each format is built on its own inside a worker thread (both are CPU-bound): if ONE fails the other is still delivered; if BOTH fail the report is a failure with a plain reason.
Law 4: a placeholder chapter, a skipped asset or a failed format is never a crash; it is listed in the Appendix and in the result. NEVER RAISES.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

from app.studio import docx_builder, pdf_builder, report_storage, template
from app.studio.asset_generator import BUILT, Asset
from app.studio.chapter_prompt import Chapter

logger = logging.getLogger(__name__)

DOCX_PATH, PDF_PATH = "final/report.docx", "final/report.pdf"


@dataclass
class AssemblyResult:
    docx_bytes: int = 0
    pdf_bytes: int = 0
    pdf_pages: int = 0
    notes: list[str] = field(default_factory=list)  # what went wrong or is missing, in plain words

    @property
    def ok(self) -> bool:
        return bool(self.docx_bytes or self.pdf_bytes)


def save_chapter(store: report_storage.ReportStore, report_id: str, chapter: Chapter) -> bool:
    """Write one chapter to chapters/<nn>_<slug>.md. False (logged) when it cannot be written: the in-memory copy still builds the report. NEVER RAISES."""
    try:
        store.write_text(report_id, f"chapters/{chapter.filename}", f"# {chapter.number}. {chapter.title}\n\n{chapter.markdown}")
        return True
    except Exception as exc:
        logger.error("studio: chapter %d of %s could not be saved (%s)", chapter.number, report_id, type(exc).__name__)
        return False


def save_assets(store: report_storage.ReportStore, report_id: str, assets: list[Asset]) -> None:
    """Write every built asset to assets/<id>.png|.md. A file that cannot be written is logged and skipped."""
    for asset in assets:
        if asset.status != BUILT or not asset.filename:
            continue
        try:
            if asset.data:
                store.write_bytes(report_id, asset.filename, asset.data)
            elif asset.markdown:
                store.write_text(report_id, asset.filename, asset.markdown)
        except Exception as exc:
            logger.error("studio: asset %s of %s could not be saved (%s)", asset.id, report_id, type(exc).__name__)


async def assemble(store: report_storage.ReportStore, report_id: str, outline: dict[str, Any], chapters: list[Chapter], assets: list[Asset], report_label: str) -> AssemblyResult:
    """Build and save both files. NEVER RAISES."""
    result = AssemblyResult()
    fields = template.cover_fields(outline, report_id, report_label)
    notes: list[str] = list(result.notes)
    try:
        data = await asyncio.to_thread(docx_builder.build_docx, outline, chapters, assets, fields, notes)
        store.write_bytes(report_id, DOCX_PATH, data)
        result.docx_bytes = len(data)
    except Exception as exc:
        logger.error("studio: the Word file for %s failed (%s)", report_id, type(exc).__name__)
        result.notes.append(f"The Word file could not be built ({type(exc).__name__}).")
    try:
        data, pages, extra = await asyncio.to_thread(pdf_builder.build_pdf, outline, chapters, assets, fields, notes)
        store.write_bytes(report_id, PDF_PATH, data)
        result.pdf_bytes, result.pdf_pages = len(data), pages
        result.notes.extend(extra)
    except Exception as exc:
        logger.error("studio: the PDF for %s failed (%s)", report_id, type(exc).__name__)
        result.notes.append(f"The PDF could not be built ({type(exc).__name__}).")
    return result
