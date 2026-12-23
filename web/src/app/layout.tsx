import type { Metadata, Viewport } from "next";
import { Nunito } from "next/font/google";
import { Toaster } from "@/components/ui/Toaster";
import { WebAnalytics } from "@/components/ui/WebAnalytics";
import { SITE_DESCRIPTION, SITE_NAME, SITE_TITLE, SITE_URL } from "@/lib/site";
import "./globals.css";

const nunito = Nunito({
  subsets: ["latin"],
  weight: ["600", "700", "800", "900"],
  variable: "--font-nunito",
  display: "swap",
});

export const metadata: Metadata = {
  metadataBase: new URL(SITE_URL),
  title: { default: SITE_TITLE, template: "%s · Platter" },
  description: SITE_DESCRIPTION,
  alternates: { canonical: "/" },
  manifest: "/manifest.webmanifest",
  openGraph: {
    title: SITE_TITLE,
    description: SITE_DESCRIPTION,
    url: "/",
    siteName: SITE_NAME,
    type: "website",
    locale: "en_IN",
  },
  twitter: { card: "summary_large_image", title: SITE_TITLE, description: SITE_DESCRIPTION },
  // Kept out of search on purpose (see app/robots.ts). A page's own `robots` replaces this one, and
  // every page that sets one also says `index: false`.
  robots: { index: false, follow: false },
};

export const viewport: Viewport = {
  themeColor: "#F3F0FF",
  width: "device-width",
  initialScale: 1,
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en-IN" className={nunito.variable}>
      <body>
        <a className="skip" href="#main">
          Skip to content
        </a>
        {children}
        <Toaster />
        {process.env.NODE_ENV === "production" && <WebAnalytics />}
      </body>
    </html>
  );
}
