"use client";

// S8, the rider's phone (R7). A dark map tile with the current leg, the job tile (pickup → drop),
// the "Share my location" switch that drives the GPS uplink, and two huge buttons. Everything
// refreshes from /rider/me whenever the rider stream says something changed.
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Map, type MapMarker, type MapRoute } from "@/components/map/Map";
import { PushOptIn } from "@/components/ui/PushOptIn";
import { RoleBar } from "@/components/ui/RoleBar";
import { api, ApiError, errorMessage, type Job, type RiderMe, type RiderOffer } from "@/lib/api";
import { etaLabel, inr, km } from "@/lib/format";
import { AREA_CENTRE, haversine, type LatLng } from "@/lib/geo";
import { useGeoUplink, useShareToggle, useWakeLock, type Uplink, type WakeState } from "@/lib/geoUplink";
import { enqueue, newKey, outcomeOf, queued, remove, TAP_TIMEOUT_MS, type Tap } from "@/lib/offlineQueue";
import { useEventStream } from "@/lib/stream";
import { useMe } from "@/lib/session";
import { toast } from "@/lib/toast";
import "./rider.css";

type Step = "picked_up" | "delivered";

// Shown at once while a tap waits to sync: picked up opens the drop, delivered the next job.
function applyTap(m: RiderMe, t: Tap): RiderMe {
  if (!m.job || !(m.jobs ?? [m.job]).some((j) => j.order_id === t.order_id)) return m;
  if (t.to === "picked_up") {
    const mark = (j: Job): Job => (j.status === "ready" ? { ...j, status: "picked_up", phase: "to_customer" } : j);
    return { ...m, job: mark(m.job), jobs: (m.jobs ?? []).map(mark) };
  }
  const rest = (m.jobs ?? []).filter((j) => j.order_id !== t.order_id);
  return { ...m, job: rest[0] ?? null, jobs: rest };
}

export function RiderApp() {
  const [me, setMe] = useState<RiderMe | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [busy, setBusy] = useState<Step | null>(null);
  const [share, setShare] = useShareToggle();
  const job = me?.job ?? null;
  const next = me?.jobs?.find((j) => j.order_id !== job?.order_id) ?? null; // v3: a second drop
  const anchor = useMemo<LatLng | null>(
    () => (job ? [job.restaurant.lat, job.restaurant.lng] : null),
    [job],
  );
  const uplink = useGeoUplink(share, anchor);
  const awake = useWakeLock(!!job || share); // the screen stays on so GPS keeps flowing

  const pending = useRef<Tap[]>([]); // what's queued, re-applied over every reload until it lands
  const load = useCallback(async () => {
    try {
      // Taps still waiting to sync stay applied, so a reload never re-enables a tapped button.
      const data = pending.current.reduce(applyTap, await api<RiderMe>("/rider/me"));
      setMe(data);
      setLoadError(null);
    } catch (err) {
      setLoadError(errorMessage(err));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);
  // Opened with no signal: retry once the phone is back online (and every 10 s, as `online` can
  // fire late or never on a flaky network), so the shift appears without a tap on Retry.
  useEffect(() => {
    if (me || !loadError) return;
    const retry = () => void load();
    window.addEventListener("online", retry);
    const t = window.setInterval(retry, 10_000);
    return () => {
      window.removeEventListener("online", retry);
      window.clearInterval(t);
    };
  }, [me, loadError, load]);

  // v3: opened from an offer notification (sw.js). Its Accept button answered already; say how
  // it went, once. A plain tap just lands here, on the offer card.
  useEffect(() => {
    const q = new URLSearchParams(window.location.search);
    const result = q.get("result");
    if (!q.has("offer")) return;
    if (result === "accepted") toast("Job accepted", "Head to the kitchen.", "ok");
    else if (result === "missed") toast("That offer had already gone", "It expired or went to another rider.");
    window.history.replaceState(null, "", "/rider");
  }, []);

  // the app shell works offline-ish once installed; /api and the stream are never cached
  useEffect(() => {
    if ("serviceWorker" in navigator) {
      navigator.serviceWorker.register("/sw.js", { scope: "/" }).catch(() => undefined);
    }
  }, []);

  const debounce = useRef<number | undefined>(undefined);
  useEffect(() => () => window.clearTimeout(debounce.current), []);
  const stream = useEventStream("/api/rider/events", (name) => {
    if (name === "ping" || name === "ready") return;
    window.clearTimeout(debounce.current);
    debounce.current = window.setTimeout(() => void load(), 250);
    // A rider waits for offers with the phone in a mount, untouched: never paused.
  }, { keepWhenIdle: true });

  // v3 offline queue: a tap that can't reach the API waits in IndexedDB and replays, in tap order,
  // with its Idempotency-Key once the phone is back online (the API never applies it twice).
  const [waiting, setWaiting] = useState(0);
  const flushing = useRef(false);
  const sync = useCallback(async () => {
    pending.current = await queued();
    setWaiting(pending.current.length);
  }, []);
  const flush = useCallback(async () => {
    if (flushing.current) return;
    flushing.current = true;
    let landed = false;
    try {
      // Re-read after each tap: one queued while this flush runs still goes out in order.
      for (let t = (await queued())[0]; t; t = (await queued())[0]) {
        let status = 200;
        let code = "";
        let why = "";
        try {
          await api(`/rider/orders/${t.order_id}/transition`, {
            body: { to: t.to },
            headers: { "Idempotency-Key": t.idempotency_key },
            signal: AbortSignal.timeout(TAP_TIMEOUT_MS),
          });
        } catch (err) {
          status = err instanceof ApiError ? err.status : 0;
          code = err instanceof ApiError ? err.code : "";
          why = errorMessage(err);
        }
        const outcome = outcomeOf(status, code);
        if (outcome === "retry") break; // keep it and everything after it, in order
        await remove(t.idempotency_key);
        landed = true;
        if (outcome === "drop") toast(`${t.to === "picked_up" ? "Picked up" : "Delivered"} wasn't saved`, why); // once, then dropped
      }
    } finally {
      flushing.current = false;
      await sync();
      if (landed) void load();
      else setMe((m) => (m ? pending.current.reduce(applyTap, m) : m)); // e.g. after a reload offline
    }
  }, [load, sync]);
  useEffect(() => {
    void flush();
    const onOnline = () => void flush();
    window.addEventListener("online", onOnline);
    const retry = window.setInterval(() => {
      if (navigator.onLine) void flush();
    }, 15_000);
    return () => {
      window.removeEventListener("online", onOnline);
      window.clearInterval(retry);
    };
  }, [flush]);

  const transition = async (to: Step) => {
    if (!job || busy) return;
    const tap: Tap = { idempotency_key: newKey(), order_id: job.order_id, to, tapped_at: Date.now() };
    const offline = async () => {
      await enqueue(tap); // same key: if the server did apply it, the replay just gets the answer
      await sync();
      setMe((m) => (m ? applyTap(m, tap) : m));
      toast("Saved on this phone", "No signal: it syncs by itself when you're back online.");
    };
    setBusy(to);
    try {
      if (!navigator.onLine || flushing.current || (await queued()).length > 0) {
        await offline(); // behind earlier taps, so they land in order
        void flush();
        return;
      }
      const next = await api<Job | null>(`/rider/orders/${job.order_id}/transition`, {
        body: { to },
        headers: { "Idempotency-Key": tap.idempotency_key },
        signal: AbortSignal.timeout(TAP_TIMEOUT_MS),
      });
      setMe((m) => (m ? { ...m, job: next ?? null } : m));
      if (to === "delivered") {
        toast("Delivered", next ? `Next up: ${next.restaurant.name}` : "Nice ride, that's one more for today.", "ok");
      }
      void load();
    } catch (err) {
      const status = err instanceof ApiError ? err.status : 0; // a timeout aborts: retry it later
      const code = err instanceof ApiError ? err.code : "";
      if (outcomeOf(status, code) === "retry" && status !== 404 && code !== "stack_not_ready")
        await offline().catch(() => toast(errorMessage(err)));
      else {
        toast(errorMessage(err));
        if (err instanceof ApiError && err.status === 409) void load();
      }
    } finally {
      setBusy(null);
    }
  };

  const live = stream.connected && !stream.stale;

  // An offer that leaves the screen (timed out, taken, or answered) says so, and focus lands on
  // the page instead of falling to <body> with the unmounted card.
  const [offerNote, setOfferNote] = useState("");
  const shownOffer = useRef<string | null>(null);
  const mainRef = useRef<HTMLElement>(null);
  useEffect(() => {
    const id = me?.offer?.id ?? null;
    if (shownOffer.current && !id) {
      setOfferNote(job ? "Offer accepted. Your job is below." : "The offer has gone to the next rider.");
      if (document.activeElement === document.body) mainRef.current?.focus();
    } else if (id) setOfferNote("");
    shownOffer.current = id;
  }, [me?.offer?.id, job]);

  return (
    <main id="main" className="rd" ref={mainRef} tabIndex={-1}>
      <p className="sr-only" role="status">
        {offerNote}
      </p>
      <RoleBar
        title={me?.rider.name ?? "Rider"}
        subtitle={me ? me.rider.vehicle : undefined}
        who="🛵 Rider"
        dark
      >
        {waiting > 0 && (
          <span className="chip lemon" role="status">
            {waiting} waiting to sync
          </span>
        )}
        <span className={`chip ${live ? "live" : "peach"}`} role="status">
          {live ? "Live" : "Reconnecting…"}
        </span>
      </RoleBar>

      {!me && !loadError && <Skeletons />}
      {!me && loadError && (
        <section className="tile peach rd-wide" role="alert">
          <h2>Couldn&apos;t load your shift</h2>
          <p style={{ marginTop: 6 }}>{loadError}</p>
          <button className="btn rd-touch" style={{ marginTop: 12 }} onClick={() => void load()}>
            Retry
          </button>
        </section>
      )}

      {me && (
        <>
          {!job && me.offer && <OfferCard key={me.offer.id} offer={me.offer} onAnswered={setMe} reload={load} />}
          <MapTile job={job ?? me.offer?.job ?? null} next={next} uplink={uplink} />
          {job ? <JobTile job={job} next={next} /> : <IdleTiles me={me} offered={!!me.offer} onChange={setMe} />}
          <OnlineTile me={me} onChange={setMe} />
          {me.rider.status !== "offline" && (
            <PushOptIn className="rd-wide lemon">Get job offers as notifications while this app is in the background.</PushOptIn>
          )}
          <ShareTile on={share} onChange={setShare} uplink={uplink} awake={awake} />
          <InstallTile />
          {job && <Actions job={job} next={next} busy={busy} onStep={transition} />}
        </>
      )}
    </main>
  );
}

function Skeletons() {
  return (
    <>
      <div className="skeleton rd-wide rd-map" aria-hidden="true" />
      <div className="skeleton rd-wide" style={{ height: 110 }} aria-hidden="true" />
      <div className="skeleton rd-wide" style={{ height: 70 }} aria-hidden="true" />
      <p className="sr-only" role="status">
        Loading your shift…
      </p>
    </>
  );
}

// ── map ──────────────────────────────────────────────────────────────────────────────────────

function MapTile({ job, next, uplink }: { job: Job | null; next: Job | null; uplink: Uplink }) {
  const self = uplink.status === "on" || uplink.status === "error" ? uplink.last : null;
  const now = useNow(1000);

  const markers = useMemo<MapMarker[]>(() => {
    const out: MapMarker[] = [];
    if (job) {
      out.push({ id: "rest", kind: "restaurant", lat: job.restaurant.lat, lng: job.restaurant.lng, title: job.restaurant.name });
      out.push({ id: "drop", kind: "drop", lat: job.drop.lat, lng: job.drop.lng, title: `Drop · ${job.drop.line}` });
    }
    if (next) out.push({ id: "drop2", kind: "drop", lat: next.drop.lat, lng: next.drop.lng, title: `Then · ${next.drop.line}` });
    if (self) out.push({ id: "me", kind: "rider", lat: self.lat, lng: self.lng, heading: self.heading, color: "#FF7A59", title: "You" });
    return out;
  }, [job, next, self]);

  // a stack rides one route: stop 2's leg passes stop 1, so it is the one drawn
  const shown = next?.leg && next.leg.kind === job?.leg?.kind ? next : job;
  const routes = useMemo<MapRoute[]>(
    () => (shown?.leg ? [{ id: `${shown.order_id}-${shown.leg.kind}`, polyline: shown.leg.polyline, color: "#7B5CFF" }] : []),
    [shown],
  );

  const fit = useMemo<LatLng[]>(() => {
    const pts: LatLng[] = [];
    if (job) pts.push([job.restaurant.lat, job.restaurant.lng], [job.drop.lat, job.drop.lng]);
    if (next) pts.push([next.drop.lat, next.drop.lng]);
    if (self) pts.push([self.lat, self.lng]);
    return pts;
  }, [job, next, self]);
  // refit when the job (or its phase) changes, and once when the first GPS fix arrives
  const fitKey = `${job?.order_id ?? "idle"}:${job?.phase ?? ""}:${self ? "me" : ""}`;

  const gpsAge = self ? Math.max(0, Math.round((now - self.at) / 1000)) : null;
  const kmh = self?.speed != null ? Math.round(self.speed * 3.6) : null;

  return (
    <section className={`tile flush rd-wide rd-map ${next ? "rd-map-short" : ""}`}>
      <Map label="Your delivery map" dark center={AREA_CENTRE} zoom={14} markers={markers} routes={routes} fit={fit} fitKey={fitKey}>
        <div className="rd-hud">
          {kmh !== null && <span className="num">{kmh} km/h</span>}
          <span className="num">{gpsAge !== null ? `GPS ● ${gpsAge} s` : "GPS off"}</span>
          {job && <span className="num">{inr(job.pay_preview_paise)}</span>}
        </div>
      </Map>
    </section>
  );
}

function useNow(every: number): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const t = window.setInterval(() => setNow(Date.now()), every);
    return () => window.clearInterval(t);
  }, [every]);
  return now;
}

// ── job / idle ───────────────────────────────────────────────────────────────────────────────

// v3 batching: a ready order still waits for its partner; both leave the counter together.
function waitingFor(job: Job, next: Job | null): Job | null {
  return next && job.phase !== "to_customer" && next.status !== "ready" && next.status !== "picked_up" ? next : null;
}

function JobTile({ job, next }: { job: Job; next: Job | null }) {
  const bagged = job.phase === "to_customer" ? job.items_count : job.items_count + (next?.items_count ?? 0);
  const items = `${bagged} item${bagged === 1 ? "" : "s"}`;
  const partner = waitingFor(job, next);
  const dropKm = km(haversine([job.restaurant.lat, job.restaurant.lng], [job.drop.lat, job.drop.lng]));
  const ride = job.leg ? ` · ${etaLabel(job.leg.duration_s, job.leg.method)} ride` : "";
  const ready = job.status === "ready" && !partner;

  if (job.phase === "to_customer") {
    return (
      <section className="tile lemon rd-wide rd-job spring" key={`${job.order_id}-drop`} aria-live="polite">
        <small>
          Drop · {job.number} · {job.payment === "cod" ? `COD ${inr(job.total_paise)}` : "Paid"}
        </small>
        <b>{job.drop.line}</b>
        <p>
          For {job.customer_first_name} · {items}
          {ride}
        </p>
        {job.note && <p className="rd-note">Note: {job.note}</p>}
        <ItemList job={job} />
        {next && <NextDrop next={next} />}
      </section>
    );
  }

  const heading =
    job.phase === "waiting"
      ? "At the counter, waiting for the kitchen"
      : next
        ? `Pickup · ${job.number} + ${next.number} · two bags`
        : `Pickup · ${job.number} · then ${dropKm} to the drop`;
  return (
    <section className="tile sky rd-wide rd-job spring" key={`${job.order_id}-pickup`} aria-live="polite">
      <small>{heading}</small>
      <b>{job.restaurant.name}</b>
      <p>
        {job.restaurant.line} · {items} · {ready ? "ready, go!" : partner && job.status === "ready" ? `waiting for ${partner.number}` : "kitchen is cooking"}
        {job.phase === "to_restaurant" ? ride : ""} · you earn {inr(job.pay_preview_paise + (next?.pay_preview_paise ?? 0))}
      </p>
      <ItemList job={job} bag={next ? job.number : undefined} />
      {next && <ItemList job={next} bag={next.number} />}
      {next && <NextDrop next={next} first={job} />}
    </section>
  );
}

// v3 batching: two orders from one kitchen, one pickup, the nearer door first.
function NextDrop({ next, first }: { next: Job; first?: Job }) {
  return (
    <ol className="rd-stops" aria-label="Drops in order">
      {first && (
        <li>
          <b className="num">1</b> {first.drop.line} · {first.customer_first_name} · {first.number}
        </li>
      )}
      <li>
        <b className="num">{first ? 2 : "Then"}</b> {next.drop.line} · {next.customer_first_name} · {next.number}
        {next.payment === "cod" ? ` · COD ${inr(next.total_paise)}` : ""}
      </li>
    </ol>
  );
}

function ItemList({ job, bag }: { job: Job; bag?: string }) {
  if (job.items.length === 0) return null;
  return (
    <details className="rd-items">
      <summary>What&apos;s in the bag{bag ? ` for ${bag}` : ""}</summary>
      <ul>
        {job.items.map((it, i) => (
          <li key={`${it.name}-${i}`}>
            <span role="img" className={`veg ${it.is_veg ? "" : "non"}`} aria-label={it.is_veg ? "Veg" : "Non-veg"} />
            <span className="num">{it.qty} ×</span> {it.name}
          </li>
        ))}
      </ul>
    </details>
  );
}

function IdleTiles({ me, offered, onChange }: { me: RiderMe; offered: boolean; onChange: (m: RiderMe) => void }) {
  const demo = useMe()?.is_demo ?? false;
  const [asking, setAsking] = useState(false);
  const offline = me.rider.status === "offline";
  // Real dispatch only rings a phone with a live GPS fix, which a desktop browser often can't give.
  const sample = async () => {
    setAsking(true);
    try {
      onChange(await api<RiderMe>("/rider/demo-offer", { method: "POST" }));
    } catch (err) {
      toast("Couldn't send a sample offer", errorMessage(err));
    } finally {
      setAsking(false);
    }
  };
  return (
    <>
      {!offered && (
        <section className="tile lav rd-wide rd-job spring">
          <small>{offline ? "Off duty" : "Waiting for work"}</small>
          <b>{offline ? "You're offline" : "No job right now"}</b>
          <p>
            {offline
              ? "Switch Taking jobs on when you're ready to ride."
              : "Offers arrive when a kitchen near you accepts an order, and dispatch only finds riders sharing their location (below)."}
          </p>
          {demo && !offline && (
            <>
              <p className="muted" style={{ marginTop: 6 }}>
                No GPS on this device? See the 30-second offer now: the demo sends you a real order from a kitchen nearby.
              </p>
              <button type="button" className="btn rd-touch" style={{ marginTop: 10 }} disabled={asking} onClick={() => void sample()}>
                {asking ? "Sending…" : "Send me a sample offer"}
              </button>
            </>
          )}
        </section>
      )}
      <section className="tile mint rd-stat spring">
        <span className="label">Today</span>
        <b className="num">{me.today.deliveries}</b>
        <span>deliver{me.today.deliveries === 1 ? "y" : "ies"}</span>
      </section>
      <section className="tile peach rd-stat spring">
        <span className="label">Earned today</span>
        <b className="num">{inr(me.today.pay_paise)}</b>
        <span>
          paid per drop · <a href="/rider/earnings">All earnings</a>
        </span>
      </section>
    </>
  );
}

// ── the offer: 30 s to say yes ───────────────────────────────────────────────────────────────

const RING_R = 26;
const RING_C = 2 * Math.PI * RING_R;

function OfferCard({
  offer,
  onAnswered,
  reload,
}: {
  offer: RiderOffer;
  onAnswered: (fn: (m: RiderMe | null) => RiderMe | null) => void;
  reload: () => Promise<void>;
}) {
  // The deadline on this phone's clock: the server says how many seconds are left, not when.
  const [deadline] = useState(() => Date.now() + offer.expires_in_s * 1000);
  const total = 30;
  const now = useNow(250);
  const left = Math.max(0, Math.ceil((deadline - now) / 1000));
  const [busy, setBusy] = useState<"accept" | "decline" | null>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const job = offer.job;
  const dropKm = km(haversine([job.restaurant.lat, job.restaurant.lng], [job.drop.lat, job.drop.lng]));

  // Land keyboard and screen-reader users on the offer the moment it arrives.
  useEffect(() => heading.current?.focus(), []);
  useEffect(() => {
    if (left === 0 && !busy) void reload();
  }, [left, busy, reload]);

  const answer = async (to: "accept" | "decline") => {
    setBusy(to);
    try {
      const next = await api<Job | null>(`/rider/offers/${offer.id}/${to}`, { method: "POST" });
      onAnswered((m) => (m ? { ...m, offer: null, job: next ?? m.job } : m));
      if (to === "accept") toast("Job accepted", `Head to ${job.restaurant.name}.`, "ok");
    } catch (err) {
      toast(errorMessage(err));
    } finally {
      setBusy(null);
      void reload();
    }
  };

  return (
    <section className="tile lemon rd-wide rd-offer spring" aria-labelledby="offer-h" aria-describedby="offer-d">
      <div className="rd-offer-top">
        <div style={{ minWidth: 0 }}>
          <small>New job offer</small>
          <h2 id="offer-h" ref={heading} tabIndex={-1}>
            {job.restaurant.name}
          </h2>
          <p id="offer-d">
            Pickup {job.restaurant.line}, then {dropKm} to the drop. {job.items_count} item{job.items_count === 1 ? "" : "s"}, you earn{" "}
            {inr(job.pay_preview_paise)}.
          </p>
        </div>
        <div className={`rd-ring ${left <= 10 ? "low" : ""}`} role="timer" aria-label={`${left} seconds left to accept`}>
          <svg viewBox="0 0 60 60" aria-hidden="true">
            <circle cx="30" cy="30" r={RING_R} className="rd-ring-track" />
            <circle
              cx="30"
              cy="30"
              r={RING_R}
              className="rd-ring-left"
              strokeDasharray={RING_C}
              strokeDashoffset={RING_C * (1 - left / total)}
            />
          </svg>
          <b className="num" aria-hidden="true">{left}</b>
        </div>
      </div>
      {/* announced once at 10 s left, not every second */}
      <p className="sr-only" aria-live="assertive">{left === 10 ? "10 seconds left to accept" : ""}</p>
      <div className="rd-offer-actions">
        <button type="button" className="btn rd-touch rd-accept" disabled={busy !== null} onClick={() => void answer("accept")}>
          {busy === "accept" ? "Accepting…" : "Accept"}
        </button>
        <button type="button" className="btn ghost rd-touch" disabled={busy !== null} onClick={() => void answer("decline")}>
          {busy === "decline" ? "Passing…" : "Decline"}
        </button>
      </div>
    </section>
  );
}

// ── online / offline ─────────────────────────────────────────────────────────────────────────

function OnlineTile({ me, onChange }: { me: RiderMe; onChange: (m: RiderMe) => void }) {
  const [saving, setSaving] = useState(false);
  const status = me.rider.status;
  const online = status !== "offline";
  const flip = async () => {
    setSaving(true);
    try {
      onChange(await api<RiderMe>("/rider/status", { body: { status: online ? "offline" : "available" } }));
    } catch (err) {
      toast(errorMessage(err));
    } finally {
      setSaving(false);
    }
  };
  return (
    <section className="tile rd-wide rd-share">
      <div className="between">
        <span id="online-label" className="rd-share-title">
          Taking jobs
        </span>
        <button
          type="button"
          role="switch"
          aria-checked={online}
          aria-labelledby="online-label"
          aria-describedby="online-help"
          className="switch rd-switch"
          disabled={saving || status === "busy"}
          onClick={() => void flip()}
        />
      </div>
      <p id="online-help" className="muted" role="status">
        {status === "busy"
          ? "On a job. Finish it to go offline."
          : online
            ? "Online. Offers from nearby kitchens appear here for 30 seconds, while you share your location."
            : "Offline. No offers until you switch this back on."}
      </p>
    </section>
  );
}

// ── share toggle ─────────────────────────────────────────────────────────────────────────────

const AWAKE: Record<WakeState, string | null> = {
  off: null,
  on: "Screen stays on while you ride, so your location keeps flowing.",
  unsupported: "This browser can't keep the screen on: keep it awake yourself while you ride, or your location pauses.",
  denied: "Your phone wouldn't keep the screen on (battery saver?): keep it awake yourself while you ride.",
};

function ShareTile({
  on,
  onChange,
  uplink,
  awake,
}: {
  on: boolean;
  onChange: (on: boolean) => void;
  uplink: Uplink;
  awake: WakeState;
}) {
  const text: Record<Uplink["status"], string> = {
    off: "Off. Switch it on and the customer watches you ride. Dispatch only sends new jobs to riders sharing their location.",
    asking: "Asking your phone for GPS… allow location when it asks.",
    on: `On · sent ${uplink.sent} fix${uplink.sent === 1 ? "" : "es"}`,
    denied:
      "Location is blocked for this site. Tap the 🔒 next to the address, allow Location, then switch this off and on again.",
    unavailable: "This browser can't share GPS. Try Chrome or Safari on a phone.",
    error: uplink.error ?? "GPS hiccup, still trying…",
  };
  return (
    <section className="tile rd-wide rd-share">
      <div className="between">
        <span id="share-label" className="rd-share-title">
          Share my location
        </span>
        <button
          type="button"
          role="switch"
          aria-checked={on}
          aria-labelledby="share-label"
          className="switch rd-switch"
          onClick={() => onChange(!on)}
        />
      </div>
      <p className={uplink.status === "denied" || uplink.status === "error" ? "error-text" : "muted"} role="status">
        {text[uplink.status]}
      </p>
      {on && AWAKE[awake] && (
        <p className={awake === "on" ? "muted" : "error-text"} style={{ marginTop: 6 }}>
          {AWAKE[awake]}
        </p>
      )}
      {uplink.relay && uplink.status === "on" && (
        <span className="chip lemon" title="Your phone is far from Bengaluru, so its movement is replayed in Koramangala">
          Relay: your steps, moved to Koramangala
        </span>
      )}
    </section>
  );
}

// ── the two big buttons ──────────────────────────────────────────────────────────────────────

function Actions({ job, next, busy, onStep }: { job: Job; next: Job | null; busy: Step | null; onStep: (s: Step) => void }) {
  const partner = waitingFor(job, next);
  const canPick = job.status === "ready" && !partner;
  const canDrop = job.status === "picked_up";
  const pickWhy = canPick
    ? "Food is ready"
    : job.status === "picked_up"
      ? "Already picked up"
      : partner && job.status === "ready"
        ? `Waiting for ${partner.number}`
        : "Kitchen is still cooking";
  const dropWhy = canDrop ? `Hand it to ${job.customer_first_name}` : "After pickup";
  // One bar pinned to the bottom of the screen: the next step is always under the thumb.
  return (
    <div className="rd-wide rd-actions">
      <button
        type="button"
        className={`tile rd-big ${canPick ? "go respring" : "off"}`}
        disabled={!canPick || busy !== null}
        onClick={() => onStep("picked_up")}
        aria-describedby="pick-why"
      >
        <span>{busy === "picked_up" ? "Saving…" : "Picked up"}</span>
        <small id="pick-why">{pickWhy}</small>
      </button>
      <button
        type="button"
        className={`tile rd-big ${canDrop ? "go respring" : "off"}`}
        disabled={!canDrop || busy !== null}
        onClick={() => onStep("delivered")}
        aria-describedby="drop-why"
      >
        <span>{busy === "delivered" ? "Saving…" : "Delivered"}</span>
        <small id="drop-why">{dropWhy}</small>
      </button>
    </div>
  );
}

// ── install (v3) ─────────────────────────────────────────────────────────────────────────────

type InstallPrompt = Event & { prompt: () => Promise<void>; userChoice: Promise<{ outcome: string }> };

/** Chrome / Edge / Android offer "Install"; iPhone needs Share → Add to Home Screen. Hidden once
 * installed (standalone) or dismissed. */
function InstallTile() {
  const [ask, setAsk] = useState<InstallPrompt | null>(null);
  const [ios, setIos] = useState(false);
  const [hidden, setHidden] = useState(true);
  useEffect(() => {
    const standalone = window.matchMedia("(display-mode: standalone)").matches || (navigator as { standalone?: boolean }).standalone;
    let dismissed = false;
    try {
      dismissed = window.localStorage.getItem("platter.install.dismissed") === "1";
    } catch {
      // storage blocked: ask again next time
    }
    if (standalone || dismissed) return;
    const onPrompt = (e: Event) => {
      e.preventDefault();
      setAsk(e as InstallPrompt);
      setHidden(false);
    };
    window.addEventListener("beforeinstallprompt", onPrompt);
    if (/iphone|ipad|ipod/i.test(navigator.userAgent)) {
      setIos(true);
      setHidden(false);
    }
    return () => window.removeEventListener("beforeinstallprompt", onPrompt);
  }, []);
  if (hidden) return null;
  const dismiss = () => {
    setHidden(true);
    try {
      window.localStorage.setItem("platter.install.dismissed", "1");
    } catch {
      // ignore
    }
  };
  const install = async () => {
    if (!ask) return;
    await ask.prompt();
    const { outcome } = await ask.userChoice;
    if (outcome === "accepted") setHidden(true);
    setAsk(null);
  };
  return (
    <section className="tile sky rd-wide rd-share" aria-labelledby="install-h">
      <span id="install-h" className="rd-share-title">
        Put Platter Rider on your home screen
      </span>
      <p className="muted" style={{ marginTop: 4 }}>
        {ios ? "Tap Share, then Add to Home Screen: it opens full screen, like an app." : "It opens full screen, like an app, and job offers reach you as notifications."}
      </p>
      <div className="row" style={{ marginTop: 10, gap: 8 }}>
        {ask && (
          <button type="button" className="btn rd-touch" onClick={() => void install()}>
            Install
          </button>
        )}
        <button type="button" className="btn ghost rd-touch" onClick={dismiss}>
          Not now
        </button>
      </div>
    </section>
  );
}
