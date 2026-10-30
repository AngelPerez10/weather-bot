import argparse
import importlib.util
import io
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

_PATH = Path(__file__).resolve().parents[1] / "tools" / "probe_origin_metar_latency.py"
_SPEC = importlib.util.spec_from_file_location("probe_origin_metar_latency", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
probe = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = probe
_SPEC.loader.exec_module(probe)

NOW = datetime(2026, 10, 30, 15, 40, tzinfo=UTC)


def test_extracts_every_metar_and_ignores_tafs() -> None:
    body = (
        "RCSS,2026,10,30,15,00,METAR RCSS 301500Z 11004KT 9999 28/25 Q1002 RMK T02830251=\n"
        "RCSS,2026,10,30,15,30,METAR RCSS 301530Z 11004KT 9999 29/25 Q1002=\n"
        "TAF RCSS 301100Z 3012/3112 09010KT 9999 FEW020=\n"
        "<td>SPECI RCSS 301535Z 11004KT 9999 30/25 Q1002</td>"
    )

    reports = probe.extract_metars(body, "rcss", NOW)

    by_time = {r.observed_at: r for r in reports}
    assert sorted(by_time) == [
        datetime(2026, 10, 30, 15, 0, tzinfo=UTC),
        datetime(2026, 10, 30, 15, 30, tzinfo=UTC),
        datetime(2026, 10, 30, 15, 35, tzinfo=UTC),
    ]
    # The tenths group wins, exactly as in the bot's own METAR decoding.
    assert by_time[datetime(2026, 10, 30, 15, 0, tzinfo=UTC)].temperature_c == "28.3"
    assert by_time[datetime(2026, 10, 30, 15, 35, tzinfo=UTC)].raw.startswith("SPECI")


def test_report_day_after_today_belongs_to_previous_month() -> None:
    first_of_month = datetime(2026, 11, 1, 0, 10, tzinfo=UTC)

    assert probe.report_time(31, 23, 50, first_of_month) == datetime(
        2026, 10, 31, 23, 50, tzinfo=UTC
    )
    assert probe.report_time(1, 0, 0, first_of_month) == datetime(2026, 11, 1, 0, 0, tzinfo=UTC)


async def test_text_source_substitutes_template_and_parses_body() -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return httpx.Response(200, text="METAR LTAC 301520Z 24008KT CAVOK 14/03 Q1021=")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    fetch = probe.text_source("https://origin.test/metar?id={icao}&from={begin}", client)

    reports = await fetch(["LTAC"])

    assert requested[0].startswith("https://origin.test/metar?id=LTAC&from=")
    assert len(reports) == 1 and reports[0].temperature_c == "14"
    await client.aclose()


def test_recorder_writes_each_report_once_per_source() -> None:
    out = io.StringIO()
    recorder = probe.Recorder(out)
    report = probe.Report("RCSS", datetime(2026, 10, 30, 15, 30, 20, tzinfo=UTC), "29", "x")

    assert recorder.record("tgftp", [report], NOW, 3) == 1
    assert recorder.record("tgftp", [report], NOW + timedelta(seconds=3), 3) == 0
    assert recorder.record("awc", [report], NOW + timedelta(seconds=9), 10) == 1

    rows = [json.loads(line) for line in out.getvalue().splitlines()]
    assert [row["source"] for row in rows] == ["tgftp", "awc"]
    # Keyed to the minute, so feeds that stamp seconds differently still match.
    assert rows[0]["observed_at"] == "2026-10-30T15:30:00+00:00"


async def test_first_poll_only_warms_up_and_records_nothing() -> None:
    out = io.StringIO()
    recorder = probe.Recorder(out)
    calls = 0
    old = probe.Report("RCSS", datetime(2026, 10, 30, 15, 0, tzinfo=UTC), "28", None)
    new = probe.Report("RCSS", datetime(2026, 10, 30, 15, 30, tzinfo=UTC), "29", None)

    async def fetch(stations: list[str]) -> list[object]:
        nonlocal calls
        calls += 1
        return [old] if calls == 1 else [old, new]

    deadline = datetime.now(UTC) + timedelta(seconds=0.05)
    await probe.poll_source("tgftp", fetch, ["RCSS"], 0.01, recorder, deadline)

    rows = [json.loads(line) for line in out.getvalue().splitlines()]
    # The report already published at start-up was not *first seen* by us.
    assert [row["observed_at"] for row in rows] == ["2026-10-30T15:30:00+00:00"]


def _sighting(source: str, seen_after: int, minute: int = 30) -> object:
    observed = datetime(2026, 10, 30, 15, minute, tzinfo=UTC)
    return probe.Sighting(source, "RCSS", observed, observed + timedelta(seconds=seen_after), 3)


def test_summary_measures_delay_lead_and_first_place() -> None:
    sightings = [_sighting("tgftp", 220), _sighting("origin", 50), _sighting("awc", 240)]

    summary = probe.summarize_sources(sightings)

    assert summary["origin"]["delays"] == [50.0]
    assert summary["origin"]["leads"] == [170.0]
    assert summary["origin"]["wins"] == 1
    assert summary["tgftp"]["wins"] == 0
    assert summary["awc"]["leads"] == [-20.0]


def test_reference_comparison_uses_latest_report_before_the_buy() -> None:
    sightings = [
        _sighting("tgftp", 220, minute=0),
        _sighting("tgftp", 220, minute=30),
        _sighting("origin", 40, minute=30),
    ]
    buy_at = datetime(2026, 10, 30, 15, 31, tzinfo=UTC)
    buys = [
        probe.RefBuy(buy_at, "Taipei", "Will the highest temperature in Taipei be 32°C?", "0.97")
    ]

    per_source, matched, ref_delays = probe.compare_with_reference(
        sightings, buys, {"Taipei": "RCSS"}
    )

    assert matched == 1
    assert ref_delays == [60.0]
    assert per_source["origin"]["ahead"] == 1 and per_source["origin"]["margins"] == [20.0]
    assert per_source["tgftp"]["ahead"] == 0 and per_source["tgftp"]["margins"] == [-160.0]


def test_multiple_fills_of_one_decision_count_once() -> None:
    at = datetime(2026, 10, 30, 15, 31, tzinfo=UTC)
    title = "Will the lowest temperature in Ankara be 9°C on October 30?"
    buys = [
        probe.RefBuy(at, "Ankara", title, "0.97"),
        probe.RefBuy(at + timedelta(seconds=4), "Ankara", title, "0.98"),
        probe.RefBuy(at + timedelta(minutes=30), "Ankara", title, "0.97"),
    ]

    assert len(probe.dedupe_buys(buys)) == 2


def test_repo_csv_export_loads_only_temperature_buys(tmp_path: Path) -> None:
    path = tmp_path / "ref.csv"
    path.write_text(
        '"Time","Market","Side","Outcome","Price"\n'
        '"2026-09-11T05:05:09.000Z","Will the lowest temperature in Lucknow be 27°C on September 11?","SELL","No","0.99"\n'
        '"2026-09-11T05:05:04.000Z","Will the lowest temperature in Lucknow be 27°C on September 11?","BUY","No","0.915"\n',
        encoding="utf-8",
    )

    buys = probe.load_ref_csv(path)

    assert [(b.city, b.at.second) for b in buys] == [("Lucknow", 4)]


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        ("redemet=https://x.test/{icao}@20", ("redemet", "https://x.test/{icao}", 20.0)),
        ("mgm=https://x.test/{icao}", ("mgm", "https://x.test/{icao}", 15.0)),
    ],
)
def test_custom_source_spec(spec: str, expected: tuple[str, str, float]) -> None:
    assert probe.parse_custom_source(spec) == expected


def test_custom_source_requires_icao_placeholder() -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        probe.parse_custom_source("bad=https://x.test/metar")
