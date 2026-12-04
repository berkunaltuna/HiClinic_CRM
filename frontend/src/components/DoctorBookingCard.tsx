"use client";

import { useEffect, useState } from "react";
import { apiFetch } from "@/lib/api";
import { fmtDateTime } from "@/lib/dates";
import { useToast } from "@/components/Toast";
import { buildWhatsAppLink } from "@/lib/whatsapp";
import { type DealSelection, dealSelectionFrom, errorDetail } from "@/lib/photoRequests";
import { AppointmentRow, SlotPicker, appointmentWhen } from "@/components/SchedulingParts";
import {
  type InvitationOptionsOut,
  type InvitationOut,
  type IssuedInvitationOut,
  type SlotOut,
  type StaffAppointmentOut,
  addDays,
  plainDateLabel,
  slotUnavailableFrom,
  todayIn,
  typeLabel,
} from "@/lib/scheduling";

const STATE_LABEL: Record<InvitationOut["state"], string> = { active: "Waiting for patient", booked: "Booked", expired: "Expired", revoked: "Revoked" };

/** Patient record: doctor appointments, private booking links, and sending a new link. */
export function DoctorBookingCard({ customerId }: { customerId: string }) {
  const toast = useToast();
  const [appts, setAppts] = useState<StaffAppointmentOut[] | null>(null);
  const [links, setLinks] = useState<InvitationOut[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [mode, setMode] = useState<null | "invite" | "book">(null);
  const [issued, setIssued] = useState<IssuedInvitationOut | null>(null);

  async function load() {
    try {
      const [a, l] = await Promise.all([
        apiFetch<StaffAppointmentOut[]>(`/customers/${customerId}/doctor-appointments`),
        apiFetch<InvitationOut[]>(`/customers/${customerId}/booking-invitations`),
      ]);
      setAppts(a);
      setLinks(l);
      setError(null);
    } catch (err: any) {
      setError(err?.status === 403 ? "Your role cannot book doctor appointments." : errorDetail(err, "Could not load doctor appointments."));
      setAppts([]);
    }
  }

  useEffect(() => { void load(); }, [customerId]); // eslint-disable-line react-hooks/exhaustive-deps

  async function revoke(id: string) {
    try {
      await apiFetch(`/booking-invitations/${id}/revoke`, { method: "POST", body: JSON.stringify({}) });
      toast.push("Link revoked. It no longer works.");
      await load();
    } catch (err) {
      toast.push(errorDetail(err, "Could not revoke the link"), "error");
    }
  }

  return (
    <section className="card" aria-labelledby="doctor-booking-h">
      <div className="cardHeader" style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
        <div id="doctor-booking-h" style={{ fontWeight: 900 }}>Doctor appointments</div>
        {!error && mode === null && (
          <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
            <button className="btn btnPrimary" onClick={() => { setMode("invite"); setIssued(null); }}>Send booking link</button>
            <button className="btn" onClick={() => { setMode("book"); setIssued(null); }}>Book a time</button>
          </div>
        )}
      </div>
      <div className="cardBody" style={{ display: "grid", gap: 10 }}>
        {issued && <IssuedBookingLink issued={issued} />}
        {mode && (
          <BookingForm
            customerId={customerId}
            mode={mode}
            onCancel={() => setMode(null)}
            onDone={(out) => {
              setMode(null);
              if (out) {
                setIssued(out.booking_url ? out : null);
                toast.push(out.booking_url ? "Booking link created. Send or copy it now." : "Booking link emailed to the patient");
              } else {
                toast.push("Appointment booked");
              }
              void load();
            }}
          />
        )}
        {error ? (
          <div className="muted" role="alert">{error}</div>
        ) : appts === null ? (
          <div className="muted" aria-live="polite">Loading…</div>
        ) : (
          <>
            {!appts.length && <div className="muted">No doctor appointments yet.</div>}
            {appts.map((a) => <AppointmentRow key={a.id} appt={a} fallbackTz={a.timezone || "Europe/London"} showPatient={false} showDoctor onChanged={() => void load()} />)}
            {links.length > 0 && (
              <div style={{ display: "grid", gap: 6 }}>
                <div style={{ fontSize: 12, fontWeight: 800 }}>Booking links</div>
                {links.map((l) => (
                  <div key={l.id} style={{ display: "flex", justifyContent: "space-between", gap: 8, flexWrap: "wrap", alignItems: "center", fontSize: 13 }}>
                    <span style={{ minWidth: 0 }}>
                      <span className="badge">{STATE_LABEL[l.state]}</span>{" "}
                      {typeLabel(l.appointment_type)} with {l.doctor_name || "doctor"} · {plainDateLabel(l.window_starts_on)} to {plainDateLabel(l.window_ends_on)}
                      <span className="muted">
                        {" "}· {l.delivery === "email" ? `emailed${l.email_status ? ` (${l.email_status})` : ""}` : l.delivery === "whatsapp" ? "for WhatsApp" : "copied"}
                        {" "}· expires {fmtDateTime(l.expires_at)} · opened {l.use_count}×{l.revoke_reason ? ` · ${l.revoke_reason}` : ""}
                        {l.appointment && l.appointment.status !== "cancelled" ? ` · ${appointmentWhen(l.appointment, "Europe/London")}` : ""}
                      </span>
                    </span>
                    {(l.state === "active" || l.state === "booked") && (
                      <button className="btn" style={{ padding: "4px 10px", fontSize: 12 }} onClick={() => void revoke(l.id)} aria-label={`Revoke booking link created ${fmtDateTime(l.created_at)}`}>Revoke</button>
                    )}
                  </div>
                ))}
              </div>
            )}
          </>
        )}
      </div>
    </section>
  );
}

function BookingForm({
  customerId,
  mode,
  onCancel,
  onDone,
}: {
  customerId: string;
  mode: "invite" | "book";
  onCancel: () => void;
  onDone: (out: IssuedInvitationOut | null) => void;
}) {
  const [options, setOptions] = useState<InvitationOptionsOut | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [doctorId, setDoctorId] = useState("");
  const [type, setType] = useState("");
  const [from, setFrom] = useState("");
  const [until, setUntil] = useState("");
  const [dealId, setDealId] = useState("");
  const [delivery, setDelivery] = useState<"email" | "whatsapp" | "copy" | null>(null);
  const [selection, setSelection] = useState<DealSelection | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    apiFetch<InvitationOptionsOut>(`/customers/${customerId}/booking-invitations/options`)
      .then((o) => {
        setOptions(o);
        const preferred = o.doctors.find((d) => d.id === o.assigned_doctor_id) || o.doctors.find((d) => d.appointment_types.length) || o.doctors[0];
        setDoctorId(preferred?.id || "");
        setType(preferred?.appointment_types[0] || "");
        const today = todayIn(o.default_timezone);
        setFrom(addDays(today, 1));
        setUntil(addDays(today, 21));
        const open = o.deals.filter((d) => d.open);
        if (open.length === 1) setDealId(open[0].id);
      })
      .catch((err) => setLoadError(errorDetail(err, "Could not load booking options")));
  }, [customerId]);

  if (loadError) return <div role="alert" className="muted">{loadError}</div>;
  if (!options) return <div className="muted" aria-live="polite">Loading…</div>;
  if (!options.doctors.length) return <div className="muted">No doctors are available to you. <button className="btn" onClick={onCancel}>Close</button></div>;

  const doctor = options.doctors.find((d) => d.id === doctorId);
  const types = doctor?.appointment_types || [];
  const method = delivery ?? (options.has_email ? "email" : options.whatsapp_phone ? "whatsapp" : "copy");
  const dealChoices = selection ? selection.deals : options.deals;
  const needsDeal = !!selection && !dealId;

  async function invite() {
    setSaving(true);
    setError(null);
    try {
      const out = await apiFetch<IssuedInvitationOut>(`/customers/${customerId}/booking-invitations`, {
        method: "POST",
        body: JSON.stringify({ doctor_user_id: doctorId, appointment_type: type, window_starts_on: from, window_ends_on: until, deal_id: dealId || null, delivery: method }),
      });
      onDone(out);
    } catch (err) {
      const sel = dealSelectionFrom(err);
      if (sel) {
        setSelection(sel);
        setError(sel.message);
      } else setError(errorDetail(err, "Could not create the booking link"));
    } finally {
      setSaving(false);
    }
  }

  async function book(s: SlotOut) {
    setSaving(true);
    setError(null);
    try {
      await apiFetch(`/scheduling/appointments`, {
        method: "POST",
        body: JSON.stringify({ customer_id: customerId, doctor_user_id: doctorId, appointment_type: type, starts_at: s.starts_at, deal_id: dealId || null }),
      });
      onDone(null);
    } catch (err) {
      const sel = dealSelectionFrom(err);
      const gone = slotUnavailableFrom(err);
      if (sel) {
        setSelection(sel);
        setError(sel.message);
      } else setError(gone ? gone.message : errorDetail(err, "Could not book"));
    } finally {
      setSaving(false);
    }
  }

  return (
    <div style={{ display: "grid", gap: 8, padding: 10, border: "1px solid var(--border)", borderRadius: 12 }}>
      <div style={{ fontWeight: 800, fontSize: 13 }}>{mode === "invite" ? "Send a private booking link" : "Book a time for the patient"}</div>
      <div className="calForm">
        <label>
          Doctor
          <select className="formField" value={doctorId} onChange={(e) => { setDoctorId(e.target.value); setType(options.doctors.find((d) => d.id === e.target.value)?.appointment_types[0] || ""); }}>
            {options.doctors.map((d) => <option key={d.id} value={d.id}>{d.display_name || d.email}{d.id === options.assigned_doctor_id ? " (assigned)" : ""}</option>)}
          </select>
        </label>
        <label>
          Appointment type
          <select className="formField" value={type} onChange={(e) => setType(e.target.value)} disabled={!types.length}>
            {!types.length && <option value="">No availability set</option>}
            {types.map((t) => <option key={t} value={t}>{typeLabel(t)}</option>)}
          </select>
        </label>
        {mode === "invite" && (
          <>
            <label>Patient can book from<input className="formField" type="date" value={from} min={todayIn(options.default_timezone)} onChange={(e) => { setFrom(e.target.value); if (until < e.target.value) setUntil(e.target.value); }} /></label>
            <label>Until<input className="formField" type="date" value={until} min={from} onChange={(e) => setUntil(e.target.value)} /></label>
          </>
        )}
        <label>
          Treatment enquiry {selection ? "(required)" : "(optional)"}
          <select className="formField" value={dealId} onChange={(e) => setDealId(e.target.value)} required={!!selection} aria-invalid={needsDeal}>
            <option value="">{selection ? "Choose the enquiry…" : "None"}</option>
            {dealChoices.map((d) => <option key={d.id} value={d.id}>{d.label}</option>)}
          </select>
        </label>
      </div>
      {!types.length && <div className="muted" style={{ fontSize: 12 }}>This doctor has no upcoming availability. Add it on the doctor's calendar first.</div>}
      {mode === "invite" ? (
        <fieldset style={{ border: "none", padding: 0, margin: 0, display: "grid", gap: 6 }}>
          <legend style={{ fontSize: 12, fontWeight: 700, marginBottom: 4 }}>How should the patient get the link?</legend>
          {(
            [
              { value: "email", label: "Email it now", hint: options.has_email ? "Sent through the CRM outbox." : "No usable email address (or the patient opted out).", disabled: !options.has_email },
              { value: "whatsapp", label: "Send by WhatsApp", hint: options.whatsapp_phone ? "Opens WhatsApp with a ready-made message." : "No phone number you can use.", disabled: !options.whatsapp_phone },
              { value: "copy", label: "Copy the link", hint: "Paste it into a message yourself.", disabled: false },
            ] as const
          ).map((o) => (
            <label key={o.value} style={{ display: "flex", gap: 8, alignItems: "flex-start", fontSize: 13, opacity: o.disabled ? 0.55 : 1 }}>
              <input type="radio" name={`book-delivery-${customerId}`} checked={method === o.value} disabled={o.disabled} onChange={() => setDelivery(o.value)} />
              <span>{o.label}<span className="muted" style={{ display: "block", fontSize: 12 }}>{o.hint}</span></span>
            </label>
          ))}
          <div className="muted" style={{ fontSize: 12 }}>The link only shows this doctor's free times for this type and period. It expires, can be revoked, and can't book twice.</div>
        </fieldset>
      ) : (
        doctorId && type && !needsDeal && <SlotPicker doctorId={doctorId} appointmentType={type} timezone={options.default_timezone} onPick={book} busy={saving} />
      )}
      {error && <div role="alert" style={{ color: "var(--danger)", fontSize: 13 }}>{error}</div>}
      <div style={{ display: "flex", gap: 8 }}>
        {mode === "invite" && (
          <button className="btn btnPrimary" disabled={saving || !type || !from || !until || needsDeal} onClick={invite}>
            {saving ? "Working…" : method === "email" ? "Create and email link" : method === "whatsapp" ? "Create link for WhatsApp" : "Create and get link"}
          </button>
        )}
        <button className="btn" onClick={onCancel} disabled={saving}>Cancel</button>
      </div>
    </div>
  );
}

function IssuedBookingLink({ issued }: { issued: IssuedInvitationOut }) {
  const toast = useToast();
  const url = issued.booking_url || "";
  const message = `Hi ${issued.patient_first_name}, please choose a time for your ${typeLabel(issued.invitation.appointment_type).toLowerCase()} using your personal booking link: ${url} (expires ${fmtDateTime(issued.invitation.expires_at)}). Please don't forward it.`;
  const wa = issued.whatsapp_phone ? buildWhatsAppLink({ name: issued.patient_first_name, phone: issued.whatsapp_phone }, message) : null;

  function shared(channel: "whatsapp" | "copy") {
    void apiFetch(`/booking-invitations/${issued.invitation.id}/shared`, { method: "POST", body: JSON.stringify({ channel }) }).catch(() => undefined);
  }

  async function copy() {
    try {
      await navigator.clipboard.writeText(url);
      toast.push("Link copied");
      shared("copy");
    } catch {
      toast.push("Copy failed — select the link and copy it manually", "error");
    }
  }

  return (
    <div style={{ display: "grid", gap: 8, padding: 10, border: "1px solid var(--border)", borderRadius: 12, background: "rgba(30,103,150,0.05)" }}>
      <label htmlFor={`booking-link-${issued.invitation.id}`} style={{ fontSize: 12, fontWeight: 800 }}>Booking link (shown once — send or copy it now)</label>
      <input id={`booking-link-${issued.invitation.id}`} className="formField" readOnly value={url} onFocus={(e) => e.currentTarget.select()} />
      {issued.available_slot_count === 0 && <div role="status" style={{ color: "var(--warning)", fontSize: 13 }}>There are no free times in this period right now. The patient will see an empty calendar until availability is added.</div>}
      <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
        {wa && (
          <a className="btn btnPrimary" href={wa} target="_blank" rel="noopener noreferrer" onClick={() => shared("whatsapp")} style={{ background: "#25D366", borderColor: "#25D366" }}>
            Open WhatsApp with message
          </a>
        )}
        <button className="btn" type="button" onClick={copy}>Copy link</button>
      </div>
    </div>
  );
}
