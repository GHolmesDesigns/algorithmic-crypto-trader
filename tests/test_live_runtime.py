"""The live trading loop (#223): one confirmed cycle against a fake Coinbase, and refusals."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Any

import httpx
import pytest
from api.alerts import AlertRouter
from app.main import create_app, start_scheduled_reconciliation
from app.paper_runtime import INTERVAL, live_runtime_environ, start_paper_runtime
from brokers.coinbase import CoinbaseBroker
from brokers.http import ProviderError
from core.guards import CredentialScope, StartupSettings
from core.models import Candle, OrderStatus, Quote, TradingMode, utc_now
from data.storage import InMemoryCandleStore
from db.models import Base
from db.session import create_database_engine
from risk.live_limits import load_live_limits

from tests.gate_support import COINBASE_PREFIX, FakeCoinbase
from tests.operator_support import LIVE_LIMIT_ENV

PRODUCT = {
    "product_id": "BTC-USD",
    "base_min_size": "0.00000001",
    "base_increment": "0.00000001",
    "quote_increment": "0.01",
    "price_increment": "0.01",
    "quote_min_size": "1",
    "is_disabled": False,
    "trading_disabled": False,
    "cancel_only": False,
    "limit_only": False,
    "auction_mode": False,
}


class Venue(FakeCoinbase):
    product: dict[str, Any] = PRODUCT

    async def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix(COINBASE_PREFIX)
        if path == "/market/products/BTC-USD":
            assert "authorization" not in request.headers
            return httpx.Response(200, json=self.product, request=request)
        if path.endswith("/ticker"):
            assert path == "/market/products/BTC-USD/ticker"
            assert request.url.params["limit"] == "1"
        return await super().handler(request)


def bars() -> list[Candle]:
    """Falling closes then a jump, so the fast average crosses above the slow one."""

    start = utc_now().replace(second=0, microsecond=0) - INTERVAL * 12
    result = []
    for index, offset in enumerate((90, 80, 70, 60, 50, 40, 30, 20, 10, 400)):
        price = Decimal("59600") + offset
        opened = start + INTERVAL * index
        result.append(
            Candle(
                symbol="BTC-USD",
                interval="FIVE_MINUTE",
                opened_at=opened,
                closed_at=opened + INTERVAL,
                open=price,
                high=price + 2,
                low=price - 2,
                close=price,
                volume=Decimal("1"),
                source="test",
                as_of=opened + INTERVAL,
                ingested_at=opened + INTERVAL,
            )
        )
    return result


class Stream:
    on_candle: Any = None
    gap_fill: Any = None
    on_disconnect: Any = None
    on_healthy: Any = None

    def __init__(self, price: Decimal) -> None:
        self.last_candle_at: dict[str, Any] = {}
        self.price = price

    async def run(self, stop: asyncio.Event, *, max_connections: int | None = None) -> None:
        await stop.wait()

    def require_fresh_quote(self, product_id: str, *, now: Any = None) -> Quote:
        return Quote(
            symbol=product_id, bid=self.price, ask=self.price, as_of=utc_now(), source="test"
        )


class History:
    """Stands in for the public candle client; the bars are already in the store."""

    async def close(self) -> None:
        return None


class Harness:
    def __init__(self, tmp_path, monkeypatch) -> None:
        self.url = f"sqlite+pysqlite:///{tmp_path / 'live.db'}"
        monkeypatch.setenv("APP_ENV", "test")
        monkeypatch.setenv("KILL_SWITCH_FILE", str(tmp_path / "kill-switch.json"))
        for name, value in LIVE_LIMIT_ENV.items():
            monkeypatch.setenv(name, value)
        # Size the limits to the fake venue's price and balances.
        monkeypatch.setenv("LIVE_MAX_TRADE_NOTIONAL", "100")
        monkeypatch.setenv("LIVE_MAX_AGGREGATE_ALLOCATION", "200")
        monkeypatch.setenv("LIVE_MIN_CASH_RESERVE", "10")
        monkeypatch.setenv("LIVE_MAX_SYMBOL_POSITIONS", "BTC-USD:0.001")
        monkeypatch.setenv("LIVE_ORDER_QUANTITIES", "BTC-USD:0.0001")
        engine = create_database_engine(self.url, TradingMode.LIVE)
        Base.metadata.create_all(engine)
        engine.dispose()
        self.venue = Venue()
        self.venue.price = Decimal("60000")
        self.environ = {"LIVE_RUNTIME_ENABLED": "1", "PAPER_SYMBOLS": "ETH-USD"}
        self.broker = CoinbaseBroker(
            token_provider=lambda _method, _path: "gate-token",
            client=httpx.AsyncClient(transport=httpx.MockTransport(self.venue.handler)),
        )
        self.app = create_app(
            StartupSettings(
                trading_mode=TradingMode.LIVE,
                credential_scope=CredentialScope.TRADE,
                live_confirmation="I_UNDERSTAND_LIVE_TRADING",
                database_url=self.url,
                log_level="INFO",
            ),
            broker=self.broker,
            alert_router=AlertRouter(),
        )
        self.stop_reconciliation: Any = None
        self.runtime: Any = None

    async def start(self):
        self.stop_reconciliation = start_scheduled_reconciliation(self.app, interval_seconds=3600)
        self.history = bars()
        self.runtime = await start_paper_runtime(
            self.app,
            environ=self.environ,
            rest_client=History(),
            ingestor=Stream(self.history[-1].close),
        )
        return self.runtime

    async def trade(self) -> None:
        runtime = await self.start()
        # SQLite drops time zones; the candle store is not what this test is about.
        runtime.store = InMemoryCandleStore()
        runtime.store.upsert_many(tuple(self.history[:-1]))
        await runtime.on_candle(self.history[-1])

    async def close(self) -> None:
        if self.runtime is not None:
            await self.runtime.stop()
        if self.stop_reconciliation is not None:
            await self.stop_reconciliation()
        await self.broker.close()

    @property
    def detail(self) -> str:
        return self.app.state.operator_state.snapshot.runtime_detail

    @property
    def submitted(self) -> bool:
        return ("POST", "/orders") in self.venue.requests


@pytest.fixture
def harness(tmp_path, monkeypatch):
    async def no_history_load(self) -> None:
        return None

    monkeypatch.setattr("app.paper_runtime.PaperRuntime._load_history", no_history_load)
    return Harness(tmp_path, monkeypatch)


@pytest.mark.asyncio
async def test_a_confirmed_live_setup_runs_one_cycle_to_a_persisted_order(harness) -> None:
    try:
        await harness.trade()

        assert harness.submitted, harness.detail
        (client_order_id,) = harness.venue.orders
        order = harness.app.state.execution.store.get(client_order_id)
        assert order.request.quantity == Decimal("0.0001")
        assert order.status is OrderStatus.FILLED
        assert harness.runtime.config.symbols == ("BTC-USD",)
    finally:
        await harness.close()


@pytest.mark.asyncio
async def test_live_stays_off_until_the_runtime_is_enabled(harness) -> None:
    harness.environ.pop("LIVE_RUNTIME_ENABLED")
    harness.environ["PAPER_RUNTIME_ENABLED"] = "1"
    try:
        assert await harness.start() is None
        assert harness.detail == "LIVE_RUNTIME_ENABLED is false"
        assert not harness.venue.requests
    finally:
        await harness.close()


@pytest.mark.asyncio
async def test_a_halted_kill_switch_keeps_live_from_starting(harness) -> None:
    harness.app.state.kill_switch.trip("review needed")
    try:
        assert await harness.start() is None
        assert harness.detail == "the kill switch is halted; live trading not started"
        assert not harness.submitted
    finally:
        await harness.close()


@pytest.mark.asyncio
async def test_an_unresolved_order_keeps_live_from_starting(harness, monkeypatch) -> None:
    harness.stop_reconciliation = start_scheduled_reconciliation(harness.app, interval_seconds=3600)
    monkeypatch.setattr(harness.app.state.execution.store, "pending", lambda: ("order",))
    try:
        runtime = await start_paper_runtime(harness.app, environ=harness.environ)
        assert runtime is None
        assert harness.detail == "1 order(s) are unresolved; live trading not started"
    finally:
        await harness.close()


@pytest.mark.asyncio
async def test_a_product_that_cannot_take_market_orders_is_refused(harness) -> None:
    harness.venue.product = {**PRODUCT, "limit_only": True}
    try:
        with pytest.raises(RuntimeError, match="no usable order rules"):
            await harness.start()
        assert not harness.submitted
    finally:
        await harness.close()


@pytest.mark.asyncio
async def test_rules_for_another_product_are_not_used(harness) -> None:
    harness.venue.product = {**PRODUCT, "product_id": "ETH-USD"}
    with pytest.raises(ProviderError, match="another product"):
        await harness.broker.get_symbol_rules("BTC-USD")
    await harness.close()


@pytest.mark.asyncio
async def test_a_limit_below_the_order_is_refused_by_the_risk_gate(harness, monkeypatch) -> None:
    monkeypatch.setenv("LIVE_MAX_TRADE_NOTIONAL", "1")
    harness.app.state.live_limits = load_live_limits()
    try:
        await harness.trade()
        assert not harness.submitted
        assert "trade" in harness.detail.lower(), harness.detail
    finally:
        await harness.close()


def test_paper_symbol_settings_cannot_add_to_live(monkeypatch) -> None:
    for name, value in LIVE_LIMIT_ENV.items():
        monkeypatch.setenv(name, value)
    limits = load_live_limits()

    values = live_runtime_environ(
        {"PAPER_SYMBOLS": "DOGE-USD", "PAPER_ORDER_QUANTITIES": "DOGE-USD:1000"}, limits
    )

    assert values["PAPER_SYMBOLS"] == ",".join(limits.order_quantities)
    assert "DOGE" not in values["PAPER_ORDER_QUANTITIES"]


@pytest.mark.parametrize("mode", ["live", "paper"])
def test_operator_pages_say_live_only_in_live(mode, monkeypatch) -> None:
    for name, value in LIVE_LIMIT_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("OPERATOR_TOKEN", "operator-test-token")
    app = create_app(
        StartupSettings(
            trading_mode=TradingMode(mode),
            credential_scope=CredentialScope.TRADE if mode == "live" else CredentialScope.VIEW,
            live_confirmation="I_UNDERSTAND_LIVE_TRADING" if mode == "live" else "",
            database_url="sqlite://",
            log_level="INFO",
        )
    )

    async def fetch(path: str) -> str:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get(
                path,
                headers={"x-operator-token": "operator-test-token", "Accept": "text/html"},
            )
        assert response.status_code == 200
        return response.text

    for path in ("/operator", "/operator/system"):
        page = asyncio.run(fetch(path))
        assert ('class="live-banner"' in page) is (mode == "live"), path
