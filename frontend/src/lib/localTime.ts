/**
 * Format "what time is it there right now" for an IANA zone from
 * resolution_spec.timezone (e.g. America/Chicago, Europe/Madrid).
 */
export function formatCityLocalTime(
  timeZone: string | null | undefined,
  now: Date = new Date(),
): { clock: string; zoneShort: string; label: string } | null {
  const zone = (timeZone || "").trim();
  if (!zone) return null;
  try {
    const clock = new Intl.DateTimeFormat("es-MX", {
      timeZone: zone,
      hour: "numeric",
      minute: "2-digit",
      hour12: true,
    }).format(now);
    const zoneShort =
      new Intl.DateTimeFormat("en-US", {
        timeZone: zone,
        timeZoneName: "short",
      })
        .formatToParts(now)
        .find((part) => part.type === "timeZoneName")?.value ?? zone;
    return {
      clock,
      zoneShort,
      label: `${clock} ${zoneShort}`,
    };
  } catch {
    return null;
  }
}
