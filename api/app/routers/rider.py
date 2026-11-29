"""The rider app 🛵 (06 §C): my job, GPS uplink, picked up / delivered, my stream."""

import datetime as dt
import uuid
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app import schemas as s
from app.core import clock
from app.core.config import Settings, current_settings
from app.core.db import get_session
from app.core.errors import ApiError, not_found
from app.models import (
    ACTIVE_STATUSES,
    LegKind,
    Offer,
    Order,
    OrderStatus,
    Restaurant,
    Rider,
    RiderLeg,
    RiderOp,
    RiderPosition,
    RiderStatus,
)
from app.models.geo import latlng
from app.routers import sse
from app.services import auth, demo, dispatch, ledger, limits, orders, routing, sim, views
from app.services import stream as stream_service
from app.services.events import Actor

router = APIRouter(prefix="/rider", tags=["rider"])
S = OrderStatus
IST = ZoneInfo("Asia/Kolkata")
JUMP_M = 200
JUMP_WINDOW = dt.timedelta(seconds=3)
ARRIVED_M = 60
CLOCK_SKEW = dt.timedelta(seconds=30)


async def current_jobs(db: AsyncSession, rider: Rider) -> list[Order]:
    """Every order on board, in drop order (v3: two when stacked)."""
    return list(
        (
            await db.execute(
                select(Order)
                .where(Order.rider_id == rider.id, Order.status.in_(ACTIVE_STATUSES))
                .order_by(Order.stack_seq, Order.accepted_at)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )


async def current_job(db: AsyncSession, rider: Rider) -> Order | None:
    jobs = await current_jobs(db, rider)
    return jobs[0] if jobs else None


async def rider_me(db: AsyncSession, rider: Rider) -> s.RiderMe:
    jobs = [await views.job(db, o) for o in await current_jobs(db, rider)]
    start = clock.now().astimezone(IST).replace(hour=0, minute=0, second=0, microsecond=0)
    done = (
        (
            await db.execute(
                select(Order.distance_m).where(
                    Order.rider_id == rider.id, Order.delivered_at >= start
                )
            )
        )
        .scalars()
        .all()
    )
    pos = await db.get(RiderPosition, rider.id, populate_existing=True)
    await db.refresh(rider)
    return s.RiderMe(
        rider=s.RiderSelf(
            id=str(rider.id), name=rider.name, vehicle=rider.vehicle, status=rider.status.value
        ),
        job=jobs[0] if jobs else None,
        jobs=jobs,
        today=s.RiderToday(
            deliveries=len(done), pay_paise=sum(views.rider_pay_preview(d) for d in done)
        ),
        last_fix_s=views.seconds_since(pos.recorded_at) if pos else None,
        seq=await views.max_seq(db),
        offer=await views.rider_offer(db, rider),
    )


@router.get("/me", response_model=s.RiderMe)
async def me(
    who: auth.RiderUser = Depends(auth.require_rider), db: AsyncSession = Depends(get_session)
) -> s.RiderMe:
    jobs = await current_jobs(db, who.rider)
    offered = (
        await db.execute(
            select(Offer.order_id).where(Offer.rider_id == who.rider.id, Offer.state == "sent")
        )
    ).scalars()
    ids = [j.id for j in jobs]
    ids += [i for i in offered if i not in ids]
    if ids:
        await sim.advance(db, order_ids=ids)
        await db.commit()
    return await rider_me(db, who.rider)


async def _limit(request: Request, db: AsyncSession, settings: Settings) -> None:
    await limits.hit(db, f"rider:{limits.client_ip(request, settings)}", 60)


@router.post("/status", response_model=s.RiderMe)
async def set_status(
    body: s.RiderStatusIn,
    request: Request,
    who: auth.RiderUser = Depends(auth.require_rider),
    db: AsyncSession = Depends(get_session),
    settings: Settings = Depends(current_settings),
) -> s.RiderMe:
    """Online (`available`) / offline. Offline riders get no offers; finish the job first."""
    await _limit(request, db, settings)
    rider = await dispatch.set_status(db, who.rider.id, RiderStatus(body.status))
    await db.commit()
    return await rider_me(db, rider)


async def _answer(
    request: Request,
    offer_id: uuid.UUID,
    to: str,
    who: auth.RiderUser,
    db: AsyncSession,
    settings: Settings,
) -> s.Job | None:
    await _limit(request, db, settings)
    actor = Actor("rider", user_id=who.user.id, rider_id=who.rider.id)
    order = await dispatch.answer(db, offer_id, who.rider.id, to, actor)
    await db.commit()
    return await views.job(db, order) if to == "accepted" else None


@router.post("/offers/{offer_id}/accept", response_model=s.Job | None)
async def accept_offer(
    offer_id: uuid.UUID,
    request: Request,
    who: auth.RiderUser = Depends(auth.require_rider),
    db: AsyncSession = Depends(get_session),
    settings: Settings = Depends(current_settings),
) -> s.Job | None:
    """409 `offer_expired` after the 30 s, `offer_taken` if it was already answered."""
    return await _answer(request, offer_id, "accepted", who, db, settings)


@router.post("/offers/{offer_id}/decline", response_model=s.Job | None)
async def decline_offer(
    offer_id: uuid.UUID,
    request: Request,
    who: auth.RiderUser = Depends(auth.require_rider),
    db: AsyncSession = Depends(get_session),
    settings: Settings = Depends(current_settings),
) -> s.Job | None:
    return await _answer(request, offer_id, "declined", who, db, settings)


@router.post("/demo-offer", response_model=s.RiderMe)
async def demo_offer(
    request: Request,
    who: auth.RiderUser = Depends(auth.require_rider),
    db: AsyncSession = Depends(get_session),
    settings: Settings = Depends(current_settings),
) -> s.RiderMe:
    """Demo phone only: ring a sample offer now (real dispatch needs a live GPS fix, which a
    desktop browser often can't give). 409 while on a job, offline, or with an offer showing."""
    if not who.user.is_demo:
        raise not_found("No such action")
    await limits.hit(db, f"demo-offer:{limits.client_ip(request, settings)}", 10)
    rider = (
        await db.execute(select(Rider).where(Rider.id == who.rider.id).with_for_update())
    ).scalar_one()
    if rider.status != RiderStatus.available:
        busy = rider.status == RiderStatus.busy
        raise ApiError(
            409,
            "rider_busy" if busy else "rider_offline",
            "Finish your current job first" if busy else "Switch Taking jobs on first",
        )
    open_offer = await db.execute(
        select(Offer.id).where(Offer.rider_id == rider.id, Offer.state == "sent")
    )
    if open_offer.first() is None and await demo.offer_sample(db, rider) is None:
        raise ApiError(409, "no_kitchen", "No kitchen near you is open right now")
    await db.commit()
    return await rider_me(db, rider)


@router.post("/position", status_code=204)
async def position(
    body: s.PositionIn,
    who: auth.RiderUser = Depends(auth.require_rider),
    db: AsyncSession = Depends(get_session),
) -> Response:
    """`recorded_at` is server time; the phone's `at` only orders fixes from the same phone. A fix
    more than 200 m from the previous one within 3 s is a GPS jump and is dropped."""
    rider = who.rider
    now = clock.now()
    # A phone clock set in the future can't freeze the shared demo phone's later fixes out.
    at = min(body.at, now + CLOCK_SKEW)
    prev = await db.get(RiderPosition, rider.id)
    if prev is not None:
        if prev.client_at is not None and at <= prev.client_at:
            return Response(status_code=204, headers={"X-Ignored": "stale"})
        moved = routing.haversine(latlng(prev.loc), (body.lat, body.lng))
        if now - prev.recorded_at < JUMP_WINDOW and moved > JUMP_M:
            return Response(status_code=204, headers={"X-Ignored": "jump"})
    jobs = [j for j in await current_jobs(db, rider) if j.status != S.placed]
    heading = round(body.heading) % 360 if body.heading is not None else None
    for i, job in enumerate(jobs or [None]):  # every order on board keeps its own trail
        await sim.upsert_position(
            db,
            rider.id,
            (body.lat, body.lng),
            heading,
            body.speed_mps,
            order_id=job.id if job else None,
            client_at=at,
            track_only=i > 0,
            source=body.source,
        )
    # A real rider who reaches the kitchen is "at the door" on the board.
    legs = (
        await db.execute(
            select(RiderLeg).where(
                RiderLeg.order_id.in_([j.id for j in jobs]),
                RiderLeg.ended_at.is_(None),
                RiderLeg.kind == LegKind.to_restaurant,
                RiderLeg.arrived_at.is_(None),
            )
        )
    ).scalars()
    for leg in list(legs):
        job = next(j for j in jobs if j.id == leg.order_id)
        restaurant = await db.get(Restaurant, job.restaurant_id)
        if restaurant is not None:
            if routing.haversine(latlng(restaurant.loc), (body.lat, body.lng)) <= ARRIVED_M:
                leg.arrived_at = now
    await db.commit()
    return Response(status_code=204)


@router.post("/orders/{order_id}/transition", response_model=s.Job | None)
async def transition(
    order_id: uuid.UUID,
    body: s.RiderTransitionIn,
    who: auth.RiderUser = Depends(auth.require_rider),
    db: AsyncSession = Depends(get_session),
    idempotency_key: str | None = Header(default=None, min_length=8, max_length=100),
) -> Any:
    """Picked up (only once the kitchen marked it ready) / Delivered. Returns the next job, if a
    waiting order was handed to this rider on delivery.

    v3 `Idempotency-Key` (the offline queue's replays): the first request with a key writes a
    `rider_ops` row with its answer in the transition's own transaction; the same key again gets
    that answer back with no second transition or event. A key is one tap: reused for another
    order or step it is a 422. A tap made stale by a reassign is a 409 `reassigned`."""
    rider = who.rider
    if idempotency_key is not None:
        # One replay at a time per key, so two copies of a tap can't both get past the lookup.
        await db.execute(
            text("select pg_advisory_xact_lock(hashtext(:k))"), {"k": f"rider-op:{idempotency_key}"}
        )
        seen = await db.get(RiderOp, idempotency_key)
        if seen is not None:
            if (seen.rider_id, seen.order_id, seen.to_status) != (rider.id, order_id, body.to):
                raise ApiError(
                    422, "idempotency_key_reused", "This key was already used for another tap"
                )
            stored = seen.response
            await db.rollback()  # ends the read (and the key's lock) before answering
            return stored
    order = await db.get(Order, order_id)
    if order is None or order.rider_id != rider.id:
        was_mine = (
            order is not None
            and (
                await db.execute(
                    select(RiderLeg.id).where(
                        RiderLeg.order_id == order_id, RiderLeg.rider_id == rider.id
                    )
                )
            ).first()
        )
        if was_mine:
            raise ApiError(409, "reassigned", "This order was handed to another rider")
        # Its own code: the offline queue drops this tap, but keeps its taps on a lapsed
        # session (which is a plain `not_found` from require_rider).
        raise ApiError(404, "no_such_job", "No such job")
    await sim.advance(db, order_ids=[order_id])
    actor = Actor("rider", user_id=who.user.id, rider_id=rider.id)
    await orders.transition(db, order_id, OrderStatus(body.to), actor)
    await db.flush()
    nxt = await current_job(db, rider)
    out = (await views.job(db, nxt)).model_dump(mode="json") if nxt else None
    if idempotency_key is not None:
        db.add(
            RiderOp(
                idempotency_key=idempotency_key,
                rider_id=rider.id,
                order_id=order_id,
                to_status=body.to,
                response=out,
                created_at=clock.now(),
            )
        )
    await db.commit()
    return out


@router.get("/earnings", response_model=s.Earnings)
async def earnings(
    who: auth.RiderUser = Depends(auth.require_rider), db: AsyncSession = Depends(get_session)
) -> s.Earnings:
    """₹30 + ₹8 per km for every drop, and what has been paid out."""
    return await ledger.earnings(db, ledger.rider_account(who.rider.id), who.user.is_demo)


@router.get("/events", response_class=StreamingResponse)
async def events(
    request: Request,
    since: str | None = Query(default=None),
    who: auth.RiderUser = Depends(auth.require_rider),
    db: AsyncSession = Depends(get_session),
) -> StreamingResponse:
    rider_id = who.rider.id
    return await sse.respond(request, db, stream_service.Scope("rider", rider_id), since)
