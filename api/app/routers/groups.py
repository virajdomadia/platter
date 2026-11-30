"""Order together (06 §C v4): `/groups/{code}` — no account needed to join; the host's session
for the host's browser, the host's controls. A bad code counts against a per-IP limit (guessing);
a good one against a per-browser one, so a whole office on one address can order together."""

import uuid

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app import schemas as s
from app.core import notify
from app.core.config import Settings, current_settings
from app.core.db import get_session, session_factory
from app.core.errors import ApiError, not_found
from app.models import Group, Order, PaymentKind, User
from app.models.geo import latlng
from app.routers import orders as orders_router
from app.routers import sse
from app.services import auth, groups, limits, orders, sim
from app.services import stream as stream_service
from app.services.events import Actor

router = APIRouter(prefix="/groups", tags=["groups"])


async def found(
    code: str,
    request: Request,
    db: AsyncSession = Depends(get_session),
    settings: Settings = Depends(current_settings),
) -> Group:
    """Unknown and revoked links get the same 404 and trip the per-IP limit; a found one counts
    per browser (its member cookie, else its address)."""
    ip = limits.client_ip(request, settings)
    g = await groups.by_code(db, code)
    if g is None:
        await limits.hit(db, f"group:{ip}", groups.LOOKUPS_PER_MIN)
        raise not_found("This link doesn't work")
    who = request.cookies.get(groups.COOKIE)
    key = f"group-hit:{auth.hash_token(who)[:16]}" if who else f"group-hit:{ip}"
    await limits.hit(db, key, groups.LOOKUPS_PER_MIN)
    return g


async def viewer(
    request: Request,
    g: Group = Depends(found),
    user: User | None = Depends(auth.current_user),
    db: AsyncSession = Depends(get_session),
) -> groups.Viewer:
    return await groups.viewer_of(db, g, request.cookies.get(groups.COOKIE), user)


def _token(request: Request, response: Response, settings: Settings) -> str:
    """This browser's member token (one for all its groups), set on first use."""
    token = request.cookies.get(groups.COOKIE) or groups.new_token()
    response.set_cookie(
        groups.COOKIE,
        token,
        max_age=int(groups.COOKIE_TTL.total_seconds()),
        path="/",
        httponly=True,
        samesite="lax",
        secure=settings.secure_cookies,
    )
    return token


def _id(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise ApiError(422, "item_unavailable", "Unknown dish", {"ids": [value]}) from exc


@router.post("", response_model=s.GroupView, status_code=201)
async def create(
    body: s.GroupIn,
    request: Request,
    response: Response,
    user: User = Depends(auth.require_user),
    db: AsyncSession = Depends(get_session),
    settings: Settings = Depends(current_settings),
) -> s.GroupView:
    # Every demo visitor is the one demo customer: count them per address, not as one.
    who = limits.client_ip(request, settings) if user.is_demo else user.id
    await limits.hit(db, f"group-new:{who}", 10)
    try:
        restaurant_id = uuid.UUID(body.restaurant_id)
    except ValueError as exc:
        raise not_found("No such restaurant") from exc
    token = _token(request, response, settings)
    g = await groups.create(
        db,
        user,
        restaurant_id,
        address_line=body.address_line,
        lat=body.lat,
        lng=body.lng,
        items=[(_id(line.id), line.qty) for line in body.items],
        token=token,
    )
    await db.commit()
    return await groups.view(db, g, await groups.viewer_of(db, g, token, user))


@router.get("/{code}", response_model=s.GroupView)
async def read(
    request: Request,
    response: Response,
    g: Group = Depends(found),
    who: groups.Viewer = Depends(viewer),
    db: AsyncSession = Depends(get_session),
    settings: Settings = Depends(current_settings),
) -> s.GroupView:
    # The browser's token from its first look, so the stream it opens next already carries the
    # cookie its join will use (it then becomes a member mid-stream).
    _token(request, response, settings)
    if g.order_id is not None:  # the lazy simulation catches up, as on the order page
        await sim.advance(db, order_ids=[g.order_id])
        await db.commit()
    return await groups.view(db, g, who)


@router.post("/{code}/quote", response_model=s.QuoteOut)
async def quote(
    g: Group = Depends(found),
    who: groups.Viewer = Depends(viewer),
    db: AsyncSession = Depends(get_session),
) -> s.QuoteOut:
    """The host's checkout total (nothing is held: checkout prices it again)."""
    q = await groups.checkout_quote(db, g, who, lock=False)
    return orders_router.quote_out(q)


@router.post("/{code}/checkout", response_model=s.OrderStart, status_code=201)
async def checkout(
    body: s.GroupCheckoutIn,
    g: Group = Depends(found),
    who: groups.Viewer = Depends(viewer),
    user: User | None = Depends(auth.current_user),
    db: AsyncSession = Depends(get_session),
    settings: Settings = Depends(current_settings),
) -> s.OrderStart:
    """Host only (403); one order for the whole cart, however many times it is tapped."""
    payment = PaymentKind(body.payment)
    if payment == PaymentKind.razorpay and not settings.razorpay_enabled:
        raise ApiError(
            503, "payments_off", "Online payment is switched off: choose cash on delivery"
        )
    q = await groups.checkout_quote(db, g, who)
    assert user is not None  # noqa: S101 - is_host needs the host's session
    orders_router.same_price(q, body.expected_total_paise)
    lat, lng = latlng(g.drop_loc)
    order = await orders.create(
        db,
        user.id,
        q,
        lat=lat,
        lng=lng,
        address_line=g.address_line,
        payment=payment,
        note=body.note,
        actor=Actor("customer", user_id=user.id),
        group_id=g.id,
    )
    await groups.checked_out(db, g, order)
    return await orders_router.start(db, settings, order, q, user)


@router.post("/{code}/join", response_model=s.GroupView)
async def join(
    body: s.JoinIn,
    request: Request,
    response: Response,
    g: Group = Depends(found),
    user: User | None = Depends(auth.current_user),
    db: AsyncSession = Depends(get_session),
    settings: Settings = Depends(current_settings),
) -> s.GroupView:
    token = _token(request, response, settings)
    await groups.join(db, g, token, body.name)
    await db.commit()
    return await groups.view(db, g, await groups.viewer_of(db, g, token, user))


@router.post("/{code}/items", response_model=s.GroupView)
async def add_item(
    body: s.GroupItemIn,
    g: Group = Depends(found),
    who: groups.Viewer = Depends(viewer),
    db: AsyncSession = Depends(get_session),
) -> s.GroupView:
    """Adds under the member from the cookie; 422 unavailable, 410 expired, 409 checked out."""
    await groups.add(db, g, who, _id(body.menu_item_id), body.qty_delta)
    await db.commit()
    return await groups.view(db, g, who)


@router.delete("/{code}/items/{line_id}", response_model=s.GroupView)
async def remove_item(
    line_id: uuid.UUID,
    g: Group = Depends(found),
    who: groups.Viewer = Depends(viewer),
    db: AsyncSession = Depends(get_session),
) -> s.GroupView:
    """Your own line, or anyone's for the host; else 403."""
    await groups.remove(db, g, who, line_id)
    await db.commit()
    return await groups.view(db, g, who)


@router.delete("/{code}", status_code=204)
async def stop_sharing(
    g: Group = Depends(found),
    who: groups.Viewer = Depends(viewer),
    db: AsyncSession = Depends(get_session),
) -> None:
    await groups.revoke(db, g, who)
    await db.commit()


@router.get("/{code}/events", response_class=StreamingResponse)
async def events(
    request: Request,
    since: str | None = Query(default=None),
    g: Group = Depends(found),
    user: User | None = Depends(auth.current_user),
    db: AsyncSession = Depends(get_session),
) -> StreamingResponse:
    """The open cart's stream (the whole view whenever it changes); after checkout, the order's
    own stream as a member sees it (a `g…` Last-Event-ID isn't an order cursor, so it starts with
    a snapshot)."""
    if g.status == "checked_out":
        order = await db.get(Order, g.order_id) if g.order_id else None
        if order is None or groups.status_of(g, order) == "expired":
            raise ApiError(410, "expired", "This order's tracking link has expired")
        return await sse.respond(request, db, stream_service.Scope("member", order.id), since)
    await sse.limit_opens(request, db, "group")
    await db.close()
    body = groups.stream(
        session_factory(request.app),
        g.id,
        request.cookies.get(groups.COOKIE),
        user.id if user else None,
        is_disconnected=request.is_disconnected,
        lifetime_s=request.app.state.settings.stream_lifetime_s,
        listener=notify.for_app(request.app),
    )
    return StreamingResponse(body, media_type="text/event-stream", headers=sse.HEADERS)
