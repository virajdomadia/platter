// v3 3.1: the rider's Picked up / Delivered taps survive a dead zone. A tap that can't reach the
// API is kept in IndexedDB as { idempotency_key, order_id, to, tapped_at } and replayed in tap order
// when the phone is back online. The key makes a replay safe: the API answers a key it has seen
// with the stored response and never transitions twice (`rider_ops`).
"use client";

export type Tap = { idempotency_key: string; order_id: string; to: "picked_up" | "delivered"; tapped_at: number };
export type Outcome = "done" | "drop" | "retry";

const DB = "platter-rider";
const STORE = "taps";

/** What a replayed tap's answer means: landed; refused for good (the order moved on, e.g.
 * reassigned: drop it and say so once); or try later (offline, server trouble, a signed-out
 * session, the other order of a pickup not ready yet), keeping it and everything after it. */
export function outcomeOf(status: number, code = ""): Outcome {
  if (status >= 200 && status < 300) return "done";
  if (status === 409 && code !== "stack_not_ready") return "drop";
  if (status === 422 || (status === 404 && code === "no_such_job")) return "drop";
  return "retry";
}

/** A request that hangs on a bad connection gives up, so the queue never wedges. */
export const TAP_TIMEOUT_MS = 12_000;

/** Taps in the order they were made. */
export function inOrder(taps: Tap[]): Tap[] {
  return [...taps].sort((a, b) => a.tapped_at - b.tapped_at);
}

function open(): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    const req = indexedDB.open(DB, 1);
    req.onupgradeneeded = () => req.result.createObjectStore(STORE, { keyPath: "idempotency_key" });
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

async function run<T>(mode: IDBTransactionMode, fn: (s: IDBObjectStore) => IDBRequest<T>): Promise<T> {
  const db = await open();
  try {
    return await new Promise<T>((resolve, reject) => {
      const req = fn(db.transaction(STORE, mode).objectStore(STORE));
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error);
    });
  } finally {
    db.close();
  }
}

export async function queued(): Promise<Tap[]> {
  try {
    return inOrder(await run<Tap[]>("readonly", (s) => s.getAll() as IDBRequest<Tap[]>));
  } catch {
    return []; // private mode / storage blocked: nothing was queued
  }
}

export async function enqueue(tap: Tap): Promise<void> {
  await run("readwrite", (s) => s.put(tap));
}

export async function remove(key: string): Promise<void> {
  await run("readwrite", (s) => s.delete(key));
}

export function newKey(): string {
  return typeof crypto !== "undefined" && "randomUUID" in crypto
    ? crypto.randomUUID()
    : `${Date.now()}-${Math.random().toString(36).slice(2)}-${Math.random().toString(36).slice(2)}`;
}
