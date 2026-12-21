"""#214: an exchange outage under a running feed must not need a restart.

When the live feed drops, the bars it missed are loaded before it reconnects. If Coinbase cannot
give them, the feed used to end for good and the kill switch tripped. These tests drive the real
stream through the service's lifespan: an outage stops trading without tripping the switch, and
the feed starts again by itself once the history is complete. A fault that is not an outage still
halts.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from app.paper_runtime import INTERVAL
from core.models import Candle, KillSwitchState, utc_now
from data.storage import SqlAlchemyCandleStore
from data.stream import CoinbaseWebSocketIngestor
from db.models import MarketCandleRecord
from sqlalchemy import create_engine, delete, select

from tests.test_startup_market_data import FAILURES, Service, complete, gap, raw_candles, until

SYMBOL = "BTC-USD"
OUTAGE = ("critical", "market_history_unavailable")
RECOVERED = ("info", "market_history_loaded")
# The disconnect warning repeats for each outage only after a healthy connection clears it.
DISCONNECTED = ("warning", "market_data_disconnected")


class Link:
    """One scripted Coinbase connection: the test sends it messages or drops it."""

    def __init__(self) -> None:
        self.inbox: asyncio.Queue[Any] = asyncio.Queue()

    async def send(self, _message: str) -> None:
        return None

    async def recv(self) -> str:
        item = await self.inbox.get()
        if isinstance(item, BaseException):
            raise item
        return json.dumps(item)

    async def close(self) -> None:
        return None


def keep_time_zones(monkeypatch) -> None:
    """SQLite drops the time zone that PostgreSQL returns for a stored candle."""

    stored_latest_opened_at = SqlAlchemyCandleStore.latest_opened_at
    stored_latest = SqlAlchemyCandleStore.latest

    def aware(value: datetime) -> datetime:
        return value.replace(tzinfo=value.tzinfo or UTC)

    def latest_opened_at(store, symbol: str, interval: str) -> datetime | None:
        value = stored_latest_opened_at(store, symbol, interval)
        return None if value is None else aware(value)

    def latest(store, symbol: str, interval: str, limit: int) -> tuple[Candle, ...]:
        times = ("opened_at", "closed_at", "as_of", "ingested_at")
        return tuple(
            candle.model_copy(update={name: aware(getattr(candle, name)) for name in times})
            for candle in stored_latest(store, symbol, interval, limit)
        )

    monkeypatch.setattr(SqlAlchemyCandleStore, "latest_opened_at", latest_opened_at)
    monkeypatch.setattr(SqlAlchemyCandleStore, "latest", latest)


class LiveService(Service):
    """The startup harness with the real stream in place of the fake feed."""

    def __init__(self, tmp_path, monkeypatch) -> None:
        super().__init__(tmp_path, monkeypatch, complete)
        keep_time_zones(monkeypatch)
        self.links: list[Link] = []
        self.feed = CoinbaseWebSocketIngestor(
            (SYMBOL,), connect=self._connect, reconnect_base_seconds=0.001
        )

    async def _connect(self, _url: str) -> Link:
        self.links.append(Link())
        return self.links[-1]

    @property
    def runtime(self):
        return self.application.state.paper_runtime

    @property
    def snapshot(self):
        return self.application.state.operator_state.snapshot

    def drop(self) -> None:
        """Lose the connection with three closed bars still to be loaded."""

        engine = create_engine(self.url, future=True)
        try:
            with engine.begin() as connection:
                newest = connection.scalars(
                    select(MarketCandleRecord.candle_id)
                    .order_by(MarketCandleRecord.opened_at.desc())
                    .limit(3)
                ).all()
                connection.execute(
                    delete(MarketCandleRecord).where(MarketCandleRecord.candle_id.in_(newest))
                )
        finally:
            engine.dispose()
        self.feed.last_candle_at[SYMBOL] -= INTERVAL * 3
        self.links[-1].inbox.put_nowait(ConnectionError("Coinbase closed the connection"))

    async def close_a_candle(self) -> None:
        """Send the next bucket and then the one after it, which closes the first."""

        opened = self.feed.last_candle_at[SYMBOL] + INTERVAL
        now = utc_now().isoformat()
        self._send("heartbeats")
        self._send("ticker", tickers=[{"best_bid": "59999", "best_ask": "60000", "time": now}])
        self._send("candles", candles=[_bucket(opened)])
        self._send("candles", candles=[_bucket(opened + INTERVAL)])
        await until(lambda: self.snapshot.runtime_last_cycle_status is not None)

    def _send(self, channel: str, **rows: list[dict[str, str]]) -> None:
        events = [
            {key: [{"product_id": SYMBOL, **row} for row in value] for key, value in rows.items()}
        ]
        self.links[-1].inbox.put_nowait({"channel": channel, "events": events})


def _bucket(opened_at: datetime) -> dict[str, str]:
    prices = {"open": "60008", "high": "60010", "low": "60006", "close": "60009", "volume": "1"}
    return {"start": str(int(opened_at.timestamp())), **prices}


@pytest.mark.parametrize("failure", FAILURES)
async def test_an_outage_under_the_feed_waits_and_then_trades_again(
    tmp_path, monkeypatch, failure
) -> None:
    service = LiveService(tmp_path, monkeypatch)

    async with service.running():
        await until(lambda: len(service.links) == 1)
        service.coinbase.answer = failure
        service.drop()
        await until(lambda: OUTAGE in service.phone.sent())

        requests = service.coinbase.requests
        await until(lambda: service.coinbase.requests >= requests + 3)
        assert service.switch is KillSwitchState.RUNNING
        assert service.runtime_status == "failed"
        assert "not trading" in service.snapshot.runtime_detail
        assert service.snapshot.strategy_heartbeats[0].status == "unhealthy"
        assert len(service.links) == 1  # no feed, so nothing can drive the trading cycle
        assert "after the live feed dropped" in service.phone.alerts[-1].message

        service.coinbase.answer = complete
        await until(lambda: len(service.links) == 2 and RECOVERED in service.phone.sent())
        await service.close_a_candle()

        assert service.runtime_status == "running"
        assert service.switch is KillSwitchState.RUNNING
        assert service.phone.sent() == [DISCONNECTED, OUTAGE, RECOVERED]
        assert "kill switch is running" in service.phone.alerts[-1].message


async def test_a_second_outage_alerts_again(tmp_path, monkeypatch) -> None:
    service = LiveService(tmp_path, monkeypatch)

    async with service.running():
        for outage in (1, 2):
            await until(lambda n=outage: len(service.links) == n)
            service.coinbase.answer = gap
            service.drop()
            await until(lambda n=outage: service.phone.sent().count(OUTAGE) == n)

            service.coinbase.answer = complete
            await until(lambda n=outage: service.phone.sent().count(RECOVERED) == n)

        assert service.switch is KillSwitchState.RUNNING


@pytest.mark.parametrize("control", ["pause", "emergency-stop"])
async def test_a_stopped_kill_switch_stays_stopped_when_the_feed_returns(
    tmp_path, monkeypatch, control
) -> None:
    service = LiveService(tmp_path, monkeypatch)

    async with service.running() as client:
        await until(lambda: len(service.links) == 1)
        service.coinbase.answer = gap
        service.drop()
        await until(lambda: OUTAGE in service.phone.sent())
        assert (await client.post(f"/operator/{control}")).status_code == 200
        stopped = service.switch
        assert stopped is not KillSwitchState.RUNNING

        service.coinbase.answer = complete
        await until(lambda: RECOVERED in service.phone.sent())

        assert service.switch is stopped
        assert f"kill switch is {stopped.value}" in service.phone.alerts[-1].message
        assert service.broker.submitted == []


def bad_request(request: httpx.Request) -> httpx.Response:
    return httpx.Response(400, request=request)


def not_candles(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"error": "unexpected"}, request=request)


def broken_bar(request: httpx.Request) -> httpx.Response:
    candles = raw_candles(request)
    candles[0]["open"] = "60012"  # above the high
    return httpx.Response(200, json={"candles": candles}, request=request)


@pytest.mark.parametrize("fault", [bad_request, not_candles, broken_bar])
async def test_a_reply_that_is_wrong_rather_than_missing_still_halts(
    tmp_path, monkeypatch, fault
) -> None:
    service = LiveService(tmp_path, monkeypatch)

    async with service.running():
        await until(lambda: len(service.links) == 1)
        service.coinbase.answer = fault
        service.drop()
        await until(lambda: ("critical", "market_data_stopped") in service.phone.sent())

        assert service.switch is KillSwitchState.HALTED
        assert service.runtime_status == "failed"
        assert OUTAGE not in service.phone.sent()


async def test_bars_that_cannot_be_saved_still_halt(tmp_path, monkeypatch) -> None:
    service = LiveService(tmp_path, monkeypatch)

    async with service.running():
        await until(lambda: len(service.links) == 1)

        def refuse(*_args: Any) -> int:
            raise RuntimeError("the database is down")

        monkeypatch.setattr(service.runtime.store, "upsert_many", refuse)
        service.drop()
        await until(lambda: ("critical", "market_data_stopped") in service.phone.sent())

        assert service.switch is KillSwitchState.HALTED
        assert OUTAGE not in service.phone.sent()


async def test_stopping_the_app_during_an_outage_ends_the_task(tmp_path, monkeypatch) -> None:
    service = LiveService(tmp_path, monkeypatch)

    async with service.running():
        await until(lambda: len(service.links) == 1)
        service.coinbase.answer = gap
        service.drop()
        await until(lambda: OUTAGE in service.phone.sent())

    assert service.runtime.task.cancelled()
    assert service.runtime_status == "stopped"
