"""v4 test_group: Order together, one link and many phones (03 R4-1, R4-2).

U1: a 128-bit link; joining with a name sets the `pl_grp` cookie; lines are added under the
member's name and reach the other phone's stream; a member can't remove someone else's line; only
the host is told it can check out; unknown codes are 404 and the per-IP limiter trips.
"""

import asyncio
import datetime as dt
import json
import secrets
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text

from app.core import clock
from app.services import groups
from tests.conftest import KORAMANGALA_5TH, item_ids, login, make_client, restaurant

pytestmark = pytest.mark.db
HOST = "ananya@platter.demo"


async def start(db, client: AsyncClient, slug: str = "dosa-camp", qty: int = 1) -> dict:  # type: ignore[no-untyped-def]
    """The host (signed in) starts a group from a one-dish cart."""
    await login(client, db, HOST)
    r = await restaurant(db, slug)
    first = (await item_ids(db, r, 1))[0]
    res = await client.post(
        "/groups",
        json={
            "restaurant_id": str(r.id),
            "address_line": "1st Cross, Koramangala 5th Block",
            "lat": KORAMANGALA_5TH[0],
            "lng": KORAMANGALA_5TH[1],
            "items": [{"id": str(first), "qty": qty}],
        },
    )
    assert res.status_code == 201, res.text
    return res.json()


async def friend(app, code: str, name: str = "Rahul") -> AsyncClient:  # type: ignore[no-untyped-def]
    c = await make_client(app)
    res = await c.post(f"/groups/{code}/join", json={"name": name})
    assert res.status_code == 200, res.text
    return c


async def add(c: AsyncClient, code: str, item_id, delta: int = 1):  # type: ignore[no-untyped-def]
    return await c.post(
        f"/groups/{code}/items", json={"menu_item_id": str(item_id), "qty_delta": delta}
    )


async def _take(gen, n: int):  # type: ignore[no-untyped-def]
    for _ in range(n):
        yield await anext(gen)


async def test_the_link_is_128_bits_and_the_host_is_in_it(world, client):
    view = await start(world, client)
    assert len(view["code"]) == 22  # token_urlsafe(16): 16 random bytes
    assert view["status"] == "open" and view["is_host"] is True
    assert view["me"]["name"] == "Ananya"
    assert [(i["member_name"], i["qty"], i["mine"]) for i in view["items"]] == [("Ananya", 1, True)]
    assert view["restaurant"]["slug"] == "dosa-camp"


async def test_a_friend_joins_once_and_adds_under_their_name(world, client, app):
    db = world
    view = await start(db, client)
    code = view["code"]
    b = await friend(app, code)
    seen = (await b.get(f"/groups/{code}")).json()
    assert seen["is_host"] is False and seen["me"]["name"] == "Rahul"
    assert "pl_grp" in b.cookies
    dish = (await item_ids(db, await restaurant(db, "dosa-camp"), 2))[1]
    res = await add(b, code, dish, 2)
    assert res.status_code == 200, res.text
    host_view = (await client.get(f"/groups/{code}")).json()
    lines = sorted((i["member_name"], i["qty"], i["mine"]) for i in host_view["items"])
    assert lines == [("Ananya", 1, True), ("Rahul", 2, False)]
    assert host_view["members"] == ["Ananya", "Rahul"]
    # joining again (a reload) keeps the same member, and a taken name is refused
    again = await b.post(f"/groups/{code}/join", json={"name": "Rahul"})
    assert again.status_code == 200 and again.json()["me"]["id"] == seen["me"]["id"]
    c = await make_client(app)
    taken = await c.post(f"/groups/{code}/join", json={"name": "  ananya "})
    assert taken.status_code == 409 and taken.json()["error"]["code"] == "name_taken"
    # a stranger who hasn't joined can look, not add
    looker = await c.get(f"/groups/{code}")
    assert looker.status_code == 200 and looker.json()["me"] is None
    assert (await add(c, code, dish)).status_code == 403
    for x in (b, c):
        await x.aclose()


async def test_an_item_added_on_phone_b_reaches_phone_a_within_2s(world, client, app, factory):
    db = world
    view = await start(db, client)
    code = view["code"]
    b = await friend(app, code, "Priya")
    g = await groups.by_code(db, code)
    dish = (await item_ids(db, await restaurant(db, "dosa-camp"), 3))[2]
    late = await make_client(app)  # opens the stream before joining, joins while it runs

    async def never() -> bool:
        return False

    slept = {"s": 0.0}

    async def sleep(seconds: float) -> None:
        slept["s"] += seconds

    gen = groups.stream(
        factory, g.id, b.cookies.get("pl_grp"), None, is_disconnected=never, sleep=sleep
    )
    frames = []
    async for raw in gen:
        if raw.startswith("retry"):
            continue
        frames.append(raw)
        if len(frames) == 1:  # the snapshot is on screen; now phone B adds a dish
            assert (await add(b, code, dish)).status_code == 200
            mark = slept["s"]
        elif "Priya" in raw:
            break
    await gen.aclose()
    data = json.loads(frames[-1].split("data: ", 1)[1])
    assert frames[-1].startswith("id: g") and "event: group" in frames[-1]
    assert ("Priya", 1, True) in [(i["member_name"], i["qty"], i["mine"]) for i in data["items"]]
    assert slept["s"] - mark <= 2  # at most two 1-s ticks after the add
    # the phone that joined after opening its stream is told it is in, without reconnecting
    assert (await late.get(f"/groups/{code}")).status_code == 200  # the first look sets the token
    late_gen = groups.stream(
        factory, g.id, late.cookies.get("pl_grp"), None, is_disconnected=never, sleep=sleep
    )
    assert '"me":null' in [raw async for raw in _take(late_gen, 2)][-1]
    assert (await late.post(f"/groups/{code}/join", json={"name": "Kabir"})).status_code == 200
    async for raw in late_gen:
        if "event: group" in raw and '"name":"Kabir"' in raw:
            break
    await late_gen.aclose()
    for c in (b, late):
        await c.aclose()


async def test_b_cannot_remove_a_line_of_a_but_the_host_can_remove_anything(world, client, app):
    db = world
    view = await start(db, client)
    code = view["code"]
    host_line = view["items"][0]["id"]
    b = await friend(app, code)
    dish = (await item_ids(db, await restaurant(db, "dosa-camp"), 2))[1]
    b_line = next(i["id"] for i in (await add(b, code, dish)).json()["items"] if i["mine"])
    refused = await b.delete(f"/groups/{code}/items/{host_line}")
    assert refused.status_code == 403
    assert (await b.delete(f"/groups/{code}/items/{b_line}")).status_code == 200
    b_line = next(i["id"] for i in (await add(b, code, dish)).json()["items"] if i["mine"])
    gone = await client.delete(f"/groups/{code}/items/{b_line}")
    assert gone.status_code == 200
    assert [i["member_name"] for i in gone.json()["items"]] == ["Ananya"]
    await b.aclose()


async def test_only_the_host_is_offered_checkout(world, client, app):
    view = await start(world, client)
    b = await friend(app, view["code"])
    assert view["is_host"] is True
    assert (await b.get(f"/groups/{view['code']}")).json()["is_host"] is False
    await b.aclose()


async def test_a_thousand_random_codes_are_404_and_the_limiter_trips(world, client):
    await start(world, client)
    seen = {404: 0, 429: 0}
    for _ in range(1000):
        res = await client.get(f"/groups/{secrets.token_urlsafe(16)}")
        seen[res.status_code] += 1  # anything else (a 200) would be a KeyError
    assert seen[404] == groups.LOOKUPS_PER_MIN
    assert seen[429] == 1000 - groups.LOOKUPS_PER_MIN
    # a minute later the same visitor can look again
    clock.advance(61)
    assert (await client.get("/groups/not-a-real-code")).status_code == 404


async def test_a_group_needs_an_open_kitchen_in_range(world, client, app):
    db = world
    await login(client, db, HOST)
    r = await restaurant(db, "dosa-camp")
    far = await client.post(
        "/groups",
        json={"restaurant_id": str(r.id), "address_line": "Whitefield", "lat": 12.97, "lng": 77.75},
    )
    assert far.status_code == 422 and far.json()["error"]["code"] == "out_of_range"
    clock.set_fake(dt.datetime(2026, 11, 25, 22, 0, tzinfo=dt.UTC))  # 03:30 in Bengaluru
    shut = await client.post(
        "/groups",
        json={
            "restaurant_id": str(r.id),
            "address_line": "5th Block",
            "lat": 12.9352,
            "lng": 77.6195,
        },
    )
    assert shut.status_code == 422 and shut.json()["error"]["code"] == "restaurant_closed"
    anon = await make_client(app)
    assert (await anon.post("/groups", json={})).status_code in (401, 422)
    await anon.aclose()


# --- U2: many phones at once, availability, expiry ----------------------------------------------


async def test_two_phones_adding_the_same_dish_10x_at_once_get_20(world, client, app):
    import asyncio

    from sqlalchemy import text

    db = world
    view = await start(db, client)
    code = view["code"]
    b = await friend(app, code)
    c = await friend(app, code, "Meera")
    dish = (await item_ids(db, await restaurant(db, "dosa-camp"), 2))[1]
    results = await asyncio.gather(*[add(p, code, dish) for _ in range(10) for p in (b, c)])
    assert [r.status_code for r in results] == [200] * 20
    total = (
        await db.execute(
            text("select sum(qty) from group_items where menu_item_id = :i"), {"i": dish}
        )
    ).scalar_one()
    assert total == 20
    events = (
        await db.execute(
            text(
                "select count(*) from group_events where kind in ('item_added', 'item_qty')"
                " and payload->>'member_id' is not null"
            )
        )
    ).scalar_one()
    assert events == 20
    # both phones read the same cart
    seen_b = (await b.get(f"/groups/{code}")).json()["items"]
    seen_c = (await c.get(f"/groups/{code}")).json()["items"]
    strip = lambda items: [(i["id"], i["member_name"], i["qty"]) for i in items]  # noqa: E731
    assert strip(seen_b) == strip(seen_c)
    assert sorted(i["qty"] for i in seen_b if i["menu_item_id"] == str(dish)) == [10, 10]
    for x in (b, c):
        await x.aclose()


async def test_a_dish_switched_off_is_struck_for_everyone_and_cant_be_added(world, client, app):
    from sqlalchemy import text

    db = world
    view = await start(db, client)
    code = view["code"]
    b = await friend(app, code)
    dish = view["items"][0]["menu_item_id"]
    owner = "owner.dosa-camp@platter.demo"
    await db.execute(text("update users set is_demo = false where email = :e"), {"e": owner})
    await db.commit()
    kitchen = await make_client(app)
    await login(kitchen, db, owner)
    off = await kitchen.patch(f"/restaurant/items/{dish}", json={"is_available": False})
    assert off.status_code == 200, off.text
    for phone in (client, b):
        line = (await phone.get(f"/groups/{code}")).json()["items"][0]
        assert line["available"] is False
    refused = await add(b, code, dish)
    assert refused.status_code == 422 and refused.json()["error"]["code"] == "item_unavailable"
    kinds = (await db.execute(text("select kind from group_events order by seq"))).scalars().all()
    assert "item_unavailable" in kinds
    shut = await kitchen.patch("/restaurant", json={"is_open": False})
    assert shut.status_code == 200
    assert (await b.get(f"/groups/{code}")).json()["restaurant"]["open"] is False
    kinds = (await db.execute(text("select kind from group_events order by seq"))).scalars().all()
    assert kinds[-1] == "restaurant_closed"
    for x in (b, kitchen):
        await x.aclose()


async def test_61_minutes_idle_expires_the_cart(world, client, app):
    db = world
    view = await start(db, client)
    code = view["code"]
    b = await friend(app, code)
    dish = view["items"][0]["menu_item_id"]
    clock.advance(59 * 60)
    assert (await add(b, code, dish)).status_code == 200  # a change resets the idle hour
    clock.advance(61 * 60)
    late = await add(b, code, dish)
    assert late.status_code == 410 and late.json()["error"]["code"] == "expired"
    for phone in (client, b):
        assert (await phone.get(f"/groups/{code}")).json()["status"] == "expired"
    await b.aclose()


async def test_a_busy_cart_still_closes_3_hours_after_it_started(world, client):
    view = await start(world, client)
    code, dish = view["code"], view["items"][0]["menu_item_id"]
    for _ in range(3):
        clock.advance(55 * 60)
        assert (await add(client, code, dish)).status_code == 200
    clock.advance(16 * 60)  # 3 h 01 min after it was made, 16 min after the last change
    assert (await add(client, code, dish)).status_code == 410


async def test_stop_sharing_makes_the_link_a_404_and_only_the_host_can(world, client, app):
    view = await start(world, client)
    code = view["code"]
    b = await friend(app, code)
    assert (await b.delete(f"/groups/{code}")).status_code == 403
    assert (await client.delete(f"/groups/{code}")).status_code == 204
    for phone in (client, b):
        assert (await phone.get(f"/groups/{code}")).status_code == 404
    await b.aclose()


# --- U3: host checkout, shared tracking -----------------------------------------------------------

SECRET_KEYS = {
    "payment",
    "totals",
    "total_paise",
    "subtotal_paise",
    "delivery_fee_paise",
    "note",
    "refund",
    "rating",
    "phone",
    "phone_masked",
    "email",
    "razorpay",
    "address_line",
    "line",
}


def keys_in(value) -> set[str]:  # type: ignore[no-untyped-def]
    if isinstance(value, dict):
        return set(value) | {k for v in value.values() for k in keys_in(v)}
    if isinstance(value, list):
        return {k for v in value for k in keys_in(v)}
    return set()


async def checkout(c: AsyncClient, code: str, **body):  # type: ignore[no-untyped-def]
    return await c.post(f"/groups/{code}/checkout", json={"payment": "cod", **body})


async def _never() -> bool:
    return False


async def _tick(_: float) -> None:
    clock.advance(1)


async def test_only_the_host_checks_out_into_one_order_with_names(world, client, app):
    db = world
    view = await start(db, client)
    code = view["code"]
    b = await friend(app, code)
    dish = (await item_ids(db, await restaurant(db, "dosa-camp"), 2))[1]
    assert (await add(b, code, dish, 2)).status_code == 200
    anon = await make_client(app)
    for who in (b, anon):
        refused = await checkout(who, code)
        assert refused.status_code == 403, refused.text
        assert (await who.post(f"/groups/{code}/quote")).status_code == 403
    quote = (await client.post(f"/groups/{code}/quote")).json()
    done = await checkout(
        client, code, note="Ring twice", expected_total_paise=quote["total_paise"]
    )
    assert done.status_code == 201, done.text
    order = done.json()["order"]
    assert order["status"] == "placed"
    assert order["totals"]["total_paise"] == quote["total_paise"]
    names = sorted((i["member_name"], i["qty"]) for i in order["items"])
    assert names == [("Ananya", 1), ("Rahul", 2)]
    assert order["group"] == {"code": code, "members": ["Ananya", "Rahul"]}
    gid = await world.scalar(text("select group_id from orders where id = :o"), {"o": order["id"]})
    assert gid is not None
    late = await add(b, code, dish)
    assert late.status_code == 409 and late.json()["error"]["code"] == "checked_out"
    # the host's own order page carries the group too
    mine = (await client.get(f"/orders/{order['id']}")).json()
    assert mine["group"]["members"] == ["Ananya", "Rahul"]
    for x in (b, anon):
        await x.aclose()


async def test_two_host_taps_make_one_order(world, client):
    view = await start(world, client)
    code = view["code"]
    a, b = await asyncio.gather(checkout(client, code), checkout(client, code))
    assert sorted([a.status_code, b.status_code]) == [201, 409]
    n = await world.scalar(text("select count(*) from orders where group_id is not null"))
    assert n == 1


async def test_an_add_racing_checkout_is_in_the_order_or_refused_never_orphaned(world, client, app):
    db = world
    dish = (await item_ids(db, await restaurant(db, "dosa-camp"), 2))[1]
    for _ in range(6):
        view = await start(db, client)
        code = view["code"]
        b = await friend(app, code)
        added, placed = await asyncio.gather(add(b, code, dish), checkout(client, code))
        assert placed.status_code == 201, placed.text
        assert added.status_code in (200, 409), added.text
        in_order = await db.scalar(
            text(
                "select coalesce(sum(qty), 0) from order_items where order_id = :o"
                " and member_name = 'Rahul'"
            ),
            {"o": placed.json()["order"]["id"]},
        )
        in_cart = await db.scalar(
            text(
                "select coalesce(sum(gi.qty), 0) from group_items gi join group_members m"
                " on m.id = gi.member_id join groups g on g.id = gi.group_id"
                " where g.code = :c and m.name = 'Rahul'"
            ),
            {"c": code},
        )
        assert in_order == in_cart == (1 if added.status_code == 200 else 0)
        await b.aclose()


async def test_a_struck_line_blocks_checkout_until_removed(world, client, app):
    db = world
    view = await start(db, client)
    code = view["code"]
    b = await friend(app, code)
    dish = (await item_ids(db, await restaurant(db, "dosa-camp"), 2))[1]
    line = next(i for i in (await add(b, code, dish)).json()["items"] if i["mine"])
    await db.execute(text("update menu_items set is_available = false where id = :i"), {"i": dish})
    await db.commit()
    blocked = await checkout(client, code)
    assert blocked.status_code == 409
    err = blocked.json()["error"]
    assert err["code"] == "items_unavailable" and err["details"]["ids"] == [line["id"]]
    assert (await client.delete(f"/groups/{code}/items/{line['id']}")).status_code == 200
    done = await checkout(client, code)
    assert done.status_code == 201
    assert [i["member_name"] for i in done.json()["order"]["items"]] == ["Ananya"]
    await b.aclose()


async def test_members_see_tracking_without_payment_or_contact(world, client, app, factory):
    from app import schemas as sch
    from app.models import Order, OrderStatus, Rider
    from app.services import orders
    from app.services import stream as st
    from app.services.events import SYSTEM

    db = world
    # the schema itself has no such field, anywhere
    assert not keys_in(sch.MemberOrderOut.model_json_schema()) & SECRET_KEYS
    view = await start(db, client)
    code = view["code"]
    b = await friend(app, code)
    placed = await checkout(client, code, note="Call 98450 12345")
    oid = uuid.UUID(placed.json()["order"]["id"])
    sim_rider = await db.scalar(select(Rider).where(Rider.is_sim).limit(1))
    await orders.transition(db, oid, OrderStatus.accepted, SYSTEM, rider=sim_rider)
    await db.commit()
    seen = (await b.get(f"/groups/{code}")).json()
    assert seen["status"] == "checked_out" and seen["order_id"] is None
    member_order = seen["order"]
    assert member_order["rider"]["name"] and member_order["status"] == "accepted"
    assert not keys_in(member_order) & SECRET_KEYS, keys_in(member_order) & SECRET_KEYS
    assert "98450" not in json.dumps(seen)
    assert (await client.get(f"/groups/{code}")).json()["order_id"] == str(oid)
    # the member's stream: replayed frames and a fresh snapshot, nothing secret in any of them
    replay = [
        f
        async for f in _take(
            st.stream(
                factory,
                st.Scope("member", oid),
                st.Cursor(0, 0),
                is_disconnected=_never,
                sleep=_tick,
            ),
            8,
        )
    ]
    snap = [
        f
        async for f in _take(
            st.stream(factory, st.Scope("member", oid), None, is_disconnected=_never, sleep=_tick),
            2,
        )
    ]
    blob = "".join(replay + snap)
    assert "event: rider_assigned" in blob and "event: snapshot" in blob
    for secret in ("phone_masked", "98450", "total_paise", '"payment"'):
        assert secret not in blob, secret
    # a member can't cancel or stop the order
    assert (await b.post(f"/orders/{oid}/cancel")).status_code in (401, 403, 404)
    assert (await b.delete(f"/groups/{code}")).status_code == 403
    assert (await db.get(Order, oid, populate_existing=True)).status == OrderStatus.accepted
    await b.aclose()


async def test_the_link_expires_24h_after_delivery(world, client, app):
    db = world
    view = await start(db, client)
    code = view["code"]
    b = await friend(app, code)
    order_id = (await checkout(client, code)).json()["order"]["id"]
    await db.execute(
        text("update orders set status = 'delivered', delivered_at = :t where id = :o"),
        {"t": clock.now(), "o": order_id},
    )
    await db.commit()
    clock.advance(23 * 3600)
    assert (await b.get(f"/groups/{code}")).json()["status"] == "checked_out"
    clock.advance(3601)
    gone = (await b.get(f"/groups/{code}")).json()
    assert gone["status"] == "expired" and gone["order"] is None
    assert (await b.get(f"/groups/{code}/events")).status_code == 410
    await b.aclose()


async def test_the_open_cart_stream_hands_over_to_the_order(world, client, factory):
    view = await start(world, client)
    code = view["code"]
    g = await groups.by_code(world, code)
    gen = groups.stream(factory, g.id, None, None, is_disconnected=_never, sleep=_tick)
    frames = [f async for f in _take(gen, 2)]
    assert '"status":"open"' in frames[-1]
    assert (await checkout(client, code)).status_code == 201
    rest = [f async for f in gen]  # ends by itself once checked out
    assert '"status":"checked_out"' in rest[-1] and '"order":{' in rest[-1]
