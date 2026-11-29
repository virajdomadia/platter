"""Review 2026-11-29 (v3) regressions: the seed never writes into real accounts and draws the same
history on every run; a stack's second customer never sees the rider before its own route starts;
demo orders never move a kitchen's measured prep; a staged order's promise moves with its
timeline; a ready order takes no partner; a half-open LISTEN connection is noticed; spent
`rider_ops` are pruned."""

import datetime as dt
import uuid

import pytest
from sqlalchemy import select, text

from app.core import clock
from app.core.notify import Listener
from app.models import EtaLog, Order
from app.seed import seed
from app.services import demo, dispatch, eta, routing, stream, views
from tests.conftest import restaurant
from tests.test_batching import (  # noqa: F401 - fixture
    FAR_NORTH,
    ON_THE_WAY,
    accept,
    cook,
    fresh,
    open_leg,
    osrm_calls,
    run,
    watched,
)

NEAR_HOME = (12.9350, 77.6200)
MUMBAI = (19.0760, 72.8777)


async def sign_up(db, email: str, at: tuple[float, float]) -> uuid.UUID:  # type: ignore[no-untyped-def]
    """A real customer (not demo) with a Home address, as the address form saves it."""
    uid = uuid.uuid4()
    await db.execute(
        text(
            "insert into users (id, email, name, role, is_demo, created_at)"
            " values (:id, :e, 'Real Person', 'customer', false, now())"
        ),
        {"id": uid, "e": email},
    )
    await db.execute(
        text(
            "insert into addresses (id, user_id, label, line, loc, created_at) values"
            " (gen_random_uuid(), :u, 'Home', 'My real flat',"
            " ST_SetSRID(ST_MakePoint(:lng, :lat), 4326)::geography, now())"
        ),
        {"u": uid, "lat": at[0], "lng": at[1]},
    )
    return uid


async def history(db) -> dict:  # type: ignore[no-untyped-def]
    rows = await db.execute(
        text("select id, user_id, restaurant_id, status from orders where is_seed")
    )
    return {r[0]: tuple(r[1:]) for r in rows}


@pytest.mark.db
async def test_the_seed_never_writes_into_real_accounts_and_never_drifts(world, monkeypatch):
    db = world
    real = [
        await sign_up(db, "real.person@gmail.com", NEAR_HOME),
        await sign_up(db, "far.away@gmail.com", MUMBAI),  # no kitchen near: used to skip slots
    ]
    await db.commit()
    monkeypatch.setattr(seed, "HISTORY_ORDERS", 40)
    made = await seed.seed_history(db, offline=True)
    await db.commit()
    mine = await db.execute(
        text("select count(*) from orders where user_id = any(:u)"), {"u": real}
    )
    assert mine.scalar_one() == 0
    assert made == 40  # a fixed count: every slot finds a kitchen
    assert await seed.seed_history(db, offline=True) == 0
    full = await history(db)

    # A database that already has the first 15 slots draws the same last 25 as a fresh one.
    await db.execute(text("truncate orders cascade"))
    await db.commit()
    monkeypatch.setattr(seed, "HISTORY_ORDERS", 15)
    assert await seed.seed_history(db, offline=True) == 15
    monkeypatch.setattr(seed, "HISTORY_ORDERS", 40)
    assert await seed.seed_history(db, offline=True) == 25
    await db.commit()
    assert await history(db) == full


@pytest.mark.db
async def test_stop_two_never_sees_the_rider_before_its_own_route(world, osrm_calls):  # noqa: F811
    db = world
    await watched(db)
    first = await accept(db, FAR_NORTH)
    second = await accept(db, ON_THE_WAY, email="ravi.kumar@customers.platter.demo")
    first, second = await fresh(db, first), await fresh(db, second)
    assert (second.stack_seq, first.stack_seq) == (1, 2)  # `first` is stop 2
    leg = await open_leg(db, first)
    await run(db, [first.id, second.id], leg.duration_s + 60)
    await cook(db, first.id, second.id)
    await run(db, [first.id, second.id], 1)
    far = await open_leg(db, first)
    cut = max(s["at_m"] for s in far.stops) + routing.PAST_DOOR_M
    secs = far.duration_s * cut / far.distance_m

    # on the way to door 1 (and standing at it): no marker, no new trail, no rider frame
    for _ in range(int(secs * 0.95 / 3)):
        await run(db, [first.id, second.id], 3)
    shown = await views.order_out(db, await fresh(db, first))
    assert shown.rider_position is None
    before_pickup = await db.execute(
        text("select count(*) from rider_track where order_id = :o and at < :t"),
        {"o": first.id, "t": far.started_at},
    )
    assert len(shown.trail) == before_pickup.scalar_one()  # only the ride to the kitchen
    frames = await stream._order_positions(db, first.id, stream.Cursor(0, 0), True, [], {})
    assert not any("event: rider" in f for f in frames)
    assert any("event: eta" in f for f in frames)  # the ETA still counts down

    # past the cut: the marker and trail come back, never nearer door 1 than the route's start
    for _ in range(int(secs * 0.3 / 3) + 2):
        await run(db, [first.id, second.id], 3)
    shown = await views.order_out(db, await fresh(db, first))
    assert shown.rider_position is not None
    trail = [tuple(p) for p in shown.trail]
    assert trail
    assert min(routing.haversine(p, ON_THE_WAY) for p in trail) >= routing.PAST_DOOR_M - 5


@pytest.mark.db
async def test_demo_orders_never_move_a_kitchens_measured_prep(world):
    db = world
    r = await restaurant(db, "bandstand-kitchen")
    before = eta.prep_of(r)

    async def tickets(n: int, prep_s: int, *, is_demo: bool, is_seed: bool) -> None:
        await db.execute(
            text(
                "insert into orders (id, number, user_id, restaurant_id, status, payment,"
                " address_line, drop_loc, subtotal_paise, delivery_fee_paise, platform_fee_paise,"
                " total_paise, distance_m, route_method, created_at, accepted_at, ready_at,"
                " is_demo, is_seed) select gen_random_uuid(), 'T' || :tag || '-' || g,"
                " (select id from users limit 1), :r, 'delivered', 'cod', 'x',"
                " (select loc from restaurants where id = :r), 100, 0, 0, 100, 1000, 'line',"
                " now(), now() - interval '1 hour' + g * interval '1 minute',"
                " now() - interval '1 hour' + g * interval '1 minute'"
                " + cast(:p as int) * interval '1 second',"
                " :demo, :seed from generate_series(1, :n) g"
            ),
            {
                "r": r.id,
                "n": n,
                "p": prep_s,
                "tag": f"{prep_s}{is_demo}{is_seed}",
                "demo": is_demo,
                "seed": is_seed,
            },
        )
        await eta.refresh_prep(db, r.id)
        await db.refresh(r)

    await tickets(20, 5, is_demo=True, is_seed=False)  # board taps a few seconds apart
    assert eta.prep_of(r) == before
    await tickets(3, 600, is_demo=True, is_seed=True)  # the seeded history counts
    assert eta.prep_of(r) == (600, 0)
    await tickets(3, 900, is_demo=False, is_seed=False)  # and so do real orders
    assert eta.prep_of(r)[0] == 750


@pytest.mark.db
async def test_a_staged_orders_promise_moves_with_its_timeline(world):
    db = world
    order = await demo.spawn(db, phase="on_the_way")
    await db.commit()
    assert order is not None
    o = await db.get(Order, order.id, populate_existing=True)
    logs = {
        row.phase: row.at
        for row in (await db.execute(select(EtaLog).where(EtaLog.order_id == o.id))).scalars()
    }
    assert logs["accepted"] == o.accepted_at
    assert logs["picked_up"] == o.picked_up_at


@pytest.mark.db
async def test_a_ready_order_takes_no_partner(world):
    db = world
    await watched(db)
    first = await accept(db, FAR_NORTH)
    await cook(db, first.id)
    assert (await fresh(db, first)).status == "ready"
    second = await accept(db, ON_THE_WAY, email="ravi.kumar@customers.platter.demo")
    assert second.rider_id != first.rider_id and second.stack_seq is None


async def test_a_half_open_listen_connection_is_noticed():
    class Hung:
        async def fetchval(self, _q):  # type: ignore[no-untyped-def]
            raise ConnectionResetError

    listener = Listener("postgresql+asyncpg://u@db.example/x")
    listener._raw, listener.live = Hung(), True
    await listener.ping()
    assert not listener.live


@pytest.mark.db
async def test_spent_rider_ops_are_pruned(world):
    db = world
    order = await accept(db, FAR_NORTH)
    for key, age in (("old", dt.timedelta(days=3)), ("new", dt.timedelta(hours=1))):
        await db.execute(
            text(
                "insert into rider_ops (idempotency_key, rider_id, order_id, to_status,"
                " created_at) values (:k, :r, :o, 'picked_up', :at)"
            ),
            {"k": key, "r": order.rider_id, "o": order.id, "at": clock.now() - age},
        )
    await dispatch.prune(db)
    left = await db.execute(text("select idempotency_key from rider_ops"))
    assert list(left.scalars()) == ["new"]
