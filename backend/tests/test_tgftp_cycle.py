"""Whole-world METAR tail from the NWS cycle files (2026-11-24)."""

import asyncio
from datetime import UTC, datetime

import httpx

from weather_trader.weather.tgftp_cycle import TgftpCycleProvider

NOW = datetime(2026, 11, 24, 4, 31, tzinfo=UTC)


class _CycleServer:
    """Serves growing cycle files with real Range semantics."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.ranges: list[str | None] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[1]
        body = self.files.get(name, b"")
        header = request.headers.get("range")
        self.ranges.append(header)
        assert request.headers.get("accept-encoding") == "identity"
        if not header:
            return httpx.Response(200, content=body)
        spec = header.removeprefix("bytes=")
        if spec.startswith("-"):
            start = max(0, len(body) - int(spec[1:]))
        else:
            start = int(spec.split("-")[0])
        if start >= len(body):
            return httpx.Response(416, headers={"content-range": f"bytes */{len(body)}"})
        chunk = body[start:]
        return httpx.Response(
            206,
            content=chunk,
            headers={"content-range": f"bytes {start}-{len(body) - 1}/{len(body)}"},
        )


def _entry(stamp: str, report: str) -> bytes:
    return f"{stamp}\n{report}\n\n".encode()


def _run(server: _CycleServer, polls: list[datetime], stations: set[str]):
    async def go():
        async with httpx.AsyncClient(
            base_url="https://tgftp.test", transport=httpx.MockTransport(server.handler)
        ) as client:
            provider = TgftpCycleProvider(client=client)
            results = []
            for moment in polls:
                results.append(await provider.poll(moment, stations))
                if moment is polls[0]:
                    server.files["04Z.TXT"] += _entry(
                        "2026/11/24 04:30", "OPKC 240430Z 00000KT 3500 HZ NSC 23/01 Q1021"
                    )
            return provider, results

    return asyncio.run(go())


def test_tails_only_new_bytes_and_keeps_wanted_stations() -> None:
    server = _CycleServer()
    server.files["04Z.TXT"] = _entry(
        "2026/11/24 04:20", "LLBG 240420Z 25008KT CAVOK 19/12 Q1015"
    ) + _entry("2026/11/24 04:20", "EGLC 240420Z AUTO 25008KT 9999 07/03 Q1020")
    server.files["05Z.TXT"] = b""
    server.files["03Z.TXT"] = b""

    _, (first, second) = _run(server, [NOW, NOW], {"LLBG", "OPKC"})

    assert [row.station_id for row in first] == ["LLBG"]
    assert first[0].observed_at == datetime(2026, 11, 24, 4, 20, tzinfo=UTC)
    assert first[0].temperature_celsius == 19
    assert first[0].source == "nws_tgftp_metar"
    assert [row.station_id for row in second] == ["OPKC"]  # only the appended entry
    # Second read of 04Z asks from where the first one stopped.
    assert any(rng and rng.startswith("bytes=") and not rng.startswith("bytes=-")
               for rng in server.ranges)


def test_yesterdays_copy_of_a_reused_file_is_ignored() -> None:
    server = _CycleServer()
    server.files["04Z.TXT"] = _entry(
        "2026/11/23 04:20", "LLBG 230420Z 25008KT CAVOK 30/12 Q1015"
    )
    server.files["05Z.TXT"] = b""
    server.files["03Z.TXT"] = b""

    _, (first, _) = _run(server, [NOW, NOW], {"LLBG"})

    assert first == []


def test_a_rewritten_shorter_file_is_read_again_from_the_start() -> None:
    server = _CycleServer()
    server.files["04Z.TXT"] = _entry(
        "2026/11/24 04:20", "LLBG 240420Z 25008KT CAVOK 19/12 Q1015"
    ) * 50
    server.files["05Z.TXT"] = b""
    server.files["03Z.TXT"] = b""

    async def go():
        async with httpx.AsyncClient(
            base_url="https://tgftp.test", transport=httpx.MockTransport(server.handler)
        ) as client:
            provider = TgftpCycleProvider(client=client)
            await provider.poll(NOW, {"LLBG"})
            server.files["04Z.TXT"] = b""  # truncated for the new day
            await provider.poll(NOW, {"LLBG"})
            server.files["04Z.TXT"] = _entry(
                "2026/11/24 04:50", "LLBG 240450Z 25008KT CAVOK 21/12 Q1015"
            )
            return await provider.poll(NOW.replace(minute=51), {"LLBG"})

    rows = asyncio.run(go())
    assert [row.temperature_celsius for row in rows] == [21]


def test_cycles_cover_the_next_hour_and_early_previous_hour() -> None:
    assert TgftpCycleProvider.cycles_to_poll(datetime(2026, 11, 24, 4, 5, tzinfo=UTC)) == [
        4, 5, 3,
    ]
    assert TgftpCycleProvider.cycles_to_poll(datetime(2026, 11, 24, 23, 40, tzinfo=UTC)) == [
        23, 0,
    ]


def test_duplicate_appends_and_a_failing_file_are_handled() -> None:
    server = _CycleServer()
    entry = _entry("2026/11/24 04:30", "OPKC 240430Z 00000KT 3500 HZ NSC 23/01 Q1021")
    server.files["04Z.TXT"] = entry * 4
    server.files["03Z.TXT"] = b""

    def flaky(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("05Z.TXT"):
            raise httpx.ConnectError("getaddrinfo failed")
        return server.handler(request)

    async def go():
        async with httpx.AsyncClient(
            base_url="https://tgftp.test", transport=httpx.MockTransport(flaky)
        ) as client:
            provider = TgftpCycleProvider(client=client)
            rows = await provider.poll(NOW, {"OPKC"})
            return provider, rows

    provider, rows = asyncio.run(go())
    assert len(rows) == 1  # four appends of one report
    assert provider.last_error == "ConnectError"
