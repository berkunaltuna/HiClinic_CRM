"use client";

import { useEffect, useState } from "react";
import { apiFetch } from "@/lib/api";
import { errorDetail } from "@/lib/photoRequests";
import { useToast } from "@/components/Toast";
import {
  type Conflict,
  type ConflictDetail,
  type SlotOut,
  type StaffAppointmentOut,
  addDays,
  dateLabelIn,
  groupByDay,
  plainDateLabel,
  slotUnavailableFrom,
  timeIn,
  todayIn,
  typeLabel,
  zoneAbbrev,
} from "@/lib/scheduling";

/** Free slots for one doctor and type, grouped by day; clicking one calls onPick. */
export function SlotPicker({
  doctorId,
  appointmentType,
  timezone,
  excludeAppointmentId,
  onPick,
  busy = false,
  days = 21,
}: {
  doctorId: string;
  appointmentType: string;
  timezone: string;
  excludeAppointmentId?: string;
  onPick: (s: SlotOut) => void;
  busy?: boolean;
  days?: number;
}) {
  const [start, setStart] = useState(() => todayIn(timezone));
  const [slots, setSlots] = useState<SlotOut[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const end = addDays(start, days - 1);

  useEffect(() => {
    let live = true;
    setSlots(null);
    setError(null);
    const q = new URLSearchParams({ doctor_id: doctorId, appointment_type: appointmentType, start, end });
    if (excludeAppointmentId) q.set("exclude_appointment_id", excludeAppointmentId);
    apiFetch<SlotOut[]>(`/scheduling/slots?${q}`)
      .then((s) => live && setSlots(s))
      .catch((err) => live && setError(errorDetail(err, "Could not load free times")));
    return () => {
      live = false;
    };
  }, [doctorId, appointmentType, start, end, excludeAppointmentId]);

  return (
    <div style={{ display: "grid", gap: 8 }}>
      <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap", fontSize: 13 }}>
        <button type="button" className="btn" onClick={() => setStart(addDays(start, -days))} disabled={start <= todayIn(timezone)}>Earlier</button>
        <span className="muted">{plainDateLabel(start)} to {plainDateLabel(end)} · times in {timezone}</span>
        <button type="button" className="btn" onClick={() => setStart(addDays(start, days))}>Later</button>
      </div>
      {error ? (
        <div role="alert" style={{ color: "var(--danger)", fontSize: 13 }}>{error}</div>
      ) : slots === null ? (
        <div className="muted" aria-live="polite">Loading free times…</div>
      ) : !slots.length ? (
        <div className="muted">No free times in this period.</div>
      ) : (
        <div style={{ display: "grid", gap: 8, maxHeight: 320, overflowY: "auto" }}>
          {groupByDay(slots, timezone).map((g) => (
            <div key={g.day}>
              <div style={{ fontSize: 12, fontWeight: 800, marginBottom: 4 }}>{plainDateLabel(g.day, { weekday: "long", day: "numeric", month: "long" })}</div>
              <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
                {g.slots.map((s) => (
                  <button key={s.starts_at} type="button" className="btn" disabled={busy} onClick={() => onPick(s)} style={{ padding: "6px 10px", fontSize: 13 }}>
                    {timeIn(s.starts_at, timezone)}
                  </button>
                ))}
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

export function appointmentWhen(a: { starts_at: string; ends_at: string; timezone: string | null }, fallbackTz: string): string {
  const tz = a.timezone || fallbackTz;
  return `${dateLabelIn(a.starts_at, tz, { weekday: "short", day: "numeric", month: "short", year: "numeric" })}, ${timeIn(a.starts_at, tz)}–${timeIn(a.ends_at, tz)} ${zoneAbbrev(a.starts_at, tz)}`;
}

const EMAIL_KIND: Record<string, string> = { confirmation: "Confirmation", rescheduled: "New time", cancelled: "Cancellation" };

/** One doctor appointment with cancel / reschedule for staff. */
export function AppointmentRow({
  appt,
  fallbackTz,
  showPatient = true,
  showDoctor = false,
  onChanged,
}: {
  appt: StaffAppointmentOut;
  fallbackTz: string;
  showPatient?: boolean;
  showDoctor?: boolean;
  onChanged: () => void;
}) {
  const toast = useToast();
  const [mode, setMode] = useState<null | "cancel" | "move">(null);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const cancelled = appt.status === "cancelled";
  const past = new Date(appt.ends_at).getTime() < Date.now();

  async function cancel() {
    setBusy(true);
    setError(null);
    try {
      await apiFetch(`/scheduling/appointments/${appt.id}/cancel`, { method: "POST", body: JSON.stringify({ reason: reason.trim() || null }) });
      toast.push("Appointment cancelled. The time is free again.");
      setMode(null);
      onChanged();
    } catch (err) {
      setError(errorDetail(err, "Could not cancel the appointment"));
    } finally {
      setBusy(false);
    }
  }

  async function move(s: SlotOut) {
    setBusy(true);
    setError(null);
    try {
      await apiFetch(`/scheduling/appointments/${appt.id}/reschedule`, { method: "POST", body: JSON.stringify({ starts_at: s.starts_at }) });
      toast.push("Appointment moved");
      setMode(null);
      onChanged();
    } catch (err) {
      const gone = slotUnavailableFrom(err);
      setError(gone ? gone.message : errorDetail(err, "Could not move the appointment"));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div style={{ border: "1px solid var(--border)", borderRadius: 10, padding: 8, display: "grid", gap: 6, opacity: cancelled ? 0.7 : 1, background: "var(--surface)" }}>
      <div style={{ display: "flex", justifyContent: "space-between", gap: 8, flexWrap: "wrap", alignItems: "flex-start" }}>
        <div style={{ minWidth: 0 }}>
          <div style={{ fontWeight: 800, fontSize: 13 }}>
            {appointmentWhen(appt, fallbackTz)}
          </div>
          <div style={{ fontSize: 13 }}>
            {showPatient && <b>{appt.patient_name || "Patient"}</b>}
            {showPatient && " · "}
            {typeLabel(appt.appointment_type)}
            {showDoctor && appt.doctor_name ? ` · ${appt.doctor_name}` : ""}
            {" · "}
            {appt.location_type === "online" ? "Online" : "In person"}
          </div>
          {appt.deal_label && <div className="muted" style={{ fontSize: 12 }}>Enquiry: {appt.deal_label}</div>}
          {appt.notes && <div className="muted" style={{ fontSize: 12 }}>{appt.notes}</div>}
          <div className="muted" style={{ fontSize: 11 }}>
            {appt.source === "patient_link" ? "Booked by the patient" : `Booked by ${appt.created_by_email || "staff"}`}
            {appt.emails.map((e) => ` · ${EMAIL_KIND[e.kind] || e.kind} email ${e.status}${e.reason ? ` (${e.reason})` : ""}`).join("")}
          </div>
          {cancelled && (
            <div className="muted" style={{ fontSize: 12 }}>
              Cancelled by {appt.cancelled_by_actor === "patient" ? "the patient" : "staff"}
              {appt.cancel_reason ? `: ${appt.cancel_reason}` : ""}
            </div>
          )}
        </div>
        <span className="badge" style={cancelled ? { color: "var(--muted)" } : undefined}>{cancelled ? "Cancelled" : past ? "Past" : "Booked"}</span>
      </div>
      {!cancelled && !past && mode === null && (
        <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
          <button className="btn" style={{ padding: "4px 10px", fontSize: 12 }} onClick={() => setMode("move")}>Move</button>
          <button className="btn" style={{ padding: "4px 10px", fontSize: 12 }} onClick={() => setMode("cancel")}>Cancel appointment</button>
        </div>
      )}
      {mode === "cancel" && (
        <div style={{ display: "grid", gap: 6 }}>
          <label htmlFor={`cancel-${appt.id}`} style={{ fontSize: 12, fontWeight: 700 }}>Reason (optional, kept in the history)</label>
          <input id={`cancel-${appt.id}`} className="formField" value={reason} onChange={(e) => setReason(e.target.value)} maxLength={300} />
          <div style={{ display: "flex", gap: 6 }}>
            <button className="btn btnPrimary" disabled={busy} onClick={cancel}>{busy ? "Cancelling…" : "Cancel appointment"}</button>
            <button className="btn" disabled={busy} onClick={() => setMode(null)}>Keep it</button>
          </div>
          <div className="muted" style={{ fontSize: 12 }}>The patient is emailed if they have an email address.</div>
        </div>
      )}
      {mode === "move" && (
        <div style={{ display: "grid", gap: 6 }}>
          <div style={{ fontSize: 12, fontWeight: 700 }}>Choose the new time</div>
          <SlotPicker doctorId={appt.doctor_user_id} appointmentType={appt.appointment_type} timezone={appt.timezone || fallbackTz} excludeAppointmentId={appt.id} onPick={move} busy={busy} />
          <button className="btn" style={{ justifySelf: "start" }} disabled={busy} onClick={() => setMode(null)}>Don't move</button>
        </div>
      )}
      {error && <div role="alert" style={{ color: "var(--danger)", fontSize: 13 }}>{error}</div>}
    </div>
  );
}

/** Bookings an availability change would affect. Staff cancel/move them or keep them. */
export function ConflictPanel({
  detail,
  fallbackTz,
  onRetry,
  onClose,
}: {
  detail: ConflictDetail;
  fallbackTz: string;
  onRetry: (keepIds: string[]) => Promise<void>;
  onClose: () => void;
}) {
  const toast = useToast();
  const [keep, setKeep] = useState<Set<string>>(new Set());
  const [cancelled, setCancelled] = useState<Set<string>>(new Set());
  const [busy, setBusy] = useState(false);
  const remaining = detail.conflicts.filter((c) => !cancelled.has(c.appointment_id));
  const allResolved = remaining.every((c) => keep.has(c.appointment_id));

  async function cancelOne(c: Conflict) {
    setBusy(true);
    try {
      await apiFetch(`/scheduling/appointments/${c.appointment_id}/cancel`, { method: "POST", body: JSON.stringify({ reason: "Doctor's availability changed" }) });
      setCancelled(new Set(cancelled).add(c.appointment_id));
      toast.push("Appointment cancelled");
    } catch (err) {
      toast.push(errorDetail(err, "Could not cancel"), "error");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div role="alertdialog" aria-labelledby="conflict-h" style={{ border: "2px solid var(--warning)", borderRadius: 12, padding: 12, display: "grid", gap: 8, background: "rgba(245,158,11,0.06)" }}>
      <div id="conflict-h" style={{ fontWeight: 900 }}>Booked appointments are affected</div>
      <div style={{ fontSize: 13 }}>{detail.message} Nothing has been changed yet.</div>
      {detail.conflicts.map((c) => {
        const done = cancelled.has(c.appointment_id);
        return (
          <div key={c.appointment_id} style={{ display: "flex", justifyContent: "space-between", gap: 8, flexWrap: "wrap", alignItems: "center", fontSize: 13, borderTop: "1px solid var(--border)", paddingTop: 6 }}>
            <span>
              <b>{c.patient_name || "Patient"}</b> · {typeLabel(c.appointment_type)} · {appointmentWhen(c, fallbackTz)}
            </span>
            {done ? (
              <span className="badge">Cancelled</span>
            ) : (
              <span style={{ display: "flex", gap: 8, alignItems: "center" }}>
                <label style={{ display: "flex", gap: 4, alignItems: "center" }}>
                  <input
                    type="checkbox"
                    checked={keep.has(c.appointment_id)}
                    onChange={(e) => {
                      const next = new Set(keep);
                      if (e.target.checked) next.add(c.appointment_id);
                      else next.delete(c.appointment_id);
                      setKeep(next);
                    }}
                  />
                  Keep booked as it is
                </label>
                <button className="btn" style={{ padding: "4px 10px", fontSize: 12 }} disabled={busy} onClick={() => cancelOne(c)}>Cancel it</button>
              </span>
            )}
          </div>
        );
      })}
      <div className="muted" style={{ fontSize: 12 }}>To move a booking instead, close this, use Move on the appointment, then save again.</div>
      <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
        <button
          className="btn btnPrimary"
          disabled={busy || !allResolved}
          onClick={async () => {
            setBusy(true);
            try {
              await onRetry(remaining.map((c) => c.appointment_id));
            } finally {
              setBusy(false);
            }
          }}
        >
          Save change
        </button>
        <button className="btn" disabled={busy} onClick={onClose}>Close</button>
      </div>
      {!allResolved && <div className="muted" style={{ fontSize: 12 }}>Cancel or tick "keep" for every booking to continue.</div>}
    </div>
  );
}
