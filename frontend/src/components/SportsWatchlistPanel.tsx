import { useCallback, useEffect, useId, useRef, useState, type CSSProperties } from "react";
import { Eye, List, Plus, Radio, Shield, Trash2, Volume2, VolumeX, X } from "lucide-react";
import { IconBadge } from "@/components/IconBadge";
import { polymarketEventHref } from "@/lib/operatorLinks";
import type { SportsWatchItem, SportsWatchMatch } from "@/lib/types";

let goalAudioContext: AudioContext | null = null;

function audioContext(): AudioContext {
  goalAudioContext ??= new AudioContext({ latencyHint: "interactive" });
  return goalAudioContext;
}

function playGoalSound(short = false) {
  const context = audioContext();
  if (context.state !== "running") return;
  const start = context.currentTime + 0.005;
  const duration = short ? 0.22 : 1.15;
  const master = context.createGain();
  master.gain.setValueAtTime(0.0001, start);
  master.gain.exponentialRampToValueAtTime(short ? 0.12 : 0.28, start + 0.025);
  master.gain.setValueAtTime(short ? 0.1 : 0.24, start + duration * 0.68);
  master.gain.exponentialRampToValueAtTime(0.0001, start + duration);
  master.connect(context.destination);

  const notes = short ? [523.25] : [392, 523.25, 659.25];
  notes.forEach((frequency, index) => {
    const oscillator = context.createOscillator();
    const voice = context.createGain();
    oscillator.type = index === 0 ? "square" : "sawtooth";
    oscillator.frequency.setValueAtTime(frequency, start);
    if (!short) {
      oscillator.frequency.exponentialRampToValueAtTime(frequency * 1.055, start + 0.18);
    }
    voice.gain.value = 1 / notes.length;
    oscillator.connect(voice);
    voice.connect(master);
    oscillator.start(start + index * 0.015);
    oscillator.stop(start + duration);
  });
}

export function SportsWatchlistPanel({
  items,
  matches,
  maxItems,
  onAdd,
  onRemove,
}: {
  items: SportsWatchItem[];
  matches: SportsWatchMatch[];
  maxItems: number;
  onAdd: (query: string) => Promise<void>;
  onRemove: (id: string) => Promise<void>;
}) {
  const [query, setQuery] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [manageOpen, setManageOpen] = useState(false);
  const [soundEnabled, setSoundEnabled] = useState(() => {
    try {
      return window.localStorage.getItem("snipe-goal-sound") === "on";
    } catch {
      return false;
    }
  });
  const [goalAlert, setGoalAlert] = useState<string | null>(null);
  const goalAlertTimer = useRef<number | null>(null);
  const atCapacity = items.length >= maxItems;
  // Keep insertion order inside each status group, but always promote live
  // fixtures above scheduled ones. A status-only stable sort avoids cards
  // jumping every second while still keeping the operator's hot lane first.
  const activeMatches = sortWatchlistBoards(
    mergeWatchlistBoards(items, matches).filter((match) => !isMatchFinished(match)),
  );
  const liveCount = activeMatches.filter((match) => match.live).length;
  const finishedCount = Math.max(0, matches.filter((match) => isMatchFinished(match)).length);

  useEffect(() => {
    if (!soundEnabled) return;
    const unlock = () => void audioContext().resume();
    window.addEventListener("pointerdown", unlock, { once: true });
    window.addEventListener("keydown", unlock, { once: true });
    return () => {
      window.removeEventListener("pointerdown", unlock);
      window.removeEventListener("keydown", unlock);
    };
  }, [soundEnabled]);

  useEffect(
    () => () => {
      if (goalAlertTimer.current !== null) window.clearTimeout(goalAlertTimer.current);
    },
    [],
  );

  const announceGoal = useCallback(
    (match: SportsWatchMatch, score: string) => {
      const teams = [match.home_team, match.away_team].filter(Boolean).join(" vs ");
      setGoalAlert(`¡GOOOL! ${teams || match.title || match.event_slug} · ${formatScore(score)}`);
      if (goalAlertTimer.current !== null) window.clearTimeout(goalAlertTimer.current);
      goalAlertTimer.current = window.setTimeout(() => setGoalAlert(null), 3500);
      if (soundEnabled) playGoalSound();
    },
    [soundEnabled],
  );

  async function toggleGoalSound() {
    const next = !soundEnabled;
    setSoundEnabled(next);
    try {
      window.localStorage.setItem("snipe-goal-sound", next ? "on" : "off");
    } catch {
      /* local storage may be disabled; sound still works for this tab */
    }
    if (next) {
      await audioContext().resume();
      playGoalSound(true);
    }
  }

  async function submit() {
    const value = query.trim();
    if (!value || busy) return;
    if (atCapacity) {
      setError(`Capacidad completa: máximo ${maxItems} partidos simultáneos.`);
      return;
    }
    if (findDuplicateWatchItem(value, items)) {
      setError("Ese partido ya está en la lista de vigilancia.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await onAdd(value);
      setQuery("");
    } catch (err) {
      const message = err instanceof Error ? err.message.trim() : "";
      setError(
        message && !message.startsWith("API ")
          ? message
          : "No se pudo agregar ese partido. Revisa el nombre, slug o URL.",
      );
    } finally {
      setBusy(false);
    }
  }

  async function remove(id: string) {
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      await onRemove(id);
    } catch {
      setError("No se pudo quitar el partido de la vigilancia.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <section
      className="station-panel motion-safe:animate-rise"
      aria-label="Partidos bajo vigilancia"
    >
      <div className="flex flex-wrap items-end justify-between gap-3 border-b border-ink/8 px-4 py-3 dark:border-white/8 sm:px-5">
        <div className="flex min-w-0 items-start gap-3">
          <IconBadge icon={Eye} className="mt-0.5" />
          <div className="min-w-0">
            <p className="label-mono m-0 mb-1">Vigilancia</p>
            <h2 className="section-title text-ink dark:text-ink-inv">
              Partidos bajo vigilancia
            </h2>
            <p className="plain m-0 mt-2 max-w-xl">
              Pega el slug o URL de Polymarket. Los programados quedan en espera; el análisis y los libros se activan únicamente cuando estén en vivo.
            </p>
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            aria-pressed={soundEnabled}
            onClick={() => void toggleGoalSound()}
            className={`inline-flex items-center gap-2 border-2 px-3 py-2 text-sm font-semibold uppercase tracking-[0.08em] transition ${
              soundEnabled
                ? "border-edge/45 bg-edge/10 text-edge dark:border-edge-dark/45 dark:text-edge-dark"
                : "border-ink/15 bg-white/40 text-muted hover:border-cold/40 dark:border-white/15 dark:bg-white/[0.05] dark:text-muted-inv"
            }`}
          >
            {soundEnabled ? <Volume2 size={16} aria-hidden /> : <VolumeX size={16} aria-hidden />}
            {soundEnabled ? "Sonido listo" : "Activar sonido"}
          </button>
          <span className="inline-flex items-center border-2 border-cold/25 bg-cold/5 px-3 py-2 text-sm font-semibold uppercase tracking-[0.08em] text-cold dark:border-cold-dark/30 dark:bg-cold-dark/10 dark:text-cold-dark">
            Capacidad&nbsp;
            <span className="tabular-nums">{items.length}/{maxItems}</span>
          </span>
          <button
            type="button"
            onClick={() => setManageOpen(true)}
            className="inline-flex items-center gap-2 border-2 border-ink/15 bg-white/40 px-3 py-2 text-base font-semibold uppercase tracking-[0.08em] text-ink transition hover:border-cold/40 hover:bg-white/70 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-cold dark:border-white/15 dark:bg-white/[0.05] dark:text-ink-inv dark:hover:border-cold-dark/40 dark:focus-visible:outline-cold-dark"
          >
            <List size={16} aria-hidden />
            Lista
            <span className="tabular-nums text-muted dark:text-muted-inv">
              {items.length}
            </span>
          </button>
          {activeMatches.length > 0 ? (
            <span className="meta m-0 tabular-nums">
              {liveCount} en vivo · {activeMatches.length} visibles
            </span>
          ) : null}
        </div>
      </div>

      {goalAlert ? (
        <div
          className="motion-safe:animate-rise border-b-2 border-edge/35 bg-edge/15 px-4 py-3 text-center font-tape text-xl tracking-wide text-edge sm:px-5 sm:text-3xl dark:border-edge-dark/35 dark:bg-edge-dark/15 dark:text-edge-dark"
          role="status"
          aria-live="assertive"
        >
          {goalAlert}
        </div>
      ) : null}

      <div className="px-4 py-4 sm:px-5 sm:py-5">
        <div className="flex flex-col gap-px overflow-hidden border-2 border-ink/15 bg-ink/15 dark:border-white/15 dark:bg-white/10 sm:flex-row">
          <input
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter") void submit();
            }}
            placeholder="URL o slug exacto de Polymarket"
            disabled={busy || atCapacity}
            className="min-w-0 flex-1 border-0 bg-frost px-3 py-3 text-base text-ink outline-none ring-0 placeholder:text-muted focus-visible:bg-white/80 disabled:opacity-50 dark:bg-frost-dark dark:text-ink-inv dark:placeholder:text-muted-inv dark:focus-visible:bg-white/[0.08] sm:px-4 sm:text-lg"
            aria-label="Partido para vigilar"
          />
          <button
            type="button"
            onClick={() => void submit()}
            disabled={busy || atCapacity || !query.trim()}
            className="inline-flex shrink-0 items-center justify-center gap-2 border-0 bg-ink px-4 py-3 text-base font-semibold uppercase tracking-[0.08em] text-white transition hover:bg-cold disabled:cursor-not-allowed disabled:opacity-40 dark:bg-white dark:text-ink dark:hover:bg-cold-dark dark:hover:text-ink sm:min-w-[9.5rem]"
          >
            <Plus size={16} aria-hidden />
            Vigilar
          </button>
        </div>

        {error ? (
          <p className="m-0 mt-3 text-base text-warm dark:text-warm-dark" role="alert">
            {error}
          </p>
        ) : null}
        {atCapacity && !error ? (
          <p className="m-0 mt-3 text-base text-muted dark:text-muted-inv">
            Límite operativo alcanzado. Quita un partido para agregar otro sin degradar la vía rápida.
          </p>
        ) : null}

        <div className="mt-5">
          <div className="mb-3 flex items-center gap-3">
            <IconBadge icon={Radio} />
            <div>
              <p className="label-mono m-0">En cancha</p>
              <h3 className="section-title m-0 text-lg text-ink dark:text-ink-inv sm:text-xl">
                Partidos detectados
              </h3>
            </div>
          </div>
          {activeMatches.length > 0 ? (
            <>
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                {activeMatches.map((match) => (
                  <MatchBoard
                    key={match.watchlist_ids[0] || match.event_slug}
                    match={match}
                    onGoal={announceGoal}
                  />
                ))}
              </div>
              {finishedCount > 0 ? (
                <p className="meta m-0 mt-3">
                  {finishedCount === 1
                    ? "1 final oculto · quítalo en Lista si ya no lo necesitas"
                    : `${finishedCount} finales ocultos · quítalos en Lista si ya no los necesitas`}
                </p>
              ) : null}
            </>
          ) : (
            <p className="plain m-0 border-2 border-dashed border-ink/12 px-3 py-4 dark:border-white/12">
              {items.length > 0
                ? finishedCount > 0
                  ? "Los partidos de la lista ya terminaron. Ábrelos en Lista para quitarlos."
                  : "Hay partidos en la lista, pero aún no hay marcador detectado. Abre Lista para revisarlos o quitarlos."
                : "Aún no hay partidos en vigilancia. Pega un slug o URL y pulsa Vigilar."}
            </p>
          )}
        </div>
      </div>

      <WatchlistManageDialog
        open={manageOpen}
        items={items}
        matches={matches}
        busy={busy}
        onClose={() => setManageOpen(false)}
        onRemove={remove}
      />
    </section>
  );
}

function WatchlistManageDialog({
  open,
  items,
  matches,
  busy,
  onClose,
  onRemove,
}: {
  open: boolean;
  items: SportsWatchItem[];
  matches: SportsWatchMatch[];
  busy: boolean;
  onClose: () => void;
  onRemove: (id: string) => Promise<void>;
}) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  const descId = useId();

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (!open) {
      if (dialog.open) dialog.close();
      return;
    }
    if (!dialog.open) dialog.showModal();
    return () => {
      if (dialog.open) dialog.close();
    };
  }, [open]);

  return (
    <dialog
      ref={dialogRef}
      aria-labelledby={titleId}
      aria-describedby={descId}
      onClose={onClose}
      onCancel={(event) => {
        event.preventDefault();
        onClose();
      }}
      onClick={(event) => {
        if (event.target === dialogRef.current) onClose();
      }}
      className="fixed inset-0 z-50 m-auto max-h-[min(36rem,calc(100dvh-2rem))] w-[min(36rem,calc(100vw-1.5rem))] border-2 border-ink/25 bg-frost p-0 text-ink shadow-[6px_6px_0_rgba(20,36,28,0.35)] open:flex open:flex-col dark:border-white/20 dark:bg-frost-dark dark:text-ink-inv dark:shadow-[6px_6px_0_rgba(0,0,0,0.75)] backdrop:bg-ink/70 backdrop:backdrop-blur-[2px]"
    >
      <div className="flex items-start justify-between gap-3 border-b-2 border-ink/10 px-4 py-3 dark:border-white/10 sm:px-5">
        <div className="min-w-0">
          <p className="label-mono m-0 mb-1">Gestión</p>
          <h2 id={titleId} className="section-title m-0 text-xl sm:text-2xl">
            Lista en vigilancia
          </h2>
          <p id={descId} className="plain m-0 mt-2">
            Partidos que vigilas. Quítalos cuando ya no los necesites.
          </p>
        </div>
        <button
          type="button"
          onClick={onClose}
          className="inline-flex h-10 w-10 shrink-0 items-center justify-center border-2 border-ink/15 text-muted transition hover:border-ink/30 hover:text-ink focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-cold dark:border-white/15 dark:text-muted-inv dark:hover:border-white/30 dark:hover:text-ink-inv dark:focus-visible:outline-cold-dark"
          aria-label="Cerrar lista"
        >
          <X size={18} aria-hidden />
        </button>
      </div>

      <div className="min-h-0 flex-1 overflow-y-auto px-4 py-4 sm:px-5">
        {items.length ? (
          <ul className="m-0 grid list-none gap-2 p-0">
            {items.map((item) => {
              const match = matchForWatchItem(item, matches);
              const label = watchLabel(item, match);
              const href = polymarketWatchHref(item);
              return (
                <li
                  key={item.id}
                  className="flex min-w-0 items-start gap-3 border-2 border-ink/10 bg-white/40 px-3 py-3 dark:border-white/10 dark:bg-white/[0.04] sm:px-4"
                >
                  <div className="min-w-0 flex-1">
                    <p className="m-0 text-base font-semibold leading-snug text-ink dark:text-ink-inv sm:text-lg">
                      {label}
                    </p>
                    {match?.score ? (
                      <p className="meta m-0 mt-1 tabular-nums">
                        {formatScore(match.score)}
                        {isMatchFinished(match)
                          ? " · FINAL"
                          : match.live
                            ? " · EN VIVO"
                            : ""}
                      </p>
                    ) : null}
                    {href ? (
                      <a
                        href={href}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="meta m-0 mt-1 block break-all text-cold underline-offset-2 transition hover:underline dark:text-cold-dark"
                        title={`Abrir en Polymarket: ${href}`}
                      >
                        {item.query}
                      </a>
                    ) : (
                      <p className="meta m-0 mt-1 break-all" title={item.query}>
                        {item.query}
                      </p>
                    )}
                  </div>
                  <button
                    type="button"
                    onClick={() => void onRemove(item.id)}
                    disabled={busy}
                    className="inline-flex h-10 w-10 shrink-0 items-center justify-center border-2 border-ink/10 text-muted transition hover:border-warm/40 hover:text-warm focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-cold disabled:opacity-40 dark:border-white/10 dark:text-muted-inv dark:hover:border-warm-dark/40 dark:hover:text-warm-dark dark:focus-visible:outline-cold-dark"
                    aria-label={`Quitar ${label}`}
                  >
                    <Trash2 size={16} aria-hidden />
                  </button>
                </li>
              );
            })}
          </ul>
        ) : (
          <p className="plain m-0 border-2 border-dashed border-ink/12 px-3 py-5 text-center dark:border-white/12">
            La lista está vacía. Cierra esto y agrega un partido con Vigilar.
          </p>
        )}
      </div>

      <div className="border-t-2 border-ink/10 px-4 py-3 dark:border-white/10 sm:px-5">
        <button
          type="button"
          onClick={onClose}
          className="w-full border-2 border-ink bg-ink px-3 py-2.5 text-base font-semibold uppercase tracking-[0.08em] text-white transition hover:bg-cold dark:border-white dark:bg-white dark:text-ink dark:hover:bg-cold-dark"
        >
          Listo
        </button>
      </div>
    </dialog>
  );
}

const CONFETTI_COLORS = ["#3dff9a", "#ffc933", "#ff6b6b", "#e6fff2", "#b8860b", "#1a8f5a"];
const CONFETTI_BITS = Array.from({ length: 18 }, (_, index) => {
  const angle = (index / 18) * Math.PI * 2 + (index % 3) * 0.25;
  const distance = 36 + (index % 5) * 14;
  return {
    id: index,
    color: CONFETTI_COLORS[index % CONFETTI_COLORS.length],
    gx: `${Math.cos(angle) * distance}px`,
    gy: `${Math.sin(angle) * distance - 18}px`,
    delay: `${(index % 6) * 28}ms`,
    size: index % 4 === 0 ? 7 : 5,
  };
});

function MatchBoard({
  match,
  onGoal,
}: {
  match: SportsWatchMatch;
  onGoal: (match: SportsWatchMatch, score: string) => void;
}) {
  const finished = isMatchFinished(match);
  const liveRaw = Boolean(match.live) && !finished;
  const stickyLive = useRef(false);
  if (liveRaw) stickyLive.current = true;
  if (finished) stickyLive.current = false;
  // A single missed live packet must not flip the card to PROGRAMADO.
  const live = liveRaw || (stickyLive.current && !finished);
  const [clockNow, setClockNow] = useState(() => Date.now());
  const stickyClock = useRef<string>("");
  const stickyTeams = useRef<{ home: string | null; away: string | null }>({
    home: null,
    away: null,
  });
  const stickyStartMs = useRef<number | null>(null);
  const stickyScore = useRef<string | null>(null);
  const stickyPeriod = useRef<string | null>(null);
  const stickyElapsed = useRef<string | null>(null);
  const stickyElapsedPeriod = useRef<string | null>(null);
  const [burstKey, setBurstKey] = useState<number | null>(null);
  const prevScoreRef = useRef<string | null>(null);
  const primedRef = useRef(false);
  useEffect(() => {
    const needsKickoffClock = !live && !finished && Boolean(match.start_time);
    const needsGoalAgeClock = live && Number.isFinite(Number(match.last_goal_at));
    if (!needsKickoffClock && !needsGoalAgeClock) return;
    const timer = window.setInterval(() => setClockNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [finished, live, match.last_goal_at, match.start_time]);

  const parsedStartMs = match.start_time ? Date.parse(match.start_time) : Number.NaN;
  if (Number.isFinite(parsedStartMs)) {
    stickyStartMs.current = parsedStartMs;
  }
  // Prefer API kickoff, then sticky, then server-provided seconds_to_start.
  const kickoffMs = Number.isFinite(parsedStartMs)
    ? parsedStartMs
    : stickyStartMs.current;
  const secondsToStart =
    kickoffMs != null
      ? Math.ceil((kickoffMs - clockNow) / 1000)
      : typeof match.seconds_to_start === "number"
        ? match.seconds_to_start
        : null;
  // Stable labels: unknown kickoff is EN ESPERA (not POR INICIAR), and once
  // the countdown crosses zero we stay POR INICIAR until live/FT — never flap
  // PROGRAMADO ↔ POR INICIAR from a missing start_time tick.
  const status = live
    ? "EN VIVO"
    : finished
      ? "FINAL"
      : secondsToStart !== null && secondsToStart > 0
        ? "PROGRAMADO"
        : secondsToStart !== null && secondsToStart <= 0
          ? "POR INICIAR"
          : "EN ESPERA";
  const displayScore = preferStickyScore(stickyScore.current, match.score, finished);
  stickyScore.current = displayScore;
  const periodLabel = displayPeriod(match.period, match.elapsed);
  if (periodLabel) {
    stickyPeriod.current = monotonicPeriod(stickyPeriod.current, periodLabel);
  } else if (!live && !finished) {
    stickyPeriod.current = null;
  }
  const stablePeriod = stickyPeriod.current || periodLabel;
  const elapsedLabel = formatElapsed(match.elapsed);
  // Keep the last minute within the same half. Providers often omit elapsed
  // for a tick, which used to collapse ``2H · 67:00`` down to bare ``2H``.
  if (stablePeriod && stickyElapsedPeriod.current !== stablePeriod) {
    stickyElapsedPeriod.current = stablePeriod;
    stickyElapsed.current = null;
  }
  if (elapsedLabel && stablePeriod !== "HT") {
    const previousSeconds = elapsedClockSeconds(stickyElapsed.current);
    const incomingSeconds = elapsedClockSeconds(elapsedLabel);
    if (
      stickyElapsed.current === null ||
      previousSeconds === null ||
      incomingSeconds === null ||
      incomingSeconds >= previousSeconds
    ) {
      stickyElapsed.current = elapsedLabel;
    }
  }
  const displayElapsed =
    finished || stablePeriod === "HT" ? null : stickyElapsed.current || elapsedLabel;
  const rawClock = finished
    ? "FT"
    : stablePeriod === "HT"
      ? "HT"
      : [stablePeriod, displayElapsed].filter(Boolean).join(" · ");
  if (rawClock) {
    // Never replace a clock that already has a minute with a bare period label.
    const richer =
      !stickyClock.current ||
      rawClock.length >= stickyClock.current.length ||
      rawClock.includes(":") ||
      rawClock === "HT" ||
      rawClock === "FT";
    if (richer) stickyClock.current = rawClock;
  } else if (!live && !finished) {
    stickyClock.current = "";
  }
  const clock = stickyClock.current || rawClock;

  const titleTeams = teamsFromMatchTitle(match.title);
  // Title beats a short feed alias for scheduled boards (logos + names).
  // Live feeds may still refine with a longer official name.
  const feedHome = live
    ? firstRealTeamName(match.home_team, titleTeams.home)
    : firstRealTeamName(titleTeams.home, match.home_team);
  const feedAway = live
    ? firstRealTeamName(match.away_team, titleTeams.away)
    : firstRealTeamName(titleTeams.away, match.away_team);
  const homeName = preferDisplayTeamName(stickyTeams.current.home, feedHome);
  const awayName = preferDisplayTeamName(stickyTeams.current.away, feedAway);
  const home = homeName || "Local";
  const away = awayName || "Visitante";
  // Never persist placeholders — otherwise a blank feed tick locks "Local".
  stickyTeams.current = {
    home: isPlaceholderTeam(homeName) ? stickyTeams.current.home : homeName || null,
    away: isPlaceholderTeam(awayName) ? stickyTeams.current.away : awayName || null,
  };

  const entryReason = formatEntryReason(match.entry_block_reason);
  const lastGoalAgeSeconds = match.last_goal_at
    ? Math.max(0, Math.floor(clockNow / 1000 - match.last_goal_at))
    : null;
  const rememberedGoal =
    live &&
    !match.goal_recent &&
    match.goal_team &&
    lastGoalAgeSeconds !== null &&
    lastGoalAgeSeconds <= 10 * 60 &&
    entryReason === "Esperando gol"
      ? `Gol detectado hace ${formatGoalAge(lastGoalAgeSeconds)} · ${
          Number(match.open_position_count || 0) > 0
            ? `${match.open_position_count} abiertas`
            : "no hubo entrada"
        }`
      : null;
  const statusLine = match.ready
    ? "Listo para entrada"
    : live && entryReason && /esperando inicio/i.test(entryReason)
      ? "Esperando gol"
      : rememberedGoal || entryReason ||
        (match.analyzing && live
          ? "Analizando · sin entrada aún"
          : finished
            ? "Finalizado"
            : "En espera");


  useEffect(() => {
    const score = displayScore?.trim() || "";
    const goals = scoreGoalTotal(score);

    // Skip the first paint so a page refresh does not celebrate the current score.
    if (!primedRef.current) {
      primedRef.current = true;
      if (goals !== null) prevScoreRef.current = score;
      return;
    }

    // Provider churn often blanks the score for a tick — ignore empties so we
    // do not treat "2-0" → "" → "2-0" as a new goal, and never fire on the
    // flickering ``goal_recent`` flag alone.
    if (goals === null) return;

    const prevGoals = scoreGoalTotal(prevScoreRef.current || "");
    const scored = prevGoals !== null && goals > prevGoals;
    prevScoreRef.current = score;

    if (!scored) return;
    onGoal(match, score);
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    setBurstKey(Date.now());
  }, [displayScore, match, onGoal]);

  useEffect(() => {
    if (burstKey === null) return;
    const timer = window.setTimeout(() => setBurstKey(null), 1300);
    return () => window.clearTimeout(timer);
  }, [burstKey]);

  return (
    <article
      title={match.title || match.event_slug}
      className={`relative flex h-full min-w-0 flex-col overflow-hidden border-2 px-3 py-3 ${
        match.ready
          ? "border-edge/45 bg-edge/[0.07] dark:border-edge-dark/40 dark:bg-edge-dark/[0.08]"
          : "border-ink/12 bg-white/30 dark:border-white/12 dark:bg-white/[0.03]"
      }`}
    >
      {burstKey !== null ? (
        <>
          <GoalConfetti key={burstKey} />
          <div className="pointer-events-none absolute inset-x-0 top-1/2 z-20 -translate-y-1/2 bg-ink/85 px-2 py-2 text-center font-tape text-3xl tracking-[0.12em] text-edge dark:bg-black/85 dark:text-edge-dark">
            ¡GOOOL!
          </div>
        </>
      ) : null}
      <div className="flex items-center justify-between gap-2">
        <span
          className={`chip inline-flex items-center gap-1.5 text-[0.8rem] sm:text-[0.85rem] ${
            live
              ? "text-edge dark:text-edge-dark"
              : "text-muted dark:text-muted-inv"
          }`}
        >
          {live ? (
            <span
              className="inline-block h-2 w-2 bg-edge motion-safe:animate-live dark:bg-edge-dark"
              aria-hidden
            />
          ) : null}
          {status}
        </span>
        {clock ? (
          <span className="meta m-0 shrink-0 tabular-nums">{clock}</span>
        ) : null}
      </div>

      {secondsToStart !== null && !live && !finished ? (
        <p className="meta m-0 mt-2 tabular-nums text-cold dark:text-cold-dark">
          {secondsToStart > 0
            ? `Inicia en ${formatCountdown(secondsToStart)}`
            : "Esperando marcador en vivo"}
        </p>
      ) : null}

      <div className="mt-3 grid grid-cols-[minmax(0,1fr)_auto_minmax(0,1fr)] items-center gap-2">
        <TeamCell
          name={home}
          logo={match.home_logo}
          logoQuery={disambiguateTeamLogoName(home, match)}
          crestKey={`${match.event_slug}:home`}
          align="left"
        />
        <p
          className={`font-tape m-0 px-1 text-2xl tabular-nums tracking-wide text-ink dark:text-ink-inv sm:text-3xl ${
            burstKey !== null ? "text-edge dark:text-edge-dark" : ""
          }`}
        >
          {formatScore(displayScore)}
        </p>
        <TeamCell
          name={away}
          logo={match.away_logo}
          logoQuery={disambiguateTeamLogoName(away, match)}
          crestKey={`${match.event_slug}:away`}
          align="right"
        />
      </div>

      {match.goal_scorer && match.goal_recent ? (
        <p className="meta m-0 mt-2 truncate text-edge dark:text-edge-dark">
          Gol · {match.goal_scorer}
          {match.goal_team ? ` · ${match.goal_team}` : ""}
        </p>
      ) : null}

      <p
        className={`m-0 mt-auto border-t border-ink/8 pt-2 text-sm leading-snug sm:text-base dark:border-white/8 mt-3 ${
          match.ready
            ? "font-semibold text-edge dark:text-edge-dark"
            : "text-muted dark:text-muted-inv"
        }`}
      >
        {statusLine}
      </p>

    </article>
  );
}

function isPlaceholderTeam(name?: string | null): boolean {
  const value = name?.trim().toLowerCase() || "";
  return !value || ["local", "visitante", "home", "away", "tbd", "—", "-"].includes(value);
}

function firstRealTeamName(
  ...candidates: Array<string | null | undefined>
): string | null {
  for (const candidate of candidates) {
    const value = candidate?.trim() || "";
    if (value && !isPlaceholderTeam(value)) return value;
  }
  return null;
}

function teamsFromMatchTitle(title?: string | null): { home?: string; away?: string } {
  if (!title?.trim()) return {};
  // Polymarket: "Home vs. Away — Will … end in a draw?"
  const vsHead =
    title.match(/^(.+?)\s+vs\.?\s+(.+?)(?:\s*[—–|:·]|\s+will\b|$)/i) ||
    title.match(/^(.+?)\s+v\.?\s+(.+?)(?:\s*[—–|:·]|\s+will\b|$)/i);
  if (vsHead) {
    const home = vsHead[1]?.trim();
    const away = vsHead[2]?.trim();
    return {
      home: home && !isPlaceholderTeam(home) ? home : undefined,
      away: away && !isPlaceholderTeam(away) ? away : undefined,
    };
  }
  const head = title.split(/[—–|:·]/u)[0]?.trim() || title.trim();
  const parts = head.split(/\s+(?:vs\.?|v\.?)\s+/i);
  if (parts.length < 2) return {};
  const home = parts[0]?.trim();
  const away = parts[1]?.trim();
  return {
    home: home && !isPlaceholderTeam(home) ? home : undefined,
    away: away && !isPlaceholderTeam(away) ? away : undefined,
  };
}

function preferStickyScore(
  current: string | null | undefined,
  next: string | null | undefined,
  finished: boolean,
): string | null {
  const incoming = next?.trim() || "";
  const held = current?.trim() || "";
  const nextGoals = scoreGoalTotal(incoming);
  const heldGoals = scoreGoalTotal(held);
  // Blank ticks from a slow provider must not wipe a printed scoreline.
  if (nextGoals === null) return held || null;
  if (heldGoals === null) return incoming;
  if (nextGoals >= heldGoals) return incoming;
  // Rare official corrections only accepted once the fixture is finished.
  if (finished) return incoming;
  return held;
}

function preferDisplayTeamName(
  current: string | null | undefined,
  next: string | null | undefined,
): string | null {
  const left = current?.trim() || "";
  const right = next?.trim() || "";
  if (isPlaceholderTeam(left)) return right || null;
  if (!right || left === right) return left || null;
  if (isPlaceholderTeam(right)) return left || null;
  const leftKey = normalizeTeamKey(left);
  const rightKey = normalizeTeamKey(right);
  if (leftKey && rightKey && (leftKey.includes(rightKey) || rightKey.includes(leftKey))) {
    return left.length >= right.length ? left : right;
  }
  // Keep the sticky label when providers disagree — alias flaps used to
  // remount crests every poll (Local→short→full→short).
  return left || right || null;
}

function formatCountdown(totalSeconds: number): string {
  const seconds = Math.max(0, Math.floor(totalSeconds));
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  const rest = seconds % 60;
  if (hours > 0) return `${hours}h ${minutes}m ${rest}s`;
  if (minutes > 0) return `${minutes}m ${rest}s`;
  return `${rest}s`;
}

function GoalConfetti() {
  return (
    <div className="goal-confetti" aria-hidden>
      {CONFETTI_BITS.map((bit) => (
        <span
          key={bit.id}
          className="goal-confetti__bit"
          style={
            {
              "--gc": bit.color,
              "--gx": bit.gx,
              "--gy": bit.gy,
              width: bit.size,
              height: bit.size,
              animationDelay: bit.delay,
            } as CSSProperties
          }
        />
      ))}
    </div>
  );
}

function scoreGoalTotal(score: string): number | null {
  const match = score.match(/(\d+)\s*[-:]\s*(\d+)/);
  if (!match) return null;
  return Number(match[1]) + Number(match[2]);
}

function isMatchFinished(match: SportsWatchMatch): boolean {
  if (match.ended) return true;
  const period = (match.period || "").toLowerCase().replace(/[\s_-]+/g, "");
  if (["ft", "final", "aet", "ended", "finished", "fulltime"].includes(period)) {
    return true;
  }
  const reason = (match.entry_block_reason || "").toLowerCase();
  if (reason.includes("finalizado")) return true;
  // Mirror backend grace: kickoff + 2.5h and no longer live → treat as FT
  // so Gamma-open moneylines do not stick as "POR INICIAR".
  if (match.live || !match.start_time) return false;
  const kickoff = Date.parse(match.start_time);
  if (!Number.isFinite(kickoff)) return false;
  return Date.now() - kickoff >= 2.5 * 60 * 60 * 1000;
}

function formatElapsed(elapsed?: string | null): string | null {
  if (!elapsed?.trim()) return null;
  const value = elapsed.trim();
  if (/^\d{1,3}$/.test(value)) return `${value}:00`;
  return value;
}

function formatGoalAge(seconds: number): string {
  if (seconds < 60) return `${seconds} s`;
  const minutes = Math.floor(seconds / 60);
  const remainder = seconds % 60;
  return remainder > 0 ? `${minutes} min ${remainder} s` : `${minutes} min`;
}

function formatEntryReason(reason?: string | null): string | null {
  if (!reason?.trim()) return null;
  const map: Record<string, string> = {
    "esperando inicio en Polymarket": "Esperando inicio",
    "partido no live": "Fuera de vivo",
    "partido finalizado": "Finalizado",
    "confirmando marcador": "Confirmando gol",
    "sin mercados de goles en Polymarket": "Sin mercados de goles",
    "esperando próximo gol": "Esperando gol",
    "sin línea garantizada": "Sin línea segura",
    "gol fuera de tiempo reglamentario": "Gol fuera de tiempo reglamentario",
    "mercados sin ask": "Sin liquidez",
  };
  if (map[reason]) return map[reason];
  if (reason.startsWith("sin ask en nuevas líneas")) return "Sin liquidez en nuevas líneas";
  if (reason.startsWith("entrada ejecutada")) return reason.replace("entrada ejecutada", "Entrada hecha");
  return reason;
}

/** Live first, then soonest kickoff, then ended. */
function mergeWatchlistBoards(
  items: SportsWatchItem[],
  matches: SportsWatchMatch[],
): SportsWatchMatch[] {
  const byWatchId = new Map<string, SportsWatchMatch>();
  for (const match of matches) {
    for (const id of match.watchlist_ids || []) {
      if (id) byWatchId.set(id, match);
    }
  }
  const merged: SportsWatchMatch[] = [];
  const seenMatchKeys = new Set<string>();
  for (const item of items) {
    const existing = byWatchId.get(item.id);
    const polymarketUrl = polymarketWatchHref(item);
    if (existing) {
      const key = `${existing.event_slug}|${existing.watchlist_ids.join(",")}`;
      if (!seenMatchKeys.has(key)) {
        merged.push({
          ...existing,
          polymarket_url: existing.polymarket_url || polymarketUrl || null,
        });
        seenMatchKeys.add(key);
      }
      continue;
    }
    const slug = (item.slug || extractWatchSlug(item.query) || item.id).trim();
    merged.push({
      watchlist_ids: [item.id],
      event_slug: slug,
      title: titleFromWatchQuery(item.query, slug),
      live: false,
      ended: false,
      entry_block_reason: "esperando inicio en Polymarket",
      polymarket_url: polymarketUrl,
    });
  }
  return merged;
}

function sortWatchlistBoards(matches: SportsWatchMatch[]): SportsWatchMatch[] {
  return matches
    .map((match, index) => ({ match, index }))
    .sort((left, right) => {
      const priorityDelta = watchBoardPriority(left.match) - watchBoardPriority(right.match);
      return priorityDelta || left.index - right.index;
    })
    .map(({ match }) => match);
}

function watchBoardPriority(match: SportsWatchMatch): number {
  if (match.live && !isMatchFinished(match)) return 0;
  if (match.start_time) {
    const kickoff = Date.parse(match.start_time);
    if (Number.isFinite(kickoff) && kickoff <= Date.now()) return 1;
    if (Number.isFinite(kickoff)) return 2;
  }
  return 3;
}

function titleFromWatchQuery(query: string, slug: string): string {
  const trimmed = query.trim();
  if (!looksLikeUrl(trimmed) && !/^[a-z0-9]+(?:-[a-z0-9]+)+$/i.test(trimmed)) {
    return trimmed;
  }
  const parts = slug.split("-").filter((part) => !/^\d{4}$/.test(part) && !/^\d{2}$/.test(part));
  if (parts.length >= 2) {
    return parts
      .slice(-2)
      .map((part) => part.toUpperCase())
      .join(" vs ");
  }
  return slug || trimmed;
}

function TeamCell({
  name,
  logo,
  logoQuery,
  crestKey,
  align,
}: {
  name: string;
  logo?: string | null;
  /** Clearer SportsDB query when the display name is ambiguous (e.g. Santos). */
  logoQuery?: string;
  /** Stable per-match side so home/away crests never share a sticky lock. */
  crestKey: string;
  align: "left" | "right";
}) {
  const lookupName = logoQuery?.trim() || name;
  const disambiguated =
    normalizeTeamKey(lookupName) !== normalizeTeamKey(name);
  return (
    <div
      className={`flex min-w-0 items-center gap-2.5 ${
        align === "right" ? "flex-row-reverse text-right" : ""
      }`}
    >
      <TeamIcon
        name={lookupName}
        crestKey={crestKey}
        // Feed badges for short namesakes (Santos BR vs Santos Laguna) are often wrong.
        logo={disambiguated ? null : logo}
      />
      <span
        className="min-w-0 break-words text-sm font-semibold leading-snug text-ink dark:text-ink-inv sm:text-base"
        title={name}
      >
        {name}
      </span>
    </div>
  );
}

function isUnreliableTeamLogo(url: string | null | undefined): boolean {
  if (!url) return true;
  try {
    const host = new URL(url).hostname.toLowerCase();
    // SofaScore team images often fail as hotlinks in the browser.
    return host === "api.sofascore.com" || host.endsWith(".sofascore.com");
  } catch {
    return true;
  }
}

function teamKeysRelated(left: string, right: string): boolean {
  if (!left || !right) return false;
  if (left === right) return true;
  return left.includes(right) || right.includes(left);
}

const badTeamLogoUrls = new Set<string>();

function TeamIcon({
  name,
  logo,
  crestKey,
}: {
  name?: string | null;
  logo?: string | null;
  crestKey: string;
}) {
  const rawFeed = isUnreliableTeamLogo(logo) ? null : logo ?? null;
  const feedLogo = rawFeed && badTeamLogoUrls.has(rawFeed) ? null : rawFeed;
  const teamKey = normalizeTeamKey(name || "");
  const lockedLogo = useRef<string | null>(null);
  const lockedCrest = useRef<string>("");
  const lockedSource = useRef<"feed" | "sportsdb" | null>(null);
  const lockedTeamKey = useRef<string>("");
  const [displayLogo, setDisplayLogo] = useState<string | null>(null);
  const [lookupBroken, setLookupBroken] = useState(false);
  const [retryToken, setRetryToken] = useState(0);

  // New match side → fresh crest slot (prevents home badge sticking on away).
  if (crestKey && lockedCrest.current && lockedCrest.current !== crestKey) {
    lockedCrest.current = crestKey;
    lockedLogo.current = null;
    lockedSource.current = null;
    lockedTeamKey.current = "";
    if (displayLogo !== null) setDisplayLogo(null);
    if (lookupBroken) setLookupBroken(false);
  } else if (crestKey && !lockedCrest.current) {
    lockedCrest.current = crestKey;
  }

  // Only reset on a truly different club — alias length changes keep the crest.
  if (
    teamKey &&
    lockedTeamKey.current &&
    !teamKeysRelated(lockedTeamKey.current, teamKey)
  ) {
    lockedTeamKey.current = teamKey;
    lockedLogo.current = null;
    lockedSource.current = null;
    if (displayLogo !== null) setDisplayLogo(null);
    if (lookupBroken) setLookupBroken(false);
  } else if (teamKey && !lockedTeamKey.current) {
    lockedTeamKey.current = teamKey;
  }

  // Feed logos win over SportsDB guesses (and may correct a prior wrong lock).
  if (feedLogo && !isPlaceholderTeam(name)) {
    const shouldAdopt =
      !lockedLogo.current ||
      lockedSource.current === "sportsdb" ||
      lockedLogo.current === feedLogo;
    if (shouldAdopt && lockedLogo.current !== feedLogo) {
      lockedLogo.current = feedLogo;
      lockedSource.current = "feed";
      if (displayLogo !== feedLogo) setDisplayLogo(feedLogo);
      if (lookupBroken) setLookupBroken(false);
    }
  }

  useEffect(() => {
    if (!teamKey || isPlaceholderTeam(name) || lookupBroken) return;
    if (lockedLogo.current) {
      setDisplayLogo(lockedLogo.current);
      return;
    }
    const cacheKey = teamKey;
    const cached = teamLogoCache.get(cacheKey);
    if (cached) {
      lockedLogo.current = cached;
      lockedSource.current = "sportsdb";
      setDisplayLogo(cached);
      return;
    }
    if (cached === null) {
      teamLogoCache.delete(cacheKey);
      teamLogoRequests.delete(cacheKey);
    }
    let cancelled = false;
    const pending = teamLogoRequests.get(cacheKey);
    const request = pending ?? fetchTeamLogo(name || teamKey);
    teamLogoRequests.set(cacheKey, request);
    void request.then((value) => {
      teamLogoCache.set(cacheKey, value);
      if (cancelled) return;
      if (value && !badTeamLogoUrls.has(value)) {
        if (!lockedLogo.current) {
          lockedLogo.current = value;
          lockedSource.current = "sportsdb";
        }
        setDisplayLogo(lockedLogo.current);
      } else if (!lockedLogo.current) {
        setLookupBroken(true);
      }
    });
    return () => {
      cancelled = true;
    };
  }, [lookupBroken, name, retryToken, teamKey]);

  const shown = lockedLogo.current || displayLogo;

  return (
    <span className="inline-flex h-7 w-7 shrink-0 items-center justify-center overflow-hidden sm:h-8 sm:w-8">
      {shown && !lookupBroken ? (
        <img
          src={shown}
          alt=""
          className="h-full w-full object-contain"
          draggable={false}
          onError={() => {
            badTeamLogoUrls.add(shown);
            if (lockedLogo.current === shown) {
              lockedLogo.current = null;
              lockedSource.current = null;
            }
            setDisplayLogo(null);
            teamLogoCache.delete(teamKey);
            teamLogoRequests.delete(teamKey);
            setRetryToken((token) => {
              if (token >= 1) {
                setLookupBroken(true);
                return token;
              }
              return token + 1;
            });
          }}
        />
      ) : (
        <span className="inline-flex h-full w-full items-center justify-center border-2 border-cold/25 text-cold dark:border-cold-dark/25 dark:text-cold-dark">
          <Shield size={14} strokeWidth={1.5} aria-hidden />
        </span>
      )}
    </span>
  );
}

function extractWatchSlug(value: string): string | null {
  const trimmed = value.trim();
  if (!trimmed) return null;
  // Free-text match names are not Polymarket slugs.
  if (!looksLikeUrl(trimmed) && /\s/.test(trimmed)) return null;
  const slug = shortSlug(trimmed).toLowerCase();
  return slug || null;
}

function findDuplicateWatchItem(
  query: string,
  items: SportsWatchItem[],
): SportsWatchItem | undefined {
  const normalized = query.trim().replace(/\s+/g, " ").toLowerCase();
  if (!normalized) return undefined;
  const slug = extractWatchSlug(query);
  return items.find((item) => {
    const existingQuery = item.query.trim().replace(/\s+/g, " ").toLowerCase();
    if (existingQuery === normalized) return true;
    const existingSlug =
      (item.slug || "").trim().toLowerCase() || extractWatchSlug(item.query);
    return Boolean(slug && existingSlug && slug === existingSlug);
  });
}

function matchForWatchItem(
  item: SportsWatchItem,
  matches: SportsWatchMatch[],
): SportsWatchMatch | undefined {
  const byId = matches.find((match) => match.watchlist_ids.includes(item.id));
  if (byId) return byId;
  const slug = (item.slug || shortSlug(item.query) || "").trim().toLowerCase();
  if (!slug) return undefined;
  return matches.find((match) => match.event_slug.trim().toLowerCase() === slug);
}

function matchDisplayName(match: SportsWatchMatch): string | null {
  const home = match.home_team?.trim();
  const away = match.away_team?.trim();
  if (home && away) return `${home} vs ${away}`;
  const title = match.title?.trim();
  if (!title) return null;
  // Prefer the "A vs B" fragment when Polymarket titles are longer market questions.
  const vsMatch = title.match(/^(.+?\s+vs\.?\s+.+?)(?:\s*[·|:—-]|\s+\d|$)/i);
  return vsMatch?.[1]?.trim() || title;
}

function watchLabel(item: SportsWatchItem, match?: SportsWatchMatch): string {
  const fromMatch = match ? matchDisplayName(match) : null;
  if (fromMatch) return fromMatch;
  if (!looksLikeUrl(item.query) && !item.query.includes("/") && item.query.trim()) {
    return item.query.trim();
  }
  if (item.slug?.trim()) return humanizeSlug(item.slug);
  return humanizeQuery(item.query);
}

function humanizeQuery(query: string): string {
  const trimmed = query.trim();
  if (!trimmed) return "Partido";
  if (looksLikeUrl(trimmed) || trimmed.includes("/")) {
    return humanizeSlug(shortSlug(trimmed) || trimmed);
  }
  return trimmed;
}

function humanizeSlug(slug: string): string {
  const base = shortSlug(slug) || slug.trim();
  const cleaned = base
    .replace(/[-_]+/g, " ")
    .replace(/\b\d{4}([-/]\d{2}){1,2}\b/g, "")
    .replace(/\s+/g, " ")
    .trim();
  if (!cleaned) return base;
  return cleaned.replace(/\b\w/g, (ch) => ch.toUpperCase());
}

function shortSlug(value: string): string {
  const trimmed = value.trim().replace(/\/+$/, "");
  if (!trimmed) return "";
  try {
    if (looksLikeUrl(trimmed)) {
      const path = new URL(trimmed).pathname.replace(/\/+$/, "");
      const parts = path.split("/").filter(Boolean);
      return parts[parts.length - 1] ?? "";
    }
  } catch {
    /* fall through */
  }
  const parts = trimmed.split("/").filter(Boolean);
  return parts[parts.length - 1] ?? trimmed;
}

function looksLikeUrl(value: string): boolean {
  return /^https?:\/\//i.test(value);
}

/** Build an openable Polymarket URL from a watchlist query or slug. */
function polymarketWatchHref(item: SportsWatchItem): string | null {
  const query = item.query.trim();
  if (looksLikeUrl(query)) {
    return polymarketEventHref(query);
  }
  return polymarketEventHref(query, item.slug);
}

function formatScore(score?: string | null): string {
  if (!score?.trim()) return "—";
  return score.replace(/\s*-\s*/, " – ");
}

function displayPeriod(period?: string | null, elapsed?: string | null): string | null {
  const normalized = period?.trim().toLowerCase().replace(/[\s-]+/g, "_") ?? "";
  if (["ft", "final", "aet", "ended", "finished", "full_time", "fulltime"].includes(normalized)) {
    return "FT";
  }
  if (["1st_half", "first_half", "1h"].includes(normalized)) return "1H";
  if (["2nd_half", "second_half", "2h"].includes(normalized)) return "2H";
  if (["halftime", "half_time", "ht"].includes(normalized)) return "HT";
  if (["inprogress", "in_progress", "live", "running", "started"].includes(normalized)) {
    const minutes = Number.parseInt(elapsed?.split(":")[0] ?? "", 10);
    if (Number.isFinite(minutes)) return minutes <= 45 ? "1H" : "2H";
    return null;
  }
  return period?.trim() || null;
}

const PERIOD_ORDER: Record<string, number> = {
  "1H": 1,
  HT: 2,
  "2H": 3,
  FT: 4,
};

function monotonicPeriod(previous: string | null, incoming: string): string {
  if (!previous) return incoming;
  const previousOrder = PERIOD_ORDER[previous];
  const incomingOrder = PERIOD_ORDER[incoming];
  if (previousOrder !== undefined && incomingOrder === undefined) return previous;
  if (
    previousOrder !== undefined &&
    incomingOrder !== undefined &&
    incomingOrder < previousOrder
  ) {
    return previous;
  }
  return incoming;
}

function elapsedClockSeconds(value?: string | null): number | null {
  const match = value?.match(/^(\d{1,3})(?::(\d{1,2}))?$/);
  if (!match) return null;
  return Number(match[1]) * 60 + Number(match[2] || 0);
}

const teamLogoCache = new Map<string, string | null>();
const teamLogoRequests = new Map<string, Promise<string | null>>();

const TEAM_LOGO_ALIASES: Record<string, string[]> = {
  "ajax amsterdam": ["Ajax", "AFC Ajax"],
  ajax: ["Ajax", "AFC Ajax"],
  "feyenoord rotterdam": ["Feyenoord"],
  feyenoord: ["Feyenoord"],
  "fc volendam": ["Volendam"],
  volendam: ["Volendam"],
  atalanta: ["Atalanta"],
  "atalanta bc": ["Atalanta"],
  "la serena": ["Deportes La Serena", "La Serena"],
  "deportes la serena": ["Deportes La Serena", "La Serena"],
  "o higgins": ["O Higgins", "O'Higgins", "CD O'Higgins"],
  ohiggins: ["O Higgins", "O'Higgins"],
  "stade rennais": ["Rennes", "Stade Rennais FC", "Rennais"],
  "stade rennais fc": ["Rennes", "Stade Rennais"],
  rennais: ["Rennes"],
  rennes: ["Rennes", "Stade Rennais"],
  galatasaray: ["Galatasaray"],
  "galatasaray sk": ["Galatasaray"],
  // Mexican club — bare "Santos" otherwise resolves to Santos FC (Brazil).
  "santos laguna": ["Santos Laguna", "Club Santos Laguna"],
  "club santos laguna": ["Santos Laguna", "Club Santos Laguna"],
  "cf america": ["Club America", "Club América"],
  "club america": ["Club America", "Club América"],
  // Denmark / Norway — SportsDB uses short catalogue names.
  "odense boldklub": ["Odense BK", "OB", "Odense"],
  "odense bk": ["Odense BK", "OB"],
  odense: ["Odense BK"],
  "sonderjyske fodbold": ["Sonderjyske", "Sønderjyske", "SonderjyskE"],
  sonderjyske: ["Sonderjyske", "Sønderjyske", "SonderjyskE"],
  "soenderjyske fodbold": ["Sonderjyske", "Sønderjyske"],
  soenderjyske: ["Sonderjyske", "Sønderjyske"],
  ranheim: ["Ranheim"],
  "fk haugesund": ["Haugesund", "FK Haugesund"],
  haugesund: ["Haugesund", "FK Haugesund"],
};

/** Expand short/ambiguous team labels using the match title/slug context. */
function disambiguateTeamLogoName(teamName: string, match: SportsWatchMatch): string {
  const name = teamName.trim();
  if (!name) return name;
  const key = normalizeTeamKey(name);
  const haystack = normalizeTeamKey(
    [match.title, match.event_slug, match.home_team, match.away_team]
      .filter(Boolean)
      .join(" "),
  );
  if (key === "santos" || key === "club santos" || key === "santos fc") {
    if (haystack.includes("laguna")) return "Santos Laguna";
  }
  if (key === "america" || key === "cf america" || key === "club america") {
    if (
      haystack.includes("laguna") ||
      haystack.includes("santos") ||
      haystack.includes("mexico") ||
      haystack.includes("liga mx")
    ) {
      return "Club America";
    }
  }
  return name;
}

type SportsDbTeam = {
  strTeam?: string | null;
  strAlternate?: string | null;
  strBadge?: string | null;
  strTeamBadge?: string | null;
  strLogo?: string | null;
  strSport?: string | null;
  strGender?: string | null;
};

function normalizeTeamKey(value: string): string {
  return value
    .normalize("NFD")
    .replace(/[\u0300-\u036f]/g, "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, " ")
    .trim();
}

/** Soft token match for near-spellings like rennais ↔ rennes. */
function tokensLooselyMatch(a: string, b: string): boolean {
  if (a === b) return true;
  if (a.length < 4 || b.length < 4) return false;
  if (a.includes(b) || b.includes(a)) return true;
  const shorter = a.length <= b.length ? a : b;
  const longer = a.length <= b.length ? b : a;
  // Allow one-letter stem drift in the last 3 chars.
  if (longer.startsWith(shorter.slice(0, -1)) && Math.abs(a.length - b.length) <= 2) {
    return true;
  }
  return false;
}

function asciiFold(value: string): string {
  return value.normalize("NFD").replace(/[\u0300-\u036f]/g, "");
}

function teamBadgeUrl(team: SportsDbTeam): string | null {
  const badge =
    team.strBadge?.trim() ||
    team.strTeamBadge?.trim() ||
    team.strLogo?.trim() ||
    null;
  return badge || null;
}

function teamSearchQueries(name: string): string[] {
  const trimmed = name.trim().replace(/[’‘‛]/g, "'");
  // Drop legal prefixes/suffixes that make SportsDB miss (CSD Xelajú MC, Aurora F.C.).
  const cleaned = trimmed
    .replace(/\bF\.?\s*C\.?\b/gi, " ")
    .replace(
      /\b(?:FC|FK|CF|CSD|CSC|SCU|AFC|AC|BC|BK|SC|SV|BV|CD|CA|IL|IF|SK|MC|Club|Stade|Sporting|Real|Boldklub|Fodbold|Fotball)\b/gi,
      " ",
    )
    .replace(/\bde\s+la\b/gi, " ")
    .replace(/\s+/g, " ")
    .trim();
  const key = normalizeTeamKey(trimmed);
  const aliases = TEAM_LOGO_ALIASES[key] ?? [];
  const words = cleaned.split(/\s+/).filter(Boolean);
  // Only search the last word when the cleaned name is a single token —
  // bare "Rovers" / "United" pulls the wrong crest.
  const lastWord = words.length === 1 ? words[0] : "";
  const folded = [trimmed, cleaned].map(asciiFold);
  const apostropheVariants = [
    trimmed.replace(/'/g, " "),
    trimmed.replace(/'/g, ""),
    cleaned.replace(/'/g, " "),
    cleaned.replace(/'/g, ""),
  ];
  const queries = [...aliases, cleaned, trimmed, ...folded, lastWord, ...apostropheVariants]
    .map((item) => item.replace(/\s+/g, " ").trim())
    .filter((item) => item.length >= 3);
  return [...new Set(queries)];
}

function pickTeamBadge(teams: SportsDbTeam[], wanted: string): string | null {
  const wantedKey = normalizeTeamKey(wanted);
  const wantedTokens = wantedKey.split(/\s+/).filter((token) => token.length >= 3);
  const soccer = teams.filter(
    (team) => !team.strSport || /soccer|football/i.test(team.strSport),
  );
  const males = soccer.filter((team) => !team.strGender || /^male$/i.test(team.strGender));
  const pool = (males.length ? males : soccer.length ? soccer : teams);
  const scored = pool
    .map((team) => {
      const badge = teamBadgeUrl(team);
      if (!badge) return null;
      const names = [team.strTeam, team.strAlternate]
        .filter(Boolean)
        .flatMap((value) => String(value).split(","))
        .map((value) => normalizeTeamKey(value));
      let score = 0;
      for (const candidate of names) {
        const candidateTokens = candidate.split(/\s+/).filter((token) => token.length >= 3);
        if (candidate === wantedKey) score = Math.max(score, 100);
        else if (candidate.endsWith(` ${wantedKey}`) || wantedKey.endsWith(` ${candidate}`)) {
          score = Math.max(score, 90);
        } else if (
          wantedTokens.length >= 2 &&
          wantedTokens.every((token) =>
            candidateTokens.some((other) => tokensLooselyMatch(token, other)),
          )
        ) {
          score = Math.max(score, 95);
        } else if (candidate.startsWith(wantedKey) || wantedKey.startsWith(candidate)) {
          // Bare "Santos" must not outrank "Santos Laguna".
          if (wantedTokens.length >= 2 && candidateTokens.length < wantedTokens.length) {
            score = Math.max(score, 35);
          } else if (wantedTokens.length === 1 && candidateTokens.length >= 2) {
            // Single-token query matching a longer club name is weak.
            score = Math.max(score, 60);
          } else {
            score = Math.max(score, 80);
          }
        } else if (candidate.includes(wantedKey) || wantedKey.includes(candidate)) {
          if (wantedTokens.length >= 2 && candidateTokens.length < wantedTokens.length) {
            score = Math.max(score, 30);
          } else {
            score = Math.max(score, 55);
          }
        }
        // No loose single-token overlap — that assigned wrong crests (Rovers, United…).
      }
      return { badge, score };
    })
    .filter((row): row is { badge: string; score: number } => Boolean(row));
  scored.sort((a, b) => b.score - a.score);
  // Require a strong match; better an empty shield than the wrong club.
  return scored[0] && scored[0].score >= 80 ? scored[0].badge : null;
}

async function fetchTeamLogo(name: string): Promise<string | null> {
  const wantedKey = normalizeTeamKey(name);
  for (const query of teamSearchQueries(name)) {
    try {
      const response = await fetch(
        `https://www.thesportsdb.com/api/v1/json/3/searchteams.php?t=${encodeURIComponent(query)}`,
      );
      if (!response.ok) continue;
      const payload = (await response.json()) as {
        teams?: SportsDbTeam[] | null;
      };
      // Score against both the search query and the original display name.
      const badge =
        pickTeamBadge(payload.teams ?? [], name) ||
        pickTeamBadge(payload.teams ?? [], query) ||
        pickTeamBadge(payload.teams ?? [], wantedKey);
      if (badge) return badge;
    } catch {
      /* try next query */
    }
  }
  return null;
}
