"""Phase 2 historical dataset and immutable backtest simulation ORM models."""

from datetime import UTC, datetime
from decimal import Decimal
import uuid

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
    event,
)
from sqlalchemy.orm import Mapped, mapped_column

from backend.core.exceptions import ConflictError
from backend.storage.base import Base
from backend.storage.models.types import BIGINT_PK_TYPE, JSON_VARIANT_TYPE, MONEY_NUMERIC


class HistoricalDatasetModel(Base):
    """Immutable versioned historical OHLCV dataset snapshot with validation report."""

    __tablename__ = "historical_datasets"
    __table_args__ = (
        UniqueConstraint("instrument_id", "timeframe", "version"),
        UniqueConstraint(
            "instrument_id",
            "timeframe",
            "checksum_sha256",
            name="uq_historical_datasets_checksum",
        ),
        CheckConstraint("version >= 1", name="dataset_version_positive"),
        CheckConstraint("record_count >= 0", name="dataset_record_count_non_negative"),
        CheckConstraint("accepted_count >= 0", name="dataset_accepted_non_negative"),
        CheckConstraint("rejected_count >= 0", name="dataset_rejected_non_negative"),
        CheckConstraint(
            "status IN ("
            "'VALID', 'PARTIAL_REJECTED', 'INCOMPLETE_GAPS', "
            "'INSUFFICIENT_COVERAGE', 'INVALID_TIMESTAMPS', 'REJECTED'"
            ")",
            name="dataset_status_valid",
        ),
        Index("ix_historical_datasets_lookup", "instrument_id", "timeframe", "imported_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    instrument_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("instruments.id", ondelete="RESTRICT"),
        nullable=False,
    )
    exchange: Mapped[str] = mapped_column(String(32), nullable=False)
    symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(16), nullable=False)
    version: Mapped[int] = mapped_column(Integer(), nullable=False)
    dataset_tag: Mapped[str] = mapped_column(String(128), nullable=False)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    license_note: Mapped[str] = mapped_column(String(255), nullable=False)
    is_adjusted: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=False)
    parent_dataset_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("historical_datasets.id", ondelete="RESTRICT"),
        nullable=True,
    )
    adjustment_metadata_json: Mapped[dict[str, object] | None] = mapped_column(
        JSON_VARIANT_TYPE, nullable=True
    )
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    record_count: Mapped[int] = mapped_column(Integer(), nullable=False)
    accepted_count: Mapped[int] = mapped_column(Integer(), nullable=False)
    rejected_count: Mapped[int] = mapped_column(Integer(), nullable=False)
    missing_bars_count: Mapped[int] = mapped_column(Integer(), nullable=False, default=0)
    start_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    end_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source_timezone: Mapped[str] = mapped_column(String(64), nullable=False, default="UTC")
    normalized_timezone: Mapped[str] = mapped_column(String(16), nullable=False, default="UTC")
    checksum_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    validation_report: Mapped[dict[str, object]] = mapped_column(JSON_VARIANT_TYPE, nullable=False)
    imported_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class HistoricalDatasetBarModel(Base):
    """Normalized immutable candle belonging to a versioned HistoricalDatasetModel."""

    __tablename__ = "historical_dataset_bars"
    __table_args__ = (
        UniqueConstraint("dataset_id", "bar_timestamp"),
        Index("ix_historical_dataset_bars_order", "dataset_id", "bar_index"),
        CheckConstraint("bar_index >= 0", name="dataset_bar_index_non_negative"),
        CheckConstraint("open > 0", name="dataset_bar_open_positive"),
        CheckConstraint("high >= low", name="dataset_bar_high_gte_low"),
        CheckConstraint("low > 0", name="dataset_bar_low_positive"),
        CheckConstraint("close > 0", name="dataset_bar_close_positive"),
        CheckConstraint("volume >= 0", name="dataset_bar_volume_non_negative"),
    )

    id: Mapped[int] = mapped_column(BIGINT_PK_TYPE, primary_key=True, autoincrement=True)
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("historical_datasets.id", ondelete="CASCADE"),
        nullable=False,
    )
    bar_index: Mapped[int] = mapped_column(Integer(), nullable=False)
    bar_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    open: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    high: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    low: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    close: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    volume: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)


class BacktestRunModel(Base):
    """Immutable historical backtest run recording full inputs, assumptions, and metrics."""

    __tablename__ = "backtest_runs"
    __table_args__ = (
        CheckConstraint("initial_capital > 0", name="backtest_initial_capital_positive"),
        CheckConstraint("final_equity >= 0", name="backtest_final_equity_non_negative"),
        CheckConstraint("slippage_bps >= 0", name="backtest_slippage_non_negative"),
        CheckConstraint(
            "max_participation_rate > 0 AND max_participation_rate <= 1",
            name="backtest_participation_range",
        ),
        CheckConstraint(
            "status IN ('SUCCEEDED', 'FAILED')",
            name="backtest_status_valid",
        ),
        CheckConstraint(
            "gap_policy IN ('REJECT_INCOMPLETE', 'ALLOW_GAPS_EXPLICIT')",
            name="backtest_gap_policy_valid",
        ),
        CheckConstraint(
            "risk_free_rate >= 0 AND risk_free_rate <= 1",
            name="backtest_risk_free_rate_range",
        ),
        CheckConstraint(
            "volume_impact_bps >= 0",
            name="backtest_volume_impact_non_negative",
        ),
        CheckConstraint(
            "session_minutes_per_day > 0 AND session_minutes_per_day <= 1440",
            name="backtest_session_minutes_range",
        ),
        Index("ix_backtest_runs_lookup", "instrument_id", "strategy_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    reproduced_from_run_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("backtest_runs.id", ondelete="SET NULL"),
        nullable=True,
    )
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("historical_datasets.id", ondelete="RESTRICT"),
        nullable=False,
    )
    dataset_version: Mapped[int] = mapped_column(Integer(), nullable=False)
    dataset_checksum_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    instrument_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("instruments.id", ondelete="RESTRICT"),
        nullable=False,
    )
    timeframe: Mapped[str] = mapped_column(String(16), nullable=False)
    strategy_id: Mapped[str] = mapped_column(String(64), nullable=False)
    strategy_version: Mapped[str] = mapped_column(String(32), nullable=False)
    strategy_params: Mapped[dict[str, object]] = mapped_column(JSON_VARIANT_TYPE, nullable=False)
    initial_capital: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    final_equity: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    fee_schedule_code: Mapped[str] = mapped_column(String(64), nullable=False)
    fee_schedule_snapshot: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False
    )
    slippage_bps: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    volume_impact_bps: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0")
    )
    max_participation_rate: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    execution_dataset_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("historical_datasets.id", ondelete="RESTRICT"),
        nullable=True,
    )
    session_minutes_per_day: Mapped[int] = mapped_column(Integer(), nullable=False, default=390)
    corporate_actions: Mapped[list[dict[str, object]] | None] = mapped_column(
        JSON_VARIANT_TYPE, nullable=True
    )
    risk_config: Mapped[dict[str, object]] = mapped_column(JSON_VARIANT_TYPE, nullable=False)
    assumptions: Mapped[dict[str, object]] = mapped_column(JSON_VARIANT_TYPE, nullable=False)
    metrics: Mapped[dict[str, object]] = mapped_column(JSON_VARIANT_TYPE, nullable=False)
    gap_policy: Mapped[str] = mapped_column(String(32), nullable=False, default="REJECT_INCOMPLETE")
    execution_model: Mapped[str] = mapped_column(
        String(64), nullable=False, default="deterministic-ohlc-v2.0"
    )
    risk_free_rate: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0")
    )
    finished_with_open_position: Mapped[bool] = mapped_column(
        Boolean(), nullable=False, default=False
    )
    open_position: Mapped[dict[str, object] | None] = mapped_column(
        JSON_VARIANT_TYPE, nullable=True
    )
    engine_version: Mapped[str] = mapped_column(String(32), nullable=False)
    start_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    end_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    error_detail: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
    completed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class BacktestOrderModel(Base):
    """Simulated order lifecycle & risk decision log isolated to a BacktestRunModel."""

    __tablename__ = "backtest_orders"
    __table_args__ = (
        CheckConstraint("quantity > 0", name="backtest_order_qty_positive"),
        CheckConstraint("filled_quantity >= 0", name="backtest_order_filled_non_negative"),
        Index("ix_backtest_orders_run", "backtest_run_id", "signal_bar_index"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    logical_order_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    event_sequence: Mapped[int] = mapped_column(Integer(), nullable=False, default=1)
    backtest_run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("backtest_runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    signal_bar_index: Mapped[int] = mapped_column(Integer(), nullable=False)
    signal_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    execution_bar_index: Mapped[int | None] = mapped_column(Integer(), nullable=True)
    execution_timestamp: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    order_type: Mapped[str] = mapped_column(String(16), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    event_fill_quantity: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0")
    )
    filled_quantity: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0")
    )
    remaining_quantity: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0")
    )
    limit_price: Mapped[Decimal | None] = mapped_column(MONEY_NUMERIC, nullable=True)
    stop_price: Mapped[Decimal | None] = mapped_column(MONEY_NUMERIC, nullable=True)
    fill_price: Mapped[Decimal | None] = mapped_column(MONEY_NUMERIC, nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    reason: Mapped[str] = mapped_column(String(500), nullable=False)


class BacktestTradeModel(Base):
    """Completed trade (exit or partial exit against weighted cost) recorded in a backtest."""

    __tablename__ = "backtest_trades"
    __table_args__ = (
        CheckConstraint("quantity > 0", name="backtest_trade_qty_positive"),
        Index("ix_backtest_trades_run", "backtest_run_id", "exit_bar_index"),
    )

    id: Mapped[int] = mapped_column(BIGINT_PK_TYPE, primary_key=True, autoincrement=True)
    backtest_run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("backtest_runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    entry_bar_index: Mapped[int] = mapped_column(Integer(), nullable=False)
    exit_bar_index: Mapped[int] = mapped_column(Integer(), nullable=False)
    entry_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    exit_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    side: Mapped[str] = mapped_column(String(8), nullable=False, default="LONG")
    quantity: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    entry_price: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    exit_price: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    gross_pnl: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    fees_and_taxes: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    slippage_cost: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    net_pnl: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    return_pct: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    holding_bars: Mapped[int] = mapped_column(Integer(), nullable=False)
    holding_seconds: Mapped[int] = mapped_column(Integer(), nullable=False)
    entry_reason: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    exit_reason: Mapped[str] = mapped_column(String(255), nullable=False, default="")


class BacktestEquityPointModel(Base):
    """Per-bar mark-to-market cash, inventory, equity, and drawdown series for a backtest."""

    __tablename__ = "backtest_equity_points"
    __table_args__ = (
        UniqueConstraint("backtest_run_id", "bar_index"),
        Index("ix_backtest_equity_run", "backtest_run_id", "bar_index"),
    )

    id: Mapped[int] = mapped_column(BIGINT_PK_TYPE, primary_key=True, autoincrement=True)
    backtest_run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("backtest_runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    bar_index: Mapped[int] = mapped_column(Integer(), nullable=False)
    bar_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    position_quantity: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    cash_balance: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    market_value: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    equity: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    drawdown_amount: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    drawdown_pct: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    daily_realized_pnl: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)


def _reject_completed_backtest_mutation(
    _mapper: object,
    _connection: object,
    target: object,
) -> None:
    raise ConflictError(
        f"Completed backtest artifact {type(target).__name__} is immutable "
        "and cannot be modified after completion.",
        code="BACKTEST_IMMUTABLE",
    )


for _immutable_bt_model in (
    HistoricalDatasetModel,
    HistoricalDatasetBarModel,
    BacktestRunModel,
    BacktestOrderModel,
    BacktestTradeModel,
    BacktestEquityPointModel,
):
    event.listen(_immutable_bt_model, "before_update", _reject_completed_backtest_mutation)
