"""v3 A3 test_notify: LISTEN / NOTIFY only wakes the stream loop, which still reads the durable log.
A real rider's fix reaches the customer's stream well inside the 5-s safety poll; a notification
that never arrives loses no event (the safety poll reads it); no direct URL, or one that can't
connect, falls back to polling with one log line."""

import asyncio
import json
import logging
import time

import pytest
from sqlalchemy import select, text

from app.core import clock, notify
from app.models import OrderStatus, Rider
from app.services import events, orders, sim
from app.services import stream as st
from app.services.events import SYSTEM, Actor
from tests.conftest import TEST_DATABASE_URL, place

pytestmark = pytest.mark.db
S = OrderStatus


async def never() -> bool:
    return False


async def real_rider_order(db):  # type: ignore[no-untyped-def]
    """An order assigned to the demo phone (a real rider) that is sharing its location."""
    divya = (await db.execute(select(Rider).where(Rider.name == "Divya S"))).scalar_one()
    await sim.upsert_position(db, divya.id, (12.9346, 77.6183), 0, 1.0)
    await db.execute(text("update restaurants set board_seen_at = :t"), {"t": clock.now()})
    await db.commit()
    order = await place(db)
    kitchen = Actor("restaurant", restaurant_id=order.restaurant_id)
    await orders.transition(db, order.id, S.accepted, kitchen, rider=divya)
    await db.commit()
    return order, divya


async def first_frame(gen, event: str, within: float) -> tuple[dict, float]:  # type: ignore[no-untyped-def]
    started = time.perf_counter()

    async def scan() -> dict:
        async for raw in gen:
            for line in raw.splitlines():
                if line == f"event: {event}":
                    data = next(x for x in raw.splitlines() if x.startswith("data: "))
                    return json.loads(data[6:])
        raise AssertionError("stream ended")

    found = await asyncio.wait_for(scan(), within)
    return found, time.perf_counter() - started


async def primed(factory, order, listener):  # type: ignore[no-untyped-def]
    gen = st.stream(
        factory, st.Scope("order", order.id), None, is_disconnected=never, listener=listener
    )
    await first_frame(gen, "snapshot", 5)
    return gen


async def test_a_fix_wakes_the_customer_stream_at_once(world, factory):
    db = world
    order, divya = await real_rider_order(db)
    listener = notify.Listener(TEST_DATABASE_URL)
    gen = await primed(factory, order, listener)
    try:
        await asyncio.sleep(0.3)  # the loop is now waiting on the notification (5-s poll)
        clock.advance(1)
        sent = time.perf_counter()
        await sim.upsert_position(db, divya.id, (12.9350, 77.6190), 45, 4.0, order_id=order.id)
        await db.commit()
        fix, _ = await first_frame(gen, "rider", st.SAFETY_POLL_S)
        assert fix["lat"] == pytest.approx(12.9350)
        # Woken, not polled: before the 5-s safety tick (a margin for a loaded CI box; the
        # measured p50 is 18 ms, scripts/measure_latency.py).
        assert time.perf_counter() - sent < st.SAFETY_POLL_S - 1
    finally:
        await gen.aclose()
    assert not listener.live  # the last stream left: the connection is closed
    again = await listener.subscribe(lambda p: True)  # and the next stream listens at once
    assert again is not None and listener.live
    await listener.unsubscribe(again)


async def test_a_lost_notification_loses_no_event(world, factory, monkeypatch):
    db = world
    order, _ = await real_rider_order(db)
    monkeypatch.setattr(st, "SAFETY_POLL_S", 0.5)
    listener = notify.Listener(TEST_DATABASE_URL)
    gen = await primed(factory, order, listener)
    try:
        monkeypatch.setattr(notify.Waiter, "notify", lambda *a: None)  # every notification lost
        await events.append(db, order.id, "preparing", SYSTEM, {"status": "preparing"})
        await db.commit()
        found, _ = await first_frame(gen, "status", 3)  # the safety poll still reads the log
        assert found["status"] == "preparing"
    finally:
        await gen.aclose()


async def test_no_direct_url_polls_with_one_log_line(app, caplog):
    caplog.set_level(logging.WARNING, logger="app.core.notify")
    assert notify.for_app(app) is None
    assert notify.for_app(app) is None
    assert [r.getMessage() for r in caplog.records if "poll" in r.getMessage()] == [
        "DATABASE_DIRECT_URL is not set: streams poll every second"
    ]


async def test_a_direct_url_that_fails_falls_back_to_polling(world, factory, caplog):
    caplog.set_level(logging.WARNING, logger="app.core.notify")
    db = world
    order = await place(db)
    listener = notify.Listener("postgresql+asyncpg://nobody@127.0.0.1:1/none")
    assert await listener.subscribe(lambda p: True) is None
    assert await listener.subscribe(lambda p: True) is None  # no retry storm: one line
    assert len([r for r in caplog.records if "poll" in r.getMessage()]) == 1

    ticks = 0

    async def sleep(_: float) -> None:
        nonlocal ticks
        ticks += 1
        clock.advance(1)

    out = []
    async for raw in st.stream(
        factory,
        st.Scope("order", order.id),
        None,
        is_disconnected=never,
        sleep=sleep,
        listener=listener,
    ):
        out.append(raw)
        if ticks >= 3:
            break
    assert ticks >= 3  # polled on the 1-s tick as before
    assert any("event: snapshot" in f for f in out)


async def test_the_pooler_is_never_used_for_listen(caplog):
    caplog.set_level(logging.WARNING, logger="app.core.notify")
    url = "postgresql://u:p@ep-x-pooler.ap-southeast-1.aws.neon.tech/neondb?sslmode=require"
    assert not notify.direct_ok(url)
    assert notify.direct_ok(url.replace("-pooler", ""))
