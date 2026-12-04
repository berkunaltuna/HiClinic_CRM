"""Pipeline board configuration: which stage columns exist, their order, names and colours.

Stored on the single clinic_settings row so every staff member sees the same board.
Stage keys are what ``customers.stage`` holds; renaming a stage only changes its label,
so existing leads stay where they are. Removing a stage moves its leads to another one.
"""

from __future__ import annotations

import re

from datetime import date
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session, joinedload, selectinload

from app.auth.deps import get_current_user, require_admin
from app.core.config import settings
from app.db.models import Customer, CustomerTag, User
from app.db.session import get_db
from app.services.audit import record_audit
from app.services.customer_export import build_customer_export
from app.services.messaging_automations import get_clinic_settings

router = APIRouter(prefix="/pipeline", tags=["pipeline"])

DEFAULT_STAGES: list[dict[str, str]] = [
    {"key": "new", "label": "New", "color": "#3b82f6"},
    {"key": "contacted", "label": "Contacted", "color": "#3b82f6"},
    {"key": "waiting_for_response", "label": "Waiting For Response", "color": "#3b82f6"},
    {"key": "interested", "label": "Interested", "color": "#3b82f6"},
    {"key": "photos_requested", "label": "Photos Requested", "color": "#0ea5e9"},
    {"key": "appointment_booked", "label": "Appointment Booked", "color": "#6366f1"},
    {"key": "online_consultation", "label": "Online Consultation", "color": "#14b8a6"},
    {"key": "pro_forma_sent", "label": "Pro Forma Sent", "color": "#6366f1"},
    {"key": "waiting_on_dates", "label": "Waiting on Dates", "color": "#6366f1"},
    {"key": "deposit_requested", "label": "Deposit Requested", "color": "#f59e0b"},
    {"key": "deposit_paid", "label": "Deposit Paid", "color": "#10b981"},
    {"key": "treatment_completed", "label": "Treatment Completed", "color": "#10b981"},
    {"key": "lost", "label": "Lost", "color": "#94a3b8"},
]

# The system writes these stages itself (new leads, event bookings, lost-reason flow),
# so they can be renamed and moved but not removed.
PROTECTED_STAGES = ("new", "appointment_booked", "lost")

_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_KEY_RE = re.compile(r"^[a-z0-9_]{1,40}$")


class StageIn(BaseModel):
    key: str | None = Field(default=None, max_length=40)
    label: str = Field(min_length=1, max_length=40)
    color: str = "#94a3b8"


class StagesUpdate(BaseModel):
    stages: list[StageIn] = Field(min_length=1, max_length=40)
    # Where leads of a removed stage go: {removed_key: target_key}. Unlisted ones go to "new".
    reassign: dict[str, str] = Field(default_factory=dict)


class StageOut(BaseModel):
    key: str
    label: str
    color: str


class StagesOut(BaseModel):
    stages: list[StageOut]
    protected: list[str]


def current_stages(db: Session) -> list[dict[str, str]]:
    clinic = get_clinic_settings(db)
    saved = clinic.pipeline_stages
    if isinstance(saved, list) and saved:
        return saved
    return [dict(s) for s in DEFAULT_STAGES]


def _slug(label: str, taken: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")[:34] or "stage"
    key, n = base, 2
    while key in taken:
        key = f"{base}_{n}"
        n += 1
    return key


def _out(stages: list[dict[str, str]]) -> StagesOut:
    return StagesOut(stages=[StageOut(**s) for s in stages], protected=list(PROTECTED_STAGES))


@router.get("/stages", response_model=StagesOut)
def get_stages(db: Session = Depends(get_db), user: User = Depends(get_current_user)) -> StagesOut:
    return _out(current_stages(db))


@router.put("/stages", response_model=StagesOut)
def update_stages(payload: StagesUpdate, db: Session = Depends(get_db), admin: User = Depends(require_admin)) -> StagesOut:
    before = current_stages(db)
    taken: set[str] = set()
    cleaned: list[dict[str, str]] = []
    for s in payload.stages:
        label = s.label.strip()
        if not label:
            raise HTTPException(status_code=422, detail="Stage names can't be empty")
        if not _COLOR_RE.match(s.color):
            raise HTTPException(status_code=422, detail=f"Invalid colour for '{label}'")
        if s.key:
            if not _KEY_RE.match(s.key):
                raise HTTPException(status_code=422, detail=f"Invalid stage key '{s.key}'")
            if s.key in taken:
                raise HTTPException(status_code=422, detail=f"Stage '{s.key}' is listed twice")
            key = s.key
        else:
            key = _slug(label, taken | {b["key"] for b in before})
        taken.add(key)
        cleaned.append({"key": key, "label": label, "color": s.color.lower()})

    missing = [k for k in PROTECTED_STAGES if k not in taken]
    if missing:
        raise HTTPException(status_code=422, detail=f"These stages can't be removed: {', '.join(missing)}")

    removed = [b["key"] for b in before if b["key"] not in taken]
    moved = 0
    for key in removed:
        target = payload.reassign.get(key, "new")
        if target not in taken:
            raise HTTPException(status_code=422, detail=f"Can't move leads from '{key}' to unknown stage '{target}'")
        moved += db.query(Customer).filter(Customer.stage == key).update({Customer.stage: target}, synchronize_session=False)

    clinic = get_clinic_settings(db)
    clinic.pipeline_stages = cleaned
    record_audit(
        db,
        actor=admin,
        action="pipeline.stages_updated",
        entity_type="clinic_settings",
        before={"stages": before},
        after={"stages": cleaned, "removed": removed, "reassign": payload.reassign, "leads_moved": moved},
    )
    db.commit()
    return _out(cleaned)


XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class ExportRequest(BaseModel):
    # The leads to export, in board order. Empty = every customer you can see.
    ids: list[UUID] = Field(default_factory=list, max_length=20000)


@router.post("/export.xlsx")
def export_customers(payload: ExportRequest, db: Session = Depends(get_db), user: User = Depends(get_current_user)) -> Response:
    q = db.query(Customer).options(joinedload(Customer.owner), selectinload(Customer.deals), selectinload(Customer.tags).joinedload(CustomerTag.tag))
    if not settings.share_customers_across_users:
        q = q.filter(Customer.owner_user_id == user.id)
    if payload.ids:
        found = {c.id: c for c in q.filter(Customer.id.in_(payload.ids)).all()}
        customers = [found[i] for i in payload.ids if i in found]
    else:
        customers = q.order_by(Customer.created_at.desc()).all()

    labels = {s["key"]: s["label"] for s in current_stages(db)}
    content = build_customer_export(db, customers, labels)
    record_audit(
        db,
        actor=user,
        action="customers.exported",
        entity_type="customer",
        metadata={"count": len(customers), "with_notes": True},
    )
    db.commit()
    filename = f"customers-with-notes-{date.today().isoformat()}.xlsx"
    return Response(
        content=content,
        media_type=XLSX_MEDIA_TYPE,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
