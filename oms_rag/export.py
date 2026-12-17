"""Generate downloadable files from typed OMS query results."""
from dataclasses import dataclass, field
from datetime import datetime, time
from functools import lru_cache
from io import BytesIO
import json
import os
from pathlib import Path
import re
from uuid import UUID

from .__main__ import json_scalar
from .collect import EXPORT_ROW_LIMIT, ExportSpec, collect_rows
from .crosscheck import crosscheck, describe

MEDIA_TYPES = {"xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
               "pdf": "application/pdf"}


@dataclass(frozen=True)
class ExportMeta:
    question: str
    intent: str
    definition: str
    data_source: str
    sources: list[str]
    query_plan: dict | None
    tsql: str | None
    parameters: list
    answered_at: str
    exported_at: str
    row_count: int
    capped: bool
    checks: list[str] = field(default_factory=list)


def meta_from_spec(spec: ExportSpec, rows: list[dict], capped: bool, exported_at: str, checks=()) -> ExportMeta:
    return ExportMeta(spec.question, spec.intent, spec.definition, spec.data_source, list(spec.sources), spec.plan,
                      spec.tsql, list(spec.parameters), spec.answered_at, exported_at, len(rows), capped, list(checks))


def export_filename(question: str, fmt: str, now: datetime) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]', "", question).strip()[:30] or "export"
    return f"OMS-{name}-{now:%Y%m%d-%H%M%S}.{fmt}"


def cell_value(value):
    if isinstance(value, int) and abs(value) >= 10**15:
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview, UUID)):
        return json_scalar(value)
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, default=json_scalar)
    if isinstance(value, (datetime, time)) and value.tzinfo is not None:
        return value.isoformat()
    return value


def query_notes(meta: ExportMeta):
    return [("Question", meta.question), ("Definition", meta.definition), ("Data source", meta.data_source),
            ("Answered at", meta.answered_at), ("Exported at", meta.exported_at), ("Row count", meta.row_count),
            ("Export limit reached", f"Yes (up to {EXPORT_ROW_LIMIT} rows)"
             if meta.capped and meta.row_count >= EXPORT_ROW_LIMIT else "No"),
            ("Checks", "\n".join(meta.checks)), ("Source tables", "\n".join(meta.sources)),
            ("Query plan", meta.query_plan), ("SQL", meta.tsql), ("Parameters", meta.parameters)]


def _write_sheet(ws, headers, data):
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    from itertools import chain

    widths = [8] * len(headers)
    for number, row in enumerate(chain([headers], data), start=1):
        for column, raw in enumerate(row, start=1):
            value = cell_value(raw)
            cell = ws.cell(number, column, value)
            if isinstance(value, str):
                cell.data_type = "s"  # Every string, including formula-like text, is a literal.
            if number == 1:
                cell.font = Font(bold=True, color="FFFFFF")
                cell.fill = PatternFill("solid", fgColor="244860")
            elif ws.title == "Query notes":
                cell.alignment = Alignment(wrap_text=True, vertical="top")
            length = len(str(value)) if value is not None else 0
            widths[column - 1] = min(50, max(widths[column - 1], length + 2))
    for column, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(column)].width = width
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions


def write_xlsx(rows: list[dict], meta: ExportMeta) -> bytes:
    from openpyxl import Workbook
    book = Workbook()
    result = book.active
    result.title = "Results"
    if rows:
        keys = list(rows[0])
        _write_sheet(result, keys, ([row.get(key) for key in keys] for row in rows))
    else:
        result["A1"] = "No matching records"
    _write_sheet(book.create_sheet("Query notes"), ["Field", "Value"], query_notes(meta))
    output = BytesIO()
    book.save(output)
    return output.getvalue()


PDF_ROW_LIMIT = 2000


class ExportTooLarge(ValueError):
    """The result exceeds the size of a readable PDF."""


class ExportCheckFailed(ValueError):
    """The file would disagree with its reference count or amount."""


def build_export(spec: ExportSpec, target: str, fmt: str, *, checker=crosscheck):
    limit = PDF_ROW_LIMIT + 1 if fmt == "pdf" else EXPORT_ROW_LIMIT
    rows, capped = collect_rows(spec, target, max_rows=limit)
    if fmt == "pdf" and len(rows) > PDF_ROW_LIMIT:
        raise ExportTooLarge("PDF is limited to 2,000 rows. Download Excel instead.")
    result = dict(intent=spec.intent, query_plan=spec.plan, rows=rows, status="answered")
    issues = checker(result, target, question=spec.question, rows=rows, capped=capped)
    for issue in issues:
        if issue.severity == "block":
            raise ExportCheckFailed(f"Export check failed: {issue.message}")
    notes = describe(issues, en=True)
    if capped:
        notes = [f"Partial result: {len(rows)} rows exported."]
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    meta = meta_from_spec(spec, rows, capped, now, notes)
    return (write_pdf if fmt == "pdf" else write_xlsx)(rows, meta), meta


@lru_cache(maxsize=1)
def _pdf_font():
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfbase.ttfonts import TTFont, TTFError

    fonts = [Path("/usr/share/fonts/truetype/wqy/wqy-microhei.ttc")]
    if windows := os.getenv("WINDIR"):
        fonts.insert(0, Path(windows) / "Fonts" / "Deng.ttf")
    for path in fonts:
        if path.is_file():
            try:
                pdfmetrics.registerFont(TTFont("OMS-CJK", str(path)))
                return "OMS-CJK"
            except TTFError:
                continue
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    return "STSong-Light"


def write_pdf(rows: list[dict], meta: ExportMeta) -> bytes:
    if len(rows) > PDF_ROW_LIMIT:
        raise ExportTooLarge("PDF is limited to 2,000 rows. Download Excel instead.")
    from html import escape
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import LongTable, PageBreak, Paragraph, SimpleDocTemplate, Spacer, TableStyle

    font = _pdf_font()
    output = BytesIO()
    doc = SimpleDocTemplate(output, pagesize=landscape(A4), title=meta.question,
                            leftMargin=36, rightMargin=36, topMargin=32, bottomMargin=30)
    body = ParagraphStyle("body", fontName=font, fontSize=8, leading=11, wordWrap="CJK")
    title = ParagraphStyle("title", parent=body, fontSize=16, leading=21, spaceAfter=8)
    small = ParagraphStyle("small", parent=body, fontSize=7, leading=9)

    def paragraph(value, style=body):
        text = "" if value is None else str(cell_value(value))
        return Paragraph(escape(text).replace("\n", "<br/>"), style)

    def table(data, widths, header=False):
        entries = LongTable(data, colWidths=widths, repeatRows=int(header), splitInRow=1, hAlign="LEFT")
        entries.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("BACKGROUND", (0, 0), (-1 if header else 0, 0 if header else -1), colors.HexColor("#d9e8ee")),
            ("LINEBELOW", (0, 0), (-1, -1), 0.3, colors.HexColor("#c6d6df")),
        ]))
        return entries

    summary = " · ".join([meta.definition, meta.data_source, meta.exported_at, f"{len(rows)} rows"])
    story = [paragraph(meta.question, title), paragraph(summary), Spacer(1, 12)]
    width = doc.width - 12
    if rows:
        keys = list(rows[0])
        for start in range(0, len(keys), 9):
            band = keys[start:start + 9]
            data = [[paragraph(key) for key in band]]
            data.extend([paragraph(row.get(key)) for key in band] for row in rows)
            widths = [width / len(band)] * len(band)
            if len(keys) > 9:
                if start:
                    story.append(PageBreak())
                story.append(paragraph(f"Columns {start + 1}–{start + len(band)} / {len(keys)}"))
                for n, line in enumerate(data):
                    line.insert(0, paragraph(n or "Row"))
                widths = [32] + [(width - 32) / len(band)] * len(band)
            story.append(table(data, widths, header=True))
    else:
        story.append(paragraph("No matching records"))
    story.extend([PageBreak(), paragraph("Query notes", title)])
    details = [[paragraph(key), paragraph(value, small if key == "SQL" else body)] for key, value in query_notes(meta)]
    story.append(table(details, [96, width - 96]))
    doc.build(story)
    return output.getvalue()
