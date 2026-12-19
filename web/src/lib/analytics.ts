// What page addresses Vercel Web Analytics and Speed Insights may see. Order ids and group-cart codes
// (`/o/{code}` is a capability link) never leave, nor does any query or hash (`?next=`, search, filters).

/** The path with anything that could be an id or a code replaced by `[id]`; restaurant slugs stay. */
export function cleanPath(pathname: string): string {
  const parts = pathname.split("/").filter(Boolean);
  // everything under these two is private, including the rest of a mistyped link
  if (parts.length > 1 && /^(o|orders)$/i.test(parts[0])) return `/${parts[0]}/[id]`;
  const safe = parts.map((part, i) => {
    if (i === 1 && parts[0] === "r" && /^[a-z0-9-]+$/.test(part)) return part;
    return /^[a-z-]{1,19}$/i.test(part) ? part : "[id]"; // fixed pages are short words
  });
  return `/${safe.join("/")}`;
}

/** The page pattern for the dashboard's Routes list. */
export function routeOf(pathname: string): string {
  return cleanPath(pathname).replace(/^\/r\/[^/]+/, "/r/[slug]");
}

/** The address to report, or null (send nothing) when it can't be read. */
export function cleanUrl(url: string): string | null {
  try {
    const u = new URL(url);
    return u.origin + cleanPath(u.pathname);
  } catch {
    return null;
  }
}
