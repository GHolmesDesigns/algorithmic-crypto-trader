"""#206: an exchange outage at startup must not take the service down.

With ``PAPER_ORDER_QUANTITIES`` set, the app reads each coin's order rules from the broker at
every start. A timeout or a maintenance window there failed the whole startup, so the app
restarted in a loop with no dashboard, kill switch, or reconciliation. These tests drive the
service's real lifespan and the real Gemini adapter: the app stays up without trading, says so,
and starts the feed by itself once every coin's own rules are read. A refusal that will not
clear on its own still refuses to start.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from copy import deepcopy
from decimal import Decimal
from typing import Any

import httpx
import pytest
from app.paper_runtime import (
    STARTUP_RETRY_SECONDS,
    ExchangeRulesUnavailable,
    PaperRuntimeConfig,
    resolve_constraints,
)
from brokers.gemini import GeminiBroker
from brokers.http import (
    ProviderError,
    ProviderHTTPError,
    ProviderTimeoutError,
    ProviderTransportError,
)
from core.guards import StartupGuardError
from core.models import Balance, KillSwitchState, utc_now
from core.resilience import CircuitBreaker, CircuitOpen, TokenBucketRateLimiter
from portfolio.reconciliation import PortfolioState
from risk.engine import ExchangeConstraints

from tests.gate_support import FakeGeminiSandbox
from tests.test_per_symbol_rules import (
    BTC,
    BTC_RULES,
    ETH,
    ETH_RULES,
    SANDBOX_DETAILS,
    TWO,
    PublishedRules,
)
from tests.test_startup_market_data import Handler, Service, complete, gap, until

DETAILS = "/v1/symbols/details/"
UNAVAILABLE = ("critical", "exchange_rules_unavailable")
LOADED = ("info", "exchange_rules_loaded")


# --- what the Gemini Sandbox answers -------------------------------------------------------


def status(code: int) -> Handler:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(code, json={"result": "error", "reason": "Test"}, request=request)

    return answer


def timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("no answer", request=request)


def unreachable(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("no connection", request=request)


OUTAGES = [
    pytest.param(status(503), id="maintenance"),
    pytest.param(status(502), id="bad gateway"),
    pytest.param(status(429), id="rate limited"),
    pytest.param(timeout, id="timeout"),
    pytest.param(unreachable, id="unreachable"),
]


class Sandbox(FakeGeminiSandbox):
    """The Sandbox with its public symbol details; ``outage`` can start and end while it runs."""

    def __init__(self) -> None:
        super().__init__()
        self.details: dict[str, Any] = deepcopy(SANDBOX_DETAILS)
        self.outage: Handler | None = None
        self.down: Callable[[str], bool] = lambda path: path.startswith(DETAILS)
        self.rules_read = 0

    async def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith(DETAILS):
            self.rules_read += 1
        if self.outage is not None and self.down(path):
            return self.outage(request)
        if not path.startswith(DETAILS):
            return await super().handler(request)
        answer = self.details.get(path.removeprefix(DETAILS))
        if callable(answer):
            return answer(request)
        return httpx.Response(200, json=answer, request=request)

    def orders_sent(self) -> int:
        return sum(path == "/v1/order/new" for path, _ in self.requests)


class GeminiService(Service):
    """The service with two coins and the real Gemini adapter, which the Sandbox answers."""

    def __init__(self, tmp_path, monkeypatch, *, outage: Handler | None = None) -> None:
        super().__init__(tmp_path, monkeypatch, complete)
        self.sandbox = Sandbox()
        self.sandbox.outage = outage
        # Retries here are milliseconds apart, so the adapter's own pacing must not hold them back.
        self.broker = GeminiBroker(
            api_key="sandbox-key",
            api_secret="sandbox-secret",
            client=httpx.AsyncClient(transport=httpx.MockTransport(self.sandbox.handler)),
            rate_limiter=TokenBucketRateLimiter(10_000, 10_000),
            circuit_breaker=CircuitBreaker(failure_threshold=10_000),
            backoff_base_seconds=0,
        )
        for name, value in TWO.items():
            monkeypatch.setenv(name, value)

    async def baseline(self) -> PortfolioState:
        cash = self.sandbox.balances["USD"]
        return PortfolioState(
            balances=(Balance(asset="USD", available=cash, hold=Decimal("0"), as_of=utc_now()),)
        )

    @property
    def reconciliation(self):
        return self.application.state.operator_state.scheduled_reconciliation.status

    @property
    def limits(self) -> dict[str, ExchangeConstraints]:
        """The exchange limits the risk gate checks orders against; none means refused."""

        return dict(self.application.state.paper_runtime.cycle.risk_inputs.constraints)


# --- the app stays up, without trading -----------------------------------------------------


@pytest.mark.parametrize("outage", OUTAGES)
async def test_unreadable_rules_at_startup_leave_the_app_up_and_not_trading(
    tmp_path, monkeypatch, outage
) -> None:
    service = GeminiService(tmp_path, monkeypatch, outage=outage)

    async with service.running() as client:
        await until(lambda: service.sandbox.rules_read >= 12)
        await until(lambda: service.reconciliation.clean_runs >= 2)
        state = (await client.get("/operator/state")).json()
        dashboard = await client.get("/operator")
        stop = await client.post("/operator/emergency-stop")

        assert state["runtime"]["status"] == "failed"
        assert "exchange rules for BTC-USD" in state["runtime"]["detail"]
        assert "not trading, retrying" in state["runtime"]["detail"]
        assert state["strategies"][0]["status"] == "unhealthy"
        assert state["reconciliation"]["last_result"] == "clean"
        assert dashboard.status_code == 200
        # The unreadable rules leave the kill switch alone, and the operator can still use it.
        assert state["risk"]["kill_switch"] == "running"
        assert stop.status_code == 200
        assert service.switch is KillSwitchState.HALTED
        # Several failed attempts send one alert.
        assert [item for item in service.phone.sent() if item[0] == "critical"] == [UNAVAILABLE]
        assert "nothing is being traded" in service.phone.alerts[0].message
        # The feed never started, and the risk gate has no limits to approve an order with.
        assert service.feed.runs == 0
        assert service.limits == {}
        assert service.sandbox.orders_sent() == 0
        assert service.coinbase.requests == 0

    assert service.runtime_status == "stopped"
    assert service.application.state.paper_runtime.task.cancelled()


async def test_one_coins_unreadable_rules_hold_back_every_coin(tmp_path, monkeypatch) -> None:
    service = GeminiService(tmp_path, monkeypatch, outage=status(503))
    service.sandbox.down = lambda path: path == f"{DETAILS}ethusd"

    async with service.running():
        await until(lambda: service.sandbox.rules_read >= 6)
        # BTC's rules were read each time. They are neither used alone nor lent to ETH.
        assert service.limits == {}
        assert service.feed.runs == 0
        assert "exchange rules for ETH-USD" in (
            service.application.state.operator_state.snapshot.runtime_detail
        )
        await until(lambda: service.phone.sent() == [UNAVAILABLE])
        assert "ETH-USD" in service.phone.alerts[0].message


# --- startup recovery and reconciliation during the same outage ------------------------------


@pytest.mark.parametrize("outage", OUTAGES)
async def test_startup_recovery_and_reconciliation_survive_a_full_outage(
    tmp_path, monkeypatch, outage
) -> None:
    service = GeminiService(tmp_path, monkeypatch, outage=outage)
    service.sandbox.down = lambda _path: True

    async with service.running() as client:
        await until(lambda: service.reconciliation.unavailable_runs >= 2)
        state = (await client.get("/operator/state")).json()

        # Recovery could not compare anything, so it halted trading, as it always has.
        assert state["recovery"]["status"] == "halted"
        assert service.switch is KillSwitchState.HALTED
        assert state["reconciliation"]["last_result"] == "unavailable"
        assert state["runtime"]["status"] == "failed"
        assert service.phone.sent().count(UNAVAILABLE) == 1

        service.sandbox.outage = None
        await until(lambda: service.feed.runs == 1 and LOADED in service.phone.sent())
        await until(lambda: service.reconciliation.last_result == "clean")

        assert service.runtime_status == "running"
        # Only the operator re-arms, and the notice says it is still halted.
        assert service.switch is KillSwitchState.HALTED
        notice = next(a for a in service.phone.alerts if a.condition == LOADED[1])
        assert "kill switch is halted" in notice.message
        assert service.sandbox.orders_sent() == 0


async def test_one_coin_without_its_own_order_size_starts_during_an_outage_as_before(
    tmp_path, monkeypatch
) -> None:
    service = GeminiService(tmp_path, monkeypatch, outage=status(503))
    service.sandbox.down = lambda _path: True
    for name in TWO:
        monkeypatch.delenv(name)

    async with service.running():
        await until(lambda: service.feed.runs == 1)
        assert service.runtime_status == "running"
        assert service.switch is KillSwitchState.HALTED
        assert service.sandbox.rules_read == 0
        assert set(service.limits) == {BTC}


# --- it recovers by itself -----------------------------------------------------------------


@pytest.mark.parametrize("outage", OUTAGES)
async def test_the_feed_starts_by_itself_once_every_coins_rules_are_read(
    tmp_path, monkeypatch, outage
) -> None:
    service = GeminiService(tmp_path, monkeypatch, outage=outage)

    async with service.running():
        await until(lambda: service.sandbox.rules_read >= 6)
        assert service.feed.runs == 0

        service.sandbox.outage = None
        await until(lambda: service.feed.runs == 1 and len(service.phone.alerts) == 2)

        assert service.runtime_status == "running"
        assert service.switch is KillSwitchState.RUNNING
        assert service.phone.sent() == [UNAVAILABLE, LOADED]
        assert "kill switch is running" in service.phone.alerts[-1].message
        # Each coin is checked against its own numbers.
        assert service.limits[BTC].min_quantity == BTC_RULES.min_quantity
        assert service.limits[ETH].min_quantity == ETH_RULES.min_quantity
        assert service.limits[BTC].quantity_increment == BTC_RULES.quantity_increment
        assert service.limits[ETH].quantity_increment == ETH_RULES.quantity_increment
        rules_read = service.sandbox.rules_read
        await asyncio.sleep(0.05)
        assert service.sandbox.rules_read == rules_read  # the retries ended


async def test_readable_rules_still_start_the_feed_at_once(tmp_path, monkeypatch) -> None:
    service = GeminiService(tmp_path, monkeypatch)

    async with service.running():
        await until(lambda: service.feed.runs == 1)
        assert service.runtime_status == "running"
        assert service.sandbox.rules_read == 2
        assert set(service.limits) == {BTC, ETH}
        assert service.phone.alerts == []


@pytest.mark.parametrize("control", ["pause", "emergency-stop"])
async def test_readable_rules_never_rearm_a_stopped_kill_switch(
    tmp_path, monkeypatch, control
) -> None:
    service = GeminiService(tmp_path, monkeypatch, outage=status(503))

    async with service.running() as client:
        assert (await client.post(f"/operator/{control}")).status_code == 200
        stopped = service.switch
        assert stopped is not KillSwitchState.RUNNING

        service.sandbox.outage = None
        await until(lambda: service.feed.runs == 1)
        await until(lambda: LOADED in service.phone.sent())

        assert service.switch is stopped
        assert f"kill switch is {stopped.value}" in service.phone.alerts[-1].message


async def test_rules_are_read_once_even_when_the_history_is_missing_next(
    tmp_path, monkeypatch
) -> None:
    service = GeminiService(tmp_path, monkeypatch, outage=status(503))
    service.coinbase.answer = gap

    async with service.running():
        await until(lambda: service.phone.sent() == [UNAVAILABLE])
        service.sandbox.outage = None
        await until(lambda: ("critical", "market_history_unavailable") in service.phone.sent())
        rules_read = service.sandbox.rules_read
        assert service.feed.runs == 0

        service.coinbase.answer = complete
        await until(lambda: service.feed.runs == 1 and len(service.phone.alerts) == 3)

        assert service.sandbox.rules_read == rules_read
        assert service.phone.sent() == [
            UNAVAILABLE,
            ("critical", "market_history_unavailable"),
            ("info", "market_history_loaded"),
        ]


def test_a_retry_comes_after_the_brokers_circuit_breaker_lets_requests_through() -> None:
    assert STARTUP_RETRY_SECONDS > CircuitBreaker().recovery_timeout


# --- what will not clear on its own still refuses to start -----------------------------------


def eth(**changes: Any) -> Callable[[GeminiService, Any], None]:
    def apply(service: GeminiService, _monkeypatch) -> None:
        service.sandbox.details["ethusd"].update(changes)

    return apply


def eth_answers(answer: Any) -> Callable[[GeminiService, Any], None]:
    def apply(service: GeminiService, _monkeypatch) -> None:
        service.sandbox.details["ethusd"] = answer

    return apply


def eth_quantity(value: str) -> Callable[[GeminiService, Any], None]:
    def apply(_service: GeminiService, monkeypatch) -> None:
        monkeypatch.setenv("PAPER_ORDER_QUANTITIES", f"BTC-USD:0.0001,ETH-USD:{value}")

    return apply


def html(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, text="<html>maintenance</html>", request=request)


REFUSALS = [
    pytest.param(eth(status="closed"), id="not open"),
    pytest.param(eth_answers(status(403)), id="forbidden"),
    pytest.param(eth_quantity("0.0010005"), id="off the step"),
    pytest.param(eth(status="cancel_only"), id="cancel only"),
    pytest.param(eth(symbol="BTCUSD"), id="another coin's rules"),
    pytest.param(eth(tick_size=None), id="no quantity step"),
    pytest.param(eth(min_order_size="0"), id="no minimum"),
    pytest.param(eth(quote_increment="none"), id="unreadable price step"),
    pytest.param(eth_answers([]), id="wrong shape"),
    pytest.param(eth_answers(html), id="not JSON"),
    pytest.param(eth_answers(status(400)), id="bad request"),
    pytest.param(eth_answers(status(404)), id="unknown coin"),
    pytest.param(eth_quantity("0.0005"), id="under the minimum"),
]


@pytest.mark.parametrize("refusal", REFUSALS)
async def test_a_refusal_that_will_not_clear_still_refuses_to_start(
    tmp_path, monkeypatch, refusal
) -> None:
    await assert_refuses(GeminiService(tmp_path, monkeypatch), refusal, monkeypatch)


@pytest.mark.parametrize("refusal", REFUSALS[:3])
async def test_another_coins_outage_does_not_hide_a_refusal(tmp_path, monkeypatch, refusal) -> None:
    service = GeminiService(tmp_path, monkeypatch, outage=status(503))
    service.sandbox.down = lambda path: path == f"{DETAILS}btcusd"
    await assert_refuses(service, refusal, monkeypatch)


async def assert_refuses(service: GeminiService, refusal, monkeypatch) -> None:
    refusal(service, monkeypatch)

    with pytest.raises(StartupGuardError, match="ETH-USD"):
        async with service.running():
            pytest.fail("the service started without ETH's own complete rules")

    assert service.coinbase.requests == 0
    assert service.feed.runs == 0
    assert service.phone.alerts == []


@pytest.mark.parametrize("refusal", REFUSALS[:3])
async def test_a_refusal_found_after_an_outage_never_trades(tmp_path, monkeypatch, refusal) -> None:
    service = GeminiService(tmp_path, monkeypatch, outage=status(503))
    refusal(service, monkeypatch)

    async with service.running() as client:
        await until(lambda: service.phone.sent() == [UNAVAILABLE])
        service.sandbox.outage = None
        await until(lambda: len(service.phone.alerts) == 2)
        state = (await client.get("/operator/state")).json()

        assert service.phone.sent() == [UNAVAILABLE, ("critical", "paper_runtime_refused")]
        assert "ETH-USD" in service.phone.alerts[-1].message
        assert "has stopped retrying" in service.phone.alerts[-1].message
        assert state["runtime"]["status"] == "failed"
        assert "ETH-USD" in state["runtime"]["detail"]
        assert "not trading, not retrying" in state["runtime"]["detail"]
        assert state["risk"]["kill_switch"] == "running"
        rules_read = service.sandbox.rules_read
        await asyncio.sleep(0.05)
        assert service.sandbox.rules_read == rules_read
        assert service.limits == {}
        assert service.feed.runs == 0
        assert service.coinbase.requests == 0

    assert service.runtime_status == "stopped"


# --- which failures are temporary ------------------------------------------------------------


@pytest.mark.parametrize(
    "failure",
    [
        ProviderTimeoutError("timed out"),
        ProviderTransportError("dropped"),
        CircuitOpen("open"),
        *(ProviderHTTPError(code, f"HTTP {code}") for code in (408, 429, 500, 502, 503, 504)),
    ],
    ids=repr,
)
async def test_a_temporary_failure_to_read_the_rules_may_be_retried(failure) -> None:
    broker = PublishedRules({BTC: BTC_RULES, ETH: failure})

    with pytest.raises(ExchangeRulesUnavailable, match="ETH-USD") as raised:
        await resolve_constraints(PaperRuntimeConfig.from_env(TWO), broker)

    assert raised.value.__cause__ is failure
    assert not isinstance(raised.value, StartupGuardError)


@pytest.mark.parametrize(
    "failure",
    [
        RuntimeError("unexpected"),
        ValueError("unreadable"),
        ProviderError("wrong shape"),
        *(ProviderHTTPError(code, f"HTTP {code}") for code in (400, 401, 403, 404, 418)),
    ],
    ids=repr,
)
async def test_any_other_failure_to_read_the_rules_refuses_to_start(failure) -> None:
    broker = PublishedRules({BTC: BTC_RULES, ETH: failure})

    with pytest.raises(StartupGuardError, match="ETH-USD could not be read"):
        await resolve_constraints(PaperRuntimeConfig.from_env(TWO), broker)
