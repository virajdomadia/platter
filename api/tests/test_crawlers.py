"""Crawlers stay out (2026-12-13): every bot request that reached this function was a cold start,
and those used up the Vercel Hobby account's Active CPU. No database needed."""

import os

from httpx import ASGITransport, AsyncClient

from app.main import create_app
from tests.conftest import API_DIR
from tests.conftest import test_settings as app_settings


def test_robots_txt_is_static_and_turns_everyone_away():
    # Served by Vercel's CDN from public/, before the function wakes.
    with open(os.path.join(API_DIR, "public", "robots.txt"), encoding="utf-8") as f:
        assert f.read().split() == ["User-agent:", "*", "Disallow:", "/"]


async def test_every_response_says_noindex():
    app = create_app(app_settings())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        ok = await client.get("/health")
        refused = await client.post("/auth/sign-out", headers={"origin": "https://evil.example"})
    assert ok.headers["x-robots-tag"] == "noindex, nofollow"
    assert refused.status_code == 403
    assert refused.headers["x-robots-tag"] == "noindex, nofollow"
