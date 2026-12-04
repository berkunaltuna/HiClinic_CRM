import { API_URL, ApiError } from "@/lib/api";
import type { UUID } from "@/lib/types";

// --- Types (mirror api/app/api/scheduling.py and booking_portal.py) ------------------------

export type DoctorOut = { id: UUID; email: string; display_name: string | null; appointment_types: string[] };

export type SchedulingMe = {
  role: string;
  can_manage_availability: boolean;
  can_invite: boolean;
  default_timezone: string;
  timezones: string[];
  doctors: DoctorOut[];
};

export type RuleOut = {
  id: UUID;
  doctor_user_id: UUID;
  appointment_type: string;
  starts_on: string;
  ends_on: string;
  weekdays: number[];
  start_time: string;
  end_time: string;
  timezone: string;
  slot_minutes: number;
  buffer_minutes: number;
  min_notice_minutes: number;
  location_type: "in_person" | "online";
  location: string | null;
  video_url: string | null;
  created_by_email: string | null;
  updated_by_email: string | null;
  created_at: string;
  updated_at: string;
};

export type RuleIn = Omit<RuleOut, "id" | "created_by_email" | "updated_by_email" | "created_at" | "updated_at"> & {
  acknowledged_conflict_ids?: UUID[];
};

export type ExceptionOut = {
  id: UUID;
  doctor_user_id: UUID;
  starts_at: string;
  ends_at: string;
  timezone: string;
  reason: string | null;
  created_by_email: string | null;
  created_at: string;
};

export type WindowOut = { day: string; starts_at: string; ends_at: string; rule_id: UUID; appointment_type: string; location_type: string };

export type AppointmentEmail = { kind: string; status: string; reason: string | null; created_at: string | null };

export type StaffAppointmentOut = {
  id: UUID;
  customer_id: UUID;
  patient_name: string | null;
  doctor_user_id: UUID;
  doctor_name: string | null;
  deal_id: UUID | null;
  deal_label: string | null;
  starts_at: string;
  ends_at: string;
  timezone: string | null;
  appointment_type: string;
  status: string;
  location_type: string | null;
  location: string | null;
  video_url: string | null;
  source: string | null;
  booking_invitation_id: UUID | null;
  created_by_email: string | null;
  cancelled_at: string | null;
  cancelled_by_actor: string | null;
  cancel_reason: string | null;
  notes: string | null;
  emails: AppointmentEmail[];
  created_at: string;
  updated_at: string;
};

export type CalendarOut = {
  doctor: DoctorOut;
  start: string;
  end: string;
  rules: RuleOut[];
  exceptions: ExceptionOut[];
  windows: WindowOut[];
  appointments: StaffAppointmentOut[];
};

export type SlotOut = { starts_at: string; ends_at: string };

export type InvitationOut = {
  id: UUID;
  customer_id: UUID;
  doctor_user_id: UUID;
  doctor_name: string | null;
  appointment_type: string;
  window_starts_on: string;
  window_ends_on: string;
  deal_id: UUID | null;
  expires_at: string;
  delivery: "email" | "whatsapp" | "copy";
  state: "active" | "booked" | "expired" | "revoked";
  email_status: string | null;
  use_count: number;
  last_used_at: string | null;
  revoked_at: string | null;
  revoke_reason: string | null;
  created_by_email: string | null;
  created_at: string;
  appointment: StaffAppointmentOut | null;
};

export type IssuedInvitationOut = {
  invitation: InvitationOut;
  booking_url: string | null;
  available_slot_count: number;
  patient_first_name: string;
  whatsapp_phone: string | null;
};

export type InvitationOptionsOut = {
  doctors: DoctorOut[];
  assigned_doctor_id: UUID | null;
  deals: { id: UUID; label: string; open: boolean }[];
  has_email: boolean;
  whatsapp_phone: string | null;
  patient_first_name: string;
  default_timezone: string;
};

export type Conflict = {
  appointment_id: UUID;
  starts_at: string;
  ends_at: string;
  timezone: string | null;
  appointment_type: string;
  patient_name: string | null;
};

export type ConflictDetail = { code: "booking_conflicts"; message: string; conflicts: Conflict[] };

// Patient portal
export type PortalAppointment = {
  starts_at: string;
  ends_at: string;
  timezone: string;
  appointment_type: string;
  status: string;
  location_type: string | null;
  location: string | null;
  video_url: string | null;
  can_change: boolean;
  change_deadline: string | null;
};

export type PortalBooking = {
  patient_first_name: string;
  doctor_name: string | null;
  appointment_type: string;
  location_type: string | null;
  location: string | null;
  timezone: string;
  window_starts_on: string;
  window_ends_on: string;
  link_expires_at: string;
  email_on_file: string | null;
  phone_on_file: string | null;
  appointment: PortalAppointment | null;
};

export type PortalSlots = { timezone: string; slots: SlotOut[] };

// --- Helpers ----------------------------------------------------------------------------------

export const WEEKDAYS = [
  { n: 1, short: "Mon", long: "Monday" },
  { n: 2, short: "Tue", long: "Tuesday" },
  { n: 3, short: "Wed", long: "Wednesday" },
  { n: 4, short: "Thu", long: "Thursday" },
  { n: 5, short: "Fri", long: "Friday" },
  { n: 6, short: "Sat", long: "Saturday" },
  { n: 7, short: "Sun", long: "Sunday" },
];

export function typeLabel(t: string | null | undefined): string {
  const s = (t || "appointment").replace(/_/g, " ");
  return s.charAt(0).toUpperCase() + s.slice(1);
}

/** Local date (YYYY-MM-DD) of an instant in a zone. */
export function dayIn(iso: string, tz: string): string {
  const parts = new Intl.DateTimeFormat("en-CA", { timeZone: tz, year: "numeric", month: "2-digit", day: "2-digit" }).formatToParts(new Date(iso));
  const get = (t: string) => parts.find((p) => p.type === t)?.value || "";
  return `${get("year")}-${get("month")}-${get("day")}`;
}

export function timeIn(iso: string, tz: string): string {
  return new Intl.DateTimeFormat("en-GB", { timeZone: tz, hour: "2-digit", minute: "2-digit", hour12: false }).format(new Date(iso));
}

export function dateLabelIn(iso: string, tz: string, opts: Intl.DateTimeFormatOptions = { weekday: "long", day: "numeric", month: "long", year: "numeric" }): string {
  return new Intl.DateTimeFormat("en-GB", { timeZone: tz, ...opts }).format(new Date(iso));
}

/** e.g. "GMT" / "BST" / "GMT+3" for that instant in that zone. */
export function zoneAbbrev(iso: string, tz: string): string {
  const parts = new Intl.DateTimeFormat("en-GB", { timeZone: tz, timeZoneName: "short" }).formatToParts(new Date(iso));
  return parts.find((p) => p.type === "timeZoneName")?.value || tz;
}

/** "Mon 7 Dec" for a plain YYYY-MM-DD date (no timezone shifting). */
export function plainDateLabel(d: string, opts: Intl.DateTimeFormatOptions = { weekday: "short", day: "numeric", month: "short" }): string {
  const [y, m, day] = d.split("-").map(Number);
  return new Intl.DateTimeFormat("en-GB", { timeZone: "UTC", ...opts }).format(new Date(Date.UTC(y, m - 1, day)));
}

export function addDays(d: string, n: number): string {
  const [y, m, day] = d.split("-").map(Number);
  const dt = new Date(Date.UTC(y, m - 1, day + n));
  return dt.toISOString().slice(0, 10);
}

export function todayIn(tz: string): string {
  return dayIn(new Date().toISOString(), tz);
}

/** Monday of the week containing d. */
export function mondayOf(d: string): string {
  const [y, m, day] = d.split("-").map(Number);
  const wd = new Date(Date.UTC(y, m - 1, day)).getUTCDay() || 7;
  return addDays(d, 1 - wd);
}

export function hhmm(t: string): string {
  return (t || "").slice(0, 5);
}

export function minutesLabel(n: number): string {
  if (n % 1440 === 0 && n >= 1440) return `${n / 1440} day${n === 1440 ? "" : "s"}`;
  if (n % 60 === 0 && n >= 60) return `${n / 60} hour${n === 60 ? "" : "s"}`;
  return `${n} min`;
}

function parseDetail(err: any): any {
  try {
    return JSON.parse(err?.bodyText || "").detail;
  } catch {
    return null;
  }
}

export function conflictsFrom(err: any): ConflictDetail | null {
  if (err?.status !== 409) return null;
  const d = parseDetail(err);
  return d?.code === "booking_conflicts" ? d : null;
}

export function slotUnavailableFrom(err: any): { message: string; slots: SlotOut[] } | null {
  if (err?.status !== 409) return null;
  const d = parseDetail(err);
  return d?.code === "slot_unavailable" ? d : null;
}

export function detailCode(err: any): string | null {
  const d = parseDetail(err);
  return d && typeof d === "object" ? d.code || null : null;
}

/** Group slots by local day for pickers. */
export function groupByDay(slots: SlotOut[], tz: string): { day: string; slots: SlotOut[] }[] {
  const map = new Map<string, SlotOut[]>();
  for (const s of slots) {
    const d = dayIn(s.starts_at, tz);
    if (!map.has(d)) map.set(d, []);
    map.get(d)!.push(s);
  }
  return Array.from(map.entries()).map(([day, s]) => ({ day, slots: s }));
}

// --- Patient portal fetch (no staff token, ever) ---------------------------------------------

export async function bookingFetch<T>(path: string, session: string | null, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers || {});
  if (init.body && !headers.has("Content-Type")) headers.set("Content-Type", "application/json");
  if (session) headers.set("Authorization", `Bearer ${session}`);
  const res = await fetch(`${API_URL}/portal/booking${path}`, { ...init, headers, cache: "no-store", referrerPolicy: "no-referrer" });
  if (!res.ok) {
    const text = await res.text().catch(() => "");
    let message = text;
    try {
      const d = JSON.parse(text).detail;
      message = typeof d === "string" ? d : d?.message || text;
    } catch {
      // not JSON
    }
    throw new ApiError(message || `HTTP ${res.status}`, res.status, text);
  }
  return (await res.json()) as T;
}
