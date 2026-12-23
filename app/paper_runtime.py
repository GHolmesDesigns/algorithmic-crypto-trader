"""Orchestration for public market data and the trading path, in ``paper`` and ``live``.

One cycle serves both modes. ``live`` differs only in what it requires before starting and in
where its symbols, order sizes, and risk limits come from (#223).
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import ClassVar, Protocol

import httpx
from api.alerts import Alert
from api.operator import OperatorState
from api.system_events import DISCONNECT_EVENT, GAP_FILL_EVENT, SystemEventJournal
from brokers.http import (
    describe_provider_failure,
    is_transient_provider_failure,
    provider_failure_fields,
)
from brokers.interface import BrokerInterface
from core.disconnect import DisconnectReason
from core.guards import StartupGuardError
from core.models import Candle, MarketState, Quote, TradingMode, utc_now
from core.reconnect import ReconnectSettings
from core.resilience import CircuitOpen, RateLimitExceeded
from data.backfill import HistoricalCandleBackfiller, MissingCandles
from data.coinbase import GRANULARITY_SECONDS, CoinbaseRESTClient
from data.storage import CandleStore, SqlAlchemyCandleStore
from data.stream import WEBSOCKET_CANDLE_INTERVAL, CoinbaseWebSocketIngestor
from data.validation import MarketDataValidationError, MarketDataValidator
from db.session import create_database_engine, create_session_factory
from execution.audit import SqlAlchemyAuditStore
from risk.engine import ExchangeConstraints, RiskLimits
from risk.kill_switch import KillSwitchState
from risk.live_limits import LiveLimits
from strategy.reference import MovingAverageCrossStrategy

from app.trading import BrokerRiskInputs, CycleOutcome, CycleStatus, TradingCycle

logger = logging.getLogger(__name__)

INTERVAL = timedelta(seconds=GRANULARITY_SECONDS[WEBSOCKET_CANDLE_INTERVAL])
# How long to wait between attempts to load what trading needs after one failed.
STARTUP_RETRY_SECONDS = 60.0
_SYMBOL = re.compile(r"^[A-Z0-9]+-USD$")
# A gap fill that fails this way is an outage: the bars are missing or Coinbase cannot be reached.
_OUTAGE_ERRORS = (
    MissingCandles,
    MarketDataValidationError,
    httpx.TransportError,
    CircuitOpen,
    RateLimitExceeded,
)


def parse_paper_symbols(environ: Mapping[str, str]) -> tuple[str, ...]:
    """The trading symbols: ``PAPER_SYMBOLS``, the only list the trading path uses."""

    symbols = tuple(
        dict.fromkeys(
            item.strip().upper()
            for item in environ.get("PAPER_SYMBOLS", "BTC-USD").split(",")
            if item.strip()
        )
    )
    if not symbols or len(symbols) > 10 or any(not _SYMBOL.fullmatch(item) for item in symbols):
        raise StartupGuardError("PAPER_SYMBOLS must contain 1-10 comma-separated *-USD symbols")
    return symbols


class StartupInputUnavailable(RuntimeError):
    """Something trading needs could not be loaded, and a retry may succeed.

    Raised at startup, and for market history also after the live feed has dropped. The app then
    runs without trading and keeps retrying. What a retry cannot clear is a ``StartupGuardError``
    instead. ``condition`` names the critical alert sent while it lasts, and ``loaded_condition``
    the notice sent once the live feed has started.
    """

    waiting_for: ClassVar[str]
    condition: ClassVar[str]
    loaded_condition: ClassVar[str]
    loaded_message: ClassVar[str]

    def __init__(self, problem: str, *, alert: str) -> None:
        super().__init__(problem)
        self.alert = alert


class MarketHistoryUnavailable(StartupInputUnavailable):
    """A symbol's closed-candle history is incomplete or could not be loaded."""

    waiting_for = "complete market history"
    condition = "market_history_unavailable"
    loaded_condition = "market_history_loaded"
    loaded_message = "Price history is complete again"

    def __init__(self, symbol: str, *, after_disconnect: bool = False) -> None:
        when = "after the live feed dropped" if after_disconnect else "at startup"
        super().__init__(
            f"market history for {symbol} is incomplete or unavailable",
            alert=f"Price history for {symbol} is incomplete or could not be loaded {when}",
        )


class ExchangeRulesUnavailable(StartupInputUnavailable):
    """A symbol's exchange rules could not be read, for a reason that may clear on its own."""

    waiting_for = "the exchange's order rules"
    condition = "exchange_rules_unavailable"
    loaded_condition = "exchange_rules_loaded"
    loaded_message = "The exchange's order rules have been read"

    def __init__(self, symbol: str) -> None:
        super().__init__(
            f"exchange rules for {symbol} are temporarily unavailable",
            alert=f"The exchange's order rules for {symbol} could not be read at startup",
        )


def live_runtime_environ(environ: Mapping[str, str], limits: LiveLimits) -> dict[str, str]:
    """``live`` trades exactly the symbols and sizes in ``LIVE_ORDER_QUANTITIES``.

    ``PAPER_SYMBOLS`` and the paper order sizes are replaced, never merged, so a paper setting
    cannot add a symbol or size a real order. The strategy and data settings keep their names.
    """

    quantities = limits.order_quantities
    return {
        **environ,
        "PAPER_SYMBOLS": ",".join(quantities),
        "PAPER_ORDER_QUANTITIES": ",".join(f"{s}:{q}" for s, q in quantities.items()),
    }


class CycleRunner(Protocol):
    on_halt: Callable[[str], Awaitable[None]] | None

    async def on_market_state(self, state: MarketState) -> CycleOutcome: ...


class BackfillRunner(Protocol):
    async def run(
        self,
        product_id: str,
        start: datetime,
        end: datetime,
        *,
        granularity: str = "ONE_MINUTE",
        refresh_existing: bool = False,
    ) -> int: ...


class RestCloser(Protocol):
    async def close(self) -> None: ...


class StreamRunner(Protocol):
    on_candle: Callable[[Candle], Awaitable[None]] | None
    gap_fill: Callable[[str, datetime | None, datetime], Awaitable[None]] | None
    on_disconnect: Callable[[datetime, DisconnectReason], Awaitable[None]] | None
    on_healthy: Callable[[datetime], Awaitable[None]] | None
    last_candle_at: dict[str, datetime]

    async def run(self, stop: asyncio.Event, *, max_connections: int | None = None) -> None: ...

    def require_fresh_quote(self, product_id: str, *, now: datetime | None = None) -> Quote: ...


class DisposableEngine(Protocol):
    def dispose(self) -> None: ...


@dataclass(frozen=True, slots=True)
class PaperRuntimeConfig:
    symbols: tuple[str, ...]
    history_bars: int
    fast_window: int
    slow_window: int
    # Each symbol's order quantity and smallest order value, keyed by symbol (#170).
    order_quantities: Mapping[str, Decimal]
    min_notionals: Mapping[str, Decimal]
    # True when ``PAPER_ORDER_QUANTITIES`` is set: each symbol's limits then come from the
    # venue. False keeps the single-symbol setup built from the broker's capabilities.
    venue_rules: bool
    estimated_slippage: Decimal
    cooldown: timedelta
    loss_state_path: Path | None
    reconnect_storm_threshold: int
    reconnect_storm_window: timedelta
    reconnect_storm_alert_interval: timedelta
    reconnect_healthy_period: timedelta
    # "paper" or "live", for the messages an operator reads.
    label: str = "paper"

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> PaperRuntimeConfig:
        symbols = parse_paper_symbols(environ)
        fast = _integer(environ, "PAPER_STRATEGY_FAST_BARS", 3, minimum=1)
        slow = _integer(environ, "PAPER_STRATEGY_SLOW_BARS", 8, minimum=2)
        if slow <= fast:
            raise StartupGuardError("PAPER_STRATEGY_SLOW_BARS must exceed the fast window")
        history = _integer(environ, "PAPER_HISTORY_BARS", 50, minimum=slow + 1, maximum=300)
        quantities = _symbol_decimals(environ, "PAPER_ORDER_QUANTITIES", symbols)
        if quantities:
            missing = [item for item in symbols if item not in quantities]
            if missing:
                raise StartupGuardError(
                    f"PAPER_ORDER_QUANTITIES has no quantity for {', '.join(missing)}"
                )
        elif len(symbols) == 1:
            quantities = {
                symbols[0]: _decimal(environ, "PAPER_ORDER_QUANTITY", "0.0001", positive=True)
            }
        else:
            raise StartupGuardError(
                "PAPER_ORDER_QUANTITIES must give each of the PAPER_SYMBOLS its own quantity"
            )
        min_notional = _decimal(environ, "PAPER_MIN_NOTIONAL", "1", positive=True)
        notional_overrides = _symbol_decimals(environ, "PAPER_MIN_NOTIONALS", symbols)
        slippage = _decimal(environ, "PAPER_ESTIMATED_SLIPPAGE", "0.005", positive=False)
        if slippage > Decimal("0.01"):
            raise StartupGuardError("PAPER_ESTIMATED_SLIPPAGE must not exceed 0.01")
        cooldown_seconds = _integer(environ, "PAPER_COOLDOWN_SECONDS", 300, minimum=0)
        configured_loss_path = environ.get("LOSS_STATE_FILE", "").strip()
        loss_path: Path | None
        if configured_loss_path:
            loss_path = Path(configured_loss_path)
        else:
            kill_switch = environ.get("KILL_SWITCH_FILE", "").strip()
            loss_path = Path(kill_switch).with_name("loss-limits.json") if kill_switch else None
        reconnect = ReconnectSettings.from_env(environ)
        return cls(
            symbols=symbols,
            history_bars=history,
            fast_window=fast,
            slow_window=slow,
            order_quantities=quantities,
            min_notionals={item: notional_overrides.get(item, min_notional) for item in symbols},
            venue_rules=bool(environ.get("PAPER_ORDER_QUANTITIES", "").strip()),
            estimated_slippage=slippage,
            cooldown=timedelta(seconds=cooldown_seconds),
            loss_state_path=loss_path,
            reconnect_storm_threshold=reconnect.storm_threshold,
            reconnect_storm_window=reconnect.storm_window,
            reconnect_storm_alert_interval=reconnect.storm_alert_interval,
            reconnect_healthy_period=reconnect.healthy_connection_period,
        )


class PaperRuntime:
    """Own the public feed, closed-candle history, and one paper trading cycle."""

    def __init__(
        self,
        *,
        config: PaperRuntimeConfig,
        operator: OperatorState,
        cycle: CycleRunner,
        store: CandleStore,
        backfiller: BackfillRunner,
        rest_client: RestCloser,
        ingestor: StreamRunner,
        engine: DisposableEngine,
        system_events: SystemEventJournal | None = None,
        load_rules: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.config = config
        self.operator = operator
        self.cycle = cycle
        self.store = store
        self.backfiller = backfiller
        self.rest_client = rest_client
        self.ingestor = ingestor
        self.engine = engine
        self.system_events = system_events
        self.load_rules = load_rules
        self.stop_event = asyncio.Event()
        self.task: asyncio.Task[None] | None = None
        self._active_alerts: set[str] = set()
        self._alerted_at: dict[str, datetime] = {}
        self._disconnects: deque[datetime] = deque()
        self._stream_healthy = False
        self.ingestor.on_candle = self.on_candle
        self.ingestor.gap_fill = self.gap_fill
        self.ingestor.on_disconnect = self.on_disconnect
        self.ingestor.on_healthy = self.on_stream_healthy
        self.cycle.on_halt = self.on_halt

    async def start(self) -> None:
        """Load what trading needs and start the feed, or keep retrying in the background.

        An outage at Coinbase or the broker must not take the service down: the operator
        surface, the kill switch, and reconciliation matter most then. Only the live feed drives
        ``TradingCycle``, so until it starts no order can be placed (#204, #206). A
        ``StartupGuardError`` still refuses the start.
        """

        try:
            await self._load()
        except StartupInputUnavailable as exc:
            self._record_unavailable(exc)
            self.task = asyncio.create_task(self._run(exc), name="market-data")
            return
        self._record_feed_starting()
        self.task = asyncio.create_task(self._run(), name="market-data")

    async def _load(self) -> None:
        if self.load_rules is not None:
            await self.load_rules()
        await self._load_history()

    async def _load_history(self) -> None:
        """Load the newest contiguous window for every symbol, or none of them counts."""

        end = _bucket_start(utc_now())
        start = end - INTERVAL * self.config.history_bars
        for symbol in self.config.symbols:
            try:
                await self.backfiller.run(
                    symbol,
                    start,
                    end,
                    granularity=WEBSOCKET_CANDLE_INTERVAL,
                    refresh_existing=True,
                )
                latest = self.store.latest_opened_at(symbol, WEBSOCKET_CANDLE_INTERVAL)
                if latest is None:
                    raise RuntimeError("no closed market history is stored")
            except Exception as exc:
                raise MarketHistoryUnavailable(symbol) from exc
            self.ingestor.last_candle_at[symbol] = latest

    async def _wait_until_loaded(
        self, failure: StartupInputUnavailable
    ) -> StartupInputUnavailable | None:
        """Retry until every symbol's rules and history load; ``None`` if trading is refused.

        Returns the last failure, which names the notice to send. The kill switch is neither
        tripped nor re-armed here: one that was already paused or halted still blocks every order
        once the feed runs.
        """

        # A second outage in one run must send its own notice once it is over.
        self._clear_alert(failure.loaded_condition)
        while True:
            # Sent once; repeated only when the alert path itself failed.
            await self._alert_once(
                failure.condition,
                f"{failure.alert}, so nothing is being traded. The app is up and keeps retrying",
            )
            await asyncio.sleep(STARTUP_RETRY_SECONDS)
            try:
                await self._load()
            except StartupInputUnavailable as exc:
                self._record_unavailable(exc)
                failure = exc
            except StartupGuardError as exc:
                await self._refuse(exc)
                return None
            else:
                break
        self._clear_alert(failure.condition)
        self._record_feed_starting()
        logger.info("%s loaded after retrying; starting the live feed", failure.waiting_for)
        return failure

    async def _announce_loaded(self, failure: StartupInputUnavailable) -> None:
        await self._alert_once(
            failure.loaded_condition,
            f"{failure.loaded_message} and the live feed has started. "
            f"The kill switch is {self.operator.kill_switch.state.value}",
            severity="info",
        )

    def _record_unavailable(self, failure: StartupInputUnavailable) -> None:
        logger.warning("%s; retrying in %gs", failure, STARTUP_RETRY_SECONDS, exc_info=failure)
        self.operator.heartbeat(
            "primary", status="unhealthy", detail=f"waiting for {failure.waiting_for}"
        )
        self.operator.set_runtime("failed", f"{failure}; not trading, retrying")

    async def _refuse(self, refusal: StartupGuardError) -> None:
        """Stay up without trading when a retry finds what would have refused the start."""

        reason = str(refusal).removesuffix("; refusing to start")
        logger.error("trading refused after retrying: %s", reason)
        self.operator.heartbeat("primary", status="unhealthy", detail="trading refused")
        self.operator.set_runtime("failed", f"{reason}; not trading, not retrying")
        await self._alert_once(
            "paper_runtime_refused",
            f"Trading cannot start: {reason}. The app is up but not trading and has stopped "
            "retrying. Correct this, then restart the app",
        )

    def _record_feed_starting(self) -> None:
        self.operator.set_runtime("running", "waiting for the next closed live candle")
        self.operator.heartbeat(
            "primary", status="starting", detail="live feed connected task started"
        )

    async def _run(self, unavailable: StartupInputUnavailable | None = None) -> None:
        """Run the live feed, first waiting for whatever trading still lacks.

        A feed that drops and cannot load the bars it missed goes back to waiting, so trading
        resumes once the history is complete again (#214). Anything else that ends the feed
        halts trading.
        """

        while True:
            loaded = None
            if unavailable is not None:
                loaded = await self._wait_until_loaded(unavailable)
                if loaded is None:
                    return
            try:
                if loaded is None:
                    await self._run_feed()
                else:
                    # Delivering the notice can be slow, so it must not hold up the feed.
                    await asyncio.gather(self._run_feed(), self._announce_loaded(loaded))
                return
            except MarketHistoryUnavailable as exc:
                self._record_unavailable(exc)
                unavailable = exc
            except Exception:
                reason = f"{self.config.label} market-data runtime stopped"
                logger.exception(reason)
                self.operator.kill_switch.trip(reason)
                self.operator.heartbeat(
                    "primary", status="unhealthy", detail="market-data task stopped"
                )
                self.operator.set_runtime("failed", "market-data task stopped; trading halted")
                await self._alert_once(
                    "market_data_stopped",
                    "Live market data stopped unexpectedly; trading was halted",
                )
                return

    async def _run_feed(self) -> None:
        await self.ingestor.run(self.stop_event)
        if not self.stop_event.is_set():
            raise RuntimeError("market-data stream stopped unexpectedly")

    async def stop(self) -> None:
        self.stop_event.set()
        try:
            if self.task is not None:
                self.task.cancel()
                try:
                    await self.task
                except asyncio.CancelledError:
                    pass
        finally:
            try:
                await self.rest_client.close()
            finally:
                self.engine.dispose()
                self.operator.set_runtime("stopped", f"{self.config.label} runtime stopped")

    async def on_disconnect(self, at: datetime, reason: DisconnectReason) -> None:
        # Count the drop before the journal write so a journal failure can neither hide it from the
        # storm window nor leave the stream looking healthy.
        self._stream_healthy = False
        self._expire_disconnects(at)
        self._disconnects.append(at)
        if self.system_events is not None:
            try:
                # A DisconnectReason redacts and bounds itself, so the stored note is safe.
                self.system_events.record(
                    DISCONNECT_EVENT,
                    {"at": at.isoformat(), "reason_kind": reason.kind, "reason_note": reason.note},
                    now=at,
                )
            except Exception as exc:
                # Log the error class only: a database error message can echo the stored values.
                logger.warning(
                    "disconnect event could not be journaled error=%s", type(exc).__name__
                )
        if len(self._disconnects) >= self.config.reconnect_storm_threshold:
            await self._alert_once(
                "market_data_reconnect_storm",
                "Market-data reconnect storm: "
                f"{len(self._disconnects)} disconnects in "
                f"{self.config.reconnect_storm_window.total_seconds():g}s; "
                f"latest reason={reason.kind}",
                severity="warning",
                repeat_after=self.config.reconnect_storm_alert_interval,
                now=at,
            )

    async def on_stream_healthy(self, at: datetime) -> None:
        """Clear reconnect alerts only after the stream's heartbeat health window.

        Disconnect history survives healthy periods and leaves the window by age only, so a feed
        that drops every minute still counts as a storm. The ingestor reports health once per
        connection, often while the window still holds a storm, so the storm alert is checked
        again by `_clear_recovered_storm` for as long as the connection stays up.
        """

        self._stream_healthy = True
        self._clear_recovered_storm(at)
        self._clear_alert("market_data_disconnected")

    def _clear_recovered_storm(self, at: datetime) -> None:
        """Clear the storm alert once the stream is healthy and the window holds too few drops."""

        if not self._stream_healthy:
            return
        self._expire_disconnects(at)
        if len(self._disconnects) < self.config.reconnect_storm_threshold:
            self._clear_alert("market_data_reconnect_storm")

    def _expire_disconnects(self, at: datetime) -> None:
        cutoff = at - self.config.reconnect_storm_window
        while self._disconnects and self._disconnects[0] < cutoff:
            self._disconnects.popleft()

    async def gap_fill(self, symbol: str, last_closed: datetime | None, end: datetime) -> None:
        self.operator.heartbeat("primary", status="degraded", detail="market-data reconnecting")
        await self._alert_once(
            "market_data_disconnected",
            "Live market data disconnected; closed bars are being gap-filled before reconnect",
            severity="warning",
        )
        start = (
            last_closed + INTERVAL
            if last_closed is not None
            else end - INTERVAL * self.config.history_bars
        )
        if self.system_events is not None:
            self.system_events.record(
                GAP_FILL_EVENT,
                {
                    "symbol": symbol,
                    "from": start.isoformat() if last_closed is not None else None,
                    "to": end.isoformat(),
                },
                now=end,
            )
        if start < end:
            try:
                await self.backfiller.run(symbol, start, end, granularity=WEBSOCKET_CANDLE_INTERVAL)
            except Exception as exc:
                if not _is_outage(exc):
                    raise
                # The stream cannot go on past bars it does not have; `_run` waits for them.
                raise MarketHistoryUnavailable(symbol, after_disconnect=True) from exc

    async def on_candle(self, candle: Candle) -> None:
        # A closed live candle arrives only on a connection that has stayed up.
        self._clear_recovered_storm(utc_now())
        try:
            prior = self.store.latest(
                candle.symbol,
                WEBSOCKET_CANDLE_INTERVAL,
                self.config.history_bars - 1,
            )
            candles = (prior + (candle,))[-self.config.history_bars :]
            if len(candles) < self.config.slow_window + 1:
                raise ValueError("closed-candle history is incomplete")
            MarketDataValidator().validate_candles(candles, expected_interval=INTERVAL)
            quote = self.ingestor.require_fresh_quote(candle.symbol)
            self.store.upsert_many((candle,))
        except Exception:
            logger.exception("closed live candle could not be validated")
            self.operator.heartbeat(
                "primary", status="unhealthy", detail="closed candle could not be validated"
            )
            self.operator.set_runtime("degraded", "closed candle could not be validated")
            await self._alert_once(
                "market_data_processing_failed",
                "A closed live candle could not be persisted or validated; no order was submitted",
            )
            return
        try:
            outcome = await self.cycle.on_market_state(
                MarketState(
                    symbol=candle.symbol,
                    quote=quote,
                    candles=candles,
                    observed_at=utc_now(),
                )
            )
        except Exception:
            reason = f"{self.config.label} trading cycle failed unexpectedly"
            logger.exception(reason)
            self.operator.kill_switch.trip(reason)
            self.operator.heartbeat(
                "primary", status="unhealthy", detail="trading cycle failed unexpectedly"
            )
            self.operator.set_runtime("halted", "trading cycle failed; provider review required")
            await self._alert_once(
                "trading_cycle_failed",
                "The trading cycle failed unexpectedly; trading was halted and broker state must "
                "be reviewed",
            )
            return
        self._clear_alert("market_data_disconnected")
        self._clear_alert("market_data_processing_failed")
        self._record_outcome(outcome)

    async def on_halt(self, reason: str) -> None:
        await self._alert_once("trading_cycle_halted", f"Trading halted: {reason}")

    def _record_outcome(self, outcome: CycleOutcome) -> None:
        status = "unhealthy" if outcome.status is CycleStatus.HALTED else "healthy"
        self.operator.heartbeat(
            "primary", status=status, detail=f"{outcome.status.value}: {outcome.detail}"
        )
        self.operator.set_runtime(
            "running" if status == "healthy" else "halted",
            outcome.detail,
            cycle_status=outcome.status.value,
            cycle_at=utc_now(),
        )

    async def _alert_once(
        self,
        condition: str,
        message: str,
        *,
        severity: str = "critical",
        repeat_after: timedelta | None = None,
        now: datetime | None = None,
    ) -> None:
        current = now or utc_now()
        last = self._alerted_at.get(condition)
        if condition in self._active_alerts and (
            repeat_after is None or last is None or current - last < repeat_after
        ):
            return
        self._active_alerts.add(condition)
        try:
            await self.operator.emit_alert(
                Alert(condition=condition, severity=severity, message=message)
            )
        except Exception:
            # Notification failure must not escape into the stream reconnect loop.
            logger.exception("alert delivery path failed condition=%s", condition)
            self._clear_alert(condition)
            return
        self._alerted_at[condition] = current

    def _clear_alert(self, condition: str) -> None:
        self._active_alerts.discard(condition)
        self._alerted_at.pop(condition, None)


async def start_paper_runtime(
    application,
    *,
    environ: Mapping[str, str] | None = None,
    rest_client: CoinbaseRESTClient | None = None,
    ingestor: CoinbaseWebSocketIngestor | None = None,
) -> PaperRuntime | None:
    """Start the trading runtime in ``paper`` or ``live``, when it is explicitly enabled.

    ``live`` also needs a clean start: a kill switch that is not halted and no unresolved order.
    Otherwise the app stays up for the operator and trades nothing until it is restarted.
    """

    settings = application.state.startup_settings
    operator: OperatorState = application.state.operator_state
    if settings.trading_mode not in {TradingMode.PAPER, TradingMode.LIVE}:
        operator.set_runtime("disabled", "the market runtime runs only in paper or live mode")
        return None
    live = settings.trading_mode is TradingMode.LIVE
    label = "live" if live else "paper"
    if operator.broker is None:
        operator.set_runtime("disabled", f"{label} runtime requires a configured broker")
        operator.heartbeat(
            "primary", status="unhealthy", detail=f"{label} broker is not configured"
        )
        return None
    if not hasattr(application.state, "execution") or not hasattr(
        application.state, "trading_lock"
    ):
        raise StartupGuardError(f"{label} runtime requires scheduled reconciliation")

    values = os.environ if environ is None else environ
    flag = "LIVE_RUNTIME_ENABLED" if live else "PAPER_RUNTIME_ENABLED"
    enabled = values.get(flag, "0").strip().lower()
    if enabled not in {"0", "1", "false", "true"}:
        raise StartupGuardError(f"{flag} must be true or false")
    if enabled in {"0", "false"}:
        operator.set_runtime("disabled", f"{flag} is false")
        return None
    live_limits: LiveLimits | None = application.state.live_limits if live else None
    if live:
        if live_limits is None:
            raise StartupGuardError("live runtime requires the live limits")
        values = live_runtime_environ(values, live_limits)
        refusal = _live_start_refusal(application, values)
        if refusal is not None:
            await _refuse_live_start(operator, refusal)
            return None
    config = replace(PaperRuntimeConfig.from_env(values), label=label)
    broker = operator.broker
    # Empty until every symbol's own limits are known, and the risk gate refuses a symbol
    # without limits, so none is ever traded unchecked or with another symbol's numbers.
    constraints: dict[str, ExchangeConstraints] = {}

    async def load_rules() -> None:
        if not constraints:
            constraints.update(await resolve_constraints(config, broker))

    engine = create_database_engine(settings.database_url, settings.trading_mode)
    session_factory = create_session_factory(engine)
    store = SqlAlchemyCandleStore(session_factory)
    strategy = MovingAverageCrossStrategy(
        fast=config.fast_window,
        slow=config.slow_window,
        quantity=config.order_quantities,
    )
    operator.register_strategy("primary", strategy.strategy_version)
    operator.set_local_data(strategy_version=strategy.strategy_version)
    public_rest = rest_client or CoinbaseRESTClient()
    risk_inputs = BrokerRiskInputs(
        broker,
        constraints=constraints,
        estimated_slippage=config.estimated_slippage,
        cooldown=config.cooldown,
        loss_state_path=config.loss_state_path,
    )
    limits = (live_limits.risk if live_limits else RiskLimits()).model_copy(
        update={"max_quote_age_seconds": broker.capabilities.max_quote_age_seconds}
    )
    cycle = TradingCycle(
        strategy=strategy,
        execution=application.state.execution,
        audit=SqlAlchemyAuditStore(session_factory),
        kill_switch=application.state.kill_switch,
        risk_inputs=risk_inputs,
        limits=limits,
        kill_switch_flag=Path(values["TRADING_KILL_SWITCH_FILE"])
        if values.get("TRADING_KILL_SWITCH_FILE", "").strip()
        else None,
        lock=application.state.trading_lock,
    )
    stream = ingestor or CoinbaseWebSocketIngestor(
        config.symbols,
        healthy_connection_seconds=config.reconnect_healthy_period.total_seconds(),
    )
    runtime = PaperRuntime(
        config=config,
        operator=operator,
        cycle=cycle,
        store=store,
        backfiller=HistoricalCandleBackfiller(public_rest, store),
        rest_client=public_rest,
        ingestor=stream,
        engine=engine,
        system_events=getattr(application.state, "system_events", None),
        load_rules=load_rules,
    )
    try:
        await runtime.start()
    except Exception:
        await public_rest.close()
        engine.dispose()
        raise
    application.state.paper_runtime = runtime
    return runtime


def _live_start_refusal(application, environ: Mapping[str, str]) -> str | None:
    """Why ``live`` must not start trading now, or ``None``."""

    flag = environ.get("TRADING_KILL_SWITCH_FILE", "").strip()
    kill_switch = application.state.kill_switch
    kill_switch.sync_external_state(env=environ, flag_path=Path(flag) if flag else None)
    if kill_switch.state is KillSwitchState.HALTED:
        return "the kill switch is halted"
    try:
        pending = application.state.execution.store.pending()
    except Exception:
        logger.exception("persisted orders could not be read before starting live trading")
        return "persisted orders could not be read"
    if pending:
        return f"{len(pending)} order(s) are unresolved"
    return None


async def _refuse_live_start(operator: OperatorState, reason: str) -> None:
    logger.error("live trading not started: %s", reason)
    operator.set_runtime("disabled", f"{reason}; live trading not started")
    operator.heartbeat("primary", status="unhealthy", detail="live trading not started")
    try:
        await operator.emit_alert(
            Alert(
                condition="live_runtime_refused",
                severity="critical",
                message=f"Live trading did not start: {reason}. Resolve this, re-arm if the "
                "kill switch is halted, then restart the app",
            )
        )
    except Exception:
        logger.exception("alert delivery path failed condition=live_runtime_refused")


async def resolve_constraints(
    config: PaperRuntimeConfig, broker: BrokerInterface
) -> dict[str, ExchangeConstraints]:
    """Every traded symbol's exchange limits, or an error when any symbol's are incomplete.

    Without ``PAPER_ORDER_QUANTITIES`` the one symbol keeps the limits it always had: the
    broker's increments and ``PAPER_MIN_NOTIONAL``. With it, every symbol takes the venue's
    published rules (a read-only call), and the larger of the venue's and the configured
    minimum order value applies. A quantity that does not sit on its symbol's own step is
    refused here, before any order can be built.

    ``ExchangeRulesUnavailable`` means the venue could not answer right now and retrying may
    work (#206). Anything else that leaves a symbol without its rules is a ``StartupGuardError``.
    """

    capabilities = broker.capabilities
    result: dict[str, ExchangeConstraints] = {}
    unavailable: tuple[str, Exception] | None = None
    for symbol in config.symbols:
        quantity = config.order_quantities[symbol]
        if not config.venue_rules:
            increment = capabilities.quantity_increment
            if increment <= 0 or capabilities.price_increment <= 0:
                raise StartupGuardError("configured broker increments must be positive")
            constraints = ExchangeConstraints(
                min_quantity=increment,
                quantity_increment=increment,
                min_notional=config.min_notionals[symbol],
                price_increment=capabilities.price_increment,
            )
            if not _quantity_fits(constraints, quantity):
                raise StartupGuardError(
                    "PAPER_ORDER_QUANTITY does not match the configured broker quantity increment"
                )
        else:
            try:
                rules = await broker.get_symbol_rules(symbol)
            except Exception as exc:
                logger.warning(
                    "exchange rules for %s could not be read: %s",
                    symbol,
                    describe_provider_failure(exc),
                    exc_info=True,
                    extra={"event": provider_failure_fields(exc)},
                )
                if is_transient_provider_failure(exc):
                    # Read on: what another symbol's rules refuse must refuse the start now.
                    unavailable = unavailable or (symbol, exc)
                    continue
                raise StartupGuardError(
                    f"the exchange rules for {symbol} could not be read; refusing to start"
                ) from exc
            if rules is None:
                raise StartupGuardError(
                    f"the broker publishes no usable order rules for {symbol}; refusing to start"
                )
            constraints = ExchangeConstraints(
                min_quantity=rules.min_quantity,
                quantity_increment=rules.quantity_increment,
                min_notional=max(rules.min_notional or Decimal("0"), config.min_notionals[symbol]),
                price_increment=rules.price_increment,
            )
            if not _quantity_fits(constraints, quantity):
                raise StartupGuardError(
                    f"PAPER_ORDER_QUANTITIES for {symbol} does not match that symbol's "
                    f"minimum ({constraints.min_quantity}) and step "
                    f"({constraints.quantity_increment})"
                )
        result[symbol] = constraints
    if unavailable is not None:
        symbol, cause = unavailable
        raise ExchangeRulesUnavailable(symbol) from cause
    return result


def _quantity_fits(constraints: ExchangeConstraints, quantity: Decimal) -> bool:
    """The risk engine's own test: at least the minimum, and a whole number of steps above it."""

    return (
        quantity >= constraints.min_quantity
        and (quantity - constraints.min_quantity) % constraints.quantity_increment == 0
    )


def _is_outage(failure: Exception) -> bool:
    """Whether waiting may bring the bars. A bad request, reply, or save is not an outage."""

    if isinstance(failure, httpx.HTTPStatusError):
        status = failure.response.status_code
        return status >= 500 or status in (408, 429)
    return isinstance(failure, _OUTAGE_ERRORS)


def _bucket_start(moment: datetime) -> datetime:
    seconds = int(INTERVAL.total_seconds())
    return datetime.fromtimestamp(int(moment.timestamp()) // seconds * seconds, tz=UTC)


def _integer(
    environ: Mapping[str, str],
    name: str,
    default: int,
    *,
    minimum: int,
    maximum: int | None = None,
) -> int:
    try:
        value = int(environ.get(name, str(default)))
    except ValueError as exc:
        raise StartupGuardError(f"{name} must be an integer") from exc
    if value < minimum or (maximum is not None and value > maximum):
        suffix = f" and at most {maximum}" if maximum is not None else ""
        raise StartupGuardError(f"{name} must be at least {minimum}{suffix}")
    return value


def _decimal(environ: Mapping[str, str], name: str, default: str, *, positive: bool) -> Decimal:
    return _parse_decimal(name, environ.get(name, default), positive=positive)


def _parse_decimal(name: str, raw: str, *, positive: bool) -> Decimal:
    try:
        value = Decimal(raw)
    except InvalidOperation as exc:
        raise StartupGuardError(f"{name} must be a decimal") from exc
    if not value.is_finite() or (value <= 0 if positive else value < 0):
        qualifier = "positive" if positive else "non-negative"
        raise StartupGuardError(f"{name} must be a finite {qualifier} decimal")
    return value


def _symbol_decimals(
    environ: Mapping[str, str], name: str, symbols: tuple[str, ...]
) -> dict[str, Decimal]:
    """Parse ``BTC-USD:0.0001,ETH-USD:0.01``; empty when the setting is unset or blank.

    Every entry must name a symbol in ``PAPER_SYMBOLS`` once, so a typo or a leftover entry
    stops the start instead of silently sizing nothing.
    """

    result: dict[str, Decimal] = {}
    for item in environ.get(name, "").split(","):
        if not item.strip():
            continue
        symbol, separator, raw = item.partition(":")
        symbol = symbol.strip().upper()
        if not separator or not _SYMBOL.fullmatch(symbol):
            raise StartupGuardError(f"{name} entries must look like BTC-USD:0.0001")
        if symbol not in symbols:
            raise StartupGuardError(f"{name} names {symbol}, which is not in PAPER_SYMBOLS")
        if symbol in result:
            raise StartupGuardError(f"{name} names {symbol} more than once")
        result[symbol] = _parse_decimal(f"{name} for {symbol}", raw.strip(), positive=True)
    return result
