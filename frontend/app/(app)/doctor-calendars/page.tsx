"use client";

import { Topbar } from "@/components/Topbar";
import { AvailabilityCalendar } from "@/components/AvailabilityCalendar";

/** Admin: every doctor's availability and appointments (the API refuses other CRM roles). */
export default function DoctorCalendarsPage() {
  return (
    <div className="stack">
      <Topbar title="Doctor calendars" subtitle="Availability, time off and booked appointments for each doctor" />
      <AvailabilityCalendar />
    </div>
  );
}
