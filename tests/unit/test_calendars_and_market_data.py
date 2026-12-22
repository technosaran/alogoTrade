"""Unit tests for Step 3 & Step 4 calendars, instrument master, and CSV/EOD ingestion."""

from collections.abc import Generator
from datetime import UTC, date, datetime, time
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from backend.core.domain import AssetClass, MarketCalendarOverride, MarketRegion
from backend.core.exceptions import ConflictError, DomainValidationError
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.ingestion import MarketDataIngestionService
from backend.market_data.instruments import InstrumentService
from backend.market_data.providers.csv_provider import CsvMarketDataProvider
from backend.market_data.providers.external_eod import StooqEodProvider
from backend.storage.base import Base


@pytest.fixture()
def db_session() -> Generator[Session, None, None]:
    """Create an isolated in-memory SQLAlchemy schema session for unit tests."""
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = session_factory()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def test_calendars_handle_ist_dst_holidays_and_special_sessions(db_session: Session) -> None:
    """Calendars evaluate IST (+05:30), US DST shifts, holidays, and special sessions."""
    cal_svc = MarketCalendarService()
    cal_svc.seed_defaults(db_session)

    # 2026-07-06 is Monday: NSE open 09:15-15:30 IST = 03:45-10:00 UTC
    nse_open = cal_svc.evaluate_session(
        db_session, "NSE_CASH", datetime(2026, 7, 6, 4, 0, tzinfo=UTC)
    )
    assert nse_open.is_open is True

    nse_pre = cal_svc.evaluate_session(
        db_session, "NSE_CASH", datetime(2026, 7, 6, 3, 44, tzinfo=UTC)
    )
    assert nse_pre.is_open is False

    # 2026-01-26 Republic Day holiday
    nse_holiday = cal_svc.evaluate_session(
        db_session, "NSE_CASH", datetime(2026, 1, 26, 5, 0, tzinfo=UTC)
    )
    assert nse_holiday.is_open is False
    assert nse_holiday.override_name == "Republic Day"

    # US DST check: NYSE open 09:30 EDT = 13:30 UTC in July, 09:30 EST = 14:30 UTC in Dec
    nyse_summer = cal_svc.evaluate_session(
        db_session, "NYSE_CASH", datetime(2026, 7, 6, 13, 30, tzinfo=UTC)
    )
    assert nyse_summer.is_open is True

    nyse_winter_too_early = cal_svc.evaluate_session(
        db_session, "NYSE_CASH", datetime(2026, 12, 7, 13, 30, tzinfo=UTC)
    )
    assert nyse_winter_too_early.is_open is False

    nyse_winter_open = cal_svc.evaluate_session(
        db_session, "NYSE_CASH", datetime(2026, 12, 7, 14, 30, tzinfo=UTC)
    )
    assert nyse_winter_open.is_open is True

    # Maintainable special Sunday session override (e.g., Muhurat trading)
    cal_svc.upsert_override(
        db_session,
        MarketCalendarOverride(
            calendar_code="NSE_CASH",
            session_date=date(2026, 11, 8),
            name="Muhurat Trading",
            is_closed=False,
            open_local=time(18, 0),
            close_local=time(19, 0),
            version="2026.2",
        ),
    )
    muhurat = cal_svc.evaluate_session(
        db_session, "NSE_CASH", datetime(2026, 11, 8, 12, 45, tzinfo=UTC)
    )
    assert muhurat.is_open is True
    assert muhurat.override_name == "Muhurat Trading"


def test_instrument_registration_prevents_duplicates_and_bad_precision(
    db_session: Session,
) -> None:
    """InstrumentService enforces unique (exchange, symbol) and positive tick/lot sizes."""
    MarketCalendarService().seed_defaults(db_session)
    inst_svc = InstrumentService()

    inst = inst_svc.register_instrument(
        db_session,
        symbol="RELIANCE",
        exchange="NSE",
        region=MarketRegion.INDIA,
        asset_class=AssetClass.EQUITY,
        currency="INR",
        tick_size=Decimal("0.05"),
        lot_size=Decimal("1"),
        calendar_code="NSE_CASH",
        isin="INE002A01018",
    )
    assert inst.symbol == "RELIANCE"

    with pytest.raises(ConflictError):
        inst_svc.register_instrument(
            db_session,
            symbol="reliance",
            exchange="nse",
            region=MarketRegion.INDIA,
            asset_class=AssetClass.EQUITY,
            currency="INR",
            tick_size=Decimal("0.05"),
            lot_size=Decimal("1"),
            calendar_code="NSE_CASH",
        )

    with pytest.raises(DomainValidationError):
        inst_svc.register_instrument(
            db_session,
            symbol="INFY",
            exchange="NSE",
            region=MarketRegion.INDIA,
            asset_class=AssetClass.EQUITY,
            currency="INR",
            tick_size=Decimal("0"),
            lot_size=Decimal("1"),
            calendar_code="NSE_CASH",
        )


def test_csv_ingestion_deduplicates_and_preserves_metadata(db_session: Session) -> None:
    """Re-ingesting identical CSV bars skips duplicates and preserves provenance metadata."""
    MarketCalendarService().seed_defaults(db_session)
    inst_svc = InstrumentService()
    inst = inst_svc.register_instrument(
        db_session,
        symbol="TCS",
        exchange="NSE",
        region=MarketRegion.INDIA,
        asset_class=AssetClass.EQUITY,
        currency="INR",
        tick_size=Decimal("0.05"),
        lot_size=Decimal("1"),
        calendar_code="NSE_CASH",
    )
    spec = inst_svc.to_spec(inst)

    csv_payload = (
        "timestamp,open,high,low,close,volume\n"
        "2026-07-06,3900.00,3950.50,3890.00,3942.25,1250000\n"
        "2026-07-07,3945.00,3960.00,3920.00,3955.00,980000\n"
    )
    csv_provider = CsvMarketDataProvider()
    batch = csv_provider.parse_csv_text(csv_payload, spec)

    ingestion_svc = MarketDataIngestionService(inst_svc)
    first_run = ingestion_svc.ingest_batch(db_session, inst.id, batch)
    assert first_run.bars_inserted == 2
    assert first_run.bars_skipped == 0
    assert first_run.provider == "local_csv"

    second_run = ingestion_svc.ingest_batch(db_session, inst.id, batch)
    assert second_run.bars_inserted == 0
    assert second_run.bars_skipped == 2

    stored = ingestion_svc.query_bars(db_session, inst.id)
    assert len(stored) == 2
    assert stored[0].close == Decimal("3942.25")
    assert stored[0].license_note == CsvMarketDataProvider.LICENSE_NOTE


def test_csv_rejects_invalid_ohlcv_and_stooq_sets_delay_metadata(db_session: Session) -> None:
    """Invalid OHLCV fails validation; Stooq adapter explicitly marks 1440m delay."""
    MarketCalendarService().seed_defaults(db_session)
    inst_svc = InstrumentService()
    inst = inst_svc.register_instrument(
        db_session,
        symbol="AAPL",
        exchange="NASDAQ",
        region=MarketRegion.GLOBAL,
        asset_class=AssetClass.EQUITY,
        currency="USD",
        tick_size=Decimal("0.01"),
        lot_size=Decimal("1"),
        calendar_code="NASDAQ_CASH",
    )
    spec = inst_svc.to_spec(inst)

    bad_csv = "timestamp,open,high,low,close,volume\n2026-07-06,200,190,195,198,1000\n"
    with pytest.raises(DomainValidationError, match="OHLC invariant"):
        CsvMarketDataProvider().parse_csv_text(bad_csv, spec)

    fake_stooq_csv = (
        "Date,Open,High,Low,Close,Volume\n2026-07-06,210.10,212.50,209.80,211.95,4500000\n"
    )
    stooq = StooqEodProvider(fetcher=lambda _url, _timeout: fake_stooq_csv)
    batch = stooq.fetch_daily_bars(spec, "aapl.us")
    assert batch.metadata.source == "stooq_eod"
    assert batch.metadata.is_delayed is True
    assert batch.metadata.delay_minutes == 1440
    assert "not suitable for live execution" in batch.metadata.license_note


def test_calendar_fail_closed_coverage_and_2027_import(db_session: Session) -> None:
    """2027+ dates fail closed until imported; SAMPLE_DEFAULT fails when completeness required."""
    cal_svc = MarketCalendarService()
    cal_svc.seed_defaults(db_session)

    # 2026 baseline is SAMPLE_DEFAULT and fails when require_complete_coverage=True
    incomplete = cal_svc.evaluate_session(
        db_session,
        "NSE_CASH",
        datetime(2026, 7, 6, 4, 0, tzinfo=UTC),
        require_complete_coverage=True,
    )
    assert incomplete.is_open is False
    assert incomplete.completeness_status == "SAMPLE_DEFAULT"

    # 2027-01-04 (Monday) has no verified holiday coverage -> fails closed
    unknown_2027 = cal_svc.evaluate_session(
        db_session,
        "NSE_CASH",
        datetime(2027, 1, 4, 4, 0, tzinfo=UTC),
    )
    assert unknown_2027.is_open is False
    assert unknown_2027.coverage_known is False

    # Import verified 2027 calendar with HOLIDAY, EMERGENCY_CLOSURE, and EARLY_CLOSE
    summary = cal_svc.import_overrides_from_payload(
        db_session,
        calendar_code="NSE_CASH",
        fmt="json",
        payload_text=(
            "["
            '{"session_date": "2027-01-26", "name": "Republic Day", "override_type": "HOLIDAY"},'
            '{"session_date": "2027-02-10", "name": "Grid Emergency",'
            ' "override_type": "EMERGENCY_CLOSURE"},'
            '{"session_date": "2027-10-29", "name": "Diwali Early Close",'
            ' "override_type": "EARLY_CLOSE", "close_local": "13:30:00"}'
            "]"
        ),
        version="2027.1",
        completeness_status="COMPLETE",
        coverage_start_date=date(2027, 1, 1),
        coverage_end_date=date(2027, 12, 31),
        verification_source="NSE Official Holiday Circular 2027",
    )
    assert summary.overrides_upserted == 3
    assert summary.completeness_status == "COMPLETE"
    assert summary.verification_source == "NSE Official Holiday Circular 2027"

    # Now 2027-01-04 open & require_complete_coverage=True passes
    open_2027 = cal_svc.evaluate_session(
        db_session,
        "NSE_CASH",
        datetime(2027, 1, 4, 4, 0, tzinfo=UTC),
        require_complete_coverage=True,
    )
    assert open_2027.is_open is True
    assert open_2027.coverage_known is True

    # Emergency closure blocks trading
    emerg = cal_svc.evaluate_session(
        db_session,
        "NSE_CASH",
        datetime(2027, 2, 10, 4, 0, tzinfo=UTC),
    )
    assert emerg.is_open is False
    assert emerg.override_type == "EMERGENCY_CLOSURE"

    # Early close open at 13:00 IST (07:30 UTC), closed at 14:00 IST (08:30 UTC)
    assert (
        cal_svc.evaluate_session(
            db_session, "NSE_CASH", datetime(2027, 10, 29, 7, 30, tzinfo=UTC)
        ).is_open
        is True
    )
    assert (
        cal_svc.evaluate_session(
            db_session, "NSE_CASH", datetime(2027, 10, 29, 8, 30, tzinfo=UTC)
        ).is_open
        is False
    )


def test_calendar_import_rejects_duplicates_gaps_and_inconsistent_overrides(
    db_session: Session,
) -> None:
    """Calendar imports reject duplicates, coverage gaps, bad JSON types, and inconsistencies."""
    cal_svc = MarketCalendarService()
    cal_svc.seed_defaults(db_session)

    # Empty overrides or missing/unverified verification_source CANNOT be declared COMPLETE
    with pytest.raises(DomainValidationError, match="empty override"):
        cal_svc.import_calendar_schedule(
            db_session,
            calendar_code="NSE_CASH",
            version="2026.empty",
            completeness_status="COMPLETE",
            coverage_start_date=date(2026, 1, 1),
            coverage_end_date=date(2026, 12, 31),
            overrides=[],
            verification_source="NSE Official Holiday Circular 2026",
        )
    with pytest.raises(DomainValidationError, match="verification_source"):
        cal_svc.import_calendar_schedule(
            db_session,
            calendar_code="NSE_CASH",
            version="2026.unverified",
            completeness_status="COMPLETE",
            coverage_start_date=date(2026, 1, 1),
            coverage_end_date=date(2026, 12, 31),
            overrides=[
                MarketCalendarOverride(
                    calendar_code="NSE_CASH",
                    session_date=date(2026, 1, 26),
                    name="Republic Day",
                    is_closed=True,
                    version="2026.2",
                )
            ],
            verification_source="unverified",
        )

    # First mark 2026 COMPLETE with verified holiday + provenance
    cal_svc.import_calendar_schedule(
        db_session,
        calendar_code="NSE_CASH",
        version="2026.2",
        completeness_status="COMPLETE",
        coverage_start_date=date(2026, 1, 1),
        coverage_end_date=date(2026, 12, 31),
        overrides=[
            MarketCalendarOverride(
                calendar_code="NSE_CASH",
                session_date=date(2026, 1, 26),
                name="Republic Day",
                is_closed=True,
                version="2026.2",
            )
        ],
        verification_source="NSE Official Holiday Circular 2026",
    )

    # Importing 2028 skipping 2027 creates an unverified coverage gap -> rejected
    with pytest.raises(DomainValidationError, match="Non-contiguous COMPLETE"):
        cal_svc.import_calendar_schedule(
            db_session,
            calendar_code="NSE_CASH",
            version="2028.1",
            completeness_status="COMPLETE",
            coverage_start_date=date(2028, 1, 1),
            coverage_end_date=date(2028, 12, 31),
            overrides=[
                MarketCalendarOverride(
                    calendar_code="NSE_CASH",
                    session_date=date(2028, 1, 26),
                    name="Republic Day",
                    is_closed=True,
                    version="2028.1",
                )
            ],
            verification_source="NSE Official Holiday Circular 2028",
        )

    # Duplicate session_date in import payload -> rejected
    with pytest.raises(DomainValidationError, match="Duplicate override date"):
        cal_svc.import_overrides_from_payload(
            db_session,
            calendar_code="NSE_CASH",
            fmt="json",
            payload_text=(
                "["
                '{"session_date":"2027-01-26","name":"Republic Day"},'
                '{"session_date":"2027-01-26","name":"Duplicate"}'
                "]"
            ),
            version="2027.1",
            completeness_status="COMPLETE",
            coverage_start_date=date(2027, 1, 1),
            coverage_end_date=date(2027, 12, 31),
            verification_source="NSE Official Holiday Circular 2027",
        )

    # Non-boolean is_closed string in JSON -> rejected instead of bool("false") == True
    with pytest.raises(DomainValidationError, match="JSON boolean"):
        cal_svc.import_overrides_from_payload(
            db_session,
            calendar_code="NSE_CASH",
            fmt="json",
            payload_text='[{"session_date":"2027-01-26","name":"Bad","is_closed":"false"}]',
            version="2027.1",
            completeness_status="COMPLETE",
            coverage_start_date=date(2027, 1, 1),
            coverage_end_date=date(2027, 12, 31),
            verification_source="NSE Official Holiday Circular 2027",
        )

    # HOLIDAY with open_local/close_local -> rejected
    with pytest.raises(DomainValidationError, match="cannot specify open_local"):
        cal_svc.upsert_override(
            db_session,
            MarketCalendarOverride(
                calendar_code="NSE_CASH",
                session_date=date(2027, 1, 26),
                name="Republic Day",
                override_type="HOLIDAY",
                is_closed=True,
                open_local=time(9, 15),
                close_local=time(15, 30),
                version="2027.1",
            ),
        )
