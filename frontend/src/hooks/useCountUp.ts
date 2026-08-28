import { useEffect, useRef, useState } from "react";

/**
 * Eased 0→1 progress for the headline figures, run once on mount.
 *
 * Only the first paint animates: later data refreshes (every 3 s) must not
 * replay the count, or the numbers would never settle long enough to read.
 * Honours prefers-reduced-motion by jumping straight to 1.
 */
export function useCountUp(durationMs = 900): number {
  const [progress, setProgress] = useState(0);
  const frame = useRef<number | undefined>(undefined);

  useEffect(() => {
    const reduced =
      typeof window !== "undefined" &&
      window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
    if (reduced) {
      setProgress(1);
      return;
    }

    const start = performance.now();
    const step = (now: number) => {
      const t = Math.min(1, (now - start) / durationMs);
      setProgress(1 - Math.pow(1 - t, 3));
      if (t < 1) frame.current = requestAnimationFrame(step);
    };
    frame.current = requestAnimationFrame(step);

    return () => {
      if (frame.current !== undefined) cancelAnimationFrame(frame.current);
    };
  }, [durationMs]);

  return progress;
}
