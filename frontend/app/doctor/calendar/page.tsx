"use client";

import { AvailabilityCalendar } from "@/components/AvailabilityCalendar";

export default function DoctorCalendarPage() {
  return (
    <>
      <div>
        <h1 style={{ fontSize: 20, margin: 0 }}>Calendar</h1>
        <div className="muted" style={{ fontSize: 13 }}>Your availability, time off and booked appointments.</div>
      </div>
      <AvailabilityCalendar />
    </>
  );
}
