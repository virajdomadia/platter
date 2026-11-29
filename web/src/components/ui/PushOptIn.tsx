"use client";

// Asks once, at the moment it matters (after an order, on the board, going online). Hidden when
// push is unsupported, switched off, or already on; a blocked permission says where to fix it. The
// shared demo accounts get no push (it would ring every visitor's phone), and say so.
import { useEffect, useRef, useState } from "react";
import { usePush } from "@/lib/push";
import { useMe } from "@/lib/session";
import { toast } from "@/lib/toast";

const BLOCKED = "Notifications are blocked for this site. Allow them in the browser's site settings to get alerts with the tab closed.";
const DEMO = "Notifications are off in the demo: every visitor shares this account, so they would ring strangers' phones. Sign up with your own email to get them.";

export function PushOptIn({
  children,
  className = "",
  compact = false,
}: {
  children: React.ReactNode;
  className?: string;
  compact?: boolean; // a header button; `children` becomes its description
}) {
  const { state, enable, busy } = usePush();
  const demo = useMe()?.is_demo ?? false;
  // Turned on here and now: the button gives way to a status that keeps focus (not <body>).
  const [asked, setAsked] = useState(false);
  const [hidden, setHidden] = useState(false); // an explanation can be put away; an offer stays
  const done = useRef<HTMLParagraphElement>(null);
  useEffect(() => {
    if (asked && state === "on") done.current?.focus();
  }, [asked, state]);
  if (asked && state === "on") {
    return (
      <p ref={done} tabIndex={-1} role="status" className={`tile push-optin ${compact ? "push-done" : className}`}>
        Notifications on.
      </p>
    );
  }
  if (state === "loading" || state === "unsupported" || (state === "on" && !demo)) return null;
  const note = demo || state === "denied";
  const turnOn = () => {
    setAsked(true);
    void enable();
  };
  if (compact) {
    if (demo || state === "denied") {
      // Not a dead end that vanishes: the chip stays and says why (a tap shows the whole reason).
      const why = demo ? DEMO : BLOCKED;
      return (
        <button type="button" className="btn small ghost" aria-disabled="true" onClick={() => toast(demo ? "No notifications in the demo" : "Notifications blocked", why)}>
          {demo ? "No alerts in demo" : "Notifications blocked"}
          <span className="sr-only">: {why}</span>
        </button>
      );
    }
    return (
      <button type="button" className="btn small ghost" onClick={turnOn} disabled={busy} title={String(children)}>
        {busy ? "Turning on…" : "Notify me"}
        <span className="sr-only">: {children}</span>
      </button>
    );
  }
  if (hidden) return null;
  return (
    <div className={`tile push-optin ${className}`} role="note">
      <span>{demo ? DEMO : state === "denied" ? BLOCKED : children}</span>
      {note && (
        <button type="button" className="btn small ghost" onClick={() => setHidden(true)}>
          Got it
        </button>
      )}
      {state === "off" && !demo && (
        <button type="button" className="btn small" onClick={turnOn} disabled={busy}>
          {busy ? "Turning on…" : "Turn on notifications"}
        </button>
      )}
    </div>
  );
}
