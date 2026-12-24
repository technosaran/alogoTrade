"""Phase 5 bounded parameter optimization with train/val isolation and cancellation."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
import itertools
import uuid

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.backtesting.engine import (
    ENGINE_VERSION,
    EXECUTION_MODEL_VERSION,
    BacktestingEngine,
    BacktestRiskConfig,
    CorporateActionSpec,
)
from backend.core.config import Settings, get_settings
from backend.core.exceptions import ConflictError, DomainValidationError, ResourceNotFoundError
from backend.core.money import ZERO, format_decimal, round_money
from backend.monitoring.audit import AuditService
from backend.research.context_loader import (
    OBJECTIVE_METRICS,
    ResearchConcurrencyGuard,
    canonical_params_hash,
    extract_objective_score,
    load_simulation_context,
    serialize_json_value,
    serialize_metrics,
)
from backend.storage.models.phase5_research import OptimizationTrialModel, ResearchExperimentModel
from backend.strategies.base import StrategyParameterSpec
from backend.strategies.registry import StrategyRegistry


@dataclass(frozen=True)
class ParameterAxisSpec:
    """Bounded search axis definition for grid or seeded random search."""

    name: str
    values: tuple[int | Decimal | str, ...] = ()
    min_value: int | Decimal | None = None
    max_value: int | Decimal | None = None
    step: int | Decimal | None = None


def expand_axis_values(
    axis: ParameterAxisSpec,
    param_spec: StrategyParameterSpec,
    max_axis_points: int = 200,
) -> list[int | Decimal | str]:
    """Expand and bounds-check candidate values for a single parameter axis."""
    if axis.values:
        expanded = list(axis.values)
    else:
        if axis.min_value is None or axis.max_value is None or axis.step is None:
            raise DomainValidationError(
                f"Parameter axis '{axis.name}' requires values or (min_value, max_value, step)."
            )
        if param_spec.param_type == "int":
            lo = int(axis.min_value)
            hi = int(axis.max_value)
            st = int(axis.step)
            if st <= 0 or hi < lo:
                raise DomainValidationError(f"Invalid integer range on axis '{axis.name}'.")
            count = ((hi - lo) // st) + 1
            if count > max_axis_points:
                raise DomainValidationError(
                    f"Axis '{axis.name}' produces {count} values, exceeding cap {max_axis_points}."
                )
            expanded = [lo + i * st for i in range(count)]
        elif param_spec.param_type == "decimal":
            lo_d = Decimal(str(axis.min_value))
            hi_d = Decimal(str(axis.max_value))
            st_d = Decimal(str(axis.step))
            if st_d <= ZERO or hi_d < lo_d:
                raise DomainValidationError(f"Invalid decimal range on axis '{axis.name}'.")
            expanded = []
            cur = lo_d
            while cur <= hi_d:
                expanded.append(cur)
                if len(expanded) > max_axis_points:
                    raise DomainValidationError(
                        f"Axis '{axis.name}' exceeds single-axis cap {max_axis_points}."
                    )
                cur = cur + st_d
        else:
            raise DomainValidationError(
                f"Choice parameter '{axis.name}' requires explicit 'values'."
            )

    if not expanded:
        raise DomainValidationError(f"Parameter axis '{axis.name}' resolved to zero candidates.")
    if len(expanded) > max_axis_points:
        raise DomainValidationError(
            f"Axis '{axis.name}' contains {len(expanded)} values, exceeding {max_axis_points}."
        )
    return expanded


def generate_candidate_trials(
    *,
    strategy_id: str,
    axes: Sequence[ParameterAxisSpec],
    fixed_params: dict[str, object] | None,
    search_method: str,
    max_trials: int,
    system_trials_cap: int,
    random_seed: int,
) -> tuple[list[dict[str, object]], int, int]:
    """Validate search space, reject parameter explosion, and prune invalid parameter combos."""
    clean_method = search_method.strip().upper()
    if clean_method not in {"GRID", "RANDOM"}:
        raise DomainValidationError("search_method must be 'GRID' or 'RANDOM'.")
    if max_trials < 1 or max_trials > system_trials_cap:
        raise DomainValidationError(
            f"max_trials ({max_trials}) must be in [1, {system_trials_cap}]."
        )
    if not axes:
        raise DomainValidationError("At least one parameter axis is required for optimization.")

    strategy_meta = StrategyRegistry.get_metadata(strategy_id)
    spec_by_name = {p.name: p for p in strategy_meta.parameters}
    seen_axis_names: set[str] = set()
    axis_lists: list[tuple[str, list[int | Decimal | str]]] = []
    cartesian_total = 1

    for ax in axes:
        if ax.name in seen_axis_names:
            raise DomainValidationError(f"Duplicate optimization axis '{ax.name}'.")
        if ax.name not in spec_by_name:
            raise DomainValidationError(
                f"Unknown parameter '{ax.name}' for strategy '{strategy_id}'."
            )
        seen_axis_names.add(ax.name)
        vals = expand_axis_values(ax, spec_by_name[ax.name], max_axis_points=system_trials_cap)
        cartesian_total *= len(vals)
        if clean_method == "GRID" and cartesian_total > max_trials:
            raise DomainValidationError(
                f"Grid search space size (>={cartesian_total}) exceeds max_trials ({max_trials}). "
                "Narrow ranges or switch to RANDOM search."
            )
        if cartesian_total > 100_000:
            raise DomainValidationError(
                f"Parameter space size ({cartesian_total}) exceeds hard guard (100000)."
            )
        axis_lists.append((ax.name, vals))

    base = dict(fixed_params) if fixed_params else {}
    valid_candidates: list[dict[str, object]] = []
    pruned_count = 0
    seen_hashes: set[str] = set()

    if clean_method == "GRID":
        combos = itertools.product(*(vals for _, vals in axis_lists))
        for combo in combos:
            candidate = dict(base)
            for (name, _), val in zip(axis_lists, combo, strict=True):
                candidate[name] = val
            try:
                strat = StrategyRegistry.create(strategy_id, params=candidate)
                chash = canonical_params_hash(strat.params)
                if chash not in seen_hashes:
                    seen_hashes.add(chash)
                    valid_candidates.append(dict(strat.params))
            except DomainValidationError:
                pruned_count += 1
    else:
        rng = np.random.default_rng(random_seed)
        # For reasonable Cartesian sizes (< 20000), sample indices without replacement.
        if cartesian_total <= 20_000:
            all_combos = list(itertools.product(*(vals for _, vals in axis_lists)))
            perm = rng.permutation(len(all_combos))
            for idx in perm:
                combo = all_combos[int(idx)]
                candidate = dict(base)
                for (name, _), val in zip(axis_lists, combo, strict=True):
                    candidate[name] = val
                try:
                    strat = StrategyRegistry.create(strategy_id, params=candidate)
                    chash = canonical_params_hash(strat.params)
                    if chash not in seen_hashes:
                        seen_hashes.add(chash)
                        valid_candidates.append(dict(strat.params))
                        if len(valid_candidates) >= max_trials:
                            break
                except DomainValidationError:
                    pruned_count += 1
        else:
            attempts = 0
            max_attempts = max_trials * 10
            while len(valid_candidates) < max_trials and attempts < max_attempts:
                attempts += 1
                candidate = dict(base)
                for name, vals in axis_lists:
                    pick = int(rng.integers(0, len(vals)))
                    candidate[name] = vals[pick]
                try:
                    strat = StrategyRegistry.create(strategy_id, params=candidate)
                    chash = canonical_params_hash(strat.params)
                    if chash not in seen_hashes:
                        seen_hashes.add(chash)
                        valid_candidates.append(dict(strat.params))
                except DomainValidationError:
                    pruned_count += 1

    if not valid_candidates:
        raise DomainValidationError(
            "Zero valid strategy parameter combinations remained after cross-parameter constraints."
        )
    return valid_candidates, cartesian_total, pruned_count


class StrategyOptimizationService:
    """Executes bounded grid/random optimization strictly on train+validation splits."""

    def __init__(
        self,
        *,
        backtesting_engine: BacktestingEngine | None = None,
        audit_service: AuditService | None = None,
        settings: Settings | None = None,
    ) -> None:
        self._engine = backtesting_engine or BacktestingEngine()
        self._audit = audit_service or AuditService()
        self._settings = settings or get_settings()

    def run_optimization(
        self,
        session: Session,
        *,
        name: str,
        dataset_id: uuid.UUID,
        strategy_id: str,
        axes: Sequence[ParameterAxisSpec],
        fixed_params: dict[str, object] | None = None,
        search_method: str = "GRID",
        selection_objective: str = "BALANCED_SCORE",
        max_trials: int = 50,
        random_seed: int = 42,
        train_ratio: Decimal = Decimal("0.50"),
        val_ratio: Decimal = Decimal("0.25"),
        oos_ratio: Decimal = Decimal("0.25"),
        purge_bars: int = 0,
        embargo_bars: int = 0,
        warmup_bars: int = 0,
        evaluate_final_oos: bool = True,
        initial_capital: Decimal = Decimal("100000.00"),
        slippage_bps: Decimal = Decimal("5"),
        volume_impact_bps: Decimal = ZERO,
        spread_bps: Decimal = ZERO,
        execution_delay_bars: int = 0,
        max_participation_rate: Decimal = Decimal("0.10"),
        risk_config: BacktestRiskConfig | None = None,
        gap_policy: str = "REJECT_INCOMPLETE",
        fee_schedule_code: str | None = None,
        corporate_actions: Sequence[CorporateActionSpec] = (),
        start_timestamp: datetime | None = None,
        end_timestamp: datetime | None = None,
        idempotency_key: str | None = None,
        request_id: str = "optimization",
    ) -> tuple[ResearchExperimentModel, list[OptimizationTrialModel]]:
        """Optimize strategy parameters strictly on train/val; optionally score OOS once."""
        if selection_objective.strip().upper() not in OBJECTIVE_METRICS:
            raise DomainValidationError(f"Unsupported selection_objective '{selection_objective}'.")
        if train_ratio <= ZERO or val_ratio <= ZERO or oos_ratio < ZERO:
            raise DomainValidationError(
                "train_ratio and val_ratio must be positive; oos_ratio must be non-negative."
            )
        if (train_ratio + val_ratio + oos_ratio) != Decimal("1"):
            raise DomainValidationError("train_ratio + val_ratio + oos_ratio must equal 1.00.")
        if purge_bars < 0 or embargo_bars < 0 or warmup_bars < 0:
            raise DomainValidationError("purge_bars, embargo_bars, and warmup_bars must be >= 0.")

        if idempotency_key:
            existing = session.execute(
                select(ResearchExperimentModel).where(
                    ResearchExperimentModel.idempotency_key == idempotency_key
                )
            ).scalar_one_or_none()
            if existing is not None:
                trials = list(
                    session.execute(
                        select(OptimizationTrialModel)
                        .where(OptimizationTrialModel.experiment_id == existing.id)
                        .order_by(OptimizationTrialModel.trial_index.asc())
                    )
                    .scalars()
                    .all()
                )
                return existing, trials

        ctx = load_simulation_context(
            session,
            dataset_id=dataset_id,
            start_timestamp=start_timestamp,
            end_timestamp=end_timestamp,
            gap_policy=gap_policy,
            fee_schedule_code=fee_schedule_code,
            corporate_actions=corporate_actions,
        )
        strategy_meta = StrategyRegistry.get_metadata(strategy_id)
        candidates, cartesian_total, pruned_count = generate_candidate_trials(
            strategy_id=strategy_id,
            axes=axes,
            fixed_params=fixed_params,
            search_method=search_method,
            max_trials=max_trials,
            system_trials_cap=self._settings.MAX_OPTIMIZATION_TRIALS_CAP,
            random_seed=random_seed,
        )
        StrategyRegistry.create(strategy_id, params=candidates[0]).validate_compatibility(
            ctx.spec, ctx.dataset.timeframe
        )

        total_bars = len(ctx.bars)
        reserved_gaps = (2 * purge_bars) + embargo_bars
        usable_bars = total_bars - reserved_gaps
        if usable_bars < 10:
            raise DomainValidationError(
                f"Insufficient bars ({total_bars}) after purge/embargo ({reserved_gaps})."
            )
        train_len = max(5, int(Decimal(usable_bars) * train_ratio))
        val_len = max(3, int(Decimal(usable_bars) * val_ratio))
        oos_len = max(0, usable_bars - train_len - val_len)
        if oos_ratio > ZERO and oos_len < 2:
            raise DomainValidationError(
                "Insufficient bars for OOS holdout split with requested ratios and purge/embargo."
            )

        train_start, train_end = 0, train_len - 1
        val_start = train_end + 1 + purge_bars
        val_end = val_start + val_len - 1
        oos_start = val_end + 1 + purge_bars + embargo_bars
        oos_end = total_bars - 1

        warnings: list[str] = []
        if oos_ratio == ZERO:
            warnings.append("oos_ratio is 0; no out-of-sample holdout verification was performed.")
        if ctx.fee_schedule.is_estimate:
            warnings.append(
                f"Fee schedule '{ctx.fee_schedule.schedule_id}' uses research estimates."
            )
        if pruned_count > 0:
            warnings.append(
                f"{pruned_count} invalid parameter combinations failed constraints and were pruned."
            )

        now_utc = datetime.now(UTC)
        clean_obj = selection_objective.strip().upper()
        experiment = ResearchExperimentModel(
            experiment_type="OPTIMIZATION",
            name=name.strip(),
            status="RUNNING",
            strategy_id=strategy_meta.strategy_id,
            strategy_version=strategy_meta.version,
            dataset_id=ctx.dataset.id,
            dataset_version=ctx.dataset.version,
            dataset_checksum_sha256=ctx.dataset.checksum_sha256,
            timeframe=ctx.dataset.timeframe,
            random_seed=random_seed,
            config_json={
                "search_method": search_method.strip().upper(),
                "selection_objective": clean_obj,
                "max_trials": max_trials,
                "cartesian_space_size": cartesian_total,
                "pruned_invalid_count": pruned_count,
                "evaluated_trials_planned": len(candidates),
                "train_bars": train_len,
                "val_bars": val_len,
                "oos_bars": oos_len,
                "purge_bars": purge_bars,
                "embargo_bars": embargo_bars,
                "warmup_bars": warmup_bars,
            },
            assumptions_json={
                "engine_version": ENGINE_VERSION,
                "execution_model_version": EXECUTION_MODEL_VERSION,
                "slippage_bps": format_decimal(slippage_bps),
                "volume_impact_bps": format_decimal(volume_impact_bps),
                "spread_bps": format_decimal(spread_bps),
                "execution_delay_bars": execution_delay_bars,
                "max_participation_rate": format_decimal(max_participation_rate),
                "fee_schedule_id": ctx.fee_schedule.schedule_id,
                "gap_policy": ctx.gap_policy,
                "oos_isolation_policy": (
                    "All trials are trained and ranked strictly on train+validation splits; "
                    "OOS holdout is evaluated once solely for the single winning configuration."
                ),
            },
            warnings_json=warnings,
            progress_completed=0,
            progress_total=len(candidates),
            idempotency_key=idempotency_key,
            started_at=now_utc,
            created_at=now_utc,
        )
        session.add(experiment)
        session.flush()

        trial_models: list[OptimizationTrialModel] = []
        best_trial: OptimizationTrialModel | None = None
        best_val_score: Decimal | None = None
        best_train_score: Decimal | None = None
        cancelled = False

        with ResearchConcurrencyGuard(self._settings.MAX_CONCURRENT_RESEARCH_JOBS):
            try:
                train_slice = ctx.bars[train_start : train_end + 1]
                val_ctx_start = max(0, val_start - warmup_bars)
                val_slice = ctx.bars[val_ctx_start : val_end + 1]

                for idx, cand in enumerate(candidates):
                    session.refresh(experiment)
                    if experiment.cancel_requested or experiment.status == "CANCEL_REQUESTED":
                        cancelled = True
                        break

                    chash = canonical_params_hash(cand)
                    try:
                        tr_sim = self._engine.simulate_in_memory(
                            spec=ctx.spec,
                            timeframe=ctx.dataset.timeframe,
                            bars=train_slice,
                            fee_schedule=ctx.fee_schedule,
                            session_minutes=ctx.session_minutes,
                            strategy_id=strategy_id,
                            strategy_params=cand,
                            initial_capital=initial_capital,
                            slippage_bps=slippage_bps,
                            volume_impact_bps=volume_impact_bps,
                            spread_bps=spread_bps,
                            execution_delay_bars=execution_delay_bars,
                            max_participation_rate=max_participation_rate,
                            risk_config=risk_config,
                            gap_policy=ctx.gap_policy,
                            corporate_actions=ctx.corporate_actions,
                            dataset_checksum_sha256=ctx.dataset.checksum_sha256,
                            dataset_status=ctx.dataset.status,
                            eval_start_bar_index=0,
                        )
                        val_sim = self._engine.simulate_in_memory(
                            spec=ctx.spec,
                            timeframe=ctx.dataset.timeframe,
                            bars=val_slice,
                            fee_schedule=ctx.fee_schedule,
                            session_minutes=ctx.session_minutes,
                            strategy_id=strategy_id,
                            strategy_params=cand,
                            initial_capital=initial_capital,
                            slippage_bps=slippage_bps,
                            volume_impact_bps=volume_impact_bps,
                            spread_bps=spread_bps,
                            execution_delay_bars=execution_delay_bars,
                            max_participation_rate=max_participation_rate,
                            risk_config=risk_config,
                            gap_policy=ctx.gap_policy,
                            corporate_actions=ctx.corporate_actions,
                            dataset_checksum_sha256=ctx.dataset.checksum_sha256,
                            dataset_status=ctx.dataset.status,
                            eval_start_bar_index=val_start - val_ctx_start,
                        )
                        tr_score = extract_objective_score(tr_sim.metrics, clean_obj)
                        v_score = extract_objective_score(val_sim.metrics, clean_obj)
                        eff_val = (
                            v_score
                            if v_score is not None
                            else extract_objective_score(val_sim.metrics, "NET_RETURN_PCT")
                        )
                        eff_tr = (
                            tr_score
                            if tr_score is not None
                            else extract_objective_score(tr_sim.metrics, "NET_RETURN_PCT")
                        )

                        trial = OptimizationTrialModel(
                            experiment_id=experiment.id,
                            trial_index=idx,
                            params_json=dict(serialize_json_value(cand)),
                            params_hash=chash,
                            status="COMPLETED",
                            train_score=round_money(eff_tr) if eff_tr is not None else None,
                            val_score=round_money(eff_val) if eff_val is not None else None,
                            train_metrics_json=serialize_metrics(tr_sim.metrics),
                            val_metrics_json=serialize_metrics(val_sim.metrics),
                            is_selected=False,
                            created_at=datetime.now(UTC),
                        )
                        if eff_val is not None and (
                            best_val_score is None
                            or eff_val > best_val_score
                            or (
                                eff_val == best_val_score
                                and eff_tr is not None
                                and (best_train_score is None or eff_tr > best_train_score)
                            )
                        ):
                            best_val_score = eff_val
                            best_train_score = eff_tr
                            best_trial = trial
                    except Exception as trial_exc:
                        trial = OptimizationTrialModel(
                            experiment_id=experiment.id,
                            trial_index=idx,
                            params_json=dict(serialize_json_value(cand)),
                            params_hash=chash,
                            status="FAILED",
                            failure_reason=str(trial_exc)[:250],
                            is_selected=False,
                            created_at=datetime.now(UTC),
                        )
                    session.add(trial)
                    trial_models.append(trial)
                    experiment.progress_completed = idx + 1
                    session.flush()

                if best_trial is not None:
                    best_trial.is_selected = True
                    session.flush()

                final_oos_eval: dict[str, object] | None = None
                if (
                    not cancelled
                    and evaluate_final_oos
                    and best_trial is not None
                    and oos_len >= 2
                    and oos_end >= oos_start
                ):
                    oos_ctx_start = max(0, oos_start - warmup_bars)
                    oos_slice = ctx.bars[oos_ctx_start : oos_end + 1]
                    selected_params = dict(best_trial.params_json)
                    oos_sim = self._engine.simulate_in_memory(
                        spec=ctx.spec,
                        timeframe=ctx.dataset.timeframe,
                        bars=oos_slice,
                        fee_schedule=ctx.fee_schedule,
                        session_minutes=ctx.session_minutes,
                        strategy_id=strategy_id,
                        strategy_params=selected_params,
                        initial_capital=initial_capital,
                        slippage_bps=slippage_bps,
                        volume_impact_bps=volume_impact_bps,
                        spread_bps=spread_bps,
                        execution_delay_bars=execution_delay_bars,
                        max_participation_rate=max_participation_rate,
                        risk_config=risk_config,
                        gap_policy=ctx.gap_policy,
                        corporate_actions=ctx.corporate_actions,
                        dataset_checksum_sha256=ctx.dataset.checksum_sha256,
                        dataset_status=ctx.dataset.status,
                        eval_start_bar_index=oos_start - oos_ctx_start,
                    )
                    final_oos_eval = {
                        "oos_start": ctx.bars[oos_start].timestamp.isoformat(),
                        "oos_end": ctx.bars[oos_end].timestamp.isoformat(),
                        "bars_count": oos_end - oos_start + 1,
                        "trades_count": len(oos_sim.trades),
                        "final_equity": format_decimal(oos_sim.final_equity),
                        "metrics": serialize_metrics(oos_sim.metrics),
                        "selection_used_oos": False,
                    }

                experiment.status = "CANCELLED" if cancelled else "COMPLETED"
                experiment.completed_at = datetime.now(UTC)
                experiment.summary_json = {
                    "trials_evaluated": len(trial_models),
                    "completed_trials": sum(1 for t in trial_models if t.status == "COMPLETED"),
                    "failed_trials": sum(1 for t in trial_models if t.status == "FAILED"),
                    "cancelled": cancelled,
                    "selected_trial_index": best_trial.trial_index if best_trial else None,
                    "selected_params": best_trial.params_json if best_trial else None,
                    "best_train_score": format_decimal(best_trial.train_score)
                    if best_trial and best_trial.train_score is not None
                    else "Unavailable",
                    "best_val_score": format_decimal(best_trial.val_score)
                    if best_trial and best_trial.val_score is not None
                    else "Unavailable",
                    "final_oos_evaluation": final_oos_eval,
                    "selection_used_oos": False,
                }
                session.flush()
            except Exception as exc:
                experiment.status = "FAILED"
                experiment.completed_at = datetime.now(UTC)
                experiment.error_message = str(exc)[:500]
                session.flush()
                raise

        self._audit.record(
            session,
            request_id=request_id,
            event_type="RESEARCH_OPTIMIZATION_FINISHED",
            entity_type="research_experiment",
            entity_id=str(experiment.id),
            actor="optimization_service",
            payload={
                "status": experiment.status,
                "trials_evaluated": len(trial_models),
                "selection_used_oos": False,
            },
            occurred_at=datetime.now(UTC),
        )
        return experiment, trial_models

    def request_cancellation(
        self,
        session: Session,
        experiment_id: uuid.UUID,
        *,
        request_id: str = "cancel-experiment",
    ) -> ResearchExperimentModel:
        """Mark an active optimization/research experiment for cooperative cancellation."""
        exp = session.get(ResearchExperimentModel, experiment_id)
        if exp is None:
            raise ResourceNotFoundError(f"Research experiment '{experiment_id}' not found.")
        if exp.status in {"COMPLETED", "FAILED", "CANCELLED"}:
            raise ConflictError(
                f"Research experiment '{experiment_id}' is already terminal ('{exp.status}')."
            )
        exp.cancel_requested = True
        exp.status = "CANCEL_REQUESTED"
        session.flush()
        self._audit.record(
            session,
            request_id=request_id,
            event_type="RESEARCH_EXPERIMENT_CANCEL_REQUESTED",
            entity_type="research_experiment",
            entity_id=str(exp.id),
            actor="research_service",
            payload={"previous_status": exp.status},
            occurred_at=datetime.now(UTC),
        )
        return exp

    def recover_interrupted_experiments(
        self,
        session: Session,
        *,
        request_id: str = "recover-experiments",
    ) -> list[ResearchExperimentModel]:
        """Safely transition interrupted RUNNING / CANCEL_REQUESTED runs after restart."""
        interrupted = list(
            session.execute(
                select(ResearchExperimentModel).where(
                    ResearchExperimentModel.status.in_(("RUNNING", "CANCEL_REQUESTED"))
                )
            )
            .scalars()
            .all()
        )
        now_utc = datetime.now(UTC)
        for exp in interrupted:
            new_status = "CANCELLED" if exp.cancel_requested else "FAILED"
            exp.status = new_status
            exp.completed_at = now_utc
            exp.error_message = (
                "Recovered after interruption/cancellation; experiment terminated cleanly."
            )
            warnings = list(exp.warnings_json or [])
            warnings.append("Recovered after unexpected interruption during execution.")
            exp.warnings_json = warnings
            self._audit.record(
                session,
                request_id=request_id,
                event_type="RESEARCH_EXPERIMENT_RECOVERED",
                entity_type="research_experiment",
                entity_id=str(exp.id),
                actor="research_recovery",
                payload={"recovered_to": new_status},
                occurred_at=now_utc,
            )
        session.flush()
        return interrupted
