"""
DeepAqua Studio, PHASE 4b: the PDF builder, ReportLab only (no system libraries: the slim container has no pango or cairo, which is why WeasyPrint is not used).

Fonts: matplotlib ships the DejaVu Sans family (regular, bold, oblique, bold oblique) as plain TTF files, so the PDF registers THOSE: ReportLab's built-in fonts cannot draw Vietnamese or most accented
letters, and a report on aquaculture in Vietnam must. If the files are missing the builder falls back to Helvetica and the report says so in its Appendix notes (Law 4).

Same structure as the Word file (markdown_blocks is shared): cover, contents (a real list with page numbers, from a two-pass build), a header and footer with page numbers, chapters, the Appendix of gaps.
"""

from __future__ import annotations

import io
import logging
import os
from typing import Any
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import cm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import BaseDocTemplate, Frame, Image, KeepTogether, PageBreak, PageTemplate, Paragraph, Spacer, Table, TableStyle
from reportlab.platypus.tableofcontents import TableOfContents

from app.studio import markdown_blocks as md
from app.studio import template

logger = logging.getLogger(__name__)

FAMILY = "DejaVuSans"
_FILES = {"": "DejaVuSans.ttf", "-Bold": "DejaVuSans-Bold.ttf", "-Oblique": "DejaVuSans-Oblique.ttf", "-BoldOblique": "DejaVuSans-BoldOblique.ttf"}
_registered: str | None = None


def register_fonts() -> str:
    """Register the DejaVu family once and return its name, or 'Helvetica' when the files cannot be found. Never raises."""
    global _registered
    if _registered is not None:
        return _registered
    try:
        import matplotlib

        base = os.path.join(matplotlib.get_data_path(), "fonts", "ttf")
        for suffix, name in _FILES.items():
            pdfmetrics.registerFont(TTFont(FAMILY + suffix, os.path.join(base, name)))
        pdfmetrics.registerFontFamily(FAMILY, normal=FAMILY, bold=FAMILY + "-Bold", italic=FAMILY + "-Oblique", boldItalic=FAMILY + "-BoldOblique")
        _registered = FAMILY
    except Exception as exc:
        logger.warning("studio: the DejaVu fonts could not be registered (%s); the PDF uses Helvetica", type(exc).__name__)
        _registered = "Helvetica"
    return _registered


def _c(name: str) -> colors.Color:
    return colors.Color(*(v / 255 for v in template.rgb(template.styles()["brand"][name])))


def _markup(runs: list[md.Run]) -> str:
    out = []
    for text, bold, italic in runs:
        piece = escape(text)
        piece = f"<b>{piece}</b>" if bold else piece
        out.append(f"<i>{piece}</i>" if italic else piece)
    return "".join(out)


def _styles(font: str) -> dict[str, ParagraphStyle]:
    s = template.styles()["sizes"]
    bold = font + "-Bold" if font == FAMILY else "Helvetica-Bold"
    body = ParagraphStyle("body", fontName=font, fontSize=s["body_pt"], leading=s["body_pt"] * 1.45, spaceAfter=6)
    return {
        "body": body,
        "h1": ParagraphStyle("h1", parent=body, fontName=bold, fontSize=s["h1_pt"], leading=s["h1_pt"] * 1.25, textColor=_c("navy"), spaceBefore=0, spaceAfter=12),
        "h2": ParagraphStyle("h2", parent=body, fontName=bold, fontSize=s["h2_pt"], leading=s["h2_pt"] * 1.3, textColor=_c("teal"), spaceBefore=10, spaceAfter=6),
        "h3": ParagraphStyle("h3", parent=body, fontName=bold, fontSize=s["h3_pt"], leading=s["h3_pt"] * 1.3, textColor=_c("slate"), spaceBefore=8, spaceAfter=4),
        "bullet": ParagraphStyle("bullet", parent=body, leftIndent=14, bulletIndent=2, spaceAfter=3),
        "cell": ParagraphStyle("cell", parent=body, fontSize=8.5, leading=11, spaceAfter=0),
        "cellh": ParagraphStyle("cellh", parent=body, fontName=bold, fontSize=8.5, leading=11, spaceAfter=0, textColor=colors.white),
        "caption": ParagraphStyle("caption", parent=body, fontSize=8, leading=10, textColor=_c("slate"), alignment=TA_CENTER, spaceAfter=10),
        "cover_brand": ParagraphStyle("cover_brand", parent=body, fontName=bold, fontSize=12, textColor=_c("teal")),
        "cover_title": ParagraphStyle("cover_title", parent=body, fontName=bold, fontSize=s["cover_title_pt"], leading=s["cover_title_pt"] * 1.2, textColor=_c("navy"), spaceAfter=8),
        "cover_sub": ParagraphStyle("cover_sub", parent=body, fontSize=s["cover_subtitle_pt"], leading=s["cover_subtitle_pt"] * 1.3, textColor=_c("teal")),
        "note": ParagraphStyle("note", parent=body, fontSize=8, leading=11, textColor=_c("slate")),
    }


class _Doc(BaseDocTemplate):
    """A document that tells the contents list where each chapter heading landed (the two-pass build makes the page numbers right)."""

    def afterFlowable(self, flowable: Any) -> None:
        if isinstance(flowable, Paragraph) and getattr(flowable, "_toc_level", None) is not None:
            self.notify("TOCEntry", (flowable._toc_level, flowable.getPlainText(), self.page))


def _heading(text: str, style: ParagraphStyle, level: int | None = None) -> Paragraph:
    paragraph = Paragraph(escape(text), style)
    if level is not None:
        paragraph._toc_level = level
    return paragraph


def _table(header: list[str], rows: list[list[str]], st: dict[str, ParagraphStyle], width: float) -> Table:
    data = [[Paragraph(escape(h), st["cellh"]) for h in header]] + [[Paragraph(escape(c), st["cell"]) for c in row] for row in rows]
    table = Table(data, colWidths=[width / max(1, len(header))] * len(header), repeatRows=1)
    style = [("BACKGROUND", (0, 0), (-1, 0), _c("navy")), ("GRID", (0, 0), (-1, -1), 0.4, colors.Color(0.8, 0.82, 0.85)), ("VALIGN", (0, 0), (-1, -1), "TOP"),
             ("LEFTPADDING", (0, 0), (-1, -1), 4), ("RIGHTPADDING", (0, 0), (-1, -1), 4)]
    style += [("BACKGROUND", (0, i), (-1, i), _c("light")) for i in range(2, len(data), 2)]
    table.setStyle(TableStyle(style))
    return table


def _asset_flowables(asset: Any, st: dict[str, ParagraphStyle], width: float) -> list[Any]:
    if asset is None or asset.status != "built":
        return []  # a skipped asset's marker is dropped; the Appendix lists what is missing and why
    parts: list[Any] = []
    if asset.data:
        image = Image(io.BytesIO(asset.data))
        ratio = width / image.imageWidth
        image.drawWidth, image.drawHeight = width, image.imageHeight * ratio
        parts.append(image)
    elif asset.markdown:
        for block in md.parse(asset.markdown):
            if block[0] == "table":
                parts.append(_table(block[1], block[2], st, width))
    parts.append(Paragraph(escape(f"{asset.caption or asset.title}  (source: the boardroom analysis)"), st["caption"]))
    return [KeepTogether(parts)]


def _chapter_flowables(chapter: Any, assets: dict[str, Any], st: dict[str, ParagraphStyle], width: float) -> list[Any]:
    out: list[Any] = [_heading(f"{chapter.number}. {chapter.title}", st["h1"], 0)]
    for block in md.parse(chapter.markdown):
        kind = block[0]
        if kind == "heading":
            out.append(_heading(block[2], st["h2"] if block[1] == 2 else st["h3"], 1 if block[1] == 2 else None))
        elif kind == "paragraph":
            out.append(Paragraph(_markup(block[1]), st["body"]))
        elif kind in ("bullets", "numbers"):
            for number, item in enumerate(block[1], 1):
                out.append(Paragraph(_markup(item), st["bullet"], bulletText="\u2022" if kind == "bullets" else f"{number}."))
        elif kind == "table":
            out += [_table(block[1], block[2], st, width), Spacer(1, 8)]
        elif kind == "asset":
            out += _asset_flowables(assets.get(block[1]), st, width)
    out.append(PageBreak())
    return out


def _cover_flowables(fields: dict[str, str], st: dict[str, ParagraphStyle]) -> list[Any]:
    return [Spacer(1, 4 * cm), Paragraph(escape(fields["brand"].upper()), st["cover_brand"]), Paragraph(escape(fields["product"]), st["note"]), Spacer(1, 1.2 * cm),
            Paragraph(escape(fields["title"]), st["cover_title"]), Paragraph(escape(fields["subtitle"]), st["cover_sub"]), Spacer(1, 5 * cm),
            Paragraph(escape(f"Report type: {fields['report_type']}"), st["body"]), Paragraph(escape(f"Prepared on {fields['date']}"), st["body"]),
            Paragraph(escape(f"Prepared by {fields['author']}"), st["body"]), Paragraph(escape(f"Report reference {fields['report_id']}"), st["body"]), Spacer(1, 1 * cm),
            Paragraph(f"<i>{escape(fields['disclaimer'])}</i>", st["note"]), PageBreak()]


def _appendix_flowables(chapters: list[Any], assets: list[Any], notes: list[str], st: dict[str, ParagraphStyle]) -> list[Any]:
    gaps = [f"Chapter {c.number}, {c.title}: {c.reason}" for c in chapters if c.status != "written"]
    gaps += [f"{a.kind.replace('_', ' ').title()} \"{a.title}\": {a.reason}" for a in assets if a.status != "built"]
    gaps += notes
    out: list[Any] = [_heading("Appendix: what this report does not contain", st["h1"], 0)]
    if not gaps:
        return out + [Paragraph("Every planned chapter and asset was produced.", st["body"])]
    return out + [Paragraph(escape(line), st["bullet"], bulletText="\u2022") for line in gaps]


def _build_once(story: list[Any], fields: dict[str, str], font: str, multi: bool) -> tuple[bytes, int]:
    s = template.styles()
    margin = s["page"]["margin_cm"] * cm
    buffer = io.BytesIO()
    doc = _Doc(buffer, pagesize=A4, leftMargin=margin, rightMargin=margin, topMargin=margin, bottomMargin=margin, title=fields["title"], author=fields["author"], subject=fields["report_type"])
    frame = Frame(margin, margin, A4[0] - 2 * margin, A4[1] - 2 * margin, id="body")

    def decorate(canvas: Any, document: Any) -> None:
        canvas.saveState()
        canvas.setFont(font, 7.5)
        canvas.setFillColor(_c("slate"))
        if document.page > 1:  # no header or footer on the cover
            canvas.drawString(margin, A4[1] - margin + 0.5 * cm, f"{s['brand']['name']}  \u00b7  {s['brand']['product']}")
            canvas.drawCentredString(A4[0] / 2, margin - 0.9 * cm, f"{s['footer']}   Page {document.page}")
        canvas.restoreState()

    doc.addPageTemplates([PageTemplate(id="main", frames=[frame], onPage=decorate)])
    (doc.multiBuild if multi else doc.build)(story)
    return buffer.getvalue(), doc.page


def build_pdf(outline: dict[str, Any], chapters: list[Any], assets: list[Any], fields: dict[str, str], notes: list[str] | None = None) -> tuple[bytes, int, list[str]]:
    """(the PDF bytes, its page count, extra notes for the Appendix). Raises only on a library fault: the assembler handles it."""
    font = register_fonts()
    extra = [] if font == FAMILY else ["The PDF used a basic font, so some accented letters may not display correctly."]
    st = _styles(font)
    width = A4[0] - 2 * template.styles()["page"]["margin_cm"] * cm
    toc = TableOfContents()
    toc.levelStyles = [ParagraphStyle("toc0", fontName=font, fontSize=10.5, leading=16, leftIndent=0), ParagraphStyle("toc1", fontName=font, fontSize=9, leading=13, leftIndent=14, textColor=_c("slate"))]
    by_id = {a.id: a for a in assets}
    story: list[Any] = _cover_flowables(fields, st) + [Paragraph("Contents", st["h1"]), toc, PageBreak()]
    for chapter in chapters:
        story += _chapter_flowables(chapter, by_id, st, width)
    story += _appendix_flowables(chapters, assets, (notes or []) + extra, st)
    data, pages = _build_once(story, fields, font, multi=True)
    return data, pages, extra
