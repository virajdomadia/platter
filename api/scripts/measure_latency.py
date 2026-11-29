"""Rider POST → customer event latency (v3 A3): p50 / p95 over 50 fixes.

    uv run python -m scripts.measure_latency --api http://localhost:8000 [--fixes 50]

Runs the two-phone demo against a running API with demo logins (never production: it places an
order as the demo customer). The demo customer places a COD order at the demo kitchen, the demo
kitchen accepts it, the demo rider signs in (the demo hands that order to the phone), then the
phone posts a fix every 1.2 s while the customer's stream is open. Each latency is from just
before the POST to the moment that fix arrives as a `rider` event on the customer's stream.
"""

import argparse
import asyncio
import contextlib
import datetime as dt
import json
import statistics
import sys
import time

import httpx

KITCHEN = "bandstand-kitchen"
DROP = (12.9352, 77.6195)  # Koramangala 5th Block
STEP_DEG = 0.00007  # ~8 m a fix


async def demo(api: str, role: str) -> httpx.AsyncClient:
    c = httpx.AsyncClient(base_url=api, timeout=30)
    r = await c.post("/auth/demo", json={"as": role})
    r.raise_for_status()
    return c


async def run(api: str, fixes: int) -> list[float]:
    customer = await demo(api, "customer")
    kitchen = await demo(api, "restaurant")
    r = await customer.get(f"/restaurants/{KITCHEN}")
    r.raise_for_status()
    rest = r.json()
    item = next(i for c in rest["categories"] for i in c["items"] if i["is_available"])
    body = {
        "restaurant_id": rest["id"],
        "items": [{"id": item["id"], "qty": 1}],
        "address": {"lat": DROP[0], "lng": DROP[1]},
        "address_line": "Latency test",
        "payment": "cod",
    }
    r = await customer.post("/orders", json=body)
    r.raise_for_status()
    order = r.json()["order"]
    r = await kitchen.post(f"/restaurant/orders/{order['id']}/transition", json={"to": "accepted"})
    r.raise_for_status()
    rider = await demo(api, "rider")  # the demo hands the customer's waiting order to the phone
    me = (await rider.get("/rider/me")).json()
    # A phone still on an earlier run's job keeps it (the customer's own order either way).
    if not me["job"]:
        raise SystemExit("the demo phone didn't get the order")
    order = {"id": me["job"]["order_id"]}
    start = (rest["lat"], rest["lng"])

    sent: dict[str, float] = {}
    got: dict[str, float] = {}
    ready = asyncio.Event()

    async def listen() -> None:
        async with customer.stream("GET", f"/orders/{order['id']}/events", timeout=None) as s:
            event = None
            async for raw in s.aiter_lines():
                if raw.startswith("event: "):
                    event = raw[7:]
                    if event == "snapshot":
                        ready.set()
                elif raw.startswith("data: ") and event == "rider":
                    key = f"{json.loads(raw[6:])['lat']:.5f}"
                    if key in sent and key not in got:
                        got[key] = time.perf_counter()

    task = asyncio.create_task(listen())
    await asyncio.wait_for(ready.wait(), 15)
    await asyncio.sleep(1.5)
    try:
        for i in range(fixes):
            lat = start[0] + STEP_DEG * (i + 1)
            key = f"{lat:.5f}"
            sent[key] = time.perf_counter()
            at = dt.datetime.now(dt.UTC).isoformat()
            r = await rider.post(
                "/rider/position",
                json={"lat": lat, "lng": start[1], "speed_mps": 6.0, "heading": 0, "at": at},
            )
            r.raise_for_status()
            await asyncio.sleep(1.2)
        await asyncio.sleep(2)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, httpx.HTTPError):
            await task
        for c in (customer, kitchen, rider):
            await c.aclose()
    return [(got[k] - sent[k]) * 1000 for k in sent if k in got]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api", default="http://localhost:8000")
    parser.add_argument("--fixes", type=int, default=50)
    args = parser.parse_args()
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())  # type: ignore[attr-defined]
    ms = sorted(asyncio.run(run(args.api, args.fixes)))
    if not ms:
        print("no fixes arrived")
        return 1
    p95 = ms[min(len(ms) - 1, round(0.95 * (len(ms) - 1)))]
    print(
        f"{len(ms)}/{args.fixes} fixes · p50 {statistics.median(ms):.0f} ms ·"
        f" p95 {p95:.0f} ms · max {ms[-1]:.0f} ms"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
