"""Independent review 2026-11-30 (v4) regressions: H1 host identity, M1 limits, M2 stream cost,
L1 expired carts, L2 member privacy, L3 stop sharing after checkout, L4 no lock across OSRM."""

import asyncio
import uuid

import pytest
from sqlalchemy import event, text

from app.core import clock, notify
from app.models import Order
from app.models import OrderStatus as S
from app.services import groups, orders, routing, views
from app.services.events import Actor
from tests.conftest import TEST_DATABASE_URL, item_ids, make_client, restaurant, take_offer
from tests.test_group import add, checkout, friend, start

pytestmark = pytest.mark.db


async def _never() -> bool:
    return False


# --- H1: the host is the browser that started the group, not the shared demo account --------------


async def test_two_demo_sessions_never_act_as_each_others_host(world, client, app):
    view = await start(world, client)  # visitor 1, signed in as the shared demo customer
    code = view["code"]
    rahul = await friend(app, code, "Rahul")
    dish = (await item_ids(world, await restaurant(world, "dosa-camp"), 2))[1]
    line = next(i for i in (await add(rahul, code, dish)).json()["items"] if i["mine"])

    other = await make_client(app)  # visitor 2: own browser, the same demo account
    assert (await other.post("/auth/demo", json={"as": "customer"})).status_code == 200
    seen = (await other.get(f"/groups/{code}")).json()
    assert seen["is_host"] is False and seen["me"] is None
    assert (await other.delete(f"/groups/{code}/items/{line['id']}")).status_code == 403
    assert (await other.post(f"/groups/{code}/quote")).status_code == 403
    assert (await checkout(other, code)).status_code == 403
    assert (await other.delete(f"/groups/{code}")).status_code == 403
    # visitor 2's own group is theirs alone, and visitor 1 is still the host of the first
    r = await restaurant(world, "dosa-camp")
    mine = await other.post(
        "/groups",
        json={
            "restaurant_id": str(r.id),
            "address_line": "2nd Main",
            "lat": 12.9352,
            "lng": 77.6195,
            "items": [{"id": str(dish), "qty": 1}],
        },
    )
    assert mine.status_code == 201 and mine.json()["is_host"] is True
    assert (await client.get(f"/groups/{mine.json()['code']}")).json()["is_host"] is False
    assert (await client.get(f"/groups/{code}")).json()["is_host"] is True
    assert (await checkout(client, code)).status_code == 201
    for c in (rahul, other):
        await c.aclose()


async def test_demo_group_starts_are_limited_per_visitor_not_globally(world, client, app):
    await start(world, client)
    client.headers["x-real-ip"] = "10.0.0.1"
    for _ in range(10):
        assert (await client.post("/groups", json=await _body(world))).status_code == 201
    assert (await client.post("/groups", json=await _body(world))).status_code == 429
    other = await make_client(app)
    other.headers["x-real-ip"] = "10.0.0.2"
    assert (await other.post("/auth/demo", json={"as": "customer"})).status_code == 200
    assert (await other.post("/groups", json=await _body(world))).status_code == 201
    await other.aclose()


async def _body(db) -> dict:  # type: ignore[no-untyped-def]
    r = await restaurant(db, "dosa-camp")
    first = (await item_ids(db, r, 1))[0]
    return {
        "restaurant_id": str(r.id),
        "address_line": "1st Cross",
        "lat": 12.9352,
        "lng": 77.6195,
        "items": [{"id": str(first), "qty": 1}],
    }


# --- M1: one office Wi-Fi is many people, not one guesser -----------------------------------------


async def test_twelve_people_on_one_ip_can_all_order_in_one_minute(world, client, app):
    view = await start(world, client)
    code = view["code"]
    dish = (await item_ids(world, await restaurant(world, "dosa-camp"), 2))[1]
    for n in range(12):  # 12 × (look + join + 9 taps) = 132 calls from one address
        phone = await make_client(app)
        assert (await phone.get(f"/groups/{code}")).status_code == 200
        await phone.post(f"/groups/{code}/join", json={"name": f"Friend {n}"})
        for _ in range(9):
            res = await add(phone, code, dish)
            assert res.status_code == 200, (n, res.text)
        await phone.aclose()
    # one browser hammering the same cart is still capped
    hammer = await friend(app, code, "Hammer")
    codes = {(await add(hammer, code, dish, 1 - 2 * (i % 2))).status_code for i in range(130)}
    assert 429 in codes
    await hammer.aclose()


# --- M2: an idle cart costs (almost) nothing ------------------------------------------------------


async def test_an_idle_cart_stream_reads_one_small_query_a_tick(world, client, engine, factory):
    view = await start(world, client)
    g = await groups.by_code(world, view["code"])
    count = {"n": 0, "ticks": 0}

    def on_exec(*_a, **_k):  # type: ignore[no-untyped-def]
        count["n"] += 1

    class Stop(Exception):
        pass

    async def sleep(_s: float) -> None:
        count["ticks"] += 1
        if count["ticks"] == 1:
            count["start"] = count["n"]
        if count["ticks"] > 10:
            raise Stop

    event.listen(engine.sync_engine, "before_cursor_execute", on_exec)
    try:
        gen = groups.stream(factory, g.id, None, None, is_disconnected=_never, sleep=sleep)
        async for _ in gen:
            pass
    except Stop:
        pass
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", on_exec)
    assert (count["n"] - count["start"]) / 10 <= 1  # was 6 (a full view rebuild every second)


async def test_a_cart_write_wakes_listening_streams(world, client, app):
    view = await start(world, client)
    g = await groups.by_code(world, view["code"])
    listener = notify.Listener(TEST_DATABASE_URL or "")
    waiter = await listener.subscribe(lambda p: p == f"g:{g.id}")
    assert waiter is not None
    try:
        dish = view["items"][0]["menu_item_id"]
        assert (await add(client, view["code"], dish)).status_code == 200
        assert await waiter.wait(5) is True
    finally:
        await listener.unsubscribe(waiter)


# --- L1: an expired cart is closed to menu events -------------------------------------------------


async def test_menu_changes_skip_long_expired_carts(world, client):
    view = await start(world, client)
    clock.advance(3 * 3600 + 60)
    r = await restaurant(world, "dosa-camp")
    await groups.menu_changed(world, r.id, "menu_changed")
    await world.commit()
    n = await world.scalar(
        text(
            "select count(*) from group_events e join groups g on g.id = e.group_id"
            " where g.code = :c and e.kind = 'menu_changed'"
        ),
        {"c": view["code"]},
    )
    assert n == 0


# --- L2: members never get the host's door --------------------------------------------------------


async def test_members_never_get_the_exact_door_and_lose_the_map_at_delivery(world, client, app):
    db = world
    view = await start(db, client)
    code = view["code"]
    b = await friend(app, code)
    oid = uuid.UUID((await checkout(client, code)).json()["order"]["id"])
    kitchen = Actor("restaurant", restaurant_id=(await db.get(Order, oid)).restaurant_id)
    await orders.transition(db, oid, S.accepted, kitchen)
    await db.commit()
    order = await take_offer(db, oid)
    for to in (S.preparing, S.ready):
        await orders.transition(db, oid, to, kitchen)
    await db.commit()
    order = await db.get(Order, oid, populate_existing=True)
    if order.status == S.ready:
        await orders.transition(db, oid, S.picked_up, Actor("rider", rider_id=order.rider_id))
        await db.commit()
    door = (12.9352, 77.6195)
    seen = (await b.get(f"/groups/{code}")).json()["order"]
    assert seen["status"] == "picked_up"
    assert seen["drop"] == {"lat": round(door[0], 3), "lng": round(door[1], 3)}
    near = views.DOOR_FUZZ_M
    for leg in seen["legs"]:
        assert all(routing.haversine(p, door) > near for p in routing.decode(leg["polyline"]))
    assert all(routing.haversine((p[0], p[1]), door) > near for p in seen["trail"])
    pos = seen["rider_position"]
    assert pos is None or routing.haversine((pos["lat"], pos["lng"]), door) > near
    host = (await client.get(f"/orders/{oid}")).json()
    assert host["drop"]["lat"] == door[0]  # the host still has the exact pin
    await orders.transition(db, oid, S.delivered, Actor("rider", rider_id=order.rider_id))
    await db.commit()
    done = (await b.get(f"/groups/{code}")).json()["order"]
    assert done["status"] == "delivered"
    assert done["legs"] == [] and done["trail"] == [] and done["rider_position"] is None
    await b.aclose()


# --- L3: stop sharing is for an open cart ---------------------------------------------------------


async def test_stop_sharing_after_checkout_is_refused_and_tracking_lives(world, client, app):
    view = await start(world, client)
    code = view["code"]
    b = await friend(app, code)
    assert (await checkout(client, code)).status_code == 201
    refused = await client.delete(f"/groups/{code}")
    assert refused.status_code == 409
    assert (await b.get(f"/groups/{code}")).status_code == 200
    await b.aclose()


# --- L4: no group row lock across OSRM ------------------------------------------------------------


async def test_quote_takes_no_lock_and_checkout_prices_outside_it(
    world, client, factory, monkeypatch
):
    view = await start(world, client)
    code = view["code"]
    g = await groups.by_code(world, code)
    async with factory() as holder:  # another write holds the row
        await holder.execute(text("select id from groups where id = :g for update"), {"g": g.id})
        res = await asyncio.wait_for(client.post(f"/groups/{code}/quote"), 5)
        assert res.status_code == 200
        await holder.rollback()

    locked_during_route = []

    async def osrm(points):  # type: ignore[no-untyped-def]
        async with factory() as probe:
            try:
                await probe.execute(
                    text("select id from groups where id = :g for update nowait"), {"g": g.id}
                )
                locked_during_route.append(False)
            except Exception:  # noqa: BLE001 - lock_not_available
                locked_during_route.append(True)
            await probe.rollback()
        return None

    monkeypatch.setattr(routing, "fetch_osrm", osrm)
    assert (await checkout(client, code)).status_code == 201
    assert locked_during_route and not any(locked_during_route)
