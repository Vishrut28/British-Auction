"""Live updates: tell connected browsers the moment an auction changes.

A message only says *which* RFQ changed and why. The browser then refetches it
over the normal REST API, so there is one source of truth for what a page shows
and a missed message can never leave a page with wrong data, only stale data
until the next message or the slow fallback poll.

Writers (API requests and the Celery worker) call `publish()` after their
transaction commits. With `LIVE_UPDATES=redis` (the default) the message goes to
a Redis pub/sub channel, and every API instance relays it to its own WebSocket
clients, so updates fan out across processes and replicas. `memory` delivers
inside one process only (tests, single-process dev); `off` disables it.

Publishing never fails a request: if Redis is down the bid still commits and
browsers fall back to polling.
"""

import asyncio
import contextlib
import json
import logging
import threading
from collections.abc import Iterable
from typing import Literal

import redis
import redis.asyncio as aioredis

from app.config import settings

log = logging.getLogger(__name__)

CHANNEL = "rfq-updates"
ALL = "*"  # subscription key for "any RFQ" (the list page)

Reason = Literal["created", "bid", "status"]


class Hub:
    """Fans messages out to the WebSocket connections of this process.

    Each subscriber is a queue bound to the event loop that created it, and
    messages are handed over with `call_soon_threadsafe`, so `dispatch` is safe
    to call from any thread (sync request handlers run in a thread pool).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subs: dict[object, set[tuple[asyncio.AbstractEventLoop, asyncio.Queue]]] = {}

    def subscribe(self, key: object) -> asyncio.Queue:
        # One slot is enough: messages are invalidations, so a pending one
        # already means "refetch"; later ones until it is read add nothing.
        queue: asyncio.Queue = asyncio.Queue(maxsize=1)
        with self._lock:
            self._subs.setdefault(key, set()).add((asyncio.get_running_loop(), queue))
        return queue

    def unsubscribe(self, key: object, queue: asyncio.Queue) -> None:
        with self._lock:
            subs = self._subs.get(key, set())
            subs.difference_update({s for s in subs if s[1] is queue})
            if not subs:
                self._subs.pop(key, None)

    def subscriber_count(self) -> int:
        with self._lock:
            return sum(len(s) for s in self._subs.values())

    def dispatch(self, message: dict) -> None:
        with self._lock:
            targets = [*self._subs.get(message["rfq_id"], ()), *self._subs.get(ALL, ())]
        for loop, queue in targets:
            with contextlib.suppress(RuntimeError):  # loop already closed
                loop.call_soon_threadsafe(_offer, queue, message)


def _offer(queue: asyncio.Queue, message: dict) -> None:
    with contextlib.suppress(asyncio.QueueFull):
        queue.put_nowait(message)


hub = Hub()

_redis: redis.Redis | None = None


def _redis_client() -> redis.Redis:
    global _redis
    if _redis is None:
        _redis = redis.Redis.from_url(
            settings.redis_url, socket_connect_timeout=0.5, socket_timeout=0.5
        )
    return _redis


def publish(rfq_ids: Iterable[int], reason: Reason) -> None:
    """Announce that these RFQs changed. Call after the commit, never before."""
    if settings.live_updates == "off":
        return
    for rfq_id in dict.fromkeys(rfq_ids):  # de-duplicated, order kept
        message = {"type": "rfq_changed", "rfq_id": rfq_id, "reason": reason}
        if settings.live_updates == "memory":
            hub.dispatch(message)
            continue
        try:
            _redis_client().publish(CHANNEL, json.dumps(message))
        except redis.RedisError as exc:
            log.warning("live update for RFQ %s not published: %s", rfq_id, exc)


async def relay_from_redis(stop: asyncio.Event) -> None:
    """Run inside each API process: Redis channel -> this process's hub.

    Reconnects with backoff, so a Redis restart only pauses live updates.
    """
    delay = 0.5
    while not stop.is_set():
        client = aioredis.Redis.from_url(settings.redis_url)
        try:
            async with client.pubsub() as pubsub:
                await pubsub.subscribe(CHANNEL)
                delay = 0.5
                while not stop.is_set():
                    msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                    if msg is None:
                        continue
                    try:
                        hub.dispatch(json.loads(msg["data"]))
                    except (ValueError, KeyError, TypeError):
                        log.warning("ignoring malformed live update: %r", msg["data"])
        except (redis.RedisError, OSError) as exc:
            log.warning("live updates: Redis unavailable (%s), retrying in %.1fs", exc, delay)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), delay)
            delay = min(delay * 2, 10.0)
        finally:
            await client.aclose()
