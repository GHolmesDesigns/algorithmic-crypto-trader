"""An answer the broker gave but that cannot be used is not an outage: it halts at once (#210).

Scheduled reconciliation runs here through the real adapters, so the error each one raises is
the error the halt decision sees.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import count
from typing import Any

import httpx
import pytest
from brokers.coinbase import CoinbaseBroker
from brokers.gemini import GeminiBroker
from brokers.http import ProviderError, is_transient_provider_failure
from core.models import KillSwitchState
from core.resilience import TokenBucketRateLimiter
from portfolio.scheduler import ScheduledReconciler

from tests.test_phase1_gate_coinbase_fixtures import accounts_page
from tests.test_reconciliation_outage_tolerance import (
    RecordingSwitch,
    scheduler_for,
    tracked_order,
)

Answer = Callable[[httpx.Request], httpx.Response]

USD = {"currency": "USD", "amount": "1000.00", "available": "1000.00", "type": "exchange"}
BTC_WITHOUT_AMOUNT = {"currency": "BTC", "available": "1", "type": "exchange"}


def ok(body: Any) -> Answer:
    return lambda _request: httpx.Response(200, json=body)


def failing(status: int) -> Answer:
    return lambda _request: httpx.Response(
        status, headers={"retry-after": "0"}, json={"result": "error", "reason": "Maintenance"}
    )


def endless(key: str, rows: list[Any]) -> Answer:
    """A listing that always has another page."""

    pages = count(1)
    return lambda _request: httpx.Response(
        200, json={key: rows, "has_next": True, "cursor": f"page-{next(pages)}"}
    )


GEMINI_READABLE = ok([USD])
COINBASE_READABLE = ok(accounts_page(["USD"], cursor="", has_next=False))
COINBASE_ACCOUNTS = accounts_page(["USD"], cursor="", has_next=False)["accounts"]


@dataclass
class Service:
    """Scheduled reconciliation over a real adapter; ``answer`` is what the venue says next."""

    answer: Answer
    switch: RecordingSwitch = field(default_factory=RecordingSwitch)
    details: list[str] = field(default_factory=list)

    def client(self) -> httpx.AsyncClient:
        async def handler(request: httpx.Request) -> httpx.Response:
            return self.answer(request)

        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    def gemini(self) -> GeminiBroker:
        return GeminiBroker(
            api_key="sandbox-key",
            api_secret="sandbox-secret",
            client=self.client(),
            rate_limiter=TokenBucketRateLimiter(1000, 1000),
        )

    def coinbase(self) -> CoinbaseBroker:
        return CoinbaseBroker(
            client=self.client(),
            auth_token="test-token",
            rate_limiter=TokenBucketRateLimiter(1000, 1000),
        )

    async def scheduler(self, broker: GeminiBroker | CoinbaseBroker) -> ScheduledReconciler:
        return await scheduler_for(broker, self.switch, self.details, unavailable_threshold=3)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(ok({"balances": [USD]}), id="balances are not a list"),
        pytest.param(ok([USD, BTC_WITHOUT_AMOUNT]), id="a balance row has no amount"),
        pytest.param(lambda _request: httpx.Response(200), id="nothing at all"),
        pytest.param(
            lambda _request: httpx.Response(200, html="<h1>Down for maintenance</h1>"),
            id="a web page instead of data",
        ),
    ],
)
async def test_unusable_gemini_balances_halt_on_the_first_run(answer: Answer) -> None:
    service = Service(GEMINI_READABLE)
    scheduler = await service.scheduler(service.gemini())

    service.answer = answer
    assert await scheduler.run_once() is None

    assert service.switch.state is KillSwitchState.HALTED
    assert service.switch.reasons == ["broker unavailable during reconciliation"]
    assert service.details == ["broker state could not be read"]


@pytest.mark.asyncio
async def test_an_unusable_answer_during_an_outage_halts_without_waiting_for_the_limit() -> None:
    service = Service(GEMINI_READABLE)
    scheduler = await service.scheduler(service.gemini())

    service.answer = failing(503)
    await scheduler.run_once()
    assert service.switch.state is KillSwitchState.RUNNING
    service.answer = ok({"balances": [USD]})
    await scheduler.run_once()

    assert service.switch.state is KillSwitchState.HALTED
    assert service.switch.reasons == ["broker unavailable during reconciliation"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(
            ok(accounts_page(["USD"], cursor="same", has_next=True)), id="paging does not advance"
        ),
        pytest.param(endless("accounts", COINBASE_ACCOUNTS), id="paging never ends"),
    ],
)
async def test_unusable_coinbase_accounts_halt_on_the_first_run(answer: Answer) -> None:
    service = Service(COINBASE_READABLE)
    scheduler = await service.scheduler(service.coinbase())

    service.answer = answer
    assert await scheduler.run_once() is None

    assert service.switch.state is KillSwitchState.HALTED
    assert service.switch.reasons == ["broker unavailable during reconciliation"]
    assert service.details == ["broker state could not be read"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(
            ok({"orders": [], "has_next": True, "cursor": ""}), id="more pages but no cursor"
        ),
        pytest.param(endless("orders", []), id="the search never ends"),
    ],
)
async def test_an_unfinished_coinbase_order_search_halts_on_the_first_run(answer: Answer) -> None:
    service = Service(COINBASE_READABLE)
    scheduler = await service.scheduler(service.coinbase())
    scheduler.observe(tracked_order(), ())

    service.answer = answer
    assert await scheduler.run_once() is None

    assert service.switch.state is KillSwitchState.HALTED
    assert service.switch.reasons == ["open orders could not be refreshed"]
    assert service.details == ["open orders could not be refreshed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [500, 502, 503, 429])
@pytest.mark.parametrize("venue", ["gemini", "coinbase"])
async def test_a_real_outage_is_still_tolerated(venue: str, status: int) -> None:
    service = Service(GEMINI_READABLE if venue == "gemini" else COINBASE_READABLE)
    broker = service.gemini() if venue == "gemini" else service.coinbase()
    scheduler = await service.scheduler(broker)

    service.answer = failing(status)
    assert await scheduler.run_once() is None

    assert service.switch.state is KillSwitchState.RUNNING and service.switch.reasons == []
    assert service.details == ["broker state could not be read; run 1 of 3 before trading halts"]


@pytest.mark.asyncio
async def test_a_quote_or_key_permissions_of_the_wrong_shape_is_not_an_outage() -> None:
    service = Service(ok(["not an object"]))

    with pytest.raises(ProviderError, match="ticker response was not an object") as quote:
        await service.gemini().get_quote("BTC-USD")
    with pytest.raises(ProviderError, match="key permissions response was not") as permissions:
        await service.coinbase().key_permissions()

    assert is_transient_provider_failure(quote.value) is False
    assert is_transient_provider_failure(permissions.value) is False
