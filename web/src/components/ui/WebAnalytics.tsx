"use client";

import { Analytics } from "@vercel/analytics/next";
import { SpeedInsights } from "@vercel/speed-insights/next";
import { usePathname } from "next/navigation";
import { cleanPath, cleanUrl, routeOf } from "@/lib/analytics";

function beforeSend<E extends { url: string }>(event: E): E | null {
  const url = cleanUrl(event.url);
  return url ? { ...event, url } : null;
}

/** Anonymous page counts and load speed. `beforeSend` cleans only the url, so the `route` and `path`
 * the libraries would work out from the raw address are replaced too (their types leave them out;
 * they accept them). Speed is measured on full page loads only: the free allowance is small. */
export function WebAnalytics() {
  const pathname = usePathname();
  const route = { route: routeOf(pathname) };
  return (
    <>
      <Analytics beforeSend={beforeSend} {...route} {...{ path: cleanPath(pathname) }} />
      <SpeedInsights beforeSend={beforeSend} softNavs={false} {...route} />
    </>
  );
}
