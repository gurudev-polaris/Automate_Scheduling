from __future__ import annotations

import csv
import io
from html import escape

from django.http import HttpResponse

from core.csv_utils import sanitize_csv_cell
from core.time_utils import format_minutes


def _format_topics(slot) -> str:
    parts = []
    for alloc in slot.allocations.all():
        part = f" ({alloc.part_index}/{alloc.part_total})" if alloc.part_total > 1 else ""
        done = "✓" if alloc.is_delivered else ""
        parts.append(f"{alloc.syllabus_node.code}{part} [{alloc.allocated_weight}]{done}")
    return "; ".join(parts)


def timetable_rows(slots) -> tuple[list[str], list[list[str]]]:
    headers = [
        "Date",
        "Time (IST)",
        "Slot",
        "Section",
        "Subject",
        "Mentor",
        "Role",
        "Room",
        "Status",
        "Topics",
    ]
    rows: list[list[str]] = []
    for s in slots:
        time_str = f"{format_minutes(s.start_minute)}-{format_minutes(s.end_minute)}"
        subj_str = s.subject.code if s.subject_id else (s.notes or "EVENT")
        mentor_str = s.assigned_mentor.full_name if s.assigned_mentor_id else (
            "Pending Split" if s.status == "PENDING_SPLIT" else "-"
        )
        room_str = s.room.code if s.room_id else "-"
        rows.append(
            [
                s.date.isoformat(),
                time_str,
                str(s.slot_index),
                s.section.code,
                subj_str,
                mentor_str,
                s.mentor_assignment_role or "-",
                room_str,
                s.status,
                _format_topics(s),
            ]
        )
    return headers, rows


def progress_rows(report: dict) -> tuple[list[str], list[list[str]]]:
    headers = [
        "Section",
        "Subject",
        "Total Weight",
        "Planned to Date",
        "Delivered",
        "Planned %",
        "Delivered %",
        "Slippage %",
        "Status",
    ]
    rows = [
        [
            r["section_code"],
            r["subject_code"],
            str(r["total_weight"]),
            str(r["planned_to_date"]),
            str(r["delivered"]),
            f"{r['planned_pct']}%",
            f"{r['delivered_pct']}%",
            f"{r['slippage_pct']}%",
            "BEHIND" if r["is_behind"] else "ON_TRACK",
        ]
        for r in report["by_subject"]
    ]
    return headers, rows


def build_csv_response(headers: list[str], rows: list[list[str]], filename: str) -> HttpResponse:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([sanitize_csv_cell(h) for h in headers])
    for row in rows:
        writer.writerow([sanitize_csv_cell(cell) for cell in row])
    resp = HttpResponse(buf.getvalue(), content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = f'attachment; filename="{filename}"'
    return resp


def _build_html_table(title: str, subtitle: str, headers: list[str], rows: list[list[str]]) -> str:
    head_html = "".join(f"<th>{escape(h)}</th>" for h in headers)
    body_html = "".join(
        "<tr>" + "".join(f"<td>{escape(str(c))}</td>" for c in row) + "</tr>"
        for row in rows
    )
    return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8" />
<style>
  @page {{ size: A4 landscape; margin: 12mm; }}
  body {{ font-family: sans-serif; font-size: 9px; color: #0f172a; }}
  h1 {{ font-size: 16px; margin: 0 0 4px 0; }}
  p {{ margin: 0 0 10px 0; color: #475569; }}
  table {{ width: 100%; border-collapse: collapse; }}
  th, td {{ border: 1px solid #cbd5e1; padding: 4px 6px; text-align: left; vertical-align: top; }}
  th {{ background: #e2e8f0; font-weight: bold; }}
</style>
</head>
<body>
  <h1>{escape(title)}</h1>
  <p>{escape(subtitle)}</p>
  <table>
    <thead><tr>{head_html}</tr></thead>
    <tbody>{body_html}</tbody>
  </table>
</body>
</html>"""


def _render_reportlab_pdf(title: str, subtitle: str, headers: list[str], rows: list[list[str]]) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(A4), leftMargin=24, rightMargin=24, topMargin=24, bottomMargin=24)
    styles = getSampleStyleSheet()
    elements = [
        Paragraph(escape(title), styles["Heading2"]),
        Paragraph(escape(subtitle), styles["Normal"]),
        Spacer(1, 10),
    ]
    data = [headers] + [[str(c) for c in row] for row in rows]
    table = Table(data, repeatRows=1)
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e2e8f0")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#0f172a")),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, -1), 7),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#cbd5e1")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f8fafc")]),
            ]
        )
    )
    elements.append(table)
    doc.build(elements)
    return buf.getvalue()


def build_pdf_response(
    *,
    title: str,
    subtitle: str,
    headers: list[str],
    rows: list[list[str]],
    filename: str,
) -> HttpResponse:
    """Render PDF via WeasyPrint HTML-to-PDF when system libs exist, else ReportLab fallback."""
    pdf_bytes: bytes
    engine = "weasyprint"
    try:
        import weasyprint

        html = _build_html_table(title, subtitle, headers, rows)
        pdf_bytes = weasyprint.HTML(string=html).write_pdf()
    except (ImportError, OSError):
        engine = "reportlab"
        pdf_bytes = _render_reportlab_pdf(title, subtitle, headers, rows)

    resp = HttpResponse(pdf_bytes, content_type="application/pdf")
    resp["Content-Disposition"] = f'attachment; filename="{filename}"'
    resp["X-PDF-Engine"] = engine
    return resp
