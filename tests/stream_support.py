"""Scripted Coinbase WebSocket connections on an injected clock, for heartbeat tests."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta

from websockets.exceptions import ConnectionClosed
from websockets.frames import Close

HEARTBEAT = json.dumps(
    {
        "channel": "heartbeats",
        "events": [{"current_time": "2026-12-03 06:59:07 +0000 UTC", "heartbeat_counter": 1}],
    }
)
# What Coinbase sends after a subscribe request; it is not a heartbeat.
SUBSCRIBED = json.dumps(
    {
        "channel": "subscriptions",
        "events": [
            {
                "subscriptions": {
                    "heartbeats": ["heartbeats"],
                    "candles": ["BTC-USD"],
                    "ticker": ["BTC-USD"],
                }
            }
        ],
    }
)
TICKER = json.dumps(
    {
        "channel": "ticker",
        "timestamp": "2026-12-03T07:00:00Z",
        "events": [
            {
                "type": "update",
                "tickers": [
                    {"product_id": "BTC-USD", "best_bid": "91000.10", "best_ask": "91000.20"}
                ],
            }
        ],
    }
)
# The receive that ends a quiet connection: `asyncio.wait_for` passes a TimeoutError raised by the
# receive on unchanged, so the ingestor takes the same branch as when its own budget runs out.
SILENCE = TimeoutError

Step = tuple[float, str | BaseException | type[BaseException]]


def peer_close() -> ConnectionClosed:
    return ConnectionClosed(Close(1001, "going away"), None)


class ManualClock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    async def sleep(self, seconds: float) -> None:
        """Stand-in for the reconnect backoff: time passes, nothing waits."""

        self.now += timedelta(seconds=seconds)


class ClockedTransport:
    """Replays ``(seconds, message)`` steps on a shared clock.

    Each receive first moves the clock by the step's seconds, then returns the message, or raises
    it when it is an exception or exception class. When the script runs out, the transport sets
    ``stop`` and returns a heartbeat so the run ends cleanly; without ``stop`` it raises a forced
    disconnect.
    """

    def __init__(
        self,
        clock: ManualClock,
        steps: list[Step],
        *,
        stop: asyncio.Event | None = None,
    ) -> None:
        self.clock = clock
        self.steps = list(steps)
        self.stop = stop
        self.connected_at: datetime | None = None
        self.received = 0
        self.closed = False

    async def send(self, _message: str) -> None:
        if self.connected_at is None:
            self.connected_at = self.clock()

    async def recv(self) -> str:
        if not self.steps:
            if self.stop is not None:
                self.stop.set()
                return HEARTBEAT
            raise RuntimeError("forced disconnect")
        seconds, message = self.steps.pop(0)
        self.clock.now += timedelta(seconds=seconds)
        if not isinstance(message, str):
            raise message
        self.received += 1
        return message

    async def close(self) -> None:
        self.closed = True


def heartbeats(count: int, every: float = 1.0) -> list[Step]:
    return [(every, HEARTBEAT)] * count
