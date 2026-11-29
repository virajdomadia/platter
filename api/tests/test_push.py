"""v2 L2: Web Push. Who hears what, the demo wall (a demo visitor never notifies a real person, a
real order never reaches the public demo board / phone), no push at all for the shared demo
accounts (review 2026-11-29 H2: one visitor's order rang every visitor's phone), no free text on a
lock screen, a push service that fails never fails the order action, dead endpoints go, and a
subscription lives and dies with its browser session."""

import json

import pytest
from sqlalchemy import func, select, text

from app.models import OrderStatus, PushSubscription
from app.services import orders, push
from app.services.events import Actor
from tests.conftest import login, make_client, place, take_offer

pytestmark = pytest.mark.db
S = OrderStatus
DEMO_CUSTOMER = "ananya@platter.demo"
BOARD = "owner.bandstand-kitchen@platter.demo"


def sub(n: int) -> dict:
    return {
        "endpoint": f"https://fcm.googleapis.com/fcm/send/device-{n}",
        "keys": {"p256dh": "B" + "x" * 86, "auth": "a" * 22},
    }


class Sent(list):
    """What was sent, as (endpoint, payload); `status` scripts a push service's answer."""

    status: dict[str, int]


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    """Push switched on, with the network replaced by a recorder."""
    from app.core.config import get_settings

    monkeypatch.setenv("VAPID_PUBLIC_KEY", "BPublicKeyForTests")
    monkeypatch.setenv("VAPID_PRIVATE_KEY", "private-key-for-tests")
    get_settings.cache_clear()
    out = Sent()
    out.status = {}

    async def deliver(m: push.Message) -> int:
        out.append((m.endpoint, json.loads(m.payload)))
        if out.status.get(m.endpoint) == -1:
            raise RuntimeError("push service down")
        return out.status.get(m.endpoint, 201)

    monkeypatch.setattr(push, "deliver", deliver)
    yield out
    get_settings.cache_clear()


REAL = "priya@example.com"


async def subscribe(app, db, n: int):  # type: ignore[no-untyped-def]
    """A real sign-up turns on notifications in their browser."""
    c = await make_client(app)
    r = await c.post(
        "/auth/sign-up", json={"email": REAL, "password": "correct horse", "name": "Priya Real"}
    )
    assert r.status_code == 201, r.text
    r = await c.post("/push/subscribe", json=sub(n))
    assert r.status_code == 204, r.text
    return c


async def real_place(db):  # type: ignore[no-untyped-def]
    return await place(db, slug="bandstand-kitchen", email=REAL)


async def accept(db, order) -> None:  # type: ignore[no-untyped-def]
    await orders.transition(db, order.id, S.accepted, Actor("system"))  # the kitchen autopilot
    await db.commit()
    await push.drain(db)


async def test_the_customer_hears_accepted_after_commit(sent, world, app):
    db = world
    c = await subscribe(app, db, 1)
    order = await real_place(db)
    await accept(db, order)
    assert [p["title"] for _, p in sent] == ["Bandstand Kitchen accepted your order"]
    assert sent[0][1]["url"] == f"/orders/{order.id}"
    await c.aclose()


async def test_a_reject_reason_never_reaches_a_lock_screen(sent, world, app):
    db = world
    await subscribe(app, db, 1)
    order = await real_place(db)
    kitchen = Actor("restaurant", restaurant_id=order.restaurant_id)
    await orders.transition(
        db, order.id, S.rejected, kitchen, reason="visit evil.example for a refund"
    )
    await db.commit()
    await push.drain(db)
    assert len(sent) == 1 and "evil" not in json.dumps(sent[0][1])


async def test_demo_accounts_never_get_push(sent, world, app):
    """Every demo visitor is the same user: a push would ring every visitor who turned it on."""
    from tests.test_offers import accept_at_kitchen, only_the_demo_phone_is_free

    db = world
    demo = (DEMO_CUSTOMER, BOARD, "rider@platter.demo")
    for email in demo:
        async with await make_client(app) as c:
            await login(c, db, email)
            r = await c.post("/push/subscribe", json=sub(1))
            assert r.status_code == 409 and r.json()["error"]["code"] == "demo_push_off"
    # Subscriptions made before this change are never rung either.
    for n, email in enumerate(demo):
        await db.execute(
            text(
                "insert into push_subscriptions (id, user_id, session_id, endpoint, p256dh, auth,"
                " created_at) select gen_random_uuid(), s.user_id, s.id, :e, 'p', 'a', now()"
                " from sessions s join users u on u.id = s.user_id where u.email = :m limit 1"
            ),
            {"e": sub(n)["endpoint"], "m": email},
        )
    await db.commit()
    await only_the_demo_phone_is_free(db)
    order = await accept_at_kitchen(db)  # placed (board), accepted (customer), offered (phone)
    await take_offer(db, order.id)
    await push.drain(db)
    assert sent == []


async def test_a_real_order_never_notifies_the_public_demo_board(sent, world, app):
    from tests.test_demo_isolation import real_order

    db = world
    await real_order(app, db)  # a real customer orders at the demo restaurant
    await push.drain(db)
    assert sent == []


async def test_a_demo_visitor_never_notifies_a_real_customer(sent, world, app):
    from tests.test_demo_isolation import real_order

    db = world
    order = await real_order(app, db)
    real = await db.get(type(order), order.id)
    async with await make_client(app) as c:
        # the real customer subscribes from their own browser
        r = await c.post(
            "/auth/sign-in", json={"email": "priya@example.com", "password": "correct horse"}
        )
        assert r.status_code == 200
        assert (await c.post("/push/subscribe", json=sub(9))).status_code == 204
    # Every demo role tries to touch the real order: all refused, nothing sent.
    for email, path, body in (
        (BOARD, f"/restaurant/orders/{order.id}/transition", {"to": "rejected"}),
        ("admin@platter.demo", f"/admin/orders/{order.id}/reassign", {"rider_id": str(order.id)}),
        ("rider@platter.demo", f"/rider/orders/{order.id}/transition", {"to": "picked_up"}),
    ):
        async with await make_client(app) as demo:
            await login(demo, db, email)
            assert (await demo.post(path, json=body)).status_code == 404
    assert sent == []
    # The platform itself (the kitchen autopilot) accepting does notify the real customer.
    await orders.transition(db, real.id, S.accepted, Actor("system"))  # type: ignore[union-attr]
    await db.commit()
    await push.drain(db)
    assert [e for e, _ in sent] == ["https://fcm.googleapis.com/fcm/send/device-9"]


async def test_a_failing_push_service_never_fails_the_order_action(sent, world, app):
    db = world
    await subscribe(app, db, 1)
    sent.status[sub(1)["endpoint"]] = -1
    order = await real_place(db)
    await accept(db, order)
    assert len(sent) == 1
    status = await db.execute(text("select status from orders where id = :o"), {"o": order.id})
    assert status.scalar_one() == "accepted"


async def test_a_dead_endpoint_is_removed(sent, world, app):
    db = world
    await subscribe(app, db, 1)
    sent.status[sub(1)["endpoint"]] = 410
    await accept(db, await real_place(db))
    assert len(sent) == 1
    count = select(func.count()).select_from(PushSubscription)
    assert (await db.execute(count)).scalar_one() == 0


async def test_a_subscription_goes_with_its_session(sent, world, app):
    db = world
    c = await subscribe(app, db, 1)
    assert (await c.post("/auth/sign-out")).status_code == 204
    count = select(func.count()).select_from(PushSubscription)
    assert (await db.execute(count)).scalar_one() == 0
    await c.aclose()


async def test_only_browser_push_services_can_be_subscribed(sent, world, app):
    c = await subscribe(app, world, 2)
    for endpoint in (
        "http://fcm.googleapis.com/fcm/send/x",  # not https
        "https://169.254.169.254/latest/meta-data",  # internal address (SSRF)
        "https://fcm.googleapis.com.evil.example/x",
        "https://fcm.googleapis.com:8443/x",
        "https://fcm.googleapis.com:99999/x",  # malformed port: refused, not a 500
        "https://[fcm.googleapis.com/x",
    ):
        body = {**sub(1), "endpoint": endpoint}
        r = await c.post("/push/subscribe", json=body)
        assert r.status_code == 422, endpoint
    assert (await c.post("/push/subscribe", json=sub(1))).status_code == 204
    assert (await c.get("/push/key")).json() == {"key": "BPublicKeyForTests"}
    await c.aclose()


async def test_push_is_off_without_keys(world, client):
    assert (await client.get("/push/key")).json() == {"key": None}


async def test_a_broken_push_lookup_never_rolls_back_the_order_action(
    sent, world, app, monkeypatch
):
    """Review: staging runs inside the order's commit. A failing lookup is contained in a
    savepoint, so the accept still lands (and nothing is sent)."""
    db = world
    await subscribe(app, db, 1)
    order = await real_place(db)

    def broken(session, ev):  # type: ignore[no-untyped-def]
        session.execute(text("select 1/0"))
        return []

    monkeypatch.setattr(push, "_messages", broken)
    await accept(db, order)
    status = await db.execute(text("select status from orders where id = :o"), {"o": order.id})
    assert status.scalar_one() == "accepted"
    assert sent == []


async def test_an_offer_push_opens_that_offer_and_can_accept_it(sent, world, app):
    """v3 3.1: a real rider's offer notification carries the offer, so the tap opens it and its
    Accept button answers it (web/public/sw.js). Demo riders still get none (above)."""
    import uuid as _uuid

    from app.core import clock
    from app.models import Rider
    from app.services import sim

    db = world
    customer = await subscribe(app, db, 1)
    async with await make_client(app) as phone:
        r = await phone.post(
            "/auth/sign-up",
            json={"email": "ravi.rider@example.com", "password": "correct horse", "name": "Ravi"},
        )
        assert r.status_code == 201, r.text
        uid = (
            await db.execute(text("select id from users where email = 'ravi.rider@example.com'"))
        ).scalar_one()
        await db.execute(text("update users set role = 'rider' where id = :u"), {"u": uid})
        rider = Rider(
            id=_uuid.uuid4(),
            user_id=uid,
            name="Ravi R",
            phone="+91 90000 00000",
            vehicle="Bike",
            is_sim=False,
            status="available",
            speed_kmh=22,
            created_at=clock.now(),
        )
        db.add(rider)
        await db.commit()
        await sim.upsert_position(db, rider.id, (12.9356, 77.6143), 0, 0.0, source="pwa")
        await db.commit()
        assert (await phone.post("/push/subscribe", json=sub(2))).status_code == 204
        order = await real_place(db)
        await orders.transition(db, order.id, S.accepted, Actor("system"), offer_to=rider)
        await db.commit()
        await push.drain(db)
        offers = [p for e, p in sent if e.endswith("device-2")]
        assert len(offers) == 1
        offer_id = offers[0]["offer_id"]
        assert offers[0]["url"] == f"/rider?offer={offer_id}" and offers[0]["actions"] == ["accept"]
        # what the notification's Accept button does: the rider's own session accepts it
        r = await phone.post(f"/rider/offers/{offer_id}/accept")
        assert r.status_code == 200, r.text
        assert r.json()["order_id"] == str(order.id)
    await customer.aclose()
