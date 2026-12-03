from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from api.alerts import AlertRouter
from api.operator import OperatorState
from app.main import create_app
from app.paper_runtime import INTERVAL, PaperRuntime, PaperRuntimeConfig, start_paper_runtime
from app.trading import CycleOutcome, CycleStatus
from brokers.simulated import SimulatedBroker
from core.disconnect import DisconnectReason
from core.guards import CredentialScope, StartupGuardError, StartupSettings
from core.models import Candle, MarketState, Quote, TradingMode
from data.backfill import HistoricalCandleBackfiller
from data.coinbase import CoinbaseRESTClient
from data.storage import InMemoryCandleStore
from data.stream import CoinbaseWebSocketIngestor
from risk.kill_switch import KillSwitch

from tests.stream_support import (
    HEARTBEAT,
    SILENCE,
    SUBSCRIBED,
    ClockedTransport,
    ManualClock,
    heartbeats,
    peer_close,
)

T0 = datetime(2026, 9, 27, 12, tzinfo=UTC)


def candle(index: int) -> Candle:
    opened = T0 + INTERVAL * index
    price = Decimal("60000") + index
    return Candle(
        symbol="BTC-USD",
        interval="FIVE_MINUTE",
        opened_at=opened,
        closed_at=opened + INTERVAL,
        open=price,
        high=price + 2,
        low=price - 2,
        close=price + 1,
        volume=Decimal("1"),
        source="test",
        as_of=opened + INTERVAL,
        ingested_at=opened + INTERVAL,
    )


class RecordingSink:
    def __init__(self) -> None:
        self.alerts: list[Any] = []

    async def send(self, alert) -> None:
        self.alerts.append(alert)


class RecordingCycle:
    def __init__(self) -> None:
        self.states: list[MarketState] = []
        self.on_halt: Any = None

    async def on_market_state(self, state: MarketState) -> CycleOutcome:
        self.states.append(state)
        return CycleOutcome(CycleStatus.NO_SIGNAL, "strategy returned no signal")


class FailingCycle(RecordingCycle):
    async def on_market_state(self, state: MarketState) -> CycleOutcome:
        raise RuntimeError("unexpected cycle failure")


class FakeIngestor:
    def __init__(self, quote: Quote | None) -> None:
        self.quote = quote
        self.on_candle: Any = None
        self.gap_fill: Any = None
        self.on_healthy: Any = None
        self.last_candle_at: dict[str, datetime] = {}

    async def run(self, _stop: asyncio.Event, *, max_connections: int | None = None) -> None:
        return None

    def require_fresh_quote(self, _symbol: str, *, now: datetime | None = None) -> Quote:
        if self.quote is None:
            raise RuntimeError("no fresh quote")
        return self.quote


class FakeBackfiller:
    def __init__(self) -> None:
        self.calls: list[Any] = []

    async def run(self, *args, **kwargs) -> int:
        self.calls.append((args, kwargs))
        return 0


class FakeRest:
    async def close(self) -> None:
        return None


class FakeEngine:
    def dispose(self) -> None:
        return None


class FakeSystemEvents:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def record(self, event_type: str, payload, *, now=None) -> None:
        self.events.append((event_type, dict(payload)))


def operator(tmp_path, sink: RecordingSink) -> OperatorState:
    return OperatorState(
        settings=StartupSettings(
            TradingMode.PAPER,
            CredentialScope.VIEW,
            "",
            "postgresql://unused",
            "INFO",
        ),
        kill_switch=KillSwitch(tmp_path / "switch.json"),
        alert_router=AlertRouter(phone_push=sink),
    )


def runtime(tmp_path, *, quote: Quote | None, system_events=None, ingestor=None):
    store = InMemoryCandleStore()
    store.upsert_many(tuple(candle(index) for index in range(8)))
    cycle = RecordingCycle()
    sink = RecordingSink()
    state = operator(tmp_path, sink)
    ingestor = ingestor if ingestor is not None else FakeIngestor(quote)
    instance = PaperRuntime(
        config=PaperRuntimeConfig(
            symbols=("BTC-USD",),
            history_bars=9,
            fast_window=3,
            slow_window=8,
            order_quantities={"BTC-USD": Decimal("0.0001")},
            min_notionals={"BTC-USD": Decimal("1")},
            venue_rules=False,
            estimated_slippage=Decimal("0.005"),
            cooldown=timedelta(minutes=5),
            loss_state_path=None,
            reconnect_storm_threshold=3,
            reconnect_storm_window=timedelta(minutes=5),
            reconnect_storm_alert_interval=timedelta(seconds=60),
            reconnect_healthy_period=timedelta(seconds=60),
        ),
        operator=state,
        cycle=cycle,
        store=store,
        backfiller=FakeBackfiller(),
        rest_client=FakeRest(),
        ingestor=ingestor,
        engine=FakeEngine(),
        system_events=system_events,
    )
    return instance, cycle, sink


@pytest.mark.asyncio
async def test_closed_live_candle_drives_the_trading_cycle_and_heartbeat(tmp_path) -> None:
    latest = candle(8)
    quote = Quote(
        symbol="BTC-USD",
        bid=Decimal("60008"),
        ask=Decimal("60009"),
        as_of=latest.closed_at,
        source="coinbase",
        received_at=datetime.now(UTC),
    )
    instance, cycle, sink = runtime(tmp_path, quote=quote)

    await instance.on_candle(latest)

    assert len(cycle.states) == 1
    assert cycle.states[0].candles[-1] == latest
    assert cycle.states[0].quote == quote
    assert instance.operator.snapshot.runtime_last_cycle_status == "no_signal"
    assert instance.operator.snapshot.strategy_heartbeats[0].status == "healthy"
    assert sink.alerts == []


@pytest.mark.asyncio
async def test_missing_live_quote_refuses_processing_and_alerts_once(tmp_path) -> None:
    instance, cycle, sink = runtime(tmp_path, quote=None)

    await instance.on_candle(candle(8))
    await instance.on_candle(candle(8))

    assert cycle.states == []
    assert instance.operator.snapshot.runtime_status == "degraded"
    assert [alert.condition for alert in sink.alerts] == ["market_data_processing_failed"]


@pytest.mark.asyncio
async def test_start_refreshes_the_bounded_history_window(tmp_path) -> None:
    instance, _cycle, _sink = runtime(tmp_path, quote=None)

    await instance.start()
    try:
        assert len(instance.backfiller.calls) == 1
        _args, kwargs = instance.backfiller.calls[0]
        assert kwargs["granularity"] == "FIVE_MINUTE"
        assert kwargs["refresh_existing"] is True
    finally:
        await instance.stop()


@pytest.mark.asyncio
async def test_unexpected_cycle_error_halts_for_broker_review(tmp_path) -> None:
    latest = candle(8)
    quote = Quote(
        symbol="BTC-USD",
        bid=Decimal("60008"),
        ask=Decimal("60009"),
        as_of=latest.closed_at,
        source="coinbase",
        received_at=datetime.now(UTC),
    )
    instance, _cycle, sink = runtime(tmp_path, quote=quote)
    instance.cycle = FailingCycle()

    await instance.on_candle(latest)

    assert instance.operator.kill_switch.state.value == "halted"
    assert instance.operator.snapshot.runtime_status == "halted"
    assert [alert.condition for alert in sink.alerts] == ["trading_cycle_failed"]


@pytest.mark.asyncio
async def test_disconnect_gap_fill_alert_is_deduplicated(tmp_path) -> None:
    instance, _cycle, sink = runtime(tmp_path, quote=None)
    end = T0 + INTERVAL * 12

    await instance.gap_fill("BTC-USD", T0 + INTERVAL * 8, end)
    await instance.gap_fill("BTC-USD", T0 + INTERVAL * 8, end)

    assert len(instance.backfiller.calls) == 2
    assert [alert.condition for alert in sink.alerts] == ["market_data_disconnected"]


@pytest.mark.asyncio
async def test_reconnect_storm_alerts_at_threshold_repeats_and_clears_on_health(tmp_path) -> None:
    instance, _cycle, sink = runtime(tmp_path, quote=None)
    reason = DisconnectReason("heartbeat_timeout", "heartbeat stopped")

    await instance.on_disconnect(T0, reason)
    await instance.on_disconnect(T0 + timedelta(seconds=30), reason)
    assert sink.alerts == []

    await instance.on_disconnect(T0 + timedelta(seconds=60), reason)
    assert [alert.condition for alert in sink.alerts] == ["market_data_reconnect_storm"]
    assert "heartbeat_timeout" in sink.alerts[0].message

    await instance.on_disconnect(T0 + timedelta(seconds=90), reason)
    assert len(sink.alerts) == 1
    await instance.on_disconnect(T0 + timedelta(seconds=120), reason)
    assert [alert.condition for alert in sink.alerts] == [
        "market_data_reconnect_storm",
        "market_data_reconnect_storm",
    ]

    # Health inside the storm window does not clear the alert; the history stays.
    await instance.on_stream_healthy(T0 + timedelta(seconds=180))
    assert "market_data_reconnect_storm" in instance._active_alerts
    await instance.on_disconnect(T0 + timedelta(seconds=200), reason)
    assert len(sink.alerts) == 3

    # Once every disconnect has aged out of the window, health clears it and a new storm re-alerts.
    await instance.on_stream_healthy(T0 + timedelta(seconds=600))
    assert "market_data_reconnect_storm" not in instance._active_alerts
    await instance.on_disconnect(T0 + timedelta(seconds=610), reason)
    await instance.on_disconnect(T0 + timedelta(seconds=640), reason)
    assert len(sink.alerts) == 3
    await instance.on_disconnect(T0 + timedelta(seconds=670), reason)
    assert len(sink.alerts) == 4


@pytest.mark.asyncio
async def test_flapping_feed_that_is_healthy_between_drops_raises_one_storm_alert(tmp_path) -> None:
    instance, _cycle, sink = runtime(tmp_path, quote=None)
    reason = DisconnectReason("heartbeat_timeout", "heartbeat stopped")

    # Each connection lives 61 s, long enough to count as healthy, then drops again.
    for drop in range(3):
        start = T0 + timedelta(seconds=drop * 62)
        await instance.on_disconnect(start, reason)
        await instance.on_stream_healthy(start + timedelta(seconds=61))

    assert [alert.condition for alert in sink.alerts] == ["market_data_reconnect_storm"]
    assert "market_data_reconnect_storm" in instance._active_alerts
    assert "market_data_disconnected" not in instance._active_alerts


@pytest.mark.asyncio
async def test_single_disconnect_then_long_health_raises_no_storm_and_clears_disconnected(
    tmp_path,
) -> None:
    instance, _cycle, sink = runtime(tmp_path, quote=None)
    reason = DisconnectReason("heartbeat_timeout", "heartbeat stopped")

    await instance.on_disconnect(T0, reason)
    await instance.gap_fill("BTC-USD", T0 - INTERVAL, T0)
    assert "market_data_disconnected" in instance._active_alerts
    await instance.on_stream_healthy(T0 + timedelta(seconds=61))
    await instance.on_stream_healthy(T0 + timedelta(minutes=30))

    assert [alert.condition for alert in sink.alerts] == ["market_data_disconnected"]
    assert instance._active_alerts == set()


@pytest.mark.asyncio
async def test_storm_alert_clears_when_window_has_aged_below_threshold_and_stream_is_healthy(
    tmp_path,
) -> None:
    instance, _cycle, sink = runtime(tmp_path, quote=None)
    reason = DisconnectReason("heartbeat_timeout", "heartbeat stopped")

    for offset in (0, 70, 140):
        await instance.on_disconnect(T0 + timedelta(seconds=offset), reason)
    assert "market_data_reconnect_storm" in instance._active_alerts

    # At 350 s the disconnect at 0 s has left the 300 s window: 2 remain, below the threshold.
    await instance.on_stream_healthy(T0 + timedelta(seconds=250))
    assert "market_data_reconnect_storm" in instance._active_alerts
    await instance.on_stream_healthy(T0 + timedelta(seconds=350))
    assert "market_data_reconnect_storm" not in instance._active_alerts
    assert len(sink.alerts) == 1


class ScriptedTransport:
    """Yields heartbeats, advancing a shared clock per receive; raises when the script ends."""

    def __init__(self, clock: Any, heartbeats: int, step_seconds: float, *, stop=None) -> None:
        self.clock = clock
        self.remaining = heartbeats
        self.step = timedelta(seconds=step_seconds)
        self.stop = stop

    async def send(self, _message: str) -> None:
        return None

    async def recv(self) -> str:
        self.clock.now += self.step
        if self.remaining == 0:
            if self.stop is not None:
                self.stop.set()
                return json.dumps({"channel": "heartbeats", "events": []})
            raise RuntimeError("forced disconnect")
        self.remaining -= 1
        return json.dumps({"channel": "heartbeats", "events": []})

    async def close(self) -> None:
        return None


class ScriptClock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


async def _storm_then_stable_connection(tmp_path, monkeypatch):
    """Three drops about a minute apart, then one connection that stays up and healthy."""

    clock = ScriptClock(T0)
    stop = asyncio.Event()
    transports = [
        ScriptedTransport(clock, 1, 30),
        ScriptedTransport(clock, 1, 30),
        ScriptedTransport(clock, 1, 30),
        ScriptedTransport(clock, 2, 30, stop=stop),
    ]

    async def connect(_url: str) -> ScriptedTransport:
        return transports.pop(0)

    async def advance_sleep(delay: float) -> None:
        clock.now += timedelta(seconds=delay)

    monkeypatch.setattr("data.stream.asyncio.sleep", advance_sleep)
    monkeypatch.setattr("app.paper_runtime.utc_now", clock)
    ingestor = CoinbaseWebSocketIngestor(
        ("BTC-USD",), connect=connect, healthy_connection_seconds=60, clock=clock
    )
    instance, cycle, sink = runtime(tmp_path, quote=None, ingestor=ingestor)
    await ingestor.run(stop)
    return instance, cycle, sink, clock


def _fresh_quote(clock: ScriptClock) -> Quote:
    return Quote(
        symbol="BTC-USD",
        bid=Decimal("60008"),
        ask=Decimal("60009"),
        as_of=clock.now,
        source="coinbase",
        received_at=datetime.now(UTC),
    )


@pytest.mark.asyncio
async def test_storm_alert_clears_on_a_stable_connection_once_the_window_ages_out(
    tmp_path, monkeypatch
) -> None:
    instance, _cycle, sink, clock = await _storm_then_stable_connection(tmp_path, monkeypatch)
    instance.ingestor.last_quote["BTC-USD"] = _fresh_quote(clock)

    # The ingestor reported health once, while the window still held every drop.
    assert [alert.condition for alert in sink.alerts].count("market_data_reconnect_storm") == 1
    assert "market_data_reconnect_storm" in instance._active_alerts
    await instance.ingestor.on_candle(candle(8))
    assert "market_data_reconnect_storm" in instance._active_alerts

    # Later the drops age out while the same connection stays up; a closed candle proves it.
    clock.now += instance.config.reconnect_storm_window
    await instance.ingestor.on_candle(candle(9))

    assert "market_data_reconnect_storm" not in instance._active_alerts
    assert "market_data_disconnected" not in instance._active_alerts


@pytest.mark.asyncio
async def test_closed_candle_does_not_clear_the_storm_while_the_window_holds_the_threshold(
    tmp_path, monkeypatch
) -> None:
    instance, _cycle, _sink, clock = await _storm_then_stable_connection(tmp_path, monkeypatch)
    instance.ingestor.last_quote["BTC-USD"] = _fresh_quote(clock)

    for index in range(8, 12):
        await instance.ingestor.on_candle(candle(index))

    assert len(instance._disconnects) >= instance.config.reconnect_storm_threshold
    assert "market_data_reconnect_storm" in instance._active_alerts


@pytest.mark.asyncio
async def test_closed_candle_does_not_clear_the_storm_before_the_stream_is_healthy_again(
    tmp_path,
) -> None:
    instance, _cycle, _sink = runtime(tmp_path, quote=None)
    reason = DisconnectReason("heartbeat_timeout", "heartbeat stopped")
    for offset in (0, 70, 140):
        await instance.on_disconnect(T0 + timedelta(seconds=offset), reason)
    # The window has aged out, but the new connection has not yet reported health.
    instance._expire_disconnects(T0 + timedelta(seconds=1000))
    instance.ingestor.quote = _fresh_quote(ScriptClock(T0))

    await instance.on_candle(candle(8))

    assert "market_data_reconnect_storm" in instance._active_alerts


async def _run_scripted_feed(tmp_path, monkeypatch, first_connection, *, earlier_drops=()):
    """One scripted connection, then reconnects that acknowledge the subscription first.

    The second connection stays up long enough to pass the 60-second healthy window and then stops
    the run; the spares stand in for the stale drops the old heartbeat check caused.
    """

    clock = ManualClock(T0)
    stop = asyncio.Event()
    recovered = [(0.5, SUBSCRIBED), *heartbeats(70)]
    transports = [
        ClockedTransport(clock, first_connection),
        ClockedTransport(clock, recovered, stop=stop),
        ClockedTransport(clock, recovered),
        ClockedTransport(clock, recovered),
    ]
    pending = list(transports)

    async def connect(_url: str) -> ClockedTransport:
        return pending.pop(0)

    monkeypatch.setattr("data.stream.asyncio.sleep", clock.sleep)
    monkeypatch.setattr("app.paper_runtime.utc_now", clock)
    ingestor = CoinbaseWebSocketIngestor(
        ("BTC-USD",), connect=connect, healthy_connection_seconds=60, clock=clock
    )
    instance, _cycle, sink = runtime(tmp_path, quote=None, ingestor=ingestor)
    for at, reason in earlier_drops:
        await instance.on_disconnect(at, reason)
    await ingestor.run(stop, max_connections=len(transports))
    return instance, sink, pending


@pytest.mark.asyncio
async def test_storm_alert_clears_once_the_connection_after_a_heartbeat_timeout_is_healthy(
    tmp_path, monkeypatch
) -> None:
    # Two earlier drops make the heartbeat timeout the third inside the five-minute window. They
    # age out of the window before the recovered connection finishes its healthy window.
    peer = DisconnectReason("closed_by_peer", "close code 1001: going away")
    earlier = [(T0 - timedelta(seconds=250), peer), (T0 - timedelta(seconds=240), peer)]

    instance, sink, unused = await _run_scripted_feed(
        tmp_path,
        monkeypatch,
        [(1, HEARTBEAT), (30, SILENCE)],
        earlier_drops=earlier,
    )

    conditions = [alert.condition for alert in sink.alerts]
    assert conditions.count("market_data_reconnect_storm") == 1
    assert (
        "heartbeat_timeout" in sink.alerts[conditions.index("market_data_reconnect_storm")].message
    )
    # Only the timeout remains counted; the recovered connection never dropped.
    assert list(instance._disconnects) == [T0 + timedelta(seconds=31)]
    assert len(unused) == 2
    assert instance._stream_healthy
    assert "market_data_reconnect_storm" not in instance._active_alerts
    assert "market_data_disconnected" not in instance._active_alerts


@pytest.mark.asyncio
async def test_a_peer_close_then_a_healthy_reconnect_counts_one_disconnect(
    tmp_path, monkeypatch
) -> None:
    instance, sink, unused = await _run_scripted_feed(
        tmp_path, monkeypatch, [(1, HEARTBEAT), (5, peer_close())]
    )

    assert len(instance._disconnects) == 1
    assert len(unused) == 2
    assert [alert.condition for alert in sink.alerts] == ["market_data_disconnected"]
    assert instance._stream_healthy
    assert "market_data_disconnected" not in instance._active_alerts


class AlwaysFailingEvents(FakeSystemEvents):
    """Every journal write fails, as when the database is unreachable."""

    def record(self, event_type: str, payload, *, now=None) -> None:
        raise RuntimeError("event journal is down: secret-looking-value")


@pytest.mark.asyncio
async def test_failing_journal_still_counts_disconnects_and_raises_one_storm_alert(
    tmp_path, caplog
) -> None:
    instance, _cycle, sink = runtime(tmp_path, quote=None, system_events=AlwaysFailingEvents())
    reason = DisconnectReason("heartbeat_timeout", "heartbeat stopped")

    with caplog.at_level("WARNING", logger="app.paper_runtime"):
        for offset in (0, 20, 40):
            await instance.on_disconnect(T0 + timedelta(seconds=offset), reason)

    assert len(instance._disconnects) == 3
    assert [alert.condition for alert in sink.alerts] == ["market_data_reconnect_storm"]
    assert "market_data_reconnect_storm" in instance._active_alerts
    # The failure is logged by error class only, never with the exception text.
    assert "RuntimeError" in caplog.text
    assert "secret-looking-value" not in caplog.text


@pytest.mark.asyncio
async def test_failing_journal_disconnect_marks_the_stream_unhealthy_until_it_reports_health(
    tmp_path,
) -> None:
    instance, _cycle, _sink = runtime(tmp_path, quote=None, system_events=AlwaysFailingEvents())
    reason = DisconnectReason("heartbeat_timeout", "heartbeat stopped")
    await instance.on_stream_healthy(T0)
    assert instance._stream_healthy is True

    for offset in (10, 80, 150):
        await instance.on_disconnect(T0 + timedelta(seconds=offset), reason)
    assert instance._stream_healthy is False
    assert "market_data_reconnect_storm" in instance._active_alerts

    # The window has aged out, but the new connection has not yet reported health.
    instance._expire_disconnects(T0 + timedelta(seconds=1000))
    instance.ingestor.quote = _fresh_quote(ScriptClock(T0))
    await instance.on_candle(candle(8))
    assert "market_data_reconnect_storm" in instance._active_alerts

    await instance.on_stream_healthy(T0 + timedelta(seconds=1000))
    assert "market_data_reconnect_storm" not in instance._active_alerts


@pytest.mark.asyncio
async def test_reconnect_storm_alert_delivery_failure_does_not_escape(tmp_path) -> None:
    instance, _cycle, _sink = runtime(tmp_path, quote=None)

    async def fail(_alert) -> None:
        raise RuntimeError("notification unavailable")

    instance.operator.emit_alert = fail
    reason = DisconnectReason("connect_failed", "connection refused")
    for index in range(3):
        await instance.on_disconnect(T0 + timedelta(seconds=index), reason)

    assert "market_data_reconnect_storm" not in instance._active_alerts


@pytest.mark.asyncio
async def test_disconnect_and_gap_fill_each_persist_one_system_event(tmp_path) -> None:
    events = FakeSystemEvents()
    instance, _cycle, _sink = runtime(tmp_path, quote=None, system_events=events)
    end = T0 + INTERVAL * 12

    await instance.on_disconnect(
        T0, DisconnectReason("connect_failed", "OSError: no route to 203.0.113.9")
    )
    await instance.gap_fill("BTC-USD", T0 + INTERVAL * 8, end)

    assert [event_type for event_type, _ in events.events] == ["disconnect", "gap_fill"]
    disconnect_payload = events.events[0][1]
    gap_fill_payload = events.events[1][1]
    assert disconnect_payload["at"] == T0.isoformat()
    assert disconnect_payload["reason_kind"] == "connect_failed"
    assert disconnect_payload["reason_note"] == "OSError: no route to [REDACTED]"
    assert gap_fill_payload["symbol"] == "BTC-USD"
    assert gap_fill_payload["to"] == end.isoformat()


@pytest.mark.asyncio
async def test_ingestor_disconnect_hook_is_wired_to_the_runtime(tmp_path) -> None:
    events = FakeSystemEvents()
    instance, _cycle, _sink = runtime(tmp_path, quote=None, system_events=events)

    await instance.ingestor.on_disconnect(T0, DisconnectReason("unknown"))

    assert [event_type for event_type, _ in events.events] == ["disconnect"]


@pytest.mark.asyncio
async def test_unexpected_stream_exit_halts_and_alerts(tmp_path) -> None:
    instance, _cycle, sink = runtime(tmp_path, quote=None)

    await instance._run()

    assert instance.operator.kill_switch.state.value == "halted"
    assert instance.operator.snapshot.runtime_status == "failed"
    assert [alert.condition for alert in sink.alerts] == ["market_data_stopped"]


def test_paper_runtime_configuration_is_bounded_and_fail_closed() -> None:
    config = PaperRuntimeConfig.from_env({})
    assert config.symbols == ("BTC-USD",)
    assert config.history_bars == 50
    assert config.reconnect_storm_threshold == 3
    assert config.reconnect_storm_window == timedelta(minutes=5)
    configured = PaperRuntimeConfig.from_env(
        {
            "PAPER_RECONNECT_STORM_THRESHOLD": "4",
            "PAPER_RECONNECT_STORM_WINDOW_SECONDS": "120",
            "PAPER_RECONNECT_STORM_ALERT_INTERVAL_SECONDS": "30",
            "PAPER_RECONNECT_HEALTHY_SECONDS": "45",
        }
    )
    assert configured.reconnect_storm_threshold == 4
    assert configured.reconnect_storm_window == timedelta(seconds=120)
    assert configured.reconnect_storm_alert_interval == timedelta(seconds=30)
    assert configured.reconnect_healthy_period == timedelta(seconds=45)
    with pytest.raises(StartupGuardError, match="exceed"):
        PaperRuntimeConfig.from_env(
            {"PAPER_STRATEGY_FAST_BARS": "8", "PAPER_STRATEGY_SLOW_BARS": "8"}
        )
    with pytest.raises(StartupGuardError, match="at most 300"):
        PaperRuntimeConfig.from_env({"PAPER_HISTORY_BARS": "301"})
    with pytest.raises(StartupGuardError, match="finite"):
        PaperRuntimeConfig.from_env({"PAPER_ORDER_QUANTITY": "NaN"})
    with pytest.raises(StartupGuardError, match="between"):
        PaperRuntimeConfig.from_env({"PAPER_RECONNECT_STORM_THRESHOLD": "1"})


@pytest.mark.asyncio
async def test_runtime_enablement_is_explicit_and_missing_broker_is_visible(tmp_path) -> None:
    settings = StartupSettings(
        TradingMode.PAPER,
        CredentialScope.NONE,
        "",
        "postgresql://unused",
        "INFO",
    )
    without_broker = create_app(settings)
    assert await start_paper_runtime(without_broker, environ={"PAPER_RUNTIME_ENABLED": "1"}) is None
    assert without_broker.state.operator_state.snapshot.runtime_status == "disabled"
    assert without_broker.state.operator_state.snapshot.strategy_heartbeats[0].status == "unhealthy"

    with_broker = create_app(
        settings,
        broker=SimulatedBroker(
            Quote(
                symbol="BTC-USD",
                bid=Decimal("60000"),
                ask=Decimal("60001"),
                as_of=datetime.now(UTC),
                source="test",
            )
        ),
    )
    with_broker.state.execution = object()
    with_broker.state.trading_lock = asyncio.Lock()
    assert await start_paper_runtime(with_broker, environ={"PAPER_RUNTIME_ENABLED": "0"}) is None
    with pytest.raises(StartupGuardError, match="true or false"):
        await start_paper_runtime(with_broker, environ={"PAPER_RUNTIME_ENABLED": "sometimes"})


class FailingDisconnectEvents(FakeSystemEvents):
    """Only the disconnect write fails; the gap-fill record still works."""

    def record(self, event_type: str, payload, *, now=None) -> None:
        if event_type == "disconnect":
            raise RuntimeError("event journal is down")
        super().record(event_type, payload, now=now)


@pytest.mark.asyncio
async def test_a_failed_disconnect_event_write_does_not_trip_the_kill_switch(tmp_path) -> None:
    events = FailingDisconnectEvents()
    instance, _cycle, sink = runtime(tmp_path, quote=None, system_events=events)
    attempts: list[int] = []

    async def connect(_url: str):
        attempts.append(1)
        if len(attempts) >= 3:
            instance.stop_event.set()
        raise OSError("down")

    ingestor = CoinbaseWebSocketIngestor(
        ("BTC-USD",), connect=connect, reconnect_base_seconds=0.001
    )
    ingestor.on_disconnect = instance.on_disconnect
    ingestor.gap_fill = instance.gap_fill
    instance.ingestor = ingestor

    await instance._run()

    assert len(attempts) == 3
    assert instance.backfiller.calls  # the gap-fill still ran after the failed write
    assert {event_type for event_type, _ in events.events} == {"gap_fill"}
    assert instance.operator.kill_switch.state.value == "running"
    assert instance.operator.snapshot.runtime_status != "failed"
    assert "market_data_stopped" not in [alert.condition for alert in sink.alerts]


# The 2026-12-02 18:40 UTC halt (#198): one second after a bucket boundary the stream drops on an
# unreadable candle, and Coinbase's gap-fill answer also carries the bucket that has just opened.
BOUNDARY = T0 + INTERVAL * 9


def _raw_candle(opened_at: datetime, **prices: str) -> dict[str, str]:
    values = {"open": "60008", "high": "60010", "low": "60006", "close": "60009", "volume": "1"}
    values.update(prices)
    return {"start": str(int(opened_at.timestamp())), **values}


# About a second old: the open is above every trade seen so far, which the Candle model rejects.
JUST_OPENED = _raw_candle(BOUNDARY, open="60012", high="60010", low="60009", close="60010")


class UnreadableCandleTransport:
    """Sends one candle update the model rejects, as the WebSocket did at 18:40:00."""

    async def send(self, _message: str) -> None:
        return None

    async def recv(self) -> str:
        update = {**JUST_OPENED, "product_id": "BTC-USD"}
        return json.dumps({"channel": "candles", "events": [{"candles": [update]}]})

    async def close(self) -> None:
        return None


async def _replay_boundary_disconnect(tmp_path, monkeypatch, gap_fill_candles):
    """Run the real stream and gap fill once; the second connection ends the run cleanly."""

    clock = ScriptClock(BOUNDARY + timedelta(seconds=1))
    requests: list[tuple[str, str]] = []

    async def candles(request: httpx.Request) -> httpx.Response:
        requests.append((request.url.params["start"], request.url.params["end"]))
        return httpx.Response(200, json={"candles": gap_fill_candles}, request=request)

    async def no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("data.stream.asyncio.sleep", no_sleep)
    transports: list[Any] = [UnreadableCandleTransport()]
    ingestor = CoinbaseWebSocketIngestor(
        ("BTC-USD",), connect=lambda _url: _next(transports), clock=clock
    )
    instance, _cycle, sink = runtime(tmp_path, quote=None, ingestor=ingestor)
    transports.append(ScriptedTransport(clock, 0, 0, stop=instance.stop_event))
    # The stream emitted bucket 7; bucket 8 closed at the boundary but never arrived.
    ingestor.last_candle_at["BTC-USD"] = T0 + INTERVAL * 7
    http = httpx.AsyncClient(transport=httpx.MockTransport(candles))
    instance.backfiller = HistoricalCandleBackfiller(
        CoinbaseRESTClient(client=http), instance.store
    )
    try:
        await instance._run()
    finally:
        await http.aclose()
    return instance, sink, requests


async def _next(transports: list[Any]) -> Any:
    return transports.pop(0)


@pytest.mark.asyncio
async def test_a_gap_fill_that_also_returns_the_just_opened_bucket_keeps_trading_running(
    tmp_path, monkeypatch
) -> None:
    closed = _raw_candle(T0 + INTERVAL * 8)
    # Coinbase lists the newest bucket first and includes the one that starts at `end`.
    instance, sink, requests = await _replay_boundary_disconnect(
        tmp_path, monkeypatch, [JUST_OPENED, closed]
    )

    assert requests == [(str(int((T0 + INTERVAL * 8).timestamp())), str(int(BOUNDARY.timestamp())))]
    assert instance.operator.kill_switch.state.value == "running"
    assert instance.operator.snapshot.runtime_status != "failed"
    assert "market_data_stopped" not in [alert.condition for alert in sink.alerts]
    stored = instance.store.read("BTC-USD", "FIVE_MINUTE")
    assert stored[-1].opened_at == T0 + INTERVAL * 8
    assert BOUNDARY not in {candle.opened_at for candle in stored}
    assert instance.ingestor.last_candle_at["BTC-USD"] == T0 + INTERVAL * 8


@pytest.mark.asyncio
async def test_a_closed_bucket_that_breaks_the_candle_rules_still_halts_trading(
    tmp_path, monkeypatch
) -> None:
    broken = _raw_candle(T0 + INTERVAL * 8, open="60012", high="60010")
    instance, sink, _requests = await _replay_boundary_disconnect(
        tmp_path, monkeypatch, [JUST_OPENED, broken]
    )

    assert instance.operator.kill_switch.state.value == "halted"
    assert instance.operator.snapshot.runtime_status == "failed"
    assert "market_data_stopped" in [alert.condition for alert in sink.alerts]
    stored = instance.store.read("BTC-USD", "FIVE_MINUTE")
    assert stored[-1].opened_at == T0 + INTERVAL * 7
