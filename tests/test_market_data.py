from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from core.models import Candle, Quote
from data.backfill import HistoricalCandleBackfiller
from data.coinbase import CoinbaseRESTClient, normalize_coinbase_candle
from data.replay import JsonlReplayRecorder
from data.storage import InMemoryCandleStore
from data.stream import CoinbaseWebSocketIngestor, StaleMarketData
from data.validation import MarketDataValidationError, MarketDataValidator

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def make_candle(minute: int, close: str = "100") -> Candle:
    opened = NOW + timedelta(minutes=minute)
    return Candle(
        symbol="BTC-USD",
        interval="ONE_MINUTE",
        opened_at=opened,
        closed_at=opened + timedelta(minutes=1),
        open=Decimal("99"),
        high=Decimal("101"),
        low=Decimal("98"),
        close=Decimal(close),
        volume=Decimal("1.2"),
        source="fixture",
        as_of=opened + timedelta(minutes=1),
        ingested_at=NOW,
    )


def test_validator_rejects_duplicates_gaps_and_suspicious_outliers() -> None:
    validator = MarketDataValidator()
    with pytest.raises(MarketDataValidationError, match="duplicate"):
        validator.validate_candles(
            [make_candle(0), make_candle(0)], expected_interval=timedelta(minutes=1)
        )
    with pytest.raises(MarketDataValidationError, match="gap"):
        validator.validate_candles(
            [make_candle(0), make_candle(2)], expected_interval=timedelta(minutes=1)
        )
    with pytest.raises(MarketDataValidationError, match="outlier"):
        validator.validate_candles(
            [
                make_candle(0, "100"),
                make_candle(1).model_copy(
                    update={
                        "open": Decimal("130"),
                        "high": Decimal("131"),
                        "close": Decimal("130"),
                    }
                ),
            ],
            expected_interval=timedelta(minutes=1),
        )


def test_validator_rejects_stale_quotes() -> None:
    quote = Quote(
        symbol="BTC-USD",
        bid=Decimal("99"),
        ask=Decimal("100"),
        as_of=NOW,
        source="fixture",
        received_at=NOW,
    )
    with pytest.raises(MarketDataValidationError, match="stale"):
        MarketDataValidator(max_quote_age_seconds=30).validate_quote(
            quote, now=NOW + timedelta(seconds=31)
        )


def test_in_memory_store_is_idempotent() -> None:
    store = InMemoryCandleStore()
    candles = (make_candle(0), make_candle(1))
    assert store.upsert_many(candles) == 2
    assert store.upsert_many(candles) == 0
    assert store.latest_opened_at("BTC-USD", "ONE_MINUTE") == candles[-1].opened_at


@pytest.mark.asyncio
async def test_coinbase_rest_client_normalizes_public_candles() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/market/products/BTC-USD/candles")
        return httpx.Response(
            200,
            json={
                "candles": [
                    {
                        "start": str(int(NOW.timestamp())),
                        "end": str(int((NOW + timedelta(minutes=1)).timestamp())),
                        "open": "99",
                        "high": "101",
                        "low": "98",
                        "close": "100",
                        "volume": "1.2",
                    }
                ]
            },
            request=request,
        )

    client = CoinbaseRESTClient(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    try:
        candles = await client.get_candles(
            "BTC-USD", NOW, NOW + timedelta(minutes=1), granularity="ONE_MINUTE"
        )
    finally:
        await client._client.aclose()
    assert candles[0].source == "coinbase-advanced-trade"
    assert candles[0].open == Decimal("99")


@pytest.mark.asyncio
async def test_backfill_resumes_from_latest_and_writes_once() -> None:
    class FakeClient:
        calls: list[tuple[datetime, datetime]] = []

        async def get_candles(self, product_id: str, start: datetime, end: datetime, **_: object):
            self.calls.append((start, end))
            return tuple(make_candle(index) for index in range(3))

    store = InMemoryCandleStore()
    client = FakeClient()
    backfiller = HistoricalCandleBackfiller(client, store)
    end = NOW + timedelta(minutes=3)
    assert await backfiller.run("BTC-USD", NOW, end) == 3
    assert await backfiller.run("BTC-USD", NOW, end) == 0
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_backfill_can_refresh_a_bounded_existing_window_and_repair_a_gap() -> None:
    class FakeClient:
        calls: list[tuple[datetime, datetime]] = []

        async def get_candles(self, product_id: str, start: datetime, end: datetime, **_: object):
            self.calls.append((start, end))
            return tuple(make_candle(index) for index in range(3))

    store = InMemoryCandleStore()
    store.upsert_many((make_candle(0), make_candle(2)))
    client = FakeClient()
    backfiller = HistoricalCandleBackfiller(client, store)
    end = NOW + timedelta(minutes=3)

    assert (
        await backfiller.run(
            "BTC-USD",
            NOW,
            end,
            refresh_existing=True,
        )
        == 1
    )
    assert tuple(candle.opened_at for candle in store.read("BTC-USD", "ONE_MINUTE")) == tuple(
        NOW + timedelta(minutes=index) for index in range(3)
    )
    assert client.calls == [(NOW, end)]


class FakeTransport:
    def __init__(self, messages: list[str], before_recv: Callable[[], None] | None = None) -> None:
        self.messages = iter(messages)
        self.before_recv = before_recv
        self.sent: list[str] = []
        self.closed = False

    async def send(self, message: str) -> None:
        self.sent.append(message)

    async def recv(self) -> str:
        if self.before_recv is not None:
            self.before_recv()
        try:
            return next(self.messages)
        except StopIteration as exc:
            raise RuntimeError("forced disconnect") from exc

    async def close(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_healthy_connection_resets_the_next_reconnect_delay(monkeypatch) -> None:
    heartbeat = json.dumps({"channel": "heartbeats", "events": []})
    now = NOW
    sleeps: list[float] = []

    def advance(seconds: float) -> Callable[[], None]:
        def move() -> None:
            nonlocal now
            now += timedelta(seconds=seconds)

        return move

    transports = [
        FakeTransport([heartbeat], before_recv=advance(5)),
        FakeTransport([heartbeat], before_recv=advance(20)),
    ]

    async def connect(_: str) -> FakeTransport:
        return transports.pop(0)

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr("data.stream.asyncio.sleep", fake_sleep)
    ingestor = CoinbaseWebSocketIngestor(
        ("BTC-USD",),
        connect=connect,
        reconnect_base_seconds=1,
        reconnect_max_seconds=30,
        healthy_connection_seconds=10,
        clock=lambda: now,
    )

    await ingestor.run(asyncio.Event(), max_connections=2)

    assert sleeps == [1, 1]


@pytest.mark.asyncio
async def test_repeated_failures_still_back_off_to_the_maximum(monkeypatch) -> None:
    sleeps: list[float] = []
    transports = [FakeTransport([]) for _ in range(4)]

    async def connect(_: str) -> FakeTransport:
        return transports.pop(0)

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr("data.stream.asyncio.sleep", fake_sleep)
    ingestor = CoinbaseWebSocketIngestor(
        ("BTC-USD",),
        connect=connect,
        reconnect_base_seconds=1,
        reconnect_max_seconds=4,
    )

    await ingestor.run(asyncio.Event(), max_connections=4)

    assert sleeps == [1, 2, 4, 4]


@pytest.mark.asyncio
async def test_websocket_reconnects_gap_fills_and_records_raw_stream(tmp_path) -> None:
    heartbeat = json.dumps({"channel": "heartbeats", "events": []})
    transport = FakeTransport([heartbeat])
    gap_fills: list[tuple[str, datetime | None]] = []

    async def connect(_: str) -> FakeTransport:
        return transport

    async def gap_fill(symbol: str, start: datetime | None, end: datetime) -> None:
        gap_fills.append((symbol, start))
        stop.set()

    stop = asyncio.Event()
    recorder = JsonlReplayRecorder(tmp_path / "raw.jsonl")
    ingestor = CoinbaseWebSocketIngestor(
        ("BTC-USD",),
        connect=connect,
        gap_fill=gap_fill,
        recorder=recorder,
        reconnect_base_seconds=0.001,
    )
    await ingestor.run(stop, max_connections=2)
    assert gap_fills == [("BTC-USD", None)]
    assert recorder.read()[0].stream == "coinbase.websocket"
    assert transport.sent[0] == '{"type":"subscribe","channel":"heartbeats"}'
    assert transport.closed


@pytest.mark.asyncio
async def test_websocket_reports_a_disconnect_once_before_gap_filling_every_product() -> None:
    heartbeat = json.dumps({"channel": "heartbeats", "events": []})
    transport = FakeTransport([heartbeat])
    disconnects: list[datetime] = []
    reasons: list[str] = []
    gap_fills: list[str] = []

    async def connect(_: str) -> FakeTransport:
        return transport

    async def on_disconnect(at: datetime, reason) -> None:
        disconnects.append(at)
        reasons.append(reason.kind)

    async def gap_fill(symbol: str, _start: datetime | None, _end: datetime) -> None:
        gap_fills.append(symbol)
        stop.set()

    stop = asyncio.Event()
    ingestor = CoinbaseWebSocketIngestor(
        ("BTC-USD", "ETH-USD"),
        connect=connect,
        on_disconnect=on_disconnect,
        gap_fill=gap_fill,
        reconnect_base_seconds=0.001,
    )
    await ingestor.run(stop, max_connections=2)
    assert len(disconnects) == 1
    assert reasons == ["unknown"]
    assert gap_fills == ["BTC-USD", "ETH-USD"]


async def refuse_connections_at(
    moments: list[datetime],
    *,
    preset: dict[str, datetime] | None = None,
    products: tuple[str, ...] = ("BTC-USD", "ETH-USD"),
) -> tuple[list[tuple[str, datetime | None, datetime]], list[datetime]]:
    """Fail one connection per moment, reading the clock as that moment each time."""

    current = moments[0]
    attempts = 0
    gap_fills: list[tuple[str, datetime | None, datetime]] = []
    disconnects: list[datetime] = []

    async def connect(_: str) -> FakeTransport:
        nonlocal current, attempts
        current = moments[attempts]
        attempts += 1
        raise OSError("down")

    async def on_disconnect(at: datetime, _reason) -> None:
        disconnects.append(at)

    async def gap_fill(symbol: str, start: datetime | None, end: datetime) -> None:
        gap_fills.append((symbol, start, end))

    ingestor = CoinbaseWebSocketIngestor(
        products,
        connect=connect,
        on_disconnect=on_disconnect,
        gap_fill=gap_fill,
        reconnect_base_seconds=0.001,
        clock=lambda: current,
    )
    ingestor.last_candle_at.update(preset or {})
    await ingestor.run(asyncio.Event(), max_connections=len(moments))
    return gap_fills, disconnects


@pytest.mark.asyncio
async def test_repeated_failures_inside_one_bucket_backfill_each_product_once() -> None:
    inside = NOW + timedelta(minutes=1)
    gap_fills, disconnects = await refuse_connections_at(
        [inside, inside, inside + timedelta(seconds=30)]
    )

    assert [(symbol, start) for symbol, start, _ in gap_fills] == [
        ("BTC-USD", None),
        ("ETH-USD", None),
    ]
    assert [end for _, _, end in gap_fills] == [NOW, NOW]
    # The disconnect is still reported on every failed attempt.
    assert len(disconnects) == 3


@pytest.mark.asyncio
async def test_a_failure_after_a_bucket_closes_backfills_it() -> None:
    first = NOW + timedelta(minutes=1)
    next_bucket = NOW + timedelta(minutes=6)
    gap_fills, _ = await refuse_connections_at([first, first, next_bucket, next_bucket])

    assert gap_fills == [
        ("BTC-USD", None, NOW),
        ("ETH-USD", None, NOW),
        # The first backfill covered the bucket opening at NOW - 5 min; this one adds NOW.
        ("BTC-USD", NOW - timedelta(minutes=5), NOW + timedelta(minutes=5)),
        ("ETH-USD", NOW - timedelta(minutes=5), NOW + timedelta(minutes=5)),
    ]


@pytest.mark.asyncio
async def test_the_backfill_is_skipped_only_for_a_product_already_current() -> None:
    moment = NOW + timedelta(minutes=6)
    newest_closed = NOW
    gap_fills, _ = await refuse_connections_at(
        [moment],
        preset={
            "BTC-USD": newest_closed,
            "ETH-USD": newest_closed - timedelta(minutes=5),
        },
    )

    assert [(symbol, start) for symbol, start, _ in gap_fills] == [
        ("ETH-USD", newest_closed - timedelta(minutes=5))
    ]


@pytest.mark.asyncio
async def test_ticker_uses_the_live_envelope_timestamp() -> None:
    quotes: list[Quote] = []

    async def on_quote(quote: Quote) -> None:
        quotes.append(quote)

    ingestor = CoinbaseWebSocketIngestor(("BTC-USD",), on_quote=on_quote)
    received_at = NOW + timedelta(seconds=2)
    await ingestor._handle_payload(
        {
            "channel": "ticker",
            "timestamp": "2026-01-01T00:00:01Z",
            "events": [
                {
                    "type": "snapshot",
                    "tickers": [
                        {
                            "product_id": "BTC-USD",
                            "best_bid": "99.50",
                            "best_ask": "100.50",
                        }
                    ],
                }
            ],
        },
        received_at,
    )

    assert quotes == [
        Quote(
            symbol="BTC-USD",
            bid=Decimal("99.50"),
            ask=Decimal("100.50"),
            as_of=NOW + timedelta(seconds=1),
            source="coinbase-advanced-trade",
            received_at=received_at,
        )
    ]


def test_stream_fails_closed_without_fresh_quote() -> None:
    ingestor = CoinbaseWebSocketIngestor(("BTC-USD",), heartbeat_timeout_seconds=1)
    with pytest.raises(StaleMarketData):
        ingestor.require_fresh_quote("BTC-USD", now=NOW)


def test_normalize_rejects_negative_volume() -> None:
    with pytest.raises(ValueError, match="greater than or equal"):
        normalize_coinbase_candle(
            "BTC-USD",
            {
                "start": str(int(NOW.timestamp())),
                "open": "99",
                "high": "101",
                "low": "98",
                "close": "100",
                "volume": "-1",
            },
            interval="ONE_MINUTE",
            received_at=NOW,
        )


# Coinbase's candles endpoint also returns the bucket that starts at `end`; at a bucket boundary
# that bucket is seconds old and its prices can briefly break the Candle rules (#198).
FIVE = timedelta(minutes=5)


def _raw(opened_at: datetime, **prices: str) -> dict[str, str]:
    values = {"open": "100", "high": "102", "low": "99", "close": "101", "volume": "1"}
    values.update(prices)
    return {"start": str(int(opened_at.timestamp())), **values}


def _client_returning(raw_candles: list[object]) -> CoinbaseRESTClient:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"candles": raw_candles}, request=request)

    return CoinbaseRESTClient(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


@pytest.mark.asyncio
async def test_candles_outside_the_requested_window_are_never_parsed() -> None:
    end = NOW + FIVE * 2
    still_open = _raw(end, open="105", high="103")  # high below open: unreadable as a Candle
    client = _client_returning(
        [still_open, _raw(NOW + FIVE), _raw(NOW), _raw(NOW - FIVE, open="105", high="103")]
    )
    try:
        candles = await client.get_candles("BTC-USD", NOW, end, granularity="FIVE_MINUTE")
    finally:
        await client._client.aclose()

    assert [candle.opened_at for candle in candles] == [NOW, NOW + FIVE]


@pytest.mark.asyncio
async def test_a_candle_inside_the_window_that_breaks_the_rules_still_fails() -> None:
    client = _client_returning([_raw(NOW + FIVE), _raw(NOW, open="105", high="103")])
    try:
        with pytest.raises(ValueError, match="high must be at least open"):
            await client.get_candles("BTC-USD", NOW, NOW + FIVE * 2, granularity="FIVE_MINUTE")
    finally:
        await client._client.aclose()


@pytest.mark.asyncio
async def test_a_candle_entry_without_a_start_time_still_fails() -> None:
    entry = _raw(NOW)
    del entry["start"]
    client = _client_returning([entry])
    try:
        with pytest.raises(KeyError):
            await client.get_candles("BTC-USD", NOW, NOW + FIVE, granularity="FIVE_MINUTE")
    finally:
        await client._client.aclose()


@pytest.mark.asyncio
async def test_a_gap_fill_missing_its_last_closed_bucket_still_fails_on_the_edge() -> None:
    end = NOW + FIVE * 2
    # The bucket at NOW + 5 min is missing; only the still-open one follows it.
    client = _client_returning([_raw(end), _raw(NOW)])
    store = InMemoryCandleStore()
    try:
        with pytest.raises(RuntimeError, match="edge gap"):
            await HistoricalCandleBackfiller(client, store).run(
                "BTC-USD", NOW, end, granularity="FIVE_MINUTE"
            )
    finally:
        await client._client.aclose()
    assert store.read("BTC-USD", "FIVE_MINUTE") == ()
