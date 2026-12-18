import { useEffect, useState } from "react";
import { getDiagnostics } from "@/lib/api";
import type { PaperDiagnostics } from "@/lib/diagnostics";

export function useDiagnostics(refreshing: boolean) {
  const [data, setData] = useState<PaperDiagnostics | null>(null);
  const [offline, setOffline] = useState(false);

  useEffect(() => {
    if (refreshing) return;
    const controller = new AbortController();
    let timer: number | undefined;
    const update = async () => {
      try {
        const response = await getDiagnostics(controller.signal);
        if (!controller.signal.aborted) {
          setData(response);
          setOffline(false);
        }
      } catch {
        if (!controller.signal.aborted) setOffline(true);
      } finally {
        if (!controller.signal.aborted) timer = window.setTimeout(update, 15_000);
      }
    };
    void update();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [refreshing]);

  return { data, offline };
}
