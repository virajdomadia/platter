"""v3 A2 test_measured_eta: prep is measured from the kitchen's own last 20 accepted → ready, speed
from the rider's own last 10 drops; the promise made at `accepted` is logged and scored on
delivery; on the seeded history the mean absolute error at `accepted` is ≤ 4 min; the band never
inverts."""

import datetime as dt
import itertools

import pytest
from sqlalchemy import select, text

from app.core import clock
from app.models import EtaLog, Order, OrderStatus, Restaurant, RiderLeg, RouteMethod
from app.seed import seed
from app.services import eta, routing, sim
from tests.conftest import place, restaurant

S = OrderStatus


def test_the_band_never_inverts():
    leg = RiderLeg(
        kind="to_customer",
        polyline=routing.encode([(12.93, 77.62), (12.95, 77.62)]),
        distance_m=2200,
        duration_s=360,
        method=RouteMethod.line,
        started_at=clock.now(),
    )
    now = clock.now()
    for status, prep_s, sd, done in itertools.product(
        (S.placed, S.accepted, S.preparing, S.ready, S.picked_up),
        (0, 60, 900, 2400),
        (0, 30, 600, 5000),
        (0, 300, 3000),
    ):
        o = Order(
            status=status,
            distance_m=1500,
            route_method=RouteMethod.line,
            accepted_at=now - dt.timedelta(seconds=done),
        )
        e = eta.compute(o, prep_s=prep_s, prep_sd_s=sd, leg=leg, position=None, speed=6.0, now=now)
        assert e is not None
        assert 0 <= e.low_s <= e.eta_s <= e.high_s, (status, prep_s, sd, done, e)
        assert e.high_s - e.low_s >= eta.BAND_MIN_S
    assert eta.band(10, 600) == (10, 0, 610)  # clamped at zero, never negative


@pytest.mark.db
async def test_prep_is_the_average_of_the_last_twenty(world):
    db = world
    r = await restaurant(db, "dosa-camp")
    assert await eta.prep_stats(db, r.id) is None  # nothing measured yet: the declared time
    assert eta.prep_of(r) == (r.prep_min * 60, eta.PREP_SD_DEFAULT_S)
    customer = (await db.execute(text("select id from users limit 1"))).scalar_one()
    base = clock.now() - dt.timedelta(days=2)
    # 5 old slow tickets (40 min), then 20 recent ones alternating 10 / 14 min
    for i in range(25):
        accepted = base + dt.timedelta(minutes=60 * i)
        cooked = 40 * 60 if i < 5 else (600 if i % 2 else 840)
        await db.execute(
            text(
                "insert into orders (id, number, user_id, restaurant_id, status, payment,"
                " address_line, drop_loc, subtotal_paise, delivery_fee_paise, platform_fee_paise,"
                " total_paise, distance_m, route_method, created_at, accepted_at, ready_at,"
                " delivered_at) values (gen_random_uuid(), :n, :u, :r, 'delivered', 'cod', 'x',"
                " ST_SetSRID(ST_MakePoint(77.62, 12.93), 4326)::geography, 100, 0, 0, 100, 1000,"
                " 'line', :a, :a, :ready, :ready)"
            ),
            {
                "n": f"T-{i}",
                "u": customer,
                "r": r.id,
                "a": accepted,
                "ready": accepted + dt.timedelta(seconds=cooked),
            },
        )
    await eta.refresh_prep(db, r.id)
    await db.commit()
    await db.refresh(r)
    assert r.prep_avg_s == 720  # the slow five are older than the last 20
    assert r.prep_sd_s == pytest.approx(123, abs=1)
    assert eta.prep_of(r) == (720, r.prep_sd_s)


@pytest.mark.db
async def test_the_promise_at_accept_is_logged_and_scored(world):
    db = world
    order = await place(db)
    for _ in range(100):  # the autopilot and a sim carry it through
        clock.advance(20)
        await sim.advance(db, order_ids=[order.id])
        await db.commit()
        order = await db.get(Order, order.id, populate_existing=True)
        if order.status == S.delivered:
            break
    assert order.status == S.delivered
    logs = {
        row.phase: row
        for row in (await db.execute(select(EtaLog).where(EtaLog.order_id == order.id))).scalars()
    }
    assert set(logs) == {"accepted", "picked_up"}
    accepted = logs["accepted"]
    assert accepted.at == order.accepted_at
    assert accepted.low_s <= accepted.predicted_s <= accepted.high_s
    assert accepted.actual_s == round((order.delivered_at - order.accepted_at).total_seconds())
    rider_speed = (
        await db.execute(
            text("select median_speed_mps from riders where id = :r"), {"r": order.rider_id}
        )
    ).scalar_one()
    expected = order.distance_m / (order.delivered_at - order.picked_up_at).total_seconds()
    assert float(rider_speed) == pytest.approx(expected, abs=0.01)
    r = await db.get(Restaurant, order.restaurant_id, populate_existing=True)
    assert r.prep_avg_s is None  # one ticket isn't a measurement yet


@pytest.mark.db
async def test_a_drop_tapped_right_after_pickup_is_not_a_speed(world):
    db = world
    order = await place(db)
    rider = (await db.execute(text("select id from riders where is_sim limit 1"))).scalar_one()
    await db.execute(
        text(
            "update orders set status = 'delivered', rider_id = :r, picked_up_at = :t,"
            " delivered_at = :d where id = :o"
        ),
        {"r": rider, "t": clock.now(), "d": clock.now() + dt.timedelta(seconds=2), "o": order.id},
    )
    await eta.refresh_speed(db, rider)  # 2 km in 2 s would overflow the column
    await db.commit()
    speed = (
        await db.execute(text("select median_speed_mps from riders where id = :r"), {"r": rider})
    ).scalar_one()
    assert speed is None


@pytest.mark.db
async def test_mean_absolute_error_at_accept_on_the_seeded_history(world):
    db = world
    made = await seed.seed_history(db, offline=True)
    await db.commit()
    assert made >= 300
    mae = await eta.mean_abs_error(db, "accepted", last=10_000)
    n = (
        await db.execute(
            text("select count(*) from eta_log where phase = 'accepted' and actual_s is not null")
        )
    ).scalar_one()
    assert n >= 250
    assert mae is not None and mae <= 4 * 60
    # every kitchen with a history now has a measured prep time, and every sim a measured speed
    unmeasured = text(
        "select 1 from restaurants r where prep_avg_s is null and"
        " (select count(*) from orders o where o.restaurant_id = r.id"
        " and o.ready_at is not null) >= 3"
    )
    assert not (await db.execute(unmeasured)).first()
    assert not (
        await db.execute(text("select 1 from riders where is_sim and median_speed_mps is null"))
    ).first()
    # seeding again adds nothing
    logged = (await db.execute(text("select count(*) from eta_log"))).scalar_one()
    assert await seed.seed_history(db, offline=True) == 0
    await db.commit()
    assert (await db.execute(text("select count(*) from eta_log"))).scalar_one() == logged
