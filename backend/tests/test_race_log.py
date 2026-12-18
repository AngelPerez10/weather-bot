"""Race log (2026-11-24): the book at the instant a report decides a bin."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

from weather_trader.analysis.race_log import RaceLog, RaceMarket
from weather_trader.market_data.order_book import LocalOrderBook
from weather_trader.signals.temperature_market import QuestionTemperatureRange

NOW = datetime(2026, 11, 24, 4, 31, tzinfo=UTC)


def _market(lower: int, upper: int | None) -> RaceMarket:
    return RaceMarket(
        market_id=f"m{lower}",
        question=f"Will the highest temperature in Karachi be {lower}°C on November 24?",
        station_id="OPKC",
        represented=QuestionTemperatureRange(
            lower=Decimal(lower),
            upper=None if upper is None else Decimal(upper),
            unit="C",
            kind="maximum",
        ),
        yes_token_id=f"yes{lower}",
        no_token_id=f"no{lower}",
        routine_metar_only=True,
    )


def _extrema(maximum: str, observed_minutes_ago: int = 1):
    return SimpleNamespace(
        maximum_celsius=Decimal(maximum),
        minimum_celsius=Decimal(15),
        latest_observed_at=NOW - timedelta(minutes=observed_minutes_ago),
        latest_source="nws_tgftp_metar",
    )


def test_records_the_winning_tokens_book_once_when_a_bin_is_decided(tmp_path) -> None:
    log = RaceLog(tmp_path / "race.jsonl", correction_buffer=Decimal("0.5"))
    decided = _market(22, 22)  # observed 24C kills "exactly 22C": No wins
    open_bin = _market(24, 24)  # 24C itself is still possible
    book = LocalOrderBook(
        token_id="no22",
        synchronized=True,
        received_at_ms=int(NOW.timestamp() * 1000),
        bids={Decimal("0.95"): Decimal(100)},
        asks={Decimal("0.96"): Decimal(40), Decimal("0.99"): Decimal(500)},
    )

    for _ in range(2):  # a second ingest of the same report must not re-log
        log.observe(
            NOW,
            [decided, open_bin],
            lambda market: _extrema("24"),
            lambda market: None,
            {"no22": book}.get,
        )

    rows = [json.loads(line) for line in (tmp_path / "race.jsonl").read_text().splitlines()]
    assert len(rows) == 1
    row = rows[0]
    assert (row["market_id"], row["side"]) == ("m22", "No")
    assert row["best_ask"] == "0.96" and row["ask_shares_le_0.97"] == "40"
    assert row["ask_dollars_le_0.97"] == "38.40"
    assert row["contract_decided"] is False  # AWC had not labelled it yet
    assert row["seen_after_observation_s"] == 60.0
    assert log.with_ask_at_097 == 1
    assert log.with_fresh_book == 1


def test_empty_cheap_depth_is_a_valid_book_and_does_not_drop_the_batch(tmp_path) -> None:
    log = RaceLog(tmp_path / "race.jsonl", correction_buffer=Decimal("0.5"))
    books = {
        token: LocalOrderBook(
            token, synchronized=True, validated_at_ms=int(NOW.timestamp() * 1000),
            asks={Decimal("0.99"): Decimal(5)} if token == "no22" else {},
        )
        for token in ("no22", "no21")
    }
    log.observe(NOW, [_market(22, 22), _market(21, 21)], lambda _: _extrema("24"),
                lambda _: _extrema("24"), books.get)
    rows = [json.loads(line) for line in log.path.read_text(encoding="utf-8").splitlines()]
    assert [row["best_ask"] for row in rows] == ["0.99", None]
    assert all(row["ask_dollars_le_0.97"] == "0.00" for row in rows)
    assert log.with_fresh_book == log.recorded == 2
    assert log.with_ask_at_097 == 0


def test_late_book_is_never_attributed_to_the_original_report(tmp_path) -> None:
    log = RaceLog(tmp_path / "race.jsonl", correction_buffer=Decimal("0.5"))
    book = LocalOrderBook("no22", asks={Decimal("0.95"): Decimal(8)}, synchronized=True,
                          received_at_ms=int((NOW - timedelta(seconds=60)).timestamp() * 1000))
    books = {"no22": book}
    log.observe(NOW, [_market(22, 22), _market(21, 21)], lambda _: _extrema("24"),
                lambda _: None, books.get)
    log.observe_pending_books(NOW, books)
    later = NOW + timedelta(seconds=3)
    book.validated_at_ms = int(later.timestamp() * 1000)
    log.observe_pending_books(later, books)
    log.observe_pending_books(later, books)
    stale, missing, delayed = [
        json.loads(line) for line in log.path.read_text(encoding="utf-8").splitlines()
    ]
    assert stale["book_status"] == "stale" and stale["best_ask"] is None
    assert missing["book_status"] == "missing"
    assert delayed["sample"] == "delayed_book" and delayed["book_delay_s"] == 3
    assert delayed["best_ask"] == "0.95" and delayed["report_at"] == stale["at"]
    assert log.with_fresh_book == log.with_ask_at_097 == 0
    assert log.delayed_books == 1 and log.recorded == 2


def test_a_restart_backfill_is_not_counted_as_a_race(tmp_path) -> None:
    log = RaceLog(tmp_path / "race.jsonl", correction_buffer=Decimal("0.5"))

    log.observe(
        NOW,
        [_market(22, 22)],
        lambda market: _extrema("24", observed_minutes_ago=180),
        lambda market: None,
        {}.get,
    )

    assert log.recorded == 0
