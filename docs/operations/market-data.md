# Market Data Operations, Sources & Constraints

## Offline Baseline: Local CSV (`local_csv`)

- **Reliability:** Dependable offline baseline requiring zero network access or paid APIs.
- **Metadata Preserved:** Every ingested bar stores explicit `timeframe`, `source`, `bar_timestamp` (UTC), `is_adjusted`, `is_delayed`, `delay_minutes`, and `license_note`, deduplicated by `(instrument_id, timeframe, bar_timestamp)`.
- **Recommended NSE/BSE Workflow:** Download verified exchange bhavcopy or historical CSV files manually under applicable exchange terms and ingest them via `POST /api/v1/market-data/ingest` (`provider="csv"`).

## Optional Free EOD Adapter: Stooq (`stooq_eod`)

- **Scope:** Free daily EOD CSV endpoint (`https://stooq.com/q/d/l/`) primarily suited for US/Global research equities.
- **Constraints:** Requires internet access, provides no uptime SLA, enforces `is_delayed=True` (`delay_minutes=1440`), and is explicitly labeled **not suitable for live execution**.

## Planned NSE EOD Adapter — Intentionally Unimplemented

- **Why Absent:** NSE India public web/API endpoints employ anti-bot challenge gates, dynamic session cookies, and restrictive automated scraping terms, and do not grant an unauthenticated redistribution license.
- **Compliance & Safety Rule:** This repository does **not** include an automated scraper or anti-bot bypass for NSE. An automated NSE adapter will only be added if a legitimate, free, documented public data endpoint or official feed with compatible licensing terms is verified.

## Execution Safeguards (Real-Time vs. EOD & Future Bars)

1. **Future-Dated Bar Rejection:** Bars with `bar_timestamp > evaluation_time_utc` are rejected by both `PreTradeRiskValidator` and `PaperExecutionAdapter`.
2. **EOD-as-Intraday Protection:** `1d` EOD bars from prior local trading dates are always rejected for fills, and same-day `1d` fills are blocked by default (`PAPER_ALLOW_EOD_FILLS=false`) so delayed EOD closes are never treated as real-time intraday execution prices.
3. **Intraday Staleness Bound:** Intraday bars (`1m`, `5m`, `15m`, `1h`) must match the current exchange local date and fall within `PAPER_MAX_INTRADAY_BAR_AGE_MINUTES` (default `60` minutes).

## Phase 2 Historical Dataset Import & Validation (`POST /api/v1/research/datasets/import`)

- **Immutable Versioning & Duplicate Guard:** Each distinct CSV import creates a new version (`v1`, `v2`, ...) keyed by `(instrument_id, timeframe, version)` with canonical SHA-256 checksum, `start_timestamp`/`end_timestamp`, `source_timezone`, and `normalized_timezone="UTC"`. Concurrent imports serialize per instrument (`FOR UPDATE`), and identical `(instrument_id, timeframe, checksum_sha256)` re-imports are rejected (`409 Conflict`, `DUPLICATE_DATASET_IMPORT`) without overwriting prior versions.
- **Explicit Dataset Quality States:**
  - `VALID` — Zero rejected rows, zero timestamp errors, zero missing intervals, `>= 2` bars, within calendar coverage bounds.
  - `PARTIAL_REJECTED` — Valid timestamps, but one or more OHLCV/row errors rejected (persisted only when `fail_on_invalid_rows=false`).
  - `INVALID_TIMESTAMPS` — Duplicate, unparseable, future-dated, closed-exchange-day, or mixed naive/tz-aware timestamp errors encountered (when `fail_on_invalid_rows=false`).
  - `INCOMPLETE_GAPS` — Zero rejected rows, but missing expected daily sessions or intraday intervals (`missing_bars_count > 0`).
  - `INSUFFICIENT_COVERAGE` — Fewer than 2 bars, bar dates outside calendar `[coverage_start_date, coverage_end_date]`, uncovered `expected_start_date`/`expected_end_date`, or `require_complete_calendar=true` on a `SAMPLE_DEFAULT` calendar.
  - **Upgrading Calendars to `COMPLETE`:** Default seeded calendars remain `SAMPLE_DEFAULT` for 2026 so statutory holiday guesses are never fabricated. Use `POST /api/v1/calendars/{code}/import` (or `PUT /api/v1/calendars/{code}/overrides`) to load verified exchange holidays and declare `COMPLETE` multi-year coverage. Empty override lists (`[]`) and missing/placeholder `verification_source` values are rejected (`422`) when declaring `completeness_status="COMPLETE"`.
- **Manual Corporate Actions Provenance:** Split/dividend events supplied via `corporate_actions` preserve explicit `source`, `note`, and `is_manual_override=true` metadata inside `BacktestRunModel` and `assumptions`, clearly distinguishing manually entered corporate actions from automated external feeds.
  - `REJECTED` — Dataset marked unusable.
- **Gap Policies at Backtesting Boundary:** `BacktestingEngine` strictly rejects `REJECTED`, `PARTIAL_REJECTED`, and `INVALID_TIMESTAMPS` datasets unconditionally. Under default `gap_policy="REJECT_INCOMPLETE"`, `INCOMPLETE_GAPS` and `INSUFFICIENT_COVERAGE` are also blocked. Gaps/coverage warnings may run only when `gap_policy="ALLOW_GAPS_EXPLICIT"` is explicitly configured and recorded on the `BacktestRunModel`. Missing candles are **never** fabricated or interpolated.
- **Row-Level Validation Report:** All duplicate timestamps, negative/zero OHLC prices, negative volumes, invalid `high`/`low` relationships, closed-session dates, coverage issues, and missing gaps are persisted in `validation_report` for auditability.

