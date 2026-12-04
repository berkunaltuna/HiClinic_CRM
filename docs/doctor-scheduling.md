# Doctor availability and patient booking

Doctors, their assistants and admins set when each doctor can be booked. Staff then send a
patient a private booking link from the patient's record, and the patient picks a free time
without creating an account.

## Where things are

| Who | Where |
| --- | --- |
| Doctor | Doctor interface → **Calendar** (`/doctor/calendar`) |
| Assistant | Assistant interface → **Calendar** (`/assistant/calendar`), for their assigned doctors only |
| Admin | CRM sidebar → **Doctor calendars** (`/doctor-calendars`), every doctor |
| Staff (admin, manager, coordinator, doctor, assistant) | Patient record → **Doctor appointments** card: send a booking link, book a time, move or cancel |
| Patient | The link they were sent (`/portal/book#token=…`) |

## Model

- **Availability rule** (`doctor_availability_rules`): selected weekdays between two dates,
  between two local times in an IANA timezone, for one appointment type, with an
  appointment length, buffer, minimum notice, and an in-person address or online video link.
  Rules of one doctor can't overlap, and they can't start in the past. Removing a rule archives it.
- **Time off** (`doctor_availability_exceptions`): an unavailable period, stored in UTC.
  The reason is for staff only.
- **Doctor appointment**: a row in the existing `appointments` table with `doctor_user_id` set
  and `event_id` empty. `starts_at`/`ends_at` are real UTC instants; `timezone` holds the
  IANA zone they're shown in. Event bookings (`event_id` set) keep working exactly as before,
  including their UK wall-clock storage and the confirmation automation, which ignores
  doctor appointments.
- **Booking invitation** (`booking_invitations`): one patient, doctor, appointment type and
  booking period. Only a SHA-256 of the token is stored. Links expire after
  `BOOKING_LINK_TTL_HOURS` (default 14 days), and never after the booking period ends.
  They can be revoked, and a new link for the same doctor and type replaces any unused one.

Slots aren't stored. They're worked out on request from the rules, minus time off, minus
active appointments (padded by the buffer), minus the minimum notice. So changing
availability can never move or delete a booking. If a change would leave a booked
appointment outside availability, the API refuses it (`409 booking_conflicts`) and lists the
affected bookings. Staff then cancel or move each one, or confirm it should stay booked as it is.

Daylight saving: local times skipped or repeated by a clock change never become slots, and
every slot lasts exactly its length in real time.

## Booking safety

- A per-doctor transaction advisory lock wraps every booking write, and the slot is
  checked again inside that lock.
- The PostgreSQL exclusion constraint `ex_appointments_doctor_no_overlap`
  (`btree_gist`) rejects overlapping active appointments for one doctor at the database level.
- The partial unique index `uq_appointments_invitation_active` allows only one live
  appointment per link. After a cancellation, the same link can book again.

## After a booking

- Status `booked`. The patient's pipeline stage moves forward to *Appointment booked* only if it
  is earlier in the journey. Later stages, *lost* and unknown stages aren't touched.
- A confirmation email is queued once through the outbox, with date, time, timezone, type and
  location or video link (template `doctor_appointment_confirmation`). Moves and cancellations
  queue `doctor_appointment_rescheduled` / `doctor_appointment_cancelled`. Patients with no
  usable email address, or who have opted out, are still booked, and the skipped email is recorded.
- Every availability change, booking, move and cancellation is in the audit log, with the
  staff member who did it or `actor_type: patient`. Cancelled appointments are kept, never deleted.
- If the patient has more than one open enquiry, staff must choose which one the booking is
  for (`409 deal_selection_required`).

## Patient privacy

The patient page only ever shows free start and end times for the link's own doctor, type
and period, plus their own booking. It never shows other patients, staff emails or time-off
reasons. The doctor's name appears only if an admin made the doctor's profile visible to patients.
Patients can move or cancel online until the rule's minimum notice before the appointment.

## Deploying

Migration `0027_doctor_scheduling` runs `CREATE EXTENSION IF NOT EXISTS btree_gist`. This is a
trusted extension in PostgreSQL 13+, so the database owner can create it. Settings
(all optional): `CLINIC_TIMEZONE` (default `Europe/London`), `BOOKING_LINK_TTL_HOURS` (336),
`BOOKING_PORTAL_SESSION_MINUTES` (30), `BOOKING_MAX_WINDOW_DAYS` (120).
