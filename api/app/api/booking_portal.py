"""Patient booking page API (no account; see app/services/booking_portal_auth.py).

Every route derives the invitation (and so the patient, doctor, appointment type and booking
period) from the session, never from an ID in the URL or body, so a link can only see free
times for its own doctor and type and only its own booking. Slots carry start and end times
only: never who else is booked or why.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.models import Appointment, BookingInvitation, Customer, Deal, DoctorAvailabilityRule
from app.db.session import get_db
from app.services import scheduling as sch
from app.services import scheduling_email as mail
from app.services.audit import record_audit
from app.services.booking_portal_auth import (
    create_session_token,
    failed_attempts,
    find_by_token,
    get_invitation,
    invitation_state,
    is_well_formed,
)
from app.services.photo_portal_auth import client_key

router = APIRouter(prefix="/portal/booking", tags=["patient-booking"])

_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class SessionIn(BaseModel):
    token: str = Field(max_length=200)


class SessionOut(BaseModel):
    session_token: str
    expires_at: datetime


class PortalAppointmentOut(BaseModel):
    starts_at: datetime
    ends_at: datetime
    timezone: str
    appointment_type: str
    status: str
    location_type: str | None = None
    location: str | None = None
    video_url: str | None = None
    can_change: bool
    change_deadline: datetime | None = None


class PortalBookingOut(BaseModel):
    patient_first_name: str
    doctor_name: str | None = None
    appointment_type: str
    location_type: str | None = None
    location: str | None = None
    timezone: str
    window_starts_on: str
    window_ends_on: str
    link_expires_at: datetime
    email_on_file: str | None = None
    phone_on_file: str | None = None
    appointment: PortalAppointmentOut | None = None


class PortalSlotOut(BaseModel):
    starts_at: datetime
    ends_at: datetime


class PortalSlotsOut(BaseModel):
    timezone: str
    slots: list[PortalSlotOut]


class BookIn(BaseModel):
    starts_at: datetime
    contact_email: str | None = Field(default=None, max_length=320)
    contact_phone: str | None = Field(default=None, max_length=50)
    confirm_contact: bool = False


class RescheduleIn(BaseModel):
    starts_at: datetime


class CancelIn(BaseModel):
    reason: str | None = Field(default=None, max_length=300)


def _mask_email(value: str | None) -> str | None:
    v = (value or "").strip()
    if "@" not in v:
        return None
    local, domain = v.split("@", 1)
    return f"{local[:1]}{'•' * max(2, min(len(local) - 1, 6))}@{domain}"


def _mask_phone(value: str | None) -> str | None:
    digits = re.sub(r"\D", "", value or "")
    return f"•••• {digits[-3:]}" if len(digits) >= 3 else None


def _audit(db: Session, inv: BookingInvitation, action: str, entity_id: UUID | None = None, **meta) -> None:
    record_audit(
        db,
        actor=None,
        action=action,
        entity_type="appointment" if entity_id else "booking_invitation",
        entity_id=entity_id or inv.id,
        metadata={"actor_type": "patient", "invitation_id": str(inv.id), **meta},
    )


def _window(inv: BookingInvitation) -> tuple:
    return (inv.window_starts_on, inv.window_ends_on)


def _own_appointment(db: Session, inv: BookingInvitation, *, lock: bool = False) -> Appointment | None:
    q = db.query(Appointment).filter(
        Appointment.booking_invitation_id == inv.id,
        Appointment.customer_id == inv.customer_id,
        Appointment.status != sch.CANCELLED,
    )
    if lock:
        q = q.with_for_update()
    return q.first()


def _change_deadline(db: Session, appt: Appointment) -> datetime:
    """Patients can change or cancel online until the rule's minimum notice before the start."""
    rule = db.get(DoctorAvailabilityRule, appt.availability_rule_id) if appt.availability_rule_id else None
    return appt.starts_at - timedelta(minutes=rule.min_notice_minutes if rule is not None else 1440)


def _appointment_out(db: Session, appt: Appointment) -> PortalAppointmentOut:
    deadline = _change_deadline(db, appt)
    return PortalAppointmentOut(
        starts_at=appt.starts_at,
        ends_at=appt.ends_at,
        timezone=appt.timezone or "UTC",
        appointment_type=appt.appointment_type,
        status=appt.status,
        location_type=appt.location_type,
        location=appt.location,
        video_url=appt.video_url,
        can_change=sch.now_utc() < deadline,
        change_deadline=deadline,
    )


def _summary(db: Session, inv: BookingInvitation) -> PortalBookingOut:
    customer = db.get(Customer, inv.customer_id)
    rules = [r for r in sch.active_rules(db, inv.doctor_user_id) if r.appointment_type == inv.appointment_type]
    rule = rules[0] if rules else None
    appt = _own_appointment(db, inv)
    return PortalBookingOut(
        patient_first_name=mail.first_name(customer),
        doctor_name=sch.patient_facing_doctor_name(db, inv.doctor_user_id),
        appointment_type=inv.appointment_type,
        location_type=rule.location_type if rule else None,
        location=rule.location if rule and rule.location_type == "in_person" else None,
        timezone=rule.timezone if rule else settings.clinic_timezone,
        window_starts_on=str(inv.window_starts_on),
        window_ends_on=str(inv.window_ends_on),
        link_expires_at=inv.expires_at,
        email_on_file=_mask_email(customer.email),
        phone_on_file=_mask_phone(customer.phone),
        appointment=_appointment_out(db, appt) if appt else None,
    )


@router.post("/session", response_model=SessionOut)
def open_session(payload: SessionIn, request: Request, response: Response, db: Session = Depends(get_db)) -> SessionOut:
    """Exchange a booking link token for a short-lived session bound to its invitation."""
    response.headers.update(_HEADERS)
    who = client_key(request)
    if failed_attempts.is_locked(who):
        raise HTTPException(status_code=429, detail="Too many attempts. Please try again later.")
    denied = HTTPException(status_code=401, detail="This booking link has expired or is no longer valid")
    if not is_well_formed(payload.token):
        failed_attempts.record_failure(who)
        raise denied
    inv = find_by_token(db, payload.token)
    if inv is None:
        failed_attempts.record_failure(who)
        raise denied
    state = invitation_state(inv)
    if state != "active":
        failed_attempts.record_failure(who)
        _audit(db, inv, "booking_portal.access_denied", reason=state)
        db.commit()
        raise denied
    inv.use_count += 1
    inv.last_used_at = sch.now_utc()
    token, expires_at = create_session_token(inv)
    _audit(db, inv, "booking_portal.session_opened", use_count=inv.use_count)
    db.commit()
    return SessionOut(session_token=token, expires_at=expires_at)


@router.get("", response_model=PortalBookingOut)
def get_booking(response: Response, inv: BookingInvitation = Depends(get_invitation), db: Session = Depends(get_db)) -> PortalBookingOut:
    response.headers.update(_HEADERS)
    return _summary(db, inv)


@router.get("/slots", response_model=PortalSlotsOut)
def get_slots(response: Response, inv: BookingInvitation = Depends(get_invitation), db: Session = Depends(get_db)) -> PortalSlotsOut:
    """Free times in this link's booking period. When the patient already has a booking,
    their own slot is excluded from the busy times so they can move within the period."""
    response.headers.update(_HEADERS)
    own = _own_appointment(db, inv)
    slots = sch.available_slots(db, inv.doctor_user_id, inv.appointment_type, inv.window_starts_on, inv.window_ends_on,
                                exclude_appointment_id=own.id if own else None)
    if own is not None:
        slots = [s for s in slots if s.starts_at != own.starts_at]
    tz = slots[0].rule.timezone if slots else (own.timezone if own else settings.clinic_timezone)
    return PortalSlotsOut(timezone=tz, slots=[PortalSlotOut(starts_at=s.starts_at, ends_at=s.ends_at) for s in slots])


@router.post("/book", response_model=PortalBookingOut)
def book(payload: BookIn, response: Response, inv: BookingInvitation = Depends(get_invitation), db: Session = Depends(get_db)) -> PortalBookingOut:
    response.headers.update(_HEADERS)
    # Lock the invitation so the same link cannot book twice concurrently.
    inv = db.query(BookingInvitation).filter(BookingInvitation.id == inv.id).with_for_update().one()
    if _own_appointment(db, inv) is not None:
        raise HTTPException(status_code=409, detail={"code": "already_booked", "message": "You already have an appointment booked with this link. You can change or cancel it below."})
    if not payload.confirm_contact:
        raise HTTPException(status_code=422, detail="Please confirm your contact details")
    customer = db.query(Customer).filter(Customer.id == inv.customer_id).with_for_update().one()

    # Contact details: fill gaps on the patient record; never silently overwrite what staff
    # have on file (a different value is passed to staff on the appointment instead).
    email = (payload.contact_email or "").strip() or None
    phone = (payload.contact_phone or "").strip() or None
    if email and not _EMAIL_RE.match(email):
        raise HTTPException(status_code=422, detail="Please enter a valid email address")
    if not (customer.email or "").strip() and not (customer.phone or "").strip() and not email and not phone:
        raise HTTPException(status_code=422, detail="Please give an email address or phone number so the clinic can reach you")
    notes, filled = [], []
    if email:
        if not (customer.email or "").strip():
            customer.email = email
            filled.append("email")
        elif customer.email.strip().lower() != email.lower():
            notes.append(f"email {email}")
    if phone:
        if not (customer.phone or "").strip():
            customer.phone = phone
            filled.append("phone")
        elif re.sub(r"\D", "", customer.phone) != re.sub(r"\D", "", phone):
            notes.append(f"phone {phone}")
    if filled:
        record_audit(db, actor=None, action="customer.contact_added_by_patient", entity_type="customer", entity_id=customer.id,
                     after={f: getattr(customer, f) for f in filled}, metadata={"actor_type": "patient", "invitation_id": str(inv.id)})

    deal = db.get(Deal, inv.deal_id) if inv.deal_id else None
    appt = sch.book(
        db,
        customer=customer,
        doctor_id=inv.doctor_user_id,
        appointment_type=inv.appointment_type,
        starts_at=payload.starts_at,
        deal=deal,
        actor=None,
        source="patient_link",
        invitation=inv,
        window=_window(inv),
        notes=("Patient gave different contact details when booking: " + ", ".join(notes) + ". Please check the contact record.") if notes else None,
    )
    mail.queue_appointment_email(db, appt, "confirmation", sender_id=inv.created_by_user_id or inv.doctor_user_id, actor=None)
    db.commit()
    return _summary(db, inv)


@router.post("/reschedule", response_model=PortalBookingOut)
def reschedule(payload: RescheduleIn, response: Response, inv: BookingInvitation = Depends(get_invitation), db: Session = Depends(get_db)) -> PortalBookingOut:
    response.headers.update(_HEADERS)
    appt = _own_appointment(db, inv, lock=True)
    if appt is None:
        raise HTTPException(status_code=404, detail="You don't have a booking to change")
    if sch.now_utc() >= _change_deadline(db, appt):
        raise HTTPException(status_code=409, detail="It's too close to your appointment to change it online. Please contact the clinic.")
    sch.reschedule(db, appt, payload.starts_at, actor=None, window=_window(inv), audit_meta={"invitation_id": str(inv.id)})
    mail.queue_appointment_email(db, appt, "rescheduled", sender_id=inv.created_by_user_id or inv.doctor_user_id, actor=None)
    db.commit()
    return _summary(db, inv)


@router.post("/cancel", response_model=PortalBookingOut)
def cancel(payload: CancelIn, response: Response, inv: BookingInvitation = Depends(get_invitation), db: Session = Depends(get_db)) -> PortalBookingOut:
    response.headers.update(_HEADERS)
    appt = _own_appointment(db, inv, lock=True)
    if appt is None:
        raise HTTPException(status_code=404, detail="You don't have a booking to cancel")
    if sch.now_utc() >= _change_deadline(db, appt):
        raise HTTPException(status_code=409, detail="It's too close to your appointment to cancel it online. Please contact the clinic.")
    sch.cancel(db, appt, actor=None, reason=payload.reason, audit_meta={"invitation_id": str(inv.id)})
    mail.queue_appointment_email(db, appt, "cancelled", sender_id=inv.created_by_user_id or inv.doctor_user_id, actor=None)
    db.commit()
    return _summary(db, inv)
