"use client";

import * as React from "react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import {
  Activity,
  BarChart3,
  Briefcase,
  CandlestickChart,
  Database,
  FlaskConical,
  Globe2,
  Menu,
  ShieldCheck,
  SlidersHorizontal,
  X,
} from "lucide-react";
import { ThemeToggle } from "@/components/theme-toggle";
import { cn } from "@/lib/utils";

const NAV_ITEMS = [
  { href: "/", label: "Engine", icon: Activity },
  { href: "/research", label: "Research & Backtests", icon: FlaskConical },
  { href: "/market-data", label: "Market Data", icon: Database },
  { href: "/governance", label: "Governance", icon: ShieldCheck },
  { href: "/paper", label: "Paper Trading", icon: CandlestickChart },
  { href: "/risk", label: "Risk & Analytics", icon: BarChart3 },
  {
    href: "/portfolio-construction",
    label: "Portfolio Construction",
    icon: SlidersHorizontal,
  },
  {
    href: "/portfolio-lifecycle",
    label: "Portfolio Lifecycle",
    icon: Briefcase,
  },
  { href: "/global-markets", label: "Global Markets", icon: Globe2 },
] as const;

export function AppHeader() {
  const pathname = usePathname();
  const [mobileOpen, setMobileOpen] = React.useState(false);

  return (
    <header className="sticky top-0 z-40 border-b border-border/80 bg-card/85 backdrop-blur-xl supports-[backdrop-filter]:bg-card/75">
      <div className="mx-auto flex max-w-7xl flex-col px-4 sm:px-6">
        <div className="flex min-h-14 items-center justify-between gap-3 py-2.5">
          <div className="flex min-w-0 items-center gap-3">
            <Link
              href="/"
              className="group flex min-w-0 items-center gap-3 focus-visible:outline-none"
            >
              <span className="inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-gradient-to-br from-emerald-500 to-cyan-500 text-xs font-extrabold tracking-wider text-slate-950 shadow-sm shadow-emerald-500/25 transition-transform duration-150 group-hover:scale-105">
                PQ
              </span>
              <div className="min-w-0">
                <div className="flex items-center gap-2">
                  <h1 className="truncate text-sm font-semibold tracking-tight sm:text-base">
                    Personal Quant Trading System
                  </h1>
                  <span className="hidden items-center gap-1 rounded-full border border-emerald-500/30 bg-emerald-500/10 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-emerald-700 sm:inline-flex dark:text-emerald-300">
                    <span className="h-1.5 w-1.5 rounded-full bg-emerald-500" />
                    Paper Only
                  </span>
                </div>
                <p className="truncate text-xs text-muted-foreground">
                  Quant Research &amp; Paper Trading
                </p>
              </div>
            </Link>
          </div>

          <div className="flex items-center gap-2">
            <ThemeToggle />
            <button
              type="button"
              onClick={() => setMobileOpen((prev) => !prev)}
              aria-expanded={mobileOpen}
              aria-label="Toggle navigation menu"
              className="inline-flex h-9 w-9 items-center justify-center rounded-lg border border-border bg-card text-foreground transition-colors hover:bg-muted xl:hidden"
            >
              {mobileOpen ? <X className="h-4 w-4" /> : <Menu className="h-4 w-4" />}
            </button>
          </div>
        </div>

        <nav
          aria-label="Primary Navigation"
          className={cn(
            "border-t border-border/60 py-2",
            mobileOpen ? "block" : "hidden xl:block",
          )}
        >
          <div className="flex flex-wrap items-center gap-1.5">
            {NAV_ITEMS.map(({ href, label, icon: Icon }) => {
              const active =
                href === "/" ? pathname === "/" : pathname.startsWith(href);
              return (
                <Link
                  key={href}
                  href={href}
                  onClick={() => setMobileOpen(false)}
                  aria-current={active ? "page" : undefined}
                  className={cn(
                    "inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-xs font-medium transition-all duration-150",
                    active
                      ? "border border-emerald-500/35 bg-emerald-500/12 text-emerald-700 shadow-xs dark:text-emerald-300"
                      : "border border-transparent text-muted-foreground hover:bg-muted/70 hover:text-foreground",
                  )}
                >
                  <Icon
                    className={cn(
                      "h-3.5 w-3.5 shrink-0",
                      active ? "text-emerald-600 dark:text-emerald-400" : "",
                    )}
                    aria-hidden="true"
                  />
                  <span>{label}</span>
                </Link>
              );
            })}
          </div>
        </nav>
      </div>
    </header>
  );
}
