import type { Metadata } from "next";
import Link from "next/link";
import { ThemeProvider } from "@/components/theme-provider";
import { ThemeToggle } from "@/components/theme-toggle";
import "./globals.css";

export const metadata: Metadata = {
  title: "Personal Quant Trading System — Research & Core Engine",
  description:
    "Local-first algorithmic trading system with strategy research, backtesting, and paper execution.",
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html lang="en" className="dark" suppressHydrationWarning>
      <body className="min-h-screen antialiased">
        <ThemeProvider>
          <div className="flex min-h-screen flex-col">
            <header className="border-b border-border bg-card/80 backdrop-blur">
              <div className="mx-auto flex max-w-6xl flex-col gap-3 px-4 py-3 sm:flex-row sm:items-center sm:justify-between sm:gap-4 sm:px-6">
                <div className="flex min-w-0 items-center gap-3">
                  <span className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-md bg-primary text-xs font-bold text-primary-foreground">
                    PQ
                  </span>
                  <div className="min-w-0">
                    <h1 className="truncate text-sm font-semibold sm:text-base">
                      Personal Quant Trading System
                    </h1>
                    <p className="truncate text-xs text-muted-foreground">
                      Local-First Research, Backtesting & Paper Engine
                    </p>
                  </div>
                </div>
                <nav
                  aria-label="Primary Navigation"
                  className="flex flex-wrap items-center gap-x-4 gap-y-2 text-xs font-medium sm:text-sm"
                >
                  <Link href="/" className="text-muted-foreground transition-colors hover:text-foreground">
                    Engine
                  </Link>
                  <Link href="/research" className="text-muted-foreground transition-colors hover:text-foreground">
                    Research & Backtests
                  </Link>
                  <Link href="/market-data" className="text-muted-foreground transition-colors hover:text-foreground">
                    Market Data
                  </Link>
                  <Link href="/governance" className="text-muted-foreground transition-colors hover:text-foreground">
                    Governance
                  </Link>
                  <Link href="/paper" className="text-muted-foreground transition-colors hover:text-foreground">
                    Paper Trading
                  </Link>
                  <Link href="/risk" className="text-muted-foreground transition-colors hover:text-foreground">
                    Risk &amp; Analytics
                  </Link>
                  <Link href="/portfolio-construction" className="text-muted-foreground transition-colors hover:text-foreground">
                    Portfolio Construction
                  </Link>
                  <Link href="/portfolio-lifecycle" className="text-muted-foreground transition-colors hover:text-foreground">
                    Portfolio Lifecycle
                  </Link>
                  <Link href="/global-markets" className="text-muted-foreground transition-colors hover:text-foreground">
                    Global Markets
                  </Link>
                  <ThemeToggle />
                </nav>
              </div>
            </header>
            <main className="mx-auto w-full max-w-6xl flex-1 px-4 py-8 sm:px-6">
              {children}
            </main>
          </div>
        </ThemeProvider>
      </body>
    </html>
  );
}
