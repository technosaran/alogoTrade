"""Idempotent PostgreSQL market data ingestion and query service."""

from dataclasses import dataclass
from datetime import UTC, datetime
import uuid

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from backend.core.exceptions import DomainValidationError
from backend.market_data.instruments import InstrumentService
from backend.market_data.providers import ProviderIngestionBatch
from backend.market_data.providers.csv_provider import validate_ohlcv_bar
from backend.storage.models.market_data import IngestionRunModel, OhlcvBarModel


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


class MarketDataIngestionService:
    """Stores normalized OHLCV bars with provenance and duplicate prevention."""

    def __init__(self, instrument_service: InstrumentService | None = None) -> None:
        self._instruments = instrument_service or InstrumentService()

    def ingest_batch(
        self,
        session: Session,
        instrument_id: uuid.UUID,
        batch: ProviderIngestionBatch,
    ) -> IngestionSummary:
        """Persist validated OHLCV bars idempotently, skipping exact duplicate timestamps."""
        instrument = self._instruments.get_instrument(session, instrument_id)

        run = IngestionRunModel(
            provider=batch.metadata.source,
            status="RUNNING",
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
        if batch.bars:
            dialect_name = session.get_bind().dialect.name
            now_utc = datetime.now(UTC)

            if dialect_name == "postgresql":
                rows = [
                    {
                        "instrument_id": instrument.id,
                        "timeframe": batch.metadata.timeframe,
                        "bar_timestamp": bar.timestamp.astimezone(UTC),
                        "open": bar.open,
                        "high": bar.high,
                        "low": bar.low,
                        "close": bar.close,
                        "volume": bar.volume,
                        "source": batch.metadata.source,
                        "is_delayed": batch.metadata.is_delayed,
                        "delay_minutes": batch.metadata.delay_minutes,
                        "license_note": batch.metadata.license_note,
                        "is_adjusted": batch.metadata.is_adjusted,
                        "ingestion_run_id": run.id,
                        "ingested_at": now_utc,
                    }
                    for bar in batch.bars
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
                skipped = len(rows) - inserted
            else:
                existing_timestamps = set(
                    session.execute(
                        select(OhlcvBarModel.bar_timestamp).where(
                            OhlcvBarModel.instrument_id == instrument.id,
                            OhlcvBarModel.timeframe == batch.metadata.timeframe,
                        )
                    )
                    .scalars()
                    .all()
                )
                normalized_existing = {
                    (ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts.astimezone(UTC))
                    for ts in existing_timestamps
                }
                seen_in_batch: set[datetime] = set()
                for bar in batch.bars:
                    ts_utc = bar.timestamp.astimezone(UTC)
                    if ts_utc in normalized_existing or ts_utc in seen_in_batch:
                        skipped += 1
                        continue
                    seen_in_batch.add(ts_utc)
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
                            is_delayed=batch.metadata.is_delayed,
                            delay_minutes=batch.metadata.delay_minutes,
                            license_note=batch.metadata.license_note,
                            is_adjusted=batch.metadata.is_adjusted,
                            ingestion_run_id=run.id,
                            ingested_at=now_utc,
                        )
                    )
                    inserted += 1

        run.status = "SUCCEEDED"
        run.bars_inserted = inserted
        run.bars_skipped = skipped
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
        stmt = select(OhlcvBarModel).where(
            OhlcvBarModel.instrument_id == instrument_id,
            OhlcvBarModel.timeframe == timeframe,
        )
        if start is not None:
            stmt = stmt.where(OhlcvBarModel.bar_timestamp >= start.astimezone(UTC))
        if end is not None:
            stmt = stmt.where(OhlcvBarModel.bar_timestamp <= end.astimezone(UTC))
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
