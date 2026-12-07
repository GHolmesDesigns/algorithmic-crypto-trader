"""#204: a market-data failure at startup must not take the service down.

The paper runtime loads a contiguous window of closed candles before it starts the live feed.
When Coinbase's history had a hole, that load failed the whole startup, so the app restarted in
a loop with no dashboard, kill switch, or reconciliation. These tests drive the service's real
lifespan: the app stays up without trading, says so, and starts the feed by itself once the
history is complete. Configuration errors still refuse to start.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from decimal import Decimal
from typing import Any

import httpx
import pytest
from api.alerts import Alert, AlertRouter
from app.main import create_app
from app.paper_runtime import INTERVAL, STARTUP_RETRY_SECONDS
from brokers.simulated import SimulatedBroker
from core.guards import CredentialScope, StartupGuardError, StartupSettings
from core.models import KillSwitchState, Quote, TradingMode, utc_now
from core.resilience import CircuitBreaker, TokenBucketRateLimiter
from data.coinbase import CoinbaseRESTClient
from db.models import MarketCandleRecord
from portfolio.reconciliation import PortfolioState
from sqlalchemy import create_engine, func, select

from tests.gate_support import RecordingPortfolioStore, sqlite_database
from tests.test_paper_runtime import runtime

OPERATOR = {"x-operator-token": "operator"}
Handler = Callable[[httpx.Request], httpx.Response]


# --- what Coinbase's public candle endpoint answers ----------------------------------------


def raw_candles(request: httpx.Request) -> list[dict[str, str]]:
    start, end = int(request.url.params["start"]), int(request.url.params["end"])
    prices = {"open": "60008", "high": "60010", "low": "60006", "close": "60009", "volume": "1"}
    step = int(INTERVAL.total_seconds())
    return [{"start": str(at), **prices} for at in range(start, end, step)]


def complete(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"candles": raw_candles(request)}, request=request)


def gap(request: httpx.Request) -> httpx.Response:
    candles = raw_candles(request)
    del candles[len(candles) // 2]
    return httpx.Response(200, json={"candles": candles}, request=request)


def missing_newest(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"candles": raw_candles(request)[:-1]}, request=request)


def empty_page(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"candles": []}, request=request)


def rest_error(request: httpx.Request) -> httpx.Response:
    return httpx.Response(503, request=request)


def timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("no answer", request=request)


FAILURES = [gap, missing_newest, empty_page, rest_error, timeout]


class Coinbase:
    """The public REST endpoint; ``answer`` can change while the service runs."""

    def __init__(self, answer: Handler) -> None:
        self.answer = answer
        self.requests = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        return self.answer(request)


class Feed:
    """Stands in for the live WebSocket; only this can drive the trading cycle."""

    def __init__(self) -> None:
        self.last_candle_at: dict[str, Any] = {}
        self.runs = 0
        self.ends_at_once = False

    async def run(self, stop: asyncio.Event, *, max_connections: int | None = None) -> None:
        self.runs += 1
        if not self.ends_at_once:
            await stop.wait()


class Phone:
    def __init__(self) -> None:
        self.alerts: list[Alert] = []
        self.never_answers = False

    async def send(self, alert: Alert) -> None:
        if self.never_answers:
            await asyncio.Event().wait()
        self.alerts.append(alert)

    def sent(self) -> list[tuple[str, str]]:
        return [(alert.severity, alert.condition) for alert in self.alerts]


class RecordingBroker(SimulatedBroker):
    def __init__(self, quote: Quote) -> None:
        super().__init__(quote)
        self.submitted: list[Any] = []

    async def submit_order(self, request, approval):
        self.submitted.append(request)
        return await super().submit_order(request, approval)


class Service:
    def __init__(self, tmp_path, monkeypatch, answer: Handler) -> None:
        self.coinbase = Coinbase(answer)
        self.feed = Feed()
        self.phone = Phone()
        self.url = f"sqlite+pysqlite:///{tmp_path / 'trader.db'}"
        self.tmp_path = tmp_path
        self.broker = RecordingBroker(
            Quote(
                symbol="BTC-USD",
                bid=Decimal("59999"),
                ask=Decimal("60000"),
                as_of=utc_now(),
                source="fixture",
            )
        )
        http = httpx.AsyncClient(transport=httpx.MockTransport(self.coinbase))
        # Retries here are milliseconds apart, so the client's own pacing must not hold them back.
        rest = CoinbaseRESTClient(
            client=http,
            rate_limiter=TokenBucketRateLimiter(10_000, 10_000),
            circuit_breaker=CircuitBreaker(failure_threshold=10_000),
        )
        monkeypatch.setattr("app.paper_runtime.STARTUP_RETRY_SECONDS", 0.01)
        monkeypatch.setattr("app.paper_runtime.CoinbaseRESTClient", lambda: rest)
        monkeypatch.setattr(
            "app.paper_runtime.CoinbaseWebSocketIngestor", lambda *_args, **_kwargs: self.feed
        )
        for name, value in {
            "APP_ENV": "test",
            "KILL_SWITCH_FILE": str(tmp_path / "kill-switch.json"),
            "OPERATOR_TOKEN": "operator",
            "PAPER_RUNTIME_ENABLED": "1",
            "RECONCILE_INTERVAL_SECONDS": "0.02",
        }.items():
            monkeypatch.setenv(name, value)

    async def baseline(self) -> PortfolioState:
        """What the last reconciliation before this start saw at the broker."""

        return PortfolioState(balances=await self.broker.get_balances())

    @asynccontextmanager
    async def running(self) -> AsyncIterator[httpx.AsyncClient]:
        """Start the service through its lifespan; yield a client for the operator API."""

        engine, session_factory = sqlite_database(self.tmp_path)
        MarketCandleRecord.__table__.create(engine, checkfirst=True)
        RecordingPortfolioStore(session_factory).save_snapshot(
            await self.baseline(), source="broker"
        )
        engine.dispose()
        settings = StartupSettings(TradingMode.PAPER, CredentialScope.NONE, "", self.url, "INFO")
        self.application = create_app(
            settings,
            broker=self.broker,
            alert_router=AlertRouter(phone_push=self.phone),
            recover_on_start=True,
        )
        # A startup that hangs fails here instead of stalling the suite.
        async with asyncio.timeout(20):
            async with self.application.router.lifespan_context(self.application):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=self.application),
                    base_url="http://operator",
                    headers=OPERATOR,
                ) as client:
                    yield client

    @property
    def runtime_status(self) -> str:
        return self.application.state.operator_state.snapshot.runtime_status

    @property
    def switch(self) -> KillSwitchState:
        return self.application.state.kill_switch.state

    def stored_candles(self) -> int:
        engine = create_engine(self.url, future=True)
        try:
            with engine.connect() as connection:
                return connection.scalar(select(func.count()).select_from(MarketCandleRecord))
        finally:
            engine.dispose()


async def until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.005)


# --- the app stays up, without trading -----------------------------------------------------


@pytest.mark.parametrize("failure", FAILURES)
async def test_a_market_data_failure_at_startup_leaves_the_app_up_and_not_trading(
    tmp_path, monkeypatch, failure
) -> None:
    service = Service(tmp_path, monkeypatch, failure)

    async with service.running() as client:
        scheduler = service.application.state.operator_state.scheduled_reconciliation
        await until(lambda: service.coinbase.requests >= 4 and scheduler.status.clean_runs >= 2)
        state = (await client.get("/operator/state")).json()
        dashboard = await client.get("/operator")
        stop = await client.post("/operator/emergency-stop")

        assert state["runtime"]["status"] == "failed"
        assert "BTC-USD" in state["runtime"]["detail"]
        assert "not trading" in state["runtime"]["detail"]
        assert state["strategies"][0]["status"] == "unhealthy"
        assert state["reconciliation"]["last_result"] == "clean"
        assert dashboard.status_code == 200
        # The missing history leaves the kill switch alone, and the operator can still use it.
        assert state["risk"]["kill_switch"] == "running"
        assert stop.status_code == 200
        assert service.switch is KillSwitchState.HALTED
        # Several failed attempts send one alert.
        assert [item for item in service.phone.sent() if item[0] == "critical"] == [
            ("critical", "market_history_unavailable")
        ]
        # The feed never started, so nothing could drive the trading cycle.
        assert service.feed.runs == 0
        assert service.broker.submitted == []
        assert service.stored_candles() == 0

    assert service.runtime_status == "stopped"
    assert service.application.state.paper_runtime.task.cancelled()


async def test_complete_history_still_starts_the_feed_at_once(tmp_path, monkeypatch) -> None:
    service = Service(tmp_path, monkeypatch, complete)

    async with service.running():
        await until(lambda: service.feed.runs == 1)
        assert service.runtime_status == "running"
        assert service.coinbase.requests == 1
        assert service.phone.alerts == []


async def test_a_slow_alert_destination_does_not_hold_up_startup(tmp_path, monkeypatch) -> None:
    service = Service(tmp_path, monkeypatch, gap)
    service.phone.never_answers = True

    async with service.running() as client:
        assert (await client.get("/health")).status_code == 200
        assert service.runtime_status == "failed"
        assert service.switch is KillSwitchState.RUNNING


# --- it recovers by itself -----------------------------------------------------------------


@pytest.mark.parametrize("failure", FAILURES)
async def test_the_feed_starts_by_itself_once_the_history_is_complete(
    tmp_path, monkeypatch, failure
) -> None:
    service = Service(tmp_path, monkeypatch, failure)

    async with service.running():
        await until(lambda: service.coinbase.requests >= 3)
        assert service.feed.runs == 0

        service.coinbase.answer = complete
        await until(lambda: service.feed.runs == 1 and len(service.phone.alerts) == 2)

        assert service.runtime_status == "running"
        assert service.switch is KillSwitchState.RUNNING
        assert service.phone.sent() == [
            ("critical", "market_history_unavailable"),
            ("info", "market_history_loaded"),
        ]
        assert "kill switch is running" in service.phone.alerts[-1].message
        requests = service.coinbase.requests
        await asyncio.sleep(0.05)
        assert service.coinbase.requests == requests  # the retries ended


@pytest.mark.parametrize("control", ["pause", "emergency-stop"])
async def test_recovered_history_never_rearms_a_stopped_kill_switch(
    tmp_path, monkeypatch, control
) -> None:
    service = Service(tmp_path, monkeypatch, gap)

    async with service.running() as client:
        assert (await client.post(f"/operator/{control}")).status_code == 200
        stopped = service.switch
        assert stopped is not KillSwitchState.RUNNING

        service.coinbase.answer = complete
        await until(lambda: service.feed.runs == 1)
        await until(lambda: ("info", "market_history_loaded") in service.phone.sent())

        assert service.switch is stopped
        assert f"kill switch is {stopped.value}" in service.phone.alerts[-1].message


async def test_a_feed_that_dies_after_the_recovery_still_halts_trading(
    tmp_path, monkeypatch
) -> None:
    service = Service(tmp_path, monkeypatch, gap)
    service.feed.ends_at_once = True

    async with service.running():
        service.coinbase.answer = complete
        await until(lambda: ("critical", "market_data_stopped") in service.phone.sent())

        assert service.switch is KillSwitchState.HALTED
        assert service.runtime_status == "failed"


async def test_the_feed_waits_until_every_symbols_history_is_complete(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr("app.paper_runtime.STARTUP_RETRY_SECONDS", 0.01)
    feed = Feed()
    instance, cycle, phone = runtime(tmp_path, quote=None, ingestor=feed)
    instance.config = replace(instance.config, symbols=("BTC-USD", "ETH-USD"))
    attempts: list[str] = []
    eth_is_complete = False

    async def backfill(symbol: str, *_args, **_kwargs) -> int:
        attempts.append(symbol)
        if symbol == "ETH-USD" and not eth_is_complete:
            raise RuntimeError("gap")
        return 0

    monkeypatch.setattr(instance.backfiller, "run", backfill)
    monkeypatch.setattr(instance.store, "latest_opened_at", lambda *_args: utc_now())

    await instance.start()
    try:
        await until(lambda: attempts.count("ETH-USD") >= 3)
        assert feed.runs == 0
        assert "ETH-USD" in instance.operator.snapshot.runtime_detail
        assert "ETH-USD" in phone.alerts[0].message

        eth_is_complete = True
        await until(lambda: feed.runs == 1)
        assert instance.operator.snapshot.runtime_status == "running"
        assert cycle.states == []
    finally:
        await instance.stop()


async def test_history_that_loads_but_stores_nothing_is_not_enough_to_start(
    tmp_path, monkeypatch
) -> None:
    feed = Feed()
    instance, _cycle, _phone = runtime(tmp_path, quote=None, ingestor=feed)
    monkeypatch.setattr(instance.store, "latest_opened_at", lambda *_args: None)

    await instance.start()
    try:
        assert instance.operator.snapshot.runtime_status == "failed"
        assert feed.runs == 0
    finally:
        await instance.stop()


def test_a_retry_comes_after_the_rest_clients_circuit_breaker_lets_requests_through() -> None:
    assert STARTUP_RETRY_SECONDS > CircuitBreaker().recovery_timeout


# --- configuration errors still refuse to start --------------------------------------------


@pytest.mark.parametrize("answer", [complete, gap, rest_error])
@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("PAPER_RUNTIME_ENABLED", "sometimes"),
        ("PAPER_SYMBOLS", "BTC"),
        ("PAPER_SYMBOLS", "BTC-USD,ETH-USD"),
        ("PAPER_HISTORY_BARS", "301"),
        ("PAPER_STRATEGY_SLOW_BARS", "3"),
        ("PAPER_ORDER_QUANTITY", "NaN"),
        # A venue-rules start whose broker publishes no rules.
        ("PAPER_ORDER_QUANTITIES", "BTC-USD:0.0001"),
        ("RECONCILE_INTERVAL_SECONDS", "soon"),
    ],
)
async def test_a_configuration_error_still_refuses_to_start(
    tmp_path, monkeypatch, name, value, answer
) -> None:
    service = Service(tmp_path, monkeypatch, answer)
    monkeypatch.setenv(name, value)

    with pytest.raises(StartupGuardError):
        async with service.running():
            pytest.fail("the service started with an invalid configuration")

    assert service.coinbase.requests == 0
    assert service.feed.runs == 0
    assert service.phone.alerts == []
