"""Excel export of customers with the staff notes written on each one.

Sheet "Customers": one row per customer, all notes (newest first) in a wrapped "Notes" cell.
Sheet "Notes": one row per note, for filtering or sorting notes on their own.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from io import BytesIO
from zoneinfo import ZoneInfo

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app.db.models import Customer, Interaction, User

NOTE_SUBJECT = "Internal note"
EXPORT_TZ = ZoneInfo("Europe/Istanbul")


def note_filter():
    """Staff notes: the lead drawer saves them as "Internal note"; the contact page used to save
    them as outbound WhatsApp rows with no subject and no provider message id (never sent)."""
    return or_(
        Interaction.subject == NOTE_SUBJECT,
        and_(
            Interaction.channel == "whatsapp",
            Interaction.direction == "outbound",
            Interaction.subject.is_(None),
            Interaction.provider_message_id.is_(None),
        ),
    )


def _fmt(dt: datetime | None, with_time: bool = True) -> str:
    if dt is None:
        return ""
    if dt.tzinfo is not None:
        dt = dt.astimezone(EXPORT_TZ)
    return dt.strftime("%Y-%m-%d %H:%M" if with_time else "%Y-%m-%d")


def _money(value) -> float | str:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return ""
    return n if n > 0 else ""


CUSTOMER_HEADERS = [
    "Name", "Phone", "Email", "Stage", "Treatment", "Lead source", "Lead form", "Tags",
    "Owner", "Created", "Next follow-up", "Quote (€)", "Deposit (€)", "Lost reason",
    "Note count", "Latest note", "Notes",
]
WIDTHS = [24, 18, 28, 20, 20, 14, 22, 24, 24, 16, 16, 11, 11, 18, 10, 40, 70]


def _style_header(ws, widths: list[int]) -> None:
    fill = PatternFill("solid", fgColor="1E6796")
    for i, w in enumerate(widths, start=1):
        cell = ws.cell(row=1, column=i)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = fill
        cell.alignment = Alignment(vertical="center")
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "B2"
    ws.auto_filter.ref = ws.dimensions


def build_customer_export(db: Session, customers: list[Customer], stage_labels: dict[str, str]) -> bytes:
    ids = [c.id for c in customers]
    notes_by_customer: dict = defaultdict(list)
    if ids:
        rows = (
            db.query(Interaction)
            .filter(Interaction.customer_id.in_(ids), note_filter())
            .order_by(Interaction.occurred_at.desc())
            .all()
        )
        for n in rows:
            if (n.content or "").strip():
                notes_by_customer[n.customer_id].append(n)
        author_ids = {n.owner_user_id for n in rows if n.owner_user_id}
        authors = dict(db.query(User.id, User.email).filter(User.id.in_(author_ids)).all()) if author_ids else {}
    else:
        authors = {}

    wb = Workbook()
    ws = wb.active
    ws.title = "Customers"
    ws.append(CUSTOMER_HEADERS)
    wrap = Alignment(wrap_text=True, vertical="top")
    top = Alignment(vertical="top")

    notes_ws = wb.create_sheet("Notes")
    notes_ws.append(["Customer", "Phone", "Stage", "Date", "Written by", "Note"])

    for c in customers:
        deal = c.latest_deal
        notes = notes_by_customer.get(c.id, [])
        stage = stage_labels.get(c.stage) or (c.stage or "").replace("_", " ").title()
        notes_text = "\n\n".join(
            f"[{_fmt(n.occurred_at)}{' · ' + authors[n.owner_user_id] if n.owner_user_id in authors else ''}]\n{n.content.strip()}"
            for n in notes
        )
        ws.append([
            c.name,
            c.phone or "",
            c.email or "",
            stage,
            (deal.treatment_interest if deal else "") or "",
            c.lead_source or "",
            c.form_name or c.campaign_name or "",
            ", ".join(t.replace("service:", "") for t in c.tag_names),
            c.owner.email if getattr(c, "owner", None) else "",
            _fmt(c.created_at, with_time=False),
            _fmt(c.next_follow_up_at),
            _money(getattr(deal, "quote_amount", None)) if deal else "",
            _money(getattr(deal, "amount", None)) if deal else "",
            (deal.lost_reason if deal else "") or "",
            len(notes),
            notes[0].content.strip() if notes else "",
            notes_text,
        ])
        r = ws.max_row
        for col in range(1, len(CUSTOMER_HEADERS) + 1):
            ws.cell(row=r, column=col).alignment = top
        ws.cell(row=r, column=16).alignment = wrap
        ws.cell(row=r, column=17).alignment = wrap

        for n in notes:
            notes_ws.append([
                c.name, c.phone or "", stage, _fmt(n.occurred_at),
                authors.get(n.owner_user_id, ""), n.content.strip(),
            ])
            notes_ws.cell(row=notes_ws.max_row, column=6).alignment = wrap

    _style_header(ws, WIDTHS)
    _style_header(notes_ws, [24, 18, 20, 16, 24, 80])

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()
