"""Live mode starts only with every size and loss limit written down (#222)."""

from datetime import timedelta
from decimal import Decimal

import httpx
import pytest
from api.system_view import describe_limits
from app.main import create_app
from core.guards import CredentialScope, StartupGuardError, StartupSettings
from core.models import KillSwitchState, OrderSide, Quote, Signal, TradingMode, utc_now
from risk.engine import RiskInputs, RiskLimits, evaluate
from risk.live_limits import load_live_limits

VALID = {
    "LIVE_MAX_TRADE_NOTIONAL": "20",
    "LIVE_MAX_SYMBOL_POSITIONS": "BTC-USD:0.0005,ETH-USD:0.01",
    "LIVE_MAX_AGGREGATE_ALLOCATION": "50",
    "LIVE_MIN_CASH_RESERVE": "10",
    "LIVE_MAX_DAILY_LOSS": "5",
    "LIVE_MAX_DRAWDOWN": "0.05",
    "LIVE_ORDER_QUANTITIES": "BTC-USD:0.0001,ETH-USD:0.005",
}


@pytest.mark.parametrize("name", sorted(VALID))
@pytest.mark.parametrize("bad", [None, "", "0", "-1", "abc", "NaN", "Infinity"])
def test_an_unusable_limit_refuses_and_is_named(name: str, bad: str | None) -> None:
    environ = dict(VALID)
    if bad is None:
        del environ[name]
    else:
        environ[name] = f"BTC-USD:{bad}" if name.endswith(("QUANTITIES", "POSITIONS")) else bad

    with pytest.raises(StartupGuardError, match=name):
        load_live_limits(environ)


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("LIVE_MAX_DRAWDOWN", "1", "below 1"),
        ("LIVE_ORDER_QUANTITIES", "BTC-USD:0.0001", "same symbols"),
        ("LIVE_ORDER_QUANTITIES", "BTC-USD:1,ETH-USD:0.005", "exceeds"),
        ("LIVE_MAX_SYMBOL_POSITIONS", "BTC-USD:1,BTC-USD:2", "more than once"),
        ("LIVE_MAX_SYMBOL_POSITIONS", "0.5", "must look like"),
    ],
)
def test_contradictory_limits_refuse(name: str, value: str, message: str) -> None:
    with pytest.raises(StartupGuardError, match=message):
        load_live_limits({**VALID, name: value})


def decide(**changes: object) -> str | None:
    """The gate that refuses a small BTC buy after ``changes`` to its inputs."""

    signal = Signal(
        symbol=changes.pop("symbol", "BTC-USD"),
        side=changes.pop("side", OrderSide.BUY),
        quantity=Decimal("0.0001"),
        strategy_version="test",
    )
    now = utc_now()
    inputs = {
        "kill_switch": KillSwitchState.RUNNING,
        "operator_paused": False,
        "trading_window_open": True,
        "broker_healthy": True,
        "quote": Quote(
            symbol=signal.symbol,
            bid=Decimal("100000"),
            ask=Decimal("100000"),
            as_of=now - timedelta(seconds=1),
            source="test",
        ),
        "reference_price": Decimal("100000"),
        "expected_price": Decimal("100000"),
        "volatility": Decimal("0"),
        "duplicate_signal_ids": frozenset(),
        "symbol_cooldown_clear": True,
        "open_positions": 0,
        "open_notional": Decimal("0"),
        "symbol_position": Decimal("0"),
        "aggregate_allocation": Decimal("0"),
        "available_cash": Decimal("1000"),
        "daily_loss": Decimal("0"),
        "drawdown": Decimal("0"),
        "estimated_slippage": Decimal("0"),
        "now": now,
        **changes,
    }
    return evaluate(signal, RiskInputs(**inputs), load_live_limits(VALID).risk).failed_gate


@pytest.mark.parametrize(
    ("changes", "gate"),
    [
        # Every limit passes; the decision stops at the missing exchange rules.
        ({}, "exchange_constraints"),
        (
            {"expected_price": Decimal("300000"), "reference_price": Decimal("300000")},
            "trade_notional",
        ),
        ({"symbol_position": Decimal("0.0005")}, "symbol_position"),
        ({"symbol": "SOL-USD"}, "symbol_position"),
        ({"aggregate_allocation": Decimal("45")}, "aggregate_allocation"),
        ({"available_cash": Decimal("15")}, "cash_reserve"),
        ({"daily_loss": Decimal("6")}, "daily_loss"),
        ({"drawdown": Decimal("0.06")}, "drawdown"),
    ],
)
def test_a_buy_over_a_live_limit_is_refused_by_its_gate(changes: dict, gate: str) -> None:
    assert decide(**changes) == gate


def test_a_sell_is_not_trapped_by_the_position_limit() -> None:
    gate = decide(side=OrderSide.SELL, symbol_position=Decimal("1"))

    assert gate == "exchange_constraints"


def test_live_mode_does_not_start_without_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in VALID:
        monkeypatch.delenv(name, raising=False)
    live = StartupSettings(
        TradingMode.LIVE, CredentialScope.TRADE, "I_UNDERSTAND_LIVE_TRADING", "sqlite://", "INFO"
    )

    with pytest.raises(StartupGuardError, match="LIVE_"):
        create_app(live)


def test_other_modes_need_no_live_settings_and_keep_the_defaults() -> None:
    paper = StartupSettings(TradingMode.PAPER, CredentialScope.NONE, "", "sqlite://", "INFO")

    assert create_app(paper).state.live_limits is None
    assert RiskLimits().symbol_position_limits is None
    assert ("Largest single trade", "$1000") in describe_limits(RiskLimits(), None)["rows"]


def test_the_limits_in_force_are_described() -> None:
    limits = load_live_limits(VALID)

    rows = dict(describe_limits(limits.risk, limits.order_quantities)["rows"])

    assert rows["Drawdown"] == "5.00%"
    assert rows["BTC-USD position"] == "0.0005"
    assert rows["ETH-USD order size"] == "0.005"


@pytest.mark.asyncio
async def test_the_system_page_shows_the_limits_in_force(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("OPERATOR_TOKEN", "operator-test-token")
    for name, value in VALID.items():
        monkeypatch.setenv(name, value)
    live = StartupSettings(
        TradingMode.LIVE, CredentialScope.TRADE, "I_UNDERSTAND_LIVE_TRADING", "sqlite://", "INFO"
    )
    transport = httpx.ASGITransport(app=create_app(live))

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(
            "/operator/system",
            headers={"x-operator-token": "operator-test-token", "Accept": "text/html"},
        )

    assert response.status_code == 200
    assert "Set by the live settings." in response.text
    assert "ETH-USD order size" in response.text
