"use client";

import { AvailabilityCalendar } from "@/components/AvailabilityCalendar";

export default function AssistantCalendarPage() {
  return (
    <>
      <div>
        <h1 style={{ fontSize: 20, margin: 0 }}>Calendar</h1>
        <div className="muted" style={{ fontSize: 13 }}>Availability, time off and appointments for the doctors you work for.</div>
      </div>
      <AvailabilityCalendar />
    </>
  );
}
