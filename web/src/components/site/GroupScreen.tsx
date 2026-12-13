"use client";

// S15 `/o/[code]`: one link, many phones. Before checkout it is the shared cart: the restaurant's
// menu, every member's lines under their name, live over `/api/groups/{code}/events` (the server
// sends the whole cart whenever it changes, so every phone shows the same thing). A browser joins
// once with a name; it can change only its own lines, the host can remove anyone's.
import Image from "next/image";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { DishRow } from "@/components/site/RestaurantScreen";
import { TrackingScreen } from "@/components/tracking/TrackingScreen";
import { api, ApiError, errorMessage, type GroupLine, type GroupView, type OrderStart, type PaymentsConfig, type Quote, type RestaurantOut } from "@/lib/api";
import { clock, etaLabel, inr, km } from "@/lib/format";
import { payOnline } from "@/lib/razorpay";
import { useEventStream } from "@/lib/stream";
import { toast } from "@/lib/toast";

const NAME_KEY = "platter.name";

function savedName(): string {
  try {
    return localStorage.getItem(NAME_KEY) ?? "";
  } catch {
    return "";
  }
}

export function GroupScreen({ code, fresh = false }: { code: string; fresh?: boolean }) {
  const [view, setView] = useState<GroupView | null>(null);
  const [gone, setGone] = useState(false);
  const [stopped, setStopped] = useState(false); // this phone is the host that stopped it
  const [menu, setMenu] = useState<RestaurantOut | null>(null);
  const [paying, setPaying] = useState(false);

  const load = useCallback(async () => {
    try {
      setView(await api<GroupView>(`/groups/${code}`));
    } catch (err) {
      if (err instanceof ApiError && err.status === 404) setGone(true);
      else toast("Couldn't load the group cart", errorMessage(err));
    }
  }, [code]);
  useEffect(() => void load(), [load]);

  const slug = view?.restaurant.slug;
  useEffect(() => {
    if (slug) api<RestaurantOut>(`/restaurants/${slug}`).then(setMenu).catch(() => undefined);
  }, [slug]);

  const stream = useEventStream(view?.status === "open" && !gone ? `/api/groups/${code}/events` : null, (name, data) => {
    if (name === "group") setView(data as GroupView);
    else if (name === "revoked") setGone(true);
  });

  /** Every change answers with the whole cart; a refusal for a reason that changed the cart's
   * state (checked out, expired) reloads it so the screen says why. */
  const act = async (path: string, init: { method?: string; body?: unknown }) => {
    try {
      setView(await api<GroupView>(path, init));
    } catch (err) {
      toast("That didn't go through", errorMessage(err));
      if (err instanceof ApiError && [404, 409, 410].includes(err.status)) void load();
    }
  };

  const stop = async () => {
    try {
      await api(`/groups/${code}`, { method: "DELETE" });
      setStopped(true);
      setGone(true);
    } catch (err) {
      toast("Couldn't stop sharing", errorMessage(err));
    }
  };

  const said = useCartNews(view);
  const joined = !!view?.me;
  const cartHeading = useRef<HTMLHeadingElement>(null);
  const loaded = !!view;
  const wasJoined = useRef<boolean | null>(null); // null until the first load
  useEffect(() => {
    if (!loaded) return;
    if (joined && wasJoined.current === false) cartHeading.current?.focus(); // the join form just went away
    wasJoined.current = joined;
  }, [joined, loaded]);

  if (gone && stopped) {
    return (
      <main id="main" className="page narrow">
        <div className="tile peach spring">
          <h1 style={{ fontSize: 22 }}>You stopped sharing</h1>
          <p style={{ marginTop: 4 }}>The link no longer works for anyone, and the group cart is gone.</p>
          <div className="row" style={{ marginTop: 12, flexWrap: "wrap", gap: 8 }}>
            {view && <Link className="btn" href={`/r/${view.restaurant.slug}`}>Start again</Link>}
            <Link className="btn ghost" href="/">Browse kitchens</Link>
          </div>
        </div>
      </main>
    );
  }
  if (gone) {
    return (
      <main id="main" className="page narrow">
        <div className="tile peach spring">
          <h1 style={{ fontSize: 22 }}>This link doesn&apos;t work</h1>
          <p style={{ marginTop: 4 }}>The host may have stopped sharing it, or it was copied wrong. Ask them for a fresh link.</p>
          <Link className="btn" href="/" style={{ marginTop: 12 }}>Browse kitchens</Link>
        </div>
      </main>
    );
  }
  if (!view) return <main id="main" className="page narrow"><div className="skeleton" style={{ height: 420 }} /></main>;
  if (view.status === "checked_out" && view.order) {
    // the same link is now everyone's tracking page, following the order through the group
    return <TrackingScreen initial={view.order} member={view.me?.name} streamUrl={`/api/groups/${code}/events`} hostOrderId={view.order_id} />;
  }

  const open = view.status === "open";
  const mine = view.items.filter((i) => i.mine);
  const count = view.items.reduce((n, i) => n + i.qty, 0);
  const struck = new Set(view.items.filter((i) => !i.available).map((i) => i.menu_item_id));

  return (
    <main id="main" className="page narrow menu-page group-page">
      <div className="tile lav spring group-head">
        {view.restaurant.cover && (
          <Image src={view.restaurant.cover.url} alt="" width={96} height={72} style={{ width: 64, height: 48, borderRadius: 12, objectFit: "cover" }} />
        )}
        <div style={{ minWidth: 0 }}>
          <h1 style={{ fontSize: 20 }}>Ordering together from {view.restaurant.name}{open ? "" : " (closed)"}</h1>
          <p style={{ fontSize: 13, color: "var(--ink2)" }}>
            {view.host_name} checks out and pays · {view.members.length} {view.members.length === 1 ? "person" : "people"} in
          </p>
        </div>
        {open && (
          <div className="row" style={{ flexWrap: "wrap", gap: 6 }}>
            {stream.paused ? <span className="chip lemon">Paused · tap to resume</span> : stream.connected && !stream.stale ? <span className="chip mint live">Live</span> : <span className="chip peach">{stream.lastFrameAt ? "Reconnecting…" : "Connecting…"}</span>}
            {view.expires_at && <span className="chip white">Open until {clock(view.expires_at)}</span>}
          </div>
        )}
      </div>

      {view.status === "expired" && (
        <div className="tile peach spring">
          <h2 style={{ fontSize: 18 }}>This group link has closed</h2>
          <p style={{ fontSize: 14 }}>Nothing more can be added. Ask {view.host_name} for a new link, or order for yourself.</p>
          <Link className="btn" href="/" style={{ marginTop: 12 }}>Browse kitchens</Link>
        </div>
      )}

      {open && <ShareTile code={code} big={fresh && view.is_host} onStop={view.is_host ? () => stop() : undefined} />}

      {open && !view.me && <JoinTile host={view.host_name} onJoin={(name) => act(`/groups/${code}/join`, { body: { name } })} />}

      <p className="sr-only" role="status" aria-live="polite">{said}</p>
      <Cart view={view} headingRef={cartHeading} onRemove={(line) => act(`/groups/${code}/items/${line.id}`, { method: "DELETE" })} />

      {open && view.me && menu && (
        <>
          <h2 style={{ fontSize: 17, margin: "18px 4px 4px" }}>Add from the menu</h2>
          <nav className="cat-chips" aria-label="Menu sections">
            {menu.categories.map((c) => (
              <a key={c.id} className="chip white" href={`#cat-${c.id}`}>{c.name}</a>
            ))}
          </nav>
          {menu.categories.map((c) => (
            <section key={c.id} id={`cat-${c.id}`} aria-labelledby={`h-${c.id}`} style={{ scrollMarginTop: 90 }}>
              <h3 id={`h-${c.id}`} style={{ fontSize: 15, margin: "14px 4px 8px" }}>{c.name}</h3>
              <div className="menu-grid">
                {c.items.map((item) => {
                  const qty = mine.find((l) => l.menu_item_id === item.id)?.qty ?? 0;
                  const delta = (d: number) => act(`/groups/${code}/items`, { body: { menu_item_id: item.id, qty_delta: d } });
                  // the menu was read once; the live cart knows a dish switched off since
                  const live = struck.has(item.id) ? { ...item, is_available: false } : item;
                  return <DishRow key={item.id} item={live} qty={qty} disabled={!view.restaurant.open} onAdd={() => delta(1)} onQty={(q) => delta(q - qty)} />;
                })}
              </div>
            </section>
          ))}
        </>
      )}

      {open && count > 0 && (
        view.is_host ? (
          <button className="cartbar" onClick={() => setPaying(true)} aria-label={`Check out: ${count} ${count === 1 ? "item" : "items"}, ${inr(view.subtotal_paise)}`}>
            <span className="num">{count} {count === 1 ? "item" : "items"} · {inr(view.subtotal_paise)}</span>
            <span className="go">Checkout →</span>
          </button>
        ) : view.me && (
          <div className="cartbar" role="status">
            <span className="num">
              You: {mine.reduce((n, l) => n + l.qty, 0)} · {inr(mine.reduce((n, l) => n + l.qty * l.price_paise, 0))}
            </span>
            <span className="go" style={{ background: "var(--lemon)", color: "var(--ink)" }}>{view.host_name} pays</span>
          </div>
        )
      )}
      {paying && <CheckoutSheet code={code} view={view} onClose={() => setPaying(false)} onChanged={load} />}
    </main>
  );
}

/** The host's checkout: the API's quote for everyone's lines, cash or Razorpay, one order. */
function CheckoutSheet({ code, view, onClose, onChanged }: { code: string; view: GroupView; onClose: () => void; onChanged: () => void }) {
  const router = useRouter();
  const [quote, setQuote] = useState<Quote | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [config, setConfig] = useState<PaymentsConfig | null>(null);
  const [payment, setPayment] = useState<"cod" | "razorpay">("cod");
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [pending, setPending] = useState<OrderStart | null>(null);
  const struck = view.items.some((i) => !i.available);
  const sheet = useRef<HTMLDivElement>(null);

  useEffect(() => {
    api<Quote>(`/groups/${code}/quote`, { method: "POST" }).then(setQuote, (err) => setProblem(errorMessage(err)));
    api<PaymentsConfig>("/orders/config").then(setConfig, () => setConfig({ razorpay_key_id: null }));
  }, [code, view.items.length, view.subtotal_paise]);
  useEffect(() => {
    // a modal sheet: focus moves in, Tab stays in, and focus goes back to the bar on close
    const back = document.activeElement as HTMLElement | null;
    sheet.current?.querySelector<HTMLElement>("button")?.focus();
    const keys = (e: KeyboardEvent) => {
      if (e.key === "Escape") return onClose();
      if (e.key !== "Tab" || !sheet.current) return;
      const all = [...sheet.current.querySelectorAll<HTMLElement>("button:not([disabled]), textarea, a[href]")].filter((el) => el.tabIndex >= 0);
      const [first, last] = [all[0], all[all.length - 1]];
      if (e.shiftKey && document.activeElement === first) {
        e.preventDefault();
        last?.focus();
      } else if (!e.shiftKey && document.activeElement === last) {
        e.preventDefault();
        first?.focus();
      }
    };
    window.addEventListener("keydown", keys);
    return () => {
      window.removeEventListener("keydown", keys);
      back?.focus();
    };
  }, [onClose]);
  const canRazorpay = !!config?.razorpay_key_id;
  const arrows = (e: React.KeyboardEvent) => {
    if (!["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(e.key) || !canRazorpay) return;
    e.preventDefault();
    const next = payment === "cod" ? "razorpay" : "cod";
    setPayment(next);
    sheet.current?.querySelector<HTMLElement>(`[data-pay="${next}"]`)?.focus();
  };

  const pay = (start: OrderStart) =>
    payOnline(start, (id) => router.push(`/orders/${id}`), () => {
      setPending(start);
      toast("Payment window closed", "The order is saved for 15 minutes. Pay now, or it lapses.");
    });

  const place = async () => {
    if (!quote) return;
    setBusy(true);
    try {
      const start = await api<OrderStart>(`/groups/${code}/checkout`, {
        body: { payment, note: note.trim() || undefined, expected_total_paise: quote.total_paise },
      });
      if (payment === "cod") router.push(`/orders/${start.order.id}`);
      else await pay(start);
    } catch (err) {
      if (err instanceof ApiError && err.code === "price_changed") {
        setQuote(err.details.quote as Quote);
        toast("The total changed", "Delivery is priced on the road distance. Check the new total, then place it again.");
      } else {
        toast("Couldn't place the order", errorMessage(err));
        if (err instanceof ApiError && [404, 409, 410].includes(err.status)) {
          onChanged();
          onClose();
        }
      }
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      <div className="sheet-dim" onClick={onClose} />
      <div className="sheet" role="dialog" aria-modal="true" aria-labelledby="gpay-h" ref={sheet}>
        <div className="between" style={{ margin: "0 4px 10px" }}>
          <h2 id="gpay-h" style={{ fontSize: 18 }}>Check out for {view.members.length} {view.members.length === 1 ? "person" : "people"}</h2>
          <button className="chip white" onClick={onClose} aria-label="Close checkout">✕</button>
        </div>
        <div className="stack">
          {pending ? (
            <div className="tile sky">
              <b>{pending.order.number} is waiting for payment</b>
              <p style={{ fontSize: 13 }}>Everyone&apos;s dishes are in it. Finish paying within 15 minutes.</p>
              <button className="btn small" style={{ marginTop: 8 }} onClick={() => pay(pending)}>Pay now</button>
            </div>
          ) : struck ? (
            <div className="tile peach">
              <b>Remove the sold-out dishes first</b>
              <p style={{ fontSize: 13 }}>They&apos;re struck through in the cart.</p>
            </div>
          ) : (
            <>
              <section className="tile totals" aria-busy={!quote && !problem}>
                {quote ? (
                  <>
                    <div><span>Items</span><span className="num">{inr(quote.subtotal_paise)}</span></div>
                    <div><span>Delivery · {km(quote.distance_m)} {quote.method === "line" ? "(estimated)" : "by road"}</span><span className="num">{inr(quote.delivery_fee_paise)}</span></div>
                    <div><span>Platform fee</span><span className="num">{inr(quote.platform_fee_paise)}</span></div>
                    <div className="t"><span>Total</span><span className="num">{inr(quote.total_paise)}</span></div>
                    <p className="muted" style={{ fontSize: 12, marginTop: 4 }}>Arrives in about {etaLabel(quote.eta_s, quote.method)}. Everyone follows it on this link.</p>
                  </>
                ) : problem ? (
                  <p className="error-text">{problem}</p>
                ) : (
                  <div className="skeleton" style={{ height: 90 }} />
                )}
              </section>
              <div className="grid2" role="radiogroup" aria-label="How to pay" onKeyDown={arrows}>
                <button className={`tile mint pay ${payment === "cod" ? "on" : ""}`} role="radio" data-pay="cod" aria-checked={payment === "cod"} tabIndex={payment === "cod" ? 0 : -1} onClick={() => setPayment("cod")}>
                  <span aria-hidden="true">💵</span>Cash<small>pay the rider</small>
                </button>
                <button className={`tile sky pay ${payment === "razorpay" ? "on" : ""}`} role="radio" data-pay="razorpay" aria-checked={payment === "razorpay"} tabIndex={payment === "razorpay" ? 0 : -1} disabled={!canRazorpay} onClick={() => setPayment("razorpay")}>
                  <span aria-hidden="true">💳</span>Razorpay<small>{canRazorpay ? "test mode" : "off in this demo"}</small>
                </button>
              </div>
              <label className="tile" style={{ display: "grid", gap: 6 }}>
                <span className="label">Note to the kitchen</span>
                <textarea className="input" maxLength={280} placeholder="Extra chutney, less spicy…" value={note} onChange={(e) => setNote(e.target.value)} />
              </label>
              <button className="btn" onClick={place} disabled={!quote || busy}>
                {busy ? "Placing…" : quote ? `Place order · ${inr(quote.total_paise)}` : "Pricing…"}
              </button>
            </>
          )}
        </div>
      </div>
    </>
  );
}

function ShareTile({ code, big, onStop }: { code: string; big: boolean; onStop?: () => void }) {
  const [sure, setSure] = useState(false); // two taps: stopping can't be undone
  const url = typeof window === "undefined" ? `/o/${code}` : `${window.location.origin}/o/${code}`;
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(url);
      toast("Link copied", "Send it to whoever is eating with you.", "ok");
    } catch {
      toast("Couldn't copy", url);
    }
  };
  const share = async () => {
    try {
      await navigator.share({ title: "Order together on Platter", text: "Add what you'd like, I'll check out.", url });
    } catch (err) {
      if ((err as Error).name !== "AbortError") void copy();
    }
  };
  const canShare = typeof navigator !== "undefined" && "share" in navigator;
  return (
    <div className={`tile ${big ? "sky spring" : ""} share-tile`}>
      <div style={{ minWidth: 0 }}>
        <b>{big ? "Now send this link" : "Invite more people"}</b>
        <p className="muted" style={{ fontSize: 12, overflowWrap: "anywhere" }}>{big ? "Friends open it on their phones and add what they want. No account needed." : url}</p>
      </div>
      <div className="row" style={{ gap: 6 }}>
        {canShare && <button className="btn small" onClick={share}>Share</button>}
        <button className={`btn small ${canShare ? "ghost" : ""}`} onClick={copy}>Copy link</button>
        {onStop && (
          <button className={`btn small ${sure ? "coral" : "ghost"}`} onClick={sure ? onStop : () => setSure(true)} onBlur={() => setSure(false)}>
            {sure ? "Tap again to stop" : "Stop sharing"}
          </button>
        )}
      </div>
    </div>
  );
}

function JoinTile({ host, onJoin }: { host: string; onJoin: (name: string) => Promise<void> }) {
  const [name, setName] = useState("");
  const [busy, setBusy] = useState(false);
  useEffect(() => setName(savedName()), []);
  return (
    <form
      className="tile lemon spring"
      style={{ display: "grid", gap: 8 }}
      onSubmit={async (e) => {
        e.preventDefault();
        if (!name.trim()) return;
        setBusy(true);
        try {
          localStorage.setItem(NAME_KEY, name.trim());
        } catch {
          /* private mode: asked again next time */
        }
        await onJoin(name.trim());
        setBusy(false);
      }}
    >
      <h2 style={{ fontSize: 18 }}>{host} is ordering. Want something?</h2>
      <label className="field">
        <span className="label">Your name</span>
        <input className="input" autoFocus value={name} onChange={(e) => setName(e.target.value)} maxLength={40} autoComplete="given-name" required aria-describedby="join-help" />
        <small id="join-help" className="muted">Shown next to your dishes. No account needed.</small>
      </label>
      <button className="btn" disabled={busy || !name.trim()}>{busy ? "Joining…" : "Join the order"}</button>
    </form>
  );
}

/** What other people just changed, for a screen reader: "Meera added Paneer Tikka. 4 items, ₹1,146".
 * Changes within a second are said together. */
function useCartNews(view: GroupView | null): string {
  const [said, setSaid] = useState("");
  const before = useRef<GroupLine[] | null>(null);
  const pending = useRef<string[]>([]);
  useEffect(() => {
    if (!view) return;
    const was = before.current;
    before.current = view.items;
    if (!was) return;
    const qty = (lines: GroupLine[], id: string) => lines.find((l) => l.id === id)?.qty ?? 0;
    pending.current.push(
      ...view.items.filter((l) => !l.mine && l.qty > qty(was, l.id)).map((l) => `${l.member_name} added ${l.name}`),
      ...was.filter((l) => !l.mine && qty(view.items, l.id) < l.qty).map((l) => `${l.name} taken out of ${l.member_name}'s part`),
    );
    if (!pending.current.length) return;
    const count = view.items.reduce((n, i) => n + i.qty, 0);
    const t = setTimeout(() => {
      setSaid(`${pending.current.join(". ")}. ${count} ${count === 1 ? "item" : "items"}, ${inr(view.subtotal_paise)}`);
      pending.current = [];
    }, 1000);
    return () => clearTimeout(t);
  }, [view]);
  return said;
}

function Cart({ view, onRemove, headingRef }: { view: GroupView; onRemove: (line: GroupLine) => void; headingRef: React.Ref<HTMLHeadingElement> }) {
  const byMember = useMemo(() => {
    const out = new Map<string, GroupLine[]>();
    for (const l of view.items) out.set(l.member_name, [...(out.get(l.member_name) ?? []), l]);
    return [...out.entries()];
  }, [view.items]);
  const open = view.status === "open";
  return (
    <section className="tile totals group-cart" aria-labelledby="gcart-h">
      <h2 id="gcart-h" className="label" style={{ marginBottom: 6 }} ref={headingRef} tabIndex={-1}>The cart</h2>
      {byMember.length === 0 && <p className="muted" style={{ fontSize: 13 }}>Nothing in it yet. {view.me ? "Add a dish from the menu below." : "Join to add a dish."}</p>}
      {byMember.map(([member, lines]) => (
        <div key={member} className="group-member">
          <b style={{ fontSize: 13 }}>
            {member}
            {lines[0].mine && <span className="chip lav" style={{ marginLeft: 6 }}>you</span>}
            {member === view.host_name && <span className="chip white" style={{ marginLeft: 6 }}>host</span>}
          </b>
          {lines.map((l) => (
            <div key={l.id} className={l.available ? "" : "struck"}>
              <span>
                <span role="img" className={`veg ${l.is_veg ? "" : "non"}`} aria-label={l.is_veg ? "Veg" : "Non-veg"} /> {l.qty} × {l.name}
                {!l.available && <span className="chip peach" style={{ marginLeft: 6 }}>Sold out</span>}
              </span>
              <span className="row" style={{ gap: 6 }}>
                <span className="num">{inr(l.qty * l.price_paise)}</span>
                {open && (l.mine || view.is_host) && (
                  <button className="chip white group-x" onClick={() => onRemove(l)} aria-label={`Remove ${l.qty} × ${l.name} (${member})`}>
                    {l.available ? "✕" : "Remove"}
                  </button>
                )}
              </span>
            </div>
          ))}
        </div>
      ))}
      {byMember.length > 0 && (
        <div className="t">
          <span>Items</span>
          <span className="num">{inr(view.subtotal_paise)}</span>
        </div>
      )}
    </section>
  );
}
