"""Idempotent PostgreSQL market data ingestion and query service."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import uuid
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from backend.core.config import Settings
from backend.core.exceptions import DomainValidationError
from backend.core.money import ZERO
from backend.market_data.calendars import (
    DEFAULT_CALENDARS,
    MarketCalendarService,
    detect_bar_interval_gap,
    validate_timezone_name,
)
from backend.market_data.instruments import InstrumentService
from backend.market_data.providers import ProviderIngestionBatch, sanitize_csv_cell
from backend.market_data.providers.csv_provider import validate_ohlcv_bar
from backend.storage.models.calendars import TradingCalendarModel
from backend.storage.models.market_data import (
    DataQualityEventModel,
    IngestionRunModel,
    InstrumentCorporateActionModel,
    OhlcvBarModel,
)

SUPPORTED_BAR_TIMEFRAMES: frozenset[str] = frozenset({"1m", "5m", "15m", "1h", "1d"})
INTRADAY_BAR_TIMEFRAMES: tuple[str, ...] = ("1m", "5m", "15m", "1h")


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def validate_execution_bar(
    bar: OhlcvBarModel | None,
    *,
    instrument_timezone: str,
    as_of_utc: datetime,
    settings: Settings,
    expected_timeframe: str | None = None,
) -> tuple[bool, str, str]:
    """Validate market bar availability, OHLC integrity, delay policy, future-date & staleness."""
    if bar is None:
        return False, "NO_DATA", "No persisted market bar available; cannot fabricate fill."

    if bar.timeframe not in SUPPORTED_BAR_TIMEFRAMES:
        return False, "INVALID_DATA", f"Unsupported market bar timeframe '{bar.timeframe}'."

    if expected_timeframe is not None and bar.timeframe != expected_timeframe:
        return (
            False,
            "INVALID_DATA",
            f"Reference bar timeframe '{bar.timeframe}' does not match '{expected_timeframe}'.",
        )

    if (
        bar.delay_minutes < 0
        or bar.open <= ZERO
        or bar.low <= ZERO
        or bar.high < bar.low
        or bar.volume < ZERO
        or bar.high < max(bar.open, bar.close)
        or bar.low > min(bar.open, bar.close)
    ):
        return False, "INVALID_DATA", "Market bar OHLCV or delay metadata failed validation."

    if bar.source == "stooq_eod" and bar.timeframe != "1d":
        return (
            False,
            "INVALID_DATA",
            "Delayed EOD provider 'stooq_eod' cannot serve intraday execution timeframes.",
        )

    now_utc = _ensure_utc(as_of_utc)
    bar_ts = _ensure_utc(bar.bar_timestamp)
    if bar_ts > now_utc:
        return (
            False,
            "FUTURE_DATA",
            (
                f"Future-dated market bar ({bar_ts.isoformat()}) > evaluation time "
                f"({now_utc.isoformat()}) is rejected."
            ),
        )

    tz = ZoneInfo(instrument_timezone)
    bar_local_date = bar_ts.astimezone(tz).date()
    now_local_date = now_utc.astimezone(tz).date()

    if bar.timeframe == "1d":
        if bar_local_date != now_local_date:
            return (
                False,
                "STALE_DATA",
                (
                    f"Prior-session EOD (1d) bar ({bar_local_date}) cannot be used as an "
                    f"artificial intraday execution price on {now_local_date}."
                ),
            )
        if not settings.PAPER_ALLOW_EOD_FILLS:
            return (
                False,
                "EOD_DISALLOWED",
                "EOD (1d) bars are disallowed for intraday paper fills "
                "unless PAPER_ALLOW_EOD_FILLS=true.",
            )
        if bar.is_delayed and bar.delay_minutes > 0 and not settings.PAPER_ALLOW_DELAYED_EXECUTION:
            return (
                False,
                "DELAYED_DATA",
                (
                    f"Delayed EOD bar (source={bar.source}, delay={bar.delay_minutes}m) rejected "
                    "unless PAPER_ALLOW_DELAYED_EXECUTION=true."
                ),
            )
        max_age = timedelta(hours=settings.PAPER_MAX_BAR_AGE_HOURS)
        if now_utc - bar_ts > max_age:
            return (
                False,
                "STALE_DATA",
                (
                    f"Latest EOD market bar ({bar_ts.isoformat()}) exceeds max staleness "
                    f"({settings.PAPER_MAX_BAR_AGE_HOURS}h); cannot fabricate fill."
                ),
            )
        return True, "OK", "EOD market bar validated."

    # Intraday timeframes: enforce delay guard BEFORE recency check so delayed external feeds
    # cannot be mistaken for live real-time intraday quotes even with fresh timestamps.
    if (
        bar.is_delayed
        and bar.delay_minutes > settings.PAPER_MAX_INTRADAY_DELAY_MINUTES
        and not settings.PAPER_ALLOW_DELAYED_EXECUTION
    ):
        return (
            False,
            "DELAYED_DATA",
            (
                f"Delayed intraday ({bar.timeframe}) bar (source={bar.source}, "
                f"delay={bar.delay_minutes}m > cap={settings.PAPER_MAX_INTRADAY_DELAY_MINUTES}m) "
                "rejected for paper execution."
            ),
        )

    if bar_local_date != now_local_date:
        return (
            False,
            "STALE_DATA",
            (
                f"Intraday ({bar.timeframe}) bar from prior session {bar_local_date} "
                f"cannot execute on {now_local_date}."
            ),
        )

    effective_age = now_utc - bar_ts + timedelta(minutes=bar.delay_minutes)
    intraday_max_age = timedelta(minutes=settings.PAPER_MAX_INTRADAY_BAR_AGE_MINUTES)
    if effective_age > intraday_max_age:
        return (
            False,
            "STALE_DATA",
            (
                f"Latest intraday ({bar.timeframe}) bar ({bar_ts.isoformat()}, "
                f"delay={bar.delay_minutes}m) exceeds max effective age "
                f"({settings.PAPER_MAX_INTRADAY_BAR_AGE_MINUTES}m); cannot fabricate fill."
            ),
        )

    return True, "OK", "Intraday market bar validated."


@dataclass(frozen=True, slots=True)
class IngestionSummary:
    """Result summary of an idempotent market data ingestion run."""

    run_id: uuid.UUID
    provider: str
    bars_inserted: int
    bars_skipped: int
    is_delayed: bool
    delay_minutes: int
    license_note: str
    bars_conflicted: int = 0
    raw_payload_checksum_sha256: str | None = None
    data_quality_event_count: int = 0


class MarketDataIngestionService:
    """Stores normalized OHLCV bars with provenance and duplicate/conflict prevention."""

    def __init__(self, instrument_service: InstrumentService | None = None) -> None:
        self._instruments = instrument_service or InstrumentService()

    def ingest_batch(
        self,
        session: Session,
        instrument_id: uuid.UUID,
        batch: ProviderIngestionBatch,
        *,
        source_symbol: str | None = None,
        source_url: str | None = None,
        raw_payload_checksum_sha256: str | None = None,
        data_format: str | None = None,
        ingest_actor: str | None = None,
        verification_status: str | None = None,
    ) -> IngestionSummary:
        """Persist validated OHLCV bars idempotently, detecting value conflicts safely."""
        instrument = self._instruments.get_instrument(session, instrument_id)

        eff_source_symbol = sanitize_csv_cell(
            source_symbol or batch.source_symbol or instrument.symbol
        )[:128]
        eff_source_url = (source_url or batch.source_url or "").strip()[:512] or None
        eff_checksum = raw_payload_checksum_sha256 or batch.raw_payload_checksum_sha256
        eff_format = (data_format or batch.data_format or "csv").strip().lower()[:32]
        eff_verif = (
            (verification_status or batch.verification_status or "UNVERIFIED").strip().upper()[:32]
        )
        eff_actor = sanitize_csv_cell(ingest_actor)[:128] if ingest_actor else None

        run = IngestionRunModel(
            provider=batch.metadata.source,
            status="RUNNING",
            instrument_id=instrument.id,
            timeframe=batch.metadata.timeframe,
            source_symbol=eff_source_symbol,
            source_url=eff_source_url,
            raw_payload_checksum_sha256=eff_checksum,
            data_format=eff_format,
            verification_status=eff_verif,
            ingest_actor=eff_actor,
            is_delayed=batch.metadata.is_delayed,
            delay_minutes=batch.metadata.delay_minutes,
            license_note=batch.metadata.license_note,
            started_at=datetime.now(UTC),
        )
        session.add(run)
        session.flush()

        for bar in batch.bars:
            if (
                bar.instrument.symbol != instrument.symbol
                or bar.instrument.exchange != instrument.exchange
            ):
                raise DomainValidationError(
                    f"Bar instrument {bar.instrument.exchange}:{bar.instrument.symbol} "
                    f"does not match target {instrument.exchange}:{instrument.symbol}."
                )
            validate_ohlcv_bar(bar)

        inserted = 0
        skipped = 0
        conflicted = 0
        dq_events_created = 0

        if batch.bars:
            dialect_name = session.get_bind().dialect.name
            now_utc = datetime.now(UTC)

            raw_ts_list = batch.raw_timestamps
            batch_timestamps = [_ensure_utc(bar.timestamp) for bar in batch.bars]
            existing_rows = list(
                session.execute(
                    select(OhlcvBarModel).where(
                        OhlcvBarModel.instrument_id == instrument.id,
                        OhlcvBarModel.timeframe == batch.metadata.timeframe,
                        OhlcvBarModel.bar_timestamp.in_(batch_timestamps),
                    )
                )
                .scalars()
                .all()
            )
            existing_by_ts: dict[datetime, OhlcvBarModel] = {
                _ensure_utc(row.bar_timestamp): row for row in existing_rows
            }

            clean_rows: list[tuple[int, datetime, str | None]] = []
            seen_batch_bars: dict[datetime, int] = {}
            for idx, bar in enumerate(batch.bars):
                ts_utc = _ensure_utc(bar.timestamp)
                raw_ts = (
                    raw_ts_list[idx][:64] if idx < len(raw_ts_list) and raw_ts_list[idx] else None
                )
                prior_idx = seen_batch_bars.get(ts_utc)
                if prior_idx is not None:
                    prior_bar = batch.bars[prior_idx]
                    skipped += 1
                    if (
                        prior_bar.open != bar.open
                        or prior_bar.high != bar.high
                        or prior_bar.low != bar.low
                        or prior_bar.close != bar.close
                        or prior_bar.volume != bar.volume
                    ):
                        conflicted += 1
                        dq_events_created += 1
                        session.add(
                            DataQualityEventModel(
                                instrument_id=instrument.id,
                                timeframe=batch.metadata.timeframe,
                                provider=batch.metadata.source,
                                ingestion_run_id=run.id,
                                event_type="CONFLICT_BAR",
                                severity="WARNING",
                                bar_timestamp=ts_utc,
                                summary=(
                                    f"In-batch timestamp conflict at {ts_utc.isoformat()}; "
                                    "retained first bar and ignored conflicting duplicate."
                                ),
                                details_json={
                                    "existing_close": str(prior_bar.close),
                                    "incoming_close": str(bar.close),
                                    "incoming_source": batch.metadata.source,
                                },
                                recorded_at=now_utc,
                            )
                        )
                    continue

                existing_db = existing_by_ts.get(ts_utc)
                if existing_db is not None:
                    skipped += 1
                    if (
                        existing_db.open != bar.open
                        or existing_db.high != bar.high
                        or existing_db.low != bar.low
                        or existing_db.close != bar.close
                        or existing_db.volume != bar.volume
                    ):
                        conflicted += 1
                        dq_events_created += 1
                        session.add(
                            DataQualityEventModel(
                                instrument_id=instrument.id,
                                timeframe=batch.metadata.timeframe,
                                provider=batch.metadata.source,
                                ingestion_run_id=run.id,
                                event_type="CONFLICT_BAR",
                                severity="WARNING",
                                bar_timestamp=ts_utc,
                                summary=(
                                    f"Bar conflict at {ts_utc.isoformat()} from "
                                    f"{batch.metadata.source}: existing persisted OHLCV preserved."
                                ),
                                details_json={
                                    "existing": {
                                        "open": str(existing_db.open),
                                        "high": str(existing_db.high),
                                        "low": str(existing_db.low),
                                        "close": str(existing_db.close),
                                        "volume": str(existing_db.volume),
                                        "source": existing_db.source,
                                    },
                                    "incoming": {
                                        "open": str(bar.open),
                                        "high": str(bar.high),
                                        "low": str(bar.low),
                                        "close": str(bar.close),
                                        "volume": str(bar.volume),
                                        "source": batch.metadata.source,
                                    },
                                },
                                recorded_at=now_utc,
                            )
                        )
                    seen_batch_bars[ts_utc] = idx
                    continue

                seen_batch_bars[ts_utc] = idx
                clean_rows.append((idx, ts_utc, raw_ts))

            if clean_rows:
                if dialect_name == "postgresql":
                    rows = [
                        {
                            "instrument_id": instrument.id,
                            "timeframe": batch.metadata.timeframe,
                            "bar_timestamp": ts_utc,
                            "open": batch.bars[idx].open,
                            "high": batch.bars[idx].high,
                            "low": batch.bars[idx].low,
                            "close": batch.bars[idx].close,
                            "volume": batch.bars[idx].volume,
                            "source": batch.metadata.source,
                            "source_symbol": eff_source_symbol,
                            "raw_timestamp_str": raw_ts,
                            "is_delayed": batch.metadata.is_delayed,
                            "delay_minutes": batch.metadata.delay_minutes,
                            "license_note": batch.metadata.license_note,
                            "is_adjusted": batch.metadata.is_adjusted,
                            "adjustment_factor": Decimal("1"),
                            "verification_status": eff_verif,
                            "ingestion_run_id": run.id,
                            "ingested_at": now_utc,
                        }
                        for idx, ts_utc, raw_ts in clean_rows
                    ]
                    stmt = (
                        pg_insert(OhlcvBarModel)
                        .values(rows)
                        .on_conflict_do_nothing(
                            index_elements=["instrument_id", "timeframe", "bar_timestamp"]
                        )
                        .returning(OhlcvBarModel.id)
                    )
                    inserted_ids = list(session.execute(stmt).scalars().all())
                    inserted = len(inserted_ids)
                    skipped += len(rows) - inserted
                else:
                    for idx, ts_utc, raw_ts in clean_rows:
                        bar = batch.bars[idx]
                        session.add(
                            OhlcvBarModel(
                                instrument_id=instrument.id,
                                timeframe=batch.metadata.timeframe,
                                bar_timestamp=ts_utc,
                                open=bar.open,
                                high=bar.high,
                                low=bar.low,
                                close=bar.close,
                                volume=bar.volume,
                                source=batch.metadata.source,
                                source_symbol=eff_source_symbol,
                                raw_timestamp_str=raw_ts,
                                is_delayed=batch.metadata.is_delayed,
                                delay_minutes=batch.metadata.delay_minutes,
                                license_note=batch.metadata.license_note,
                                is_adjusted=batch.metadata.is_adjusted,
                                adjustment_factor=Decimal("1"),
                                verification_status=eff_verif,
                                ingestion_run_id=run.id,
                                ingested_at=now_utc,
                            )
                        )
                        inserted += 1

        run.status = "SUCCEEDED"
        run.bars_inserted = inserted
        run.bars_skipped = skipped
        run.bars_conflicted = conflicted
        run.finished_at = datetime.now(UTC)
        session.flush()

        return IngestionSummary(
            run_id=run.id,
            provider=batch.metadata.source,
            bars_inserted=inserted,
            bars_skipped=skipped,
            is_delayed=batch.metadata.is_delayed,
            delay_minutes=batch.metadata.delay_minutes,
            license_note=batch.metadata.license_note,
            bars_conflicted=conflicted,
            raw_payload_checksum_sha256=eff_checksum,
            data_quality_event_count=dq_events_created,
        )

    def query_bars(
        self,
        session: Session,
        instrument_id: uuid.UUID,
        *,
        timeframe: str = "1d",
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int = 500,
    ) -> list[OhlcvBarModel]:
        """Return persisted OHLCV bars sorted chronologically."""
        clean_tf = timeframe.strip()
        if clean_tf not in SUPPORTED_BAR_TIMEFRAMES:
            raise DomainValidationError(f"Unsupported timeframe '{timeframe}'.")
        stmt = select(OhlcvBarModel).where(
            OhlcvBarModel.instrument_id == instrument_id,
            OhlcvBarModel.timeframe == clean_tf,
        )
        if start is not None:
            stmt = stmt.where(OhlcvBarModel.bar_timestamp >= _ensure_utc(start))
        if end is not None:
            stmt = stmt.where(OhlcvBarModel.bar_timestamp <= _ensure_utc(end))
        stmt = stmt.order_by(OhlcvBarModel.bar_timestamp.asc()).limit(limit)
        return list(session.execute(stmt).scalars().all())

    def get_latest_bar(
        self,
        session: Session,
        instrument_id: uuid.UUID,
        *,
        timeframe: str = "1d",
    ) -> OhlcvBarModel | None:
        """Return the most recent stored OHLCV bar or None if none ingested."""
        stmt = (
            select(OhlcvBarModel)
            .where(
                OhlcvBarModel.instrument_id == instrument_id,
                OhlcvBarModel.timeframe == timeframe,
            )
            .order_by(OhlcvBarModel.bar_timestamp.desc())
            .limit(1)
        )
        return session.execute(stmt).scalar_one_or_none()

    def get_latest_execution_bar(
        self,
        session: Session,
        instrument_id: uuid.UUID,
        *,
        timeframe: str | None = None,
    ) -> OhlcvBarModel | None:
        """Return explicit timeframe bar, or prefer freshest intraday bar before 1d fallback."""
        if timeframe is not None:
            clean_tf = timeframe.strip()
            if clean_tf not in SUPPORTED_BAR_TIMEFRAMES:
                raise DomainValidationError(f"Unsupported timeframe '{timeframe}'.")
            return self.get_latest_bar(session, instrument_id, timeframe=clean_tf)

        intraday_candidates: list[OhlcvBarModel] = []
        for tf in INTRADAY_BAR_TIMEFRAMES:
            candidate = self.get_latest_bar(session, instrument_id, timeframe=tf)
            if candidate is not None:
                intraday_candidates.append(candidate)
        if intraday_candidates:
            return max(
                intraday_candidates,
                key=lambda b: (
                    b.bar_timestamp.replace(tzinfo=UTC)
                    if b.bar_timestamp.tzinfo is None
                    else b.bar_timestamp.astimezone(UTC)
                ),
            )
        return self.get_latest_bar(session, instrument_id, timeframe="1d")

    def assess_bar_stream_quality(
        self,
        session: Session,
        instrument_id: uuid.UUID,
        *,
        timeframe: str = "1d",
        as_of_utc: datetime | None = None,
        settings: Settings | None = None,
    ) -> dict[str, object]:
        """Inspect persisted OHLCV bars for completeness, delay, provenance, and freshness."""
        clean_tf = timeframe.strip()
        if clean_tf not in SUPPORTED_BAR_TIMEFRAMES:
            raise DomainValidationError(f"Unsupported timeframe '{timeframe}'.")

        instrument = self._instruments.get_instrument(session, instrument_id)
        db_cal = session.get(TradingCalendarModel, instrument.calendar_code)
        calendar_row_present = db_cal is not None
        cal = db_cal
        if cal is None:
            default_spec = next(
                (spec for spec in DEFAULT_CALENDARS if spec.code == instrument.calendar_code),
                None,
            )
            if default_spec is None:
                cal = MarketCalendarService().get_calendar(session, instrument.calendar_code)
            else:
                cal = TradingCalendarModel(
                    code=default_spec.code,
                    exchange=default_spec.exchange,
                    timezone=default_spec.timezone,
                    session_open_local=default_spec.session_open_local,
                    session_close_local=default_spec.session_close_local,
                    trading_weekdays=list(default_spec.trading_weekdays),
                    version=default_spec.version,
                    verification_status=default_spec.verification_status,
                    coverage_start_date=default_spec.coverage_start_date,
                    coverage_end_date=default_spec.coverage_end_date,
                    source_name="bundled_sample_default",
                )
        bars = self.query_bars(session, instrument.id, timeframe=clean_tf, limit=2000)
        eval_now = datetime.now(UTC) if as_of_utc is None else _ensure_utc(as_of_utc)
        cfg = settings or Settings(_env_file=None)

        warnings: list[str] = []
        sources = sorted({b.source for b in bars})
        license_notes = sorted({b.license_note for b in bars if b.license_note})
        has_delayed_data = any(b.is_delayed for b in bars)
        max_delay_minutes = max((b.delay_minutes for b in bars), default=0)
        is_adjusted_any = any(b.is_adjusted for b in bars)

        if not calendar_row_present:
            warnings.append(
                f"Exchange calendar '{cal.code}' is not persisted in database; using read-only "
                f"in-memory sample fallback ({cal.coverage_start_date}..{cal.coverage_end_date})."
            )
        if cal.verification_status != "VERIFIED":
            warnings.append(
                f"Exchange calendar '{cal.code}' is '{cal.verification_status}' "
                "(not independently verified)."
            )

        cal_tz = validate_timezone_name(cal.timezone)
        eval_local_date = eval_now.astimezone(cal_tz).date()
        coverage_known = bool(
            cal.coverage_start_date is not None
            and cal.coverage_end_date is not None
            and cal.coverage_start_date <= eval_local_date <= cal.coverage_end_date
        )
        for b in bars:
            b_local_date = _ensure_utc(b.bar_timestamp).astimezone(cal_tz).date()
            if (
                cal.coverage_start_date is None
                or cal.coverage_end_date is None
                or b_local_date < cal.coverage_start_date
                or b_local_date > cal.coverage_end_date
            ):
                coverage_known = False
                break

        if not coverage_known:
            warnings.append(
                f"Exchange calendar '{cal.code}' coverage "
                f"({cal.coverage_start_date}..{cal.coverage_end_date}) does not cover evaluation "
                f"or persisted bar dates; market-hours & gap detection fail closed."
            )

        if has_delayed_data:
            warnings.append(
                f"Feed contains delayed market bars (max delay={max_delay_minutes}m, "
                f"sources={sources}); never use delayed/EOD bars as real-time prices."
            )

        missing_interval_count = 0
        gap_details: list[str] = []
        prev_ts: datetime | None = None
        for b in bars:
            b_ts = _ensure_utc(b.bar_timestamp)
            has_gap, gap_reason, _ = detect_bar_interval_gap(
                session,
                cal=cal,
                timeframe=clean_tf,
                last_bar_ts=prev_ts,
                current_bar_ts=b_ts,
            )
            if has_gap:
                missing_interval_count += 1
                if gap_reason and len(gap_details) < 5:
                    gap_details.append(gap_reason)
            prev_ts = b_ts

        if missing_interval_count > 0:
            warnings.append(
                f"Detected {missing_interval_count} bar gap(s)/coverage boundary issue(s): "
                + " | ".join(gap_details)
            )

        ca_rows = list(
            session.execute(
                select(InstrumentCorporateActionModel)
                .where(InstrumentCorporateActionModel.instrument_id == instrument.id)
                .order_by(InstrumentCorporateActionModel.ex_date.asc())
            )
            .scalars()
            .all()
        )
        outlier_gap_count = 0
        ca_warnings: list[str] = []
        for idx in range(1, len(bars)):
            prev_bar = bars[idx - 1]
            curr_bar = bars[idx]
            if prev_bar.close <= ZERO:
                continue
            pct_move = abs(curr_bar.close - prev_bar.close) / prev_bar.close
            if pct_move >= Decimal("0.25"):
                prev_date = _ensure_utc(prev_bar.bar_timestamp).astimezone(cal_tz).date()
                curr_date = _ensure_utc(curr_bar.bar_timestamp).astimezone(cal_tz).date()
                covering_ca = [ca for ca in ca_rows if prev_date < ca.ex_date <= curr_date]
                if not covering_ca:
                    outlier_gap_count += 1
                    pct_disp = (pct_move * Decimal("100")).quantize(Decimal("0.01"))
                    msg = (
                        f"Unexplained close jump ({pct_disp}%) "
                        f"on {curr_date.isoformat()} with no recorded corporate action."
                    )
                    ca_warnings.append(msg)
                    if len(ca_warnings) <= 3:
                        warnings.append(msg)
        for ca in ca_rows:
            if ca.verification_status == "UNVERIFIED_MANUAL":
                ca_warnings.append(
                    f"Corporate action {ca.action_type} on {ca.ex_date.isoformat()} "
                    "is UNVERIFIED_MANUAL."
                )

        conflicted_event_count = int(
            session.execute(
                select(func.count(DataQualityEventModel.id)).where(
                    DataQualityEventModel.instrument_id == instrument.id,
                    DataQualityEventModel.timeframe == clean_tf,
                    DataQualityEventModel.event_type == "CONFLICT_BAR",
                )
            ).scalar_one()
            or 0
        )
        if conflicted_event_count > 0:
            warnings.append(
                f"Detected {conflicted_event_count} historical bar conflict event(s); "
                "existing persisted OHLCV bars were preserved."
            )

        if not instrument.is_active or instrument.lifecycle_status != "ACTIVE":
            warnings.append(
                f"Instrument lifecycle status is '{instrument.lifecycle_status}' "
                f"(is_active={instrument.is_active})."
            )

        latest_bar = bars[-1] if bars else None
        exec_ok, exec_status, exec_detail = validate_execution_bar(
            latest_bar,
            instrument_timezone=instrument.timezone,
            as_of_utc=eval_now,
            settings=cfg,
            expected_timeframe=clean_tf,
        )
        if not exec_ok:
            warnings.append(f"Latest bar execution check ({exec_status}): {exec_detail}")

        earliest_ts = _ensure_utc(bars[0].bar_timestamp) if bars else None
        latest_ts = _ensure_utc(latest_bar.bar_timestamp) if latest_bar is not None else None

        return {
            "instrument_id": instrument.id,
            "symbol": instrument.symbol,
            "exchange": instrument.exchange,
            "timeframe": clean_tf,
            "lifecycle_status": instrument.lifecycle_status,
            "calendar_code": cal.code,
            "calendar_verification_status": cal.verification_status,
            "calendar_coverage_start": cal.coverage_start_date,
            "calendar_coverage_end": cal.coverage_end_date,
            "calendar_coverage_known": coverage_known,
            "calendar_row_present": calendar_row_present,
            "bar_count": len(bars),
            "earliest_timestamp": earliest_ts,
            "latest_timestamp": latest_ts,
            "sources": sources,
            "license_notes": license_notes,
            "has_delayed_data": has_delayed_data,
            "max_delay_minutes": max_delay_minutes,
            "is_adjusted_any": is_adjusted_any,
            "missing_interval_count": missing_interval_count,
            "outlier_gap_count": outlier_gap_count,
            "conflicted_event_count": conflicted_event_count,
            "ca_warnings": ca_warnings,
            "execution_ready": exec_ok,
            "execution_status": exec_status,
            "execution_detail": exec_detail,
            "warnings": warnings,
        }

    def list_ingestion_runs(
        self,
        session: Session,
        *,
        instrument_id: uuid.UUID | None = None,
        provider: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[IngestionRunModel]:
        """Return reverse-chronological ingestion run records for operational auditability."""
        stmt = select(IngestionRunModel)
        if instrument_id is not None:
            stmt = stmt.where(IngestionRunModel.instrument_id == instrument_id)
        if provider is not None:
            stmt = stmt.where(IngestionRunModel.provider == provider.strip())
        if status is not None:
            stmt = stmt.where(IngestionRunModel.status == status.strip().upper())
        stmt = stmt.order_by(IngestionRunModel.started_at.desc()).limit(limit)
        return list(session.execute(stmt).scalars().all())

    def list_data_quality_events(
        self,
        session: Session,
        *,
        instrument_id: uuid.UUID | None = None,
        event_type: str | None = None,
        severity: str | None = None,
        limit: int = 100,
    ) -> list[DataQualityEventModel]:
        """Return reverse-chronological data quality anomalies, conflicts, and snapshots."""
        stmt = select(DataQualityEventModel)
        if instrument_id is not None:
            stmt = stmt.where(DataQualityEventModel.instrument_id == instrument_id)
        if event_type is not None:
            stmt = stmt.where(DataQualityEventModel.event_type == event_type.strip().upper())
        if severity is not None:
            stmt = stmt.where(DataQualityEventModel.severity == severity.strip().upper())
        stmt = stmt.order_by(DataQualityEventModel.recorded_at.desc()).limit(limit)
        return list(session.execute(stmt).scalars().all())

    def record_quality_snapshot(
        self,
        session: Session,
        instrument_id: uuid.UUID,
        *,
        timeframe: str = "1d",
        provider: str = "system",
        as_of_utc: datetime | None = None,
        settings: Settings | None = None,
    ) -> tuple[dict[str, object], DataQualityEventModel]:
        """Evaluate current stream quality and persist an immutable trend snapshot."""
        report = self.assess_bar_stream_quality(
            session,
            instrument_id,
            timeframe=timeframe,
            as_of_utc=as_of_utc,
            settings=settings,
        )
        warn_list = report.get("warnings")
        warn_count = len(warn_list) if isinstance(warn_list, list) else 0
        raw_missing = report.get("missing_interval_count")
        raw_outlier = report.get("outlier_gap_count")
        raw_conflict = report.get("conflicted_event_count")
        missing_count = raw_missing if isinstance(raw_missing, int) else 0
        outlier_count = raw_outlier if isinstance(raw_outlier, int) else 0
        conflict_count = raw_conflict if isinstance(raw_conflict, int) else 0
        severity = "INFO"
        if conflict_count > 0 or outlier_count > 0:
            severity = "WARNING"
        elif warn_count > 0 or missing_count > 0:
            severity = "WARNING"

        snap = DataQualityEventModel(
            instrument_id=instrument_id,
            timeframe=timeframe.strip(),
            provider=provider.strip() or "system",
            ingestion_run_id=None,
            event_type="QUALITY_SNAPSHOT",
            severity=severity,
            bar_timestamp=(
                report["latest_timestamp"]
                if isinstance(report.get("latest_timestamp"), datetime)
                else None
            ),
            summary=(
                f"Quality snapshot ({timeframe}): bars={report['bar_count']}, "
                f"missing={missing_count}, outliers={outlier_count}, "
                f"conflicts={conflict_count}, ready={report['execution_ready']}."
            )[:500],
            details_json={
                "bar_count": report["bar_count"],
                "missing_interval_count": missing_count,
                "outlier_gap_count": outlier_count,
                "conflicted_event_count": conflict_count,
                "execution_ready": report["execution_ready"],
                "execution_status": report["execution_status"],
                "warning_count": warn_count,
            },
            recorded_at=datetime.now(UTC),
        )
        session.add(snap)
        session.flush()
        return report, snap

    def get_dashboard_summary(
        self,
        session: Session,
        *,
        timeframe: str = "1d",
        as_of_utc: datetime | None = None,
        settings: Settings | None = None,
        limit: int = 100,
    ) -> dict[str, object]:
        """Aggregate multi-instrument coverage, freshness, runs, and quality events."""
        instruments = self._instruments.list_instruments(session, active_only=False, limit=limit)
        coverage_items: list[dict[str, object]] = []
        for inst in instruments:
            report = self.assess_bar_stream_quality(
                session,
                inst.id,
                timeframe=timeframe,
                as_of_utc=as_of_utc,
                settings=settings,
            )
            coverage_items.append(report)

        runs = self.list_ingestion_runs(session, limit=25)
        events = self.list_data_quality_events(session, limit=50)
        return {
            "timeframe": timeframe.strip(),
            "instrument_count": len(coverage_items),
            "instruments": coverage_items,
            "recent_runs": runs,
            "recent_quality_events": events,
        }
