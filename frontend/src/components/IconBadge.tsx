import type { LucideIcon } from "lucide-react";

/**
 * Flat inline glyph for section labels — no colored chip, just a muted
 * icon next to plain uppercase text (the reference has no icon boxes at all).
 */
export function IconBadge({
  icon: Icon,
  className = "",
}: {
  icon: LucideIcon;
  className?: string;
}) {
  return (
    <span className={`icon-badge ${className}`} aria-hidden>
      <Icon size={13} strokeWidth={1.75} />
    </span>
  );
}
