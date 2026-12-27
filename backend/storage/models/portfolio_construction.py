"""Phase 10 portfolio construction, optimization, risk budgeting, and rebalancing simulation."""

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


class PortfolioConstructionConfigModel(Base):
    """Versioned portfolio construction & rebalancing constraint configuration."""

    __tablename__ = "portfolio_construction_configs"
    __table_args__ = (
        UniqueConstraint("account_id", "name", name="uq_pcc_account_name"),
        CheckConstraint("version >= 1", name="pcc_version_positive"),
        CheckConstraint(
            "cash_reserve_pct >= 0 AND cash_reserve_pct < 1",
            name="pcc_cash_reserve_range",
        ),
        CheckConstraint(
            "max_position_pct > 0 AND max_position_pct <= 1",
            name="pcc_max_position_range",
        ),
        CheckConstraint(
            "max_sector_pct > 0 AND max_sector_pct <= 1",
            name="pcc_max_sector_range",
        ),
        CheckConstraint(
            "rebalance_threshold_pct >= 0 AND rebalance_threshold_pct <= 1",
            name="pcc_rebal_threshold_range",
        ),
        CheckConstraint("min_trade_value >= 0", name="pcc_min_trade_non_negative"),
        CheckConstraint(
            "slippage_bps >= 0 AND slippage_bps <= 500",
            name="pcc_slippage_range",
        ),
        CheckConstraint("lookback_days >= 20", name="pcc_lookback_min"),
        CheckConstraint("min_observations >= 10", name="pcc_min_obs_min"),
        CheckConstraint(
            "estimation_ratio > 0.2 AND estimation_ratio < 0.95",
            name="pcc_est_ratio_range",
        ),
        CheckConstraint(
            "rebalance_frequency IN ('WEEKLY', 'MONTHLY', 'QUARTERLY', 'THRESHOLD', 'HYBRID')",
            name="pcc_rebal_freq_valid",
        ),
        CheckConstraint(
            "covariance_method IN ('SAMPLE', 'LEDOIT_WOLF_SHRINKAGE')",
            name="pcc_cov_method_valid",
        ),
        CheckConstraint(
            "expected_return_method IN "
            "('NONE', 'HISTORICAL_MEAN', 'USER_SUPPLIED', 'JAMES_STEIN_SHRINKAGE')",
            name="pcc_exp_ret_method_valid",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("portfolio_accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    version: Mapped[int] = mapped_column(Integer(), nullable=False, default=1)
    cash_reserve_pct: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0.05")
    )
    max_position_pct: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0.35")
    )
    max_sector_pct: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0.50")
    )
    rebalance_frequency: Mapped[str] = mapped_column(String(24), nullable=False, default="MONTHLY")
    rebalance_threshold_pct: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0.05")
    )
    min_trade_value: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("1000")
    )
    slippage_bps: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("5")
    )
    lookback_days: Mapped[int] = mapped_column(Integer(), nullable=False, default=60)
    min_observations: Mapped[int] = mapped_column(Integer(), nullable=False, default=20)
    estimation_ratio: Mapped[Decimal] = mapped_column(
        MONEY_NUMERIC, nullable=False, default=Decimal("0.70")
    )
    covariance_method: Mapped[str] = mapped_column(
        String(32), nullable=False, default="LEDOIT_WOLF_SHRINKAGE"
    )
    expected_return_method: Mapped[str] = mapped_column(String(32), nullable=False, default="NONE")
    config_json: Mapped[dict[str, object]] = mapped_column(
        JSON_VARIANT_TYPE, nullable=False, default=dict
    )
    updated_by: Mapped[str] = mapped_column(String(128), nullable=False, default="system_operator")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class PortfolioConstructionRunModel(Base):
    """Append-only reproducible portfolio construction, risk budget, & comparison run."""

    __tablename__ = "portfolio_construction_runs"
    __table_args__ = (
        CheckConstraint(
            "optimization_method IN ('EQUAL_WEIGHT', 'MINIMUM_VARIANCE', 'MEAN_VARIANCE', "
            "'RISK_PARITY', 'MAXIMUM_DIVERSIFICATION', 'USER_DEFINED')",
            name="pcr_opt_method_valid",
        ),
        CheckConstraint(
            "solver_status IN ('ANALYTICAL', 'CONVERGED', 'FAILED_TO_CONVERGE', 'INFEASIBLE')",
            name="pcr_solver_status_valid",
        ),
        CheckConstraint("cash_reserve_pct >= 0 AND cash_reserve_pct <= 1", name="pcr_cash_range"),
        Index("ix_pcr_account_created", "account_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("portfolio_accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    config_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("portfolio_construction_configs.id", ondelete="RESTRICT"),
        nullable=True,
    )
    run_name: Mapped[str] = mapped_column(String(128), nullable=False)
    optimization_method: Mapped[str] = mapped_column(String(32), nullable=False)
    expected_return_method: Mapped[str] = mapped_column(String(32), nullable=False)
    covariance_method: Mapped[str] = mapped_column(String(32), nullable=False)
    solver_status: Mapped[str] = mapped_column(String(24), nullable=False)
    as_of_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    base_currency: Mapped[str] = mapped_column(String(3), nullable=False)
    observations_count: Mapped[int] = mapped_column(Integer(), nullable=False, default=0)
    in_sample_observations: Mapped[int] = mapped_column(Integer(), nullable=False, default=0)
    out_of_sample_observations: Mapped[int] = mapped_column(Integer(), nullable=False, default=0)
    cash_reserve_pct: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    config_hash_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    result_json: Mapped[dict[str, object]] = mapped_column(JSON_VARIANT_TYPE, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class PortfolioRebalanceSimulationModel(Base):
    """Append-only research-only rebalancing preview and historical rebalancing backtest."""

    __tablename__ = "portfolio_rebalance_simulations"
    __table_args__ = (
        CheckConstraint(
            "simulation_kind IN ('PREVIEW', 'HISTORICAL_BACKTEST')",
            name="prs10_kind_valid",
        ),
        CheckConstraint("is_simulation IS TRUE", name="prs10_is_sim_true"),
        Index("ix_prs10_account_created", "account_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(),
        ForeignKey("portfolio_accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    construction_run_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("portfolio_construction_runs.id", ondelete="RESTRICT"),
        nullable=True,
    )
    simulation_name: Mapped[str] = mapped_column(String(128), nullable=False)
    simulation_kind: Mapped[str] = mapped_column(String(24), nullable=False)
    is_simulation: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=True)
    as_of_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    base_currency: Mapped[str] = mapped_column(String(3), nullable=False)
    rebalance_frequency: Mapped[str] = mapped_column(String(24), nullable=False)
    rebalance_threshold_pct: Mapped[Decimal] = mapped_column(MONEY_NUMERIC, nullable=False)
    estimated_turnover_pct: Mapped[Decimal | None] = mapped_column(MONEY_NUMERIC, nullable=True)
    estimated_total_fees: Mapped[Decimal | None] = mapped_column(MONEY_NUMERIC, nullable=True)
    estimated_slippage_cost: Mapped[Decimal | None] = mapped_column(MONEY_NUMERIC, nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    result_json: Mapped[dict[str, object]] = mapped_column(JSON_VARIANT_TYPE, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )
