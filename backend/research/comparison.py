"""Phase 5 multi-criteria strategy comparison and balanced ranking engine."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
import uuid

from sqlalchemy.orm import Session

from backend.core.exceptions import DomainValidationError, ResourceNotFoundError
from backend.core.money import ZERO, format_decimal, round_money
from backend.monitoring.audit import AuditService
from backend.storage.models.phase5_research import (
    ResearchExperimentModel,
    StrategyComparisonRunModel,
)
from backend.storage.models.research import BacktestRunModel

# Higher-is-better vs Lower-is-better criteria
CRITERION_DIRECTIONS: dict[str, int] = {
    "cagr_pct": 1,
    "sharpe_ratio": 1,
    "sortino_ratio": 1,
    "max_drawdown_pct": -1,
    "calmar_ratio": 1,
    "win_rate_pct": 1,
    "profit_factor": 1,
    "expectancy": 1,
    "average_trade_return_pct": 1,
    "exposure_pct": -1,
    "turnover_pct": -1,
    "total_transaction_costs": -1,
    "oos_return_pct": 1,
    "robustness_stability": 1,
}

DEFAULT_BALANCED_WEIGHTS: dict[str, Decimal] = {
    "cagr_pct": Decimal("0.15"),
    "sharpe_ratio": Decimal("0.20"),
    "sortino_ratio": Decimal("0.10"),
    "max_drawdown_pct": Decimal("0.20"),
    "calmar_ratio": Decimal("0.10"),
    "profit_factor": Decimal("0.10"),
    "expectancy": Decimal("0.10"),
    "total_transaction_costs": Decimal("0.05"),
}


class MultiCriteriaComparisonService:
    """Compares validated backtests under matched assumptions without single-metric ranking."""

    def __init__(self, *, audit_service: AuditService | None = None) -> None:
        self._audit = audit_service or AuditService()

    def compare_runs(
        self,
        session: Session,
        *,
        name: str,
        backtest_run_ids: Sequence[uuid.UUID],
        criteria_weights: dict[str, Decimal] | None = None,
        optional_oos_metrics: dict[str, dict[str, Decimal]] | None = None,
        require_matching_assumptions: bool = True,
        request_id: str = "multi-comparison",
    ) -> tuple[ResearchExperimentModel, StrategyComparisonRunModel]:
        """Score and rank matching backtest runs transparently across balanced criteria."""
        if len(backtest_run_ids) < 2:
            raise DomainValidationError("Provide at least 2 backtest_run_ids to compare.")
        if len(set(backtest_run_ids)) != len(backtest_run_ids):
            raise DomainValidationError("Duplicate backtest_run_ids provided for comparison.")

        weights = dict(criteria_weights) if criteria_weights else dict(DEFAULT_BALANCED_WEIGHTS)
        positive_criteria = [k for k, v in weights.items() if v > ZERO]
        if len(positive_criteria) < 2:
            raise DomainValidationError(
                "Single-metric ranking is rejected; supply >= 2 criteria with positive weights."
            )
        for key, val in weights.items():
            if key not in CRITERION_DIRECTIONS:
                raise DomainValidationError(f"Unknown comparison criterion '{key}'.")
            if val < ZERO:
                raise DomainValidationError(f"Weight for '{key}' cannot be negative.")
        total_weight = sum(weights.values(), ZERO)
        if total_weight <= ZERO:
            raise DomainValidationError("Sum of criteria weights must be strictly positive.")
        norm_weights = {k: (v / total_weight) for k, v in weights.items() if v > ZERO}

        runs: list[BacktestRunModel] = []
        for rid in backtest_run_ids:
            run = session.get(BacktestRunModel, rid)
            if run is None:
                raise ResourceNotFoundError(f"Backtest run '{rid}' not found.")
            runs.append(run)

        ref = runs[0]
        mismatches: list[str] = []
        for other in runs[1:]:
            if other.dataset_checksum_sha256 != ref.dataset_checksum_sha256:
                mismatches.append("dataset_checksum_sha256")
            if other.timeframe != ref.timeframe:
                mismatches.append("timeframe")
            if other.initial_capital != ref.initial_capital:
                mismatches.append("initial_capital")
            if other.gap_policy != ref.gap_policy:
                mismatches.append("gap_policy")
            if other.execution_model != ref.execution_model:
                mismatches.append("execution_model")
            if other.slippage_bps != ref.slippage_bps:
                mismatches.append("slippage_bps")
            if (
                other.start_timestamp != ref.start_timestamp
                or other.end_timestamp != ref.end_timestamp
            ):
                mismatches.append("date_range")

        if mismatches and require_matching_assumptions:
            raise DomainValidationError(
                "Cannot compare strategies with mismatched backtest assumptions: "
                + ", ".join(sorted(set(mismatches)))
            )

        warnings: list[str] = []
        if mismatches:
            warnings.append(
                "Assumption mismatches overridden explicitly: " + ", ".join(sorted(set(mismatches)))
            )

        @dataclass(frozen=True)
        class _RunRow:
            backtest_run_id: str
            strategy_id: str
            strategy_version: str
            crit_vals: dict[str, Decimal | None]

        # Build explicit scorecard preserving Unavailable fields honestly
        raw_rows: list[_RunRow] = []
        metric_pools: dict[str, list[Decimal]] = {k: [] for k in CRITERION_DIRECTIONS}
        for run in runs:
            m = run.metrics or {}
            extra = (optional_oos_metrics or {}).get(str(run.id), {})
            crit_vals: dict[str, Decimal | None] = {}
            for crit in CRITERION_DIRECTIONS:
                raw_v = extra.get(crit) if crit in extra else m.get(crit)
                if raw_v is None or str(raw_v).strip() == "Unavailable":
                    crit_vals[crit] = None
                else:
                    dec_v = Decimal(str(raw_v))
                    crit_vals[crit] = dec_v
                    metric_pools[crit].append(dec_v)
            raw_rows.append(
                _RunRow(
                    backtest_run_id=str(run.id),
                    strategy_id=run.strategy_id,
                    strategy_version=run.strategy_version,
                    crit_vals=crit_vals,
                )
            )

        scorecard: list[dict[str, object]] = []
        ranking: list[dict[str, object]] = []
        for row in raw_rows:
            weighted_sum = ZERO
            covered_weight = ZERO
            formatted_metrics: dict[str, str] = {}
            for crit in CRITERION_DIRECTIONS:
                cval = row.crit_vals[crit]
                formatted_metrics[crit] = (
                    format_decimal(round_money(cval)) if cval is not None else "Unavailable"
                )

            for crit, w in norm_weights.items():
                wval = row.crit_vals[crit]
                pool = metric_pools[crit]
                if wval is None or len(pool) < 2:
                    if wval is not None and len(pool) == 1:
                        covered_weight += w
                        weighted_sum += w * Decimal("0.5")
                    continue
                lo, hi = min(pool), max(pool)
                if hi == lo:
                    norm_score = Decimal("0.5")
                elif CRITERION_DIRECTIONS[crit] > 0:
                    norm_score = (wval - lo) / (hi - lo)
                else:
                    norm_score = (hi - wval) / (hi - lo)
                weighted_sum += w * norm_score
                covered_weight += w

            composite = (
                round_money((weighted_sum / covered_weight) * Decimal("100"))
                if covered_weight > ZERO
                else None
            )
            entry: dict[str, object] = {
                "backtest_run_id": row.backtest_run_id,
                "strategy_id": row.strategy_id,
                "strategy_version": row.strategy_version,
                "composite_score": format_decimal(composite)
                if composite is not None
                else "Unavailable",
                "weight_coverage_pct": format_decimal(round_money(covered_weight * Decimal("100"))),
                "metrics": formatted_metrics,
            }
            scorecard.append(entry)
            ranking.append(
                {
                    "backtest_run_id": row.backtest_run_id,
                    "strategy_id": row.strategy_id,
                    "composite_score": entry["composite_score"],
                    "_sort_key": composite if composite is not None else Decimal("-1"),
                }
            )

        ranking.sort(key=lambda r: Decimal(str(r["_sort_key"])), reverse=True)
        for pos, r in enumerate(ranking, start=1):
            r.pop("_sort_key", None)
            r["rank"] = pos

        weights_str = {k: format_decimal(round_money(v)) for k, v in norm_weights.items()}
        now_utc = datetime.now(UTC)
        exp = ResearchExperimentModel(
            experiment_type="MULTI_COMPARISON",
            name=name.strip(),
            status="COMPLETED",
            dataset_id=ref.dataset_id,
            dataset_version=ref.dataset_version,
            dataset_checksum_sha256=ref.dataset_checksum_sha256,
            timeframe=ref.timeframe,
            config_json={
                "backtest_run_ids": [str(rid) for rid in backtest_run_ids],
                "criteria_weights": weights_str,
                "require_matching_assumptions": require_matching_assumptions,
            },
            assumptions_json={
                "assumptions_matched": len(mismatches) == 0,
                "ranking_disclaimer": (
                    "Balanced multi-criteria ranking normalizes scores across compared runs; "
                    "top rank on historical data does not guarantee future OOS superiority."
                ),
            },
            summary_json={"ranking": ranking, "scorecard": scorecard},
            warnings_json=warnings,
            progress_completed=len(runs),
            progress_total=len(runs),
            started_at=now_utc,
            completed_at=now_utc,
            created_at=now_utc,
        )
        session.add(exp)
        session.flush()

        comp = StrategyComparisonRunModel(
            experiment_id=exp.id,
            backtest_run_ids_json=[str(rid) for rid in backtest_run_ids],
            weights_json=weights_str,
            scorecard_json=scorecard,
            ranking_json=ranking,
            assumptions_matched=len(mismatches) == 0,
            warnings_json=warnings,
            created_at=now_utc,
        )
        session.add(comp)
        session.flush()
        self._audit.record(
            session,
            request_id=request_id,
            event_type="RESEARCH_MULTI_COMPARISON_COMPLETED",
            entity_type="research_experiment",
            entity_id=str(exp.id),
            actor="comparison_service",
            payload={"compared_runs": len(runs), "assumptions_matched": len(mismatches) == 0},
            occurred_at=now_utc,
        )
        return exp, comp
