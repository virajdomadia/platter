"use client";

import { Analytics, type BeforeSendEvent } from "@vercel/analytics/next";
import { usePathname } from "next/navigation";
import { cleanPath, cleanUrl, routeOf } from "@/lib/analytics";

function beforeSend(event: BeforeSendEvent) {
  const url = cleanUrl(event.url);
  return url ? { ...event, url } : null;
}

/** Anonymous page counts. `beforeSend` sees only the url, so the `route` and `path` the library
 * would work out from the raw address are replaced too (its types leave them out; it accepts them). */
export function WebAnalytics() {
  const pathname = usePathname();
  const address = { path: cleanPath(pathname), route: routeOf(pathname) };
  return <Analytics beforeSend={beforeSend} {...address} />;
}
