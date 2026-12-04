"""Doctor availability and appointment booking.

Model
- DoctorAvailabilityRule: selected weekdays between two dates, between two local times in
  the rule's IANA timezone, for one appointment type (slot length, buffer, minimum notice,
  location or online call).
- DoctorAvailabilityException: an unavailable period (UTC instants).
- Appointment (the existing table) with doctor_user_id set: real UTC instants plus the IANA
  timezone they are shown in. Event bookings (event_id set) are not touched by this module.

Slots are generated on demand from the rules, minus exceptions, minus active appointments
(padded by the rule's buffer), minus anything inside the minimum notice. Nothing about
slots is stored, so changing availability never moves or deletes a booking: edits that
would leave a booked appointment outside availability are refused with the list of
affected bookings until staff cancel/move them or explicitly keep them.

Double booking is prevented three ways: a per-doctor transaction advisory lock around every
booking write, a re-check of the slot inside that lock, and a PostgreSQL exclusion
constraint (ex_appointments_doctor_no_overlap) that rejects overlapping active appointments
for one doctor even if the application logic were bypassed.

Daylight saving: local times that do not exist (clocks go forward) or happen twice (clocks
go back) never produce a slot; every slot lasts exactly slot_minutes of real time.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Iterable, Sequence
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import (
    Appointment,
    AssistantDoctorAssignment,
    BookingInvitation,
    Customer,
    Deal,
    DoctorAvailabilityException,
    DoctorAvailabilityRule,
    DoctorProfile,
    User,
)
from app.services.audit import record_audit
from app.services.photo_permissions import CRM_STAFF, can_access_customer, role_of
from app.services.photo_request_email import PIPELINE_ORDER

UTC = timezone.utc
LOCATION_TYPES = ("in_person", "online")
ACTIVE = "booked"  # the existing confirmed/booked appointment status
CANCELLED = "cancelled"
APPOINTMENT_BOOKED_STAGE = "appointment_booked"
MAX_CALENDAR_DAYS = 62


def now_utc() -> datetime:
    return datetime.now(tz=UTC)


# --- timezones -----------------------------------------------------------------------

_ZONES: set[str] | None = None


def zone(name: str | None) -> ZoneInfo:
    """A valid IANA zone, or 422."""
    global _ZONES
    if _ZONES is None:
        _ZONES = available_timezones()
    if not name or name not in _ZONES:
        raise HTTPException(status_code=422, detail=f"Unknown timezone '{name}'. Use an IANA name such as Europe/London.")
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        raise HTTPException(status_code=422, detail=f"Unknown timezone '{name}'.")


def _is_real_local_time(naive: datetime, tz: ZoneInfo) -> bool:
    """False when the wall-clock time is skipped or repeated by a clock change."""
    first = naive.replace(tzinfo=tz, fold=0)
    second = naive.replace(tzinfo=tz, fold=1)
    if first.utcoffset() != second.utcoffset():
        return False  # repeated (or, for a gap, zoneinfo reports different offsets too)
    roundtrip = first.astimezone(UTC).astimezone(tz).replace(tzinfo=None)
    return roundtrip == naive


def local_to_utc(naive: datetime, tz: ZoneInfo) -> datetime:
    """Convert a local wall-clock time for window boundaries and exceptions. With fold=0 a
    skipped time (clocks forward) lands just after the gap, and a repeated time (clocks
    back) takes its first occurrence (PEP 495)."""
    return naive.replace(tzinfo=tz, fold=0).astimezone(UTC)


def as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise HTTPException(status_code=422, detail="Times must include a timezone offset (e.g. 2026-12-07T09:00:00Z)")
    return value.astimezone(UTC)


def today_in(tz: ZoneInfo, now: datetime | None = None) -> date:
    return (now or now_utc()).astimezone(tz).date()


# --- who may act for which doctor -------------------------------------------------------


def assigned_doctor_ids(db: Session, assistant_id: UUID) -> set[UUID]:
    return {
        r[0]
        for r in db.query(AssistantDoctorAssignment.doctor_user_id).filter(
            AssistantDoctorAssignment.assistant_user_id == assistant_id,
            AssistantDoctorAssignment.ended_at.is_(None),
        )
    }


def doctor_scope(db: Session, user: User, purpose: str) -> set[UUID] | None:
    """Doctors the user may act for. None = every doctor.

    purpose "availability": admins (all), doctors (themselves), assistants (assigned doctors).
    purpose "booking" (invite, book, view/cancel/reschedule appointments): as above, plus
    managers/coordinators for every doctor (their patient access is checked separately).
    """
    role = role_of(user)
    if role == "admin":
        return None
    if role == "doctor":
        return {user.id}
    if role == "doctor_assistant":
        return assigned_doctor_ids(db, user.id)
    if purpose == "booking" and role in CRM_STAFF:
        return None
    return set()


def require_doctor_access(db: Session, user: User, doctor_id: UUID, purpose: str) -> User:
    """The doctor, if the user may act for them; 404 otherwise (IDs cannot be probed)."""
    scope = doctor_scope(db, user, purpose)
    doctor = db.get(User, doctor_id)
    if doctor is None or role_of(doctor) != "doctor" or (scope is not None and doctor_id not in scope):
        raise HTTPException(status_code=404, detail="Doctor not found")
    return doctor


def can_access_appointment(db: Session, user: User, appt: Appointment) -> bool:
    if appt.doctor_user_id is None:
        return False
    scope = doctor_scope(db, user, "booking")
    if scope is not None and appt.doctor_user_id not in scope:
        return False
    if role_of(user) in ("manager", "coordinator"):
        return can_access_customer(db, user, appt.customer)
    return True


def doctor_display_name(db: Session, doctor: User | None) -> str | None:
    if doctor is None:
        return None
    profile = db.get(DoctorProfile, doctor.id)
    return (profile.display_name if profile and profile.display_name else None) or doctor.email


def patient_facing_doctor_name(db: Session, doctor_id: UUID) -> str | None:
    """Only what an admin made visible to patients; never the staff email."""
    profile = db.get(DoctorProfile, doctor_id)
    if profile is None or not profile.visible_to_patients or not (profile.display_name or "").strip():
        return None
    return profile.display_name.strip()


# --- rules: occurrences, overlap, coverage -------------------------------------------------


@dataclass
class RuleSpec:
    """A rule's scheduling fields; used both for stored rules and proposed edits."""

    id: UUID | None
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
    location: str | None
    video_url: str | None

    @classmethod
    def of(cls, r: DoctorAvailabilityRule) -> "RuleSpec":
        return cls(
            id=r.id,
            doctor_user_id=r.doctor_user_id,
            appointment_type=r.appointment_type,
            starts_on=r.starts_on,
            ends_on=r.ends_on,
            weekdays=sorted(int(d) for d in (r.weekdays or [])),
            start_time=r.start_time,
            end_time=r.end_time,
            timezone=r.timezone,
            slot_minutes=r.slot_minutes,
            buffer_minutes=r.buffer_minutes,
            min_notice_minutes=r.min_notice_minutes,
            location_type=r.location_type,
            location=r.location,
            video_url=r.video_url,
        )

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


@dataclass(frozen=True)
class Window:
    day: date
    starts_at: datetime
    ends_at: datetime
    rule: RuleSpec = field(compare=False, hash=False)


def _dates(start: date, end: date) -> Iterable[date]:
    d = start
    while d <= end:
        yield d
        d += timedelta(days=1)


def rule_windows(rule: RuleSpec, start: date, end: date) -> list[Window]:
    """The rule's availability windows on local dates start..end (inclusive), in UTC."""
    lo, hi = max(start, rule.starts_on), min(end, rule.ends_on)
    tz = rule.tz
    out = []
    for d in _dates(lo, hi):
        if d.isoweekday() not in rule.weekdays:
            continue
        ws = local_to_utc(datetime.combine(d, rule.start_time), tz)
        we = local_to_utc(datetime.combine(d, rule.end_time), tz)
        if we > ws:
            out.append(Window(d, ws, we, rule))
    return out


def rule_slots(rule: RuleSpec, start: date, end: date) -> list[Window]:
    """Candidate slots: start every slot+buffer minutes from the window start (local time),
    skipping wall-clock times a clock change makes ambiguous or non-existent."""
    tz = rule.tz
    step = timedelta(minutes=rule.slot_minutes + rule.buffer_minutes)
    length = timedelta(minutes=rule.slot_minutes)
    out = []
    for w in rule_windows(rule, start, end):
        local = datetime.combine(w.day, rule.start_time)
        local_end = datetime.combine(w.day, rule.end_time)
        while local + length <= local_end:
            if _is_real_local_time(local, tz):
                s = local.replace(tzinfo=tz).astimezone(UTC)
                e = s + length
                if e <= w.ends_at:
                    out.append(Window(w.day, s, e, rule))
            local += step
    return out


def _overlaps(a_start: datetime, a_end: datetime, b_start: datetime, b_end: datetime) -> bool:
    return a_start < b_end and b_start < a_end


def overlapping_rule(candidate: RuleSpec, others: Sequence[RuleSpec]) -> RuleSpec | None:
    """Another active rule of the same doctor whose windows overlap the candidate's."""
    for other in others:
        if other.id is not None and other.id == candidate.id:
            continue
        if other.ends_on < candidate.starts_on - timedelta(days=1) or other.starts_on > candidate.ends_on + timedelta(days=1):
            continue
        lo = max(candidate.starts_on, other.starts_on) - timedelta(days=1)
        hi = min(candidate.ends_on, other.ends_on) + timedelta(days=1)
        mine = rule_windows(candidate, lo, hi)
        theirs = rule_windows(other, lo, hi)
        for a in mine:
            for b in theirs:
                if _overlaps(a.starts_at, a.ends_at, b.starts_at, b.ends_at):
                    return other
    return None


def is_covered(appt_start: datetime, appt_end: datetime, rules: Sequence[RuleSpec], exceptions: Sequence[tuple[datetime, datetime]]) -> bool:
    """Inside some rule window and not touched by an exception."""
    if any(_overlaps(appt_start, appt_end, s, e) for s, e in exceptions):
        return False
    for rule in rules:
        local_day = appt_start.astimezone(rule.tz).date()
        for w in rule_windows(rule, local_day - timedelta(days=1), local_day + timedelta(days=1)):
            if w.starts_at <= appt_start and appt_end <= w.ends_at:
                return True
    return False


def active_rules(db: Session, doctor_id: UUID) -> list[DoctorAvailabilityRule]:
    return (
        db.query(DoctorAvailabilityRule)
        .filter(DoctorAvailabilityRule.doctor_user_id == doctor_id, DoctorAvailabilityRule.archived_at.is_(None))
        .order_by(DoctorAvailabilityRule.starts_on.asc(), DoctorAvailabilityRule.start_time.asc())
        .all()
    )


def active_exceptions(db: Session, doctor_id: UUID, *, after: datetime | None = None) -> list[DoctorAvailabilityException]:
    q = db.query(DoctorAvailabilityException).filter(
        DoctorAvailabilityException.doctor_user_id == doctor_id, DoctorAvailabilityException.removed_at.is_(None)
    )
    if after is not None:
        q = q.filter(DoctorAvailabilityException.ends_at > after)
    return q.order_by(DoctorAvailabilityException.starts_at.asc()).all()


def active_appointments(
    db: Session, doctor_id: UUID, start: datetime, end: datetime, *, exclude_id: UUID | None = None
) -> list[Appointment]:
    q = db.query(Appointment).filter(
        Appointment.doctor_user_id == doctor_id,
        Appointment.status != CANCELLED,
        Appointment.starts_at < end,
        Appointment.ends_at > start,
    )
    if exclude_id is not None:
        q = q.filter(Appointment.id != exclude_id)
    return q.order_by(Appointment.starts_at.asc()).all()


@dataclass
class Conflict:
    appointment: Appointment


def booking_conflicts(
    db: Session,
    doctor_id: UUID,
    *,
    proposed_rules: Sequence[RuleSpec],
    proposed_exceptions: Sequence[tuple[datetime, datetime]],
    now: datetime | None = None,
) -> list[Appointment]:
    """Upcoming active appointments that the current availability covers but the proposed
    availability would not. (Bookings already outside availability are not re-flagged.)"""
    now = now or now_utc()
    current_rules = [RuleSpec.of(r) for r in active_rules(db, doctor_id)]
    current_exc = [(e.starts_at, e.ends_at) for e in active_exceptions(db, doctor_id, after=now)]
    upcoming = (
        db.query(Appointment)
        .filter(Appointment.doctor_user_id == doctor_id, Appointment.status != CANCELLED, Appointment.ends_at > now)
        .order_by(Appointment.starts_at.asc())
        .all()
    )
    out = []
    for a in upcoming:
        if is_covered(a.starts_at, a.ends_at, current_rules, current_exc) and not is_covered(
            a.starts_at, a.ends_at, proposed_rules, proposed_exceptions
        ):
            out.append(a)
    return out


class BookingConflictError(HTTPException):
    def __init__(self, db: Session, appts: list[Appointment]):
        super().__init__(
            status_code=409,
            detail={
                "code": "booking_conflicts",
                "message": (
                    f"{len(appts)} booked appointment{'s' if len(appts) != 1 else ''} would fall outside this doctor's "
                    "availability. Cancel or move them first, or confirm that each one should stay booked as it is."
                ),
                "conflicts": [conflict_out(db, a) for a in appts],
            },
        )


def conflict_out(db: Session, a: Appointment) -> dict:
    return {
        "appointment_id": str(a.id),
        "starts_at": a.starts_at.astimezone(UTC).isoformat(),
        "ends_at": a.ends_at.astimezone(UTC).isoformat(),
        "timezone": a.timezone,
        "appointment_type": a.appointment_type,
        "patient_name": a.customer.name if a.customer else None,
    }


def enforce_no_conflicts(
    db: Session, doctor_id: UUID, *, proposed_rules: Sequence[RuleSpec], proposed_exceptions: Sequence[tuple[datetime, datetime]],
    acknowledged: Iterable[UUID],
) -> list[Appointment]:
    """Raise unless every affected booking was explicitly acknowledged; returns those kept."""
    conflicts = booking_conflicts(db, doctor_id, proposed_rules=proposed_rules, proposed_exceptions=proposed_exceptions)
    ack = set(acknowledged)
    unresolved = [a for a in conflicts if a.id not in ack]
    if unresolved:
        raise BookingConflictError(db, conflicts)
    return conflicts


# --- slots --------------------------------------------------------------------------------


@dataclass(frozen=True)
class Slot:
    starts_at: datetime
    ends_at: datetime
    rule: RuleSpec = field(compare=False, hash=False)


def available_slots(
    db: Session,
    doctor_id: UUID,
    appointment_type: str,
    start: date,
    end: date,
    *,
    now: datetime | None = None,
    exclude_appointment_id: UUID | None = None,
) -> list[Slot]:
    """Free slots for one doctor and appointment type on local dates start..end."""
    now = now or now_utc()
    rules = [RuleSpec.of(r) for r in active_rules(db, doctor_id) if r.appointment_type == appointment_type]
    if not rules:
        return []
    candidates: list[Window] = []
    for rule in rules:
        candidates.extend(rule_slots(rule, start, end))
    if not candidates:
        return []
    lo = min(c.starts_at for c in candidates) - timedelta(hours=8)
    hi = max(c.ends_at for c in candidates) + timedelta(hours=8)
    exceptions = [(e.starts_at, e.ends_at) for e in active_exceptions(db, doctor_id, after=lo)]
    busy = [(a.starts_at, a.ends_at) for a in active_appointments(db, doctor_id, lo, hi, exclude_id=exclude_appointment_id)]
    out: dict[datetime, Slot] = {}
    for c in candidates:
        if c.starts_at < now + timedelta(minutes=c.rule.min_notice_minutes):
            continue
        if any(_overlaps(c.starts_at, c.ends_at, s, e) for s, e in exceptions):
            continue
        pad = timedelta(minutes=c.rule.buffer_minutes)
        if any(_overlaps(c.starts_at - pad, c.ends_at + pad, s, e) for s, e in busy):
            continue
        out.setdefault(c.starts_at, Slot(c.starts_at, c.ends_at, c.rule))
    return [out[k] for k in sorted(out)]


def find_slot(
    db: Session,
    doctor_id: UUID,
    appointment_type: str,
    starts_at: datetime,
    *,
    window: tuple[date, date] | None = None,
    exclude_appointment_id: UUID | None = None,
    now: datetime | None = None,
) -> Slot | None:
    starts_at = as_utc(starts_at)
    day = starts_at.date()
    lo, hi = day - timedelta(days=1), day + timedelta(days=1)
    if window is not None:
        lo, hi = max(lo, window[0]), min(hi, window[1])
        if lo > hi:
            return None
    for s in available_slots(db, doctor_id, appointment_type, lo, hi, now=now, exclude_appointment_id=exclude_appointment_id):
        if s.starts_at == starts_at:
            if window is not None and not (window[0] <= s.starts_at.astimezone(s.rule.tz).date() <= window[1]):
                return None
            return s
    return None


def lock_doctor(db: Session, doctor_id: UUID) -> None:
    """Serialise booking writes and availability edits for one doctor (transaction-scoped)."""
    db.execute(sa.text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"doctor-schedule:{doctor_id}"})


# --- booking ------------------------------------------------------------------------------


class SlotUnavailable(HTTPException):
    def __init__(self, slots: list[Slot] | None = None, message: str | None = None):
        super().__init__(
            status_code=409,
            detail={
                "code": "slot_unavailable",
                "message": message or "Sorry, that time has just been taken or is no longer available. Please choose another time.",
                "slots": [slot_out(s) for s in (slots or [])],
            },
        )


def slot_out(s: Slot) -> dict:
    return {"starts_at": s.starts_at.astimezone(UTC).isoformat(), "ends_at": s.ends_at.astimezone(UTC).isoformat()}


def appointment_snapshot(a: Appointment) -> dict:
    return {
        "customer_id": str(a.customer_id),
        "doctor_user_id": str(a.doctor_user_id) if a.doctor_user_id else None,
        "deal_id": str(a.deal_id) if a.deal_id else None,
        "starts_at": a.starts_at.astimezone(UTC).isoformat() if a.starts_at else None,
        "ends_at": a.ends_at.astimezone(UTC).isoformat() if a.ends_at else None,
        "timezone": a.timezone,
        "status": a.status,
        "appointment_type": a.appointment_type,
        "location_type": a.location_type,
    }


def advance_pipeline(db: Session, customer: Customer, actor: User | None, metadata: dict) -> dict:
    """Forward-only move to Appointment Booked (the same journey rule as photo requests):
    later stages, "lost" and unknown stages are never moved."""
    current = customer.stage or "new"
    if current not in PIPELINE_ORDER or PIPELINE_ORDER.index(current) >= PIPELINE_ORDER.index(APPOINTMENT_BOOKED_STAGE):
        return {"changed": False, "stage": current}
    customer.stage = APPOINTMENT_BOOKED_STAGE
    record_audit(
        db,
        actor=actor,
        action="pipeline.stage_changed",
        entity_type="customer",
        entity_id=customer.id,
        before={"stage": current},
        after={"stage": APPOINTMENT_BOOKED_STAGE},
        metadata={"source": "doctor_appointment", **metadata},
    )
    return {"changed": True, "from": current, "stage": APPOINTMENT_BOOKED_STAGE}


def _remaining(db: Session, doctor_id: UUID, appointment_type: str, window: tuple[date, date] | None, starts_at: datetime) -> list[Slot]:
    if window is None:
        d = as_utc(starts_at).date()
        window = (d - timedelta(days=7), d + timedelta(days=21))
    return available_slots(db, doctor_id, appointment_type, window[0], window[1])[:200]


def book(
    db: Session,
    *,
    customer: Customer,
    doctor_id: UUID,
    appointment_type: str,
    starts_at: datetime,
    deal: Deal | None,
    actor: User | None,
    source: str,
    invitation: BookingInvitation | None = None,
    window: tuple[date, date] | None = None,
    notes: str | None = None,
    audit_meta: dict | None = None,
) -> Appointment:
    """Book a free slot. Caller commits. Raises SlotUnavailable (with the remaining slots)."""
    lock_doctor(db, doctor_id)
    slot = find_slot(db, doctor_id, appointment_type, starts_at, window=window)
    if slot is None:
        raise SlotUnavailable(_remaining(db, doctor_id, appointment_type, window, starts_at))
    rule = slot.rule
    appt = Appointment(
        event_id=None,
        doctor_user_id=doctor_id,
        customer_id=customer.id,
        deal_id=deal.id if deal else None,
        assigned_user_id=actor.id if actor else None,
        starts_at=slot.starts_at,
        ends_at=slot.ends_at,
        timezone=rule.timezone,
        appointment_type=appointment_type,
        status=ACTIVE,
        location_type=rule.location_type,
        location=rule.location,
        video_url=rule.video_url,
        source=source,
        availability_rule_id=rule.id,
        booking_invitation_id=invitation.id if invitation else None,
        created_by_user_id=actor.id if actor else None,
        notes=notes,
    )
    savepoint = db.begin_nested()
    try:
        db.add(appt)
        db.flush()
        savepoint.commit()
    except IntegrityError as exc:
        savepoint.rollback()
        name = getattr(getattr(exc.orig, "diag", None), "constraint_name", "") or str(exc.orig)
        if "uq_appointments_invitation_active" in name:
            raise HTTPException(status_code=409, detail={"code": "already_booked", "message": "An appointment has already been booked with this link."})
        raise SlotUnavailable(_remaining(db, doctor_id, appointment_type, window, starts_at))
    pipeline = advance_pipeline(db, customer, actor, {"appointment_id": str(appt.id)})
    record_audit(
        db,
        actor=actor,
        action="doctor_appointment.booked",
        entity_type="appointment",
        entity_id=appt.id,
        after=appointment_snapshot(appt),
        metadata={
            "source": source,
            "actor_type": "staff" if actor else "patient",
            "invitation_id": str(invitation.id) if invitation else None,
            "pipeline": pipeline,
            **(audit_meta or {}),
        },
    )
    return appt


def reschedule(
    db: Session,
    appt: Appointment,
    new_start: datetime,
    *,
    actor: User | None,
    window: tuple[date, date] | None = None,
    audit_meta: dict | None = None,
) -> Appointment:
    """Move an active doctor appointment to another free slot of the same doctor and type.
    The row (and its audit history) is kept; the old time becomes free again."""
    if appt.status == CANCELLED:
        raise HTTPException(status_code=409, detail="This appointment is cancelled")
    lock_doctor(db, appt.doctor_user_id)
    slot = find_slot(db, appt.doctor_user_id, appt.appointment_type, new_start, window=window, exclude_appointment_id=appt.id)
    if slot is None:
        raise SlotUnavailable(
            [s for s in _remaining(db, appt.doctor_user_id, appt.appointment_type, window, new_start)],
        )
    before = appointment_snapshot(appt)
    savepoint = db.begin_nested()
    try:
        appt.starts_at, appt.ends_at = slot.starts_at, slot.ends_at
        appt.timezone = slot.rule.timezone
        appt.location_type, appt.location, appt.video_url = slot.rule.location_type, slot.rule.location, slot.rule.video_url
        appt.availability_rule_id = slot.rule.id
        appt.updated_at = now_utc()
        db.flush()
        savepoint.commit()
    except IntegrityError:
        savepoint.rollback()
        raise SlotUnavailable(_remaining(db, appt.doctor_user_id, appt.appointment_type, window, new_start))
    record_audit(
        db,
        actor=actor,
        action="doctor_appointment.rescheduled",
        entity_type="appointment",
        entity_id=appt.id,
        before=before,
        after=appointment_snapshot(appt),
        metadata={"actor_type": "staff" if actor else "patient", **(audit_meta or {})},
    )
    return appt


def cancel(db: Session, appt: Appointment, *, actor: User | None, reason: str | None, audit_meta: dict | None = None) -> Appointment:
    """Cancel (never delete): the slot becomes bookable again because only active
    appointments block slots and the exclusion constraint ignores cancelled rows."""
    if appt.status == CANCELLED:
        raise HTTPException(status_code=409, detail="This appointment is already cancelled")
    before = appointment_snapshot(appt)
    appt.status = CANCELLED
    appt.cancelled_at = now_utc()
    appt.cancelled_by_user_id = actor.id if actor else None
    appt.cancelled_by_actor = "staff" if actor else "patient"
    appt.cancel_reason = (reason or "").strip()[:300] or None
    appt.updated_at = appt.cancelled_at
    record_audit(
        db,
        actor=actor,
        action="doctor_appointment.cancelled",
        entity_type="appointment",
        entity_id=appt.id,
        before=before,
        after=appointment_snapshot(appt),
        metadata={"actor_type": "staff" if actor else "patient", "reason": appt.cancel_reason, **(audit_meta or {})},
    )
    return appt
