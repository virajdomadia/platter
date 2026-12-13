import { existsSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, test, vi } from "vitest";
import nextConfig from "../next.config";
import robots from "@/app/robots";
import { metadata } from "@/app/layout";

vi.mock("next/font/google", () => ({ Nunito: () => ({ variable: "" }) }));

// Platter stays out of search (2026-12-13): every bot visit that reached the API woke it from cold,
// and those cold starts used up the Vercel Hobby account's Active CPU. See app/robots.ts.
describe("crawlers", () => {
  test("robots.txt turns every user agent away and names no sitemap", () => {
    const r = robots();
    expect(r.rules).toEqual({ userAgent: "*", disallow: "/" });
    expect(r.sitemap).toBeUndefined();
    expect(existsSync(resolve(__dirname, "../src/app/sitemap.ts"))).toBe(false);
  });

  test("every page and file says noindex", async () => {
    const rules = await nextConfig.headers!();
    const all = rules.find((r) => r.source === "/:path*");
    expect(all?.headers).toContainEqual({ key: "X-Robots-Tag", value: "noindex, nofollow" });
    expect(metadata.robots).toEqual({ index: false, follow: false });
  });
});
