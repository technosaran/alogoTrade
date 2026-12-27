"""Phase 9 portfolio risk limits, immutable breach log, snapshots, and stress scenarios."""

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
)
from sqlalchemy.orm import Mapped, mapped_column

from backend.storage.base import Base
from backend.storage.models.types import JSON_VARIANT_TYPE, MONEY_NUMERIC


class PortfolioRiskLimitModel(Base):
    """Per-account configurable portfolio risk limits with warning and breach thresholds."""

    __tablename__ = "portfolio_risk_limits"
    __table_args__ = (
        UniqueConstraint("account_id", name="uq_portfolio_risk_limits_account"),
        CheckConstraint("version >= 1", name="prl_version_positive"),
        CheckConstraint(
            "max_single_instrument_pct > 0 AND max_single_instrument_pct <= 1",
            name="prl_max_inst_pct_range",
        ),
        CheckConstraint(
            "warn_single_instrument_pct > 0 AND "
            "warn_single_instrument_pct <= max_single_instrument_pct",
            name="prl_warn_inst_pct_range",
        ),
        CheckConstraint(
            "max_sector_pct > 0 AND max_sector_pct <= 1",
            name="prl_max_sector_pct_range",
        ),
        CheckConstraint(
            "warn_sector_pct > 0 AND warn_sector_pct <= max_sector_pct",
            name="prl_warn_sector_pct_range",
        ),
        CheckConstraint(
            "max_portfolio_drawdown_pct > 0 AND max_portfolio_drawdown_pct <= 1",
            name="prl_max_dd_pct_range",
        ),
        CheckConstraint(
            "warn_portfolio_drawdown_pct > 0 AND "
            "warn_portfolio_drawdown_pct <= max_portfolio_drawdown_pct",
            name="prl_warn_dd_pct_range",
        ),
        CheckConstraint(
            "max_gross_exposure_pct > 0 AND max_gross_exposure_pct <= 1",
            name="prl_max_gross_exp_range",
        ),
        CheckConstraint(
            "warn_gross_exposure_pct > 0 AND warn_gross_exposure_pct <= max_gross_exposure_pct",
            name="prl_warn_gross_exp_range",
        ),
        CheckConstraint(
            "min_cash_reserve_pct >= 0 AND min_cash_reserve_pct <= 1",
            name="prl_min_cash_range",
        ),
        CheckConstraint(
            "warn_cash_reserve_pct >= min_cash_reserve_pct AND warn_cash_reserve_pct <= 1",
            name="prl_warn_cash_range",
        ),
        CheckConstraint(
            "max_correlated_exposure_pct > 0 AND max_correlated_exposure_pct <= 1",
            name="prl_max_corr_exp_range",
        ),
        CheckConstraint(
            "warn_correlated_exposure_pct > 0 AND "
            "warn_correlated_exposure_pct <= max_correlated_exposure_pct",
            name="prl_warn_corr_exp_range",
        ),
        CheckConstraint(
            "max_portfolio_volatility_pct > 0 AND max_portfolio_volatility_pct <= 5",
            name="prl_max_vol_range",
        ),
        CheckConstraint(
            "warn_portfolio_volatility_pct > 0 AND "
            "warn_portfolio_volatility_pct <= max_portfolio_volatility_pct",
            name="prl_warn_vol_range",
        ),
        CheckConstraint(
            "correlation_threshold > 0 AND correlation_threshold < 1",
            name="prl_corr_thresh_range",
        ),
        CheckConstraint("lookback_days >= 20", name="prl_lookback_min"),
        CheckConstraint(
            "confidence_level > 0.5 AND confidence_level < 1",
            name="prl_confidence_range",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("portfolio_accounts.id", ondelete="CASCADE"),
        nullable=False,
    )
    version: Mapped[int] = mapped_column(Integer(), nullable=False, default=1)
    max_single_instrument_pct: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0.25")
    )
    warn_single_instrument_pct: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0.20")
    )
    max_sector_pct: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0.40")
    )
    warn_sector_pct: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0.32")
    )
    max_portfolio_drawdown_pct: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0.20")
    )
    warn_portfolio_drawdown_pct: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0.15")
    )
    max_gross_exposure_pct: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("1.00")
    )
    warn_gross_exposure_pct: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0.90")
    )
    min_cash_reserve_pct: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0.05")
    )
    warn_cash_reserve_pct: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0.10")
    )
    max_correlated_exposure_pct: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0.50")
    )
    warn_correlated_exposure_pct: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0.40")
    )
    max_portfolio_volatility_pct: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0.35")
    )
    warn_portfolio_volatility_pct: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0.28")
    )
    correlation_threshold: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0.70")
    )
    lookback_days: Mapped[int] = mapped_column(Integer(), nullable=False, default=60)
    confidence_level: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0.95")
    )
    fail_closed_on_missing_data: Mapped[bool] = mapped_column(
        Boolean(), nullable=False, default=True
    )
    updated_by: Mapped[str] = mapped_column(String(128), nullable=False, default="system_default")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class PortfolioRiskBreachModel(Base):
    """Append-only historical record of portfolio risk limit warnings, breaches, and blocks."""

    __tablename__ = "portfolio_risk_breaches"
    __table_args__ = (
        CheckConstraint(
            "status IN ('WARNING', 'BREACH', 'UNAVAILABLE')",
            name="prb_status_valid",
        ),
        Index(
            "ix_prb_account_recorded",
            "account_id",
            "recorded_at",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("portfolio_accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    limit_version: Mapped[int] = mapped_column(Integer(), nullable=False, default=1)
    limit_name: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    measured_value: Mapped[Decimal | None] = mapped_column(MONEY_NUMERIC, nullable=True)
    warning_threshold: Mapped[Decimal | None] = mapped_column(MONEY_NUMERIC, nullable=True)
    breach_threshold: Mapped[Decimal | None] = mapped_column(MONEY_NUMERIC, nullable=True)
    reason: Mapped[str] = mapped_column(String(500), nullable=False)
    details_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    as_of_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)


class PortfolioRiskSnapshotModel(Base):
    """Append-only historical portfolio intelligence & risk telemetry snapshot."""

    __tablename__ = "portfolio_risk_snapshots"
    __table_args__ = (
        CheckConstraint(
            "overall_risk_status IN ('OK', 'WARNING', 'BREACH', 'UNAVAILABLE')",
            name="prs_status_valid",
        ),
        Index("ix_prs_account_as_of", "account_id", "as_of_utc"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("portfolio_accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    as_of_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    base_currency: Mapped[str] = mapped_column(String(3), nullable=False)
    equity_value: Mapped[Decimal | None] = mapped_column(MONEY_NUMERIC, nullable=True)
    cash_balance: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    reserved_cash: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    invested_capital: Mapped[Decimal | None] = mapped_column(MONEY_NUMERIC, nullable=True)
    overall_risk_status: Mapped[str] = mapped_column(String(16), nullable=False)
    snapshot_hash_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_json: Mapped[dict[str, object]] = mapped_column(JSON_VARIANT_TYPE, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class StressScenarioRunModel(Base):
    """Append-only historical or hypothetical stress-scenario execution record."""

    __tablename__ = "stress_scenario_runs"
    __table_args__ = (
        CheckConstraint(
            "scenario_kind IN ('HISTORICAL', 'HYPOTHETICAL')",
            name="ssr_kind_valid",
        ),
        Index("ix_ssr_account_created", "account_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("portfolio_accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    scenario_name: Mapped[str] = mapped_column(String(128), nullable=False)
    scenario_kind: Mapped[str] = mapped_column(String(24), nullable=False)
    is_simulation: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=True)
    as_of_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    base_currency: Mapped[str] = mapped_column(String(3), nullable=False)
    portfolio_equity_before: Mapped[Decimal | None] = mapped_column(MONEY_NUMERIC, nullable=True)
    estimated_pnl_impact: Mapped[Decimal | None] = mapped_column(MONEY_NUMERIC, nullable=True)
    estimated_equity_impact_pct: Mapped[Decimal | None] = mapped_column(
        MONEY_NUMERIC, nullable=True
    )
    result_json: Mapped[dict[str, object]] = mapped_column(JSON_VARIANT_TYPE, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
