import type { MetadataRoute } from "next";

/**
 * `/robots.txt`: every crawler stays out, link-preview bots included (2026-12-13).
 *
 * Platter is a portfolio project: people reach it from the portfolio link, not from search. Bots
 * were almost all of the traffic on these projects, and a visit that reaches the API wakes the
 * Python function from cold; those cold starts used up the Vercel Hobby account's 4 h of Fluid
 * Active CPU and it was paused. So there is no sitemap, and the root layout plus `next.config.ts`
 * send `noindex`. This is a request, not a lock: a bot that ignores it is the Vercel Firewall's job.
 */
export default function robots(): MetadataRoute.Robots {
  return { rules: { userAgent: "*", disallow: "/" } };
}
