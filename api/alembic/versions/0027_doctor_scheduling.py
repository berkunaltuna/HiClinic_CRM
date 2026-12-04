"""Doctor scheduling: availability rules and exceptions, booking invitations, doctor
appointments on the existing appointments table, appointment notification emails

Revision ID: 0027_doctor_scheduling
Revises: 0026_photo_request_edits
Create Date: 2026-11-30

Existing event bookings are untouched: appointments.event_id only becomes nullable, and every
new column is nullable. A CHECK requires each appointment to belong to an event or a doctor.
"""

from __future__ import annotations

import uuid

from alembic import op
import sqlalchemy as sa


revision = "0027_doctor_scheduling"
down_revision = "0026_photo_request_edits"
branch_labels = None
depends_on = None

# Mirrors app/services/scheduling_email.py (used there when a row is missing).
TEMPLATES = {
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


def _user_fk(name: str) -> sa.Column:
    return sa.Column(name, sa.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)


def _created_at() -> sa.Column:
    return sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False)


def upgrade() -> None:
    # btree_gist is a trusted extension (PostgreSQL 13+), so the database owner may create it.
    op.execute("CREATE EXTENSION IF NOT EXISTS btree_gist")

    op.create_table(
        "doctor_availability_rules",
        sa.Column("id", sa.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("doctor_user_id", sa.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("appointment_type", sa.String(80), nullable=False, server_default="consultation"),
        sa.Column("starts_on", sa.Date(), nullable=False),
        sa.Column("ends_on", sa.Date(), nullable=False),
        sa.Column("weekdays", sa.JSON(), nullable=False),
        sa.Column("start_time", sa.Time(), nullable=False),
        sa.Column("end_time", sa.Time(), nullable=False),
        sa.Column("timezone", sa.String(64), nullable=False),
        sa.Column("slot_minutes", sa.Integer(), nullable=False, server_default="30"),
        sa.Column("buffer_minutes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("min_notice_minutes", sa.Integer(), nullable=False, server_default="1440"),
        sa.Column("location_type", sa.String(20), nullable=False, server_default="in_person"),
        sa.Column("location", sa.String(300)),
        sa.Column("video_url", sa.String(500)),
        sa.Column("archived_at", sa.DateTime(timezone=True)),
        _user_fk("archived_by_user_id"),
        _user_fk("created_by_user_id"),
        _user_fk("updated_by_user_id"),
        _created_at(),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("ends_on >= starts_on", name="ck_availability_rules_dates"),
        sa.CheckConstraint("end_time > start_time", name="ck_availability_rules_times"),
        sa.CheckConstraint("slot_minutes BETWEEN 5 AND 480", name="ck_availability_rules_slot"),
        sa.CheckConstraint("buffer_minutes BETWEEN 0 AND 240", name="ck_availability_rules_buffer"),
        sa.CheckConstraint("min_notice_minutes >= 0", name="ck_availability_rules_notice"),
        sa.CheckConstraint("location_type IN ('in_person','online')", name="ck_availability_rules_location_type"),
    )
    op.create_index("ix_availability_rules_doctor", "doctor_availability_rules", ["doctor_user_id", "archived_at", "ends_on"])

    op.create_table(
        "doctor_availability_exceptions",
        sa.Column("id", sa.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("doctor_user_id", sa.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("timezone", sa.String(64), nullable=False),
        sa.Column("reason", sa.String(200)),
        sa.Column("removed_at", sa.DateTime(timezone=True)),
        _user_fk("removed_by_user_id"),
        _user_fk("created_by_user_id"),
        _created_at(),
        sa.CheckConstraint("ends_at > starts_at", name="ck_availability_exceptions_range"),
    )
    op.create_index("ix_availability_exceptions_doctor", "doctor_availability_exceptions", ["doctor_user_id", "removed_at", "ends_at"])

    op.create_table(
        "booking_invitations",
        sa.Column("id", sa.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("customer_id", sa.UUID(as_uuid=True), sa.ForeignKey("customers.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("deal_id", sa.UUID(as_uuid=True), sa.ForeignKey("deals.id", ondelete="SET NULL"), nullable=True),
        sa.Column("doctor_user_id", sa.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("appointment_type", sa.String(80), nullable=False),
        sa.Column("window_starts_on", sa.Date(), nullable=False),
        sa.Column("window_ends_on", sa.Date(), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("delivery", sa.String(20), nullable=False, server_default="copy"),
        sa.Column("outbound_message_id", sa.UUID(as_uuid=True), sa.ForeignKey("outbound_messages.id", ondelete="SET NULL"), nullable=True),
        sa.Column("use_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_used_at", sa.DateTime(timezone=True)),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        _user_fk("revoked_by_user_id"),
        sa.Column("revoke_reason", sa.String(200)),
        _user_fk("created_by_user_id"),
        _created_at(),
        sa.CheckConstraint("window_ends_on >= window_starts_on", name="ck_booking_invitations_window"),
    )
    op.create_index("ix_booking_invitations_customer", "booking_invitations", ["customer_id", "created_at"])

    # --- appointments: doctor appointments share the existing table -------------------
    op.alter_column("appointments", "event_id", existing_type=sa.UUID(as_uuid=True), nullable=True)
    op.add_column("appointments", sa.Column("doctor_user_id", sa.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=True))
    op.add_column("appointments", sa.Column("timezone", sa.String(64)))
    op.add_column("appointments", sa.Column("location_type", sa.String(20)))
    op.add_column("appointments", sa.Column("location", sa.String(300)))
    op.add_column("appointments", sa.Column("video_url", sa.String(500)))
    op.add_column("appointments", sa.Column("source", sa.String(30)))
    op.add_column(
        "appointments",
        sa.Column("availability_rule_id", sa.UUID(as_uuid=True), sa.ForeignKey("doctor_availability_rules.id", ondelete="SET NULL"), nullable=True),
    )
    op.add_column(
        "appointments",
        sa.Column("booking_invitation_id", sa.UUID(as_uuid=True), sa.ForeignKey("booking_invitations.id", ondelete="SET NULL"), nullable=True),
    )
    op.add_column("appointments", _user_fk("created_by_user_id"))
    op.add_column("appointments", sa.Column("cancelled_at", sa.DateTime(timezone=True)))
    op.add_column("appointments", _user_fk("cancelled_by_user_id"))
    op.add_column("appointments", sa.Column("cancelled_by_actor", sa.String(20)))
    op.add_column("appointments", sa.Column("cancel_reason", sa.String(300)))
    op.create_index("ix_appointments_doctor_starts", "appointments", ["doctor_user_id", "starts_at"])
    op.create_check_constraint("ck_appointments_event_or_doctor", "appointments", "event_id IS NOT NULL OR doctor_user_id IS NOT NULL")
    op.execute(
        "ALTER TABLE appointments ADD CONSTRAINT ex_appointments_doctor_no_overlap "
        "EXCLUDE USING gist (doctor_user_id WITH =, tstzrange(starts_at, ends_at, '[)') WITH &&) "
        "WHERE (doctor_user_id IS NOT NULL AND status <> 'cancelled')"
    )
    op.create_index(
        "uq_appointments_invitation_active",
        "appointments",
        ["booking_invitation_id"],
        unique=True,
        postgresql_where=sa.text("booking_invitation_id IS NOT NULL AND status <> 'cancelled'"),
    )

    op.create_table(
        "appointment_notifications",
        sa.Column("id", sa.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("appointment_id", sa.UUID(as_uuid=True), sa.ForeignKey("appointments.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("dedupe_key", sa.String(200), nullable=False, unique=True),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("reason", sa.String(300)),
        sa.Column("outbound_message_id", sa.UUID(as_uuid=True), sa.ForeignKey("outbound_messages.id", ondelete="SET NULL"), nullable=True),
        sa.Column("to_email", sa.String(320)),
        _created_at(),
    )
    op.create_index("ix_appointment_notifications_appointment", "appointment_notifications", ["appointment_id", "created_at"])

    # Patient email templates (editable on the Templates page; created only if missing).
    conn = op.get_bind()
    for name, (subject, body) in TEMPLATES.items():
        exists = conn.execute(
            sa.text("SELECT 1 FROM templates WHERE channel = 'email' AND name = :n AND language = 'und'"), {"n": name}
        ).first()
        if exists is None:
            conn.execute(
                sa.text(
                    "INSERT INTO templates (id, channel, name, subject, body, category, language) "
                    "VALUES (:id, 'email', :n, :s, :b, 'transactional', 'und')"
                ),
                {"id": uuid.uuid4(), "n": name, "s": subject, "b": body},
            )


def downgrade() -> None:
    # Refuses (NOT NULL violation) if doctor appointments exist, rather than deleting them.
    op.drop_index("ix_appointment_notifications_appointment", table_name="appointment_notifications")
    op.drop_table("appointment_notifications")
    op.drop_index("uq_appointments_invitation_active", table_name="appointments")
    op.execute("ALTER TABLE appointments DROP CONSTRAINT ex_appointments_doctor_no_overlap")
    op.drop_constraint("ck_appointments_event_or_doctor", "appointments", type_="check")
    op.drop_index("ix_appointments_doctor_starts", table_name="appointments")
    for col in (
        "cancel_reason",
        "cancelled_by_actor",
        "cancelled_by_user_id",
        "cancelled_at",
        "created_by_user_id",
        "booking_invitation_id",
        "availability_rule_id",
        "source",
        "video_url",
        "location",
        "location_type",
        "timezone",
        "doctor_user_id",
    ):
        op.drop_column("appointments", col)
    op.alter_column("appointments", "event_id", existing_type=sa.UUID(as_uuid=True), nullable=False)
    op.drop_index("ix_booking_invitations_customer", table_name="booking_invitations")
    op.drop_table("booking_invitations")
    op.drop_index("ix_availability_exceptions_doctor", table_name="doctor_availability_exceptions")
    op.drop_table("doctor_availability_exceptions")
    op.drop_index("ix_availability_rules_doctor", table_name="doctor_availability_rules")
    op.drop_table("doctor_availability_rules")
    # Templates and the btree_gist extension are left in place (harmless, may be in use).
