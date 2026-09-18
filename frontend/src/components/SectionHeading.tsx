import type { LucideIcon } from "lucide-react";

/**
 * Thematic group header — introduces a cluster of panels ("Control del bot",
 * "Mercados en vivo", "Historial") so the desk reads as sections instead of
 * one long stack. Purely structural: no card, no background of its own.
 */
export function SectionHeading({
  id,
  icon: Icon,
  step,
  title,
}: {
  id?: string;
  icon: LucideIcon;
  step: string;
  title: string;
}) {
  return (
    <div className="mb-3 flex min-w-0 items-center gap-3 sm:mb-4">
      <span
        className="font-tape shrink-0 text-sm text-muted/55 dark:text-muted-inv/45"
        aria-hidden
      >
        {step}
      </span>
      <Icon size={15} strokeWidth={1.75} className="icon-accent shrink-0" aria-hidden />
      <h2 id={id} className="section-title min-w-0 truncate sm:shrink-0 sm:whitespace-nowrap">
        {title}
      </h2>
      <span
        className="h-px min-w-8 flex-1 bg-gradient-to-r from-ink/15 to-transparent dark:from-white/15"
        aria-hidden
      />
    </div>
  );
}
