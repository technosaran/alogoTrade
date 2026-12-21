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
