"""A reply that makes no sense is never read as "the exchange has no such order" (#212).

``ExecutionEngine.submit`` sends an order when the exchange says it has none, and ``OrderCloser``
closes a saved order on the same answer. Both run here through the real adapters over
``httpx.MockTransport``, with an exchange that already holds the order and then answers its lookup
with something unusable, always with HTTP 200. Only a definite "no such order" may return ``None``;
the rest raise ``UnusableResponseError``, so nothing is sent twice and nothing is closed.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from uuid import uuid4

import httpx
import pytest
from brokers.coinbase import COINBASE_SANDBOX_REST_URL, CoinbaseBroker
from brokers.gemini import GeminiBroker
from brokers.http import UnusableResponseError, is_transient_provider_failure
from core.models import (
    KillSwitchState,
    OrderRequest,
    OrderSide,
    OrderStatus,
    OrderType,
    RiskApproval,
)
from core.resilience import TokenBucketRateLimiter
from execution.closure import LOOKUP_NOT_FOUND, ClosureCode, OrderCloser
from execution.engine import ExecutionEngine, InMemoryOrderStore

from tests.test_reconciliation_outage_tolerance import tracked_order
from tests.test_unusable_broker_answers import COINBASE_READABLE, GEMINI_READABLE, Service

Reply = dict[str, Any]

# What an exchange could send with HTTP 200 that is neither an order nor "no such order".
GARBLED: dict[str, Reply] = {
    "empty body": {"content": b""},
    "null": {"content": b"null", "headers": {"content-type": "application/json"}},
    "empty object": {"json": {}},
    "list of text": {"json": ["maintenance"]},
    "web page": {"html": "<h1>Down for maintenance</h1>"},
    "error object": {"json": {"result": "error", "reason": "Maintenance"}},
}
GARBLED_IDS = list(GARBLED)
VENUES = ["gemini", "coinbase"]

OTHER_GEMINI_ORDER = {
    "order_id": "7",
    "client_order_id": "someone-else",
    "is_live": True,
    "is_cancelled": False,
    "executed_amount": "0",
}


def make_request(*, symbol: str = "BTC-USD") -> tuple[OrderRequest, RiskApproval]:
    order = OrderRequest(
        signal_id=uuid4(),
        strategy_version="garbled-lookup",
        symbol=symbol,
        side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        quantity=Decimal("0.01"),
        limit_price=Decimal("100"),
        correlation_id=uuid4(),
    )
    return order, RiskApproval(
        signal_id=order.signal_id,
        approved=True,
        reason="garbled lookup",
        correlation_id=order.correlation_id,
    )


def response(reply: Reply) -> httpx.Response:
    return httpx.Response(200, **reply)


@dataclass
class Exchange:
    """An exchange that takes orders and answers every lookup with a scripted reply.

    ``lookup`` is the answer to a status lookup (Coinbase: Get Order, the order search, and the
    account listing) and ``fills`` the answer to a fills read; either is an HTTP status (an int) or
    the keyword arguments of a 200 reply. ``created`` records every order the exchange was asked
    to create, so a second order shows.
    """

    venue: str
    lookup: Reply | int = 404
    fills: Reply | int = field(default_factory=lambda: {"json": {"fills": [], "cursor": ""}})
    created: list[str] = field(default_factory=list)
    paths: list[str] = field(default_factory=list)
    gemini_status_bodies: list[dict[str, Any]] = field(default_factory=list)
    create_reply: Reply | None = None

    def answer(self, scripted: Reply | int) -> httpx.Response:
        if isinstance(scripted, int):
            return httpx.Response(scripted, json={"result": "error", "reason": "OrderNotFound"})
        return response(scripted)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        return self.gemini(request) if self.venue == "gemini" else self.coinbase(request)

    def gemini(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(base64.b64decode(request.headers["x-gemini-payload"]))
        self.paths.append(payload["request"])
        if payload["request"] == "/v1/order/new":
            self.created.append(payload["client_order_id"])
            if self.create_reply is not None:
                return response(self.create_reply)
            return httpx.Response(200, json=gemini_order(payload["client_order_id"], live=True))
        if payload["request"] == "/v1/order/status":
            self.gemini_status_bodies.append(payload)
            return self.answer(self.lookup)
        if payload["request"] == "/v1/balances":
            return httpx.Response(200, json=[GEMINI_USD])
        raise AssertionError(payload["request"])

    def coinbase(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v3/brokerage")
        self.paths.append(path)
        if request.method == "POST" and path == "/orders":
            body = json.loads(request.content)
            self.created.append(body["client_order_id"])
            if self.create_reply is not None:
                return response(self.create_reply)
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "success_response": {
                        "order_id": COINBASE_ORDER_ID,
                        "client_order_id": body["client_order_id"],
                    },
                },
            )
        if path == "/orders/historical/fills":
            return self.answer(self.fills)
        if path == "/accounts":
            return response(self.lookup if self.lookup != 404 else {"json": {"accounts": []}})
        # The order search and Get Order share one scripted answer.
        return self.answer(self.lookup)


COINBASE_ORDER_ID = "11111111-1111-4111-8111-111111111111"
GEMINI_USD = {"currency": "USD", "amount": "1000.00", "available": "1000.00", "type": "exchange"}


def gemini_order(client_order_id: str, *, live: bool = True) -> dict[str, Any]:
    return {
        "order_id": "123",
        "client_order_id": client_order_id,
        "symbol": "btcusd",
        "side": "buy",
        "original_amount": "0.01",
        "executed_amount": "0" if live else "0.01",
        "is_live": live,
        "is_cancelled": False,
        "price": "100",
        "timestampms": 1727179200000,
    }


def coinbase_order(client_order_id: str) -> dict[str, Any]:
    return {
        "order_id": COINBASE_ORDER_ID,
        "client_order_id": client_order_id,
        "product_id": "BTC-USD",
        "side": "BUY",
        "status": "OPEN",
        "filled_size": "0",
        "order_configuration": {"limit_limit_gtc": {"base_size": "0.01", "limit_price": "100"}},
    }


def holding(venue: str, client_order_id: str) -> Reply:
    """The reply of an exchange that has the order, in the shape each venue uses."""

    if venue == "gemini":
        return {"json": [gemini_order(client_order_id)]}  # a lookup by client order ID lists
    return {"json": {"orders": [coinbase_order(client_order_id)], "has_next": False, "cursor": ""}}


# Every answer that says an order does not exist. Each must keep working (see the evidence in
# docs/phase-1.6-broker-adapters.md): an HTTP 404 from either exchange, the empty list Gemini
# answers a lookup by client order ID with, and a Coinbase listing that reached its end empty.
ABSENT = [
    pytest.param("gemini", 404, id="gemini: HTTP 404"),
    pytest.param("gemini", {"json": []}, id="gemini: an empty list"),
    pytest.param(
        "coinbase",
        {"json": {"orders": [], "has_next": False, "cursor": ""}},
        id="coinbase: an empty listing",
    ),
]


def broker_for(exchange: Exchange) -> GeminiBroker | CoinbaseBroker:
    client = httpx.AsyncClient(transport=httpx.MockTransport(exchange))
    limiter = TokenBucketRateLimiter(10_000, 10_000)
    if exchange.venue == "gemini":
        return GeminiBroker(
            api_key="sandbox-key", api_secret="sandbox-secret", client=client, rate_limiter=limiter
        )
    return CoinbaseBroker(auth_token="test-token", client=client, rate_limiter=limiter)


def saved_unresolved(
    status: OrderStatus = OrderStatus.UNKNOWN,
) -> tuple[InMemoryOrderStore, OrderRequest, RiskApproval]:
    """A row saved before the process stopped, so the exchange may hold the order."""

    request, approval = make_request()
    store = InMemoryOrderStore()
    row = store.reserve(request, approval)
    store.update(row.model_copy(update={"status": status}))
    return store, request, approval


# --- the engine: nothing is sent while the exchange has not said it has no such order ---


@pytest.mark.asyncio
@pytest.mark.parametrize("garbled", GARBLED_IDS)
@pytest.mark.parametrize("venue", VENUES)
@pytest.mark.parametrize("status", [OrderStatus.UNKNOWN, OrderStatus.PENDING_SUBMIT])
async def test_a_saved_order_is_not_sent_again_on_a_reply_that_makes_no_sense(
    venue: str, garbled: str, status: OrderStatus
) -> None:
    store, request, approval = saved_unresolved(status)
    key = str(request.client_order_id)
    exchange = Exchange(venue, lookup=GARBLED[garbled])
    broker = broker_for(exchange)

    with pytest.raises(UnusableResponseError):
        await ExecutionEngine(broker, store).submit(request, approval)
    await broker.close()

    assert exchange.created == []
    assert store.get(key).status is status and store.closures == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("venue", "reply"),
    [
        pytest.param("gemini", {"json": [OTHER_GEMINI_ORDER]}, id="gemini: only another order"),
        pytest.param(
            "coinbase",
            {"json": {"orders": [], "has_next": "maybe"}},
            id="coinbase: a page that does not say if there is more",
        ),
    ],
)
async def test_a_list_that_does_not_answer_the_question_is_not_no_such_order(
    venue: str, reply: Reply
) -> None:
    store, request, approval = saved_unresolved()
    exchange = Exchange(venue, lookup=reply)
    broker = broker_for(exchange)

    with pytest.raises(UnusableResponseError):
        await ExecutionEngine(broker, store).submit(request, approval)
    await broker.close()

    assert exchange.created == []


@pytest.mark.asyncio
@pytest.mark.parametrize("garbled", GARBLED_IDS)
@pytest.mark.parametrize("venue", VENUES)
async def test_a_new_order_is_not_sent_and_is_closed_as_never_sent(
    venue: str, garbled: str
) -> None:
    request, approval = make_request()
    exchange = Exchange(venue, lookup=GARBLED[garbled])
    broker = broker_for(exchange)
    store = InMemoryOrderStore()
    engine = ExecutionEngine(broker, store)

    with pytest.raises(UnusableResponseError):
        await engine.submit(request, approval)
    await broker.close()

    assert exchange.created == []
    assert store.pending() == () and len(store.closures) == 1
    assert engine.consecutive_never_sent == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("venue", VENUES)
async def test_an_order_the_exchange_holds_is_found_and_never_sent_again(venue: str) -> None:
    store, request, approval = saved_unresolved()
    key = str(request.client_order_id)
    exchange = Exchange(venue, lookup=holding(venue, key))
    broker = broker_for(exchange)

    order = await ExecutionEngine(broker, store).submit(request, approval)
    await broker.close()

    assert order.status is OrderStatus.OPEN and exchange.created == []


@pytest.mark.asyncio
async def test_gemini_finds_our_order_among_a_list_that_also_holds_another() -> None:
    store, request, approval = saved_unresolved()
    key = str(request.client_order_id)
    exchange = Exchange("gemini", lookup={"json": [OTHER_GEMINI_ORDER, gemini_order(key)]})
    broker = broker_for(exchange)

    order = await ExecutionEngine(broker, store).submit(request, approval)
    await broker.close()

    assert order.status is OrderStatus.OPEN and exchange.created == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("venue", "absent"), ABSENT)
async def test_a_definite_no_such_order_still_lets_a_new_order_be_sent(
    venue: str, absent: Reply | int
) -> None:
    request, approval = make_request()
    exchange = Exchange(venue, lookup=absent)
    broker = broker_for(exchange)
    store = InMemoryOrderStore()

    order = await ExecutionEngine(broker, store).submit(request, approval)
    await broker.close()

    assert exchange.created == [str(request.client_order_id)]
    assert order.status in {OrderStatus.OPEN, OrderStatus.PENDING_SUBMIT}
    assert store.closures == []


# --- the closer: only a definite "no such order" and no fills allow a close ---


@pytest.mark.asyncio
@pytest.mark.parametrize("garbled", GARBLED_IDS)
@pytest.mark.parametrize("venue", VENUES)
async def test_an_administrator_cannot_close_an_order_on_a_reply_that_makes_no_sense(
    venue: str, garbled: str
) -> None:
    store, request, _ = saved_unresolved(OrderStatus.PENDING_SUBMIT)
    key = str(request.client_order_id)
    broker = broker_for(Exchange(venue, lookup=GARBLED[garbled]))

    outcome = await OrderCloser(broker, store).close(key, actor="admin", reason="INC-212")
    await broker.close()

    assert outcome.code is ClosureCode.LOOKUP_FAILED and not outcome.closed
    assert outcome.broker_lookup == "failed (UnusableResponseError)"
    assert store.get(key).status is OrderStatus.PENDING_SUBMIT and store.closures == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("venue", "absent"), ABSENT)
async def test_a_definite_no_such_order_still_lets_an_administrator_close_it(
    venue: str, absent: Reply | int
) -> None:
    store, request, _ = saved_unresolved(OrderStatus.PENDING_SUBMIT)
    key = str(request.client_order_id)
    broker = broker_for(Exchange(venue, lookup=absent))

    outcome = await OrderCloser(broker, store).close(key, actor="admin", reason="INC-212")
    await broker.close()

    assert outcome.closed and outcome.broker_lookup == LOOKUP_NOT_FOUND
    assert store.get(key).status is OrderStatus.CANCELED


async def coinbase_order_known_to_the_adapter(exchange: Exchange):
    """An adapter that has been given the exchange's own ID for an order, as after a submission."""

    request, approval = make_request()
    store = InMemoryOrderStore()
    store.reserve(request, approval)
    broker = broker_for(exchange)
    await broker.submit_order(request, approval)
    assert broker._provider_order_ids[str(request.client_order_id)] == COINBASE_ORDER_ID
    exchange.created.clear()
    broker._orders.clear()  # whatever the adapter remembered of the order's state is gone
    return broker, store, str(request.client_order_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("garbled", GARBLED_IDS)
async def test_the_fills_read_that_a_close_depends_on_is_not_empty_because_it_made_no_sense(
    garbled: str,
) -> None:
    exchange = Exchange("coinbase", lookup=404, fills=GARBLED[garbled])
    broker, store, key = await coinbase_order_known_to_the_adapter(exchange)

    outcome = await OrderCloser(broker, store).close(key, actor="admin", reason="INC-212")
    await broker.close()

    # The order read answered 404, the definite answer; the fills read then made no sense.
    assert outcome.code is ClosureCode.LOOKUP_FAILED
    assert store.get(key).status is OrderStatus.PENDING_SUBMIT


@pytest.mark.asyncio
async def test_an_order_the_exchange_does_not_know_and_has_no_fills_for_still_closes() -> None:
    exchange = Exchange("coinbase", lookup=404)  # Get Order is 404; fills are an empty list
    broker, store, key = await coinbase_order_known_to_the_adapter(exchange)

    outcome = await OrderCloser(broker, store).close(key, actor="admin", reason="INC-212")
    await broker.close()

    assert outcome.closed and store.get(key).status is OrderStatus.CANCELED


# --- the adapters: what each lookup returns ---


@pytest.mark.asyncio
@pytest.mark.parametrize("garbled", GARBLED_IDS)
@pytest.mark.parametrize("venue", VENUES)
async def test_a_lookup_reply_that_makes_no_sense_is_never_an_order_and_never_an_outage(
    venue: str, garbled: str
) -> None:
    broker = broker_for(Exchange(venue, lookup=GARBLED[garbled]))
    key = str(uuid4())

    with pytest.raises(UnusableResponseError) as lookup:
        await broker.get_order(key)
    with pytest.raises(UnusableResponseError):
        await broker.get_fills(key)
    await broker.close()

    assert is_transient_provider_failure(lookup.value) is False
    assert key not in broker._orders and key not in broker._provider_order_ids


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "make_row",
    [
        pytest.param(
            lambda key: {"json": [{"order_id": "7", "client_order_id": key}]}, id="no state at all"
        ),
        pytest.param(
            lambda key: {"json": [{"order_id": "7", "client_order_id": key, "is_live": True}]},
            id="no executed amount",
        ),
        pytest.param(
            lambda key: {
                "json": [{"order_id": "7", "client_order_id": key, "executed_amount": "0"}]
            },
            id="no live or cancelled flag",
        ),
        pytest.param(lambda key: {"json": {"order_id": "123"}}, id="a single object with no state"),
        pytest.param(
            lambda key: {"json": dict(gemini_order(key), trades="none")}, id="trades is not a list"
        ),
        pytest.param(
            lambda key: {"json": dict(gemini_order(key), client_order_id="someone-else")},
            id="an object that names another client order",
        ),
        pytest.param(lambda key: {"json": {"text": "<h1>Down</h1>"}}, id="the adapter's text"),
        pytest.param(lambda key: {"json": [OTHER_GEMINI_ORDER]}, id="only another order"),
    ],
)
async def test_gemini_does_not_invent_an_order_from_a_reply_that_is_not_one(
    make_row: Callable[[str], Reply],
) -> None:
    key = str(uuid4())
    broker = broker_for(Exchange("gemini", lookup=make_row(key)))

    with pytest.raises(UnusableResponseError):
        await broker.get_order(key)
    await broker.close()

    assert key not in broker._orders and key not in broker._provider_order_ids


@pytest.mark.asyncio
async def test_gemini_asked_by_venue_id_does_not_accept_another_order() -> None:
    key = str(uuid4())
    other = {"json": dict(gemini_order(key), order_id="999")}
    exchange = Exchange("gemini", lookup=other)
    broker = broker_for(exchange)
    broker._provider_order_ids[key] = "123"

    with pytest.raises(UnusableResponseError, match="another order"):
        await broker.get_order(key)
    await broker.close()


# A row can have every field and still not be a status reading: the keys are there but the values
# are not. Each of these would read as an order with nothing filled, or as one that is not live, or
# would crash the adapter with an error nobody treats as a failed lookup.
UNUSABLE_GEMINI_VALUES: dict[str, dict[str, Any]] = {
    "filled size is null": {"executed_amount": None},
    "filled size is text": {"executed_amount": "n/a"},
    "filled size is not a number": {"executed_amount": "NaN"},
    "filled size is negative": {"executed_amount": "-1"},
    "filled size is a boolean": {"executed_amount": True},
    "filled size is a list": {"executed_amount": ["0"]},
    "is_live is null": {"is_live": None},
    "is_live is text": {"is_live": "false"},
    "is_cancelled is a number": {"is_cancelled": 0},
    "fill price is text": {"avg_execution_price": "n/a"},
    "order time is text": {"timestampms": "soon"},
    "order time is out of range": {"timestampms": "inf"},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("change", list(UNUSABLE_GEMINI_VALUES))
@pytest.mark.parametrize("as_list", [True, False], ids=["by client ID", "by venue ID"])
async def test_gemini_does_not_read_an_order_whose_state_fields_hold_unusable_values(
    change: str, as_list: bool
) -> None:
    key = str(uuid4())
    row = dict(gemini_order(key), **UNUSABLE_GEMINI_VALUES[change])
    broker = broker_for(Exchange("gemini", lookup={"json": [row] if as_list else row}))
    if not as_list:
        broker._provider_order_ids[key] = "123"

    with pytest.raises(UnusableResponseError) as lookup:
        await broker.get_order(key)
    await broker.close()

    assert is_transient_provider_failure(lookup.value) is False
    assert key not in broker._orders


@pytest.mark.asyncio
async def test_gemini_still_reads_an_order_whose_values_are_numbers_or_strings() -> None:
    key = str(uuid4())
    row = dict(
        gemini_order(key, live=False),
        executed_amount=0.01,
        avg_execution_price="100.5",
        timestampms=1727179200000.0,
    )
    broker = broker_for(Exchange("gemini", lookup={"json": [row]}))

    order = await broker.get_order(key)
    await broker.close()

    assert order is not None and order.status is OrderStatus.FILLED
    assert order.filled_quantity == Decimal("0.01")


@pytest.mark.asyncio
async def test_a_null_filled_size_is_not_an_unfilled_order_to_the_engine() -> None:
    # Read as zero filled, this reply sent an order that may have filled back as pending.
    store, request, approval = saved_unresolved()
    key = str(request.client_order_id)
    exchange = Exchange("gemini", lookup={"json": [dict(gemini_order(key), executed_amount=None)]})
    broker = broker_for(exchange)

    with pytest.raises(UnusableResponseError):
        await ExecutionEngine(broker, store).submit(request, approval)
    await broker.close()

    assert exchange.created == [] and store.get(key).status is OrderStatus.UNKNOWN


@pytest.mark.asyncio
async def test_an_unreadable_filled_size_refuses_a_close_instead_of_crashing_it() -> None:
    store, request, _ = saved_unresolved(OrderStatus.PENDING_SUBMIT)
    key = str(request.client_order_id)
    row = dict(gemini_order(key), executed_amount="n/a")
    broker = broker_for(Exchange("gemini", lookup={"json": [row]}))

    outcome = await OrderCloser(broker, store).close(key, actor="admin", reason="INC-212")
    await broker.close()

    assert outcome.code is ClosureCode.LOOKUP_FAILED and not outcome.closed
    assert store.get(key).status is OrderStatus.PENDING_SUBMIT


# --- Coinbase: a reply about another order is not this order's state ---


def other_coinbase_order(key: str) -> Reply:
    return {"json": {"order": dict(coinbase_order(key), order_id="22222222-2222-4222-8222-2222")}}


@pytest.mark.asyncio
async def test_coinbase_get_order_does_not_take_another_orders_state_as_ours() -> None:
    key = str(uuid4())
    broker = broker_for(Exchange("coinbase", lookup=other_coinbase_order(key)))
    broker._provider_order_ids[key] = COINBASE_ORDER_ID

    with pytest.raises(UnusableResponseError, match="another order") as lookup:
        await broker.get_order(key)
    await broker.close()

    assert is_transient_provider_failure(lookup.value) is False
    # The venue ID the adapter was given is not replaced by the one in the reply.
    assert broker._provider_order_ids[key] == COINBASE_ORDER_ID and key not in broker._orders


@pytest.mark.asyncio
async def test_coinbase_does_not_send_or_close_on_a_reply_about_another_order() -> None:
    store, request, approval = saved_unresolved()
    key = str(request.client_order_id)
    exchange = Exchange("coinbase", lookup=other_coinbase_order(key))
    broker = broker_for(exchange)
    broker._provider_order_ids[key] = COINBASE_ORDER_ID

    with pytest.raises(UnusableResponseError):
        await ExecutionEngine(broker, store).submit(request, approval)
    outcome = await OrderCloser(broker, store).close(key, actor="admin", reason="INC-212")
    await broker.close()

    assert exchange.created == [] and outcome.code is ClosureCode.LOOKUP_FAILED
    assert store.get(key).status is OrderStatus.UNKNOWN and store.closures == []


@pytest.mark.asyncio
async def test_coinbase_get_order_reads_the_order_that_was_asked_for() -> None:
    key = str(uuid4())
    reply = {"json": {"order": coinbase_order(key)}}
    broker = broker_for(Exchange("coinbase", lookup=reply))
    broker._provider_order_ids[key] = COINBASE_ORDER_ID

    order = await broker.get_order(key)
    await broker.close()

    assert order is not None and order.status is OrderStatus.OPEN


@pytest.mark.asyncio
async def test_the_coinbase_sandbox_may_answer_with_its_own_sample_order() -> None:
    # The static sandbox answers Get Order with fixed sample orders whatever ID is asked for.
    key = str(uuid4())
    exchange = Exchange("coinbase", lookup=other_coinbase_order(key))
    broker = CoinbaseBroker(
        auth_token="sandbox-needs-no-token",
        base_url=COINBASE_SANDBOX_REST_URL,
        client=httpx.AsyncClient(transport=httpx.MockTransport(exchange)),
        rate_limiter=TokenBucketRateLimiter(10_000, 10_000),
    )
    broker._provider_order_ids[key] = COINBASE_ORDER_ID

    order = await broker.get_order(key)
    await broker.close()

    assert order is not None and order.status is OrderStatus.OPEN


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        pytest.param("https://api.coinbase.com/api/v3/brokerage", id="production"),
        pytest.param("https://api-sandbox.coinbase.com.example.net/x", id="a lookalike host"),
    ],
)
async def test_only_the_coinbase_sandbox_host_is_excused_from_the_order_id_check(url: str) -> None:
    key = str(uuid4())
    exchange = Exchange("coinbase", lookup=other_coinbase_order(key))
    broker = CoinbaseBroker(
        auth_token="test-token",
        base_url=url,
        client=httpx.AsyncClient(transport=httpx.MockTransport(exchange)),
        rate_limiter=TokenBucketRateLimiter(10_000, 10_000),
    )
    broker._provider_order_ids[key] = COINBASE_ORDER_ID

    with pytest.raises(UnusableResponseError, match="another order"):
        await broker.get_order(key)
    await broker.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "row",
    [
        pytest.param({"json": {"order": {}}}, id="an empty order"),
        pytest.param({"json": {"order": {"order_id": COINBASE_ORDER_ID}}}, id="no status"),
        pytest.param({"json": {"order": "OPEN"}}, id="an order that is text"),
        pytest.param(
            {"json": {"error": "NOT_FOUND", "message": "order not found"}},
            id="a NOT_FOUND body sent with HTTP 200",
        ),
    ],
)
async def test_coinbase_get_order_does_not_invent_an_order_from_a_reply_that_is_not_one(
    row: Reply,
) -> None:
    key = str(uuid4())
    broker = broker_for(Exchange("coinbase", lookup=row))
    broker._provider_order_ids[key] = COINBASE_ORDER_ID

    with pytest.raises(UnusableResponseError):
        await broker.get_order(key)
    await broker.close()

    assert key not in broker._orders


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "page",
    [
        pytest.param({"json": {"orders": "none", "has_next": False}}, id="orders is not a list"),
        pytest.param({"json": {"orders": ["x"], "has_next": False}}, id="rows are not orders"),
        pytest.param({"json": {"orders": []}}, id="no has_next"),
        pytest.param({"json": {"orders": [], "has_next": "no"}}, id="has_next is not a boolean"),
        pytest.param(
            {"json": {"orders": [{"client_order_id": "ours"}], "has_next": False}},
            id="a match without an order ID",
        ),
    ],
)
async def test_the_coinbase_search_does_not_end_on_a_page_it_cannot_read(page: Reply) -> None:
    broker = broker_for(Exchange("coinbase", lookup=page))

    with pytest.raises(UnusableResponseError):
        await broker.get_order("ours")
    await broker.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("garbled", GARBLED_IDS)
async def test_a_coinbase_account_listing_that_makes_no_sense_is_not_an_empty_account(
    garbled: str,
) -> None:
    broker = broker_for(Exchange("coinbase", lookup=GARBLED[garbled]))

    with pytest.raises(UnusableResponseError):
        await broker.get_balances()
    await broker.close()


@pytest.mark.asyncio
async def test_an_empty_account_listing_and_empty_fills_are_still_real_answers() -> None:
    broker = broker_for(Exchange("coinbase", lookup={"json": {"accounts": [], "cursor": ""}}))

    assert await broker.get_balances() == ()
    await broker.close()


# --- a reply that gave no venue order ID teaches the adapter no venue order ID ---


@pytest.mark.asyncio
@pytest.mark.parametrize("create_reply", [{"json": {}}, {"json": {"result": "error"}}])
async def test_gemini_looks_up_by_client_order_id_after_a_reply_that_named_no_order(
    create_reply: Reply,
) -> None:
    request, approval = make_request()
    key = str(request.client_order_id)
    exchange = Exchange("gemini", lookup=holding("gemini", key), create_reply=create_reply)
    broker = broker_for(exchange)

    await broker.submit_order(request, approval)
    found = await broker.get_order(key)
    await broker.close()

    assert found is not None
    [asked] = exchange.gemini_status_bodies
    assert asked["client_order_id"] == key and "order_id" not in asked


@pytest.mark.asyncio
async def test_coinbase_searches_by_client_order_id_after_a_reply_that_named_no_order() -> None:
    request, approval = make_request()
    key = str(request.client_order_id)
    exchange = Exchange(
        "coinbase",
        lookup=holding("coinbase", key),
        create_reply={"json": {"success": True, "success_response": {}}},
    )
    broker = broker_for(exchange)

    await broker.submit_order(request, approval)
    await broker.close()

    # The read-back searches for the order; it does not ask for an ID the venue never gave.
    assert exchange.paths == ["/orders", "/orders/historical/batch"]


# --- scheduled reconciliation: the reply is no longer taken for the tracked order ----------------


@pytest.mark.asyncio
@pytest.mark.parametrize("venue", VENUES)
async def test_scheduled_reconciliation_halts_on_the_first_run_instead_of_adopting_the_reply(
    venue: str,
) -> None:
    # On main a web page sent for a Gemini order lookup became a pending_submit order that replaced
    # the tracked one, so the run compared that order with itself and came back clean.
    readable: Callable[[httpx.Request], httpx.Response]
    readable = GEMINI_READABLE if venue == "gemini" else COINBASE_READABLE
    service = Service(readable)
    broker = service.gemini() if venue == "gemini" else service.coinbase()
    scheduler = await service.scheduler(broker)
    scheduler.observe(tracked_order(), ())

    def garbled_orders(request: httpx.Request) -> httpx.Response:
        if "balances" in request.url.path or request.url.path.endswith("/accounts"):
            return readable(request)
        return httpx.Response(200, html="<h1>Down for maintenance</h1>")

    service.answer = garbled_orders
    assert await scheduler.run_once() is None

    assert service.switch.state is KillSwitchState.HALTED
    assert service.switch.reasons == ["open orders could not be refreshed"]
