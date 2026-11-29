"""Razorpay over HTTP (no network: httpx MockTransport). The test account doesn't auto-capture, so
`capture` collects an authorized payment; an already-captured one counts as done; a refusal is
logged with Razorpay's own reason (the bare status code hid why refunds failed on prod)."""

import json
import logging

import httpx
import pytest

from app.core.errors import ApiError
from app.services import razorpay
from tests.conftest import test_settings as app_settings


def fake_http(monkeypatch: pytest.MonkeyPatch, handler) -> list[httpx.Request]:  # type: ignore[no-untyped-def]
    seen: list[httpx.Request] = []
    real = httpx.AsyncClient

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    def client(*args, **kwargs):  # type: ignore[no-untyped-def]
        kwargs["transport"] = httpx.MockTransport(record)
        return real(*args, **kwargs)

    monkeypatch.setattr(razorpay.httpx, "AsyncClient", client)
    return seen


def refusal(description: str) -> httpx.Response:
    return httpx.Response(
        400, json={"error": {"code": "BAD_REQUEST_ERROR", "description": description}}
    )


async def test_capture_collects_the_exact_amount(monkeypatch):
    seen = fake_http(monkeypatch, lambda r: httpx.Response(200, json={"status": "captured"}))
    await razorpay.capture(app_settings(), "pay_1", 12900)
    assert [(r.method, r.url.path) for r in seen] == [("POST", "/v1/payments/pay_1/capture")]
    assert json.loads(seen[0].content) == {"amount": 12900, "currency": "INR"}


async def test_an_already_captured_payment_is_fine(monkeypatch):
    def handler(r: httpx.Request) -> httpx.Response:
        if r.method == "POST":
            return refusal("This payment has already been captured")
        return httpx.Response(200, json={"status": "captured", "amount": 12900})

    seen = fake_http(monkeypatch, handler)
    await razorpay.capture(app_settings(), "pay_2", 12900)
    assert [r.method for r in seen] == ["POST", "GET"]


async def test_a_refused_capture_raises_and_logs_razorpays_reason(monkeypatch, caplog):
    def handler(r: httpx.Request) -> httpx.Response:
        if r.method == "POST":
            return refusal("Capture amount must be equal to the amount authorized")
        return httpx.Response(200, json={"status": "authorized", "amount": 12900})

    fake_http(monkeypatch, handler)
    with caplog.at_level(logging.WARNING), pytest.raises(ApiError) as e:
        await razorpay.capture(app_settings(), "pay_3", 99)
    assert e.value.code == "capture_failed"
    assert "Capture amount must be equal" in caplog.text


async def test_a_refused_refund_logs_razorpays_reason(monkeypatch, caplog):
    def handler(r: httpx.Request) -> httpx.Response:
        if r.method == "GET":
            return httpx.Response(200, json={"items": []})
        return refusal("The payment has not been captured")

    fake_http(monkeypatch, handler)
    with caplog.at_level(logging.WARNING), pytest.raises(ApiError) as e:
        await razorpay.refund(app_settings(), "pay_4", 12900, receipt="PL-1")
    assert e.value.code == "refund_failed"
    assert "has not been captured" in caplog.text


def calls(seen: list[httpx.Request]) -> list[tuple[str, str]]:
    return [(r.method, r.url.path) for r in seen]


async def test_a_refund_that_already_happened_is_found_not_refused(monkeypatch):
    """Review 2026-11-29 M3: the process died after Razorpay took the refund; the retry asks
    first and records that refund, instead of a refusal that would read as `failed`."""
    items = [
        {"id": "rfnd_bad", "amount": 12900, "status": "failed"},
        {"id": "rfnd_old", "amount": 12900, "status": "processed"},
    ]
    seen = fake_http(monkeypatch, lambda r: httpx.Response(200, json={"items": items}))
    assert await razorpay.refund(app_settings(), "pay_5", 12900, receipt="PL-1") == "rfnd_old"
    assert calls(seen) == [("GET", "/v1/payments/pay_5/refunds")]


async def test_a_new_refund_asks_first_then_sends(monkeypatch):
    def handler(r: httpx.Request) -> httpx.Response:
        if r.method == "GET":
            return httpx.Response(200, json={"items": []})
        return httpx.Response(200, json={"id": "rfnd_new"})

    seen = fake_http(monkeypatch, handler)
    assert await razorpay.refund(app_settings(), "pay_6", 12900, receipt="PL-1") == "rfnd_new"
    assert calls(seen) == [
        ("GET", "/v1/payments/pay_6/refunds"),
        ("POST", "/v1/payments/pay_6/refund"),
    ]


async def test_releasing_an_authorized_payment_leaves_it_for_razorpay_to_void(monkeypatch):
    seen = fake_http(monkeypatch, lambda r: httpx.Response(200, json={"status": "authorized"}))
    assert await razorpay.release(app_settings(), "pay_7", 12900, receipt="PL-1") == "authorized"
    assert calls(seen) == [("GET", "/v1/payments/pay_7")]  # never captured, never refunded


async def test_releasing_a_captured_payment_refunds_it(monkeypatch):
    def handler(r: httpx.Request) -> httpx.Response:
        if r.url.path.endswith("/refunds"):
            return httpx.Response(200, json={"items": []})
        if r.method == "GET":
            return httpx.Response(200, json={"status": "captured"})
        return httpx.Response(200, json={"id": "rfnd_x"})

    seen = fake_http(monkeypatch, handler)
    assert await razorpay.release(app_settings(), "pay_8", 12900, receipt="PL-1") == "captured"
    assert calls(seen)[-1] == ("POST", "/v1/payments/pay_8/refund")
    assert json.loads(seen[-1].content)["amount"] == 12900


async def test_releasing_when_razorpay_is_down_raises_so_the_webhook_retries(monkeypatch):
    fake_http(monkeypatch, lambda r: httpx.Response(503))
    with pytest.raises(ApiError) as e:
        await razorpay.release(app_settings(), "pay_9", 12900, receipt="PL-1")
    assert e.value.status == 502
