"use client";

// S15 `/o/[code]`: one link, many phones. Before checkout it is the shared cart: the restaurant's
// menu, every member's lines under their name, live over `/api/groups/{code}/events` (the server
// sends the whole cart whenever it changes, so every phone shows the same thing). A browser joins
// once with a name; it can change only its own lines, the host can remove anyone's.
import Image from "next/image";
import Link from "next/link";
import { useCallback, useEffect, useMemo, useState } from "react";
import { DishRow } from "@/components/site/RestaurantScreen";
import { api, ApiError, errorMessage, type GroupLine, type GroupView, type RestaurantOut } from "@/lib/api";
import { clock, inr } from "@/lib/format";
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
  const [menu, setMenu] = useState<RestaurantOut | null>(null);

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
      toast("Stopped sharing", "The link no longer works for anyone.", "ok");
      setGone(true);
    } catch (err) {
      toast("Couldn't stop sharing", errorMessage(err));
    }
  };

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
          <h1 style={{ fontSize: 20 }}>Ordering together from {view.restaurant.name}</h1>
          <p style={{ fontSize: 13, color: "var(--ink2)" }}>
            {view.host_name} checks out and pays · {view.members.length} {view.members.length === 1 ? "person" : "people"} in
          </p>
        </div>
        {open && (
          <div className="row" style={{ flexWrap: "wrap", gap: 6 }}>
            {stream.connected && !stream.stale ? <span className="chip mint live">Live</span> : <span className="chip peach">{stream.lastFrameAt ? "Reconnecting…" : "Connecting…"}</span>}
            {view.expires_at && <span className="chip white">Open until {clock(view.expires_at)}</span>}
          </div>
        )}
      </div>

      {view.status === "expired" && (
        <div className="tile peach spring">
          <h2 style={{ fontSize: 18 }}>This group cart expired</h2>
          <p style={{ fontSize: 14 }}>A shared cart stays open for an hour after its last change (three hours at most). Ask {view.host_name} to start a new one.</p>
        </div>
      )}

      {open && <ShareTile code={code} big={fresh && view.is_host} onStop={view.is_host ? () => stop() : undefined} />}

      {open && !view.me && <JoinTile host={view.host_name} onJoin={(name) => act(`/groups/${code}/join`, { body: { name } })} />}

      <Cart view={view} onRemove={(line) => act(`/groups/${code}/items/${line.id}`, { method: "DELETE" })} />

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
          <button className="cartbar" onClick={() => toast("Checkout", "Group checkout arrives in the next step.")}>
            <span className="num">{count} {count === 1 ? "item" : "items"} · {inr(view.subtotal_paise)}</span>
            <span className="go">Checkout →</span>
          </button>
        ) : (
          <div className="cartbar" role="status">
            <span className="num">
              You: {mine.reduce((n, l) => n + l.qty, 0)} · {inr(mine.reduce((n, l) => n + l.qty * l.price_paise, 0))}
            </span>
            <span className="go" style={{ background: "var(--lemon)", color: "var(--ink)" }}>{view.host_name} pays</span>
          </div>
        )
      )}
    </main>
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
        <input className="input" value={name} onChange={(e) => setName(e.target.value)} maxLength={40} autoComplete="given-name" required aria-describedby="join-help" />
        <small id="join-help" className="muted">Shown next to your dishes. No account needed.</small>
      </label>
      <button className="btn" disabled={busy || !name.trim()}>{busy ? "Joining…" : "Join the order"}</button>
    </form>
  );
}

function Cart({ view, onRemove }: { view: GroupView; onRemove: (line: GroupLine) => void }) {
  const byMember = useMemo(() => {
    const out = new Map<string, GroupLine[]>();
    for (const l of view.items) out.set(l.member_name, [...(out.get(l.member_name) ?? []), l]);
    return [...out.entries()];
  }, [view.items]);
  const open = view.status === "open";
  return (
    <section className="tile totals group-cart" aria-labelledby="gcart-h">
      <h2 id="gcart-h" className="label" style={{ marginBottom: 6 }}>The cart</h2>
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
                  <button className="chip white" onClick={() => onRemove(l)} aria-label={`Remove ${l.qty} × ${l.name} (${member})`}>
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
