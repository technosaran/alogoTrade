"use client";

import * as React from "react";
import type { BacktestEquityPointItem } from "@/lib/research-api";

const PALETTE = ["#10b981", "#3b82f6", "#f59e0b", "#ec4899", "#8b5cf6"];

function buildPolylinePath(
  values: number[],
  width: number,
  height: number,
  minVal: number,
  maxVal: number,
): string {
  if (values.length === 0) return "";
  const padX = 12;
  const padY = 14;
  const innerW = width - padX * 2;
  const innerH = height - padY * 2;
  const span = maxVal - minVal || 1;
  return values
    .map((val, idx) => {
      const x =
        values.length === 1
          ? padX + innerW / 2
          : padX + (idx / (values.length - 1)) * innerW;
      const y = padY + (1 - (val - minVal) / span) * innerH;
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .join(" ");
}

export function EquityCurveChart({
  points,
  title = "Equity Curve",
}: {
  points: BacktestEquityPointItem[];
  title?: string;
}) {
  if (points.length === 0) {
    return (
      <div className="flex h-48 items-center justify-center rounded-md border border-dashed border-border text-xs text-muted-foreground">
        No equity curve points available. Select or run a backtest.
      </div>
    );
  }

  const values = points.map((p) => Number(p.equity));
  const minVal = Math.min(...values);
  const maxVal = Math.max(...values);
  const poly = buildPolylinePath(values, 640, 200, minVal, maxVal);

  return (
    <div className="space-y-2">
      <div className="flex items-center justify-between text-xs text-muted-foreground">
        <span>{title}</span>
        <span className="font-mono">
          Min {minVal.toFixed(2)} / Max {maxVal.toFixed(2)}
        </span>
      </div>
      <svg
        viewBox="0 0 640 200"
        role="img"
        aria-label={title}
        className="h-48 w-full rounded-md border border-border bg-muted/20"
      >
        <polyline
          fill="none"
          stroke="#10b981"
          strokeWidth="2.5"
          points={poly}
        />
      </svg>
      <div className="flex justify-between text-[11px] text-muted-foreground">
        <span>{points[0]?.bar_timestamp.slice(0, 10)}</span>
        <span>{points.length} bars</span>
        <span>{points[points.length - 1]?.bar_timestamp.slice(0, 10)}</span>
      </div>
    </div>
  );
}

export function DrawdownChart({
  points,
}: {
  points: BacktestEquityPointItem[];
}) {
  if (points.length === 0) {
    return (
      <div className="flex h-40 items-center justify-center rounded-md border border-dashed border-border text-xs text-muted-foreground">
        No drawdown data available. Select or run a backtest.
      </div>
    );
  }

  const values = points.map((p) => -Math.abs(Number(p.drawdown_pct)));
  const minVal = Math.min(...values, -0.01);
  const maxVal = 0;
  const poly = buildPolylinePath(values, 640, 160, minVal, maxVal);

  return (
    <div className="space-y-2">
      <div className="flex items-center justify-between text-xs text-muted-foreground">
        <span>Drawdown (%)</span>
        <span className="font-mono">Worst {minVal.toFixed(2)}%</span>
      </div>
      <svg
        viewBox="0 0 640 160"
        role="img"
        aria-label="Drawdown Chart"
        className="h-40 w-full rounded-md border border-border bg-muted/20"
      >
        <polyline
          fill="none"
          stroke="#f43f5e"
          strokeWidth="2.2"
          points={poly}
        />
      </svg>
    </div>
  );
}

export function ComparisonEquityChart({
  seriesList,
}: {
  seriesList: Array<{ label: string; points: BacktestEquityPointItem[] }>;
}) {
  const nonEmpty = seriesList.filter((s) => s.points.length > 0);
  if (nonEmpty.length === 0) {
    return (
      <div className="flex h-48 items-center justify-center rounded-md border border-dashed border-border text-xs text-muted-foreground">
        Select 2 or more compatible runs to compare equity curves.
      </div>
    );
  }

  const allVals = nonEmpty.flatMap((s) => s.points.map((p) => Number(p.equity)));
  const minVal = Math.min(...allVals);
  const maxVal = Math.max(...allVals);

  return (
    <div className="space-y-2">
      <div className="flex flex-wrap gap-3 text-xs">
        {nonEmpty.map((s, idx) => (
          <span key={s.label} className="inline-flex items-center gap-1.5 font-mono">
            <span
              className="inline-block h-2.5 w-2.5 rounded-full"
              style={{ backgroundColor: PALETTE[idx % PALETTE.length] }}
            />
            {s.label}
          </span>
        ))}
      </div>
      <svg
        viewBox="0 0 640 200"
        role="img"
        aria-label="Strategy Comparison Equity Curves"
        className="h-48 w-full rounded-md border border-border bg-muted/20"
      >
        {nonEmpty.map((s, idx) => (
          <polyline
            key={s.label}
            fill="none"
            stroke={PALETTE[idx % PALETTE.length]}
            strokeWidth="2.2"
            points={buildPolylinePath(
              s.points.map((p) => Number(p.equity)),
              640,
              200,
              minVal,
              maxVal,
            )}
          />
        ))}
      </svg>
    </div>
  );
}
