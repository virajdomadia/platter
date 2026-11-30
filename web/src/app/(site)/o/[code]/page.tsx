import type { Metadata } from "next";
import { notFound } from "next/navigation";
import { GroupScreen } from "@/components/site/GroupScreen";
import "@/components/site/site.css";

// S15: the group cart, and after checkout everyone's tracking page. A capability link: never indexed,
// never sent on as a referrer.
export const metadata: Metadata = { title: "Order together", robots: { index: false }, referrer: "no-referrer" };

export default async function GroupPage({
  params,
  searchParams,
}: {
  params: Promise<{ code: string }>;
  searchParams: Promise<{ new?: string }>;
}) {
  const { code } = await params;
  if (!/^[A-Za-z0-9_-]{22}$/.test(code)) notFound();
  return <GroupScreen code={code} fresh={(await searchParams).new === "1"} />;
}
