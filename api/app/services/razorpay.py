"""Razorpay Standard Checkout, test mode (04 §7) — over plain HTTPS, no SDK.

`create_order` makes the Razorpay order for a `pending_payment` order; the browser opens the
modal; `POST /orders/{id}/verify` checks the payment signature (HMAC-SHA256 of
`order_id|payment_id` with the key secret) and the webhook checks `X-Razorpay-Signature` (HMAC of
the raw body with the webhook secret). Both end in the same `orders.take_payment`, which captures
only the order's own payment and never keeps any other.
"""

import hashlib
import hmac
import logging
from typing import TYPE_CHECKING

from app.core.config import Settings
from app.core.errors import ApiError

if TYPE_CHECKING:
    import httpx

# httpx is imported inside each call: most requests never pay Razorpay, and importing it costs
# every cold start.
API = "https://api.razorpay.com/v1"
log = logging.getLogger(__name__)


async def create_order(settings: Settings, *, amount_paise: int, receipt: str) -> str:
    if not settings.razorpay_enabled:
        raise ApiError(
            503, "payments_off", "Online payment is switched off — choose cash on delivery"
        )
    assert settings.razorpay_key_secret is not None  # noqa: S101
    import httpx

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(
                f"{API}/orders",
                auth=(
                    settings.razorpay_key_id or "",
                    settings.razorpay_key_secret.get_secret_value(),
                ),
                json={"amount": amount_paise, "currency": "INR", "receipt": receipt},
            )
        r.raise_for_status()
        return str(r.json()["id"])
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        raise ApiError(
            502, "payments_down", "Razorpay didn't answer — try cash on delivery"
        ) from exc


def _auth(settings: Settings) -> tuple[str, str]:
    if not settings.razorpay_enabled:
        raise ApiError(503, "payments_off", "Online payment is switched off")
    assert settings.razorpay_key_secret is not None  # noqa: S101
    return settings.razorpay_key_id or "", settings.razorpay_key_secret.get_secret_value()


def _refused(what: str, payment_id: str, r: "httpx.Response") -> None:
    """Log Razorpay's own reason (code + description; never keys or customer details)."""
    try:
        err = r.json().get("error", {})
    except ValueError:
        err = {}
    log.warning(
        "razorpay %s for %s refused (%s): %s %s",
        what,
        payment_id,
        r.status_code,
        err.get("code", ""),
        err.get("description", ""),
    )


async def capture(settings: Settings, payment_id: str, amount_paise: int) -> None:
    """Collect an authorized payment for the exact amount (an uncaptured payment can't be
    refunded; Razorpay voids it after a few days). Only `orders.take_payment` calls this, after it
    has decided the payment is the order's. A payment that is already captured counts as done, so
    a verify + webhook race (or an account with auto-capture on) is harmless."""
    auth = _auth(settings)
    import httpx

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(
                f"{API}/payments/{payment_id}/capture",
                auth=auth,
                json={"amount": amount_paise, "currency": "INR"},
            )
            if r.is_success:
                return
            got = await client.get(f"{API}/payments/{payment_id}", auth=auth)
        if got.is_success and got.json().get("status") == "captured":
            log.info("razorpay payment %s was already captured", payment_id)
            return
        _refused("capture", payment_id, r)
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("razorpay capture for %s failed: %s", payment_id, type(exc).__name__)
    raise ApiError(502, "capture_failed", "We couldn't collect that payment, please try again")


async def release(settings: Settings, payment_id: str, amount_paise: int, *, receipt: str) -> str:
    """A payment the order doesn't need (a second attempt, or one for an order that is already
    paid, cancelled or expired) is never kept. Still `authorized`: left alone, so Razorpay voids it
    and the bank releases the hold. Already `captured` (auto-capture): refunded in full now.
    Returns the payment's status as found; raises 502 if Razorpay can't say (a webhook retries)."""
    auth = _auth(settings)
    import httpx

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            got = await client.get(f"{API}/payments/{payment_id}", auth=auth)
        got.raise_for_status()
        status = str(got.json().get("status", ""))
    except (httpx.HTTPError, ValueError) as exc:
        raise ApiError(502, "payments_down", "Razorpay didn't answer, please try again") from exc
    log.warning("payment %s isn't this order's (%s): not keeping it", payment_id, status)
    if status == "captured":
        await refund(settings, payment_id, amount_paise, receipt=receipt)
    return status


async def _existing_refund(
    client: "httpx.AsyncClient", auth: tuple[str, str], payment_id: str, amount_paise: int
) -> str | None:
    """A full refund Razorpay already has for this payment (not a failed one), or None."""
    got = await client.get(f"{API}/payments/{payment_id}/refunds", auth=auth)
    got.raise_for_status()
    for item in got.json().get("items", []):
        if item.get("amount") == amount_paise and item.get("status") != "failed":
            return str(item["id"])
    return None


async def refund(settings: Settings, payment_id: str, amount_paise: int, *, receipt: str) -> str:
    """A full refund of a captured payment; returns Razorpay's refund id. Asks Razorpay first
    whether the refund already exists (a process that died after Razorpay took it, then a retry),
    so a retry records the refund that happened instead of a refusal. Razorpay refuses to refund
    more than was captured, the last backstop against paying out twice."""
    auth = _auth(settings)
    import httpx

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            done = await _existing_refund(client, auth, payment_id, amount_paise)
            if done is not None:
                log.info("razorpay already refunded %s (%s)", payment_id, done)
                return done
            r = await client.post(
                f"{API}/payments/{payment_id}/refund",
                auth=auth,
                json={"amount": amount_paise, "receipt": receipt, "speed": "normal"},
            )
        if not r.is_success:
            _refused("refund", payment_id, r)
        r.raise_for_status()
        return str(r.json()["id"])
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        raise ApiError(502, "refund_failed", "Razorpay didn't take the refund") from exc


def _hmac(secret: str, message: bytes) -> str:
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def payment_signature(secret: str, razorpay_order_id: str, payment_id: str) -> str:
    return _hmac(secret, f"{razorpay_order_id}|{payment_id}".encode())


def verify_payment(
    settings: Settings, razorpay_order_id: str, payment_id: str, signature: str
) -> bool:
    if settings.razorpay_key_secret is None:
        return False
    expected = payment_signature(
        settings.razorpay_key_secret.get_secret_value(), razorpay_order_id, payment_id
    )
    return hmac.compare_digest(expected, signature)


def verify_webhook(settings: Settings, body: bytes, signature: str) -> bool:
    if settings.razorpay_webhook_secret is None:
        return False
    expected = _hmac(settings.razorpay_webhook_secret.get_secret_value(), body)
    return hmac.compare_digest(expected, signature or "")
