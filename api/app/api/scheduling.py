"""Staff side of doctor scheduling: availability, appointments and booking invitations.

Every route checks the caller's role (app.services.photo_permissions.PERMISSIONS) and the
doctors they may act for (app.services.scheduling.doctor_scope): doctors only themselves,
assistants only their assigned doctors, admins everyone. Patient-level routes also check the
caller's access to that patient. Out-of-scope doctors, appointments and patients are 404.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from app.auth.deps import get_authenticated_user
from app.core.config import settings
from app.db.models import (
    Appointment,
    AppointmentNotification,
    BookingInvitation,
    Customer,
    Deal,
    DealStatus,
    DoctorAvailabilityException,
    DoctorAvailabilityRule,
    User,
)
from app.db.session import get_db
from app.services import scheduling as sch
from app.services import scheduling_email as mail
from app.services.audit import record_audit
from app.services.booking_portal_auth import generate_token, invitation_state
from app.services.photo_permissions import CRM_STAFF, can_access_customer, require_permission, role_of
from app.services.photo_portal_auth import hash_token

router = APIRouter(tags=["scheduling"])


# --- schemas ----------------------------------------------------------------------------


class DoctorOut(BaseModel):
    id: UUID
    email: str
    display_name: str | None = None
    appointment_types: list[str] = []


class SchedulingMeOut(BaseModel):
    role: str
    can_manage_availability: bool
    can_invite: bool
    default_timezone: str
    timezones: list[str]
    doctors: list[DoctorOut]


class RuleIn(BaseModel):
    doctor_user_id: UUID
    appointment_type: str = Field(default="consultation", min_length=1, max_length=80)
    starts_on: date
    ends_on: date
    weekdays: list[int] = Field(min_length=1, max_length=7)
    start_time: time
    end_time: time
    timezone: str = Field(min_length=1, max_length=64)
    slot_minutes: int = Field(default=30, ge=5, le=480)
    buffer_minutes: int = Field(default=0, ge=0, le=240)
    min_notice_minutes: int = Field(default=1440, ge=0, le=60 * 24 * 60)
    location_type: Literal["in_person", "online"] = "in_person"
    location: str | None = Field(default=None, max_length=300)
    video_url: str | None = Field(default=None, max_length=500)
    acknowledged_conflict_ids: list[UUID] = []

    @field_validator("weekdays")
    @classmethod
    def _weekdays(cls, v: list[int]) -> list[int]:
        if any(d < 1 or d > 7 for d in v):
            raise ValueError("weekdays are ISO numbers: Monday=1 to Sunday=7")
        return sorted(set(v))

    @field_validator("appointment_type")
    @classmethod
    def _type(cls, v: str) -> str:
        return v.strip().lower().replace(" ", "_")


class RuleOut(BaseModel):
    id: UUID
    doctor_user_id: UUID
    appointment_type: str
    starts_on: date
    ends_on: date
    weekdays: list[int]
    start_time: time
    end_time: time
    timezone: str
    slot_minutes: int
    buffer_minutes: int
    min_notice_minutes: int
    location_type: str
    location: str | None = None
    video_url: str | None = None
    created_by_email: str | None = None
    updated_by_email: str | None = None
    created_at: datetime
    updated_at: datetime


class AcknowledgeIn(BaseModel):
    acknowledged_conflict_ids: list[UUID] = []


class ExceptionIn(BaseModel):
    doctor_user_id: UUID
    # Local wall-clock times in `timezone` (the server converts them to UTC).
    starts_local: datetime
    ends_local: datetime
    timezone: str = Field(min_length=1, max_length=64)
    reason: str | None = Field(default=None, max_length=200)
    acknowledged_conflict_ids: list[UUID] = []


class ExceptionOut(BaseModel):
    id: UUID
    doctor_user_id: UUID
    starts_at: datetime
    ends_at: datetime
    timezone: str
    reason: str | None = None
    created_by_email: str | None = None
    created_at: datetime


class WindowOut(BaseModel):
    day: date
    starts_at: datetime
    ends_at: datetime
    rule_id: UUID
    appointment_type: str
    location_type: str


class SlotOut(BaseModel):
    starts_at: datetime
    ends_at: datetime


class StaffAppointmentOut(BaseModel):
    id: UUID
    customer_id: UUID
    patient_name: str | None = None
    doctor_user_id: UUID
    doctor_name: str | None = None
    deal_id: UUID | None = None
    deal_label: str | None = None
    starts_at: datetime
    ends_at: datetime
    timezone: str | None = None
    appointment_type: str
    status: str
    location_type: str | None = None
    location: str | None = None
    video_url: str | None = None
    source: str | None = None
    booking_invitation_id: UUID | None = None
    created_by_email: str | None = None
    cancelled_at: datetime | None = None
    cancelled_by_actor: str | None = None
    cancel_reason: str | None = None
    notes: str | None = None
    emails: list[dict] = []
    created_at: datetime
    updated_at: datetime


class CalendarOut(BaseModel):
    doctor: DoctorOut
    start: date
    end: date
    rules: list[RuleOut]
    exceptions: list[ExceptionOut]
    windows: list[WindowOut]
    appointments: list[StaffAppointmentOut]


class StaffBookIn(BaseModel):
    customer_id: UUID
    doctor_user_id: UUID
    appointment_type: str = Field(min_length=1, max_length=80)
    starts_at: datetime
    deal_id: UUID | None = None
    notes: str | None = Field(default=None, max_length=2000)


class RescheduleIn(BaseModel):
    starts_at: datetime


class CancelIn(BaseModel):
    reason: str | None = Field(default=None, max_length=300)


class InvitationIn(BaseModel):
    doctor_user_id: UUID
    appointment_type: str = Field(min_length=1, max_length=80)
    window_starts_on: date
    window_ends_on: date
    deal_id: UUID | None = None
    delivery: Literal["email", "whatsapp", "copy"] = "email"


class InvitationOut(BaseModel):
    id: UUID
    customer_id: UUID
    doctor_user_id: UUID
    doctor_name: str | None = None
    appointment_type: str
    window_starts_on: date
    window_ends_on: date
    deal_id: UUID | None = None
    expires_at: datetime
    delivery: str
    state: str  # active | booked | expired | revoked
    email_status: str | None = None
    use_count: int
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None
    revoke_reason: str | None = None
    created_by_email: str | None = None
    created_at: datetime
    appointment: StaffAppointmentOut | None = None


class IssuedInvitationOut(BaseModel):
    invitation: InvitationOut
    # Only when not emailed: shown once to staff to copy or send by WhatsApp.
    booking_url: str | None = None
    available_slot_count: int
    patient_first_name: str
    whatsapp_phone: str | None = None


class InvitationOptionsOut(BaseModel):
    doctors: list[DoctorOut]
    assigned_doctor_id: UUID | None = None
    deals: list[dict]
    has_email: bool
    whatsapp_phone: str | None = None
    patient_first_name: str
    default_timezone: str


class RevokeIn(BaseModel):
    reason: str | None = Field(default=None, max_length=200)


class SharedIn(BaseModel):
    channel: Literal["whatsapp", "copy"]


# --- helpers ----------------------------------------------------------------------------


def _email_of(db: Session, user_id: UUID | None) -> str | None:
    if user_id is None:
        return None
    u = db.get(User, user_id)
    return u.email if u else None


def _doctor_out(db: Session, doctor: User, *, with_types: bool = False) -> DoctorOut:
    types: list[str] = []
    if with_types:
        today = sch.today_in(sch.zone(settings.clinic_timezone))
        types = sorted({r.appointment_type for r in sch.active_rules(db, doctor.id) if r.ends_on >= today})
    return DoctorOut(id=doctor.id, email=doctor.email, display_name=sch.doctor_display_name(db, doctor), appointment_types=types)


def _doctors_in_scope(db: Session, user: User, purpose: str) -> list[User]:
    scope = sch.doctor_scope(db, user, purpose)
    q = db.query(User).filter(User.role == "doctor")
    if scope is not None:
        if not scope:
            return []
        q = q.filter(User.id.in_(scope))
    return q.order_by(User.email.asc()).all()


def _rule_out(db: Session, r: DoctorAvailabilityRule) -> RuleOut:
    return RuleOut(
        id=r.id,
        doctor_user_id=r.doctor_user_id,
        appointment_type=r.appointment_type,
        starts_on=r.starts_on,
        ends_on=r.ends_on,
        weekdays=sorted(int(d) for d in r.weekdays or []),
        start_time=r.start_time,
        end_time=r.end_time,
        timezone=r.timezone,
        slot_minutes=r.slot_minutes,
        buffer_minutes=r.buffer_minutes,
        min_notice_minutes=r.min_notice_minutes,
        location_type=r.location_type,
        location=r.location,
        video_url=r.video_url,
        created_by_email=_email_of(db, r.created_by_user_id),
        updated_by_email=_email_of(db, r.updated_by_user_id),
        created_at=r.created_at,
        updated_at=r.updated_at,
    )


def _exception_out(db: Session, e: DoctorAvailabilityException) -> ExceptionOut:
    return ExceptionOut(
        id=e.id,
        doctor_user_id=e.doctor_user_id,
        starts_at=e.starts_at,
        ends_at=e.ends_at,
        timezone=e.timezone,
        reason=e.reason,
        created_by_email=_email_of(db, e.created_by_user_id),
        created_at=e.created_at,
    )


def _appointment_out(db: Session, a: Appointment) -> StaffAppointmentOut:
    deal = a.deal
    emails = [
        {
            "kind": n.kind,
            "status": (n.outbound_message.status if n.outbound_message is not None else n.status),
            "reason": n.reason,
            "created_at": n.created_at.isoformat() if n.created_at else None,
        }
        for n in db.query(AppointmentNotification)
        .filter(AppointmentNotification.appointment_id == a.id)
        .order_by(AppointmentNotification.created_at.asc())
    ]
    return StaffAppointmentOut(
        id=a.id,
        customer_id=a.customer_id,
        patient_name=a.customer.name if a.customer else None,
        doctor_user_id=a.doctor_user_id,
        doctor_name=sch.doctor_display_name(db, a.doctor),
        deal_id=a.deal_id,
        deal_label=(f"{deal.treatment_interest or 'Enquiry'} ({getattr(deal.status, 'value', deal.status)})" if deal else None),
        starts_at=a.starts_at,
        ends_at=a.ends_at,
        timezone=a.timezone,
        appointment_type=a.appointment_type,
        status=a.status,
        location_type=a.location_type,
        location=a.location,
        video_url=a.video_url,
        source=a.source,
        booking_invitation_id=a.booking_invitation_id,
        created_by_email=_email_of(db, a.created_by_user_id),
        cancelled_at=a.cancelled_at,
        cancelled_by_actor=a.cancelled_by_actor,
        cancel_reason=a.cancel_reason,
        notes=a.notes,
        emails=emails,
        created_at=a.created_at,
        updated_at=a.updated_at,
    )


def _date_range(start: date, end: date, max_days: int) -> None:
    if end < start:
        raise HTTPException(status_code=422, detail="The end date must be on or after the start date")
    if (end - start).days + 1 > max_days:
        raise HTTPException(status_code=422, detail=f"Choose a period of at most {max_days} days")


def _validate_rule(payload: RuleIn, *, existing: DoctorAvailabilityRule | None = None) -> sch.RuleSpec:
    tz = sch.zone(payload.timezone)
    today = sch.today_in(tz)
    if payload.ends_on < payload.starts_on:
        raise HTTPException(status_code=422, detail="The end date must be on or after the start date")
    if (payload.ends_on - payload.starts_on).days + 1 > 366:
        raise HTTPException(status_code=422, detail="Availability can cover at most one year at a time")
    starts_changed = existing is None or existing.starts_on != payload.starts_on
    if starts_changed and payload.starts_on < today:
        raise HTTPException(status_code=422, detail="Availability cannot start in the past")
    if payload.ends_on < today:
        raise HTTPException(status_code=422, detail="Availability cannot end in the past")
    if payload.end_time <= payload.start_time:
        raise HTTPException(status_code=422, detail="The end time must be after the start time")
    window = (datetime.combine(date.min, payload.end_time) - datetime.combine(date.min, payload.start_time)).seconds // 60
    if payload.slot_minutes > window:
        raise HTTPException(status_code=422, detail=f"A {payload.slot_minutes}-minute appointment does not fit between these hours")
    location = (payload.location or "").strip() or None
    video = (payload.video_url or "").strip() or None
    if payload.location_type == "in_person" and not location:
        raise HTTPException(status_code=422, detail="Enter the address or room for in-person appointments")
    if video and not video.lower().startswith(("https://", "http://")):
        raise HTTPException(status_code=422, detail="The video-call link must start with https://")
    if payload.location_type == "in_person":
        video = None
    spec = sch.RuleSpec(
        id=existing.id if existing else None,
        doctor_user_id=payload.doctor_user_id,
        appointment_type=payload.appointment_type,
        starts_on=payload.starts_on,
        ends_on=payload.ends_on,
        weekdays=payload.weekdays,
        start_time=payload.start_time.replace(second=0, microsecond=0),
        end_time=payload.end_time.replace(second=0, microsecond=0),
        timezone=payload.timezone,
        slot_minutes=payload.slot_minutes,
        buffer_minutes=payload.buffer_minutes,
        min_notice_minutes=payload.min_notice_minutes,
        location_type=payload.location_type,
        location=location,
        video_url=video,
    )
    if not sch.rule_windows(spec, spec.starts_on, spec.ends_on):
        raise HTTPException(status_code=422, detail="None of the selected weekdays fall between these dates")
    return spec


def _rule_snapshot(spec: sch.RuleSpec | DoctorAvailabilityRule) -> dict:
    s = spec if isinstance(spec, sch.RuleSpec) else sch.RuleSpec.of(spec)
    return {
        "appointment_type": s.appointment_type,
        "starts_on": str(s.starts_on),
        "ends_on": str(s.ends_on),
        "weekdays": s.weekdays,
        "start_time": s.start_time.strftime("%H:%M"),
        "end_time": s.end_time.strftime("%H:%M"),
        "timezone": s.timezone,
        "slot_minutes": s.slot_minutes,
        "buffer_minutes": s.buffer_minutes,
        "min_notice_minutes": s.min_notice_minutes,
        "location_type": s.location_type,
        "location": s.location,
        "video_url": s.video_url,
    }


def _check_overlap(db: Session, spec: sch.RuleSpec) -> None:
    others = [sch.RuleSpec.of(r) for r in sch.active_rules(db, spec.doctor_user_id)]
    clash = sch.overlapping_rule(spec, others)
    if clash is not None:
        days = ", ".join(["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"][d - 1] for d in clash.weekdays)
        raise HTTPException(
            status_code=409,
            detail={
                "code": "availability_overlap",
                "message": (
                    f"This overlaps existing availability ({clash.appointment_type.replace('_', ' ')}, "
                    f"{clash.starts_on:%d %b %Y} to {clash.ends_on:%d %b %Y}, {days} "
                    f"{clash.start_time:%H:%M}-{clash.end_time:%H:%M} {clash.timezone}). Edit that availability instead."
                ),
                "rule_id": str(clash.id),
            },
        )


def _get_rule(db: Session, user: User, rule_id: UUID) -> DoctorAvailabilityRule:
    rule = db.get(DoctorAvailabilityRule, rule_id)
    if rule is None or rule.archived_at is not None:
        raise HTTPException(status_code=404, detail="Availability not found")
    sch.require_doctor_access(db, user, rule.doctor_user_id, "availability")
    return rule


def _get_appointment(db: Session, user: User, appointment_id: UUID, *, lock: bool = False) -> Appointment:
    q = db.query(Appointment).filter(Appointment.id == appointment_id)
    if lock:
        q = q.with_for_update()
    appt = q.first()
    if appt is None or not sch.can_access_appointment(db, user, appt):
        raise HTTPException(status_code=404, detail="Appointment not found")
    return appt


def _get_customer(db: Session, user: User, customer_id: UUID) -> Customer:
    customer = db.get(Customer, customer_id)
    if customer is None or not can_access_customer(db, user, customer):
        raise HTTPException(status_code=404, detail="Patient not found")
    return customer


class DealSelectionRequired(HTTPException):
    def __init__(self, deals: list[Deal]):
        super().__init__(
            status_code=409,
            detail={
                "code": "deal_selection_required",
                "message": "This patient has more than one open enquiry. Choose which one this appointment is for.",
                "deals": [{"id": str(d.id), "label": f"{d.treatment_interest or 'Enquiry'} ({getattr(d.status, 'value', d.status)})"} for d in deals],
            },
        )


def resolve_deal(db: Session, customer: Customer, deal_id: UUID | None) -> Deal | None:
    """The chosen enquiry, or the patient's only open one. Several open and none chosen: ask."""
    if deal_id is not None:
        deal = db.get(Deal, deal_id)
        if deal is None or deal.customer_id != customer.id:
            raise HTTPException(status_code=422, detail="That enquiry does not belong to this patient")
        return deal
    open_deals = (
        db.query(Deal).filter(Deal.customer_id == customer.id, Deal.status == DealStatus.open).order_by(Deal.created_at.desc()).all()
    )
    if len(open_deals) > 1:
        raise DealSelectionRequired(open_deals)
    return open_deals[0] if open_deals else None


def _whatsapp_phone(user: User, customer: Customer) -> str | None:
    # Same rule as photo links: only CRM staff get the patient's number for WhatsApp.
    if role_of(user) not in CRM_STAFF or customer.can_contact is False:
        return None
    return (customer.phone or "").strip() or None


def booking_url(token: str) -> str:
    # In the URL fragment: never sent to servers or in Referer headers.
    return f"{settings.frontend_base_url.rstrip('/')}/portal/book#token={token}"


def _invitation_out(db: Session, inv: BookingInvitation) -> InvitationOut:
    appt = (
        db.query(Appointment)
        .filter(Appointment.booking_invitation_id == inv.id)
        .order_by((Appointment.status == sch.CANCELLED).asc(), Appointment.created_at.desc())
        .first()
    )
    state = invitation_state(inv)
    if appt is not None and appt.status != sch.CANCELLED and state == "active":
        state = "booked"
    msg = inv.outbound_message
    return InvitationOut(
        id=inv.id,
        customer_id=inv.customer_id,
        doctor_user_id=inv.doctor_user_id,
        doctor_name=sch.doctor_display_name(db, inv.doctor),
        appointment_type=inv.appointment_type,
        window_starts_on=inv.window_starts_on,
        window_ends_on=inv.window_ends_on,
        deal_id=inv.deal_id,
        expires_at=inv.expires_at,
        delivery=inv.delivery,
        state=state,
        email_status=msg.status if msg is not None else None,
        use_count=inv.use_count,
        last_used_at=inv.last_used_at,
        revoked_at=inv.revoked_at,
        revoke_reason=inv.revoke_reason,
        created_by_email=inv.created_by.email if inv.created_by else None,
        created_at=inv.created_at,
        appointment=_appointment_out(db, appt) if appt is not None else None,
    )


# --- me / doctors -------------------------------------------------------------------------


@router.get("/scheduling/me", response_model=SchedulingMeOut)
def scheduling_me(db: Session = Depends(get_db), user: User = Depends(get_authenticated_user)) -> SchedulingMeOut:
    from zoneinfo import available_timezones

    can_manage = role_of(user) in ("admin", "doctor", "doctor_assistant")
    doctors = _doctors_in_scope(db, user, "availability") if can_manage else []
    return SchedulingMeOut(
        role=role_of(user),
        can_manage_availability=can_manage,
        can_invite=role_of(user) in CRM_STAFF | {"doctor", "doctor_assistant"},
        default_timezone=settings.clinic_timezone,
        timezones=sorted(z for z in available_timezones() if "/" in z and not z.startswith(("Etc/", "SystemV/", "posix/", "right/"))),
        doctors=[_doctor_out(db, d, with_types=True) for d in doctors],
    )


# --- availability calendar -------------------------------------------------------------------


@router.get("/scheduling/calendar", response_model=CalendarOut)
def calendar(
    doctor_id: UUID,
    start: date,
    end: date,
    db: Session = Depends(get_db),
    user: User = Depends(get_authenticated_user),
) -> CalendarOut:
    """Availability windows, exceptions and bookings for one doctor (local dates start..end)."""
    require_permission(user, "availability.manage")
    doctor = sch.require_doctor_access(db, user, doctor_id, "availability")
    _date_range(start, end, sch.MAX_CALENDAR_DAYS)
    rules = [r for r in sch.active_rules(db, doctor.id) if r.ends_on >= start - timedelta(days=1) and r.starts_on <= end + timedelta(days=1)]
    windows = []
    for r in rules:
        for w in sch.rule_windows(sch.RuleSpec.of(r), start, end):
            windows.append(WindowOut(day=w.day, starts_at=w.starts_at, ends_at=w.ends_at, rule_id=r.id, appointment_type=r.appointment_type, location_type=r.location_type))
    lo = datetime.combine(start - timedelta(days=1), time.min, tzinfo=sch.UTC)
    hi = datetime.combine(end + timedelta(days=2), time.min, tzinfo=sch.UTC)
    exceptions = [
        e
        for e in sch.active_exceptions(db, doctor.id, after=lo)
        if e.starts_at < hi
    ]
    appts = (
        db.query(Appointment)
        .filter(Appointment.doctor_user_id == doctor.id, Appointment.starts_at < hi, Appointment.ends_at > lo)
        .order_by(Appointment.starts_at.asc())
        .all()
    )
    return CalendarOut(
        doctor=_doctor_out(db, doctor, with_types=True),
        start=start,
        end=end,
        rules=[_rule_out(db, r) for r in rules],
        exceptions=[_exception_out(db, e) for e in exceptions],
        windows=sorted(windows, key=lambda w: w.starts_at),
        appointments=[_appointment_out(db, a) for a in appts],
    )


@router.post("/scheduling/rules", response_model=RuleOut, status_code=201)
def create_rule(payload: RuleIn, db: Session = Depends(get_db), user: User = Depends(get_authenticated_user)) -> RuleOut:
    require_permission(user, "availability.manage")
    sch.require_doctor_access(db, user, payload.doctor_user_id, "availability")
    spec = _validate_rule(payload)
    sch.lock_doctor(db, payload.doctor_user_id)
    _check_overlap(db, spec)
    rule = DoctorAvailabilityRule(
        doctor_user_id=spec.doctor_user_id,
        appointment_type=spec.appointment_type,
        starts_on=spec.starts_on,
        ends_on=spec.ends_on,
        weekdays=spec.weekdays,
        start_time=spec.start_time,
        end_time=spec.end_time,
        timezone=spec.timezone,
        slot_minutes=spec.slot_minutes,
        buffer_minutes=spec.buffer_minutes,
        min_notice_minutes=spec.min_notice_minutes,
        location_type=spec.location_type,
        location=spec.location,
        video_url=spec.video_url,
        created_by_user_id=user.id,
        updated_by_user_id=user.id,
    )
    db.add(rule)
    db.flush()
    record_audit(db, actor=user, action="availability.rule_created", entity_type="doctor_availability", entity_id=rule.id,
                 after=_rule_snapshot(spec), metadata={"doctor_user_id": str(spec.doctor_user_id)})
    db.commit()
    db.refresh(rule)
    return _rule_out(db, rule)


@router.put("/scheduling/rules/{rule_id}", response_model=RuleOut)
def update_rule(rule_id: UUID, payload: RuleIn, db: Session = Depends(get_db), user: User = Depends(get_authenticated_user)) -> RuleOut:
    """Change availability. Refused with the affected bookings (409 booking_conflicts) if any
    booked appointment would no longer be inside availability, unless each one is listed in
    acknowledged_conflict_ids (kept booked as it is). Bookings are never moved or cancelled here."""
    require_permission(user, "availability.manage")
    rule = _get_rule(db, user, rule_id)
    if payload.doctor_user_id != rule.doctor_user_id:
        raise HTTPException(status_code=422, detail="Availability cannot be moved to another doctor. Create it for that doctor instead.")
    sch.lock_doctor(db, rule.doctor_user_id)
    spec = _validate_rule(payload, existing=rule)
    _check_overlap(db, spec)
    proposed = [spec if r.id == rule.id else sch.RuleSpec.of(r) for r in sch.active_rules(db, rule.doctor_user_id)]
    exceptions = [(e.starts_at, e.ends_at) for e in sch.active_exceptions(db, rule.doctor_user_id, after=sch.now_utc())]
    kept = sch.enforce_no_conflicts(db, rule.doctor_user_id, proposed_rules=proposed, proposed_exceptions=exceptions,
                                    acknowledged=payload.acknowledged_conflict_ids)
    before = _rule_snapshot(rule)
    for f in ("appointment_type", "starts_on", "ends_on", "weekdays", "start_time", "end_time", "timezone", "slot_minutes",
              "buffer_minutes", "min_notice_minutes", "location_type", "location", "video_url"):
        setattr(rule, f, getattr(spec, f))
    rule.updated_by_user_id = user.id
    rule.updated_at = sch.now_utc()
    record_audit(db, actor=user, action="availability.rule_updated", entity_type="doctor_availability", entity_id=rule.id,
                 before=before, after=_rule_snapshot(spec),
                 metadata={"doctor_user_id": str(rule.doctor_user_id), "kept_outside_availability": [str(a.id) for a in kept]})
    db.commit()
    db.refresh(rule)
    return _rule_out(db, rule)


@router.post("/scheduling/rules/{rule_id}/archive", status_code=204, response_class=Response)
def archive_rule(rule_id: UUID, payload: AcknowledgeIn, db: Session = Depends(get_db), user: User = Depends(get_authenticated_user)) -> Response:
    require_permission(user, "availability.manage")
    rule = _get_rule(db, user, rule_id)
    sch.lock_doctor(db, rule.doctor_user_id)
    proposed = [sch.RuleSpec.of(r) for r in sch.active_rules(db, rule.doctor_user_id) if r.id != rule.id]
    exceptions = [(e.starts_at, e.ends_at) for e in sch.active_exceptions(db, rule.doctor_user_id, after=sch.now_utc())]
    kept = sch.enforce_no_conflicts(db, rule.doctor_user_id, proposed_rules=proposed, proposed_exceptions=exceptions,
                                    acknowledged=payload.acknowledged_conflict_ids)
    rule.archived_at = sch.now_utc()
    rule.archived_by_user_id = user.id
    record_audit(db, actor=user, action="availability.rule_removed", entity_type="doctor_availability", entity_id=rule.id,
                 before=_rule_snapshot(rule),
                 metadata={"doctor_user_id": str(rule.doctor_user_id), "kept_outside_availability": [str(a.id) for a in kept]})
    db.commit()
    return Response(status_code=204)


@router.post("/scheduling/exceptions", response_model=ExceptionOut, status_code=201)
def create_exception(payload: ExceptionIn, db: Session = Depends(get_db), user: User = Depends(get_authenticated_user)) -> ExceptionOut:
    """Time off. Refused with the affected bookings if it covers any booked appointment,
    unless each is acknowledged (kept booked)."""
    require_permission(user, "availability.manage")
    sch.require_doctor_access(db, user, payload.doctor_user_id, "availability")
    tz = sch.zone(payload.timezone)
    starts = sch.local_to_utc(payload.starts_local.replace(tzinfo=None, second=0, microsecond=0), tz)
    ends = sch.local_to_utc(payload.ends_local.replace(tzinfo=None, second=0, microsecond=0), tz)
    if ends <= starts:
        raise HTTPException(status_code=422, detail="The end must be after the start")
    if ends <= sch.now_utc():
        raise HTTPException(status_code=422, detail="Time off cannot be entirely in the past")
    if (ends - starts) > timedelta(days=366):
        raise HTTPException(status_code=422, detail="Time off can cover at most one year at a time")
    sch.lock_doctor(db, payload.doctor_user_id)
    rules = [sch.RuleSpec.of(r) for r in sch.active_rules(db, payload.doctor_user_id)]
    exceptions = [(e.starts_at, e.ends_at) for e in sch.active_exceptions(db, payload.doctor_user_id, after=sch.now_utc())]
    kept = sch.enforce_no_conflicts(db, payload.doctor_user_id, proposed_rules=rules, proposed_exceptions=exceptions + [(starts, ends)],
                                    acknowledged=payload.acknowledged_conflict_ids)
    exc = DoctorAvailabilityException(
        doctor_user_id=payload.doctor_user_id,
        starts_at=starts,
        ends_at=ends,
        timezone=payload.timezone,
        reason=(payload.reason or "").strip() or None,
        created_by_user_id=user.id,
    )
    db.add(exc)
    db.flush()
    record_audit(db, actor=user, action="availability.exception_created", entity_type="doctor_availability", entity_id=exc.id,
                 after={"starts_at": starts.isoformat(), "ends_at": ends.isoformat(), "timezone": payload.timezone},
                 metadata={"doctor_user_id": str(payload.doctor_user_id), "kept_outside_availability": [str(a.id) for a in kept]})
    db.commit()
    db.refresh(exc)
    return _exception_out(db, exc)


@router.post("/scheduling/exceptions/{exception_id}/remove", status_code=204, response_class=Response)
def remove_exception(exception_id: UUID, db: Session = Depends(get_db), user: User = Depends(get_authenticated_user)) -> Response:
    require_permission(user, "availability.manage")
    exc = db.get(DoctorAvailabilityException, exception_id)
    if exc is None or exc.removed_at is not None:
        raise HTTPException(status_code=404, detail="Time off not found")
    sch.require_doctor_access(db, user, exc.doctor_user_id, "availability")
    exc.removed_at = sch.now_utc()
    exc.removed_by_user_id = user.id
    record_audit(db, actor=user, action="availability.exception_removed", entity_type="doctor_availability", entity_id=exc.id,
                 before={"starts_at": exc.starts_at.isoformat(), "ends_at": exc.ends_at.isoformat()},
                 metadata={"doctor_user_id": str(exc.doctor_user_id)})
    db.commit()
    return Response(status_code=204)


# --- slots and appointments ----------------------------------------------------------------


@router.get("/scheduling/slots", response_model=list[SlotOut])
def staff_slots(
    doctor_id: UUID,
    appointment_type: str = Query(min_length=1, max_length=80),
    start: date = Query(),
    end: date = Query(),
    exclude_appointment_id: UUID | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_authenticated_user),
) -> list[SlotOut]:
    require_permission(user, "booking.invite")
    sch.require_doctor_access(db, user, doctor_id, "booking")
    _date_range(start, end, settings.booking_max_window_days)
    if exclude_appointment_id is not None:
        _get_appointment(db, user, exclude_appointment_id)
    return [SlotOut(starts_at=s.starts_at, ends_at=s.ends_at)
            for s in sch.available_slots(db, doctor_id, appointment_type, start, end, exclude_appointment_id=exclude_appointment_id)]


@router.get("/scheduling/appointments", response_model=list[StaffAppointmentOut])
def list_doctor_appointments(
    start: date,
    end: date,
    doctor_id: UUID | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_authenticated_user),
) -> list[StaffAppointmentOut]:
    """Doctor appointments the user may see (one doctor, or every doctor in scope)."""
    require_permission(user, "doctor_appointment.manage")
    _date_range(start, end, sch.MAX_CALENDAR_DAYS)
    if doctor_id is not None:
        ids = {sch.require_doctor_access(db, user, doctor_id, "booking").id}
    else:
        ids = {d.id for d in _doctors_in_scope(db, user, "booking")}
    if not ids:
        return []
    lo = datetime.combine(start - timedelta(days=1), time.min, tzinfo=sch.UTC)
    hi = datetime.combine(end + timedelta(days=2), time.min, tzinfo=sch.UTC)
    rows = (
        db.query(Appointment)
        .filter(Appointment.doctor_user_id.in_(ids), Appointment.starts_at < hi, Appointment.ends_at > lo)
        .order_by(Appointment.starts_at.asc())
        .all()
    )
    return [_appointment_out(db, a) for a in rows if sch.can_access_appointment(db, user, a)]


@router.post("/scheduling/appointments", response_model=StaffAppointmentOut, status_code=201)
def staff_book(payload: StaffBookIn, db: Session = Depends(get_db), user: User = Depends(get_authenticated_user)) -> StaffAppointmentOut:
    """Staff book a free doctor slot for a patient (same rules as the patient link)."""
    require_permission(user, "booking.invite")
    customer = _get_customer(db, user, payload.customer_id)
    sch.require_doctor_access(db, user, payload.doctor_user_id, "booking")
    deal = resolve_deal(db, customer, payload.deal_id)
    appt = sch.book(
        db,
        customer=customer,
        doctor_id=payload.doctor_user_id,
        appointment_type=payload.appointment_type.strip().lower().replace(" ", "_"),
        starts_at=payload.starts_at,
        deal=deal,
        actor=user,
        source="staff",
        notes=(payload.notes or "").strip() or None,
    )
    mail.queue_appointment_email(db, appt, "confirmation", sender_id=user.id, actor=user)
    db.commit()
    db.refresh(appt)
    return _appointment_out(db, appt)


@router.post("/scheduling/appointments/{appointment_id}/reschedule", response_model=StaffAppointmentOut)
def staff_reschedule(appointment_id: UUID, payload: RescheduleIn, db: Session = Depends(get_db), user: User = Depends(get_authenticated_user)) -> StaffAppointmentOut:
    require_permission(user, "doctor_appointment.manage")
    appt = _get_appointment(db, user, appointment_id, lock=True)
    sch.reschedule(db, appt, payload.starts_at, actor=user)
    mail.queue_appointment_email(db, appt, "rescheduled", sender_id=user.id, actor=user)
    db.commit()
    db.refresh(appt)
    return _appointment_out(db, appt)


@router.post("/scheduling/appointments/{appointment_id}/cancel", response_model=StaffAppointmentOut)
def staff_cancel(appointment_id: UUID, payload: CancelIn, db: Session = Depends(get_db), user: User = Depends(get_authenticated_user)) -> StaffAppointmentOut:
    require_permission(user, "doctor_appointment.manage")
    appt = _get_appointment(db, user, appointment_id, lock=True)
    sch.cancel(db, appt, actor=user, reason=payload.reason)
    if appt.ends_at > sch.now_utc():
        mail.queue_appointment_email(db, appt, "cancelled", sender_id=user.id, actor=user)
    db.commit()
    db.refresh(appt)
    return _appointment_out(db, appt)


# --- patient record: appointments and booking invitations ------------------------------------


@router.get("/customers/{customer_id}/doctor-appointments", response_model=list[StaffAppointmentOut])
def customer_doctor_appointments(customer_id: UUID, db: Session = Depends(get_db), user: User = Depends(get_authenticated_user)) -> list[StaffAppointmentOut]:
    require_permission(user, "doctor_appointment.manage")
    customer = _get_customer(db, user, customer_id)
    rows = (
        db.query(Appointment)
        .filter(Appointment.customer_id == customer.id, Appointment.doctor_user_id.isnot(None))
        .order_by(Appointment.starts_at.desc())
        .limit(100)
        .all()
    )
    return [_appointment_out(db, a) for a in rows if sch.can_access_appointment(db, user, a)]


@router.get("/customers/{customer_id}/booking-invitations/options", response_model=InvitationOptionsOut)
def invitation_options(customer_id: UUID, db: Session = Depends(get_db), user: User = Depends(get_authenticated_user)) -> InvitationOptionsOut:
    require_permission(user, "booking.invite")
    customer = _get_customer(db, user, customer_id)
    from app.services.photo_permissions import active_doctor_assignment

    assignment = active_doctor_assignment(db, customer.id)
    deals = db.query(Deal).filter(Deal.customer_id == customer.id).order_by(Deal.created_at.desc()).limit(50).all()
    to, _ = mail.usable_email(customer)
    return InvitationOptionsOut(
        doctors=[_doctor_out(db, d, with_types=True) for d in _doctors_in_scope(db, user, "booking")],
        assigned_doctor_id=assignment.doctor_user_id if assignment else None,
        deals=[{"id": str(d.id), "label": f"{d.treatment_interest or 'Enquiry'} ({getattr(d.status, 'value', d.status)})",
                "open": getattr(d.status, "value", d.status) == "open"} for d in deals],
        has_email=to is not None,
        whatsapp_phone=_whatsapp_phone(user, customer),
        patient_first_name=mail.first_name(customer),
        default_timezone=settings.clinic_timezone,
    )


@router.get("/customers/{customer_id}/booking-invitations", response_model=list[InvitationOut])
def list_invitations(customer_id: UUID, db: Session = Depends(get_db), user: User = Depends(get_authenticated_user)) -> list[InvitationOut]:
    require_permission(user, "booking.invite")
    customer = _get_customer(db, user, customer_id)
    scope = sch.doctor_scope(db, user, "booking")
    rows = db.query(BookingInvitation).filter(BookingInvitation.customer_id == customer.id).order_by(BookingInvitation.created_at.desc()).limit(50).all()
    return [_invitation_out(db, i) for i in rows if scope is None or i.doctor_user_id in scope]


@router.post("/customers/{customer_id}/booking-invitations", response_model=IssuedInvitationOut, status_code=201)
def create_invitation(customer_id: UUID, payload: InvitationIn, db: Session = Depends(get_db), user: User = Depends(get_authenticated_user)) -> IssuedInvitationOut:
    """Create a private booking link for this patient, doctor, appointment type and period, and
    email it (outbox) or return it once for WhatsApp/copying. Earlier unbooked links for the
    same doctor and type are revoked so only one is live."""
    require_permission(user, "booking.invite")
    customer = _get_customer(db, user, customer_id)
    doctor = sch.require_doctor_access(db, user, payload.doctor_user_id, "booking")
    appointment_type = payload.appointment_type.strip().lower().replace(" ", "_")
    tz = sch.zone(settings.clinic_timezone)
    today = sch.today_in(tz)
    if payload.window_starts_on < today:
        raise HTTPException(status_code=422, detail="The booking period cannot start in the past")
    _date_range(payload.window_starts_on, payload.window_ends_on, settings.booking_max_window_days)
    rules = [
        r for r in sch.active_rules(db, doctor.id)
        if r.appointment_type == appointment_type and r.starts_on <= payload.window_ends_on and r.ends_on >= payload.window_starts_on
    ]
    if not rules:
        raise HTTPException(
            status_code=422,
            detail=f"{sch.doctor_display_name(db, doctor)} has no {appointment_type.replace('_', ' ')} availability in that period. Add availability first.",
        )
    deal = resolve_deal(db, customer, payload.deal_id)
    if payload.delivery == "email":
        to, why_not = mail.usable_email(customer)
        if to is None:
            raise HTTPException(status_code=422, detail=f"{why_not}, so the link cannot be emailed. Copy the link or use WhatsApp instead.")

    window_end = sch.local_to_utc(datetime.combine(payload.window_ends_on + timedelta(days=1), time.min), tz)
    expires_at = min(sch.now_utc() + timedelta(hours=settings.booking_link_ttl_hours), window_end)
    token = generate_token()
    savepoint = db.begin_nested()
    try:
        replaced = []
        for old in db.query(BookingInvitation).filter(
            BookingInvitation.customer_id == customer.id,
            BookingInvitation.doctor_user_id == doctor.id,
            BookingInvitation.appointment_type == appointment_type,
            BookingInvitation.revoked_at.is_(None),
            BookingInvitation.expires_at > sch.now_utc(),
        ):
            live = db.query(Appointment.id).filter(Appointment.booking_invitation_id == old.id, Appointment.status != sch.CANCELLED).first()
            if live is None:
                old.revoked_at, old.revoked_by_user_id, old.revoke_reason = sch.now_utc(), user.id, "replaced by a new link"
                replaced.append(str(old.id))
        inv = BookingInvitation(
            customer_id=customer.id,
            deal_id=deal.id if deal else None,
            doctor_user_id=doctor.id,
            appointment_type=appointment_type,
            window_starts_on=payload.window_starts_on,
            window_ends_on=payload.window_ends_on,
            token_hash=hash_token(token),
            expires_at=expires_at,
            delivery=payload.delivery,
            created_by_user_id=user.id,
        )
        db.add(inv)
        db.flush()
        if payload.delivery == "email":
            expires_local = expires_at.astimezone(tz)
            msg = mail.queue_invitation_email(
                db, customer=customer, sender=user, appointment_type=appointment_type, link=booking_url(token),
                expires_text=f"{expires_local.day} {expires_local:%B %Y, %H:%M} ({settings.clinic_timezone})",
            )
            inv.outbound_message_id = msg.id
        record_audit(
            db,
            actor=user,
            action="booking_invitation.created",
            entity_type="booking_invitation",
            entity_id=inv.id,
            after={
                "customer_id": str(customer.id),
                "doctor_user_id": str(doctor.id),
                "appointment_type": appointment_type,
                "window": [str(payload.window_starts_on), str(payload.window_ends_on)],
                "deal_id": str(deal.id) if deal else None,
                "expires_at": expires_at.isoformat(),
            },
            metadata={"delivery": payload.delivery, "replaced_invitation_ids": replaced},
        )
        savepoint.commit()
    except Exception:
        savepoint.rollback()
        raise
    db.commit()
    db.refresh(inv)
    count = len(sch.available_slots(db, doctor.id, appointment_type, payload.window_starts_on, payload.window_ends_on))
    return IssuedInvitationOut(
        invitation=_invitation_out(db, inv),
        booking_url=None if payload.delivery == "email" else booking_url(token),
        available_slot_count=count,
        patient_first_name=mail.first_name(customer),
        whatsapp_phone=_whatsapp_phone(user, customer),
    )


def _get_invitation(db: Session, user: User, invitation_id: UUID) -> BookingInvitation:
    inv = db.get(BookingInvitation, invitation_id)
    if inv is None or not can_access_customer(db, user, inv.customer):
        raise HTTPException(status_code=404, detail="Booking link not found")
    scope = sch.doctor_scope(db, user, "booking")
    if scope is not None and inv.doctor_user_id not in scope:
        raise HTTPException(status_code=404, detail="Booking link not found")
    return inv


@router.post("/booking-invitations/{invitation_id}/revoke", response_model=InvitationOut)
def revoke_invitation(invitation_id: UUID, payload: RevokeIn, db: Session = Depends(get_db), user: User = Depends(get_authenticated_user)) -> InvitationOut:
    """The link stops working at once. A booking already made with it is kept."""
    require_permission(user, "booking.invite")
    inv = _get_invitation(db, user, invitation_id)
    if inv.revoked_at is None:
        inv.revoked_at = sch.now_utc()
        inv.revoked_by_user_id = user.id
        inv.revoke_reason = (payload.reason or "").strip() or "revoked by staff"
        record_audit(db, actor=user, action="booking_invitation.revoked", entity_type="booking_invitation", entity_id=inv.id,
                     metadata={"reason": inv.revoke_reason})
        db.commit()
    return _invitation_out(db, inv)


@router.post("/booking-invitations/{invitation_id}/shared", status_code=204, response_class=Response)
def invitation_shared(invitation_id: UUID, payload: SharedIn, db: Session = Depends(get_db), user: User = Depends(get_authenticated_user)) -> Response:
    """Staff copied the link or opened WhatsApp with it (we can't see whether it was sent)."""
    require_permission(user, "booking.invite")
    inv = _get_invitation(db, user, invitation_id)
    record_audit(db, actor=user, action="booking_invitation.shared", entity_type="booking_invitation", entity_id=inv.id,
                 metadata={"channel": payload.channel})
    db.commit()
    return Response(status_code=204)
