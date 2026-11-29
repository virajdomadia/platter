"""LISTEN / NOTIFY wake-ups for the stream loops (v3 A3).

`notify_platter()` (0009) sends `e:{order_id}` for every new event and `p:{rider_id}` for every
rider fix on channel `platter`. One connection per process listens on the direct (unpooled) URL,
`DATABASE_DIRECT_URL` — PgBouncer's transaction mode can't hold a LISTEN — opened when the first
stream subscribes and closed when the last one leaves, so an idle instance never keeps the
database awake. A notification only wakes a loop: it still reads `order_events where seq >
$cursor` (the durable log), so a lost one costs at most the 5-s safety poll. No direct URL, a
failed connect or a dropped connection (closed, or silent: a `select 1` every 30 s) → the loops
poll every second, with one log line. Each instance holds one direct connection while any of its
streams is open, outside PgBouncer: shortcut: no cap of our own, Neon's direct limit (~100 on
the free tier) bounds concurrent instances, and a refused connect just polls; add a cap if
instances ever approach it.
"""

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Any

from fastapi import FastAPI
from sqlalchemy import make_url
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from sqlalchemy.pool import NullPool

from app.core.db import make_engine

log = logging.getLogger(__name__)

CHANNEL = "platter"
RETRY_S = 60
PING_S = 30
FALLBACK = "streams poll every second"


def direct_ok(url: str) -> bool:
    return "-pooler" not in (make_url(url).host or "")


class Waiter:
    """One stream's wake-up: set by a notification it `wants`, cleared by each wait."""

    def __init__(self, wants: Callable[[str], bool]) -> None:
        self.wants = wants
        self._event = asyncio.Event()

    def notify(self, payload: str) -> None:
        if self.wants(payload):
            self._event.set()

    def wake(self) -> None:
        self._event.set()

    async def wait(self, seconds: float) -> bool:
        """True if woken by a notification, False when the timeout ran out."""
        try:
            await asyncio.wait_for(self._event.wait(), max(0.0, seconds))
            return True
        except TimeoutError:
            return False
        finally:
            self._event.clear()


class Listener:
    def __init__(self, url: str) -> None:
        self.url = url
        self.live = False
        self._engine: AsyncEngine | None = None
        self._conn: AsyncConnection | None = None
        self._raw: Any = None  # the asyncpg connection now listening
        self._waiters: set[Waiter] = set()
        self._lock = asyncio.Lock()
        self._failed_at: float | None = None
        self._pinged = 0.0

    async def subscribe(self, wants: Callable[[str], bool]) -> Waiter | None:
        """A waiter, or None when LISTEN is unavailable (the stream polls)."""
        async with self._lock:
            if not self.live and not await self._connect():
                return None
            w = Waiter(wants)
            self._waiters.add(w)
            return w

    async def unsubscribe(self, w: Waiter) -> None:
        # Discarded at once, so a cancelled stream (client gone) never leaves a waiter behind
        # holding the connection open; the close itself is shielded from that cancellation.
        self._waiters.discard(w)
        if not self._waiters:
            await asyncio.shield(self._close_if_idle())

    async def _close_if_idle(self) -> None:
        async with self._lock:
            if not self._waiters:
                await self._close()

    async def _connect(self) -> bool:
        if self._failed_at is not None and time.monotonic() - self._failed_at < RETRY_S:
            return False
        await self._close()  # a connection that dropped earlier
        try:
            self._engine = self._engine or make_engine(self.url, poolclass=NullPool)
            self._conn = await self._engine.connect()
            raw: Any = (await self._conn.get_raw_connection()).driver_connection
            await raw.add_listener(CHANNEL, self._on)
            raw.add_termination_listener(self._lost)
            self._raw = raw
        except Exception as exc:  # noqa: BLE001 - any failure means "poll instead"
            log.warning("LISTEN unavailable (%s): %s", type(exc).__name__, FALLBACK)
            self._failed_at = time.monotonic()
            await self._close()
            return False
        self.live, self._failed_at = True, None
        return True

    async def ping(self) -> None:
        """A half-open connection (a NAT or proxy dropped it silently) never says so: probe it
        every 30 s; a failure counts as a loss, so the loops drop to polling."""
        raw = self._raw
        if raw is None or time.monotonic() - self._pinged < PING_S:
            return
        self._pinged = time.monotonic()
        try:
            await asyncio.wait_for(raw.fetchval("select 1"), 5)
        except Exception:  # noqa: BLE001 - any failure means the connection is gone
            self._lost(raw)

    def _on(self, _conn: object, _pid: int, _channel: str, payload: str) -> None:
        for w in list(self._waiters):
            w.notify(payload)

    def _lost(self, conn: object) -> None:
        if conn is not self._raw:
            return  # our own close, or a connection we already replaced
        self._raw = None
        if self.live:
            log.warning("LISTEN connection lost: %s", FALLBACK)
        self.live, self._failed_at = False, time.monotonic()
        for w in list(self._waiters):
            w.wake()  # each loop re-checks `live` and drops to polling

    async def _close(self) -> None:
        self.live, self._raw = False, None  # a deliberate close is not a loss
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                await conn.close()
            except Exception:  # noqa: BLE001 - already gone
                log.debug("LISTEN connection was already closed")


def for_app(app: FastAPI) -> Listener | None:
    """The app's listener, made on first use; None (and one log line) without a usable URL."""
    if hasattr(app.state, "listener"):
        return app.state.listener
    secret = app.state.settings.database_direct_url
    url = secret.get_secret_value().strip() if secret else ""
    listener = None
    if not url:
        log.warning("DATABASE_DIRECT_URL is not set: %s", FALLBACK)
    elif not direct_ok(url):
        log.warning(
            "DATABASE_DIRECT_URL is the pooled URL (LISTEN needs the direct one): %s", FALLBACK
        )
    else:
        listener = Listener(url)
    app.state.listener = listener
    return listener
