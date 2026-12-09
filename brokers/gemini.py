"""Gemini Sandbox broker adapter with an immutable host safety boundary."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import ROUND_DOWN, ROUND_UP, Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlparse
from uuid import UUID, uuid5

import httpx
from core.models import (
    Balance,
    Fill,
    Order,
    OrderRequest,
    OrderSide,
    OrderStatus,
    OrderType,
    Position,
    Quote,
    RiskApproval,
    utc_now,
)
from core.resilience import CircuitBreaker, TokenBucketRateLimiter

from brokers.http import (
    AmbiguousSubmissionError,
    ProviderError,
    ProviderHTTPClient,
    ProviderHTTPError,
    ProviderOrderRejectedError,
    ProviderTimeoutError,
    UnusableResponseError,
    log_provider_failure,
    replacement_quantity,
)
from brokers.interface import BrokerCapabilities, BrokerInterface, SymbolRules

logger = logging.getLogger(__name__)

GEMINI_SANDBOX_REST_URL = "https://api.sandbox.gemini.com"
GEMINI_SANDBOX_WS_URL = "wss://api.sandbox.gemini.com/v2/marketdata"
GEMINI_ORDER_NAMESPACE = UUID("e2fd1e2e-89a0-4c8f-86a9-9ad7f54ee32b")
# The risk engine's default slippage limit: how far past the quote a market order may fill.
DEFAULT_MARKET_COLLAR = Decimal("0.01")
PRICE_TICK = Decimal("0.01")
# The Sandbox keeps a USD balance to 5 decimals (seen on 2026-10-05 and 2026-10-06, #118),
# which is finer than a cent but coarser than a 0.0001 BTC fill's notional at cent prices. It
# settles each fill on its own and drops what is below the unit (the split sell of 2026-10-06).
BALANCE_INCREMENTS = {"USD": Decimal("0.00001")}
# Gemini answers an order it refuses with 400, 409, or 422, and insufficient funds with 406.
REJECTION_STATUSES = frozenset({400, 406, 409, 422})


class GeminiBroker(BrokerInterface):
    """Gemini adapter that can only address a ``*.sandbox.gemini.com`` host.

    Gemini has no price-protected market order: its market buy takes a dollar amount
    and fills at any price. A ``MARKET`` request is therefore sent as an
    immediate-or-cancel limit order capped ``market_collar`` past a fresh quote (above
    the ask for a buy, below the bid for a sell). Whatever cannot fill within the cap
    is cancelled at once, never left resting.
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        api_secret: str | None = None,
        client: httpx.AsyncClient | None = None,
        base_url: str = GEMINI_SANDBOX_REST_URL,
        rate_limiter: TokenBucketRateLimiter | None = None,
        circuit_breaker: CircuitBreaker | None = None,
        max_429_retries: int = 2,
        backoff_base_seconds: float = 0.25,
        market_collar: Decimal = DEFAULT_MARKET_COLLAR,
    ) -> None:
        self._validate_sandbox_host(base_url)
        if (api_key is None) != (api_secret is None):
            raise ValueError("Gemini api_key and api_secret must be supplied together")
        if not Decimal("0") < market_collar < Decimal("0.1"):
            raise ValueError("market_collar must be between 0 and 10%")
        self._market_collar = market_collar
        self._base_url = GEMINI_SANDBOX_REST_URL
        self._api_key = api_key
        self._api_secret = api_secret
        self._http = ProviderHTTPClient(
            client=client,
            rate_limiter=rate_limiter,
            circuit_breaker=circuit_breaker,
            max_429_retries=max_429_retries,
            backoff_base_seconds=backoff_base_seconds,
        )
        self._requests: dict[str, OrderRequest] = {}
        self._orders: dict[str, Order] = {}
        self._provider_order_ids: dict[str, str] = {}
        self._raw_fills: dict[str, tuple[Mapping[str, Any], ...]] = {}
        self._nonce = int(time.time() * 1000)

    @staticmethod
    def _validate_sandbox_host(base_url: str) -> None:
        hostname = (urlparse(base_url).hostname or "").lower().rstrip(".")
        if not hostname.endswith(".sandbox.gemini.com"):
            raise ValueError("GeminiBroker only permits *.sandbox.gemini.com hosts")

    @property
    def capabilities(self) -> BrokerCapabilities:
        return BrokerCapabilities(
            provider="gemini",
            environment="sandbox",
            streaming=True,
            historical_candles=False,
            native_order_edit=False,
            preview_orders=False,
            order_types=("market", "limit"),
            price_increment=Decimal("0.01"),
            quantity_increment=Decimal("0.00000001"),
            max_quote_age_seconds=60,
            balance_increments=dict(BALANCE_INCREMENTS),
        )

    @property
    def healthy(self) -> bool:
        return self._http.healthy

    async def close(self) -> None:
        await self._http.close()

    async def get_quote(self, symbol: str) -> Quote:
        raw = await self._public("GET", f"/v2/ticker/{_gemini_symbol(symbol)}")
        if not isinstance(raw, Mapping):
            raise UnusableResponseError("Gemini ticker response was not an object")
        return Quote(
            symbol=symbol,
            bid=_decimal(raw.get("bid")),
            ask=_decimal(raw.get("ask")),
            as_of=utc_now(),
            source="gemini-sandbox",
        )

    async def get_symbol_rules(self, symbol: str) -> SymbolRules | None:
        """Read Get Symbol Details (public, no credentials): the Sandbox's own limits.

        ``tick_size`` is the quantity step, ``quote_increment`` the price step, and
        ``min_order_size`` the smallest quantity. Gemini publishes no minimum order value
        (checked 2026-10-22), so ``min_notional`` stays unset. A symbol that is not open
        has no usable rules. An answer about another symbol, or of another shape, is not an
        outage, so it is a plain ``ProviderError`` that is never taken for a transient one.
        """

        raw = await self._public("GET", f"/v1/symbols/details/{_gemini_symbol(symbol)}")
        if not isinstance(raw, Mapping):
            raise ProviderError("Gemini symbol details were not an object")
        if str(raw.get("symbol") or "").lower() != _gemini_symbol(symbol):
            raise ProviderError("Gemini symbol details named another symbol")
        if str(raw.get("status") or "").lower() != "open":
            return None
        return SymbolRules(
            symbol=symbol,
            min_quantity=_decimal(raw.get("min_order_size")),
            quantity_increment=_decimal(raw.get("tick_size")),
            price_increment=_decimal(raw.get("quote_increment")),
        )

    async def get_balances(self) -> tuple[Balance, ...]:
        """Read Get Available Balances: ``amount`` is the total, ``available`` excludes holds.

        Gemini reduces ``available`` as soon as an order reserves funds, so the hold is
        the difference. A row without its total cannot be split and fails the read.
        """

        payload = await self._private("POST", "/v1/balances", {})
        if not isinstance(payload, list):
            raise UnusableResponseError("Gemini balances response was not a list")
        now = utc_now()
        result = []
        for row in payload:
            if not isinstance(row, Mapping):
                continue
            if row.get("amount") is None:
                raise UnusableResponseError("Gemini balance row omitted its amount")
            available = _decimal(row.get("available"), default=Decimal("0"))
            hold = max(Decimal("0"), _decimal(row.get("amount")) - available)
            if available or hold:
                result.append(
                    Balance(
                        asset=str(row.get("currency") or "").upper(),
                        available=available,
                        hold=hold,
                        as_of=now,
                    )
                )
        return tuple(sorted(result, key=lambda item: item.asset))

    async def get_positions(self) -> tuple[Position, ...]:
        """Each coin's total, including what a resting sell reserves, as the ledger counts it."""

        balances = await self.get_balances()
        now = utc_now()
        return tuple(
            Position(
                symbol=f"{balance.asset}-USD",
                quantity=balance.available + balance.hold,
                average_price=None,
                as_of=now,
            )
            for balance in balances
            if balance.asset != "USD" and (balance.available or balance.hold)
        )

    async def submit_order(self, request: OrderRequest, approval: RiskApproval) -> Order:
        _require_approval(request, approval)
        key = str(request.client_order_id)
        existing = self._orders.get(key)
        if existing is not None and existing.status not in {
            OrderStatus.UNKNOWN,
            OrderStatus.PENDING_SUBMIT,
        }:
            return existing
        if existing is not None:
            recovered = await self.get_order(key)
            if recovered is not None and recovered.status is not OrderStatus.UNKNOWN:
                return recovered
        self._requests[key] = request
        unknown = Order(
            order_id=request.client_order_id, request=request, status=OrderStatus.UNKNOWN
        )
        body: dict[str, Any] = {
            "symbol": _gemini_symbol(request.symbol),
            "amount": str(request.quantity),
            "side": request.side.value,
            "type": "exchange limit",
            "client_order_id": key,
        }
        if request.order_type is OrderType.MARKET:
            body["price"] = str(await self._market_cap(request, unknown))
            body["options"] = ["immediate-or-cancel"]
        elif request.limit_price is not None:
            body["price"] = str(request.limit_price)
        try:
            payload = await self._private("POST", "/v1/order/new", body)
        except ProviderTimeoutError as exc:
            self._orders[key] = unknown
            raise AmbiguousSubmissionError(unknown) from exc
        except ProviderHTTPError as exc:
            log_provider_failure(logger, "Gemini order/new", exc)
            if exc.status_code in REJECTION_STATUSES:
                rejected = unknown.model_copy(update={"status": OrderStatus.REJECTED})
                self._orders[key] = rejected
                reason = exc.payload.get("reason") if isinstance(exc.payload, Mapping) else None
                raise ProviderOrderRejectedError(rejected, str(reason or exc)) from exc
            raise
        if (
            isinstance(payload, Mapping)
            and payload.get("is_cancelled")
            and not payload.get("order_id")
        ):
            rejected = unknown.model_copy(update={"status": OrderStatus.REJECTED})
            self._orders[key] = rejected
            raise ProviderOrderRejectedError(
                rejected, str(payload.get("reason") or "Gemini rejected order")
            )
        order = self._order_from_payload(payload, request=request)
        self._orders[key] = order
        return order

    async def _market_cap(self, request: OrderRequest, unknown: Order) -> Decimal:
        """Price a market request's limit from a fresh quote, rounded against the trader.

        Without a quote nothing is sent, so the order is refused outright rather than
        left pending as if it might have reached the venue.
        """

        refused = unknown.model_copy(update={"status": OrderStatus.REJECTED})
        try:
            quote = await self.get_quote(request.symbol)
        except Exception as exc:
            self._orders[str(request.client_order_id)] = refused
            raise ProviderOrderRejectedError(refused, "no quote to cap the order's price") from exc
        if request.side is OrderSide.BUY:
            cap = (quote.ask * (1 + self._market_collar)).quantize(PRICE_TICK, rounding=ROUND_DOWN)
        else:
            cap = (quote.bid * (1 - self._market_collar)).quantize(PRICE_TICK, rounding=ROUND_UP)
        if cap <= 0:
            self._orders[str(request.client_order_id)] = refused
            raise ProviderOrderRejectedError(refused, "the quote cannot price a capped order")
        return cap

    async def get_order(self, client_order_id: str) -> Order | None:
        cached = self._orders.get(client_order_id)
        if cached is not None and cached.status in {
            OrderStatus.FILLED,
            OrderStatus.CANCELED,
            OrderStatus.REJECTED,
        }:
            return cached
        return await self._order_status(client_order_id)

    async def get_fills(self, client_order_id: str) -> tuple[Fill, ...]:
        order = self._orders.get(client_order_id) or await self.get_order(client_order_id)
        if order is None:
            return ()
        # New Order responses carry no trades; Order Status returns them on request.
        if _traded(self._raw_fills.get(client_order_id, ())) < order.filled_quantity:
            refreshed = await self._order_status(client_order_id)
            if refreshed is not None and (refreshed.status, refreshed.filled_quantity) != (
                order.status,
                order.filled_quantity,
            ):
                order = refreshed
            else:
                self._orders[client_order_id] = order  # unchanged; keep the acknowledged record
        raw_fills = self._raw_fills.get(client_order_id, ())
        return tuple(_gemini_fill(row, order) for row in raw_fills)

    async def _order_status(self, client_order_id: str) -> Order | None:
        request = self._requests.get(client_order_id)
        body: dict[str, Any] = {"client_order_id": client_order_id, "include_trades": True}
        provider_id = self._provider_order_ids.get(client_order_id)
        if provider_id is not None:
            # order_id and client_order_id cannot be combined; order_id is an integer.
            order_id: int | str = int(provider_id) if provider_id.isdigit() else provider_id
            body = {"order_id": order_id, "include_trades": True}
        try:
            payload = await self._private("POST", "/v1/order/status", body)
        except ProviderHTTPError as exc:
            if exc.status_code == 404:
                return None
            # Not-found is the normal answer for an order the venue never saw; anything else
            # is a failed lookup, and the caller that halts on it only gets the exception type.
            log_provider_failure(logger, "Gemini order status lookup", exc)
            raise
        row = _lookup_row(payload, client_order_id, provider_id)
        if row is None:
            return None
        order = self._order_from_payload(row, request=request, client_order_id=client_order_id)
        self._orders[client_order_id] = order
        return order

    async def cancel_order(self, client_order_id: str) -> Order | None:
        current = self._orders.get(client_order_id) or await self.get_order(client_order_id)
        if current is None:
            return None
        provider_id = self._provider_order_ids.get(client_order_id)
        if provider_id is None:
            raise ValueError("cannot cancel an order without a provider order id")
        payload = await self._private("POST", "/v1/order/cancel", {"order_id": provider_id})
        canceled = self._order_from_payload(payload, request=current.request)
        if canceled.status not in {OrderStatus.CANCELED, OrderStatus.FILLED}:
            canceled = canceled.model_copy(update={"status": OrderStatus.CANCELED})
        self._orders[client_order_id] = canceled
        return canceled

    async def edit_order(
        self,
        client_order_id: str,
        *,
        quantity: Decimal,
        limit_price: Decimal,
        approval: RiskApproval | None = None,
    ) -> Order:
        if approval is None:
            raise PermissionError(
                "Gemini uses cancel-and-replace and requires a fresh RiskApproval"
            )
        current = self._orders.get(client_order_id) or await self.get_order(client_order_id)
        if current is None:
            raise KeyError(client_order_id)
        canceled = await self.cancel_order(client_order_id)
        if canceled is None:
            raise KeyError(client_order_id)
        if canceled.status is OrderStatus.FILLED and canceled.filled_quantity >= quantity:
            return canceled  # it filled before the cancel; nothing is left to replace
        remaining = replacement_quantity(canceled, quantity)
        if remaining <= 0:
            return canceled
        replacement = current.request.model_copy(
            update={
                "quantity": remaining,
                "limit_price": limit_price,
                "client_order_id": uuid5(
                    GEMINI_ORDER_NAMESPACE, f"{client_order_id}|{quantity}|{limit_price}"
                ),
            }
        )
        return await self.submit_order(replacement, approval)

    async def poll_order(
        self,
        client_order_id: str,
        *,
        timeout_seconds: float = 30.0,
        interval_seconds: float = 1.0,
    ) -> Order | None:
        if timeout_seconds <= 0 or interval_seconds <= 0:
            raise ValueError("poll timeout and interval must be positive")
        deadline = time.monotonic() + timeout_seconds
        while True:
            order = await self.get_order(client_order_id)
            if order is None or order.status in {
                OrderStatus.FILLED,
                OrderStatus.CANCELED,
                OrderStatus.REJECTED,
            }:
                return order
            if time.monotonic() >= deadline:
                return order
            await asyncio.sleep(min(interval_seconds, max(0.0, deadline - time.monotonic())))

    async def _public(self, method: str, path: str) -> Any:
        return await self._http.request_json(method, f"{self._base_url}{path}")

    async def _private(self, method: str, path: str, body: Mapping[str, Any]) -> Any:
        if self._api_key is None or self._api_secret is None:
            raise PermissionError("Gemini private requests require Sandbox credentials")
        nonce = self._next_nonce()
        payload = dict(body)
        payload["request"] = path
        payload["nonce"] = nonce
        encoded = base64.b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode()
        signature = hmac.new(
            self._api_secret.encode(), encoded.encode(), hashlib.sha384
        ).hexdigest()
        return await self._http.request_json(
            method,
            f"{self._base_url}{path}",
            headers={
                "X-GEMINI-APIKEY": self._api_key,
                "X-GEMINI-PAYLOAD": encoded,
                "X-GEMINI-SIGNATURE": signature,
                "Cache-Control": "no-cache",
            },
        )

    def _next_nonce(self) -> int:
        self._nonce = max(self._nonce + 1, int(time.time() * 1000))
        return self._nonce

    def _order_from_payload(
        self,
        payload: Mapping[str, Any],
        *,
        request: OrderRequest | None = None,
        client_order_id: str | None = None,
    ) -> Order:
        raw = dict(payload)
        client_id = str(
            raw.get("client_order_id") or client_order_id or request and request.client_order_id
        )
        request = request or self._requests.get(client_id) or _recovered_request(raw, client_id)
        provider_id = str(raw.get("order_id") or client_id)
        if raw.get("order_id"):
            # Only an ID the venue gave is remembered. A reply without one must not teach later
            # lookups to ask by an ID that was never the venue's.
            self._provider_order_ids[client_id] = provider_id
        if "trades" in raw:
            self._raw_fills[client_id] = tuple(raw.get("trades") or ())
        return Order(
            order_id=_provider_uuid(provider_id),
            request=request,
            status=_order_status(raw, request.quantity),
            filled_quantity=_decimal(raw.get("executed_amount"), default=Decimal("0")),
            average_fill_price=_optional_decimal(raw.get("avg_execution_price")),
            created_at=_timestamp(raw.get("timestampms")),
            updated_at=utc_now(),
        )


def _require_approval(request: OrderRequest, approval: RiskApproval) -> None:
    if request.signal_id != approval.signal_id:
        raise ValueError("risk approval does not belong to order request")
    if not approval.approved:
        raise PermissionError("risk approval is not approved")


def _only_order_for(rows: list[Any], client_order_id: str) -> Mapping[str, Any] | None:
    """Pick our order from a list response; more than one match is never guessed.

    ``client_order_id`` is this system's idempotency key, so two venue orders sharing
    it mean a duplicate reached the venue. Recovery must stop for review, not choose.

    An empty list says nothing matches, so it is the one list that means "no such order". A list
    that holds something but not our order did not answer the question asked, and nothing in it
    shows the venue has no such order.
    """

    matches = [
        row
        for row in rows
        if isinstance(row, Mapping) and str(row.get("client_order_id")) == client_order_id
    ]
    if len(matches) > 1:
        raise ProviderError(f"{len(matches)} Gemini orders share one client_order_id")
    if not matches and rows:
        raise UnusableResponseError("Gemini order lookup listed orders but not the one asked for")
    return matches[0] if matches else None


# Gemini always reports these on an order, however it was found (Get Order Status, checked
# 2026-12-08). A row without them is not a status reading.
_ORDER_STATE_FIELDS = ("is_live", "is_cancelled")


def _lookup_row(
    payload: Any, client_order_id: str, provider_id: str | None
) -> Mapping[str, Any] | None:
    """The one order a status lookup answered with, or ``None`` when the venue has no such order.

    Only a reply that says so counts as "no such order": a list with nothing in it (what a lookup
    by ``client_order_id`` answers when nothing matches). An HTTP 404 is read before this. Any
    other reply that is not a whole order, such as an empty body, a web page, an error object, or
    another order, raises ``UnusableResponseError``: the venue did not say the order is absent,
    and the caller must not send it again or close it on that.
    """

    if isinstance(payload, list):
        payload = _only_order_for(payload, client_order_id)
        if payload is None:
            return None
    if not isinstance(payload, Mapping):
        raise UnusableResponseError(
            "Gemini order lookup answered with something that is not an order"
        )
    order_id = payload.get("order_id")
    if order_id is None or str(order_id) == "":
        raise UnusableResponseError("Gemini order lookup answered without an order ID")
    if provider_id is not None and str(order_id) != provider_id:
        raise UnusableResponseError("Gemini order lookup answered with another order")
    echoed = payload.get("client_order_id")
    if echoed is not None and str(echoed) != client_order_id:
        raise UnusableResponseError("Gemini order lookup answered with another client_order_id")
    _require_order_state(payload)
    trades = payload.get("trades")
    if trades is not None and (
        not isinstance(trades, list) or not all(isinstance(row, Mapping) for row in trades)
    ):
        raise UnusableResponseError("Gemini order lookup answered with trades that are not a list")
    return payload


def _require_order_state(payload: Mapping[str, Any]) -> None:
    """Raise ``UnusableResponseError`` unless the order's state fields hold usable values.

    Having the keys is not enough. ``executed_amount: null`` would read as an order with nothing
    filled, a state flag that is not a boolean would be read as "not live", and a value that is
    not a number would crash the adapter with an error nobody treats as a failed lookup.
    """

    if not _is_amount(payload.get("executed_amount")):
        raise UnusableResponseError("Gemini order lookup answered without the order's filled size")
    flags = [payload[name] for name in _ORDER_STATE_FIELDS if name in payload]
    if not flags or not all(isinstance(flag, bool) for flag in flags):
        raise UnusableResponseError("Gemini order lookup answered without the order's state")
    price = payload.get("avg_execution_price")
    if price is not None and not _is_amount(price):
        raise UnusableResponseError("Gemini order lookup answered with an unusable fill price")
    stamp = payload.get("timestampms")
    if stamp is not None:
        try:
            _timestamp(stamp)
        except (TypeError, ValueError, OverflowError, OSError):
            raise UnusableResponseError(
                "Gemini order lookup answered with an unusable order time"
            ) from None


def _is_amount(value: Any) -> bool:
    """Whether ``value`` is a finite, non-negative number, as a string or a JSON number."""

    if isinstance(value, bool) or not isinstance(value, str | int | float):
        return False
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return False
    return amount.is_finite() and amount >= 0


def _gemini_symbol(symbol: str) -> str:
    return symbol.replace("-", "").replace("/", "").lower()


def _gemini_fill(raw: Mapping[str, Any], order: Order) -> Fill:
    return Fill(
        fill_id=str(raw.get("tid") or raw.get("fill_id") or f"{order.order_id}-{raw.get('price')}"),
        order_id=order.order_id,
        symbol=order.request.symbol,
        side=order.request.side,
        quantity=_decimal(raw.get("amount"), default=Decimal("0.00000001")),
        price=_decimal(raw.get("price"), default=Decimal("0.00000001")),
        fee=_decimal(raw.get("fee_amount"), default=Decimal("0")),
        fee_asset=str(raw.get("fee_currency") or "USD"),
        occurred_at=_timestamp(raw.get("timestampms")),
    )


def _traded(trades: tuple[Mapping[str, Any], ...]) -> Decimal:
    return sum((_decimal(row.get("amount"), default=Decimal("0")) for row in trades), Decimal("0"))


def _order_status(raw: Mapping[str, Any], requested: Decimal) -> OrderStatus:
    if raw.get("is_cancelled") or str(raw.get("reason") or "").lower() in {"cancelled", "canceled"}:
        executed = _decimal(raw.get("executed_amount"), default=Decimal("0"))
        if executed > 0:
            _log_cancelled_with_executions(raw)
        # Nothing is left to cancel once the whole request has traded, whatever the flag says.
        return OrderStatus.FILLED if executed >= requested else OrderStatus.CANCELED
    if str(raw.get("reason") or "").lower() in {"invalidquantity", "rejected", "insufficientfunds"}:
        return OrderStatus.REJECTED
    filled = _decimal(raw.get("executed_amount"), default=Decimal("0"))
    if filled >= requested or str(raw.get("is_live")).lower() == "false" and filled > 0:
        return OrderStatus.FILLED
    if filled > 0:
        return OrderStatus.PARTIALLY_FILLED
    if raw.get("is_live"):
        return OrderStatus.OPEN
    return OrderStatus.PENDING_SUBMIT


_CANCEL_FLAG_FIELDS = (
    "is_cancelled",
    "reason",
    "is_live",
    "executed_amount",
    "original_amount",
    "remaining_amount",
)


def _log_cancelled_with_executions(raw: Mapping[str, Any]) -> None:
    """Record the status flags of an order that is marked cancelled yet has traded.

    Only an allow-list of status fields and the short client order id are written: no
    order id, price, trade or account detail.
    """

    fields = " ".join(f"{name}={_safe_flag(raw.get(name))}" for name in _CANCEL_FLAG_FIELDS)
    logger.warning(
        "Gemini order %s has executions and a cancelled flag: %s",
        str(raw.get("client_order_id") or "unknown")[:8],
        fields,
    )


def _safe_flag(value: Any) -> str:
    return str(value)[:32] if isinstance(value, bool | int | float | str) or value is None else "?"


def _recovered_request(raw: Mapping[str, Any], client_order_id: str) -> OrderRequest:
    side = OrderSide(str(raw.get("side") or "buy").lower())
    order_type = OrderType.LIMIT if raw.get("price") else OrderType.MARKET
    quantity = _decimal(
        raw.get("original_amount") or raw.get("amount") or raw.get("executed_amount"),
        default=Decimal("0.00000001"),
    )
    symbol = str(raw.get("symbol") or "btcusd").upper()
    if len(symbol) > 3 and "-" not in symbol:
        symbol = f"{symbol[:-3]}-{symbol[-3:]}"
    return OrderRequest(
        signal_id=uuid5(GEMINI_ORDER_NAMESPACE, f"signal|{client_order_id}"),
        strategy_version="provider-recovery",
        symbol=symbol,
        side=side,
        order_type=order_type,
        quantity=max(quantity, Decimal("0.00000001")),
        limit_price=_optional_decimal(raw.get("price")) if order_type is OrderType.LIMIT else None,
        client_order_id=UUID(client_order_id),
        correlation_id=uuid5(GEMINI_ORDER_NAMESPACE, f"correlation|{client_order_id}"),
    )


def _provider_uuid(value: str) -> UUID:
    try:
        return UUID(value)
    except ValueError:
        return uuid5(GEMINI_ORDER_NAMESPACE, value)


def _decimal(value: Any, *, default: Decimal | None = None) -> Decimal:
    if value is None:
        if default is not None:
            return default
        raise ValueError("provider response omitted a required decimal")
    return Decimal(str(value))


def _optional_decimal(value: Any) -> Decimal | None:
    return None if value is None else _decimal(value)


def _timestamp(value: Any) -> datetime:
    if value is None:
        return utc_now()
    return datetime.fromtimestamp(float(value) / 1000, tz=UTC)
