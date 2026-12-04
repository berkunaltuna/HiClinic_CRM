"""Doctor availability, patient booking links, booking safety and CRM integration."""

from __future__ import annotations

import threading
import uuid
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError

from accounts import staff_token
from app.db.models import (
    Appointment,
    AppointmentNotification,
    AuditLog,
    AutomationSend,
    BookingInvitation,
    Customer,
    Deal,
    OutboundMessage,
    Template,
)
from app.db.session import SessionLocal
from app.services import messaging_automations as automations
from app.services import scheduling as sch
from app.services import scheduling_email as mail
from app.services.booking_portal_auth import failed_attempts

UTC = timezone.utc
LONDON = ZoneInfo("Europe/London")


@pytest.fixture(autouse=True)
def _reset_limiter():
    failed_attempts.reset()
    yield


# --- helpers ------------------------------------------------------------------------------


def staff(client, role: str) -> dict:
    email = f"{role}_{uuid.uuid4().hex[:8]}@example.com"
    return {"Authorization": f"Bearer {staff_token(client, email, role=role)}"}


def uid(client, headers) -> str:
    return client.get("/auth/me", headers=headers).json()["id"]


def new_patient(client, headers, name="Ayse Patient", email=None, phone=None) -> str:
    email = email if email is not None else f"p_{uuid.uuid4().hex[:6]}@example.com"
    r = client.post("/customers", json={"name": name, "email": email or None, "phone": phone}, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def assign_assistant(client, admin_headers, assistant_id: str, doctor_ids: list[str]) -> None:
    r = client.put(f"/care/assistants/{assistant_id}/doctors", json={"doctor_user_ids": doctor_ids}, headers=admin_headers)
    assert r.status_code == 200, r.text


def next_weekday(iso_weekday: int, min_days_ahead: int = 14) -> date:
    d = date.today() + timedelta(days=min_days_ahead)
    while d.isoweekday() != iso_weekday:
        d += timedelta(days=1)
    return d


def rule_payload(doctor_id: str, **over) -> dict:
    monday = next_weekday(1)
    body = {
        "doctor_user_id": doctor_id,
        "appointment_type": "consultation",
        "starts_on": str(monday),
        "ends_on": str(monday + timedelta(days=13)),
        "weekdays": [1, 3],
        "start_time": "09:00",
        "end_time": "12:00",
        "timezone": "Europe/London",
        "slot_minutes": 30,
        "buffer_minutes": 0,
        "min_notice_minutes": 60,
        "location_type": "in_person",
        "location": "Clinic, 1 High Street, London",
    }
    body.update(over)
    return body


def create_rule(client, headers, doctor_id: str, **over) -> dict:
    r = client.post("/scheduling/rules", json=rule_payload(doctor_id, **over), headers=headers)
    assert r.status_code == 201, r.text
    return r.json()


def london(d: date, hh: int, mm: int = 0) -> datetime:
    return datetime.combine(d, time(hh, mm)).replace(tzinfo=LONDON).astimezone(UTC)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def invite(client, headers, customer_id: str, doctor_id: str, *, delivery="copy", **over) -> dict:
    monday = next_weekday(1)
    body = {
        "doctor_user_id": doctor_id,
        "appointment_type": "consultation",
        "window_starts_on": str(monday),
        "window_ends_on": str(monday + timedelta(days=13)),
        "delivery": delivery,
    }
    body.update(over)
    r = client.post(f"/customers/{customer_id}/booking-invitations", json=body, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()


def portal_session(client, booking_url: str) -> dict:
    token = booking_url.split("#token=", 1)[1]
    r = client.post("/portal/booking/session", json={"token": token})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['session_token']}"}


@pytest.fixture()
def team(client, admin_headers):
    """A doctor with availability, an admin, a coordinator, and a patient."""
    doctor_h = staff(client, "doctor")
    doctor_id = uid(client, doctor_h)
    coordinator_h = staff(client, "coordinator")
    rule = create_rule(client, doctor_h, doctor_id)
    return {"doctor_h": doctor_h, "doctor_id": doctor_id, "admin_h": admin_headers, "coord_h": coordinator_h, "rule": rule}


# --- 1. doctor creates availability -----------------------------------------------------------


def test_doctor_creates_availability_for_date_range_and_weekdays(client, db):
    doctor_h = staff(client, "doctor")
    doctor_id = uid(client, doctor_h)
    rule = create_rule(client, doctor_h, doctor_id)
    monday = date.fromisoformat(rule["starts_on"])
    assert rule["weekdays"] == [1, 3] and rule["created_by_email"]

    cal = client.get("/scheduling/calendar", params={"doctor_id": doctor_id, "start": str(monday), "end": str(monday + timedelta(days=13))}, headers=doctor_h)
    assert cal.status_code == 200, cal.text
    days = sorted({w["day"] for w in cal.json()["windows"]})
    # Two weeks of Mondays and Wednesdays only.
    assert days == [str(monday), str(monday + timedelta(days=2)), str(monday + timedelta(days=7)), str(monday + timedelta(days=9))]

    slots = sch.available_slots(db, uuid.UUID(doctor_id), "consultation", monday, monday + timedelta(days=13))
    assert len(slots) == 4 * 6  # 09:00-12:00 in 30-minute slots, on 4 days
    assert slots[0].starts_at == london(monday, 9)

    audit = db.query(AuditLog).filter(AuditLog.action == "availability.rule_created", AuditLog.entity_id == uuid.UUID(rule["id"])).one()
    assert str(audit.actor_user_id) == doctor_id

    # Configurable slot length and buffer: 45 minutes + 15 buffer => one slot per hour.
    other = create_rule(client, doctor_h, doctor_id, weekdays=[5], slot_minutes=45, buffer_minutes=15, start_time="13:00", end_time="16:00")
    friday = monday + timedelta(days=4)
    fr = sch.available_slots(db, uuid.UUID(doctor_id), "consultation", friday, friday)
    assert [s.starts_at for s in fr] == [london(friday, 13), london(friday, 14), london(friday, 15)]
    assert all((s.ends_at - s.starts_at) == timedelta(minutes=45) for s in fr)
    assert other["slot_minutes"] == 45


def test_availability_cannot_be_in_the_past_or_overlap(client, team):
    yesterday = date.today() - timedelta(days=1)
    r = client.post("/scheduling/rules", json=rule_payload(team["doctor_id"], starts_on=str(yesterday)), headers=team["doctor_h"])
    assert r.status_code == 422 and "past" in r.json()["detail"]

    # Same doctor, overlapping hours on a shared weekday (even for another appointment type).
    r = client.post("/scheduling/rules", json=rule_payload(team["doctor_id"], weekdays=[3, 5], start_time="11:30", end_time="13:00", appointment_type="follow_up"), headers=team["doctor_h"])
    assert r.status_code == 409 and r.json()["detail"]["code"] == "availability_overlap"

    # Adjacent hours are fine.
    r = client.post("/scheduling/rules", json=rule_payload(team["doctor_id"], weekdays=[3], start_time="12:00", end_time="13:00", appointment_type="follow_up"), headers=team["doctor_h"])
    assert r.status_code == 201, r.text

    # Exceptions entirely in the past are refused.
    past = datetime.now(LONDON).replace(tzinfo=None) - timedelta(days=2)
    r = client.post("/scheduling/exceptions", json={"doctor_user_id": team["doctor_id"], "starts_local": past.isoformat(), "ends_local": (past + timedelta(hours=2)).isoformat(), "timezone": "Europe/London"}, headers=team["doctor_h"])
    assert r.status_code == 422


# --- 2. assistants -----------------------------------------------------------------------------


def test_assigned_assistant_manages_availability_unassigned_denied(client, admin_headers, team):
    assistant_h = staff(client, "doctor_assistant")
    other_assistant_h = staff(client, "doctor_assistant")
    assign_assistant(client, admin_headers, uid(client, assistant_h), [team["doctor_id"]])

    # Assigned: create, edit, remove availability and add time off for the doctor.
    rule = create_rule(client, assistant_h, team["doctor_id"], weekdays=[5])
    r = client.put(f"/scheduling/rules/{rule['id']}", json=rule_payload(team["doctor_id"], weekdays=[5], end_time="11:00"), headers=assistant_h)
    assert r.status_code == 200 and r.json()["end_time"] == "11:00:00" and r.json()["updated_by_email"]
    monday = next_weekday(1)
    r = client.get("/scheduling/calendar", params={"doctor_id": team["doctor_id"], "start": str(monday), "end": str(monday + timedelta(days=6))}, headers=assistant_h)
    assert r.status_code == 200
    assert client.post(f"/scheduling/rules/{rule['id']}/archive", json={}, headers=assistant_h).status_code == 204
    me = client.get("/scheduling/me", headers=assistant_h).json()
    assert [d["id"] for d in me["doctors"]] == [team["doctor_id"]]

    # Unassigned assistant: every route says not found.
    other = team["rule"]["id"]
    assert client.get("/scheduling/calendar", params={"doctor_id": team["doctor_id"], "start": str(monday), "end": str(monday)}, headers=other_assistant_h).status_code == 404
    assert client.post("/scheduling/rules", json=rule_payload(team["doctor_id"], weekdays=[6]), headers=other_assistant_h).status_code == 404
    assert client.put(f"/scheduling/rules/{other}", json=rule_payload(team["doctor_id"]), headers=other_assistant_h).status_code == 404
    assert client.post(f"/scheduling/rules/{other}/archive", json={}, headers=other_assistant_h).status_code == 404
    assert client.get("/scheduling/me", headers=other_assistant_h).json()["doctors"] == []

    # CRM roles cannot manage availability at all; the default "user" role reaches nothing.
    assert client.post("/scheduling/rules", json=rule_payload(team["doctor_id"], weekdays=[6]), headers=team["coord_h"]).status_code == 403
    assert client.post("/scheduling/rules", json=rule_payload(team["doctor_id"], weekdays=[6]), headers=staff(client, "user")).status_code == 403


# --- 3. doctor isolation ------------------------------------------------------------------------


def test_doctor_cannot_view_or_alter_other_doctors_schedule(client, db, team):
    other_h = staff(client, "doctor")
    other_id = uid(client, other_h)
    other_rule = create_rule(client, other_h, other_id)
    pid = new_patient(client, team["coord_h"])
    monday = next_weekday(1)
    booked = client.post("/scheduling/appointments", json={"customer_id": pid, "doctor_user_id": other_id, "appointment_type": "consultation", "starts_at": iso(london(monday, 9))}, headers=team["admin_h"])
    assert booked.status_code == 201, booked.text
    appt_id = booked.json()["id"]
    h = team["doctor_h"]

    assert client.get("/scheduling/calendar", params={"doctor_id": other_id, "start": str(monday), "end": str(monday)}, headers=h).status_code == 404
    assert client.put(f"/scheduling/rules/{other_rule['id']}", json=rule_payload(other_id), headers=h).status_code == 404
    assert client.post(f"/scheduling/rules/{other_rule['id']}/archive", json={}, headers=h).status_code == 404
    assert client.post("/scheduling/rules", json=rule_payload(other_id, weekdays=[6]), headers=h).status_code == 404
    assert client.post("/scheduling/exceptions", json={"doctor_user_id": other_id, "starts_local": f"{monday}T09:00", "ends_local": f"{monday}T10:00", "timezone": "Europe/London"}, headers=h).status_code == 404
    assert client.get("/scheduling/appointments", params={"doctor_id": other_id, "start": str(monday), "end": str(monday)}, headers=h).status_code == 404
    assert client.post(f"/scheduling/appointments/{appt_id}/cancel", json={}, headers=h).status_code == 404
    assert client.post(f"/scheduling/appointments/{appt_id}/reschedule", json={"starts_at": iso(london(monday, 10))}, headers=h).status_code == 404
    # Listing without a doctor shows only their own appointments.
    mine = client.get("/scheduling/appointments", params={"start": str(monday), "end": str(monday)}, headers=h).json()
    assert all(a["doctor_user_id"] == team["doctor_id"] for a in mine) and appt_id not in [a["id"] for a in mine]
    # The other doctor still sees theirs; nothing changed.
    assert db.get(Appointment, uuid.UUID(appt_id)).status == "booked"
    theirs = client.get("/scheduling/appointments", params={"start": str(monday), "end": str(monday)}, headers=other_h).json()
    assert [a["id"] for a in theirs] == [appt_id]


# --- 4/5. patient booking link ------------------------------------------------------------------


def test_patient_sees_only_free_slots_and_no_other_patients_details(client, db, team):
    monday = next_weekday(1)
    first = new_patient(client, team["coord_h"], name="Zeynep Secret", email="zeynep.secret@example.com", phone="+447700900111")
    r = client.post("/scheduling/appointments", json={"customer_id": first, "doctor_user_id": team["doctor_id"], "appointment_type": "consultation", "starts_at": iso(london(monday, 9)), "notes": "private reason: revision"}, headers=team["admin_h"])
    assert r.status_code == 201, r.text

    second = new_patient(client, team["coord_h"], name="Mehmet Other")
    issued = invite(client, team["coord_h"], second, team["doctor_id"])
    ph = portal_session(client, issued["booking_url"])
    slots = client.get("/portal/booking/slots", headers=ph)
    assert slots.status_code == 200
    body = slots.json()
    starts = [s["starts_at"] for s in body["slots"]]
    assert body["timezone"] == "Europe/London"
    assert iso(london(monday, 9)).replace("Z", "+00:00") not in [s.replace("Z", "+00:00") for s in starts]
    assert all(set(s) == {"starts_at", "ends_at"} for s in body["slots"])
    raw = slots.text + client.get("/portal/booking", headers=ph).text
    for secret in ("Zeynep", "zeynep.secret", "7700900111", "revision", first):
        assert secret not in raw

    # Portal sessions never work on staff routes, and staff tokens never work on the portal.
    assert client.get(f"/customers/{first}", headers=ph).status_code == 401
    assert client.get("/scheduling/me", headers=ph).status_code == 401
    assert client.get("/portal/booking", headers=team["admin_h"]).status_code == 401
    # A slot that is taken cannot be booked through the link.
    r = client.post("/portal/booking/book", json={"starts_at": iso(london(monday, 9)), "confirm_contact": True}, headers=ph)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "slot_unavailable"
    assert r.json()["detail"]["slots"], "remaining slots are offered"
    assert "Zeynep" not in r.text


def test_patient_booking_creates_linked_appointment(client, db, team):
    pid = new_patient(client, team["coord_h"], name="Ayse Booker", email="ayse.booker@example.com")
    cust = db.get(Customer, uuid.UUID(pid))
    deal = Deal(customer_id=cust.id, owner_user_id=cust.owner_user_id, status="open", treatment_interest="Hair transplant")
    db.add(deal)
    db.commit()
    issued = invite(client, team["coord_h"], pid, team["doctor_id"])
    assert issued["invitation"]["deal_id"] == str(deal.id) and issued["available_slot_count"] > 0

    ph = portal_session(client, issued["booking_url"])
    info = client.get("/portal/booking", headers=ph).json()
    assert info["patient_first_name"] == "Ayse" and info["appointment"] is None and info["email_on_file"].startswith("a")
    assert "booker@" not in info["email_on_file"]  # masked
    slot = client.get("/portal/booking/slots", headers=ph).json()["slots"][2]

    assert client.post("/portal/booking/book", json={"starts_at": slot["starts_at"]}, headers=ph).status_code == 422  # must confirm contact
    r = client.post("/portal/booking/book", json={"starts_at": slot["starts_at"], "confirm_contact": True}, headers=ph)
    assert r.status_code == 200, r.text
    assert r.json()["appointment"]["status"] == "booked" and r.json()["appointment"]["timezone"] == "Europe/London"

    db.expire_all()
    appt = db.query(Appointment).filter(Appointment.booking_invitation_id == uuid.UUID(issued["invitation"]["id"])).one()
    assert appt.customer_id == cust.id
    assert str(appt.doctor_user_id) == team["doctor_id"]
    assert appt.deal_id == deal.id
    assert appt.event_id is None and appt.status == "booked" and appt.source == "patient_link"
    assert appt.location == "Clinic, 1 High Street, London" and appt.location_type == "in_person"
    assert appt.starts_at == datetime.fromisoformat(slot["starts_at"].replace("Z", "+00:00"))
    assert db.get(Customer, cust.id).stage == "appointment_booked"
    audit = db.query(AuditLog).filter(AuditLog.action == "doctor_appointment.booked", AuditLog.entity_id == appt.id).one()
    assert audit.actor_user_id is None and audit.meta["actor_type"] == "patient"

    # The link cannot create a second appointment.
    other_slot = client.get("/portal/booking/slots", headers=ph).json()["slots"][0]
    r = client.post("/portal/booking/book", json={"starts_at": other_slot["starts_at"], "confirm_contact": True}, headers=ph)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "already_booked"
    assert db.query(Appointment).filter(Appointment.customer_id == cust.id).count() == 1

    # Staff see the booking on the patient record and the link as "booked".
    listed = client.get(f"/customers/{pid}/booking-invitations", headers=team["coord_h"]).json()
    assert listed[0]["state"] == "booked" and listed[0]["appointment"]["id"] == str(appt.id)

    # Revoked links stop working at once (the booking is kept).
    assert client.post(f"/booking-invitations/{issued['invitation']['id']}/revoke", json={}, headers=team["coord_h"]).status_code == 200
    assert client.get("/portal/booking", headers=ph).status_code == 401
    assert db.get(Appointment, appt.id).status == "booked"


def test_invitation_requires_enquiry_choice_and_scoped_staff(client, db, team):
    pid = new_patient(client, team["coord_h"])
    cust = db.get(Customer, uuid.UUID(pid))
    d1 = Deal(customer_id=cust.id, owner_user_id=cust.owner_user_id, status="open", treatment_interest="Dental")
    d2 = Deal(customer_id=cust.id, owner_user_id=cust.owner_user_id, status="open", treatment_interest="Hair")
    db.add_all([d1, d2])
    db.commit()
    monday = next_weekday(1)
    body = {"doctor_user_id": team["doctor_id"], "appointment_type": "consultation", "window_starts_on": str(monday), "window_ends_on": str(monday + timedelta(days=6)), "delivery": "copy"}
    r = client.post(f"/customers/{pid}/booking-invitations", json=body, headers=team["coord_h"])
    assert r.status_code == 409 and r.json()["detail"]["code"] == "deal_selection_required" and len(r.json()["detail"]["deals"]) == 2
    assert db.query(BookingInvitation).filter(BookingInvitation.customer_id == cust.id).count() == 0
    r = client.post(f"/customers/{pid}/booking-invitations", json={**body, "deal_id": str(d2.id)}, headers=team["coord_h"])
    assert r.status_code == 201 and r.json()["invitation"]["deal_id"] == str(d2.id)
    # Staff booking follows the same rule.
    r = client.post("/scheduling/appointments", json={"customer_id": pid, "doctor_user_id": team["doctor_id"], "appointment_type": "consultation", "starts_at": iso(london(monday, 9))}, headers=team["coord_h"])
    assert r.status_code == 409 and r.json()["detail"]["code"] == "deal_selection_required"
    # No availability of that type in the period -> refused.
    r = client.post(f"/customers/{pid}/booking-invitations", json={**body, "deal_id": str(d1.id), "appointment_type": "surgery"}, headers=team["coord_h"])
    assert r.status_code == 422
    # The doctor cannot invite patients who are not assigned to them.
    r = client.post(f"/customers/{pid}/booking-invitations", json={**body, "deal_id": str(d1.id)}, headers=team["doctor_h"])
    assert r.status_code == 404


# --- 6. double booking ------------------------------------------------------------------------------


def test_simultaneous_bookings_for_one_slot_only_one_succeeds(client, db, team):
    monday = next_weekday(1)
    doctor_id = uuid.UUID(team["doctor_id"])
    p1 = uuid.UUID(new_patient(client, team["coord_h"], name="Racer One"))
    p2 = uuid.UUID(new_patient(client, team["coord_h"], name="Racer Two"))
    when = london(monday, 10)
    barrier = threading.Barrier(2)
    results: dict[str, str] = {}

    def attempt(customer_id):
        s = SessionLocal()
        try:
            customer = s.get(Customer, customer_id)
            barrier.wait()
            sch.book(s, customer=customer, doctor_id=doctor_id, appointment_type="consultation", starts_at=when, deal=None, actor=None, source="patient_link")
            s.commit()
            results[str(customer_id)] = "booked"
        except HTTPException as exc:
            s.rollback()
            results[str(customer_id)] = exc.detail["code"] if isinstance(exc.detail, dict) else str(exc.detail)
        finally:
            s.close()

    threads = [threading.Thread(target=attempt, args=(c,)) for c in (p1, p2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert sorted(results.values()) == ["booked", "slot_unavailable"], results
    db.expire_all()
    active = db.query(Appointment).filter(Appointment.doctor_user_id == doctor_id, Appointment.starts_at == when, Appointment.status != "cancelled").all()
    assert len(active) == 1


def test_database_rejects_overlapping_doctor_appointments(client, db, team):
    """The exclusion constraint holds even when application checks are bypassed."""
    monday = next_weekday(1)
    doctor_id = uuid.UUID(team["doctor_id"])
    p1 = uuid.UUID(new_patient(client, team["coord_h"]))
    start = london(monday, 11)

    def raw(session, s, e, status="booked"):
        session.add(Appointment(doctor_user_id=doctor_id, customer_id=p1, starts_at=s, ends_at=e, appointment_type="consultation", status=status, timezone="Europe/London"))
        session.flush()

    s1 = SessionLocal()
    try:
        raw(s1, start, start + timedelta(minutes=30))
        s1.commit()
        with pytest.raises(IntegrityError):
            raw(s1, start + timedelta(minutes=15), start + timedelta(minutes=45))
        s1.rollback()
        # Cancelled rows don't block, and back-to-back appointments are allowed.
        raw(s1, start, start + timedelta(minutes=30), status="cancelled")
        raw(s1, start + timedelta(minutes=30), start + timedelta(minutes=60))
        s1.commit()
    finally:
        s1.close()


# --- 7. exceptions and bookings remove slots ----------------------------------------------------------


def test_exceptions_and_bookings_remove_slots(client, db, team):
    monday = next_weekday(1)
    doctor_id = uuid.UUID(team["doctor_id"])
    before = [s.starts_at for s in sch.available_slots(db, doctor_id, "consultation", monday, monday)]
    assert len(before) == 6

    r = client.post("/scheduling/exceptions", json={"doctor_user_id": team["doctor_id"], "starts_local": f"{monday}T10:00", "ends_local": f"{monday}T11:00", "timezone": "Europe/London", "reason": "Surgery"}, headers=team["doctor_h"])
    assert r.status_code == 201, r.text
    exc_id = r.json()["id"]
    pid = new_patient(client, team["coord_h"])
    assert client.post("/scheduling/appointments", json={"customer_id": pid, "doctor_user_id": team["doctor_id"], "appointment_type": "consultation", "starts_at": iso(london(monday, 11, 30))}, headers=team["admin_h"]).status_code == 201

    after = [s.starts_at for s in sch.available_slots(db, doctor_id, "consultation", monday, monday)]
    assert after == [london(monday, 9), london(monday, 9, 30), london(monday, 11)]

    # The patient page shows the same (and never the time-off reason).
    other = new_patient(client, team["coord_h"])
    ph = portal_session(client, invite(client, team["coord_h"], other, team["doctor_id"], window_starts_on=str(monday), window_ends_on=str(monday))["booking_url"])
    slots = client.get("/portal/booking/slots", headers=ph)
    assert [datetime.fromisoformat(s["starts_at"].replace("Z", "+00:00")) for s in slots.json()["slots"]] == after
    assert "Surgery" not in slots.text

    # Buffers pad existing bookings.
    rule_id = team["rule"]["id"]
    r = client.put(f"/scheduling/rules/{rule_id}", json=rule_payload(team["doctor_id"], buffer_minutes=30), headers=team["doctor_h"])
    assert r.status_code == 200, r.text
    padded = [s.starts_at for s in sch.available_slots(db, doctor_id, "consultation", monday, monday)]
    # 60-minute steps from 09:00: 09:00 ok; 10:00 in time off; 11:00 is next to the 11:30 booking.
    assert padded == [london(monday, 9)]

    # Removing the time off brings its slots back.
    assert client.post(f"/scheduling/exceptions/{exc_id}/remove", headers=team["doctor_h"]).status_code == 204
    assert london(monday, 10) in [s.starts_at for s in sch.available_slots(db, doctor_id, "consultation", monday, monday)]


# --- 8. edits with bookings need conflict resolution ------------------------------------------------------


def test_editing_availability_with_bookings_requires_conflict_resolution(client, db, team):
    monday = next_weekday(1)
    pid = new_patient(client, team["coord_h"], name="Conflict Patient")
    appt = client.post("/scheduling/appointments", json={"customer_id": pid, "doctor_user_id": team["doctor_id"], "appointment_type": "consultation", "starts_at": iso(london(monday, 11))}, headers=team["admin_h"]).json()
    rule_id = team["rule"]["id"]

    # Shrinking the hours would leave the 11:00 booking outside availability: refused.
    r = client.put(f"/scheduling/rules/{rule_id}", json=rule_payload(team["doctor_id"], end_time="10:30"), headers=team["doctor_h"])
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["code"] == "booking_conflicts" and [c["appointment_id"] for c in detail["conflicts"]] == [appt["id"]]
    assert detail["conflicts"][0]["patient_name"] == "Conflict Patient"
    db.expire_all()
    stored = db.get(Appointment, uuid.UUID(appt["id"]))
    assert stored.status == "booked" and stored.starts_at == london(monday, 11)
    assert client.get("/scheduling/calendar", params={"doctor_id": team["doctor_id"], "start": str(monday), "end": str(monday)}, headers=team["doctor_h"]).json()["rules"][0]["end_time"] == "12:00:00"

    # Removing the availability or adding time off over it: also refused.
    r = client.post(f"/scheduling/rules/{rule_id}/archive", json={}, headers=team["doctor_h"])
    assert r.status_code == 409 and r.json()["detail"]["code"] == "booking_conflicts"
    r = client.post("/scheduling/exceptions", json={"doctor_user_id": team["doctor_id"], "starts_local": f"{monday}T10:45", "ends_local": f"{monday}T12:00", "timezone": "Europe/London"}, headers=team["doctor_h"])
    assert r.status_code == 409

    # Explicitly keeping the booking resolves it: the edit applies, the booking is unchanged.
    r = client.put(f"/scheduling/rules/{rule_id}", json=rule_payload(team["doctor_id"], end_time="10:30", acknowledged_conflict_ids=[appt["id"]]), headers=team["doctor_h"])
    assert r.status_code == 200, r.text
    db.expire_all()
    stored = db.get(Appointment, uuid.UUID(appt["id"]))
    assert stored.status == "booked" and stored.starts_at == london(monday, 11)
    log = db.query(AuditLog).filter(AuditLog.action == "availability.rule_updated", AuditLog.entity_id == uuid.UUID(rule_id)).one()
    assert log.meta["kept_outside_availability"] == [appt["id"]]


def test_conflict_resolved_by_cancelling_first(client, db, team):
    monday = next_weekday(1)
    pid = new_patient(client, team["coord_h"])
    appt = client.post("/scheduling/appointments", json={"customer_id": pid, "doctor_user_id": team["doctor_id"], "appointment_type": "consultation", "starts_at": iso(london(monday, 9))}, headers=team["admin_h"]).json()
    assert client.post(f"/scheduling/rules/{team['rule']['id']}/archive", json={}, headers=team["doctor_h"]).status_code == 409
    assert client.post(f"/scheduling/appointments/{appt['id']}/cancel", json={"reason": "doctor away"}, headers=team["doctor_h"]).status_code == 200
    assert client.post(f"/scheduling/rules/{team['rule']['id']}/archive", json={}, headers=team["doctor_h"]).status_code == 204


# --- 9. timezones and daylight saving ----------------------------------------------------------------------


def _spec(**over) -> sch.RuleSpec:
    base = dict(id=None, doctor_user_id=uuid.uuid4(), appointment_type="consultation", starts_on=date(2027, 3, 22), ends_on=date(2027, 4, 4),
                weekdays=[1, 2, 3, 4, 5, 6, 7], start_time=time(9), end_time=time(10), timezone="Europe/London", slot_minutes=30,
                buffer_minutes=0, min_notice_minutes=0, location_type="online", location=None, video_url=None)
    base.update(over)
    return sch.RuleSpec(**base)


def test_timezone_and_daylight_saving_boundaries():
    # UK clocks go forward on Sunday 28 March 2027: 09:00 local is 09:00Z before, 08:00Z after.
    slots = sch.rule_slots(_spec(), date(2027, 3, 27), date(2027, 3, 29))
    starts = [s.starts_at for s in slots]
    assert starts[0] == datetime(2027, 3, 27, 9, 0, tzinfo=UTC)
    assert datetime(2027, 3, 28, 8, 0, tzinfo=UTC) in starts and datetime(2027, 3, 29, 8, 0, tzinfo=UTC) in starts
    assert all(s.ends_at - s.starts_at == timedelta(minutes=30) for s in slots)

    # Local times skipped by the change never become slots (01:00-01:59 doesn't exist).
    night = sch.rule_slots(_spec(start_time=time(0, 30), end_time=time(3, 0)), date(2027, 3, 28), date(2027, 3, 28))
    assert [s.starts_at.astimezone(LONDON).strftime("%H:%M") for s in night] == ["00:30", "02:00", "02:30"]
    assert [s.starts_at for s in night] == [datetime(2027, 3, 28, 0, 30, tzinfo=UTC), datetime(2027, 3, 28, 1, 0, tzinfo=UTC), datetime(2027, 3, 28, 1, 30, tzinfo=UTC)]

    # Clocks go back on 31 October 2027: 01:00-01:59 happens twice, so those times are skipped
    # rather than offering two identical-looking slots.
    back = sch.rule_slots(_spec(starts_on=date(2027, 10, 25), ends_on=date(2027, 11, 5), start_time=time(0, 0), end_time=time(3, 0)), date(2027, 10, 31), date(2027, 10, 31))
    labels = [s.starts_at.astimezone(LONDON).strftime("%H:%M %Z") for s in back]
    assert labels == ["00:00 BST", "00:30 BST", "02:00 GMT", "02:30 GMT"]
    assert len({s.starts_at for s in back}) == len(back)

    # Another zone: the same rule in Europe/Istanbul (no DST, UTC+3).
    ist = sch.rule_slots(_spec(timezone="Europe/Istanbul"), date(2027, 3, 29), date(2027, 3, 29))
    assert ist[0].starts_at == datetime(2027, 3, 29, 6, 0, tzinfo=UTC)

    # Coverage across the change: an appointment at 09:00 BST is inside the rule.
    assert sch.is_covered(datetime(2027, 3, 29, 8, 0, tzinfo=UTC), datetime(2027, 3, 29, 8, 30, tzinfo=UTC), [_spec()], [])
    assert not sch.is_covered(datetime(2027, 3, 29, 9, 0, tzinfo=UTC), datetime(2027, 3, 29, 9, 30, tzinfo=UTC), [_spec()], [])


def test_dst_booking_end_to_end_stores_utc_and_zone(client, db):
    if date.today() > date(2027, 3, 20):
        pytest.skip("Uses the March 2027 UK clock change")
    doctor_h = staff(client, "doctor")
    doctor_id = uid(client, doctor_h)
    create_rule(client, doctor_h, doctor_id, starts_on="2027-03-26", ends_on="2027-03-30", weekdays=[1, 2, 3, 4, 5, 6, 7], start_time="09:00", end_time="10:00")
    cal = client.get("/scheduling/calendar", params={"doctor_id": doctor_id, "start": "2027-03-27", "end": "2027-03-29"}, headers=doctor_h).json()
    starts = [w["starts_at"] for w in cal["windows"]]
    assert starts == ["2027-03-27T09:00:00Z", "2027-03-28T08:00:00Z", "2027-03-29T08:00:00Z"]
    admin_h = staff(client, "admin")
    pid = new_patient(client, admin_h)
    r = client.post("/scheduling/appointments", json={"customer_id": pid, "doctor_user_id": doctor_id, "appointment_type": "consultation", "starts_at": "2027-03-29T09:00:00+01:00"}, headers=admin_h)
    assert r.status_code == 201, r.text
    appt = db.get(Appointment, uuid.UUID(r.json()["id"]))
    assert appt.starts_at == datetime(2027, 3, 29, 8, 0, tzinfo=UTC) and appt.timezone == "Europe/London"
    values = mail.appointment_values(appt)
    assert values["appointment_time"] == "09:00" and values["appointment_timezone"] == "Europe/London, BST"
    # A time that is not a slot (e.g. naive or off-grid) is refused.
    bad = client.post("/scheduling/appointments", json={"customer_id": pid, "doctor_user_id": doctor_id, "appointment_type": "consultation", "starts_at": "2027-03-29T09:10:00+01:00"}, headers=admin_h)
    assert bad.status_code == 409


# --- 10. cancellation and rescheduling ------------------------------------------------------------------------


def test_cancel_and_reschedule_release_slots_and_audit(client, db, team):
    monday = next_weekday(1)
    doctor_id = uuid.UUID(team["doctor_id"])
    pid = new_patient(client, team["coord_h"], email="moving@example.com")
    issued = invite(client, team["coord_h"], pid, team["doctor_id"])
    ph = portal_session(client, issued["booking_url"])
    assert client.post("/portal/booking/book", json={"starts_at": iso(london(monday, 9)), "confirm_contact": True}, headers=ph).status_code == 200
    appt = db.query(Appointment).filter(Appointment.booking_invitation_id == uuid.UUID(issued["invitation"]["id"])).one()
    free = lambda: [s.starts_at for s in sch.available_slots(db, doctor_id, "consultation", monday, monday)]  # noqa: E731
    assert london(monday, 9) not in free()

    # Patient moves it: the old time is free again, the new one is taken; same row, audited.
    r = client.post("/portal/booking/reschedule", json={"starts_at": iso(london(monday, 10))}, headers=ph)
    assert r.status_code == 200, r.text
    db.expire_all()
    assert db.get(Appointment, appt.id).starts_at == london(monday, 10)
    assert london(monday, 9) in free() and london(monday, 10) not in free()
    log = db.query(AuditLog).filter(AuditLog.action == "doctor_appointment.rescheduled", AuditLog.entity_id == appt.id).one()
    assert log.before["starts_at"].startswith(london(monday, 9).isoformat()[:16]) and log.after["starts_at"].startswith(london(monday, 10).isoformat()[:16])
    assert log.meta["actor_type"] == "patient"

    # Staff move it again.
    r = client.post(f"/scheduling/appointments/{appt.id}/reschedule", json={"starts_at": iso(london(monday, 11))}, headers=team["doctor_h"])
    assert r.status_code == 200 and london(monday, 10) in free()
    staff_log = db.query(AuditLog).filter(AuditLog.action == "doctor_appointment.rescheduled", AuditLog.entity_id == appt.id, AuditLog.actor_user_id == doctor_id).one()
    assert staff_log.meta["actor_type"] == "staff"

    # Moving onto a taken slot is refused with the alternatives.
    other = new_patient(client, team["coord_h"])
    client.post("/scheduling/appointments", json={"customer_id": other, "doctor_user_id": team["doctor_id"], "appointment_type": "consultation", "starts_at": iso(london(monday, 9))}, headers=team["admin_h"])
    r = client.post(f"/scheduling/appointments/{appt.id}/reschedule", json={"starts_at": iso(london(monday, 9))}, headers=team["doctor_h"])
    assert r.status_code == 409 and r.json()["detail"]["code"] == "slot_unavailable"

    # Patient cancels: kept (not deleted) with who/why, and the slot is bookable again.
    r = client.post("/portal/booking/cancel", json={"reason": "travel changed"}, headers=ph)
    assert r.status_code == 200 and r.json()["appointment"] is None
    db.expire_all()
    stored = db.get(Appointment, appt.id)
    assert stored.status == "cancelled" and stored.cancelled_by_actor == "patient" and stored.cancel_reason == "travel changed"
    assert london(monday, 11) in free()
    assert db.query(AuditLog).filter(AuditLog.action == "doctor_appointment.cancelled", AuditLog.entity_id == appt.id).count() == 1
    assert db.query(AuditLog).filter(AuditLog.entity_id == appt.id, AuditLog.action.like("doctor_appointment.%")).count() >= 4

    # The same link can book again after a cancellation (one live booking at a time).
    r = client.post("/portal/booking/book", json={"starts_at": iso(london(monday, 11)), "confirm_contact": True}, headers=ph)
    assert r.status_code == 200, r.text


# --- 11. confirmation email ---------------------------------------------------------------------------------------


def test_confirmation_email_queued_once_with_details(client, db, team):
    pid = new_patient(client, team["coord_h"], name="Elif Email", email="elif@example.com")
    monday = next_weekday(1)
    r = client.post("/scheduling/appointments", json={"customer_id": pid, "doctor_user_id": team["doctor_id"], "appointment_type": "consultation", "starts_at": iso(london(monday, 9, 30))}, headers=team["admin_h"])
    assert r.status_code == 201
    appt = db.get(Appointment, uuid.UUID(r.json()["id"]))
    tpl = db.query(Template).filter(Template.name == "doctor_appointment_confirmation").one()
    msgs = db.query(OutboundMessage).filter(OutboundMessage.customer_id == uuid.UUID(pid), OutboundMessage.template_id == tpl.id).all()
    assert len(msgs) == 1
    v = msgs[0].variables
    local = london(monday, 9, 30).astimezone(LONDON)
    assert msgs[0].channel == "email" and msgs[0].status == "queued"
    assert v["first_name"] == "Elif"
    assert v["appointment_date"] == f"{local:%A} {local.day} {local:%B %Y}"
    assert v["appointment_time"] == "09:30" and v["appointment_end_time"] == "10:00"
    assert v["appointment_timezone"] == f"Europe/London, {local.tzname()}"
    assert v["appointment_type"] == "consultation"
    assert v["appointment_location_label"] == "Location" and v["appointment_location"] == "Clinic, 1 High Street, London"

    # Retrying never queues a second email.
    mail.queue_appointment_email(db, appt, "confirmation", sender_id=appt.created_by_user_id, actor=None)
    db.commit()
    assert db.query(OutboundMessage).filter(OutboundMessage.customer_id == uuid.UUID(pid), OutboundMessage.template_id == tpl.id).count() == 1
    assert db.query(AppointmentNotification).filter(AppointmentNotification.appointment_id == appt.id, AppointmentNotification.kind == "confirmation").count() == 1

    # Online appointments include the video-call details.
    online = create_rule(client, team["doctor_h"], team["doctor_id"], weekdays=[2], appointment_type="online_consultation", location_type="online", location=None, video_url="https://meet.example.com/dr")
    tuesday = monday + timedelta(days=1)
    r = client.post("/scheduling/appointments", json={"customer_id": pid, "doctor_user_id": team["doctor_id"], "appointment_type": "online_consultation", "starts_at": iso(london(tuesday, 9))}, headers=team["admin_h"])
    assert r.status_code == 201, r.text
    assert online["video_url"] == "https://meet.example.com/dr"
    row = db.query(AppointmentNotification).filter(AppointmentNotification.appointment_id == uuid.UUID(r.json()["id"])).one()
    assert row.outbound_message.variables["appointment_location_label"] == "Video call"
    assert row.outbound_message.variables["appointment_location"] == "https://meet.example.com/dr"

    # A patient with no email is still booked; the skipped email is recorded.
    no_email = new_patient(client, team["coord_h"], email="", phone="+447700900222")
    r = client.post("/scheduling/appointments", json={"customer_id": no_email, "doctor_user_id": team["doctor_id"], "appointment_type": "consultation", "starts_at": iso(london(monday, 10, 30))}, headers=team["admin_h"])
    assert r.status_code == 201
    row = db.query(AppointmentNotification).filter(AppointmentNotification.appointment_id == uuid.UUID(r.json()["id"])).one()
    assert row.status == "skipped" and row.outbound_message_id is None


def test_invitation_email_uses_outbox_and_redacts_link(client, db, team):
    pid = new_patient(client, team["coord_h"], email="invitee@example.com")
    issued = invite(client, team["coord_h"], pid, team["doctor_id"], delivery="email")
    assert issued["booking_url"] is None and issued["invitation"]["email_status"] == "queued"
    inv = db.get(BookingInvitation, uuid.UUID(issued["invitation"]["id"]))
    msg = db.get(OutboundMessage, inv.outbound_message_id)
    assert msg.variables["booking_link"].startswith("http") and "#token=bk_" in msg.variables["booking_link"]
    assert msg.variables["_redact"] == ["booking_link"]
    listed = client.get("/outbound-messages", headers=team["admin_h"])
    assert "#token=bk_" not in listed.text
    # Only the hash of the token is stored.
    token = msg.variables["booking_link"].split("#token=")[1]
    assert inv.token_hash != token and len(inv.token_hash) == 64
    # A new link for the same doctor and type replaces the unused one.
    again = invite(client, team["coord_h"], pid, team["doctor_id"])
    db.expire_all()
    assert db.get(BookingInvitation, inv.id).revoked_at is not None
    assert again["invitation"]["state"] == "active"


# --- 12. event bookings and automations keep working ----------------------------------------------------------------


def test_event_bookings_unaffected_and_automation_ignores_doctor_appointments(client, db, team, admin_headers):
    day = next_weekday(2)
    ev = client.post("/events", json={"name": "London seminar", "location": "Hotel", "starts_on": str(day), "ends_on": str(day), "days": [{"day": str(day), "start_time": "09:00", "end_time": "12:00", "slot_minutes": 30}]}, headers=admin_headers)
    assert ev.status_code == 201, ev.text
    pid = new_patient(client, admin_headers)
    r = client.post(f"/events/{ev.json()['id']}/appointments", json={"customer_id": pid, "starts_at": f"{day}T09:00:00", "ends_at": f"{day}T09:30:00"}, headers=admin_headers)
    assert r.status_code == 201, r.text
    assert client.get(f"/events/{ev.json()['id']}/appointments", headers=admin_headers).json()[0]["customer_id"] == pid

    # A doctor appointment for the same patient doesn't show up in the event timetable.
    monday = next_weekday(1)
    d = client.post("/scheduling/appointments", json={"customer_id": pid, "doctor_user_id": team["doctor_id"], "appointment_type": "consultation", "starts_at": iso(london(monday, 9))}, headers=admin_headers)
    assert d.status_code == 201, d.text
    assert len(client.get(f"/events/{ev.json()['id']}/appointments", headers=admin_headers).json()) == 1

    # The event confirmation automation never picks up doctor appointments.
    auto = automations.get_automation(db, automations.CONFIRMATION)
    auto.is_enabled, auto.email_enabled = True, True
    auto.active_since = datetime.now(UTC) - timedelta(days=1)
    db.commit()
    upcoming = automations._upcoming_confirmed_appointments(db, datetime.now(UTC))
    assert uuid.UUID(d.json()["id"]) not in [a.id for a in upcoming]
    automations.process_confirmations(db, datetime.now(UTC))
    assert db.query(AutomationSend).filter(AutomationSend.appointment_id == uuid.UUID(d.json()["id"])).count() == 0
    auto.is_enabled = False
    db.commit()


def test_portal_link_rate_limited_and_rejects_bad_tokens(client):
    for _ in range(12):
        r = client.post("/portal/booking/session", json={"token": "bk_" + "x" * 43})
    assert r.status_code == 429
