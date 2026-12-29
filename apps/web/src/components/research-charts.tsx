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
  grossTotalReturnPct,
  netTotalReturnPct,
  totalFrictionCost,
  initialCapital,
}: {
  points: BacktestEquityPointItem[];
  title?: string;
  grossTotalReturnPct?: string | null;
  netTotalReturnPct?: string | null;
  totalFrictionCost?: string | null;
  initialCapital?: string | null;
}) {
  const gradId = React.useId().replace(/:/g, "");
  if (points.length === 0) {
    return (
      <div className="flex h-48 items-center justify-center rounded-xl border border-dashed border-border bg-muted/20 text-xs text-muted-foreground">
        No equity curve points available. Select or run a backtest.
      </div>
    );
  }

  const values = points.map((p) => Number(p.equity));
  const initCap = initialCapital != null ? Number(initialCapital) : null;
  const grossRet = grossTotalReturnPct != null ? Number(grossTotalReturnPct) : null;
  const grossEndVal =
    initCap != null && Number.isFinite(initCap) && grossRet != null && Number.isFinite(grossRet)
      ? initCap * (1 + grossRet / 100)
      : null;

  const minVal = Math.min(...values, ...(grossEndVal !== null ? [grossEndVal] : []));
  const maxVal = Math.max(...values, ...(grossEndVal !== null ? [grossEndVal] : []));
  const poly = buildPolylinePath(values, 640, 200, minVal, maxVal);
  const areaCoords = poly.split(" ");
  const firstPt = areaCoords[0]?.split(",") ?? ["12", "186"];
  const lastPt = areaCoords[areaCoords.length - 1]?.split(",") ?? ["628", "14"];
  const areaPoints = `${firstPt[0]},188 ${poly} ${lastPt[0]},188`;
  const startVal = values[0] ?? 0;
  const endVal = values[values.length - 1] ?? 0;
  const isUp = endVal >= startVal;
  const strokeColor = isUp ? "#10b981" : "#f43f5e";

  const span = maxVal - minVal || 1;
  const grossRefY =
    grossEndVal !== null ? 14 + (1 - (grossEndVal - minVal) / span) * (200 - 28) : null;

  return (
    <div className="space-y-2.5">
      <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
        <span className="font-medium text-foreground/90">{title}</span>
        <div className="flex flex-wrap items-center gap-1.5 font-mono text-[11px]">
          {netTotalReturnPct != null ? (
            <span className="rounded-md bg-emerald-500/10 px-2 py-0.5 text-emerald-700 dark:text-emerald-300">
              Net {netTotalReturnPct}%
            </span>
          ) : null}
          {grossTotalReturnPct != null ? (
            <span className="rounded-md border border-dashed border-border bg-muted/40 px-2 py-0.5 text-muted-foreground">
              Gross {grossTotalReturnPct}%
            </span>
          ) : null}
          {totalFrictionCost != null ? (
            <span className="rounded-md bg-amber-500/10 px-2 py-0.5 text-amber-700 dark:text-amber-300">
              Drag {totalFrictionCost}
            </span>
          ) : null}
          <span className="rounded-md bg-muted/60 px-2 py-0.5">
            Min {minVal.toFixed(2)} / Max {maxVal.toFixed(2)}
          </span>
        </div>
      </div>
      <svg
        viewBox="0 0 640 200"
        role="img"
        aria-label={title}
        className="h-48 w-full rounded-xl border border-border/80 bg-muted/20"
      >
        <defs>
          <linearGradient id={`eq-${gradId}`} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor={strokeColor} stopOpacity="0.28" />
            <stop offset="100%" stopColor={strokeColor} stopOpacity="0.01" />
          </linearGradient>
        </defs>
        {[40, 88, 136, 184].map((y) => (
          <line
            key={y}
            x1="12"
            y1={y}
            x2="628"
            y2={y}
            stroke="currentColor"
            strokeOpacity="0.08"
            strokeDasharray="3,4"
          />
        ))}
        {grossRefY !== null ? (
          <line
            x1={firstPt[0]}
            y1={firstPt[1]}
            x2={lastPt[0]}
            y2={grossRefY.toFixed(1)}
            stroke="#94a3b8"
            strokeWidth="1.5"
            strokeDasharray="5,4"
            strokeOpacity="0.7"
          />
        ) : null}
        <polygon fill={`url(#eq-${gradId})`} points={areaPoints} />
        <polyline
          fill="none"
          stroke={strokeColor}
          strokeWidth="2.5"
          strokeLinecap="round"
          strokeLinejoin="round"
          points={poly}
        />
        <circle
          cx={lastPt[0]}
          cy={lastPt[1]}
          r="4"
          fill={strokeColor}
          stroke="var(--card)"
          strokeWidth="1.5"
        />
      </svg>
      <div className="flex justify-between font-mono text-[11px] text-muted-foreground">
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
  const gradId = React.useId().replace(/:/g, "");
  if (points.length === 0) {
    return (
      <div className="flex h-40 items-center justify-center rounded-xl border border-dashed border-border bg-muted/20 text-xs text-muted-foreground">
        No drawdown data available. Select or run a backtest.
      </div>
    );
  }

  const values = points.map((p) => -Math.abs(Number(p.drawdown_pct)));
  const minVal = Math.min(...values, -0.01);
  const maxVal = 0;
  const poly = buildPolylinePath(values, 640, 160, minVal, maxVal);
  const areaCoords = poly.split(" ");
  const firstPt = areaCoords[0]?.split(",") ?? ["12", "14"];
  const lastPt = areaCoords[areaCoords.length - 1]?.split(",") ?? ["628", "14"];
  const areaPoints = `${firstPt[0]},14 ${poly} ${lastPt[0]},14`;

  return (
    <div className="space-y-2.5">
      <div className="flex items-center justify-between text-xs text-muted-foreground">
        <span className="font-medium text-foreground/90">Drawdown (%)</span>
        <span className="rounded-md bg-rose-500/10 px-2 py-0.5 font-mono text-[11px] text-rose-700 dark:text-rose-300">
          Worst {minVal.toFixed(2)}%
        </span>
      </div>
      <svg
        viewBox="0 0 640 160"
        role="img"
        aria-label="Drawdown Chart"
        className="h-40 w-full rounded-xl border border-border/80 bg-muted/20"
      >
        <defs>
          <linearGradient id={`dd-${gradId}`} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#f43f5e" stopOpacity="0.06" />
            <stop offset="100%" stopColor="#f43f5e" stopOpacity="0.32" />
          </linearGradient>
        </defs>
        {[14, 58, 102, 146].map((y) => (
          <line
            key={y}
            x1="12"
            y1={y}
            x2="628"
            y2={y}
            stroke="currentColor"
            strokeOpacity="0.08"
            strokeDasharray="3,4"
          />
        ))}
        <polygon fill={`url(#dd-${gradId})`} points={areaPoints} />
        <polyline
          fill="none"
          stroke="#f43f5e"
          strokeWidth="2.2"
          strokeLinecap="round"
          strokeLinejoin="round"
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
      <div className="flex h-48 items-center justify-center rounded-xl border border-dashed border-border bg-muted/20 text-xs text-muted-foreground">
        Select 2 or more compatible runs to compare equity curves.
      </div>
    );
  }

  const allVals = nonEmpty.flatMap((s) => s.points.map((p) => Number(p.equity)));
  const minVal = Math.min(...allVals);
  const maxVal = Math.max(...allVals);

  return (
    <div className="space-y-2.5">
      <div className="flex flex-wrap gap-2.5 text-xs">
        {nonEmpty.map((s, idx) => (
          <span
            key={s.label}
            className="inline-flex items-center gap-1.5 rounded-full border border-border/70 bg-muted/40 px-2.5 py-0.5 font-mono text-[11px]"
          >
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
        className="h-48 w-full rounded-xl border border-border/80 bg-muted/20"
      >
        {[40, 88, 136, 184].map((y) => (
          <line
            key={y}
            x1="12"
            y1={y}
            x2="628"
            y2={y}
            stroke="currentColor"
            strokeOpacity="0.08"
            strokeDasharray="3,4"
          />
        ))}
        {nonEmpty.map((s, idx) => (
          <polyline
            key={s.label}
            fill="none"
            stroke={PALETTE[idx % PALETTE.length]}
            strokeWidth="2.2"
            strokeLinecap="round"
            strokeLinejoin="round"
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

export function WalkForwardWindowChart({
  windows,
}: {
  windows: Array<{ window_index: number; val_return_pct: number | null; oos_return_pct: number | null }>;
}) {
  if (windows.length === 0) {
    return (
      <div className="flex h-36 items-center justify-center rounded-md border border-dashed border-border text-xs text-muted-foreground">
        Run walk-forward validation to inspect IS vs OOS window returns.
      </div>
    );
  }
  const allVals = windows
    .flatMap((w) => [w.val_return_pct ?? 0, w.oos_return_pct ?? 0])
    .concat([0]);
  const maxAbs = Math.max(1, ...allVals.map((v) => Math.abs(v)));
  const zeroY = 85;
  const scale = 65 / maxAbs;
  const colW = Math.max(42, Math.floor(600 / windows.length));
  const svgWidth = Math.max(640, 48 + windows.length * colW);

  return (
    <div className="space-y-2">
      <div className="flex items-center gap-4 text-xs text-muted-foreground">
        <span className="inline-flex items-center gap-1.5">
          <span className="inline-block h-2.5 w-2.5 rounded-sm bg-blue-500" /> Validation Return %
        </span>
        <span className="inline-flex items-center gap-1.5">
          <span className="inline-block h-2.5 w-2.5 rounded-sm bg-emerald-500" /> Out-of-Sample Return %
        </span>
      </div>
      <div className="overflow-x-auto rounded-md border border-border bg-muted/20">
        <svg
          viewBox={`0 0 ${svgWidth} 175`}
          role="img"
          aria-label="Walk-Forward Validation vs Out-of-Sample Returns"
          style={{ minWidth: svgWidth > 640 ? `${svgWidth}px` : undefined }}
          className="h-44 w-full"
        >
          <line
            x1="16"
            y1={zeroY}
            x2={svgWidth - 16}
            y2={zeroY}
            stroke="#64748b"
            strokeDasharray="3,3"
          />
          {windows.map((w, idx) => {
            const xBase = 24 + idx * colW;
            const vH = w.val_return_pct !== null ? Math.abs(w.val_return_pct) * scale : 0;
            const oH = w.oos_return_pct !== null ? Math.abs(w.oos_return_pct) * scale : 0;
            const vY = (w.val_return_pct ?? 0) >= 0 ? zeroY - vH : zeroY;
            const oY = (w.oos_return_pct ?? 0) >= 0 ? zeroY - oH : zeroY;
            return (
              <g key={w.window_index}>
                {w.val_return_pct === null ? (
                  <text x={xBase + 1} y={zeroY - 4} fontSize="8" fill="#64748b">
                    N/A
                  </text>
                ) : (
                  <rect x={xBase} y={vY} width="12" height={Math.max(2, vH)} fill="#3b82f6" />
                )}
                {w.oos_return_pct === null ? (
                  <text x={xBase + 15} y={zeroY + 10} fontSize="8" fill="#64748b">
                    N/A
                  </text>
                ) : (
                  <rect x={xBase + 15} y={oY} width="12" height={Math.max(2, oH)} fill="#10b981" />
                )}
                <text x={xBase + 6} y="166" fontSize="10" fill="#94a3b8">
                  W{w.window_index}
                </text>
              </g>
            );
          })}
        </svg>
      </div>
    </div>
  );
}

export function SensitivityBarChart({
  points,
  parameterName,
}: {
  points: Array<{ label: string; score: number | null; is_baseline?: boolean }>;
  parameterName: string;
}) {
  if (points.length === 0) {
    return null;
  }
  const numericScores = points.map((p) => p.score ?? 0);
  const maxAbs = Math.max(1, ...numericScores.map((s) => Math.abs(s)));
  const zeroY = 80;
  const scale = 60 / maxAbs;
  const stepX = Math.max(44, Math.floor(580 / points.length));
  const svgWidth = Math.max(640, 56 + points.length * stepX);

  return (
    <div className="overflow-x-auto rounded-md border border-border bg-muted/20">
      <svg
        viewBox={`0 0 ${svgWidth} 165`}
        role="img"
        aria-label={`Sensitivity Curve for ${parameterName}`}
        style={{ minWidth: svgWidth > 640 ? `${svgWidth}px` : undefined }}
        className="h-40 w-full"
      >
        <line
          x1="16"
          y1={zeroY}
          x2={svgWidth - 16}
          y2={zeroY}
          stroke="#64748b"
          strokeDasharray="3,3"
        />
        {points.map((pt, idx) => {
          const x = 28 + idx * stepX;
          if (pt.score === null) {
            return (
              <g key={`${pt.label}-${idx}`}>
                <text x={x} y={zeroY - 4} fontSize="9" fill="#64748b">
                  Unavailable
                </text>
                <text x={x + 2} y="156" fontSize="10" fill="#94a3b8">
                  {pt.label}
                </text>
              </g>
            );
          }
          const val = pt.score;
          const h = Math.abs(val) * scale;
          const y = val >= 0 ? zeroY - h : zeroY;
          const fill = pt.is_baseline ? "#f59e0b" : val >= 0 ? "#10b981" : "#ef4444";
          return (
            <g key={`${pt.label}-${idx}`}>
              <rect x={x} y={y} width="22" height={Math.max(2, h)} fill={fill} rx="2" />
              <text x={x + 2} y="156" fontSize="10" fill="#94a3b8">
                {pt.label}
              </text>
            </g>
          );
        })}
      </svg>
    </div>
  );
}

export function CorrelationHeatmap({
  matrix,
}: {
  matrix: Record<string, Record<string, string>>;
}) {
  const labels = Object.keys(matrix);
  if (labels.length === 0) return null;

  return (
    <div className="overflow-x-auto">
      <table className="w-full border-collapse text-xs">
        <thead>
          <tr>
            <th className="border border-border p-1.5 text-left text-muted-foreground">Sleeve</th>
            {labels.map((lbl) => (
              <th key={lbl} className="border border-border p-1.5 font-mono text-muted-foreground">
                {lbl.slice(0, 14)}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {labels.map((rowLbl) => (
            <tr key={rowLbl}>
              <td className="border border-border p-1.5 font-mono font-medium">
                {rowLbl.slice(0, 18)}
              </td>
              {labels.map((colLbl) => {
                const raw = Number(matrix[rowLbl]?.[colLbl] ?? "0");
                const alpha = Math.min(0.45, Math.abs(raw) * 0.45);
                const bg =
                  raw >= 0
                    ? `rgba(16, 185, 129, ${alpha.toFixed(2)})`
                    : `rgba(239, 68, 68, ${alpha.toFixed(2)})`;
                return (
                  <td
                    key={colLbl}
                    className="border border-border p-1.5 text-center font-mono"
                    style={{ backgroundColor: bg }}
                  >
                    {matrix[rowLbl]?.[colLbl] ?? "0.00"}
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function MonteCarloFanChart({
  fan,
  title = "Monte Carlo Equity Fan (p05 / p50 / p95)",
}: {
  fan: Array<{
    step: number;
    p05: string;
    p25: string;
    p50: string;
    p75: string;
    p95: string;
  }>;
  title?: string;
}) {
  if (fan.length < 2) {
    return null;
  }
  const allVals = fan.flatMap((pt) => [Number(pt.p05), Number(pt.p50), Number(pt.p95)]);
  const minVal = Math.min(...allVals);
  const maxVal = Math.max(...allVals);
  const p05Line = buildPolylinePath(
    fan.map((pt) => Number(pt.p05)),
    640,
    180,
    minVal,
    maxVal,
  );
  const p50Line = buildPolylinePath(
    fan.map((pt) => Number(pt.p50)),
    640,
    180,
    minVal,
    maxVal,
  );
  const p95Line = buildPolylinePath(
    fan.map((pt) => Number(pt.p95)),
    640,
    180,
    minVal,
    maxVal,
  );

  return (
    <div className="space-y-1.5">
      <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
        <span>{title}</span>
        <span className="flex items-center gap-3 font-mono text-[11px]">
          <span className="text-rose-500">p05</span>
          <span className="text-blue-500">p50</span>
          <span className="text-emerald-500">p95</span>
        </span>
      </div>
      <svg
        viewBox="0 0 640 180"
        role="img"
        aria-label={title}
        className="h-44 w-full rounded-md border border-border bg-muted/20"
      >
        <polyline fill="none" stroke="#f43f5e" strokeWidth="1.6" strokeDasharray="4,3" points={p05Line} />
        <polyline fill="none" stroke="#3b82f6" strokeWidth="2.4" points={p50Line} />
        <polyline fill="none" stroke="#10b981" strokeWidth="1.6" strokeDasharray="4,3" points={p95Line} />
      </svg>
    </div>
  );
}

export function ParameterSensitivityHeatmap({
  heatmap,
}: {
  heatmap: {
    x_param: string;
    y_param: string;
    x_values: string[];
    y_values: string[];
    score_matrix: Array<Array<string | null>>;
    plateau_mask?: boolean[][];
    best_cell?: [number, number];
  } | null;
}) {
  if (!heatmap || heatmap.x_values.length === 0 || heatmap.y_values.length === 0) {
    return null;
  }
  const numericVals = heatmap.score_matrix
    .flat()
    .map((v) => (v !== null && v !== "Unavailable" ? Number(v) : NaN))
    .filter((n) => Number.isFinite(n));
  const maxAbs = Math.max(1, ...numericVals.map((n) => Math.abs(n)));

  return (
    <div className="overflow-x-auto">
      <table className="w-full border-collapse text-xs">
        <thead>
          <tr>
            <th className="border border-border p-1.5 text-left text-muted-foreground">
              {heatmap.y_param === "__single_axis__"
                ? heatmap.x_param
                : `${heatmap.y_param} \\ ${heatmap.x_param}`}
            </th>
            {heatmap.x_values.map((xv) => (
              <th key={xv} className="border border-border p-1.5 font-mono text-muted-foreground">
                {xv}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {heatmap.y_values.map((yv, yi) => (
            <tr key={yv}>
              <td className="border border-border p-1.5 font-mono text-muted-foreground">
                {heatmap.y_param === "__single_axis__" ? "Score" : yv}
              </td>
              {heatmap.x_values.map((xv, xi) => {
                const raw = heatmap.score_matrix[yi]?.[xi] ?? null;
                const num = raw !== null && raw !== "Unavailable" ? Number(raw) : NaN;
                const inPlateau = Boolean(heatmap.plateau_mask?.[yi]?.[xi]);
                const isBest =
                  heatmap.best_cell?.[0] === xi && heatmap.best_cell?.[1] === yi;
                const alpha = Number.isFinite(num)
                  ? Math.min(0.45, (Math.abs(num) / maxAbs) * 0.45)
                  : 0;
                const bg = !Number.isFinite(num)
                  ? "transparent"
                  : num >= 0
                    ? `rgba(16, 185, 129, ${alpha.toFixed(2)})`
                    : `rgba(239, 68, 68, ${alpha.toFixed(2)})`;
                return (
                  <td
                    key={`${xv}-${yv}`}
                    className={`border p-1.5 text-center font-mono ${
                      isBest
                        ? "border-2 border-amber-500 font-bold"
                        : inPlateau
                          ? "border-emerald-500/60"
                          : "border-border"
                    }`}
                    style={{ backgroundColor: bg }}
                  >
                    {raw ?? "—"}
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
