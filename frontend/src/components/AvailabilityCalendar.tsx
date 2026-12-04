"use client";

import { useCallback, useEffect, useState } from "react";
import { apiFetch } from "@/lib/api";
import { errorDetail } from "@/lib/photoRequests";
import { useToast } from "@/components/Toast";
import { AppointmentRow, ConflictPanel } from "@/components/SchedulingParts";
import {
  type CalendarOut,
  type ConflictDetail,
  type RuleIn,
  type RuleOut,
  type SchedulingMe,
  WEEKDAYS,
  addDays,
  conflictsFrom,
  dayIn,
  detailCode,
  hhmm,
  minutesLabel,
  mondayOf,
  plainDateLabel,
  timeIn,
  todayIn,
  typeLabel,
  zoneAbbrev,
} from "@/lib/scheduling";

type Form = null | { kind: "rule"; rule: RuleOut | null } | { kind: "exception" };

/**
 * Availability calendar for doctors, their assistants and admins. The API decides which
 * doctors the user may manage (GET /scheduling/me); this view only shows those.
 */
export function AvailabilityCalendar() {
  const toast = useToast();
  const [me, setMe] = useState<SchedulingMe | null>(null);
  const [meError, setMeError] = useState<string | null>(null);
  const [doctorId, setDoctorId] = useState<string>("");
  const [weekStart, setWeekStart] = useState<string>("");
  const [data, setData] = useState<CalendarOut | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [form, setForm] = useState<Form>(null);
  const [conflict, setConflict] = useState<{ detail: ConflictDetail; retry: (keep: string[]) => Promise<void> } | null>(null);

  useEffect(() => {
    apiFetch<SchedulingMe>("/scheduling/me")
      .then((m) => {
        setMe(m);
        setDoctorId(m.doctors[0]?.id || "");
        setWeekStart(mondayOf(todayIn(m.default_timezone)));
      })
      .catch((err) => setMeError(errorDetail(err, "Could not load your calendar")));
  }, []);

  const tz = me?.default_timezone || "Europe/London";

  const load = useCallback(async () => {
    if (!doctorId || !weekStart) return;
    setLoading(true);
    try {
      const q = new URLSearchParams({ doctor_id: doctorId, start: weekStart, end: addDays(weekStart, 6) });
      setData(await apiFetch<CalendarOut>(`/scheduling/calendar?${q}`));
      setError(null);
    } catch (err: any) {
      setError(err?.status === 404 ? "You can't manage this doctor's calendar." : errorDetail(err, "Could not load the calendar"));
      setData(null);
    } finally {
      setLoading(false);
    }
  }, [doctorId, weekStart]);

  useEffect(() => {
    void load();
  }, [load]);

  async function removeRule(rule: RuleOut, keep: string[] = []) {
    try {
      await apiFetch(`/scheduling/rules/${rule.id}/archive`, { method: "POST", body: JSON.stringify({ acknowledged_conflict_ids: keep }) });
      toast.push("Availability removed");
      setConflict(null);
      await load();
    } catch (err) {
      const c = conflictsFrom(err);
      if (c) setConflict({ detail: c, retry: (k) => removeRule(rule, k) });
      else toast.push(errorDetail(err, "Could not remove availability"), "error");
    }
  }

  async function removeException(id: string) {
    try {
      await apiFetch(`/scheduling/exceptions/${id}/remove`, { method: "POST" });
      toast.push("Time off removed");
      await load();
    } catch (err) {
      toast.push(errorDetail(err, "Could not remove time off"), "error");
    }
  }

  if (meError) return <div className="card" style={{ padding: 16 }} role="alert">{meError}</div>;
  if (!me) return <div className="card" style={{ padding: 16 }} aria-live="polite">Loading…</div>;
  if (!me.can_manage_availability) return <div className="card" style={{ padding: 16 }}>Your role cannot manage doctors' availability.</div>;
  if (!me.doctors.length) {
    return (
      <div className="card" style={{ padding: 16 }}>
        {me.role === "doctor_assistant" ? "You are not assigned to a doctor yet. Ask an administrator." : "There are no doctor accounts yet."}
      </div>
    );
  }

  const days = Array.from({ length: 7 }, (_, i) => addDays(weekStart, i));
  const types = Array.from(new Set([...(data?.doctor.appointment_types || []), "consultation", "follow_up", "online_consultation"]));

  return (
    <div style={{ display: "grid", gap: 12 }}>
      <div className="card">
        <div className="cardBody" style={{ display: "flex", gap: 10, flexWrap: "wrap", alignItems: "center", justifyContent: "space-between" }}>
          <div style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center" }}>
            {me.doctors.length > 1 ? (
              <>
                <label htmlFor="cal-doctor" className="sr-only">Doctor</label>
                <select id="cal-doctor" value={doctorId} onChange={(e) => { setDoctorId(e.target.value); setForm(null); setConflict(null); }}>
                  {me.doctors.map((d) => <option key={d.id} value={d.id}>{d.display_name || d.email}</option>)}
                </select>
              </>
            ) : (
              <b>{me.doctors[0].display_name || me.doctors[0].email}</b>
            )}
            <div style={{ display: "flex", gap: 4 }}>
              <button className="btn" onClick={() => setWeekStart(addDays(weekStart, -7))} aria-label="Previous week">‹</button>
              <button className="btn" onClick={() => setWeekStart(mondayOf(todayIn(tz)))}>This week</button>
              <button className="btn" onClick={() => setWeekStart(addDays(weekStart, 7))} aria-label="Next week">›</button>
            </div>
            <span className="muted" style={{ fontSize: 13 }}>
              {plainDateLabel(weekStart)} – {plainDateLabel(addDays(weekStart, 6), { day: "numeric", month: "short", year: "numeric" })} · times in {tz}
            </span>
          </div>
          <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
            <button className="btn btnPrimary" onClick={() => { setForm({ kind: "rule", rule: null }); setConflict(null); }}>Add availability</button>
            <button className="btn" onClick={() => { setForm({ kind: "exception" }); setConflict(null); }}>Add time off</button>
          </div>
        </div>
      </div>

      {conflict && <ConflictPanel detail={conflict.detail} fallbackTz={tz} onRetry={conflict.retry} onClose={() => { setConflict(null); void load(); }} />}

      {form?.kind === "rule" && (
        <RuleForm
          me={me}
          doctorId={doctorId}
          rule={form.rule}
          types={types}
          onCancel={() => setForm(null)}
          onConflict={(detail, retry) => setConflict({ detail, retry })}
          onSaved={() => { setForm(null); setConflict(null); void load(); }}
        />
      )}
      {form?.kind === "exception" && (
        <ExceptionForm
          me={me}
          doctorId={doctorId}
          onCancel={() => setForm(null)}
          onConflict={(detail, retry) => setConflict({ detail, retry })}
          onSaved={() => { setForm(null); setConflict(null); void load(); }}
        />
      )}

      {error ? (
        <div className="card" style={{ padding: 16 }} role="alert">{error} <button className="btn" onClick={() => void load()}>Try again</button></div>
      ) : !data ? (
        <div className="card" style={{ padding: 16 }} aria-live="polite">Loading calendar…</div>
      ) : (
        <>
          {!data.rules.length && (
            <div className="card" style={{ padding: 16 }}>
              No availability this week. Use <b>Add availability</b> to set recurring days and hours; patients can only book inside it.
            </div>
          )}
          <div className="calWeek" aria-busy={loading}>
            {days.map((d) => {
              const windows = data.windows.filter((w) => w.day === d);
              const offs = data.exceptions.filter((e) => dayIn(e.starts_at, tz) <= d && dayIn(e.ends_at, tz) >= d);
              const appts = data.appointments.filter((a) => dayIn(a.starts_at, a.timezone || tz) === d);
              const isToday = d === todayIn(tz);
              return (
                <section key={d} className="card calDay" aria-label={plainDateLabel(d, { weekday: "long", day: "numeric", month: "long" })}>
                  <div className="cardHeader" style={{ fontWeight: 900, display: "flex", justifyContent: "space-between" }}>
                    <span>{plainDateLabel(d)}</span>
                    {isToday && <span className="badge">Today</span>}
                  </div>
                  <div className="cardBody" style={{ display: "grid", gap: 6 }}>
                    {!windows.length && !offs.length && !appts.length && <div className="muted" style={{ fontSize: 13 }}>Not available</div>}
                    {windows.map((w) => (
                      <div key={w.rule_id + w.starts_at} className="calWindow">
                        {timeIn(w.starts_at, tz)}–{timeIn(w.ends_at, tz)} · {typeLabel(w.appointment_type)} · {w.location_type === "online" ? "Online" : "In person"}
                      </div>
                    ))}
                    {offs.map((e) => (
                      <div key={e.id} className="calOff">
                        Time off {dayIn(e.starts_at, tz) === d ? timeIn(e.starts_at, tz) : "00:00"}–{dayIn(e.ends_at, tz) === d ? timeIn(e.ends_at, tz) : "24:00"}
                        {e.reason ? ` · ${e.reason}` : ""}
                      </div>
                    ))}
                    {appts.map((a) => <AppointmentRow key={a.id} appt={a} fallbackTz={tz} onChanged={() => void load()} />)}
                  </div>
                </section>
              );
            })}
          </div>

          <section className="card" aria-labelledby="rules-h">
            <div className="cardHeader" id="rules-h" style={{ fontWeight: 900 }}>Availability in this period</div>
            <div className="cardBody" style={{ display: "grid", gap: 8 }}>
              {!data.rules.length && <div className="muted">None.</div>}
              {data.rules.map((r) => (
                <div key={r.id} style={{ display: "flex", justifyContent: "space-between", gap: 8, flexWrap: "wrap", alignItems: "center", borderBottom: "1px solid var(--border)", paddingBottom: 8 }}>
                  <div style={{ fontSize: 13, minWidth: 0 }}>
                    <b>{typeLabel(r.appointment_type)}</b> · {plainDateLabel(r.starts_on, { day: "numeric", month: "short", year: "numeric" })} to {plainDateLabel(r.ends_on, { day: "numeric", month: "short", year: "numeric" })}
                    <div>
                      {r.weekdays.map((n) => WEEKDAYS[n - 1].short).join(", ")} · {hhmm(r.start_time)}–{hhmm(r.end_time)} {r.timezone}
                    </div>
                    <div className="muted" style={{ fontSize: 12 }}>
                      {r.slot_minutes}-minute appointments{r.buffer_minutes ? `, ${r.buffer_minutes} min buffer` : ""} · book at least {minutesLabel(r.min_notice_minutes)} ahead ·{" "}
                      {r.location_type === "online" ? `Online${r.video_url ? ` (${r.video_url})` : ""}` : r.location}
                    </div>
                    <div className="muted" style={{ fontSize: 11 }}>
                      Added by {r.created_by_email || "—"}{r.updated_by_email && r.updated_at !== r.created_at ? `, last changed by ${r.updated_by_email}` : ""}
                    </div>
                  </div>
                  <div style={{ display: "flex", gap: 6 }}>
                    <button className="btn" onClick={() => { setForm({ kind: "rule", rule: r }); setConflict(null); }}>Edit</button>
                    <button className="btn" onClick={() => void removeRule(r)}>Remove</button>
                  </div>
                </div>
              ))}
              {data.exceptions.map((e) => (
                <div key={e.id} style={{ display: "flex", justifyContent: "space-between", gap: 8, flexWrap: "wrap", alignItems: "center", fontSize: 13 }}>
                  <span>
                    <b>Time off</b> {plainDateLabel(dayIn(e.starts_at, tz))} {timeIn(e.starts_at, tz)} to {plainDateLabel(dayIn(e.ends_at, tz))} {timeIn(e.ends_at, tz)} {zoneAbbrev(e.starts_at, tz)}
                    {e.reason ? ` · ${e.reason}` : ""}
                  </span>
                  <button className="btn" onClick={() => void removeException(e.id)}>Remove</button>
                </div>
              ))}
            </div>
          </section>
        </>
      )}
    </div>
  );
}

function RuleForm({
  me,
  doctorId,
  rule,
  types,
  onCancel,
  onSaved,
  onConflict,
}: {
  me: SchedulingMe;
  doctorId: string;
  rule: RuleOut | null;
  types: string[];
  onCancel: () => void;
  onSaved: () => void;
  onConflict: (d: ConflictDetail, retry: (keep: string[]) => Promise<void>) => void;
}) {
  const toast = useToast();
  const today = todayIn(me.default_timezone);
  const [v, setV] = useState<RuleIn>(() =>
    rule
      ? { ...rule, start_time: hhmm(rule.start_time), end_time: hhmm(rule.end_time) }
      : {
          doctor_user_id: doctorId,
          appointment_type: "consultation",
          starts_on: today,
          ends_on: addDays(today, 27),
          weekdays: [1, 2, 3, 4, 5],
          start_time: "09:00",
          end_time: "17:00",
          timezone: me.default_timezone,
          slot_minutes: 30,
          buffer_minutes: 0,
          min_notice_minutes: 1440,
          location_type: "in_person",
          location: "",
          video_url: "",
        },
  );
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const set = <K extends keyof RuleIn>(k: K, val: RuleIn[K]) => setV((p) => ({ ...p, [k]: val }));

  async function save(keep: string[] = []) {
    setSaving(true);
    setError(null);
    try {
      const body = JSON.stringify({ ...v, doctor_user_id: rule ? rule.doctor_user_id : doctorId, acknowledged_conflict_ids: keep });
      if (rule) await apiFetch(`/scheduling/rules/${rule.id}`, { method: "PUT", body });
      else await apiFetch(`/scheduling/rules`, { method: "POST", body });
      toast.push(rule ? "Availability updated" : "Availability added");
      onSaved();
    } catch (err) {
      const c = conflictsFrom(err);
      if (c) {
        onConflict(c, (k) => save(k));
      } else {
        setError(detailCode(err) === "availability_overlap" ? errorDetail(err, "Overlaps existing availability") : errorDetail(err, "Could not save"));
      }
    } finally {
      setSaving(false);
    }
  }

  return (
    <form
      className="card"
      onSubmit={(e) => {
        e.preventDefault();
        void save();
      }}
    >
      <div className="cardHeader" style={{ fontWeight: 900 }}>{rule ? "Edit availability" : "Add availability"}</div>
      <div className="cardBody calForm">
        <label>
          Appointment type
          <input className="formField" list="appt-types" value={v.appointment_type} onChange={(e) => set("appointment_type", e.target.value)} required maxLength={80} />
          <datalist id="appt-types">{types.map((t) => <option key={t} value={t} />)}</datalist>
        </label>
        <label>
          From
          <input className="formField" type="date" value={v.starts_on} min={rule ? undefined : today} onChange={(e) => set("starts_on", e.target.value)} required />
        </label>
        <label>
          Until
          <input className="formField" type="date" value={v.ends_on} min={v.starts_on} onChange={(e) => set("ends_on", e.target.value)} required />
        </label>
        <fieldset className="calWide" style={{ border: "none", padding: 0, margin: 0 }}>
          <legend style={{ fontSize: 12, fontWeight: 700, marginBottom: 4 }}>On these days</legend>
          <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
            {WEEKDAYS.map((d) => {
              const on = v.weekdays.includes(d.n);
              return (
                <label key={d.n} className={`btn ${on ? "btnPrimary" : ""}`} style={{ padding: "6px 10px", fontSize: 13 }}>
                  <input
                    type="checkbox"
                    className="sr-only"
                    checked={on}
                    onChange={() => set("weekdays", on ? v.weekdays.filter((x) => x !== d.n) : [...v.weekdays, d.n].sort())}
                  />
                  {d.short}
                </label>
              );
            })}
          </div>
        </fieldset>
        <label>
          From time
          <input className="formField" type="time" value={v.start_time} onChange={(e) => set("start_time", e.target.value)} required />
        </label>
        <label>
          Until time
          <input className="formField" type="time" value={v.end_time} onChange={(e) => set("end_time", e.target.value)} required />
        </label>
        <label>
          Timezone
          <select className="formField" value={v.timezone} onChange={(e) => set("timezone", e.target.value)}>
            {me.timezones.map((z) => <option key={z} value={z}>{z}</option>)}
          </select>
        </label>
        <label>
          Appointment length (minutes)
          <input className="formField" type="number" min={5} max={480} step={5} value={v.slot_minutes} onChange={(e) => set("slot_minutes", Number(e.target.value))} required />
        </label>
        <label>
          Buffer between appointments (minutes)
          <input className="formField" type="number" min={0} max={240} step={5} value={v.buffer_minutes} onChange={(e) => set("buffer_minutes", Number(e.target.value))} />
        </label>
        <label>
          Minimum notice before booking
          <select className="formField" value={v.min_notice_minutes} onChange={(e) => set("min_notice_minutes", Number(e.target.value))}>
            {[0, 60, 120, 240, 720, 1440, 2880, 4320, 10080].concat(
              [0, 60, 120, 240, 720, 1440, 2880, 4320, 10080].includes(v.min_notice_minutes) ? [] : [v.min_notice_minutes],
            ).map((m) => <option key={m} value={m}>{m === 0 ? "None" : minutesLabel(m)}</option>)}
          </select>
        </label>
        <fieldset className="calWide" style={{ border: "none", padding: 0, margin: 0, display: "flex", gap: 16, flexWrap: "wrap" }}>
          <legend style={{ fontSize: 12, fontWeight: 700, marginBottom: 4 }}>Where</legend>
          <label style={{ display: "flex", gap: 6, alignItems: "center", fontWeight: 400 }}>
            <input type="radio" name="loc" checked={v.location_type === "in_person"} onChange={() => set("location_type", "in_person")} /> In person
          </label>
          <label style={{ display: "flex", gap: 6, alignItems: "center", fontWeight: 400 }}>
            <input type="radio" name="loc" checked={v.location_type === "online"} onChange={() => set("location_type", "online")} /> Online video call
          </label>
        </fieldset>
        {v.location_type === "in_person" ? (
          <label className="calWide">
            Address or room (shown to the patient)
            <input className="formField" value={v.location || ""} onChange={(e) => set("location", e.target.value)} required maxLength={300} />
          </label>
        ) : (
          <label className="calWide">
            Video-call link (optional; otherwise the patient is told the clinic will send it)
            <input className="formField" type="url" value={v.video_url || ""} onChange={(e) => set("video_url", e.target.value)} placeholder="https://" maxLength={500} />
          </label>
        )}
        {error && <div role="alert" className="calWide" style={{ color: "var(--danger)", fontSize: 13 }}>{error}</div>}
        <div className="calWide" style={{ display: "flex", gap: 8 }}>
          <button className="btn btnPrimary" type="submit" disabled={saving || !v.weekdays.length}>{saving ? "Saving…" : "Save"}</button>
          <button className="btn" type="button" onClick={onCancel} disabled={saving}>Cancel</button>
        </div>
        {rule && <div className="calWide muted" style={{ fontSize: 12 }}>Booked appointments are never moved or cancelled by an edit. If any would fall outside the new availability, you'll be asked what to do with each.</div>}
      </div>
    </form>
  );
}

function ExceptionForm({
  me,
  doctorId,
  onCancel,
  onSaved,
  onConflict,
}: {
  me: SchedulingMe;
  doctorId: string;
  onCancel: () => void;
  onSaved: () => void;
  onConflict: (d: ConflictDetail, retry: (keep: string[]) => Promise<void>) => void;
}) {
  const toast = useToast();
  const today = todayIn(me.default_timezone);
  const [startDay, setStartDay] = useState(today);
  const [startTime, setStartTime] = useState("00:00");
  const [endDay, setEndDay] = useState(today);
  const [endTime, setEndTime] = useState("23:59");
  const [tzName, setTzName] = useState(me.default_timezone);
  const [reason, setReason] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function save(keep: string[] = []) {
    setSaving(true);
    setError(null);
    try {
      await apiFetch(`/scheduling/exceptions`, {
        method: "POST",
        body: JSON.stringify({
          doctor_user_id: doctorId,
          starts_local: `${startDay}T${startTime}`,
          ends_local: `${endDay}T${endTime}`,
          timezone: tzName,
          reason: reason.trim() || null,
          acknowledged_conflict_ids: keep,
        }),
      });
      toast.push("Time off added");
      onSaved();
    } catch (err) {
      const c = conflictsFrom(err);
      if (c) onConflict(c, (k) => save(k));
      else setError(errorDetail(err, "Could not add time off"));
    } finally {
      setSaving(false);
    }
  }

  return (
    <form className="card" onSubmit={(e) => { e.preventDefault(); void save(); }}>
      <div className="cardHeader" style={{ fontWeight: 900 }}>Add time off</div>
      <div className="cardBody calForm">
        <label>From date<input className="formField" type="date" value={startDay} min={today} onChange={(e) => { setStartDay(e.target.value); if (endDay < e.target.value) setEndDay(e.target.value); }} required /></label>
        <label>From time<input className="formField" type="time" value={startTime} onChange={(e) => setStartTime(e.target.value)} required /></label>
        <label>Until date<input className="formField" type="date" value={endDay} min={startDay} onChange={(e) => setEndDay(e.target.value)} required /></label>
        <label>Until time<input className="formField" type="time" value={endTime} onChange={(e) => setEndTime(e.target.value)} required /></label>
        <label>Timezone
          <select className="formField" value={tzName} onChange={(e) => setTzName(e.target.value)}>
            {me.timezones.map((z) => <option key={z} value={z}>{z}</option>)}
          </select>
        </label>
        <label>Reason (staff only, never shown to patients)<input className="formField" value={reason} onChange={(e) => setReason(e.target.value)} maxLength={200} /></label>
        {error && <div role="alert" className="calWide" style={{ color: "var(--danger)", fontSize: 13 }}>{error}</div>}
        <div className="calWide" style={{ display: "flex", gap: 8 }}>
          <button className="btn btnPrimary" type="submit" disabled={saving}>{saving ? "Saving…" : "Add time off"}</button>
          <button className="btn" type="button" onClick={onCancel} disabled={saving}>Cancel</button>
        </div>
      </div>
    </form>
  );
}
