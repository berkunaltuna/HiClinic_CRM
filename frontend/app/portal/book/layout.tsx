export const metadata = {
  title: "Book your appointment",
  // Booking links are private: keep them out of search engines and Referer headers.
  robots: { index: false, follow: false },
  referrer: "no-referrer" as const,
};

export default function BookingLayout({ children }: { children: React.ReactNode }) {
  return <>{children}</>;
}
