import type { Metadata } from "next";
import { AppHeader } from "@/components/app-header";
import { ThemeProvider } from "@/components/theme-provider";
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
      <body className="min-h-screen antialiased selection:bg-emerald-500/25 selection:text-emerald-950 dark:selection:text-emerald-100">
        <ThemeProvider>
          <div className="flex min-h-screen flex-col">
            <AppHeader />
            <main className="mx-auto w-full max-w-7xl flex-1 px-4 py-7 sm:px-6 lg:py-8">
              {children}
            </main>
            <footer className="border-t border-border/70 bg-card/50 py-4 text-xs text-muted-foreground">
              <div className="mx-auto flex max-w-7xl flex-col items-start justify-between gap-2 px-4 sm:flex-row sm:items-center sm:px-6">
                <span>
                  Personal Quant Trading System
                </span>
                <span className="font-mono text-[11px]">
                  Paper Mode · Live Trading Disabled
                </span>
              </div>
            </footer>
          </div>
        </ThemeProvider>
      </body>
    </html>
  );
}
