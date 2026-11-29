"""Refunds (v2 L5): a paid online order that won't be eaten gets its money back, exactly once.

`request()` runs inside the transaction that rejects / cancels the order (or finds a payment that
arrived after it expired, or an admin's refund): it inserts the one `refunds` row per order
(unique), so a retry or a race can't create a second. Razorpay is called only after that commit,
by `send()`, which first claims the row with a conditional update; a claim that loses does
nothing. If a process dies between Razorpay's answer and our write, the row stays `sending`;
once it is 5 minutes old a retry claims it again, and `razorpay.refund` first asks Razorpay whether
that refund already exists, so the row becomes `processed` instead of a false `failed`. Retries:
an admin's button, and the customer opening the order (any row 5 minutes stale), so a refund cut
off after its commit isn't left `pending` with nobody looking. The ledger's `refund` entry for a
delivered order is written when the refund is `processed`, never for one that didn't happen.
"""

import datetime as dt
import logging
import uuid

from sqlalchemy import or_, select, true, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.core.config import Settings
from app.core.errors import ApiError
from app.models import Order, OrderStatus, PaymentKind, Refund
from app.services import ledger, razorpay

log = logging.getLogger(__name__)
STUCK = dt.timedelta(minutes=5)


def refundable(order: Order) -> bool:
    return order.payment == PaymentKind.razorpay and bool(order.razorpay_payment_id)


async def request(db: AsyncSession, order: Order, reason: str) -> Refund | None:
    """In the caller's transaction. None if there's nothing to refund (cash, or never paid);
    the existing row if one was already requested."""
    if not refundable(order):
        return None
    now = clock.now()
    await db.execute(
        pg_insert(Refund)
        .values(
            id=uuid.uuid4(),
            order_id=order.id,
            amount_paise=order.total_paise,
            reason=reason,
            status="pending",
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=["order_id"])
    )
    return (
        await db.execute(
            select(Refund)
            .where(Refund.order_id == order.id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


async def send(
    db: AsyncSession, settings: Settings, order_id: uuid.UUID, *, stale_only: bool = False
) -> Refund | None:
    """After the request's commit: claim the row, call Razorpay, record the answer. Never raises
    (the order action has already happened); a failure stays `failed` for a retry. `stale_only`:
    the background retry, which leaves alone anything touched in the last 5 minutes."""
    now = clock.now()
    retry = Refund.status.in_(("pending", "failed"))
    if stale_only:
        retry = Refund.status.in_(("pending", "failed", "sending"))
    claimed = (
        await db.execute(
            update(Refund)
            .where(
                Refund.order_id == order_id,
                or_(
                    retry & (Refund.updated_at < now - STUCK if stale_only else true()),
                    (Refund.status == "sending") & (Refund.updated_at < now - STUCK),
                ),
            )
            .values(status="sending", updated_at=now)
            .returning(Refund)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    await db.commit()
    if claimed is None:
        return None
    order = await db.get(Order, order_id)
    assert order is not None and order.razorpay_payment_id  # noqa: S101 - refundable
    try:
        refund_id = await razorpay.refund(
            settings, order.razorpay_payment_id, claimed.amount_paise, receipt=order.number
        )
        status, rid = "processed", refund_id
    except ApiError as exc:
        log.warning("refund for %s failed: %s", order.number, exc.code)
        status, rid = "failed", None
    await db.execute(
        update(Refund)
        .where(Refund.id == claimed.id)
        .values(status=status, razorpay_refund_id=rid, updated_at=clock.now())
    )
    if status == "processed" and order.status == OrderStatus.delivered:
        await ledger.on_refunded(db, order, claimed.amount_paise)  # once: unique per order + kind
    await db.commit()
    return await db.get(Refund, claimed.id, populate_existing=True)


async def failed(db: AsyncSession, razorpay_refund_id: str) -> None:
    """Razorpay's `refund.failed` webhook: a refund it took and then couldn't complete goes back
    to `failed`, so the next retry sends a new one. The caller commits.
    shortcut: a delivered order's ledger `refund` entry stays meanwhile (the retry reuses it)."""
    if razorpay_refund_id:
        await db.execute(
            update(Refund)
            .where(Refund.razorpay_refund_id == razorpay_refund_id)
            .values(status="failed", razorpay_refund_id=None, updated_at=clock.now())
        )
