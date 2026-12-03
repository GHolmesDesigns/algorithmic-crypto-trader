"""Each Coinbase connection is judged only on its own heartbeats (issue #200)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest
from core.disconnect import DisconnectReason
from data.stream import CoinbaseWebSocketIngestor

from tests.stream_support import (
    HEARTBEAT,
    SILENCE,
    SUBSCRIBED,
    TICKER,
    ClockedTransport,
    ManualClock,
    Step,
    heartbeats,
    peer_close,
)

# 2026-12-03, one second before the last heartbeat; the timeout then lands at 06:59:37 UTC.
T0 = datetime(2026, 12, 3, 6, 59, 6, tzinfo=UTC)
BUDGET = 30.0
HEALTHY_AFTER = 60.0


@dataclass
class StreamRun:
    disconnects: list[tuple[datetime, DisconnectReason]] = field(default_factory=list)
    healthy: list[datetime] = field(default_factory=list)
    connections: int = 0

    @property
    def kinds(self) -> list[str]:
        return [reason.kind for _at, reason in self.disconnects]

    @property
    def notes(self) -> list[str]:
        return [reason.note for _at, reason in self.disconnects]


async def run_connections(
    monkeypatch, clock: ManualClock, transports: list[ClockedTransport], stop: asyncio.Event
) -> StreamRun:
    """Run the real ingestor over scripted connections, at most one per transport."""

    run = StreamRun()
    pending = list(transports)

    async def connect(_url: str) -> ClockedTransport:
        run.connections += 1
        return pending.pop(0)

    async def on_disconnect(at: datetime, reason: DisconnectReason) -> None:
        run.disconnects.append((at, reason))

    async def on_healthy(at: datetime) -> None:
        run.healthy.append(at)

    monkeypatch.setattr("data.stream.asyncio.sleep", clock.sleep)
    ingestor = CoinbaseWebSocketIngestor(
        ("BTC-USD",),
        connect=connect,
        on_disconnect=on_disconnect,
        on_healthy=on_healthy,
        heartbeat_timeout_seconds=BUDGET,
        healthy_connection_seconds=HEALTHY_AFTER,
        clock=clock,
    )
    await ingestor.run(stop, max_connections=len(transports))
    return run


def heartbeat_then_silence(clock: ManualClock) -> ClockedTransport:
    """The connection that died on 2026-12-03: one heartbeat, then 30 seconds of nothing."""

    return ClockedTransport(clock, [(1, HEARTBEAT), (BUDGET, SILENCE)])


def since(transport: ClockedTransport, seconds: float) -> datetime:
    assert transport.connected_at is not None
    return transport.connected_at + timedelta(seconds=seconds)


@pytest.mark.asyncio
async def test_after_a_heartbeat_timeout_the_next_connection_stays_up_and_reports_healthy(
    monkeypatch,
) -> None:
    clock = ManualClock(T0)
    stop = asyncio.Event()
    # Coinbase acknowledges the subscription before the first heartbeat on every new connection.
    recovered: list[Step] = [(0.5, SUBSCRIBED), *heartbeats(70)]
    second = ClockedTransport(clock, recovered, stop=stop)
    transports = [
        heartbeat_then_silence(clock),
        second,
        # Spares for the old behavior, which dropped every reconnect as stale.
        ClockedTransport(clock, recovered),
        ClockedTransport(clock, recovered),
    ]

    run = await run_connections(monkeypatch, clock, transports, stop)

    assert run.kinds == ["heartbeat_timeout"]
    assert run.notes == ["HeartbeatTimeout: Coinbase heartbeat timeout"]
    assert run.disconnects[0][0] == T0 + timedelta(seconds=1 + BUDGET)
    assert run.connections == 2
    assert second.received == 71 and not second.steps
    # Health comes from the first heartbeat a full healthy window after the connection started.
    assert run.healthy == [since(second, 60.5)]


@pytest.mark.asyncio
async def test_a_silent_connection_after_a_heartbeat_timeout_still_times_out(monkeypatch) -> None:
    clock = ManualClock(T0)
    transports = [
        heartbeat_then_silence(clock),
        ClockedTransport(clock, [(0.5, SUBSCRIBED), (BUDGET, SILENCE)]),
    ]

    run = await run_connections(monkeypatch, clock, transports, asyncio.Event())

    assert run.kinds == ["heartbeat_timeout", "heartbeat_timeout"]
    assert run.notes[1] == "HeartbeatTimeout: Coinbase heartbeat timeout"
    assert run.healthy == []


@pytest.mark.asyncio
async def test_a_connection_without_a_heartbeat_ends_one_budget_after_it_started(
    monkeypatch,
) -> None:
    clock = ManualClock(T0)
    # A quick drop: the earlier connection's heartbeat is recent, but never counts for the new one.
    first = ClockedTransport(clock, [(1, HEARTBEAT), (10, peer_close())])
    second = ClockedTransport(clock, [(0.5, SUBSCRIBED), *[(5, TICKER)] * 10])

    run = await run_connections(monkeypatch, clock, [first, second], asyncio.Event())

    assert run.kinds == ["closed_by_peer", "heartbeat_timeout"]
    assert run.notes[1] == "HeartbeatTimeout: Coinbase heartbeat is stale"
    # Tickers arrive every 5 s after the acknowledgement; the first more than 30 s after the
    # connection started, at 30.5 s, ends it. The old heartbeat would have ended it at 20.5 s.
    assert run.disconnects[1][0] == since(second, 30.5)
    assert run.healthy == []


@pytest.mark.asyncio
@pytest.mark.parametrize("after_timeout", [False, True], ids=["first", "after-timeout"])
async def test_heartbeats_that_stop_while_tickers_continue_still_end_the_connection(
    monkeypatch, after_timeout: bool
) -> None:
    clock = ManualClock(T0)
    quiet_heartbeats = ClockedTransport(
        clock, [(0.5, SUBSCRIBED), *heartbeats(5), *[(5, TICKER)] * 10]
    )
    earlier = [heartbeat_then_silence(clock)] if after_timeout else []

    run = await run_connections(monkeypatch, clock, [*earlier, quiet_heartbeats], asyncio.Event())

    assert run.kinds[-1] == "heartbeat_timeout"
    assert run.notes[-1] == "HeartbeatTimeout: Coinbase heartbeat is stale"
    # Last heartbeat at 5.5 s; the ticker at 35.5 s is exactly on budget, the one at 40.5 s is past.
    assert run.disconnects[-1][0] == since(quiet_heartbeats, 40.5)
    assert len(run.disconnects) == len(earlier) + 1
