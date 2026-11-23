"""Does the model's probability match reality? Calibration and filter audit.

Three steps, all read-only against the bot (GET only) and Polymarket's public
Gamma API. Nothing here places an order or touches the paper engine.

    collect   snapshot the live signals (run it repeatedly, or with --loop)
    resolve   look up which outcome won for markets whose day has passed
    report    join both and print calibration, lane, hour and filter tables

Data lives outside the repo: %LOCALAPPDATA%\\weather-trader\\analysis\\
(signals.jsonl, resolutions.jsonl). Aggregates only; no secrets are read.

Usage (from backend/):
    $env:PYTHONPATH = "src"
    .venv\\Scripts\\python tools\\analyze_performance.py collect --loop 300
    .venv\\Scripts\\python tools\\analyze_performance.py resolve
    .venv\\Scripts\\python tools\\analyze_performance.py report
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

from weather_trader.analysis.performance import (
    GroupStats,
    Outcome,
    bin_shape,
    brier,
    by_reason,
    dedupe_hourly,
    group_by,
    hour_bucket,
    join_outcomes,
    lane_of,
    local_hour,
    near_misses,
    paired_brier,
    parse_time,
    reliability,
    resolution_from_payload,
    summarize,
)
from weather_trader.analysis.decision_journal import PaperDecisionJournal, SIGNAL_FIELDS

TIMEOUT = 20.0
HEADERS = {"Accept": "application/json", "User-Agent": "weather-trader-analysis/1.0"}
GAMMA = "https://gamma-api.polymarket.com"
def data_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    root = Path(base) if base else Path.home() / ".local" / "share"
    path = root / "weather-trader" / "analysis"
    path.mkdir(parents=True, exist_ok=True)
    return path


def fetch(url: str) -> object:
    request = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return json.load(response)


def read_jsonl(path: Path) -> Iterator[dict[str, object]]:
    if not path.exists():
        return
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue  # a torn last line from an interrupted write
            if isinstance(row, dict):
                yield row


def read_signals(args: argparse.Namespace) -> Iterator[dict[str, object]]:
    directory = data_dir()
    journal = PaperDecisionJournal(args.journal or directory.parent / "paper-audit.sqlite3")
    for rows in (read_jsonl(directory / "signals.jsonl"), journal.read_signals()):
        for row in rows:
            if args.revision and row.get("runtime_revision") != args.revision:
                continue
            yield row


def append_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    if not rows:
        return
    with path.open("a", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def market_timezones(api: str) -> dict[str, str]:
    """market_id -> station timezone, from the discovery endpoint (3-day window)."""
    today = datetime.now(UTC).date()
    zones: dict[str, str] = {}
    for offset in (-1, 0, 1):
        day = (today + timedelta(days=offset)).isoformat()
        try:
            markets = fetch(f"{api}/v1/markets?local_date={day}")
        except (urllib.error.URLError, TimeoutError, ValueError):
            continue
        if not isinstance(markets, list):
            continue
        for market in markets:
            spec = market.get("resolution_spec") if isinstance(market, dict) else None
            if isinstance(spec, dict) and spec.get("timezone"):
                zones[str(market.get("market_id"))] = str(spec["timezone"])
    return zones


def cmd_collect(args: argparse.Namespace) -> int:
    path = data_dir() / "signals.jsonl"
    last_seen: dict[str, datetime] = {}
    for row in read_jsonl(path):
        moment = parse_time(row.get("generated_at"))
        if moment is not None:
            last_seen[str(row.get("token_id"))] = moment
    while True:
        try:
            signals = fetch(f"{args.api}/v1/paper/signals")
        except (urllib.error.URLError, TimeoutError, ValueError) as error:
            print(f"[{datetime.now():%H:%M:%S}] sin conexión con el bot: {error}", file=sys.stderr)
            signals = []
        stored: list[dict[str, object]] = []
        if isinstance(signals, list) and signals:
            zones = market_timezones(args.api)
            for signal in signals:
                moment = parse_time(signal.get("generated_at"))
                token = str(signal.get("token_id"))
                if moment is None:
                    continue
                previous = last_seen.get(token)
                if previous is not None and (moment - previous).total_seconds() < args.min_gap:
                    continue
                row = {key: signal.get(key) for key in SIGNAL_FIELDS}
                row["tz"] = row["tz"] or zones.get(str(signal.get("market_id")))
                stored.append(row)
                last_seen[token] = moment
        append_jsonl(path, stored)
        print(f"[{datetime.now():%H:%M:%S}] guardadas {len(stored)} señales nuevas")
        if not args.loop:
            return 0
        time.sleep(args.loop)


def cmd_resolve(args: argparse.Namespace) -> int:
    directory = data_dir()
    cutoff = (datetime.now(UTC) - timedelta(days=1)).date().isoformat()
    wanted = {
        str(row["market_id"])
        for row in read_signals(args)
        if str(row.get("target_date") or "9999") <= cutoff
    }
    path = directory / "resolutions.jsonl"
    known = {str(row.get("market_id")): row for row in read_jsonl(path)}
    retry_after = datetime.now(UTC) - timedelta(hours=6)
    todo = []
    for market_id in sorted(wanted):
        row = known.get(market_id)
        if row is None:
            todo.append(market_id)
        elif not row.get("winner"):
            fetched = parse_time(row.get("fetched_at"))
            if fetched is None or fetched < retry_after:
                todo.append(market_id)
    todo = todo[: args.max]
    resolved = 0
    failed = 0
    rows: list[dict[str, object]] = []
    for market_id in todo:
        try:
            payload = fetch(f"{GAMMA}/markets/{market_id}")
        except (urllib.error.URLError, TimeoutError, ValueError):
            failed += 1
            continue
        result = resolution_from_payload(payload) if isinstance(payload, dict) else None
        rows.append(
            {
                "market_id": market_id,
                "winner": result["winner"] if result else None,
                "fetched_at": datetime.now(UTC).isoformat(),
            }
        )
        resolved += 1 if result else 0
        time.sleep(0.05)
    append_jsonl(path, rows)
    print(
        f"candidatos {len(wanted)} (día ya terminado); consultados {len(rows)}; "
        f"{resolved} con resultado final; {failed} consultas fallidas"
    )
    return 0


def pct(value: float | None, digits: int = 1) -> str:
    return "—" if value is None else f"{value * 100:.{digits}f}%"


def print_table(title: str, stats: list[GroupStats], min_n: int) -> None:
    print(f"\n## {title}")
    rows = [item for item in stats if item.n >= min_n]
    if not rows:
        print(f"  (ningún grupo con al menos {min_n} señales)")
        return
    print(f"  {'grupo':<42}{'n':>6}{'eventos':>8}{'dijo':>8}{'acertó':>8}{'IC aprox.':>16}{'dif':>8}{'ROI*':>9}")
    for item in rows:
        interval = f"{item.low * 100:.0f}-{item.high * 100:.0f}%"
        print(
            f"  {item.label[:41]:<42}{item.n:>6}{item.weather_events:>8}{pct(item.mean_probability):>8}"
            f"{pct(item.hit_rate):>8}{interval:>16}{item.gap * 100:>+7.1f}%{pct(item.roi):>9}"
        )
    hidden = len(stats) - len(rows)
    if hidden:
        print(f"  ({hidden} grupos con menos de {min_n} señales omitidos)")


def cmd_report(args: argparse.Namespace) -> int:
    directory = data_dir()
    signals = list(read_signals(args))
    winners = {
        str(row["market_id"]): str(row["winner"])
        for row in read_jsonl(directory / "resolutions.jsonl")
        if row.get("winner")
    }
    deduped = dedupe_hourly(signals)
    every_side = join_outcomes(deduped, winners)
    # Yes and No of one bin are complementary: counting both would double-count
    # the same event and pin every grouped table near 50%. Keep the side the
    # model actually favours, which is the only one the bot would ever buy.
    outcomes = every_side if args.both_sides else [i for i in every_side if i.probability >= 0.5]
    markets = {str(item.row.get("market_id")) for item in outcomes}
    print("# Calibración y auditoría de filtros")
    print(f"señales guardadas: {len(signals)} · una por ficha y hora: {len(deduped)}")
    scope = "ambos lados" if args.both_sides else "sólo el lado que el modelo favorece (≥50%)"
    print(f"con resultado final: {len(outcomes)} señales en {len(markets)} mercados ({scope})")
    if not outcomes:
        print("\nTodavía no hay mercados resueltos. Corre `collect` unos días y luego `resolve`.")
        return 0
    if len(markets) < args.min_markets:
        print(
            f"\nAVISO: sólo {len(markets)} mercados resueltos (< {args.min_markets}). Las tablas "
            "son orientativas; mira el intervalo de confianza antes de concluir nada."
        )
    score = brier(outcomes)
    print(f"Brier global: {score:.4f}  (0 = perfecto; 0.25 = no sabe nada)")
    for field, label in (("raw_model_probability", "probabilidad bruta"),
                         ("market_mid_probability", "precio medio del libro")):
        scores = paired_brier(outcomes, field)
        if scores is not None:
            count, model, baseline = scores
            print(f"Brier en {count} señales comparables: calibrado {model:.4f} / {label} {baseline:.4f}")
    print(
        "* ROI = ganancia por dólar arriesgado comprando al precio guardado y esperando el pago, "
        "con comisión. 'dif' = acertó − dijo (negativo = el modelo se pasó de confiado)."
    )

    def side(item: Outcome) -> str:
        return str(item.row.get("outcome"))

    candidates = [item for item in outcomes if (item.per_share_pnl is not None)]
    positive = [
        item
        for item in candidates
        if (value := item.row.get("net_edge")) is not None and float(str(value)) > 0
    ]
    allowed = [item for item in outcomes if item.row.get("allowed") is True]
    print_table("Calibración global (probabilidad que dijo el modelo)", reliability(outcomes), 1)
    print_table(
        "Sólo señales con margen neto > 0",
        reliability(positive) if positive else [],
        args.min_n,
    )
    if allowed:
        print_table("Sólo señales autorizadas por el bot", [summarize("autorizadas", allowed)], 1)
    else:
        print("\n## Sólo señales autorizadas por el bot\n  (ninguna autorizada con resultado todavía)")
    print_table(
        "Forma del rango × lado",
        group_by(outcomes, lambda i: f"{bin_shape(str(i.row.get('title')))} · {side(i)}"),
        args.min_n,
    )
    print_table(
        "Máxima o mínima", group_by(outcomes, lambda i: lane_of(str(i.row.get("title")))), args.min_n
    )
    print_table(
        "Hora local de la estación al emitir la señal",
        group_by(
            outcomes,
            lambda i: hour_bucket(local_hour(i.row.get("generated_at"), i.row.get("tz"))),
        ),
        args.min_n,
    )
    print_table(
        "Estación (peor calibradas primero)",
        sorted(
            group_by(outcomes, lambda i: str(i.row.get("station_id"))), key=lambda s: s.gap
        ),
        args.min_n,
    )
    print_table(
        "Qué hizo lo que cada filtro bloqueó (acertó alto = el filtro cuesta dinero)",
        by_reason(candidates),
        args.min_n,
    )
    journal = PaperDecisionJournal(args.journal or directory.parent / "paper-audit.sqlite3")
    trades = list(journal.read_trades()) if not args.revision else []
    if not trades and not args.revision:
        try:
            trades = fetch(f"{args.api}/v1/paper/trades")
        except (urllib.error.URLError, TimeoutError, ValueError):
            trades = None
    if isinstance(trades, list) and trades:
        wins = sum(1 for t in trades if float(str(t.get("pnl", 0))) > 0)
        total = sum(float(str(t.get("pnl", 0))) for t in trades)
        print(f"\n## Operaciones paper cerradas: {len(trades)} · {wins} ganadas · P&L {total:+.2f}")
    return 0


def cmd_funnel(args: argparse.Namespace) -> int:
    """Which gates stand between a positive-edge signal and a bet?"""
    directory = data_dir()
    rows = dedupe_hourly(read_signals(args))
    winners = {
        str(row["market_id"]): str(row["winner"])
        for row in read_jsonl(directory / "resolutions.jsonl")
        if row.get("winner")
    }
    groups = near_misses(rows, max_blockers=args.max_blockers)
    allowed = sum(1 for row in rows if row.get("allowed") is True)
    print("# Embudo: qué frena a las señales con margen positivo")
    print(f"señales (una por ficha y hora): {len(rows)} · autorizadas: {allowed}")
    total = sum(len(items) for items in groups.values())
    print(
        f"casi-entradas (lado favorito, margen > 0, a lo sumo {args.max_blockers} "
        f"filtros en contra): {total} en {len(groups)} combinaciones"
    )
    if not groups:
        print("\nNo hay casi-entradas con esos criterios (prueba --max-blockers 3).")
        return 0
    print(f"\n  {'filtro(s) que la frenan':<62}{'n':>5}{'mercados':>9}{'resueltas':>10}{'acertó':>8}{'ROI*':>9}")
    for signature, items in list(groups.items())[: args.top]:
        resolved = join_outcomes(items, winners)
        stats = summarize("x", resolved) if resolved else None
        label = " + ".join(signature)
        markets = len({str(row.get("market_id")) for row in items})
        print(
            f"  {label[:61]:<62}{len(items):>5}{markets:>9}{len(resolved):>10}"
            f"{pct(stats.hit_rate) if stats else '—':>8}{pct(stats.roi) if stats else '—':>9}"
        )
    print(
        "\n* Con pocas 'resueltas' no concluyas nada: un filtro sólo es candidato a relajarse "
        "si, con decenas de casos resueltos, acierta tanto como promete (mira `report`)."
    )
    return 0


def main() -> int:
    # Windows consoles default to cp1252, which cannot print the report's symbols.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--api", default="http://127.0.0.1:8080")
    parser.add_argument("--journal", type=Path, help="ruta del registro SQLite si se usa otro DataDir")
    parser.add_argument("--revision", help="filtra señales por revisión de código/perfil")
    sub = parser.add_subparsers(dest="command", required=True)
    collect = sub.add_parser("collect")
    collect.add_argument("--loop", type=int, default=0, help="repetir cada N segundos (0 = una vez)")
    collect.add_argument("--min-gap", type=int, default=1800, help="segundos mínimos entre dos filas del mismo token")
    resolve = sub.add_parser("resolve")
    resolve.add_argument("--max", type=int, default=400)
    funnel = sub.add_parser("funnel")
    funnel.add_argument("--max-blockers", type=int, default=2)
    funnel.add_argument("--top", type=int, default=15)
    report = sub.add_parser("report")
    report.add_argument("--min-n", type=int, default=5, help="oculta grupos con menos señales")
    report.add_argument("--min-markets", type=int, default=30)
    report.add_argument("--both-sides", action="store_true", help="incluye también el lado que el modelo ve poco probable")
    args = parser.parse_args()
    return {"collect": cmd_collect, "resolve": cmd_resolve, "report": cmd_report, "funnel": cmd_funnel}[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
