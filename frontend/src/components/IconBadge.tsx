import type { LucideIcon } from "lucide-react";

/**
 * Instrument badge for section labels.
 * Day: cold blue on frosted white. Night: lighter cold on navy frost.
 */
export function IconBadge({
  icon: Icon,
  className = "",
}: {
  icon: LucideIcon;
  className?: string;
}) {
  return (
    <span
      className={`icon-badge ${className}`}
      aria-hidden
    >
      <Icon size={14} strokeWidth={2} className="icon-accent" />
    </span>
  );
}
