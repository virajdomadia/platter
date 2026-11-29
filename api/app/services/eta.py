"""ETA (04 §4): remaining prep + travel along what's left of the polyline + 90 s handover.

v3 measured, no model: prep is the average ± SD of the kitchen's own last 20 accepted → ready
(`restaurants.prep_avg_s / prep_sd_s`, refreshed on every `ready`; the declared `prep_min` until it
has 3; real orders and the seeded history only, never live demo orders). Travel speed is the
rider's own: a sim's fixed `speed_kmh`; a real rider's median over their last 10 drops
(`riders.median_speed_mps`), else the last reported speed clamped to 12–30 km/h (22 without one).
The band is the ETA ± the prep SD still ahead plus 15 % of the ride, never less than a minute
either side, so it never inverts. `eta_log` keeps what was promised at `accepted`
and at `picked_up`, and on delivery how long it really took. `method` is `line` when the leg is a
straight-line fallback; the UI shows that as "≈".
"""

import datetime as dt
import math
from dataclasses import dataclass

from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import EtaLog, Order, OrderStatus, Restaurant, Rider, RiderLeg
from app.models.geo import latlng
from app.services import routing

S = OrderStatus
DEFAULT_KMH = 22.0
HANDOVER_S = 90
PREP_SAMPLES = 20
PREP_MIN_SAMPLES = 3
PREP_SD_DEFAULT_S = 180
SPEED_SAMPLES = 10
BAND_MIN_S = 60
BAND_RIDE = 0.15


@dataclass(frozen=True)
class Eta:
    eta_s: int
    method: str
    phase: str  # cooking | to_restaurant | to_customer
    low_s: int
    high_s: int

    def as_event(self, order_id: str) -> dict:
        return {
            "order_id": order_id,
            "eta_s": self.eta_s,
            "method": self.method,
            "phase": self.phase,
            "band": [self.low_s, self.high_s],
        }


def band(eta_s: float, width_s: float) -> tuple[int, int, int]:
    """(eta, low, high): low ≤ eta ≤ high always, and low ≥ 0."""
    e = max(0, round(eta_s))
    w = max(BAND_MIN_S, round(width_s))
    return e, max(0, e - w), e + w


def speed_mps(
    is_sim: bool, speed_kmh: float, reported_mps: float | None, median_mps: float | None = None
) -> float:
    if is_sim:
        return speed_kmh / 3.6
    if median_mps:
        return min(max(median_mps, 12 / 3.6), 30 / 3.6)
    if reported_mps is None or reported_mps <= 0.5:
        return DEFAULT_KMH / 3.6
    return min(max(reported_mps, 12 / 3.6), 30 / 3.6)


def prep_of(r: Restaurant) -> tuple[int, int]:
    """(average, SD) seconds: measured, or the declared prep time with a default spread."""
    if r.prep_avg_s is None:
        return r.prep_min * 60, PREP_SD_DEFAULT_S
    return r.prep_avg_s, r.prep_sd_s or 0


def remaining_on_leg(leg: RiderLeg, position: tuple[float, float] | None) -> float:
    points = routing.decode(leg.polyline)
    cum = routing.cumulative(points)
    if position is None:
        return cum[-1]
    return max(0.0, cum[-1] - routing.project(points, cum, position))


def compute(
    order: Order,
    *,
    prep_s: int,
    leg: RiderLeg | None,
    position: tuple[float, float] | None,
    speed: float,
    now: dt.datetime,
    prep_sd_s: int = 0,
    detour_m: float = 0.0,
) -> Eta | None:
    """`detour_m`: the extra ride before pickup for the second drop of a stack (via the first)."""
    if order.status not in (S.placed, S.accepted, S.preparing, S.ready, S.picked_up):
        return None
    method = str(leg.method) if leg is not None else str(order.route_method)
    if order.status == S.picked_up and leg is not None:
        travel = remaining_on_leg(leg, position) / speed
        e, lo, hi = band(travel + HANDOVER_S, BAND_RIDE * travel)
        return Eta(e, method, "to_customer", lo, hi)
    # The restaurant → drop ride, from the quote's road distance, at the rider's speed.
    drop_ride = (order.distance_m + detour_m) / speed
    started = order.accepted_at or order.placed_at or now
    remaining_prep = 0.0
    if order.status in (S.placed, S.accepted, S.preparing):
        remaining_prep = max(0.0, prep_s - (now - started).total_seconds())
        if order.status == S.placed:
            remaining_prep = prep_s
    to_restaurant = 0.0
    if leg is not None and leg.kind == "to_restaurant" and leg.arrived_at is None:
        to_restaurant = remaining_on_leg(leg, position) / speed
    wait = max(remaining_prep, to_restaurant)
    phase = "cooking" if order.status in (S.placed, S.accepted, S.preparing) else "to_restaurant"
    # The prep spread still ahead shrinks as the cooking goes on.
    sd_left = prep_sd_s * (remaining_prep / prep_s if prep_s else 0)
    e, lo, hi = band(
        wait + drop_ride + HANDOVER_S, sd_left + BAND_RIDE * (drop_ride + to_restaurant)
    )
    return Eta(e, method, phase, lo, hi)


async def partner_detour(db: AsyncSession, order: Order) -> float:
    """Stop 2 of a stack rides via stop 1 before pickup: the extra road metres (straight × 1.3)."""
    if order.stack_seq != 2 or order.rider_id is None or order.status == S.picked_up:
        return 0.0
    first = (
        await db.execute(
            select(Order).where(
                Order.rider_id == order.rider_id,
                Order.stack_seq == 1,
                Order.id != order.id,
                Order.status.in_((S.accepted, S.preparing, S.ready)),
            )
        )
    ).scalar_one_or_none()
    if first is None:
        return 0.0
    r = await db.get(Restaurant, order.restaurant_id)
    assert r is not None  # noqa: S101 - FK
    home, a, b = latlng(r.loc), latlng(first.drop_loc), latlng(order.drop_loc)
    extra = routing.haversine(home, a) + routing.haversine(a, b) - routing.haversine(home, b)
    return max(0.0, extra) * routing.LINE_FACTOR


async def for_order(
    db: AsyncSession,
    order: Order,
    leg: RiderLeg | None,
    position: tuple[float, float] | None,
    reported_mps: float | None,
    now: dt.datetime,
) -> Eta | None:
    restaurant = await db.get(Restaurant, order.restaurant_id)
    assert restaurant is not None  # noqa: S101 - FK
    rider = await db.get(Rider, order.rider_id) if order.rider_id else None
    speed = speed_mps(
        bool(rider and rider.is_sim),
        float(rider.speed_kmh) if rider else DEFAULT_KMH,
        reported_mps,
        float(rider.median_speed_mps) if rider and rider.median_speed_mps else None,
    )
    prep_s, sd_s = prep_of(restaurant)
    return compute(
        order,
        prep_s=prep_s,
        prep_sd_s=sd_s,
        leg=leg,
        position=position,
        speed=speed,
        now=now,
        detour_m=await partner_detour(db, order),
    )


# --- measuring ------------------------------------------------------------------------------


async def prep_stats(
    db: AsyncSession, restaurant_id, before: dt.datetime | None = None
) -> tuple[int, int] | None:
    """Average and SD (s) of the kitchen's last 20 accepted → ready up to `before`; None under 3.
    Real orders and the seeded history only: a demo board tapped through in seconds, or a staged
    demo order, must never move the prep quoted to real customers."""
    n, avg, sd = (
        await db.execute(
            text(
                "select count(*), avg(s), coalesce(stddev_samp(s), 0) from ("
                " select extract(epoch from ready_at - accepted_at) s from orders"
                " where restaurant_id = :r and accepted_at is not null and ready_at is not null"
                " and (not is_demo or is_seed)"
                " and (cast(:before as timestamptz) is null or ready_at <= :before)"
                " order by ready_at desc limit :k) t"
            ),
            {"r": restaurant_id, "before": before, "k": PREP_SAMPLES},
        )
    ).one()
    return (round(avg), round(sd)) if n >= PREP_MIN_SAMPLES else None


async def refresh_prep(db: AsyncSession, restaurant_id) -> None:
    found = await prep_stats(db, restaurant_id)
    await db.execute(
        update(Restaurant)
        .where(Restaurant.id == restaurant_id)
        .values(prep_avg_s=found[0] if found else None, prep_sd_s=found[1] if found else None)
    )


async def refresh_speed(db: AsyncSession, rider_id) -> None:
    """The median speed of the rider's last 10 single drops (a second stop rode via the first)."""
    await db.execute(
        text(
            # A drop tapped seconds after pickup says nothing about speed: rides under 10 s are
            # skipped and each sample is capped at 30 m/s (numeric(5, 2) would overflow).
            "update riders set median_speed_mps = (select percentile_cont(0.5) within group"
            " (order by v) from (select least(30, distance_m / extract(epoch from"
            " delivered_at - picked_up_at)) v from orders where rider_id = :r and"
            " delivered_at >= picked_up_at + interval '10 seconds' and stack_seq is"
            " distinct from 2 order by delivered_at desc limit :k) t) where id = :r"
        ),
        {"r": rider_id, "k": SPEED_SAMPLES},
    )


async def promise_at_accept(db: AsyncSession, order: Order) -> Eta | None:
    """What the customer is told the moment the kitchen accepts: measured prep as of then, the
    quoted road distance at the default speed (no rider is known yet)."""
    restaurant = await db.get(Restaurant, order.restaurant_id)
    assert restaurant is not None  # noqa: S101 - FK
    measured = await prep_stats(db, order.restaurant_id, before=order.accepted_at)
    prep_s, sd_s = measured or (restaurant.prep_min * 60, PREP_SD_DEFAULT_S)
    at = order.accepted_at
    assert at is not None  # noqa: S101 - only called once accepted
    # As it stood then (the seed scores long-delivered orders the same way).
    then = Order(
        status=S.accepted,
        distance_m=order.distance_m,
        route_method=order.route_method,
        accepted_at=at,
    )
    return compute(
        then,
        prep_s=prep_s,
        prep_sd_s=sd_s,
        leg=None,
        position=None,
        speed=DEFAULT_KMH / 3.6,
        now=at,
    )


async def log(db: AsyncSession, order: Order, phase: str, found: Eta | None) -> None:
    """Keep the promise made as `phase` began (once per order and phase)."""
    at = getattr(order, f"{phase}_at")
    if found is None or at is None:
        return
    await db.execute(
        pg_insert(EtaLog)
        .values(
            order_id=order.id,
            phase=phase,
            predicted_s=found.eta_s,
            low_s=found.low_s,
            high_s=found.high_s,
            at=at,
        )
        .on_conflict_do_nothing(index_elements=["order_id", "phase"])
    )


async def log_delivered(db: AsyncSession, order: Order) -> None:
    await db.execute(
        text(
            "update eta_log set actual_s = greatest(0, round(extract(epoch from"
            " cast(:delivered as timestamptz) - at))) where order_id = :o"
        ),
        {"o": order.id, "delivered": order.delivered_at},
    )


async def mean_abs_error(
    db: AsyncSession, phase: str = "accepted", last: int = 50, demo: bool = True
) -> int | None:
    """Mean absolute error (s) of the last `last` delivered promises for `phase`, on one side of
    the demo partition."""
    found = (
        await db.execute(
            text(
                "select avg(abs(actual_s - predicted_s)) from (select l.actual_s, l.predicted_s"
                " from eta_log l join orders o on o.id = l.order_id where l.phase = :p"
                " and l.actual_s is not null and o.is_demo = :demo order by l.at desc limit :n) t"
            ),
            {"p": phase, "n": last, "demo": demo},
        )
    ).scalar_one()
    return None if found is None else math.floor(float(found))
