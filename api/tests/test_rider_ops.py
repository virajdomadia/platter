"""v3 3.1 test_rider_ops: the rider app's offline queue replays taps with an `Idempotency-Key`. The
same key returns the stored answer with no second transition or event; queued taps flushed in
order land once; a tap made stale by a reassign is a 409 (dropped by the app); a key reused for
another order is refused. Plus `position_source`: clients may only say `pwa`."""

import uuid

import pytest
from sqlalchemy import func, select, text

from app.core import clock
from app.models import Order, OrderEvent, OrderStatus, Rider, RiderPosition
from app.services import dispatch, orders, sim
from app.services.events import SYSTEM, Actor
from tests.conftest import place, sign_in_as

pytestmark = pytest.mark.db
S = OrderStatus


async def phone_job(db, client):  # type: ignore[no-untyped-def]
    """The demo phone signed in with a ready order of its own."""
    await sign_in_as(client, "rider")
    divya = (await db.execute(select(Rider).where(Rider.name == "Divya S"))).scalar_one()
    await db.execute(text("update restaurants set board_seen_at = :t"), {"t": clock.now()})
    await db.commit()
    mine = (
        await db.execute(
            select(Order).where(Order.rider_id == divya.id, Order.status.in_(dispatch.WAITING))
        )
    ).scalar_one_or_none()
    if mine is None:
        order = await place(db)
        await orders.transition(db, order.id, S.accepted, SYSTEM, rider=divya)
        await db.commit()
        mine = await db.get(Order, order.id)
    kitchen = Actor("restaurant", restaurant_id=mine.restaurant_id)
    for to in (S.preparing, S.ready):
        mine = await db.get(Order, mine.id, populate_existing=True)
        if mine.status != to and mine.status != S.ready:
            await orders.transition(db, mine.id, to, kitchen)
            await db.commit()
    return await db.get(Order, mine.id, populate_existing=True), divya


async def events_of(db, order_id) -> int:  # type: ignore[no-untyped-def]
    return (
        await db.execute(
            select(func.count()).select_from(OrderEvent).where(OrderEvent.order_id == order_id)
        )
    ).scalar_one()


async def tap(client, order_id, to: str, key: str):  # type: ignore[no-untyped-def]
    return await client.post(
        f"/rider/orders/{order_id}/transition", json={"to": to}, headers={"Idempotency-Key": key}
    )


async def test_queued_taps_land_once_in_order(world, client):
    db = world
    order, _ = await phone_job(db, client)
    picked, dropped = str(uuid.uuid4()), str(uuid.uuid4())
    # the phone was offline: both taps flush in order on reconnect…
    r1 = await tap(client, order.id, "picked_up", picked)
    assert r1.status_code == 200, r1.text
    r2 = await tap(client, order.id, "delivered", dropped)
    assert r2.status_code == 200, r2.text
    after = await events_of(db, order.id)
    # …and a second flush (the answer was lost on the way back) changes nothing
    again1 = await tap(client, order.id, "picked_up", picked)
    again2 = await tap(client, order.id, "delivered", dropped)
    assert (again1.status_code, again1.json()) == (200, r1.json())
    assert (again2.status_code, again2.json()) == (200, r2.json())
    assert await events_of(db, order.id) == after
    o = await db.get(Order, order.id, populate_existing=True)
    assert o.status == S.delivered
    rows = (await db.execute(text("select count(*) from rider_ops"))).scalar_one()
    assert rows == 2


async def test_a_tap_made_stale_by_a_reassign_is_a_409(world, client):
    db = world
    order, divya = await phone_job(db, client)
    other = (
        await db.execute(select(Rider).where(Rider.is_sim, Rider.status == "available").limit(1))
    ).scalar_one()
    await dispatch.reassign(db, order.id, other.id, SYSTEM)
    await db.commit()
    r = await tap(client, order.id, "picked_up", str(uuid.uuid4()))
    assert r.status_code == 409 and r.json()["error"]["code"] == "reassigned"
    assert (await db.get(Order, order.id, populate_existing=True)).status == S.ready


async def test_a_key_is_one_tap_only(world, client):
    db = world
    order, _ = await phone_job(db, client)
    key = str(uuid.uuid4())
    assert (await tap(client, order.id, "picked_up", key)).status_code == 200
    r = await tap(client, order.id, "delivered", key)
    assert r.status_code == 422 and r.json()["error"]["code"] == "idempotency_key_reused"
    bad = await tap(client, order.id, "delivered", "x")
    assert bad.status_code == 422  # too short to be a key


async def test_without_a_key_it_works_as_before(world, client):
    db = world
    order, _ = await phone_job(db, client)
    r = await client.post(f"/rider/orders/{order.id}/transition", json={"to": "picked_up"})
    assert r.status_code == 200
    assert (await db.execute(text("select count(*) from rider_ops"))).scalar_one() == 0


async def test_clients_may_only_send_pwa_positions(world, client):
    db = world
    _, divya = await phone_job(db, client)
    fix = {"lat": 12.9349, "lng": 77.62, "at": clock.now().isoformat()}
    r = await client.post("/rider/position", json={**fix, "source": "sim"})
    assert r.status_code == 422
    clock.advance(5)
    fix["at"] = clock.now().isoformat()
    r = await client.post("/rider/position", json={**fix, "source": "pwa"})
    assert r.status_code == 204, r.text
    pos = await db.get(RiderPosition, divya.id, populate_existing=True)
    assert pos.source == "pwa"
    # the server writes sims as `sim`, and the admin map tells the kinds apart
    sim_rider = (await db.execute(select(Rider).where(Rider.is_sim).limit(1))).scalar_one()
    await sim.upsert_position(db, sim_rider.id, (12.93, 77.62), 0, 1.0)
    await db.commit()
    assert (await db.get(RiderPosition, sim_rider.id, populate_existing=True)).source == "sim"
    await sign_in_as(client, "admin")
    riders = {r["name"]: r for r in (await client.get("/admin/riders")).json()}
    assert riders["Divya S"]["source"] == "pwa"
    assert riders[sim_rider.name]["source"] == "sim"


async def test_two_copies_of_a_tap_at_once_land_once(world, client):
    import asyncio

    db = world
    order, _ = await phone_job(db, client)
    before = await events_of(db, order.id)
    key = str(uuid.uuid4())
    a, b = await asyncio.gather(
        tap(client, order.id, "picked_up", key), tap(client, order.id, "picked_up", key)
    )
    assert (a.status_code, b.status_code) == (200, 200) and a.json() == b.json()
    kinds = (
        (
            await db.execute(
                text("select kind from order_events where order_id = :o and seq > 0 order by seq"),
                {"o": order.id},
            )
        )
        .scalars()
        .all()
    )
    assert kinds.count("picked_up") == 1 and await events_of(db, order.id) > before
