"""Phase 5 bounded parameter optimization with durable multi-session jobs and cancellation."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
import itertools
import uuid

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from backend.backtesting.engine import (
    ENGINE_VERSION,
    EXECUTION_MODEL_VERSION,
    BacktestingEngine,
    BacktestRiskConfig,
    CorporateActionSpec,
)
from backend.core.config import Settings, get_settings
from backend.core.exceptions import DomainValidationError, ResourceNotFoundError
from backend.core.money import ZERO, format_decimal, round_money
from backend.monitoring.audit import AuditService
from backend.research.context_loader import (
    OBJECTIVE_METRICS,
    ResearchConcurrencyGuard,
    candidate_rank_key,
    canonical_params_hash,
    extract_objective_score,
    load_simulation_context,
    serialize_json_value,
    serialize_metrics,
)
from backend.research.job_runner import (
    create_or_get_pending_experiment,
    is_experiment_cancelled,
    launch_background_worker,
    mark_experiment_failed,
    open_job_session,
    recover_abandoned_experiments,
    register_active_worker,
    request_experiment_cancellation,
    resolve_session_factory,
    transition_pending_to_running,
    unregister_active_worker,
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
    if random_seed < 0:
        raise DomainValidationError("random_seed must be non-negative (>= 0).")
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
    for fk, fv in base.items():
        if fk not in spec_by_name:
            raise DomainValidationError(
                f"Unknown fixed parameter '{fk}' for strategy '{strategy_id}'."
            )
        pspec = spec_by_name[fk]
        if pspec.param_type == "int":
            if isinstance(fv, bool) or not isinstance(fv, int):
                raise DomainValidationError(f"Fixed parameter '{fk}' must be an integer.")
        elif pspec.param_type == "decimal":
            try:
                dec_v = Decimal(str(fv))
                if not dec_v.is_finite():
                    raise DomainValidationError("non-finite")
            except Exception as exc:
                raise DomainValidationError(
                    f"Fixed parameter '{fk}' must be a finite decimal."
                ) from exc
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
    """Executes bounded grid/random optimization with durable multi-session job lifecycle."""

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
        adjustment_mode: str = "DATASET_DEFAULT",
        ca_eligibility_policy: str = "VERIFIED_ONLY",
        include_unverified_ca: bool = False,
        include_dividend_adjustments: bool = False,
        ca_cutoff_mode: str = "POINT_IN_TIME",
        ca_cutoff_date: date | None = None,
        rights_entitlement_policy: str | None = None,
        rights_entitlement_sale_price: Decimal | None = None,
        execution_mode: str = "SYNC",
        session_factory: sessionmaker[Session] | None = None,
        idempotency_key: str | None = None,
        request_id: str = "optimization",
    ) -> tuple[ResearchExperimentModel, list[OptimizationTrialModel]]:
        """Optimize parameters strictly on train/val with durable job state persistence."""
        clean_exec_mode = execution_mode.strip().upper()
        if clean_exec_mode not in {"SYNC", "ASYNC"}:
            raise DomainValidationError("execution_mode must be 'SYNC' or 'ASYNC'.")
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

        factory = resolve_session_factory(session, session_factory)

        ctx = load_simulation_context(
            session,
            dataset_id=dataset_id,
            start_timestamp=start_timestamp,
            end_timestamp=end_timestamp,
            gap_policy=gap_policy,
            fee_schedule_code=fee_schedule_code,
            corporate_actions=corporate_actions,
            adjustment_mode=adjustment_mode,
            ca_eligibility_policy=ca_eligibility_policy,
            include_unverified_ca=include_unverified_ca,
            include_dividend_adjustments=include_dividend_adjustments,
            ca_cutoff_mode=ca_cutoff_mode,
            ca_cutoff_date=ca_cutoff_date,
            rights_entitlement_policy=rights_entitlement_policy,
            rights_entitlement_sale_price=rights_entitlement_sale_price,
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
            ctx.spec, ctx.timeframe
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
        if train_len + val_len > usable_bars:
            raise DomainValidationError(
                f"Insufficient usable bars ({usable_bars}) for train ({train_len}) + "
                f"val ({val_len}) split with requested ratios."
            )
        oos_len = usable_bars - train_len - val_len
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

        clean_obj = selection_objective.strip().upper()
        exp_id, already_existed = create_or_get_pending_experiment(
            factory=factory,
            fallback_session=session,
            experiment_type="OPTIMIZATION",
            name=name,
            strategy_id=strategy_meta.strategy_id,
            strategy_version=strategy_meta.version,
            dataset_id=ctx.dataset_id,
            dataset_version=ctx.dataset_version,
            dataset_checksum_sha256=ctx.dataset_checksum_sha256,
            timeframe=ctx.timeframe,
            random_seed=random_seed,
            config_json={
                "execution_mode": clean_exec_mode,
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
                "initial_capital": format_decimal(round_money(initial_capital)),
                "slippage_bps": format_decimal(slippage_bps),
                "volume_impact_bps": format_decimal(volume_impact_bps),
                "spread_bps": format_decimal(spread_bps),
                "execution_delay_bars": execution_delay_bars,
                "max_participation_rate": format_decimal(max_participation_rate),
                "fee_schedule_id": ctx.fee_schedule.schedule_id,
                "gap_policy": ctx.gap_policy,
                "start_timestamp": ctx.bars[0].timestamp.isoformat() if ctx.bars else None,
                "end_timestamp": ctx.bars[-1].timestamp.isoformat() if ctx.bars else None,
                "ca_adjustment_provenance": ctx.ca_adjustment_provenance,
                "risk_config": serialize_json_value(
                    {
                        "max_position_pct": risk_config.max_position_pct,
                        "max_order_notional": risk_config.max_order_notional,
                        "max_daily_loss": risk_config.max_daily_loss,
                        "max_drawdown_pct": risk_config.max_drawdown_pct,
                    }
                    if risk_config is not None
                    else {}
                ),
                "oos_isolation_policy": (
                    "All trials are trained and ranked strictly on train+validation splits; "
                    "OOS holdout is evaluated once solely for the single winning configuration."
                ),
            },
            warnings_json=warnings,
            progress_total=len(candidates),
            max_concurrent_jobs=self._settings.MAX_CONCURRENT_RESEARCH_JOBS,
            idempotency_key=idempotency_key,
            request_id=request_id,
            audit_service=self._audit,
        )

        if already_existed:
            with open_job_session(factory, session) as read_sess:
                exp = read_sess.get(ResearchExperimentModel, exp_id)
                if exp is None:
                    raise ResourceNotFoundError(f"Research experiment '{exp_id}' not found.")
                existing_trials = list(
                    read_sess.execute(
                        select(OptimizationTrialModel)
                        .where(OptimizationTrialModel.experiment_id == exp_id)
                        .order_by(OptimizationTrialModel.trial_index.asc())
                    )
                    .scalars()
                    .all()
                )
                if factory is not None:
                    read_sess.expunge(exp)
                    for t in existing_trials:
                        read_sess.expunge(t)
                return exp, existing_trials

        def _execute_worker() -> None:
            best_trial_index: int | None = None
            best_trial_params: dict[str, object] | None = None
            best_train_score: Decimal | None = None
            best_val_score: Decimal | None = None
            best_rank_key: tuple[int, Decimal, int, Decimal, Decimal, Decimal] | None = None
            completed_cnt = 0
            failed_cnt = 0
            evaluated_cnt = 0
            cancelled = False

            try:
                with ResearchConcurrencyGuard(self._settings.MAX_CONCURRENT_RESEARCH_JOBS):
                    started = transition_pending_to_running(
                        factory=factory,
                        fallback_session=session,
                        experiment_id=exp_id,
                    )
                    if not started:
                        return

                    train_slice = ctx.bars[train_start : train_end + 1]
                    val_ctx_start = max(0, val_start - warmup_bars)
                    val_slice = ctx.bars[val_ctx_start : val_end + 1]

                    for idx, cand in enumerate(candidates):
                        if is_experiment_cancelled(
                            factory=factory,
                            fallback_session=session,
                            experiment_id=exp_id,
                        ):
                            cancelled = True
                            break

                        chash = canonical_params_hash(cand)
                        try:
                            tr_sim = self._engine.simulate_in_memory(
                                spec=ctx.spec,
                                timeframe=ctx.timeframe,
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
                                point_in_time_ca_events=ctx.point_in_time_ca_events,
                                rights_entitlement_policy=ctx.rights_entitlement_policy,
                                rights_entitlement_sale_price=ctx.rights_entitlement_sale_price,
                                dataset_checksum_sha256=ctx.dataset_checksum_sha256,
                                dataset_status=ctx.dataset_status,
                                eval_start_bar_index=0,
                            )
                            val_sim = self._engine.simulate_in_memory(
                                spec=ctx.spec,
                                timeframe=ctx.timeframe,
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
                                point_in_time_ca_events=ctx.point_in_time_ca_events,
                                rights_entitlement_policy=ctx.rights_entitlement_policy,
                                rights_entitlement_sale_price=ctx.rights_entitlement_sale_price,
                                dataset_checksum_sha256=ctx.dataset_checksum_sha256,
                                dataset_status=ctx.dataset_status,
                                eval_start_bar_index=val_start - val_ctx_start,
                            )
                            tr_score = extract_objective_score(tr_sim.metrics, clean_obj)
                            v_score = extract_objective_score(val_sim.metrics, clean_obj)
                            cand_rank = candidate_rank_key(
                                val_sim.metrics, tr_sim.metrics, clean_obj
                            )
                            trial = OptimizationTrialModel(
                                experiment_id=exp_id,
                                trial_index=idx,
                                params_json=dict(serialize_json_value(cand)),
                                params_hash=chash,
                                status="COMPLETED",
                                train_score=round_money(tr_score) if tr_score is not None else None,
                                val_score=round_money(v_score) if v_score is not None else None,
                                train_metrics_json=serialize_metrics(tr_sim.metrics),
                                val_metrics_json=serialize_metrics(val_sim.metrics),
                                is_selected=False,
                                created_at=datetime.now(UTC),
                            )
                            completed_cnt += 1
                            if best_rank_key is None or cand_rank > best_rank_key:
                                best_rank_key = cand_rank
                                best_val_score = v_score
                                best_train_score = tr_score
                                best_trial_index = idx
                                best_trial_params = dict(trial.params_json)
                        except Exception as trial_exc:
                            trial = OptimizationTrialModel(
                                experiment_id=exp_id,
                                trial_index=idx,
                                params_json=dict(serialize_json_value(cand)),
                                params_hash=chash,
                                status="FAILED",
                                failure_reason=str(trial_exc)[:250],
                                is_selected=False,
                                created_at=datetime.now(UTC),
                            )
                            failed_cnt += 1

                        with open_job_session(factory, session) as step_sess:
                            step_sess.add(trial)
                            exp_row = step_sess.get(ResearchExperimentModel, exp_id)
                            if exp_row is not None:
                                exp_row.progress_completed = idx + 1
                            step_sess.flush()
                        evaluated_cnt += 1

                    final_oos_eval: dict[str, object] | None = None
                    if (
                        not cancelled
                        and evaluate_final_oos
                        and best_trial_params is not None
                        and oos_len >= 2
                        and oos_end >= oos_start
                    ):
                        oos_ctx_start = max(0, oos_start - warmup_bars)
                        oos_slice = ctx.bars[oos_ctx_start : oos_end + 1]
                        oos_sim = self._engine.simulate_in_memory(
                            spec=ctx.spec,
                            timeframe=ctx.timeframe,
                            bars=oos_slice,
                            fee_schedule=ctx.fee_schedule,
                            session_minutes=ctx.session_minutes,
                            strategy_id=strategy_id,
                            strategy_params=best_trial_params,
                            initial_capital=initial_capital,
                            slippage_bps=slippage_bps,
                            volume_impact_bps=volume_impact_bps,
                            spread_bps=spread_bps,
                            execution_delay_bars=execution_delay_bars,
                            max_participation_rate=max_participation_rate,
                            risk_config=risk_config,
                            gap_policy=ctx.gap_policy,
                            corporate_actions=ctx.corporate_actions,
                            point_in_time_ca_events=ctx.point_in_time_ca_events,
                            rights_entitlement_policy=ctx.rights_entitlement_policy,
                            rights_entitlement_sale_price=ctx.rights_entitlement_sale_price,
                            dataset_checksum_sha256=ctx.dataset_checksum_sha256,
                            dataset_status=ctx.dataset_status,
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

                    with open_job_session(factory, session) as fin_sess:
                        if best_trial_index is not None:
                            sel_row = fin_sess.execute(
                                select(OptimizationTrialModel).where(
                                    OptimizationTrialModel.experiment_id == exp_id,
                                    OptimizationTrialModel.trial_index == best_trial_index,
                                )
                            ).scalar_one_or_none()
                            if sel_row is not None:
                                sel_row.is_selected = True
                        exp_fin = fin_sess.get(ResearchExperimentModel, exp_id)
                        if exp_fin is not None:
                            exp_fin.status = "CANCELLED" if cancelled else "COMPLETED"
                            exp_fin.completed_at = datetime.now(UTC)
                            exp_fin.summary_json = {
                                "trials_evaluated": evaluated_cnt,
                                "completed_trials": completed_cnt,
                                "failed_trials": failed_cnt,
                                "cancelled": cancelled,
                                "selected_trial_index": best_trial_index,
                                "selected_params": best_trial_params,
                                "best_train_score": format_decimal(round_money(best_train_score))
                                if best_train_score is not None
                                else "Unavailable",
                                "best_val_score": format_decimal(round_money(best_val_score))
                                if best_val_score is not None
                                else "Unavailable",
                                "final_oos_evaluation": final_oos_eval,
                                "selection_used_oos": False,
                            }
                            self._audit.record(
                                fin_sess,
                                request_id=request_id,
                                event_type="RESEARCH_OPTIMIZATION_FINISHED",
                                entity_type="research_experiment",
                                entity_id=str(exp_id),
                                actor="optimization_service",
                                payload={
                                    "status": exp_fin.status,
                                    "trials_evaluated": evaluated_cnt,
                                    "selection_used_oos": False,
                                },
                                occurred_at=datetime.now(UTC),
                            )
            except BaseException as exc:
                mark_experiment_failed(
                    factory=factory,
                    fallback_session=session,
                    experiment_id=exp_id,
                    error=exc,
                    request_id=request_id,
                    audit_service=self._audit,
                )
                if clean_exec_mode == "SYNC":
                    raise

        if clean_exec_mode == "ASYNC":
            if factory is None:
                raise DomainValidationError(
                    "ASYNC execution requires persistent database session factory."
                )
            launch_background_worker(experiment_id=exp_id, worker_fn=_execute_worker)
            with open_job_session(factory, session) as read_sess:
                exp_pending = read_sess.get(ResearchExperimentModel, exp_id)
                if exp_pending is None:
                    raise ResourceNotFoundError(f"Research experiment '{exp_id}' not found.")
                read_sess.expunge(exp_pending)
                return exp_pending, []

        register_active_worker(exp_id)
        try:
            _execute_worker()
        finally:
            unregister_active_worker(exp_id)

        with open_job_session(factory, session) as out_sess:
            exp_out = out_sess.get(ResearchExperimentModel, exp_id)
            if exp_out is None:
                raise ResourceNotFoundError(f"Research experiment '{exp_id}' not found.")
            trial_out = list(
                out_sess.execute(
                    select(OptimizationTrialModel)
                    .where(OptimizationTrialModel.experiment_id == exp_id)
                    .order_by(OptimizationTrialModel.trial_index.asc())
                )
                .scalars()
                .all()
            )
            if factory is not None:
                out_sess.expunge(exp_out)
                for t in trial_out:
                    out_sess.expunge(t)
            return exp_out, trial_out

    def request_cancellation(
        self,
        session: Session,
        experiment_id: uuid.UUID,
        *,
        session_factory: sessionmaker[Session] | None = None,
        request_id: str = "cancel-experiment",
    ) -> ResearchExperimentModel:
        """Mark an active optimization/research experiment for cooperative cancellation."""
        factory = resolve_session_factory(session, session_factory)
        return request_experiment_cancellation(
            factory=factory,
            fallback_session=session,
            experiment_id=experiment_id,
            request_id=request_id,
            audit_service=self._audit,
        )

    def recover_interrupted_experiments(
        self,
        session: Session,
        *,
        session_factory: sessionmaker[Session] | None = None,
        request_id: str = "recover-experiments",
    ) -> list[ResearchExperimentModel]:
        """Safely transition abandoned PENDING/RUNNING/CANCEL_REQUESTED runs after restart."""
        factory = resolve_session_factory(session, session_factory)
        return recover_abandoned_experiments(
            factory=factory,
            fallback_session=session,
            request_id=request_id,
            audit_service=self._audit,
        )
