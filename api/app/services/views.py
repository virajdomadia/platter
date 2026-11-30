"""Read models: rows → the shapes in `app.schemas` (06 §D). Each builder is the one place a shape
is assembled, so REST responses and stream payloads can't drift apart."""

import datetime as dt
import uuid

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app import schemas as s
from app.core import clock
from app.models import (
    ACTIVE_STATUSES,
    Group,
    GroupMember,
    LegKind,
    Offer,
    Order,
    OrderEvent,
    OrderItem,
    OrderStatus,
    Rating,
    Refund,
    Restaurant,
    Rider,
    RiderLeg,
    RiderPosition,
    User,
)
from app.models.geo import latlng
from app.services import dispatch, eta, hours, ledger, orders, routing, sim
from app.services.events import STATUS_KINDS

S = OrderStatus
PHOTO_W, PHOTO_H = 640, 480
DOOR_FUZZ_M = 150  # v4: a group member's map never comes closer to the host's door


def photo(url: str | None) -> s.Photo | None:
    return s.Photo(url=url, width=PHOTO_W, height=PHOTO_H) if url else None


def first_name(name: str) -> str:
    return name.split(" ")[0] if name else "Customer"


rider_pay_preview = ledger.rider_pay  # what the job card promises is what the ledger pays


def stack_of(order: Order) -> s.StackOut | None:
    return s.StackOut(stop=order.stack_seq, stops=2) if order.stack_seq else None


def route_out(leg: RiderLeg, customer: bool = False) -> s.RouteOut:
    """`customer`: only this order's own part of a stacked leg (never the other door)."""
    return s.RouteOut(
        order_id=str(leg.order_id),
        leg_id=str(leg.id),
        kind=leg.kind.value,  # type: ignore[arg-type]
        polyline=routing.own_part(leg.polyline, leg.stops) if customer else leg.polyline,
        distance_m=leg.distance_m,
        duration_s=leg.duration_s,
        method=leg.method.value,  # type: ignore[arg-type]
        started_at=leg.started_at,
    )


async def open_leg(db: AsyncSession, order_id: uuid.UUID) -> RiderLeg | None:
    return (
        await db.execute(
            select(RiderLeg)
            .where(RiderLeg.order_id == order_id, RiderLeg.ended_at.is_(None))
            .order_by(RiderLeg.started_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def rider_fix(
    db: AsyncSession, rider: Rider, leg: RiderLeg | None, order_id: uuid.UUID | None
) -> s.RiderFix | None:
    """A rider's position now: computed along the leg for a sim on a job, else the last fix."""
    now = clock.now()
    if rider.is_sim and leg is not None:
        p, heading, _ = sim.position_on_leg(leg, now)
        return s.RiderFix(
            order_id=str(order_id) if order_id else None,
            rider_id=str(rider.id),
            lat=p[0],
            lng=p[1],
            heading=heading,
            speed_mps=round(float(rider.speed_kmh) / 3.6, 2),
            at=now,
        )
    pos = await db.get(RiderPosition, rider.id)
    # A real phone's fix is shown only while it is live: never where someone *was*.
    if pos is None or (not rider.is_sim and pos.recorded_at <= now - dispatch.LIVE_FIX):
        return None
    lat, lng = latlng(pos.loc)
    return s.RiderFix(
        order_id=str(order_id) if order_id else None,
        rider_id=str(rider.id),
        lat=lat,
        lng=lng,
        heading=pos.heading,
        speed_mps=float(pos.speed_mps) if pos.speed_mps is not None else None,
        at=pos.recorded_at,
    )


def hidden_from_customer(leg: RiderLeg | None, fix: s.RiderFix | None) -> bool:
    """A stack's second customer never sees the rider on the way to (or at) the earlier door."""
    return (
        fix is not None
        and leg is not None
        and routing.before_own_part(leg.polyline, leg.stops, [(fix.lat, fix.lng)])[0]
    )


async def eta_for(
    db: AsyncSession,
    order: Order,
    restaurant: Restaurant,
    leg: RiderLeg | None,
    fix: s.RiderFix | None,
) -> s.EtaOut | None:
    position = (fix.lat, fix.lng) if fix else None
    found = await eta.for_order(
        db, order, leg, position, fix.speed_mps if fix else None, clock.now()
    )
    if found is None:
        return None
    return s.EtaOut(**found.as_event(str(order.id)))  # type: ignore[arg-type]


DEMO_NOTE_SHOWN = dt.timedelta(minutes=10)
RATING_PRIOR = 10  # the seeded score counts as ten ratings, so one review can't swing it


def public_rating(r: Restaurant) -> float | None:
    """The seeded score blended with real customers' ratings (demo ratings are never counted)."""
    if r.rating is None and not r.rating_count:
        return None
    prior = RATING_PRIOR if r.rating is not None else 0
    base = float(r.rating or 0) * prior
    return round((base + (r.rating_sum or 0)) / (prior + (r.rating_count or 0)), 1)


def restaurant_card(
    r: Restaurant, *, distance_m: int, drop: tuple[float, float] | None = None
) -> s.RestaurantCard:
    now = clock.now()
    open_now = orders.is_open(r, now)
    too_far = distance_m > orders.RADIUS_M
    road = round(distance_m * routing.LINE_FACTOR)
    ride_s = round(road / (routing.LINE_SPEED_KMH / 3.6))
    lat, lng = latlng(r.loc)
    return s.RestaurantCard(
        id=str(r.id),
        slug=r.slug,
        name=r.name,
        area=r.area,
        cuisines=list(r.cuisines),
        is_veg=r.is_veg,
        cover=photo(r.cover_url),
        rating=public_rating(r),
        prep_min=r.prep_min,
        lat=lat,
        lng=lng,
        distance_m=distance_m,
        eta_s=eta.prep_of(r)[0] + ride_s + orders.HANDOVER_S,
        # The list estimates the fee from straight × 1.3; checkout prices the road (OSRM).
        delivery_fee_paise=orders.delivery_fee_paise(road),
        orderable=open_now and not too_far,
        reason="too_far" if too_far else (None if open_now else "closed"),
        hours_label=hours.label(r.hours, now),
        opens=None if open_now else hours.next_opening(r.hours, now),
    )


async def order_out(db: AsyncSession, order: Order) -> s.OrderOut:
    restaurant = await db.get(Restaurant, order.restaurant_id)
    assert restaurant is not None  # noqa: S101 - FK
    items = (
        (await db.execute(select(OrderItem).where(OrderItem.order_id == order.id))).scalars().all()
    )
    legs = (
        (
            await db.execute(
                select(RiderLeg).where(RiderLeg.order_id == order.id).order_by(RiderLeg.started_at)
            )
        )
        .scalars()
        .all()
    )
    leg = next((lg for lg in reversed(legs) if lg.ended_at is None), None)
    status_events = (
        (
            await db.execute(
                select(OrderEvent)
                .where(OrderEvent.order_id == order.id, OrderEvent.kind.in_(STATUS_KINDS))
                .order_by(OrderEvent.seq)
            )
        )
        .scalars()
        .all()
    )
    seq = (
        await db.execute(
            select(func.coalesce(func.max(OrderEvent.seq), 0)).where(
                OrderEvent.order_id == order.id
            )
        )
    ).scalar_one()
    rider = await db.get(Rider, order.rider_id) if order.rider_id else None
    fix = None
    if rider is not None and order.status in (S.accepted, S.preparing, S.ready, S.picked_up):
        fix = await rider_fix(db, rider, leg, order.id)
    trail_rows = (
        (
            await db.execute(
                text(
                    "select ST_Y(loc::geometry), ST_X(loc::geometry), at from rider_track"
                    " where order_id = :o and rider_id = :r order by at desc limit 400"
                ),
                {"o": order.id, "r": order.rider_id},
            )
        ).all()
        if rider
        else []
    )
    # A stack's second customer: no trail on the stretch to the earlier door either.
    stacked = next((lg for lg in legs if lg.stops), None)
    points = [(float(a), float(b), at) for a, b, at in reversed(trail_rows)]
    hide = (
        routing.before_own_part(stacked.polyline, stacked.stops, [p[:2] for p in points])
        if stacked
        else [False] * len(points)
    )
    trail = [
        [a, b]
        for (a, b, at), h in zip(points, hide, strict=True)
        if not (h and stacked and at >= stacked.started_at)
    ]
    rlat, rlng = latlng(restaurant.loc)
    dlat, dlng = latlng(order.drop_loc)
    timestamps = {
        st.value: getattr(order, f"{st.value}_at")
        for st in S
        if st != S.pending_payment and getattr(order, f"{st.value}_at") is not None
    }
    return s.OrderOut(
        id=str(order.id),
        number=order.number,
        status=order.status.value,  # type: ignore[arg-type]
        payment=order.payment.value,  # type: ignore[arg-type]
        restaurant=s.OrderRestaurant(
            id=str(restaurant.id),
            slug=restaurant.slug,
            name=restaurant.name,
            area=restaurant.area,
            address=restaurant.address,
            lat=rlat,
            lng=rlng,
            cover=photo(restaurant.cover_url),
        ),
        drop=s.Drop(line=order.address_line, lat=dlat, lng=dlng),
        items=[
            s.OrderItemOut(
                name=i.name,
                price_paise=i.price_paise,
                qty=i.qty,
                is_veg=i.is_veg,
                member_name=i.member_name,
            )
            for i in items
        ],
        totals=s.Totals(
            subtotal_paise=order.subtotal_paise,
            delivery_fee_paise=order.delivery_fee_paise,
            platform_fee_paise=order.platform_fee_paise,
            total_paise=order.total_paise,
            distance_m=order.distance_m,
        ),
        note=order.note,
        reject_reason=order.reject_reason,
        rider=s.RiderPublic(
            id=str(rider.id),
            name=rider.name,
            vehicle=rider.vehicle,
            phone_masked=dispatch.mask_phone(rider.phone),
        )
        if rider
        else None,
        rider_position=None if hidden_from_customer(leg, fix) else fix,
        legs=[
            route_out(lg, customer=True)
            for lg in legs
            if lg.ended_at is None or lg.kind == LegKind.to_customer
        ],
        trail=trail,
        eta=await eta_for(db, order, restaurant, leg, fix),
        events=[
            s.StatusEventOut(
                order_id=str(order.id),
                status=e.kind,  # type: ignore[arg-type]
                at=e.at,
                reason=e.payload.get("reason"),
            )
            for e in status_events
        ],
        timestamps=timestamps,
        created_at=order.created_at,
        seq=int(seq),
        offer_attempts=await offer_attempts(db, order.id),
        rating=await rating_of(db, order.id),
        refund=await refund_of(db, order.id),
        stack=stack_of(order)
        if order.status in (S.accepted, S.preparing, S.ready, S.picked_up)
        else None,
        group=await group_of(db, order),
    )


async def group_of(db: AsyncSession, order: Order) -> s.OrderGroup | None:
    if order.group_id is None:
        return None
    g = await db.get(Group, order.group_id)
    if g is None:
        return None
    names = await db.execute(
        select(GroupMember.name)
        .where(GroupMember.group_id == g.id)
        .order_by(GroupMember.created_at)
    )
    return s.OrderGroup(code=g.code, members=list(names.scalars()))


async def member_order_out(db: AsyncSession, order: Order) -> s.MemberOrderOut:
    """v4: what a group member may see; every field `MemberOrderOut` doesn't declare is dropped.
    The link can be forwarded, so never the host's door: the pin is rounded to ~100 m, the map
    shows nothing within DOOR_FUZZ_M of it, and a closed order has no map at all."""
    out = s.MemberOrderOut.model_validate((await order_out(db, order)).model_dump())
    door = latlng(order.drop_loc)
    out.drop = s.MemberDrop(lat=round(door[0], 3), lng=round(door[1], 3))
    if order.status not in ACTIVE_STATUSES:
        out.legs, out.trail, out.rider_position = [], [], None
        return out
    for leg in out.legs:
        leg.polyline = away_from_door(leg.polyline, door)
    out.trail = [p for p in out.trail if routing.haversine((p[0], p[1]), door) > DOOR_FUZZ_M]
    pos = out.rider_position
    if pos is not None and routing.haversine((pos.lat, pos.lng), door) <= DOOR_FUZZ_M:
        out.rider_position = None
    return out


def away_from_door(polyline: str, door: tuple[float, float]) -> str:
    return routing.encode(
        [p for p in routing.decode(polyline) if routing.haversine(p, door) > DOOR_FUZZ_M]
    )


async def refund_of(db: AsyncSession, order_id: uuid.UUID) -> s.RefundOut | None:
    r = (
        await db.execute(
            select(Refund)
            .where(Refund.order_id == order_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    return s.RefundOut(status=r.status, amount_paise=r.amount_paise) if r else None  # type: ignore[arg-type]


async def rating_of(db: AsyncSession, order_id: uuid.UUID) -> s.RatingOut | None:
    r = (await db.execute(select(Rating).where(Rating.order_id == order_id))).scalar_one_or_none()
    if r is None:
        return None
    # The demo customer is shared: a visitor's note is shown back to them for a few minutes, never
    # to the next visitor opening past orders (review 2026-11-29 L3).
    line = None if r.is_demo and r.created_at < clock.now() - DEMO_NOTE_SHOWN else r.line
    return s.RatingOut(restaurant_stars=r.restaurant_stars, rider_stars=r.rider_stars, line=line)


async def order_card(db: AsyncSession, order: Order) -> s.OrderCard:
    restaurant = await db.get(Restaurant, order.restaurant_id)
    assert restaurant is not None  # noqa: S101
    items = (
        (await db.execute(select(OrderItem).where(OrderItem.order_id == order.id))).scalars().all()
    )
    return s.OrderCard(
        id=str(order.id),
        number=order.number,
        status=order.status.value,  # type: ignore[arg-type]
        restaurant_name=restaurant.name,
        restaurant_slug=restaurant.slug,
        cover=photo(restaurant.cover_url),
        items_summary=", ".join(f"{i.qty} × {i.name}" for i in items),
        total_paise=order.total_paise,
        created_at=order.created_at,
    )


def leg_phase(order: Order, leg: RiderLeg | None) -> str:
    if order.status == S.picked_up:
        return "to_customer"
    if leg is not None and leg.arrived_at is None and leg.kind == LegKind.to_restaurant:
        return "to_restaurant"
    return "waiting"


async def ticket(db: AsyncSession, order: Order) -> s.Ticket:
    customer = await db.get(User, order.user_id)
    items = (
        (await db.execute(select(OrderItem).where(OrderItem.order_id == order.id))).scalars().all()
    )
    rider_info = None
    if order.rider_id:
        rider = await db.get(Rider, order.rider_id)
        assert rider is not None  # noqa: S101
        leg = await open_leg(db, order.id)
        fix = await rider_fix(db, rider, leg, order.id)
        restaurant = await db.get(Restaurant, order.restaurant_id)
        assert restaurant is not None  # noqa: S101
        distance = None
        eta_s = None
        phase = leg_phase(order, leg)
        if fix is not None:
            distance = round(routing.haversine((fix.lat, fix.lng), latlng(restaurant.loc)))
        if leg is not None and phase == "to_restaurant":
            remaining = eta.remaining_on_leg(leg, (fix.lat, fix.lng) if fix else None)
            spd = eta.speed_mps(
                rider.is_sim, float(rider.speed_kmh), fix.speed_mps if fix else None
            )
            eta_s = round(remaining / spd)
        rider_info = s.TicketRider(name=rider.name, distance_m=distance, eta_s=eta_s, phase=phase)  # type: ignore[arg-type]
    placed = order.placed_at or order.created_at
    return s.Ticket(
        id=str(order.id),
        number=order.number,
        status=order.status.value,  # type: ignore[arg-type]
        placed_at=placed,
        age_s=max(0, int((clock.now() - placed).total_seconds())),
        customer_first_name=first_name(customer.name if customer else ""),
        payment=order.payment.value,  # type: ignore[arg-type]
        note=order.note,
        items=[s.TicketItem(name=i.name, qty=i.qty, is_veg=i.is_veg) for i in items],
        total_paise=order.total_paise,
        rider=rider_info,
    )


async def job(db: AsyncSession, order: Order) -> s.Job:
    restaurant = await db.get(Restaurant, order.restaurant_id)
    customer = await db.get(User, order.user_id)
    assert restaurant is not None and customer is not None  # noqa: S101
    items = (
        (await db.execute(select(OrderItem).where(OrderItem.order_id == order.id))).scalars().all()
    )
    leg = await open_leg(db, order.id)
    rlat, rlng = latlng(restaurant.loc)
    dlat, dlng = latlng(order.drop_loc)
    return s.Job(
        order_id=str(order.id),
        number=order.number,
        status=order.status.value,  # type: ignore[arg-type]
        phase=leg_phase(order, leg),  # type: ignore[arg-type]
        restaurant=s.JobPlace(name=restaurant.name, line=restaurant.address, lat=rlat, lng=rlng),
        drop=s.JobPlace(
            name=first_name(customer.name), line=order.address_line, lat=dlat, lng=dlng
        ),
        customer_first_name=first_name(customer.name),
        items=[s.TicketItem(name=i.name, qty=i.qty, is_veg=i.is_veg) for i in items],
        items_count=sum(i.qty for i in items),
        payment=order.payment.value,  # type: ignore[arg-type]
        total_paise=order.total_paise,
        note=order.note,
        leg=route_out(leg) if leg else None,
        pay_preview_paise=rider_pay_preview(order.distance_m),
        stack=stack_of(order),
    )


async def offer_attempts(db: AsyncSession, order_id: uuid.UUID) -> int:
    return int(
        (
            await db.execute(
                select(func.count()).select_from(Offer).where(Offer.order_id == order_id)
            )
        ).scalar_one()
    )


async def rider_offer(db: AsyncSession, rider: Rider) -> s.RiderOffer | None:
    """The offer on this rider's screen, if one is still out (an expired one is never shown)."""
    now = clock.now()
    f = (
        await db.execute(
            select(Offer)
            .where(Offer.rider_id == rider.id, Offer.state == "sent", Offer.expires_at > now)
            .limit(1)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if f is None:
        return None
    order = await db.get(Order, f.order_id)
    assert order is not None  # noqa: S101 - FK
    left = max(0, round((f.expires_at - now).total_seconds()))
    return s.RiderOffer(
        id=str(f.id), expires_at=f.expires_at, expires_in_s=left, job=await job(db, order)
    )


def seconds_since(at: dt.datetime | None) -> int | None:
    return None if at is None else max(0, int((clock.now() - at).total_seconds()))


async def max_seq(db: AsyncSession) -> int:
    return int((await db.execute(select(func.coalesce(func.max(OrderEvent.seq), 0)))).scalar_one())
