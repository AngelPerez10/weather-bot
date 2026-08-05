import type { LucideIcon } from "lucide-react";

/** Quiet instrument-style icon used next to section labels. */
export function IconBadge({
  icon: Icon,
  className = "",
}: {
  icon: LucideIcon;
  className?: string;
}) {
  return (
    <span
      className={`inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-none border-2 border-ink/15 bg-white/40 text-cold dark:border-edge-dark/30 dark:bg-white/5 dark:text-cold-dark ${className}`}
      aria-hidden
    >
      <Icon size={14} strokeWidth={2} />
    </span>
  );
}
