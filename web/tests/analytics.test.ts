import { describe, expect, test } from "vitest";
import { cleanPath, cleanUrl, routeOf } from "@/lib/analytics";

const ORDER = "3f2b8c1e-9a4d-4e6f-8b21-0c5d7e9f1a2b";
const CODE = "aZ_kQwErTyUiOpAsDfGhJk"; // 22 characters, like a real group link

describe("analytics addresses", () => {
  test("queries and hashes are dropped", () => {
    expect(cleanUrl(`https://p.test/sign-in?next=/orders/${ORDER}#x`)).toBe("https://p.test/sign-in");
    expect(cleanUrl("https://p.test/?q=dosa&lat=12.93")).toBe("https://p.test/");
  });

  test("order ids and group codes never leave", () => {
    expect(cleanUrl(`https://p.test/orders/${ORDER}`)).toBe("https://p.test/orders/[id]");
    expect(cleanUrl(`https://p.test/o/${CODE}?new=1`)).toBe("https://p.test/o/[id]");
  });

  test("mistyped links that end on the 404 page are covered too", () => {
    for (const p of [`/o/${CODE}/extra`, "/o/short", `/O/${CODE}`, `//o//${CODE}/`]) {
      expect(cleanPath(p).toLowerCase()).toBe("/o/[id]");
    }
    expect(cleanPath(`/${CODE}`)).toBe("/[id]");
    expect(cleanPath(`/o%2F${CODE}`)).toBe("/[id]");
    expect(cleanPath(`/order/${ORDER}`)).toBe("/order/[id]");
    expect(cleanPath(`/r/${CODE}`)).toBe("/r/[id]");
    expect(cleanPath(`/r/dosa-camp/${ORDER}`)).toBe("/r/dosa-camp/[id]");
    expect(cleanPath("/a@b.co")).toBe("/[id]");
  });

  test("restaurants and fixed pages stay readable", () => {
    for (const p of ["/", "/r/forno-17", "/orders", "/restaurant/earnings", "/rider", "/admin/payouts"]) {
      expect(cleanPath(p)).toBe(p);
    }
  });

  test("the route groups every restaurant and holds no id", () => {
    expect(routeOf("/r/forno-17")).toBe("/r/[slug]");
    expect(routeOf(`/orders/${ORDER}`)).toBe("/orders/[id]");
    expect(routeOf("/checkout")).toBe("/checkout");
  });

  test("an address that can't be read is not sent", () => {
    expect(cleanUrl("not a url")).toBeNull();
  });
});
