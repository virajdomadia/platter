"""04 §12 test_mark_paid: verify-then-webhook and webhook-then-verify → exactly one `placed`;
a replayed webhook is a no-op; an unpaid order expires at 15 min and never reaches the board."""

import hashlib
import hmac
import json

import pytest
from sqlalchemy import func, select

from app.core import clock
from app.models import Order, OrderEvent
from app.services import razorpay
from tests.conftest import KORAMANGALA_5TH, item_ids, login, restaurant

pytestmark = pytest.mark.db


CAPTURED: list[tuple[str, int]] = []
RELEASED: list[str] = []  # payments handed back to Razorpay (voided, or refunded if captured)
REFUNDED: list[str] = []


@pytest.fixture(autouse=True)
def fake_razorpay(monkeypatch: pytest.MonkeyPatch) -> None:
    counter = iter(range(1, 1000))
    CAPTURED.clear()
    RELEASED.clear()
    REFUNDED.clear()

    async def release(settings, payment_id, amount_paise, *, receipt):  # type: ignore[no-untyped-def]
        RELEASED.append(payment_id)
        return "authorized"

    async def refund(settings, payment_id, amount_paise, *, receipt):  # type: ignore[no-untyped-def]
        REFUNDED.append(payment_id)
        return f"rfnd_{payment_id}"

    monkeypatch.setattr(razorpay, "release", release)
    monkeypatch.setattr(razorpay, "refund", refund)

    async def create_order(settings, *, amount_paise, receipt):  # type: ignore[no-untyped-def]
        return f"order_test_{next(counter)}"

    async def capture(settings, payment_id, amount_paise):  # type: ignore[no-untyped-def]
        CAPTURED.append((payment_id, amount_paise))

    monkeypatch.setattr(razorpay, "create_order", create_order)
    monkeypatch.setattr(razorpay, "capture", capture)


async def start(world, client):  # type: ignore[no-untyped-def]
    await login(client, world, "ananya@platter.demo")
    r = await restaurant(world, "dosa-camp")
    ids = await item_ids(world, r)
    res = await client.post(
        "/orders",
        json={
            "restaurant_id": str(r.id),
            "items": [{"id": str(i), "qty": 1} for i in ids],
            "address": {"lat": KORAMANGALA_5TH[0], "lng": KORAMANGALA_5TH[1]},
            "address_line": "1st Cross",
            "payment": "razorpay",
        },
    )
    assert res.status_code == 201, res.text
    data = res.json()
    assert data["order"]["status"] == "pending_payment"
    assert data["razorpay"]["key_id"] == "rzp_test_key"
    assert data["razorpay"]["amount_paise"] == data["order"]["totals"]["total_paise"]
    return data


def signature(order_id: str, payment_id: str) -> str:
    return razorpay.payment_signature("test-secret", order_id, payment_id)


def webhook(
    rp_order: str, payment_id: str, event_id: str, event: str = "payment.captured"
) -> tuple[bytes, dict]:
    body = json.dumps(
        {
            "event": event,
            "payload": {"payment": {"entity": {"id": payment_id, "order_id": rp_order}}},
        }
    ).encode()
    sig = hmac.new(b"hook-secret", body, hashlib.sha256).hexdigest()
    return body, {
        "x-razorpay-signature": sig,
        "x-razorpay-event-id": event_id,
        "content-type": "application/json",
    }


async def placed_events(world, order_id: str) -> int:
    return (
        await world.execute(
            select(func.count()).where(OrderEvent.order_id == order_id, OrderEvent.kind == "placed")
        )
    ).scalar_one()


async def test_verify_then_webhook_places_once(world, client):
    data = await start(world, client)
    oid, rp = data["order"]["id"], data["razorpay"]["order_id"]
    r = await client.post(
        f"/orders/{oid}/verify",
        json={"razorpay_payment_id": "pay_1", "razorpay_signature": signature(rp, "pay_1")},
    )
    assert r.status_code == 200 and r.json()["status"] == "placed"
    body, headers = webhook(rp, "pay_1", "evt_1")
    assert (
        await client.post("/webhooks/razorpay", content=body, headers=headers)
    ).status_code == 200
    body, headers = webhook(rp, "pay_1", "evt_1")  # replay
    assert (await client.post("/webhooks/razorpay", content=body, headers=headers)).json() == {
        "status": "duplicate"
    }
    assert await placed_events(world, oid) == 1


async def test_webhook_then_verify_places_once(world, client):
    data = await start(world, client)
    oid, rp = data["order"]["id"], data["razorpay"]["order_id"]
    body, headers = webhook(rp, "pay_2", "evt_2")
    assert (
        await client.post("/webhooks/razorpay", content=body, headers=headers)
    ).status_code == 200
    r = await client.post(
        f"/orders/{oid}/verify",
        json={"razorpay_payment_id": "pay_2", "razorpay_signature": signature(rp, "pay_2")},
    )
    assert r.status_code == 200 and r.json()["status"] == "placed"
    assert await placed_events(world, oid) == 1


async def test_verify_captures_the_payment_before_placing(world, client):
    """The account doesn't auto-capture: an authorized payment is collected here, for the exact
    total, or nothing is placed (an uncaptured payment can't be refunded and is voided later)."""
    data = await start(world, client)
    oid, rp = data["order"]["id"], data["razorpay"]["order_id"]
    r = await client.post(
        f"/orders/{oid}/verify",
        json={"razorpay_payment_id": "pay_c", "razorpay_signature": signature(rp, "pay_c")},
    )
    assert r.status_code == 200 and r.json()["status"] == "placed"
    assert CAPTURED == [("pay_c", data["order"]["totals"]["total_paise"])]


async def test_a_failed_capture_places_nothing(world, client, monkeypatch):
    from app.core.errors import ApiError

    async def down(settings, payment_id, amount_paise):  # type: ignore[no-untyped-def]
        raise ApiError(502, "capture_failed", "We couldn't collect that payment")

    monkeypatch.setattr(razorpay, "capture", down)
    data = await start(world, client)
    oid, rp = data["order"]["id"], data["razorpay"]["order_id"]
    r = await client.post(
        f"/orders/{oid}/verify",
        json={"razorpay_payment_id": "pay_d", "razorpay_signature": signature(rp, "pay_d")},
    )
    assert r.status_code == 502 and r.json()["error"]["code"] == "capture_failed"
    assert (await client.get(f"/orders/{oid}")).json()["status"] == "pending_payment"
    assert await placed_events(world, oid) == 0


async def test_an_authorized_webhook_captures_and_places(world, client):
    """The tab closed before verify: `payment.authorized` collects the payment and places it."""
    data = await start(world, client)
    oid, rp = data["order"]["id"], data["razorpay"]["order_id"]
    body, headers = webhook(rp, "pay_w", "evt_w", event="payment.authorized")
    assert (
        await client.post("/webhooks/razorpay", content=body, headers=headers)
    ).status_code == 200
    assert CAPTURED == [("pay_w", data["order"]["totals"]["total_paise"])]
    assert await placed_events(world, oid) == 1


async def test_bad_signatures_are_refused(world, client):
    data = await start(world, client)
    oid, rp = data["order"]["id"], data["razorpay"]["order_id"]
    r = await client.post(
        f"/orders/{oid}/verify", json={"razorpay_payment_id": "pay_3", "razorpay_signature": "nope"}
    )
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_signature"
    body, headers = webhook(rp, "pay_3", "evt_3")
    headers["x-razorpay-signature"] = "0" * 64
    assert (
        await client.post("/webhooks/razorpay", content=body, headers=headers)
    ).status_code == 400
    assert await placed_events(world, oid) == 0


async def test_unpaid_orders_expire_and_never_reach_the_board(world, client):
    data = await start(world, client)
    oid = data["order"]["id"]
    owner = await world.get(Order, oid)
    # the kitchen never sees it
    board_client = client
    await login(board_client, world, "owner.dosa-camp@platter.demo")
    board = (await board_client.get("/restaurant/board")).json()
    assert all(t["id"] != oid for t in board["new"])
    clock.advance(14 * 60)
    await login(client, world, "ananya@platter.demo")
    assert (await client.get(f"/orders/{oid}")).json()["status"] == "pending_payment"
    clock.advance(61)
    assert (await client.get(f"/orders/{oid}")).json()["status"] == "expired"
    assert owner is not None


async def verify_as(client, oid: str, rp: str, payment_id: str):  # type: ignore[no-untyped-def]
    return await client.post(
        f"/orders/{oid}/verify",
        json={"razorpay_payment_id": payment_id, "razorpay_signature": signature(rp, payment_id)},
    )


async def hook(client, rp: str, payment_id: str, event_id: str, event: str) -> int:  # type: ignore[no-untyped-def]
    body, headers = webhook(rp, payment_id, event_id, event=event)
    return (await client.post("/webhooks/razorpay", content=body, headers=headers)).status_code


async def test_a_second_payment_for_a_paid_order_is_never_kept(world, client):
    """Review 2026-11-29 H1: a retry, a slow UPI collect or a second tab can leave more than one
    payment on the same Razorpay order. Only the first is captured; any other goes back."""
    data = await start(world, client)
    oid, rp = data["order"]["id"], data["razorpay"]["order_id"]
    total = data["order"]["totals"]["total_paise"]
    assert (await verify_as(client, oid, rp, "pay_A")).status_code == 200
    assert await hook(client, rp, "pay_B", "evt_B", "payment.authorized") == 200
    assert await hook(client, rp, "pay_C", "evt_C", "payment.captured") == 200  # auto-captured
    r = await verify_as(client, oid, rp, "pay_B")
    assert r.status_code == 409 and r.json()["error"]["code"] == "already_paid"
    assert CAPTURED == [("pay_A", total)]
    assert RELEASED == ["pay_B", "pay_C", "pay_B"]
    order = await world.get(Order, oid, populate_existing=True)
    assert order.razorpay_payment_id == "pay_A" and order.status == "placed"
    assert await placed_events(world, oid) == 1


async def test_two_late_payments_on_an_expired_order_are_both_returned(world, client):
    from app.models import Refund

    data = await start(world, client)
    oid, rp = data["order"]["id"], data["razorpay"]["order_id"]
    clock.advance(16 * 60)
    assert (await client.get(f"/orders/{oid}")).json()["status"] == "expired"
    assert await hook(client, rp, "pay_L1", "evt_L1", "payment.authorized") == 200
    assert await hook(client, rp, "pay_L2", "evt_L2", "payment.authorized") == 200
    assert [p for p, _ in CAPTURED] == ["pay_L1"]  # captured, then refunded in full
    assert REFUNDED == ["pay_L1"] and RELEASED == ["pay_L2"]  # never captured: Razorpay voids it
    rows = (await world.execute(select(Refund).where(Refund.order_id == oid))).scalars().all()
    assert [r.status for r in rows] == ["processed"]


async def test_a_late_webhook_for_a_refunded_payment_is_a_quiet_200(world, client):
    """Review 2026-11-29 M1: paid, cancelled and refunded, then `payment.authorized` arrives
    (late, or a retry). Nothing to do: 200, so Razorpay stops retrying, and nothing captured."""
    data = await start(world, client)
    oid, rp = data["order"]["id"], data["razorpay"]["order_id"]
    assert (await verify_as(client, oid, rp, "pay_R")).status_code == 200
    assert (await client.post(f"/orders/{oid}/cancel")).json()["refund"]["status"] == "processed"
    for event_id in ("evt_R1", "evt_R2"):
        assert await hook(client, rp, "pay_R", event_id, "payment.authorized") == 200
    assert len(CAPTURED) == 1 and RELEASED == [] and REFUNDED == ["pay_R"]
