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
3. **Delayed-Data Execution Policy (Phase 6.1):** `validate_execution_bar()` enforces explicit provider, timeframe, and delay guards across both risk evaluation and simulated execution:
   - Delayed intraday bars (`is_delayed=true` with `delay_minutes > PAPER_MAX_INTRADAY_DELAY_MINUTES`, default `0`) fail closed as `DELAYED_DATA` (`BAR_DELAYED` in `PaperTradingEngine`, rejected by `PreTradeRiskValidator`) unless `PAPER_ALLOW_DELAYED_EXECUTION=true`.
   - Delayed EOD feeds (`stooq_eod` or `1d` with `delay_minutes > 0`) are rejected (`DELAYED_DATA`) unless **both** `PAPER_ALLOW_EOD_FILLS=true` **and** `PAPER_ALLOW_DELAYED_EXECUTION=true` are enabled; `stooq_eod` also rejects non-`1d` timeframes at ingestion (`POST /api/v1/market-data/ingest`) and execution (`INVALID_DATA`).
   - Negative `delay_minutes` fails as `INVALID_DATA`.
   - Historical research (`HistoricalDatasetService` / `BacktestingEngine`) continues operating cleanly on persisted CSV and Stooq datasets regardless of live paper execution delay caps.
4. **Intraday Staleness Bound:** Intraday bars (`1m`, `5m`, `15m`, `1h`) must match the current exchange local date and fall within `PAPER_MAX_INTRADAY_BAR_AGE_MINUTES` (default `60` minutes, evaluated against effective age `now_utc - bar_timestamp + delay_minutes`).
5. **Read-Only Quality Diagnostics (`GET /api/v1/market-data/quality`):** Inspects `ohlcv_bars` without database writes, surfacing missing intervals, `has_delayed_data`, `max_delay_minutes`, and `execution_ready` / `execution_status`.

## Phase 2 Historical Dataset Import & Validation (`POST /api/v1/research/datasets/import`)

- **Immutable Versioning & Duplicate Guard:** Each distinct CSV import creates a new version (`v1`, `v2`, ...) keyed by `(instrument_id, timeframe, version)` with canonical SHA-256 checksum, `start_timestamp`/`end_timestamp`, `source_timezone`, and `normalized_timezone="UTC"`. Concurrent imports serialize per instrument (`FOR UPDATE`), and identical `(instrument_id, timeframe, checksum_sha256)` re-imports are rejected (`409 Conflict`, `DUPLICATE_DATASET_IMPORT`) without overwriting prior versions.
- **Explicit Dataset Quality States:**
  - `VALID` — Zero rejected rows, zero timestamp errors, zero missing intervals, `>= 2` bars, within calendar coverage bounds.
  - `PARTIAL_REJECTED` — Valid timestamps, but one or more OHLCV/row errors rejected (persisted only when `fail_on_invalid_rows=false`).
  - `INVALID_TIMESTAMPS` — Duplicate, unparseable, future-dated, closed-exchange-day, or mixed naive/tz-aware timestamp errors encountered (when `fail_on_invalid_rows=false`).
  - `INCOMPLETE_GAPS` — Zero rejected rows, but missing expected daily sessions or intraday intervals (`missing_bars_count > 0`).
  - `INSUFFICIENT_COVERAGE` — Fewer than 2 bars, bar dates outside calendar `[coverage_start_date, coverage_end_date]`, uncovered `expected_start_date`/`expected_end_date`, or `require_complete_calendar=true` when the exchange calendar lacks `VERIFIED` non-expired evidence.
- **Exchange Calendar Verification States & Maintenance (`trading_calendars` / `calendar_verification_history`):**
  - **No Official Holiday Schedule Bundled:** No official exchange holiday schedule is bundled by default unless independently sourced and verified with recorded evidence. Current bundled NSE (`NSE_CASH`, `BSE_CASH`) and US/Global (`NYSE_CASH`, `NASDAQ_CASH`) schedules ship solely as **`SAMPLE_DEFAULT`** for 2026 (baseline fixed-date holidays only).
  - **`SAMPLE_DEFAULT`:** Bundled sample calendar. Always fails closed under `VERIFIED` market-hours enforcement (`enforce_market_hours=true`) and `require_complete_calendar=true`.
  - **`USER_ATTESTED`:** Manually imported or edited schedule (`POST /api/v1/calendars/{code}/import` or `PUT /api/v1/calendars/{code}/overrides`). Supplying a free-text `source_name`, `source_url`, `source_document_checksum`, or `completeness_status`/`verification_status` value on manual import **never** grants `VERIFIED` status; URLs and checksums are stored strictly as informational provenance. Because Phase 2 has no independent automated exchange verification feed (`SUPPORTED_VERIFICATION_METHODS` is empty), manual imports **always** remain `USER_ATTESTED` and fail closed when `VERIFIED` calendar coverage is required.
  - **`VERIFIED` (Reserved for Future Trusted Feed Verification):** Reserved in `trading_calendars` / `calendar_verification_history` for a future phase with genuine authenticated exchange schedule verification. There is **no** API endpoint or caller metadata path to self-declare `VERIFIED` in Phase 2, and any unbacked `VERIFIED` row fails closed (`SUPPORTED_VERIFICATION_METHODS` is empty). Any manual override edit (`PUT /overrides`) also downgrades `VERIFIED` back to `USER_ATTESTED` and appends an immutable transition record in `calendar_verification_history`.
  - **Fail-Closed Risk Enforcement:** `PreTradeRiskValidator` (`enforce_market_hours=true`) refuses `SAMPLE_DEFAULT`, `USER_ATTESTED`, out-of-range dates, missing bounds, expired verification timestamps, and any unbacked `VERIFIED` status. When `enforce_market_hours=false`, paper simulation runs without verified market-hours enforcement per Phase 1 policy semantics.
  - **How to Maintain 2027+ Calendars:** Import contiguous override schedules via `POST /api/v1/calendars/{code}/import` (recorded as `USER_ATTESTED` with full provenance and immutable history) so historical dataset gap detection and non-enforcing session checks honor actual exchange holidays and coverage bounds without fabricating dates.
- **Manual Corporate Actions Provenance:** Split/dividend events supplied via `corporate_actions` preserve `source`, `note`, `is_manual_override=true`, `verification_status="UNVERIFIED_MANUAL"`, and `is_verified=false` inside `BacktestRunModel` and `assumptions`. Historical datasets remain immutable, duplicate `(ex_date, action_type)` adjustments are rejected, and adjusted (`is_adjusted=true`) datasets reject manual corporate actions.
  - `REJECTED` — Dataset marked unusable.
- **Gap Policies at Backtesting Boundary:** `BacktestingEngine` strictly rejects `REJECTED`, `PARTIAL_REJECTED`, and `INVALID_TIMESTAMPS` datasets unconditionally. Under default `gap_policy="REJECT_INCOMPLETE"`, `INCOMPLETE_GAPS` and `INSUFFICIENT_COVERAGE` are also blocked. Gaps/coverage warnings may run only when `gap_policy="ALLOW_GAPS_EXPLICIT"` is explicitly configured and recorded on the `BacktestRunModel`. Missing candles are **never** fabricated or interpolated.
- **Row-Level Validation Report:** All duplicate timestamps, negative/zero OHLC prices, negative volumes, invalid `high`/`low` relationships, closed-session dates, coverage issues, and missing gaps are persisted in `validation_report` for auditability.

## Phase 8 Institutional-Grade Market Data & Exchange Infrastructure

### 1. Standardized Provider Architecture (`backend/market_data/providers/`)
- **`MarketDataProviderContract` & `ProviderRegistry`:** Every registered zero-cost provider exposes `get_capabilities()` (regions, exchanges, asset classes, timeframes, delay classification, network/API-key requirements, licensing terms, and explicit limitations) and passive/active `check_health(probe_network=False)`.
- **NSE Bhavcopy CSV Adapter (`nse_bhavcopy_csv`):** Supports offline ingestion of classic (`SYMBOL,SERIES,OPEN,HIGH,LOW,CLOSE,TOTTRDQTY,TIMESTAMP`) and modern UDiFF (`TckrSymb,SctySrs,OpnPric,HghPric,LwPric,ClsPric,TtlTradgVol,TradDt`) Equity Bhavcopy CSV files for `1d` bars (`Asia/Kolkata` -> UTC, `is_delayed=True`, `delay_minutes=1440`) without web scraping or CAPTCHA/bot-gate bypasses.
- **Bounded Network & Upload Security:** CSV uploads and external Stooq HTTPS fetches enforce a strict 5 MB payload cap (`MAX_CSV_BYTES` / `MAX_EXTERNAL_BYTES`) and 100,000-row cap (`MAX_CSV_ROWS`). `StooqEodProvider` retries only transient failures with bounded exponential backoff, never retries schema/size validation errors, and uses HTTPS only. Metadata strings (`ingest_actor`, `source_symbol`) pass CSV formula-injection neutralization (`sanitize_csv_cell`).

### 2. Lineage, Immutability & Conflict Auditing (`ohlcv_bars`, `ingestion_runs`, `data_quality_events`)
- **Raw Payload Lineage:** Ingestion runs capture `instrument_id`, `timeframe`, `source_symbol`, `source_url`, `raw_payload_checksum_sha256`, `data_format`, `verification_status`, `ingest_actor`, and `bars_conflicted`. Persisted `ohlcv_bars` retain `source_symbol`, `raw_timestamp_str`, `adjustment_factor`, and `verification_status`.
- **Conflict Detection Without Overwrite:** Re-ingesting identical OHLCV rows at an existing timestamp skips idempotently (`bars_skipped`). Re-ingesting differing OHLCV values at an existing timestamp **never overwrites** historical bars: `bars_conflicted` increments and an append-only `CONFLICT_BAR` entry is written to `data_quality_events`.
- **Quality Snapshots & Multi-Instrument Dashboard:** `POST /api/v1/market-data/quality/snapshot` appends trendable `QUALITY_SNAPSHOT` records; `GET /api/v1/market-data/dashboard` aggregates coverage, delay badges, missing intervals, unexplained close discontinuities (`>= 25%`), and conflict counts across instruments (UI mounted at `/market-data`).

### 3. Exchange Calendars & Statutory Overrides
- Built-in sample calendars cover `NSE_CASH`, `BSE_CASH`, `NYSE_CASH`, `NASDAQ_CASH`, `LSE_CASH`, and `FX_24X5`.
- `NSE_CASH` and `BSE_CASH` include 2026 baseline fixed-date holidays (`Republic Day`, `Independence Day`, `Mahatma Gandhi Jayanti`, `Christmas`) plus a `2026-11-08` Diwali Muhurat `SPECIAL_SESSION` (`18:00–19:00` local, explicitly tagged `SAMPLE_DEFAULT`). `SUPPORTED_VERIFICATION_METHODS` stays empty so self-declared `VERIFIED` calendars always fail closed.

### 4. Instrument Master Lifecycle, Provider Mappings & Corporate Actions
- **F&O, Lifecycle & Symbol History (`instruments`, `instrument_provider_mappings`, `instrument_symbol_history`):** Supports `underlying_symbol`, `expiry_date`, `strike_price`, `option_type` (`CE`/`PE`/`CALL`/`PUT`), lifecycle states (`ACTIVE`, `SUSPENDED`, `DELISTED`, `MERGED`, `RENAMED`), append-only rename/status audit history, and conflict-free provider symbol mapping (`GET /api/v1/instruments/provider-mappings/resolve`). Non-`ACTIVE` instruments are blocked at `PreTradeRiskValidator`.
- **Canonical Corporate Actions Verification Tiers (`instrument_corporate_actions`):**
  - **`UNVERIFIED_MANUAL`:** Manually recorded by operator; excluded from default `VERIFIED_ONLY` adjustments.
  - **`USER_ATTESTED`:** Operator-attested with document reference/checksum; remains excluded from default `VERIFIED_ONLY` adjustments (never self-promoted to `VERIFIED`).
  - **`VERIFIED`:** Reserved strictly for independently verified exchange/issuer feeds (`SUPPORTED_CA_VERIFICATION_METHODS` stays empty until an authenticated free verification source exists).
- **Eligibility Policy & Fail-Closed Research Integration (`PHASE8-CA-2.0`):**
  - Adjusted series endpoints (`GET /api/v1/market-data/adjusted-bars`), dataset adjustment derivations (`POST /api/v1/research/datasets/{id}/adjust`), indicators (`GET /api/v1/research/indicators`), backtests (`POST /api/v1/research/backtests`), and all Phase 5/7 quantitative research workflows enforce `eligibility_policy="VERIFIED_ONLY"` by default.
  - Exploratory calculation with unverified actions requires explicit opt-in (`eligibility_policy="INCLUDE_UNVERIFIED"` / `include_unverified=true`), marks `is_verified_adjustment=false`, emits warnings, and is flagged by promotion governance (`corporate_action_handling` never returns `PASS` on exploratory unverified adjustments).
- **Corporate Action Adjustment Methodologies:**
  - **Splits & Bonus Issues (`SPLIT_BONUS_RATIO`):** Backward multiplicative price factor `1 / ratio` (`ratio = post_shares / pre_shares`, e.g., `2.0` for 2-for-1 split) and volume factor `ratio`, applied strictly to bars whose local exchange date `< ex_date`.
  - **Rights Issues (`RIGHTS_TERP` & Explicit Portfolio Entitlement Policies):** For causal indicator continuity after `ex_date`, computes Theoretical Ex-Rights Price $\text{TERP} = (P \cdot N + S \cdot R) / (N + R)$ and continuity factor $\text{TERP} / P$ requiring explicit `(N, R)` share counts or explicitly attested `R/N` ratio (never defaults to `1:1`). Retrospective chart adjustment **never** creates simulated portfolio cash (`previous_close - TERP` is never credited). Both backtesting and paper portfolio accounting require an explicit `rights_entitlement_policy`:
    - `SUBSCRIBE`: subscribes up to entitled shares (`lot_size` rounded), debiting `subscribed_shares * subscription_price` from unreserved cash (without negative cash; excess entitlements lapse cleanly or fail closed if partial subscription is disabled) and increasing position quantity and cost basis.
    - `SELL_ENTITLEMENT`: credits `entitled_lots * sale_price` to cash/realized P&L (`INCOME:RIGHTS_SALE`) **only** when a positive market/execution sale price is explicitly supplied.
    - `EXPIRE` / `IGNORE`: credits no cash and adds no shares while recording the expired/ignored entitlement in immutable audit history.
  - **Cash Dividends (`PROPORTIONAL_DIVIDEND`):** Retrieves latest valid persisted close $P$ strictly prior to `ex_date` directly in SQL (`bar_timestamp < ex_date_midnight_utc` and `close > 0` in exchange-local timezone), making intraday `1m`/`5m` history immune to fixed-row buffers and narrow query slices. If $P$ is missing or dividend $\ge P$, adjustment is withheld and flagged (`MISSING_PRE_EX_CLOSE` / `DIVIDEND_EXCEEDS_OR_EQUALS_CLOSE`); otherwise applies factor $(P - D) / P$.
  - **Point-in-Time Per-Bar Simulation Accounting vs Static End-Snapshot Series:** Historical chart inspection (`/api/v1/market-data/adjusted-bars`) defaults to `cutoff_mode="CURRENT_RETROSPECTIVE"` (and supports `POINT_IN_TIME` / `ca_cutoff_date`), while `derive_adjusted_dataset` creates a static backward-adjusted series (`STATIC_END_SNAPSHOT`) suitable for continuous end-of-period analysis. By contrast, all backtesting, walk-forward, optimization, regime, and research simulation pipelines with `adjustment_mode="CA_ADJUSTED"` under `POINT_IN_TIME` use genuine **per-bar raw execution + ex-date position/cash accounting + causal as-of indicator series (`RAW_EXECUTION_PER_BAR_AS_OF_CA_ACCOUNTING`)**: orders, fills, risk caps, dividends/rights cash settlements, and split lot scaling run strictly on raw bars, while strategy indicators at bar `t` see only corporate actions with `ex_date <= bar_date(t)`. Pre-derived static adjusted datasets with intra-window corporate actions fail closed for multi-bar backtesting unless overridden for explicit exploratory replay (which promotion governance blocks).
  - **Complete History & Deterministic Multi-Action Ordering:** Date-windowed DB queries load all actions `ex_date > min_bar_date` without 500-row caps, applying multiple actions sharing an `ex_date` deterministically in `SPLIT -> BONUS -> RIGHTS -> DIVIDEND` priority order while preserving raw `ohlcv_bars` completely unmodified.
  - **Limitations:** No automated free exchange corporate-action verification feed exists (`SUPPORTED_CA_VERIFICATION_METHODS` is empty), so `VERIFIED_ONLY` excludes all manual actions until an external verified feed is added; intraday splits/dividends within a multi-action day assume consistent pre-ex closing basis.



