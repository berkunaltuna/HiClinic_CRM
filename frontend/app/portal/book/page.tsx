"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError } from "@/lib/api";
import {
  type PortalBooking,
  type PortalSlots,
  type SlotOut,
  bookingFetch,
  dateLabelIn,
  detailCode,
  groupByDay,
  plainDateLabel,
  slotUnavailableFrom,
  timeIn,
  typeLabel,
  zoneAbbrev,
} from "@/lib/scheduling";

const SESSION_KEY = "hiclinic_booking_session";

type Phase =
  | { kind: "loading" }
  | { kind: "no_link" }
  | { kind: "expired" }
  | { kind: "rate_limited" }
  | { kind: "error"; message: string }
  | { kind: "ready" };

function readSession(): string | null {
  try {
    return window.sessionStorage.getItem(SESSION_KEY);
  } catch {
    return null;
  }
}

function writeSession(token: string | null) {
  try {
    if (token) window.sessionStorage.setItem(SESSION_KEY, token);
    else window.sessionStorage.removeItem(SESSION_KEY);
  } catch {
    // storage unavailable: the session lives in memory only
  }
}

function deviceZone(): string | null {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || null;
  } catch {
    return null;
  }
}

export default function PatientBookingPage() {
  const [phase, setPhase] = useState<Phase>({ kind: "loading" });
  const [session, setSession] = useState<string | null>(null);
  const [info, setInfo] = useState<PortalBooking | null>(null);
  const [slots, setSlots] = useState<PortalSlots | null>(null);
  const [picked, setPicked] = useState<SlotOut | null>(null);
  const [changing, setChanging] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [notice, setNotice] = useState<{ text: string; kind: "info" | "error" | "success" } | null>(null);
  const [email, setEmail] = useState("");
  const [phone, setPhone] = useState("");
  const [confirmed, setConfirmed] = useState(false);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const started = useRef(false);
  const exchanged = useRef(new Set<string>());

  const handleAuthError = useCallback((err: unknown) => {
    const status = err instanceof ApiError ? err.status : 0;
    if (status === 401) {
      writeSession(null);
      setSession(null);
      setPhase({ kind: "expired" });
      return true;
    }
    if (status === 429) {
      setPhase({ kind: "rate_limited" });
      return true;
    }
    return false;
  }, []);

  const load = useCallback(
    async (token: string) => {
      try {
        const [i, s] = await Promise.all([bookingFetch<PortalBooking>("", token), bookingFetch<PortalSlots>("/slots", token)]);
        setInfo(i);
        setSlots(s);
        setPhase({ kind: "ready" });
      } catch (err) {
        if (!handleAuthError(err)) setPhase({ kind: "error", message: (err as Error).message || "Something went wrong." });
      }
    },
    [handleAuthError],
  );

  // The link token arrives in the URL fragment (never sent to servers), is exchanged once for
  // a short session, then removed from the address bar and history.
  useEffect(() => {
    const exchange = async (linkToken: string) => {
      setPhase({ kind: "loading" });
      try {
        const out = await bookingFetch<{ session_token: string }>("/session", null, { method: "POST", body: JSON.stringify({ token: linkToken }) });
        writeSession(out.session_token);
        setSession(out.session_token);
        await load(out.session_token);
      } catch (err) {
        if (!handleAuthError(err)) setPhase({ kind: "error", message: (err as Error).message || "Something went wrong." });
      }
    };
    const takeToken = (): string | null => {
      const t = new URLSearchParams(window.location.hash.replace(/^#/, "")).get("token");
      if (window.location.hash) window.history.replaceState(null, "", window.location.pathname);
      if (!t || exchanged.current.has(t)) return null;
      exchanged.current.add(t);
      return t;
    };
    const onHash = () => {
      const t = takeToken();
      if (t) void exchange(t);
    };
    window.addEventListener("hashchange", onHash);
    if (!started.current) {
      started.current = true;
      const t = takeToken();
      if (t) void exchange(t);
      else {
        const existing = readSession();
        if (existing) {
          setSession(existing);
          void load(existing);
        } else setPhase({ kind: "no_link" });
      }
    }
    return () => window.removeEventListener("hashchange", onHash);
  }, [load, handleAuthError]);

  const tz = slots?.timezone || info?.timezone || "Europe/London";
  const myZone = deviceZone();

  async function act(path: string, body: object, success: string) {
    if (!session) return;
    setBusy(true);
    setNotice(null);
    try {
      const out = await bookingFetch<PortalBooking>(path, session, { method: "POST", body: JSON.stringify(body) });
      setInfo(out);
      setPicked(null);
      setChanging(false);
      setCancelling(false);
      setNotice({ text: success, kind: "success" });
      setSlots(await bookingFetch<PortalSlots>("/slots", session));
    } catch (err) {
      if (handleAuthError(err)) return;
      const gone = slotUnavailableFrom(err);
      if (gone) {
        setPicked(null);
        setSlots({ timezone: tz, slots: gone.slots });
        setNotice({ text: gone.message, kind: "error" });
      } else if (detailCode(err) === "already_booked") {
        setNotice({ text: (err as Error).message, kind: "error" });
        void load(session);
      } else {
        setNotice({ text: (err as Error).message || "Something went wrong. Please try again.", kind: "error" });
      }
    } finally {
      setBusy(false);
    }
  }

  if (phase.kind !== "ready" || !info || !slots) {
    const messages: Record<string, { title: string; body: string }> = {
      loading: { title: "Opening your booking page…", body: "" },
      no_link: { title: "Booking link needed", body: "Please open the personal booking link the clinic sent you." },
      expired: { title: "This link has expired", body: "Your booking link has expired or is no longer valid. Please contact the clinic for a new one." },
      rate_limited: { title: "Too many attempts", body: "Please wait a few minutes and try again." },
      error: { title: "Something went wrong", body: phase.kind === "error" ? phase.message : "" },
    };
    const m = messages[phase.kind] || messages.loading;
    return (
      <div className="bookPage">
        <div className="card" style={{ padding: 20 }} aria-live="polite" role={phase.kind === "error" ? "alert" : undefined}>
          <h1 style={{ fontSize: 20, margin: "0 0 6px" }}>{m.title}</h1>
          {m.body && <p className="muted" style={{ margin: 0 }}>{m.body}</p>}
        </div>
      </div>
    );
  }

  const appt = info.appointment;
  const what = typeLabel(info.appointment_type).toLowerCase();
  const showPicker = !appt || changing;
  const missingEmail = !info.email_on_file;
  const missingPhone = !info.phone_on_file;

  return (
    <div className="bookPage">
      <header style={{ display: "flex", gap: 10, alignItems: "center" }}>
        {/* eslint-disable-next-line @next/next/no-img-element */}
        <img src="/logo.png" alt="" width={36} height={36} style={{ borderRadius: 8 }} />
        <div>
          <h1 style={{ fontSize: 20, margin: 0 }}>Hi {info.patient_first_name}</h1>
          <div className="muted" style={{ fontSize: 14 }}>
            {appt ? `Your ${what}` : `Choose a time for your ${what}`}
            {info.doctor_name ? ` with ${info.doctor_name}` : ""}
          </div>
        </div>
      </header>

      <div className="card" style={{ padding: 12, fontSize: 14 }} role="note">
        All times are shown in <b>{tz}</b> time ({zoneAbbrev(new Date().toISOString(), tz)}).
        {myZone && myZone !== tz && <> Your device is set to {myZone}, so please check the time difference.</>}
        <div className="muted" style={{ fontSize: 12, marginTop: 4 }}>
          {info.location_type === "online" ? "This is an online video appointment." : info.location ? `Location: ${info.location}.` : null}
          {" "}This link is personal to you and expires on {dateLabelIn(info.link_expires_at, tz, { day: "numeric", month: "long", year: "numeric" })}. Please don't forward it.
        </div>
      </div>

      {notice && (
        <div
          className="card"
          role={notice.kind === "error" ? "alert" : "status"}
          style={{ padding: 12, borderColor: notice.kind === "error" ? "var(--danger)" : notice.kind === "success" ? "var(--success)" : undefined }}
        >
          {notice.text}
        </div>
      )}

      {appt && (
        <section className="card" aria-labelledby="booked-h">
          <div className="cardHeader" id="booked-h" style={{ fontWeight: 900 }}>Your appointment is confirmed</div>
          <div className="cardBody" style={{ display: "grid", gap: 6, fontSize: 15 }}>
            <div><b>{dateLabelIn(appt.starts_at, appt.timezone)}</b></div>
            <div>
              {timeIn(appt.starts_at, appt.timezone)} to {timeIn(appt.ends_at, appt.timezone)} ({appt.timezone}, {zoneAbbrev(appt.starts_at, appt.timezone)})
            </div>
            <div>{typeLabel(appt.appointment_type)}</div>
            <div>
              {appt.location_type === "online"
                ? appt.video_url
                  ? <>Video call: <a href={appt.video_url} target="_blank" rel="noopener noreferrer" style={{ textDecoration: "underline" }}>{appt.video_url}</a></>
                  : "Online video call. The clinic will send you the link before your appointment."
                : `Location: ${appt.location || "the clinic will confirm the address"}`}
            </div>
            {info.email_on_file && <div className="muted" style={{ fontSize: 13 }}>A confirmation email is sent to {info.email_on_file}.</div>}
            {appt.can_change ? (
              !changing && !cancelling && (
                <div style={{ display: "flex", gap: 8, flexWrap: "wrap", marginTop: 4 }}>
                  <button className="btn" onClick={() => { setChanging(true); setNotice(null); }}>Change time</button>
                  <button className="btn" onClick={() => { setCancelling(true); setNotice(null); }}>Cancel appointment</button>
                </div>
              )
            ) : (
              <div className="muted" style={{ fontSize: 13 }}>It's too close to your appointment to change it online. Please contact the clinic if you need to.</div>
            )}
            {cancelling && (
              <div style={{ display: "grid", gap: 6, marginTop: 6 }}>
                <label htmlFor="cancel-reason" style={{ fontSize: 13, fontWeight: 700 }}>Reason (optional)</label>
                <input id="cancel-reason" className="formField" value={reason} onChange={(e) => setReason(e.target.value)} maxLength={300} />
                <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                  <button className="btn btnPrimary" disabled={busy} onClick={() => act("/cancel", { reason: reason.trim() || null }, "Your appointment has been cancelled.")}>
                    {busy ? "Cancelling…" : "Yes, cancel it"}
                  </button>
                  <button className="btn" disabled={busy} onClick={() => setCancelling(false)}>Keep my appointment</button>
                </div>
              </div>
            )}
          </div>
        </section>
      )}

      {showPicker && (
        <section className="card" aria-labelledby="slots-h">
          <div className="cardHeader" id="slots-h" style={{ fontWeight: 900, display: "flex", justifyContent: "space-between", gap: 8, flexWrap: "wrap" }}>
            <span>{changing ? "Choose a new time" : "Available times"}</span>
            <span className="muted" style={{ fontWeight: 400, fontSize: 13 }}>
              {plainDateLabel(info.window_starts_on)} to {plainDateLabel(info.window_ends_on)}
            </span>
          </div>
          <div className="cardBody" style={{ display: "grid", gap: 12 }}>
            {!slots.slots.length ? (
              <div className="muted">There are no free times left in this period. Please contact the clinic and we'll help you find one.</div>
            ) : (
              groupByDay(slots.slots, tz).map((g) => (
                <div key={g.day}>
                  <div style={{ fontWeight: 800, fontSize: 14, marginBottom: 6 }}>{plainDateLabel(g.day, { weekday: "long", day: "numeric", month: "long" })}</div>
                  <div className="bookSlots">
                    {g.slots.map((s) => {
                      const on = picked?.starts_at === s.starts_at;
                      return (
                        <button
                          key={s.starts_at}
                          type="button"
                          className={`btn ${on ? "btnPrimary" : ""}`}
                          aria-pressed={on}
                          onClick={() => { setPicked(s); setNotice(null); }}
                        >
                          {timeIn(s.starts_at, tz)}
                        </button>
                      );
                    })}
                  </div>
                </div>
              ))
            )}
            {changing && <button className="btn" style={{ justifySelf: "start" }} onClick={() => { setChanging(false); setPicked(null); }}>Keep my current time</button>}
          </div>
        </section>
      )}

      {picked && showPicker && (
        <section className="card" aria-labelledby="confirm-h">
          <div className="cardHeader" id="confirm-h" style={{ fontWeight: 900 }}>{changing ? "Confirm the new time" : "Confirm your booking"}</div>
          <div className="cardBody" style={{ display: "grid", gap: 10 }}>
            <div style={{ fontSize: 15 }}>
              <b>{dateLabelIn(picked.starts_at, tz)}</b>, {timeIn(picked.starts_at, tz)} to {timeIn(picked.ends_at, tz)} ({tz}, {zoneAbbrev(picked.starts_at, tz)})
            </div>
            {!changing && (
              <>
                <div style={{ fontSize: 13 }}>
                  <div style={{ fontWeight: 700 }}>Your contact details</div>
                  <div className="muted">Email: {info.email_on_file || "none on file"} · Phone: {info.phone_on_file || "none on file"}</div>
                </div>
                {missingEmail && (
                  <label style={{ display: "grid", gap: 4, fontSize: 13, fontWeight: 700 }}>
                    Email address (for your confirmation)
                    <input className="formField" type="email" value={email} onChange={(e) => setEmail(e.target.value)} maxLength={320} autoComplete="email" />
                  </label>
                )}
                {missingPhone && (
                  <label style={{ display: "grid", gap: 4, fontSize: 13, fontWeight: 700 }}>
                    Phone number
                    <input className="formField" type="tel" value={phone} onChange={(e) => setPhone(e.target.value)} maxLength={50} autoComplete="tel" />
                  </label>
                )}
                <label style={{ display: "flex", gap: 8, alignItems: "flex-start", fontSize: 13 }}>
                  <input type="checkbox" checked={confirmed} onChange={(e) => setConfirmed(e.target.checked)} />
                  <span>These contact details are correct.<span className="muted" style={{ display: "block", fontSize: 12 }}>If something has changed, please let the clinic know.</span></span>
                </label>
              </>
            )}
            <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
              <button
                className="btn btnPrimary"
                disabled={busy || (!changing && !confirmed)}
                onClick={() =>
                  changing
                    ? act("/reschedule", { starts_at: picked.starts_at }, "Your appointment has been moved.")
                    : act(
                        "/book",
                        { starts_at: picked.starts_at, contact_email: email.trim() || null, contact_phone: phone.trim() || null, confirm_contact: confirmed },
                        "Your appointment is booked.",
                      )
                }
              >
                {busy ? "Booking…" : changing ? "Move my appointment" : "Book this time"}
              </button>
              <button className="btn" disabled={busy} onClick={() => setPicked(null)}>Choose another time</button>
            </div>
          </div>
        </section>
      )}
    </div>
  );
}
