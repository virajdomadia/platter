"""Discovery and address text (04 §4).

* Nearby restaurants: one PostGIS query — `ST_DWithin(loc, pin, 8000)` ordered by `ST_Distance`
  over the GIST index; ≤ 5 km is orderable, 5–8 km is shown greyed as "Too far".
* Photon geocoding, proxied so the browser never calls it directly: a Bengaluru bounding box,
  the API's User-Agent, and a 10-per-minute-per-IP limit (`limits.hit`, shared by every instance).
  Photon down → the caller tells the user to drop the pin instead; reverse falls back to
  "lat, lng".
"""

import logging

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app import schemas as s
from app.core.config import get_settings
from app.core.errors import ApiError
from app.models import Restaurant
from app.services import orders, views

log = logging.getLogger(__name__)

# Bengaluru (minLon, minLat, maxLon, maxLat)
BBOX = "77.45,12.83,77.78,13.10"
LIMIT_PER_MIN = 10


def like(q: str) -> str:
    """`q` as a literal ILIKE pattern (its own % and _ match themselves)."""
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


async def nearby(
    db: AsyncSession,
    lat: float,
    lng: float,
    *,
    q: str | None = None,
    cuisine: str | None = None,
    veg: bool = False,
    sort: str = "distance",
) -> list[s.RestaurantCard]:
    """Kitchens within 8 km of the pin. `q` matches the name, a cuisine or any dish name, so
    "dosa" finds a kitchen by its menu alone. shortcut: ILIKE over 12 kitchens (well under the
    150 ms budget), not the tsvector + trigger of 06 §A; add it if the area grows past ~200."""
    rows = (
        await db.execute(
            text(
                """
                with pin as (select ST_SetSRID(ST_MakePoint(:lng, :lat), 4326)::geography as p)
                select r.id, ST_Distance(r.loc, pin.p) as distance_m
                from restaurants r, pin
                where ST_DWithin(r.loc, pin.p, :shown) and not r.is_sandbox
                  and (cast(:pat as text) is null
                       or r.name ilike :pat escape '\\'
                       or array_to_string(r.cuisines, ' ') ilike :pat escape '\\'
                       or exists (select 1 from menu_items i where i.restaurant_id = r.id
                                  and i.name ilike :pat escape '\\'))
                  and (cast(:cuisine as text) is null
                       or exists (select 1 from unnest(r.cuisines) c
                                  where lower(c) = lower(:cuisine)))
                  and (not :veg or r.is_veg)
                order by distance_m
                """
            ),
            {
                "lat": lat,
                "lng": lng,
                "shown": orders.SHOWN_RADIUS_M,
                "pat": like(q) if q else None,
                "cuisine": cuisine or None,
                "veg": veg,
            },
        )
    ).all()
    # One query for all of them: a get per kitchen was a database round trip each.
    ids = [rid for rid, _ in rows]
    found = (await db.execute(select(Restaurant).where(Restaurant.id.in_(ids)))).scalars()
    by_id = {r.id: r for r in found}
    out = [views.restaurant_card(by_id[rid], distance_m=round(d)) for rid, d in rows]
    # Orderable first, then closed, then too far; within each by the chosen sort.
    rank = {None: 0, "closed": 1, "too_far": 2}
    by = {
        "rating": lambda c: (-(c.rating or 0), c.distance_m),
        "eta": lambda c: (c.eta_s, c.distance_m),
    }.get(sort, lambda c: (c.distance_m,))
    out.sort(key=lambda c: (rank[c.reason], *by(c)))
    return out


def _place(feature: dict) -> s.Place:
    p = feature.get("properties", {})
    lng, lat = feature["geometry"]["coordinates"]
    name = p.get("name") or p.get("street") or "Pinned place"
    street = " ".join(x for x in (p.get("housenumber"), p.get("street")) if x)
    parts = [
        x
        for x in (
            street if street != name else None,
            p.get("district"),
            p.get("locality"),
            p.get("city"),
        )
        if x
    ]
    return s.Place(label=name, line=", ".join(dict.fromkeys(parts)) or name, lat=lat, lng=lng)


async def _photon(path: str, params: dict) -> list[dict] | None:
    settings = get_settings()
    if settings.photon_url == "off":
        return None
    import httpx  # here, not at the top: it costs every cold start and few requests geocode

    try:
        async with httpx.AsyncClient(
            timeout=4.0, headers={"User-Agent": settings.user_agent}
        ) as client:
            r = await client.get(f"{settings.photon_url}{path}", params=params)
        r.raise_for_status()
        return r.json().get("features", [])
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("Photon failed (%s)", type(exc).__name__)
        return None


async def search(q: str, lat: float | None, lng: float | None) -> list[s.Place]:
    params: dict = {"q": q, "lang": "en", "limit": 6, "bbox": BBOX}
    if lat is not None and lng is not None:
        params.update({"lat": lat, "lon": lng})
    features = await _photon("/api", params)
    if features is None:
        raise ApiError(503, "geocoder_down", "Address search is down — drop the pin instead")
    return [_place(f) for f in features]


async def reverse(lat: float, lng: float) -> s.Place:
    features = await _photon("/reverse", {"lat": lat, "lon": lng, "lang": "en"})
    if features:
        return (
            _place(features[0])
            if features[0].get("geometry")
            else s.Place(label="Pinned location", line=f"{lat:.5f}, {lng:.5f}", lat=lat, lng=lng)
        )
    return s.Place(label="Pinned location", line=f"{lat:.5f}, {lng:.5f}", lat=lat, lng=lng)
