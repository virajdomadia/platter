# 17 · After launch (v3 and v4 close)

**What shipped in v3 "Fleet"** (PRs #17 and #18): batching (two orders from one kitchen ride with one rider, one 3-waypoint route), ETA bands measured from our own history, `LISTEN/NOTIFY` waking the event streams (p50 18 ms / p95 30 ms rider POST → customer event, against p50 565 ms / p95 1 019 ms polling), and a hardened rider web app (offline taps with an `Idempotency-Key`, a wake lock during a job, `sim` / `pwa` fix sources, Accept from the offer notification, an install prompt).

**What changed on the way.** The plan's native Expo rider app was re-cut on 2026-11-29: a recruiter won't install an APK to see a portfolio, and a native app fits Frontrow v4 better. What it would have bought is one thing: GPS with the screen locked. The web app keeps the screen awake instead and says so where it can't.

**What to watch once it's live**
- `ETA error` on the admin map (mean |actual − promised at accept| over the last 50 demo deliveries). The seeded history scores ≈ 1.8 min. If live orders drift past ~4 min, the kitchen autopilot's prep times are the first suspect.
- The one log line `LISTEN unavailable` / `DATABASE_DIRECT_URL is not set`. Either means the streams poll every second again. They still work, just slower (and they keep Neon busier).
- `rider_ops` grows by one row per rider tap. That's negligible for a demo, but prune rows older than 30 days if a real fleet ever uses it.
- Neon compute hours. A listening connection exists only while a stream is open, so an idle instance shouldn't keep the database awake. Check it in the first week.

**Known limits, on purpose:** a stacked second customer sees the rider's marker pause at the first door, as in any batched delivery app. Batching only looks at drops along a straight line kitchen → first door. Demo accounts still get no push (one shared login would ring every visitor).

## v4 close: Order together

**What shipped** (PRs U1 → U2 → U3): a group cart behind one 128-bit link; phones join with a name (no account) and edit their own lines live; the host checks out once, and the same link becomes everyone's tracking page without payment or contact details. Migration `0012_groups` (additive).

**What to watch once it's live**
- `group_events` and `groups` grow per cart; carts idle for 3 days are pruned on demo logins (`dispatch.prune`). If real use ever shows up, check the table sizes in the first week.
- The open-cart stream polls every second (it re-reads one small view). Fine at demo scale; it's the first thing to move onto `LISTEN/NOTIFY` if many carts are open at once.
- `429` on `group:` keys in `rate_limits`: friends behind one Wi-Fi share an IP, and 120 lookups a minute is the shared budget.

**Known limits, on purpose:** the host pays for everyone (no split bills); a Razorpay checkout the host abandons leaves the group pointing at an order that expires in 15 minutes; the demo kitchen's switches edit its private sandbox, so "struck through" is only visible with a real kitchen (it's tested).

**Next:** add-ons only from time saved.
