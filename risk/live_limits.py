"""The limits the owner must write down before live mode may start (#222).

``RiskLimits`` has code defaults that suit paper trading. Live mode takes none of them for the
values below: each comes from its own setting, and a missing or unusable one refuses the start.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from core.guards import StartupGuardError

from risk.engine import RiskLimits

_SYMBOL = re.compile(r"[A-Z0-9]{2,15}-USD")

# Setting name -> the ``RiskLimits`` field it replaces.
_AMOUNTS = {
    "LIVE_MAX_TRADE_NOTIONAL": "max_trade_notional",
    "LIVE_MAX_AGGREGATE_ALLOCATION": "max_aggregate_allocation",
    "LIVE_MIN_CASH_RESERVE": "min_cash_reserve",
    "LIVE_MAX_DAILY_LOSS": "max_daily_loss",
    "LIVE_MAX_DRAWDOWN": "max_drawdown",
}
_POSITIONS = "LIVE_MAX_SYMBOL_POSITIONS"
_QUANTITIES = "LIVE_ORDER_QUANTITIES"


@dataclass(frozen=True, slots=True)
class LiveLimits:
    risk: RiskLimits
    # Keyed by the same symbols as ``risk.symbol_position_limits``.
    order_quantities: Mapping[str, Decimal]


def load_live_limits(environ: Mapping[str, str] | None = None) -> LiveLimits:
    """Read every live limit, or refuse the start naming the setting that is wrong."""

    values = os.environ if environ is None else environ
    amounts = {field: _positive(name, values.get(name, "")) for name, field in _AMOUNTS.items()}
    if amounts["max_drawdown"] >= 1:
        raise StartupGuardError("LIVE_MAX_DRAWDOWN is a fraction and must be below 1")
    positions = _per_symbol(_POSITIONS, values.get(_POSITIONS, ""))
    quantities = _per_symbol(_QUANTITIES, values.get(_QUANTITIES, ""))
    if positions.keys() != quantities.keys():
        differing = ", ".join(sorted(positions.keys() ^ quantities.keys()))
        raise StartupGuardError(
            f"{_POSITIONS} and {_QUANTITIES} must name the same symbols; check {differing}"
        )
    for symbol, quantity in quantities.items():
        if quantity > positions[symbol]:
            raise StartupGuardError(f"{_QUANTITIES} for {symbol} exceeds its {_POSITIONS} limit")
    return LiveLimits(
        risk=RiskLimits.model_validate({**amounts, "symbol_position_limits": positions}),
        order_quantities=quantities,
    )


def _positive(name: str, raw: str) -> Decimal:
    if not raw.strip():
        raise StartupGuardError(f"live mode requires {name}")
    try:
        value = Decimal(raw.strip())
    except InvalidOperation as exc:
        raise StartupGuardError(f"{name} must be a decimal") from exc
    if not value.is_finite() or value <= 0:
        raise StartupGuardError(f"{name} must be a finite positive decimal")
    return value


def _per_symbol(name: str, raw: str) -> dict[str, Decimal]:
    """Parse ``BTC-USD:0.0001,ETH-USD:0.01``."""

    result: dict[str, Decimal] = {}
    for item in raw.split(","):
        if not item.strip():
            continue
        symbol, separator, amount = item.partition(":")
        symbol = symbol.strip().upper()
        if not separator or not _SYMBOL.fullmatch(symbol):
            raise StartupGuardError(f"{name} entries must look like BTC-USD:0.0001")
        if symbol in result:
            raise StartupGuardError(f"{name} names {symbol} more than once")
        result[symbol] = _positive(f"{name} for {symbol}", amount)
    if not result:
        raise StartupGuardError(f"live mode requires {name}")
    return result
