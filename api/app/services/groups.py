"""Order together (v4, 03 R4-1 / R4-2): one link, many phones, one order.

A group is a shared cart behind `/o/{code}`; `code` is a capability (128 random bits), so the
same 404 answers an unknown and a revoked link, and misses are rate-limited per IP. A browser is
a member through its `pl_grp` cookie (a random token, only its hash is stored), so edits are
scoped to the member's own lines by id, never by display name. The host is the browser that
started it, signed in as the user who did: the host's member row shares the group's id, so a
second browser on the same account (every demo visitor is the one demo customer) is not the host.
Only the host may remove anyone's line, stop sharing or check out.

Every write first runs one conditional `update groups … where status = 'open' and <not expired>`:
that row lock serialises the group's writes against each other and against checkout (which takes
the row `for update`), and it is the "last change" that the 1-h idle expiry counts from. A write
that loses to checkout re-reads the row and answers 409 `checked_out`, so it is either in the
order or refused, never orphaned. Cart lines are rows, changed with one atomic
`insert … on conflict do update set qty = qty + d`, never a read-modify-write of a cart blob.

Expiry is read, never stored: open → 1 h after the last change or 3 h after creation; checked out
→ 24 h after the order closed. Phones render server state: the stream sends the whole view.
"""

import asyncio
import datetime as dt
import hashlib
import secrets
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, literal_column, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app import schemas as s
from app.core import clock
from app.core.db import SessionFactory
from app.core.errors import ApiError, not_found
from app.core.notify import Listener
from app.models import (
    Group,
    GroupEvent,
    GroupItem,
    GroupMember,
    MenuItem,
    Order,
    Restaurant,
    User,
)
from app.models.geo import latlng, make_point
from app.services import orders, views

COOKIE = "pl_grp"
COOKIE_TTL = dt.timedelta(days=2)
IDLE = dt.timedelta(hours=1)
MAX_AGE = dt.timedelta(hours=3)
AFTER_CLOSE = dt.timedelta(hours=24)  # a checked-out link tracks the order until a day after
LOOKUPS_PER_MIN = 120  # per IP, unknown or revoked codes (guessing); and per browser, valid ones
MAX_MEMBERS = 20
MAX_QTY = orders.MAX_QTY  # per member and dish
TICK_S = 1.0
SAFETY_POLL_S = 10.0  # a full re-read even without a change: expiry and opening hours are clocks
PING_EVERY_S = 15


@dataclass(frozen=True)
class Viewer:
    member_id: uuid.UUID | None
    is_host: bool


def new_token() -> str:
    return secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def looks_like_code(code: str) -> bool:
    return len(code) == 22 and all(c.isalnum() or c in "-_" for c in code)


async def by_code(db: AsyncSession, code: str) -> Group | None:
    if not looks_like_code(code):
        return None
    return (
        await db.execute(
            select(Group)
            .where(Group.code == code, Group.revoked_at.is_(None))
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


def closed_at(order: Order | None) -> dt.datetime | None:
    if order is None:
        return None
    return order.delivered_at or order.rejected_at or order.cancelled_at or order.expired_at


def expires_at(g: Group, order: Order | None) -> dt.datetime | None:
    if g.status == "open":
        return min(g.last_change_at + IDLE, g.created_at + MAX_AGE)
    done = closed_at(order)
    return done + AFTER_CLOSE if done else None


def status_of(g: Group, order: Order | None) -> str:
    end = expires_at(g, order)
    if end is not None and clock.now() >= end:
        return "expired"
    return "open" if g.status == "open" else "checked_out"


async def viewer_of(
    db: AsyncSession, g: Group, token: str | None, user: User | uuid.UUID | None
) -> Viewer:
    member = None
    if token:
        member = (
            await db.execute(
                select(GroupMember.id).where(
                    GroupMember.group_id == g.id, GroupMember.token_hash == token_hash(token)
                )
            )
        ).scalar_one_or_none()
    user_id = user.id if isinstance(user, User) else user
    return Viewer(member_id=member, is_host=member == g.id and user_id == g.host_user_id)


def _closed(g: Group, order: Order | None) -> ApiError:
    if g.revoked_at is not None:
        return not_found("This link doesn't work")
    if g.status == "checked_out":
        return ApiError(
            409,
            "checked_out",
            "The host already placed this order",
            {"order_id": str(g.order_id) if g.order_id else None},
        )
    return ApiError(410, "expired", "This group cart expired")


async def touch_open(db: AsyncSession, g: Group) -> None:
    """The row lock every write takes first (see the module doc); 404 / 409 / 410 unless open."""
    now = clock.now()
    ok = (
        await db.execute(
            text(
                "update groups set last_change_at = :now where id = :g and status = 'open'"
                " and revoked_at is null and last_change_at > :idle and created_at > :old"
                " returning id"
            ),
            {"now": now, "g": g.id, "idle": now - IDLE, "old": now - MAX_AGE},
        )
    ).scalar_one_or_none()
    if ok is None:
        await db.refresh(g)
        order = await db.get(Order, g.order_id) if g.order_id else None
        raise _closed(g, order)


async def event(db: AsyncSession, group_id: uuid.UUID, kind: str, payload: dict[str, Any]) -> None:
    """Logged, and the cart's streams are woken at commit (the order streams' channel)."""
    db.add(GroupEvent(group_id=group_id, kind=kind, payload=payload, at=clock.now()))
    await db.execute(text("select pg_notify('platter', :p)"), {"p": f"g:{group_id}"})


async def _dish(db: AsyncSession, g: Group, menu_item_id: uuid.UUID) -> MenuItem:
    item = await db.get(MenuItem, menu_item_id, populate_existing=True)
    if item is None or item.restaurant_id != g.restaurant_id or not item.is_available:
        raise ApiError(
            422, "item_unavailable", "That dish isn't available", {"ids": [str(menu_item_id)]}
        )
    return item


async def create(
    db: AsyncSession,
    user: User,
    restaurant_id: uuid.UUID,
    *,
    address_line: str,
    lat: float,
    lng: float,
    items: list[tuple[uuid.UUID, int]],
    token: str,
) -> Group:
    restaurant = await db.get(Restaurant, restaurant_id)
    if restaurant is None or restaurant.is_sandbox:
        raise not_found("No such restaurant")
    await orders.reachable(db, restaurant, lat, lng)
    now = clock.now()
    g = Group(
        id=uuid.uuid4(),
        code=secrets.token_urlsafe(16),  # 128 bits
        host_user_id=user.id,
        restaurant_id=restaurant.id,
        address_line=address_line.strip()[:200],
        drop_loc=make_point(lat, lng),
        status="open",
        created_at=now,
        last_change_at=now,
    )
    host = GroupMember(
        id=g.id,  # the host's browser (see the module doc)
        group_id=g.id,
        name=views.first_name(user.name)[:40],
        token_hash=token_hash(token),
        created_at=now,
    )
    db.add_all([g, host])
    await db.flush()
    wanted: dict[uuid.UUID, int] = {}
    for item_id, qty in items:
        wanted[item_id] = min(MAX_QTY, wanted.get(item_id, 0) + qty)
    for item_id, qty in wanted.items():
        dish = await _dish(db, g, item_id)
        db.add(
            GroupItem(
                id=uuid.uuid4(),
                group_id=g.id,
                member_id=host.id,
                menu_item_id=dish.id,
                qty=qty,
                created_at=now,
            )
        )
        await event(db, g.id, "item_added", {"member": host.name, "item": dish.name, "qty": qty})
    return g


async def join(db: AsyncSession, g: Group, token: str, name: str) -> uuid.UUID:
    """Once per browser (a reload keeps the same member); names are unique in a group."""
    await touch_open(db, g)
    mine = (
        await db.execute(
            select(GroupMember.id).where(
                GroupMember.group_id == g.id, GroupMember.token_hash == token_hash(token)
            )
        )
    ).scalar_one_or_none()
    if mine is not None:
        return mine
    count = (
        await db.execute(
            select(func.count()).select_from(GroupMember).where(GroupMember.group_id == g.id)
        )
    ).scalar_one()
    if count >= MAX_MEMBERS:
        raise ApiError(409, "group_full", f"A group order takes up to {MAX_MEMBERS} people")
    name = name.strip()[:40]
    taken = (
        await db.execute(
            select(GroupMember.id).where(
                GroupMember.group_id == g.id, func.lower(GroupMember.name) == name.lower()
            )
        )
    ).scalar_one_or_none()
    if taken is not None:  # race-free: joins are serialised by touch_open's row lock
        raise ApiError(409, "name_taken", f"Someone here is already called {name}. Add an initial?")
    member = GroupMember(
        id=uuid.uuid4(),
        group_id=g.id,
        name=name,
        token_hash=token_hash(token),
        created_at=clock.now(),
    )
    db.add(member)
    await event(db, g.id, "joined", {"member": member.name})
    return member.id


async def add(
    db: AsyncSession, g: Group, viewer: Viewer, menu_item_id: uuid.UUID, delta: int
) -> None:
    """`delta` > 0 adds (capped at MAX_QTY a line), < 0 takes away; at 0 the line is gone."""
    if viewer.member_id is None:
        raise ApiError(403, "join_first", "Add your name to join this order first")
    if delta == 0:
        raise ApiError(422, "validation", "Change the quantity by at least one")
    await touch_open(db, g)
    if delta > 0:
        dish = await _dish(db, g, menu_item_id)
        restaurant = await db.get(Restaurant, g.restaurant_id)
        assert restaurant is not None  # noqa: S101 - FK
        await orders.reachable(db, restaurant, *_drop(g))
        ins = pg_insert(GroupItem).values(
            id=uuid.uuid4(),
            group_id=g.id,
            member_id=viewer.member_id,
            menu_item_id=dish.id,
            qty=min(delta, MAX_QTY),
            created_at=clock.now(),
        )
        qty, inserted = (
            await db.execute(
                ins.on_conflict_do_update(
                    index_elements=["group_id", "member_id", "menu_item_id"],
                    set_={"qty": func.least(GroupItem.__table__.c.qty + ins.excluded.qty, MAX_QTY)},
                ).returning(GroupItem.qty, literal_column("(xmax = 0)"))
            )
        ).one()
        kind, name = ("item_added" if inserted else "item_qty"), dish.name
    else:
        row = (
            await db.execute(
                text(
                    "update group_items set qty = qty + :d where group_id = :g and member_id = :m"
                    " and menu_item_id = :i returning id, qty"
                ),
                {"d": delta, "g": g.id, "m": viewer.member_id, "i": menu_item_id},
            )
        ).one_or_none()
        if row is None:
            raise not_found("That dish isn't in your part of the cart")
        qty, kind, name = row.qty, "item_qty", ""
        if qty <= 0:
            await db.execute(text("delete from group_items where id = :id"), {"id": row.id})
            kind = "item_removed"
    payload = {"member_id": str(viewer.member_id), "item": name, "qty": max(qty, 0)}
    await event(db, g.id, kind, payload)


async def remove(db: AsyncSession, g: Group, viewer: Viewer, line_id: uuid.UUID) -> None:
    """Your own line; the host may remove anyone's."""
    await touch_open(db, g)
    line = await db.get(GroupItem, line_id)
    if line is None or line.group_id != g.id:
        raise not_found("That line is already gone")
    if line.member_id != viewer.member_id and not viewer.is_host:
        raise ApiError(403, "not_yours", "Only the person who added it (or the host) can remove it")
    await db.delete(line)
    await event(db, g.id, "item_removed", {"line_id": str(line_id)})


async def revoke(db: AsyncSession, g: Group, viewer: Viewer) -> None:
    """Stop sharing: the host only; afterwards the link is the same 404 as an unknown one."""
    if not viewer.is_host:
        raise ApiError(403, "host_only", "Only the host can stop sharing this link")
    await touch_open(db, g)  # after checkout the link is every member's tracking: keep it
    g.revoked_at = clock.now()
    await event(db, g.id, "revoked", {})


async def menu_changed(db: AsyncSession, restaurant_id: uuid.UUID, kind: str) -> None:
    """The kitchen switched a dish off, closed, or edited its menu: logged on every open group of
    that restaurant (not on expired ones). Phones see it on their next tick (the view reads
    availability live), and checkout refuses a struck line."""
    now = clock.now()
    ids = (
        await db.execute(
            select(Group.id).where(
                Group.restaurant_id == restaurant_id,
                Group.status == "open",
                Group.revoked_at.is_(None),
                Group.last_change_at > now - IDLE,
                Group.created_at > now - MAX_AGE,
            )
        )
    ).scalars()
    for gid in list(ids):
        await event(db, gid, kind, {})


async def checkout_quote(
    db: AsyncSession, g: Group, viewer: Viewer, *, lock: bool = True
) -> orders.Quote:
    """The host's order, priced on the server like any other (one line per member and dish).
    Priced first (OSRM), then, with `lock`, takes the group row `for update`: a write still in
    flight finishes first and is in the order; one that comes after sees `checked_out` (409).
    Nothing is left behind in the cart. A struck line is 409 `items_unavailable { ids }` until
    someone removes it. The caller commits through `checked_out`, or rolls back."""
    if not viewer.is_host:
        raise ApiError(403, "host_only", "Only the host can check out")
    q, shape = await _priced(db, g)
    if not lock:
        return q
    locked = (
        await db.execute(
            select(Group)
            .where(Group.id == g.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    if locked.revoked_at is not None or status_of(locked, None) != "open":
        raise _closed(locked, None)
    if _shape(await lines(db, locked)) != shape:
        q, _ = await _priced(db, locked)  # rare: the cart or a dish moved while we priced it
    return q


def _shape(rows: list[tuple[GroupItem, str, MenuItem]]) -> list[tuple]:
    return [(gi.id, gi.qty, mi.price_paise, mi.is_available) for gi, _, mi in rows]


async def _priced(db: AsyncSession, g: Group) -> tuple[orders.Quote, list[tuple]]:
    if g.revoked_at is not None or status_of(g, None) != "open":
        raise _closed(g, None)
    rows = await lines(db, g)
    if not rows:
        raise ApiError(422, "empty_cart", "The group cart is empty")
    bad = [str(gi.id) for gi, _, mi in rows if not mi.is_available]
    if bad:
        raise ApiError(409, "items_unavailable", "Remove the sold-out dishes first", {"ids": bad})
    shape = _shape(rows)
    cap = MAX_QTY * MAX_MEMBERS  # each member's line is capped; the dish total may be more
    lat, lng = _drop(g)
    q = await orders.quote(
        db, g.restaurant_id, [(mi.id, gi.qty) for gi, _, mi in rows], lat, lng, cap
    )
    q.lines = [orders.QuoteLine(mi, gi.qty, name) for gi, name, mi in rows]
    return q, shape


async def checked_out(db: AsyncSession, g: Group, order: Order) -> None:
    g.status, g.order_id = "checked_out", order.id
    await event(db, g.id, "checked_out", {"order_id": str(order.id)})


def _drop(g: Group) -> tuple[float, float]:
    return latlng(g.drop_loc)


async def lines(db: AsyncSession, g: Group) -> list[tuple[GroupItem, str, MenuItem]]:
    rows = await db.execute(
        select(GroupItem, GroupMember.name, MenuItem)
        .join(GroupMember, GroupMember.id == GroupItem.member_id)
        .join(MenuItem, MenuItem.id == GroupItem.menu_item_id)
        .where(GroupItem.group_id == g.id)
        .order_by(GroupMember.created_at, GroupItem.created_at)
        .execution_options(populate_existing=True)
    )
    return [(gi, name, mi) for gi, name, mi in rows.all()]


async def view(db: AsyncSession, g: Group, viewer: Viewer) -> s.GroupView:
    order = await db.get(Order, g.order_id, populate_existing=True) if g.order_id else None
    status = status_of(g, order)
    restaurant = await db.get(Restaurant, g.restaurant_id)
    host = await db.get(User, g.host_user_id)
    assert restaurant is not None and host is not None  # noqa: S101 - FK
    members = (
        await db.execute(
            select(GroupMember.id, GroupMember.name)
            .where(GroupMember.group_id == g.id)
            .order_by(GroupMember.created_at)
        )
    ).all()
    me = next((m for m in members if m.id == viewer.member_id), None)
    items = [
        s.GroupLine(
            id=str(gi.id),
            member_id=str(gi.member_id),
            member_name=name,
            menu_item_id=str(mi.id),
            name=mi.name,
            price_paise=mi.price_paise,
            qty=gi.qty,
            is_veg=mi.is_veg,
            photo=mi.photo_url,
            available=mi.is_available,
            mine=gi.member_id == viewer.member_id,
        )
        for gi, name, mi in await lines(db, g)
    ]
    return s.GroupView(
        code=g.code,
        status=status,  # type: ignore[arg-type]
        is_host=viewer.is_host,
        host_name=views.first_name(host.name),
        me=s.GroupMe(id=str(me.id), name=me.name) if me else None,
        restaurant=s.GroupRestaurant(
            id=str(restaurant.id),
            slug=restaurant.slug,
            name=restaurant.name,
            area=restaurant.area,
            cover=views.photo(restaurant.cover_url),
            open=orders.is_open(restaurant),
        ),
        members=[m.name for m in members],
        items=items,
        subtotal_paise=sum(i.price_paise * i.qty for i in items if i.available),
        expires_at=expires_at(g, order),
        order=await views.member_order_out(db, order)
        if order is not None and status == "checked_out"
        else None,
        order_id=str(order.id) if order is not None and viewer.is_host else None,
    )


async def stream(
    factory: SessionFactory,
    group_id: uuid.UUID,
    token: str | None,
    user_id: uuid.UUID | None,
    *,
    is_disconnected: Callable[[], Awaitable[bool]],
    lifetime_s: int = 280,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    listener: Listener | None = None,
) -> AsyncIterator[str]:
    """The open cart, live: the whole view, sent when it changed, so a phone always shows server
    state. Every write logs an event, so a tick reads only the log's `max(seq)` and rebuilds the
    view when it moved (or every SAFETY_POLL_S, for expiry and opening hours). With LISTEN the
    loop sleeps until a write's notification; without, that one query runs every second. Ends when
    the cart stops being open; the next connection is the order's stream (routers/groups.py)."""
    yield "retry: 1000\n\n"
    started = time.monotonic()
    last_ping = started
    last, seen, rebuilt = "", -1, 0.0
    waiter = await listener.subscribe(lambda p: p == f"g:{group_id}") if listener else None
    try:
        while True:
            if await is_disconnected():
                return
            if time.monotonic() - started >= lifetime_s:
                yield 'event: reconnect\ndata: {"after_ms":1000}\n\n'
                return
            async with factory() as db:
                seq = (
                    await db.execute(
                        select(func.coalesce(func.max(GroupEvent.seq), 0)).where(
                            GroupEvent.group_id == group_id
                        )
                    )
                ).scalar_one()
                if seq != seen or time.monotonic() - rebuilt >= SAFETY_POLL_S:
                    seen, rebuilt = seq, time.monotonic()
                    g = await db.get(Group, group_id, populate_existing=True)
                    if g is None or g.revoked_at is not None:
                        yield "event: revoked\ndata: {}\n\n"
                        return
                    # Re-read: a phone that joins after opening the stream becomes a member.
                    v = await view(db, g, await viewer_of(db, g, token, user_id))
                    body = v.model_dump_json()
                    if body != last:
                        last = body
                        yield f"id: g{seq}\nevent: group\ndata: {body}\n\n"
                    if v.status != "open":
                        return
            if time.monotonic() - last_ping >= PING_EVERY_S:
                last_ping = time.monotonic()
                yield f'event: ping\ndata: {{"at":"{clock.now().isoformat()}"}}\n\n'
            if waiter is not None and listener is not None and listener.live:
                await waiter.wait(min(SAFETY_POLL_S, PING_EVERY_S))
                await listener.ping()
            else:
                await sleep(TICK_S)
    finally:
        if waiter is not None and listener is not None:
            await listener.unsubscribe(waiter)
