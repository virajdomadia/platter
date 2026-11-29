# 17 · After launch (v3 close)

**What shipped in v3 "Fleet"** (PRs #17 and #18): batching (two orders from one kitchen ride with one rider, one 3-waypoint route), ETA bands measured from our own history, `LISTEN/NOTIFY` waking the event streams (p50 18 ms / p95 30 ms rider POST → customer event, against p50 565 ms / p95 1 019 ms polling), and a hardened rider web app (offline taps with an `Idempotency-Key`, a wake lock during a job, `sim` / `pwa` fix sources, Accept from the offer notification, an install prompt).

**What changed on the way.** The plan's native Expo rider app was re-cut on 2026-11-29: a recruiter won't install an APK to see a portfolio, and a native app fits Frontrow v4 better. What it would have bought is one thing: GPS with the screen locked. The web app keeps the screen awake instead and says so where it can't.

**What to watch once it's live**
- `ETA error` on the admin map (mean |actual − promised at accept| over the last 50 demo deliveries). The seeded history scores ≈ 1.8 min. If live orders drift past ~4 min, the kitchen autopilot's prep times are the first suspect.
- The one log line `LISTEN unavailable` / `DATABASE_DIRECT_URL is not set`. Either means the streams poll every second again. They still work, just slower (and they keep Neon busier).
- `rider_ops` grows by one row per rider tap. That's negligible for a demo, but prune rows older than 30 days if a real fleet ever uses it.
- Neon compute hours. A listening connection exists only while a stream is open, so an idle instance shouldn't keep the database awake. Check it in the first week.

**Known limits, on purpose:** a stacked second customer sees the rider's marker pause at the first door, as in any batched delivery app. Batching only looks at drops along a straight line kitchen → first door. Demo accounts still get no push (one shared login would ring every visitor).

**Next:** v4 "Order together" (one link, many phones). After that, add-ons only from time saved.
