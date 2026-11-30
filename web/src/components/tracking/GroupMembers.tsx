"use client";

// v4, on the host's own order page: who ordered together, and the link that is now everyone's
// tracking page (the dishes above say whose they are).
import type { OrderOut } from "@/lib/api";
import { toast } from "@/lib/toast";

export function GroupMembers({ group }: { group: NonNullable<OrderOut["group"]> }) {
  const copy = async () => {
    const url = `${window.location.origin}/o/${group.code}`;
    try {
      await navigator.clipboard.writeText(url);
      toast("Link copied", "Everyone follows the same rider on it.", "ok");
    } catch {
      toast("Couldn't copy", url);
    }
  };
  return (
    <div className="tile sky group-members" style={{ marginTop: 10 }}>
      <div style={{ minWidth: 0 }}>
        <b>Ordered together</b>
        <p style={{ fontSize: 13 }}>{group.members.join(", ")}</p>
        <small className="muted">They follow the rider on the group link until delivery, never your exact address.</small>
      </div>
      <button className="btn small ghost" onClick={copy}>Copy tracking link</button>
    </div>
  );
}
