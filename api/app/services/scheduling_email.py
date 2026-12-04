"""Patient emails for doctor appointments, through the existing outbox (the worker sends).

- Booking link emails carry the raw link only until the worker sends them (`_redact`, as for
  photo links): it is kept out of the contact thread and wiped from the queue row afterwards.
- Appointment emails (confirmation / rescheduled / cancelled) are recorded in
  appointment_notifications with a unique dedupe_key, so retries never queue a second copy.
  A patient without a usable email address, or who has opted out, gets no email; that is
  recorded (status "skipped") and never blocks the booking itself.
"""

from __future__ import annotations

from email_validator import EmailNotValidError, validate_email
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import Appointment, AppointmentNotification, Customer, OutboundMessage, Template, User
from app.services.audit import record_audit
from app.services.scheduling import UTC

# Mirrors migration 0027 (used when a template row is missing, e.g. in tests).
TEMPLATES: dict[str, tuple[str, str]] = {
    "booking_invitation_link": (
        "Book your appointment",
        "Hi {{first_name}},\n\n"
        "Please choose a time for your {{appointment_type}} using your personal, secure booking link:\n\n"
        "{{booking_link}}\n\n"
        "The link expires on {{link_expires}}. Please do not forward it to anyone.\n\n"
        "If you weren't expecting this message, please contact the clinic.",
    ),
    "doctor_appointment_confirmation": (
        "Your appointment is confirmed",
        "Hi {{first_name}},\n\n"
        "Your {{appointment_type}} is confirmed.\n\n"
        "Date: {{appointment_date}}\n"
        "Time: {{appointment_time}} to {{appointment_end_time}} ({{appointment_timezone}})\n"
        "{{appointment_location_label}}: {{appointment_location}}\n\n"
        "If you need to change or cancel it, please use the booking link you were sent or contact the clinic.",
    ),
    "doctor_appointment_rescheduled": (
        "Your appointment has been moved",
        "Hi {{first_name}},\n\n"
        "Your {{appointment_type}} has been moved to a new time.\n\n"
        "Date: {{appointment_date}}\n"
        "Time: {{appointment_time}} to {{appointment_end_time}} ({{appointment_timezone}})\n"
        "{{appointment_location_label}}: {{appointment_location}}\n\n"
        "If this time doesn't suit you, please contact the clinic.",
    ),
    "doctor_appointment_cancelled": (
        "Your appointment has been cancelled",
        "Hi {{first_name}},\n\n"
        "Your {{appointment_type}} on {{appointment_date}} at {{appointment_time}} ({{appointment_timezone}}) has been cancelled.\n\n"
        "If you'd like to book a new time, please contact the clinic.",
    ),
}
KIND_TEMPLATES = {
    "confirmation": "doctor_appointment_confirmation",
    "rescheduled": "doctor_appointment_rescheduled",
    "cancelled": "doctor_appointment_cancelled",
}
INVITE_TEMPLATE = "booking_invitation_link"
LINK_PLACEHOLDER = "{{booking_link}}"


def template(db: Session, name: str) -> Template:
    tpl = db.query(Template).filter(Template.channel == "email", Template.name == name, Template.language == "und").first()
    if tpl is None:
        subject, body = TEMPLATES[name]
        tpl = Template(channel="email", name=name, subject=subject, body=body, category="transactional", language="und")
        db.add(tpl)
        db.flush()
    return tpl


def usable_email(customer: Customer) -> tuple[str | None, str | None]:
    """(normalised address, None) or (None, why it cannot be emailed)."""
    if customer.can_contact is False:
        return None, "Patient has opted out of contact"
    raw = (customer.email or "").strip()
    if not raw:
        return None, "Patient has no email address"
    try:
        return validate_email(raw, check_deliverability=False).normalized, None
    except EmailNotValidError:
        return None, f"Patient email address ({raw}) is not valid"


def first_name(customer: Customer) -> str:
    name = (customer.name or "").strip()
    return name.split()[0] if name else "there"


def type_label(appointment_type: str) -> str:
    return (appointment_type or "appointment").replace("_", " ").strip()


def appointment_values(appt: Appointment) -> dict[str, str]:
    """Date, time, timezone, type and location/video details, in the appointment's zone."""
    from zoneinfo import ZoneInfo

    tz = ZoneInfo(appt.timezone or "UTC")
    start = appt.starts_at.astimezone(tz)
    end = appt.ends_at.astimezone(tz)
    if appt.location_type == "online":
        label = "Video call"
        where = (appt.video_url or "").strip() or "Online. The clinic will send you the video-call link before your appointment."
    else:
        label = "Location"
        where = (appt.location or "").strip() or "The clinic will confirm the address."
    return {
        "appointment_type": type_label(appt.appointment_type),
        "appointment_date": f"{start:%A} {start.day} {start:%B %Y}",
        "appointment_time": f"{start:%H:%M}",
        "appointment_end_time": f"{end:%H:%M}",
        "appointment_timezone": f"{appt.timezone}, {start.tzname()}",
        "appointment_location_label": label,
        "appointment_location": where,
    }


def queue_appointment_email(db: Session, appt: Appointment, kind: str, *, sender_id, actor: User | None) -> AppointmentNotification | None:
    """Queue one email about this appointment (idempotent per kind and slot)."""
    when = appt.starts_at.astimezone(UTC).isoformat()
    dedupe = f"{kind}:{appt.id}" if kind in ("confirmation", "cancelled") else f"{kind}:{appt.id}:{when}"
    existing = db.query(AppointmentNotification).filter(AppointmentNotification.dedupe_key == dedupe).first()
    if existing is not None:
        return existing
    customer = appt.customer or db.get(Customer, appt.customer_id)
    to, why_not = usable_email(customer)
    savepoint = db.begin_nested()
    try:
        msg = None
        if to is not None:
            tpl = template(db, KIND_TEMPLATES[kind])
            msg = OutboundMessage(
                owner_user_id=sender_id,
                customer_id=customer.id,
                channel="email",
                status="queued",
                template_id=tpl.id,
                variables={"first_name": first_name(customer), **appointment_values(appt)},
            )
            db.add(msg)
            db.flush()
        row = AppointmentNotification(
            appointment_id=appt.id,
            kind=kind,
            dedupe_key=dedupe,
            status="queued" if msg else "skipped",
            reason=why_not,
            outbound_message_id=msg.id if msg else None,
            to_email=to,
        )
        db.add(row)
        db.flush()
        savepoint.commit()
    except IntegrityError:
        savepoint.rollback()
        return db.query(AppointmentNotification).filter(AppointmentNotification.dedupe_key == dedupe).first()
    record_audit(
        db,
        actor=actor,
        action=f"doctor_appointment.{kind}_email_{row.status}",
        entity_type="appointment",
        entity_id=appt.id,
        metadata={"outbound_message_id": str(row.outbound_message_id) if row.outbound_message_id else None, "reason": why_not},
    )
    return row


def queue_invitation_email(db: Session, *, customer: Customer, sender: User, appointment_type: str, link: str, expires_text: str) -> OutboundMessage:
    to, why_not = usable_email(customer)
    if to is None:
        raise HTTPException(status_code=422, detail=f"{why_not}, so the link cannot be emailed. Copy the link or use WhatsApp instead.")
    tpl = template(db, INVITE_TEMPLATE)
    if LINK_PLACEHOLDER not in (tpl.body or ""):
        raise HTTPException(status_code=503, detail=f"The '{INVITE_TEMPLATE}' email template no longer contains {LINK_PLACEHOLDER}. Fix it on the Templates page.")
    msg = OutboundMessage(
        owner_user_id=sender.id,
        customer_id=customer.id,
        channel="email",
        status="queued",
        template_id=tpl.id,
        variables={
            "first_name": first_name(customer),
            "appointment_type": type_label(appointment_type),
            "booking_link": link,
            "link_expires": expires_text,
            # The worker keeps the link out of the contact thread and wipes it once sent.
            "_redact": ["booking_link"],
        },
    )
    db.add(msg)
    db.flush()
    return msg
