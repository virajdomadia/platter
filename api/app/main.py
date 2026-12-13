"""App factory. Vercel's FastAPI preset imports the module-level `app`."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response

from app.core.config import Settings, get_settings
from app.core.db import dispose_engines
from app.core.errors import envelope, install_error_handlers
from app.routers import (
    addresses,
    admin,
    auth,
    discovery,
    groups,
    orders,
    push,
    restaurant,
    rider,
    system,
)

logging.basicConfig(level=logging.INFO)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    yield
    await dispose_engines()


def create_app(settings: Settings | None = None) -> FastAPI:
    app = FastAPI(
        title="Platter API",
        version="1.0.0",
        description=(
            "Food delivery with live tracking: customers, restaurants, riders and an admin on one"
            " order state machine. Postgres (PostGIS) is the bus: `order_events` is the durable"
            " log every stream reads by seq."
        ),
        docs_url="/docs",
        redoc_url=None,
        lifespan=lifespan,
    )
    app.state.settings = settings or get_settings()
    install_error_handlers(app)

    @app.middleware("http")
    async def same_origin(request: Request, call_next) -> Response:  # type: ignore[no-untyped-def]
        # CSRF beyond SameSite=Lax: sibling *.virajdomadia.com sites are same-site, not same-origin.
        origin = request.headers.get("origin")
        web = app.state.settings.web_url.rstrip("/")
        if request.method not in ("GET", "HEAD", "OPTIONS") and origin and origin != web:
            response = envelope(403, "forbidden", "Cross-site request refused")
        else:
            response = await call_next(request)
        # Kept out of search (2026-12-13); public/robots.txt turns crawlers away before they
        # reach this function at all.
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
        return response

    for r in (system, auth, discovery, addresses, orders, groups, restaurant, rider, admin, push):
        app.include_router(r.router)
    return app


app = create_app()
