"""v3 A1 test_batching: two orders from one kitchen whose drops lie along one route ride with one
rider — one 3-waypoint route, two correct ETAs, delivered one by one. A far drop is not stacked;
a third order is not stacked; a reassign unstacks."""

import pytest
from sqlalchemy import select, text

from app.core import clock
from app.models import LegKind, Offer, Order, OrderEvent, OrderStatus, Rider, RiderLeg
from app.services import dispatch, orders, routing, sim, views
from app.services.events import SYSTEM, Actor
from tests.conftest import place, take_offer

pytestmark = pytest.mark.db
S = OrderStatus
DOSA_CAMP = (12.9345, 77.6182)
FAR_NORTH = (12.9525, 77.6182)  # 2 km north of the kitchen
ON_THE_WAY = (12.9435, 77.6210)  # 1 km north, ~300 m east of that line
FAR_EAST = (12.9345, 77.6460)  # 3 km east: nowhere near it


@pytest.fixture
def osrm_calls(monkeypatch):  # type: ignore[no-untyped-def]
    """OSRM answers along the straight segments through every waypoint, and logs each call."""
    calls: list[list] = []

    async def fake(points):  # type: ignore[no-untyped-def]
        calls.append(points)
        legs = [
            {"distance": routing.haversine(a, b), "duration": routing.haversine(a, b) / 6}
            for a, b in zip(points, points[1:], strict=False)
        ]
        return {
            "geometry": routing.encode(points),
            "distance": sum(x["distance"] for x in legs),
            "duration": sum(x["duration"] for x in legs),
            "legs": legs,
        }

    monkeypatch.setattr(routing, "fetch_osrm", fake)
    return calls


async def watched(db) -> None:  # type: ignore[no-untyped-def]
    """The board is open: the autopilot leaves the kitchen to the test."""
    await db.execute(text("update restaurants set board_seen_at = :t"), {"t": clock.now()})
    await db.commit()


async def accept(db, drop, email="ananya@platter.demo"):  # type: ignore[no-untyped-def]
    order = await place(db, drop=drop, email=email)
    kitchen = Actor("restaurant", restaurant_id=order.restaurant_id)
    await orders.transition(db, order.id, S.accepted, kitchen)
    await db.commit()
    if (await db.execute(select(Offer.id).where(Offer.order_id == order.id))).first():
        await take_offer(db, order.id)
    return await db.get(Order, order.id, populate_existing=True)


async def fresh(db, order):  # type: ignore[no-untyped-def]
    return await db.get(Order, order.id, populate_existing=True)


async def open_leg(db, order):  # type: ignore[no-untyped-def]
    return (
        await db.execute(
            select(RiderLeg)
            .where(RiderLeg.order_id == order.id, RiderLeg.ended_at.is_(None))
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def cook(db, *ids) -> None:  # type: ignore[no-untyped-def]
    for oid in ids:
        o = await db.get(Order, oid, populate_existing=True)
        kitchen = Actor("restaurant", restaurant_id=o.restaurant_id)
        await orders.transition(db, oid, S.preparing, kitchen)
        await orders.transition(db, oid, S.ready, kitchen)
        await db.commit()


async def run(db, ids, seconds: int) -> None:  # type: ignore[no-untyped-def]
    clock.advance(seconds)
    await watched(db)
    await sim.advance(db, order_ids=list(ids))
    await db.commit()


async def test_two_orders_on_one_route_ride_together(world, osrm_calls):
    db = world
    await watched(db)
    first = await accept(db, FAR_NORTH)
    rider = await db.get(Rider, first.rider_id)
    assert rider.is_sim
    second = await accept(db, ON_THE_WAY, email="ravi.kumar@customers.platter.demo")

    # stacked onto the same rider, no offer of its own; the nearer drop goes first
    assert second.rider_id == rider.id
    assert not (await db.execute(select(Offer.id).where(Offer.order_id == second.id))).first()
    first, second = await fresh(db, first), await fresh(db, second)
    assert (second.stack_seq, first.stack_seq) == (1, 2)
    stacked = (
        (await db.execute(select(OrderEvent).where(OrderEvent.kind == "stacked"))).scalars().all()
    )
    assert {e.order_id for e in stacked} == {first.id, second.id}
    assert {e.payload["stop"] for e in stacked} == {1, 2}
    assert (await open_leg(db, second)).kind == LegKind.to_restaurant

    # the kitchen finishes one: the rider waits at the counter for both
    leg = await open_leg(db, first)
    await run(db, [first.id, second.id], leg.duration_s + 60)
    await cook(db, first.id)
    assert (await fresh(db, first)).status == S.ready
    osrm_calls.clear()
    await cook(db, second.id)
    await run(db, [first.id, second.id], 1)
    first, second = await fresh(db, first), await fresh(db, second)
    assert first.status == second.status == S.picked_up  # one pickup marks both

    # one OSRM request through three waypoints: kitchen → nearer drop → farther drop
    assert len(osrm_calls) == 1 and len(osrm_calls[0]) == 3
    assert osrm_calls[0][1] == pytest.approx(ON_THE_WAY, abs=1e-6)
    near_leg, far_leg = await open_leg(db, second), await open_leg(db, first)
    assert near_leg.kind == far_leg.kind == LegKind.to_customer
    near_pts, far_pts = routing.decode(near_leg.polyline), routing.decode(far_leg.polyline)
    assert routing.haversine(near_pts[-1], ON_THE_WAY) < 5
    assert routing.haversine(far_pts[-1], FAR_NORTH) < 5
    assert far_leg.distance_m > near_leg.distance_m

    # the second customer's map starts past the first door; the rider's shows the whole run
    shown = await views.order_out(db, first)
    own = routing.decode(next(lg for lg in shown.legs if lg.kind == "to_customer").polyline)
    assert routing.haversine(own[0], ON_THE_WAY) >= routing.PAST_DOOR_M - 5
    assert routing.haversine(own[-1], FAR_NORTH) < 5
    assert views.route_out(far_leg).polyline == far_leg.polyline

    # two ETAs, each the time to that order's own door (+ handover), and they come true
    restaurant = await dispatch_restaurant(db, first)
    etas = {}
    for o, lg in ((second, near_leg), (first, far_leg)):
        fix = await views.rider_fix(db, rider, lg, o.id)
        etas[o.id] = (await views.eta_for(db, o, restaurant, lg, fix)).eta_s
    speed = float(rider.speed_kmh) / 3.6
    assert etas[second.id] == pytest.approx(near_leg.distance_m / speed + 90, abs=5)
    assert etas[first.id] == pytest.approx(far_leg.distance_m / speed + 90, abs=5)

    picked = first.picked_up_at
    await run(db, [first.id, second.id], near_leg.duration_s + 1)
    first, second = await fresh(db, first), await fresh(db, second)
    assert second.status == S.delivered and first.status == S.picked_up  # per-order delivered
    assert (await db.get(Rider, rider.id, populate_existing=True)).status == "busy"
    assert (second.delivered_at - picked).total_seconds() == pytest.approx(
        etas[second.id] - 90, abs=5
    )
    await run(db, [first.id], far_leg.duration_s)
    first = await fresh(db, first)
    assert first.status == S.delivered
    assert (first.delivered_at - picked).total_seconds() == pytest.approx(
        etas[first.id] - 90, abs=5
    )
    assert (await db.get(Rider, rider.id, populate_existing=True)).status == "available"


async def dispatch_restaurant(db, order):  # type: ignore[no-untyped-def]
    from app.models import Restaurant

    return await db.get(Restaurant, order.restaurant_id)


async def test_a_far_drop_is_not_stacked(world):
    db = world
    await watched(db)
    first = await accept(db, FAR_NORTH)
    second = await accept(db, FAR_EAST, email="ravi.kumar@customers.platter.demo")
    assert second.rider_id is not None and second.rider_id != first.rider_id
    assert (await fresh(db, first)).stack_seq is None and second.stack_seq is None


async def test_a_third_order_is_not_stacked(world):
    db = world
    await watched(db)
    first = await accept(db, FAR_NORTH)
    second = await accept(db, ON_THE_WAY, email="ravi.kumar@customers.platter.demo")
    assert second.rider_id == first.rider_id
    third = await accept(db, (12.9480, 77.6190), email="ravi.kumar@customers.platter.demo")
    assert third.rider_id is not None and third.rider_id != first.rider_id
    assert third.stack_seq is None


async def test_a_picked_up_order_takes_no_partner(world):
    db = world
    await watched(db)
    first = await accept(db, FAR_NORTH)
    await run(db, [first.id], (await open_leg(db, first)).duration_s + 1)
    await cook(db, first.id)
    assert (await fresh(db, first)).status == S.picked_up
    second = await accept(db, ON_THE_WAY, email="ravi.kumar@customers.platter.demo")
    assert second.rider_id != first.rider_id


async def test_pickup_waits_for_the_partner_and_a_reassign_unstacks(world):
    db = world
    await watched(db)
    first = await accept(db, FAR_NORTH)
    rider = first.rider_id
    second = await accept(db, ON_THE_WAY, email="ravi.kumar@customers.platter.demo")
    first_id, second_id = first.id, second.id
    await cook(db, first.id)
    with pytest.raises(Exception) as err:
        await orders.transition(db, first.id, S.picked_up, Actor("rider", rider_id=rider))
    assert getattr(err.value, "code", None) == "stack_not_ready"
    await db.rollback()

    other = (
        (
            await db.execute(
                select(Rider).where(Rider.is_sim, Rider.status == "available").order_by(Rider.name)
            )
        )
        .scalars()
        .first()
    )
    await dispatch.reassign(db, second_id, other.id, SYSTEM)
    await db.commit()
    first = await db.get(Order, first_id, populate_existing=True)
    second = await db.get(Order, second_id, populate_existing=True)
    assert second.rider_id == other.id and second.stack_seq is None and first.stack_seq is None
    unstacked = await db.execute(
        select(OrderEvent.order_id).where(
            OrderEvent.kind == "stacked", OrderEvent.payload["stops"].astext == "1"
        )
    )
    assert set(unstacked.scalars()) == {first.id, second.id}
    assert (await db.get(Rider, rider, populate_existing=True)).status == "busy"  # still has first
    assert await open_leg(db, first) is not None
    # the first order is on its own again: the rider picks it up alone
    await orders.transition(db, first.id, S.picked_up, Actor("rider", rider_id=rider))
    await db.commit()
    assert (await fresh(db, first)).status == S.picked_up


async def test_the_admin_demo_stages_a_stack(world):
    from app.services import demo

    db = world
    pair = await demo.stage_stack(db)
    await db.commit()
    assert len(pair) == 2
    a, b = [await fresh(db, o) for o in pair]
    assert a.rider_id == b.rider_id and {a.stack_seq, b.stack_seq} == {1, 2}
