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
              <div className="mx-auto flex max-w-6xl items-center justify-between gap-4 px-4 py-3 sm:px-6">
                <div className="flex items-center gap-3">
                  <span className="inline-flex h-8 w-8 items-center justify-center rounded-md bg-primary text-xs font-bold text-primary-foreground">
                    PQ
                  </span>
                  <div>
                    <h1 className="text-sm font-semibold sm:text-base">
                      Personal Quant Trading System
                    </h1>
                    <p className="text-xs text-muted-foreground">
                      Local-First Research, Backtesting & Paper Engine
                    </p>
                  </div>
                </div>
                <nav aria-label="Primary Navigation" className="flex items-center gap-3 text-xs font-medium sm:gap-4 sm:text-sm">
                  <Link href="/" className="text-muted-foreground transition-colors hover:text-foreground">
                    Engine
                  </Link>
                  <Link href="/research" className="text-muted-foreground transition-colors hover:text-foreground">
                    Research & Backtests
                  </Link>
                  <Link href="/governance" className="text-muted-foreground transition-colors hover:text-foreground">
                    Governance
                  </Link>
                  <Link href="/paper" className="text-muted-foreground transition-colors hover:text-foreground">
                    Paper Trading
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
