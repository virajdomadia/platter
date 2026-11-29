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
    fake_http(monkeypatch, lambda r: refusal("The payment has not been captured"))
    with caplog.at_level(logging.WARNING), pytest.raises(ApiError) as e:
        await razorpay.refund(app_settings(), "pay_4", 12900, receipt="PL-1")
    assert e.value.code == "refund_failed"
    assert "has not been captured" in caplog.text
