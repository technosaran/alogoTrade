"""Phase 5 chronological walk-forward validation with durable jobs and non-overlapping OOS."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
import uuid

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
    register_active_worker,
    resolve_session_factory,
    transition_pending_to_running,
    unregister_active_worker,
)
from backend.research.optimizer import ParameterAxisSpec, generate_candidate_trials
from backend.storage.models.phase5_research import ResearchExperimentModel, WalkForwardWindowModel
from backend.strategies.registry import StrategyRegistry


@dataclass(frozen=True)
class WalkForwardSliceIndices:
    """Strict non-overlapping train/val/OOS bar boundaries within a walk-forward window."""

    window_index: int
    train_start: int
    train_end: int
    val_start: int
    val_end: int
    oos_start: int
    oos_end: int


def build_walk_forward_slices(
    *,
    total_bars: int,
    window_mode: str,
    train_bars: int,
    val_bars: int,
    test_bars: int,
    step_bars: int,
    purge_bars: int = 0,
    embargo_bars: int = 0,
    enforce_non_overlapping_oos: bool = False,
) -> list[WalkForwardSliceIndices]:
    """Build strictly chronological train/val/OOS bar slices with purge and embargo gaps."""
    clean_mode = window_mode.strip().upper()
    if clean_mode not in {"ROLLING", "EXPANDING"}:
        raise DomainValidationError("window_mode must be 'ROLLING' or 'EXPANDING'.")
    if train_bars < 5:
        raise DomainValidationError("train_bars must be >= 5.")
    if val_bars < 3:
        raise DomainValidationError("val_bars must be >= 3.")
    if test_bars < 2:
        raise DomainValidationError("test_bars must be >= 2.")
    if step_bars < 1:
        raise DomainValidationError("step_bars must be >= 1.")
    if purge_bars < 0 or embargo_bars < 0:
        raise DomainValidationError("purge_bars and embargo_bars must be non-negative.")
    if enforce_non_overlapping_oos and step_bars < test_bars:
        raise DomainValidationError(
            f"step_bars ({step_bars}) < test_bars ({test_bars}) creates overlapping OOS windows; "
            "set step_bars >= test_bars or disable enforce_non_overlapping_oos."
        )

    min_required = train_bars + purge_bars + val_bars + purge_bars + embargo_bars + test_bars
    if total_bars < min_required:
        raise DomainValidationError(
            f"Insufficient bars ({total_bars}) for even one walk-forward window; "
            f"at least {min_required} chronological bars are required."
        )

    slices: list[WalkForwardSliceIndices] = []
    window_idx = 0
    while True:
        if clean_mode == "ROLLING":
            train_start = window_idx * step_bars
            train_end = train_start + train_bars - 1
        else:
            train_start = 0
            train_end = (train_bars - 1) + (window_idx * step_bars)

        val_start = train_end + 1 + purge_bars
        val_end = val_start + val_bars - 1
        oos_start = val_end + 1 + purge_bars + embargo_bars
        oos_end = oos_start + test_bars - 1

        if oos_end >= total_bars:
            break

        if not (train_start <= train_end < val_start <= val_end < oos_start <= oos_end):
            raise DomainValidationError("Invalid overlapping walk-forward indices computed.")

        slices.append(
            WalkForwardSliceIndices(
                window_index=window_idx,
                train_start=train_start,
                train_end=train_end,
                val_start=val_start,
                val_end=val_end,
                oos_start=oos_start,
                oos_end=oos_end,
            )
        )
        window_idx += 1

    return slices


class WalkForwardService:
    """Executes chronological walk-forward validation with durable multi-session persistence."""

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

    def run_walk_forward(
        self,
        session: Session,
        *,
        name: str,
        dataset_id: uuid.UUID,
        strategy_id: str,
        window_mode: str = "ROLLING",
        train_bars: int,
        val_bars: int,
        test_bars: int,
        step_bars: int,
        purge_bars: int = 0,
        embargo_bars: int = 0,
        warmup_bars: int = 0,
        initial_capital: Decimal = Decimal("100000.00"),
        base_params: dict[str, object] | None = None,
        candidate_params_list: Sequence[dict[str, object]] | None = None,
        axes: Sequence[ParameterAxisSpec] | None = None,
        search_method: str = "GRID",
        max_trials: int = 50,
        selection_objective: str = "BALANCED_SCORE",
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
        random_seed: int | None = None,
        enforce_non_overlapping_oos: bool = False,
        execution_mode: str = "SYNC",
        session_factory: sessionmaker[Session] | None = None,
        idempotency_key: str | None = None,
        request_id: str = "walk-forward",
        _internal_substep: bool = False,
    ) -> tuple[ResearchExperimentModel, list[WalkForwardWindowModel]]:
        """Run strict zero-leakage walk-forward validation with durable persistence."""
        clean_exec_mode = execution_mode.strip().upper()
        if clean_exec_mode not in {"SYNC", "ASYNC"}:
            raise DomainValidationError("execution_mode must be 'SYNC' or 'ASYNC'.")
        if warmup_bars < 0:
            raise DomainValidationError("warmup_bars must be non-negative.")
        if random_seed is not None and random_seed < 0:
            raise DomainValidationError("random_seed must be non-negative (>= 0).")
        clean_obj = selection_objective.strip().upper()
        if clean_obj not in OBJECTIVE_METRICS:
            raise DomainValidationError(f"Unsupported selection_objective '{selection_objective}'.")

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
        if candidate_params_list and axes:
            raise DomainValidationError(
                "Specify either candidate_params_list or axes for walk-forward, not both."
            )
        candidates: list[dict[str, object]]
        space_total = 0
        pruned_candidates = 0
        if axes:
            eff_seed = random_seed if random_seed is not None else 42
            candidates, space_total, pruned_candidates = generate_candidate_trials(
                strategy_id=strategy_id,
                axes=axes,
                fixed_params=base_params,
                search_method=search_method,
                max_trials=max_trials,
                system_trials_cap=self._settings.MAX_OPTIMIZATION_TRIALS_CAP,
                random_seed=eff_seed,
            )
            for cand in candidates:
                StrategyRegistry.create(strategy_id, params=cand).validate_compatibility(
                    ctx.spec, ctx.timeframe
                )
        elif candidate_params_list:
            if len(candidate_params_list) > self._settings.MAX_OPTIMIZATION_TRIALS_CAP:
                raise DomainValidationError(
                    f"candidate_params_list length ({len(candidate_params_list)}) exceeds "
                    f"cap ({self._settings.MAX_OPTIMIZATION_TRIALS_CAP})."
                )
            candidates = []
            for cand in candidate_params_list:
                inst = StrategyRegistry.create(strategy_id, params=dict(cand))
                inst.validate_compatibility(ctx.spec, ctx.timeframe)
                candidates.append(dict(inst.params))
            space_total = len(candidates)
        else:
            inst = StrategyRegistry.create(
                strategy_id, params=dict(base_params) if base_params else None
            )
            inst.validate_compatibility(ctx.spec, ctx.timeframe)
            candidates = [dict(inst.params)]
            space_total = 1

        slices = build_walk_forward_slices(
            total_bars=len(ctx.bars),
            window_mode=window_mode,
            train_bars=train_bars,
            val_bars=val_bars,
            test_bars=test_bars,
            step_bars=step_bars,
            purge_bars=purge_bars,
            embargo_bars=embargo_bars,
            enforce_non_overlapping_oos=enforce_non_overlapping_oos,
        )

        warnings: list[str] = []
        if train_bars < 20 or val_bars < 10 or test_bars < 5:
            warnings.append(
                "Short walk-forward window lengths may produce noisy metrics or unavailable ratios."
            )
        if step_bars < test_bars:
            warnings.append(
                f"step_bars ({step_bars}) < test_bars ({test_bars}) overlaps adjacent window OOS "
                "horizons; aggregate OOS metrics deduplicate overlapping bars so zero bars or "
                "trades are double-counted."
            )
        elif step_bars > test_bars:
            warnings.append(
                f"step_bars ({step_bars}) > test_bars ({test_bars}) leaves out-of-sample gaps "
                "between consecutive windows; excluded gap counts are reported explicitly."
            )
        if ctx.missing_bars_count > 0:
            warnings.append(
                f"Dataset has {ctx.missing_bars_count} missing bars permitted via "
                f"gap_policy='{ctx.gap_policy}'."
            )
        if ctx.fee_schedule.is_estimate:
            warnings.append(
                f"Fee schedule '{ctx.fee_schedule.schedule_id}' uses research estimates."
            )

        step_relation = (
            "CONTIGUOUS"
            if step_bars == test_bars
            else ("GAPPED" if step_bars > test_bars else "OVERLAPPING_DEDUPLICATED")
        )
        assumptions = {
            "engine_version": ENGINE_VERSION,
            "execution_model_version": EXECUTION_MODEL_VERSION,
            "window_mode": window_mode.strip().upper(),
            "train_bars": train_bars,
            "val_bars": val_bars,
            "test_bars": test_bars,
            "step_bars": step_bars,
            "purge_bars": purge_bars,
            "embargo_bars": embargo_bars,
            "warmup_bars": warmup_bars,
            "step_vs_test_relationship": step_relation,
            "warmup_policy": (
                "Strictly causal prior bars [max(0, split_start - warmup_bars) : split_start] "
                "warm indicators only; zero trades/metrics occur outside "
                "[split_start : split_end], and OOS test data is never visible during selection."
            ),
            "oos_aggregation_policy": (
                "Aggregate OOS compounding evaluates strictly disjoint chronological segments "
                "and excludes any bar already covered by a prior OOS window."
            ),
            "selection_objective": clean_obj,
            "slippage_bps": format_decimal(slippage_bps),
            "volume_impact_bps": format_decimal(volume_impact_bps),
            "spread_bps": format_decimal(spread_bps),
            "execution_delay_bars": execution_delay_bars,
            "max_participation_rate": format_decimal(max_participation_rate),
            "fee_schedule_id": ctx.fee_schedule.schedule_id,
            "gap_policy": ctx.gap_policy,
            "exposure_policy": "1x long-only, cash-settled; no leverage or short selling",
        }
        if ctx.ca_adjustment_provenance is not None:
            assumptions["ca_adjustment_provenance"] = ctx.ca_adjustment_provenance
        config_snapshot = {
            "name": name,
            "execution_mode": clean_exec_mode,
            "candidate_count": len(candidates),
            "parameter_space_size": space_total,
            "pruned_invalid_candidates": pruned_candidates,
            "search_method": search_method.strip().upper() if axes else "EXPLICIT_CANDIDATES",
            "candidates": serialize_json_value(candidates),
            "initial_capital": format_decimal(initial_capital),
            "risk_config": (risk_config or BacktestRiskConfig()).to_json_dict(
                (risk_config or BacktestRiskConfig()).validate(initial_capital)
            ),
        }

        exp_id, already_existed = create_or_get_pending_experiment(
            factory=factory,
            fallback_session=session,
            experiment_type="WALK_FORWARD",
            name=name,
            strategy_id=strategy_meta.strategy_id,
            strategy_version=strategy_meta.version,
            dataset_id=ctx.dataset_id,
            dataset_version=ctx.dataset_version,
            dataset_checksum_sha256=ctx.dataset_checksum_sha256,
            timeframe=ctx.timeframe,
            random_seed=random_seed,
            config_json=config_snapshot,
            assumptions_json=assumptions,
            warnings_json=warnings,
            progress_total=len(slices),
            max_concurrent_jobs=self._settings.MAX_CONCURRENT_RESEARCH_JOBS,
            idempotency_key=idempotency_key,
            request_id=request_id,
            audit_service=self._audit,
            enforce_concurrency_limit=not _internal_substep,
        )

        if already_existed:
            with open_job_session(factory, session) as read_sess:
                exp = read_sess.get(ResearchExperimentModel, exp_id)
                if exp is None:
                    raise ResourceNotFoundError(f"Research experiment '{exp_id}' not found.")
                wins = list(
                    read_sess.execute(
                        select(WalkForwardWindowModel)
                        .where(WalkForwardWindowModel.experiment_id == exp_id)
                        .order_by(WalkForwardWindowModel.window_index.asc())
                    )
                    .scalars()
                    .all()
                )
                if factory is not None:
                    read_sess.expunge(exp)
                    for w in wins:
                        read_sess.expunge(w)
                return exp, wins

        def _execute_worker() -> None:
            oos_compounded_equity = round_money(initial_capital)
            total_oos_trades = 0
            chosen_hashes: list[str] = []
            train_returns: list[Decimal] = []
            train_sharpes: list[Decimal] = []
            val_sharpes: list[Decimal] = []
            oos_sharpes: list[Decimal] = []
            val_returns: list[Decimal] = []
            oos_returns: list[Decimal] = []
            oos_stitched_bar_returns: list[str] = []
            oos_stitched_trade_pnls: list[str] = []
            oos_stitched_equity_curve: list[dict[str, object]] = []
            param_drift_events = 0
            prev_cand_hash: str | None = None
            last_agg_oos_end: int | None = None
            excluded_overlap_bars = 0
            excluded_gap_bars = 0
            excluded_single_bar_segments = 0
            included_oos_periods: list[dict[str, object]] = []
            cancelled = False
            windows_persisted = 0

            try:
                with ResearchConcurrencyGuard(
                    self._settings.MAX_CONCURRENT_RESEARCH_JOBS,
                    bypass=_internal_substep,
                ):
                    started = transition_pending_to_running(
                        factory=factory,
                        fallback_session=session,
                        experiment_id=exp_id,
                    )
                    if not started:
                        return

                    for sl in slices:
                        if is_experiment_cancelled(
                            factory=factory,
                            fallback_session=session,
                            experiment_id=exp_id,
                        ):
                            cancelled = True
                            break

                        best_cand = candidates[0]
                        best_rank_key: (
                            tuple[int, Decimal, int, Decimal, Decimal, Decimal] | None
                        ) = None
                        best_train_metrics: dict[str, object] = {}
                        best_val_metrics: dict[str, object] = {}

                        for cand in candidates:
                            train_ctx_start = max(0, sl.train_start - warmup_bars)
                            train_slice = ctx.bars[train_ctx_start : sl.train_end + 1]
                            train_sim = self._engine.simulate_in_memory(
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
                                eval_start_bar_index=sl.train_start - train_ctx_start,
                            )
                            val_ctx_start = max(0, sl.val_start - warmup_bars)
                            val_slice = ctx.bars[val_ctx_start : sl.val_end + 1]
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
                                eval_start_bar_index=sl.val_start - val_ctx_start,
                            )
                            cand_rank = candidate_rank_key(
                                val_sim.metrics, train_sim.metrics, clean_obj
                            )
                            if (
                                best_rank_key is None
                                or cand_rank > best_rank_key
                                or not best_val_metrics
                            ):
                                best_cand = cand
                                best_rank_key = cand_rank
                                best_train_metrics = serialize_metrics(train_sim.metrics)
                                best_val_metrics = serialize_metrics(val_sim.metrics)

                        # Full window OOS diagnostic simulation (scored once per window)
                        oos_ctx_start = max(0, sl.oos_start - warmup_bars)
                        oos_slice = ctx.bars[oos_ctx_start : sl.oos_end + 1]
                        oos_sim = self._engine.simulate_in_memory(
                            spec=ctx.spec,
                            timeframe=ctx.timeframe,
                            bars=oos_slice,
                            fee_schedule=ctx.fee_schedule,
                            session_minutes=ctx.session_minutes,
                            strategy_id=strategy_id,
                            strategy_params=best_cand,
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
                            eval_start_bar_index=sl.oos_start - oos_ctx_start,
                        )
                        oos_metrics_ser = serialize_metrics(oos_sim.metrics)
                        oos_final = oos_sim.final_equity
                        oos_ret_pct = oos_sim.metrics.get("total_return_pct")
                        oos_ret_dec = Decimal(str(oos_ret_pct)) if oos_ret_pct is not None else None

                        # Deduplicated non-overlapping OOS aggregate contribution
                        if last_agg_oos_end is None:
                            agg_start = sl.oos_start
                            overlap_here = 0
                        elif sl.oos_start <= last_agg_oos_end:
                            overlap_here = min(
                                sl.oos_end - sl.oos_start + 1,
                                last_agg_oos_end - sl.oos_start + 1,
                            )
                            excluded_overlap_bars += overlap_here
                            agg_start = last_agg_oos_end + 1
                        else:
                            overlap_here = 0
                            gap_here = sl.oos_start - last_agg_oos_end - 1
                            if gap_here > 0:
                                excluded_gap_bars += gap_here
                            agg_start = sl.oos_start

                        if agg_start == sl.oos_start:
                            agg_sim = oos_sim
                        elif agg_start < sl.oos_end:
                            agg_ctx_start = max(0, agg_start - warmup_bars)
                            agg_slice = ctx.bars[agg_ctx_start : sl.oos_end + 1]
                            agg_sim = self._engine.simulate_in_memory(
                                spec=ctx.spec,
                                timeframe=ctx.timeframe,
                                bars=agg_slice,
                                fee_schedule=ctx.fee_schedule,
                                session_minutes=ctx.session_minutes,
                                strategy_id=strategy_id,
                                strategy_params=best_cand,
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
                                eval_start_bar_index=agg_start - agg_ctx_start,
                            )
                        else:
                            agg_sim = None
                            if agg_start == sl.oos_end:
                                excluded_single_bar_segments += 1
                                last_agg_oos_end = sl.oos_end

                        if agg_sim is not None:
                            last_agg_oos_end = sl.oos_end
                            seg_base_eq = oos_compounded_equity
                            seg_pts = agg_sim.equity_points
                            for pt_i in range(1, len(seg_pts)):
                                prev_eq_f = float(seg_pts[pt_i - 1].equity)
                                cur_eq_f = float(seg_pts[pt_i].equity)
                                if prev_eq_f > 0.0:
                                    b_ret = (cur_eq_f - prev_eq_f) / prev_eq_f
                                    oos_stitched_bar_returns.append(f"{b_ret:.8f}")
                                if len(oos_stitched_equity_curve) < 1000:
                                    scaled_eq = round_money(
                                        seg_base_eq * (seg_pts[pt_i].equity / initial_capital)
                                    )
                                    oos_stitched_equity_curve.append(
                                        {
                                            "timestamp": seg_pts[pt_i].bar_timestamp.isoformat(),
                                            "equity": format_decimal(scaled_eq),
                                            "window_index": sl.window_index,
                                        }
                                    )
                            for tr in agg_sim.trades:
                                scaled_pnl = round_money(
                                    tr.net_pnl * (seg_base_eq / initial_capital)
                                )
                                oos_stitched_trade_pnls.append(format_decimal(scaled_pnl))

                            agg_ret_raw = agg_sim.metrics.get("total_return_pct")
                            if agg_ret_raw is not None:
                                agg_ret_dec = Decimal(str(agg_ret_raw))
                                oos_compounded_equity = round_money(
                                    oos_compounded_equity
                                    * (Decimal("1") + (agg_ret_dec / Decimal("100")))
                                )
                                oos_returns.append(agg_ret_dec)
                            oos_sh_raw = agg_sim.metrics.get("sharpe_ratio")
                            if oos_sh_raw is not None:
                                oos_sharpes.append(Decimal(str(oos_sh_raw)))
                            total_oos_trades += len(agg_sim.trades)
                            included_oos_periods.append(
                                {
                                    "window_index": sl.window_index,
                                    "oos_start": ctx.bars[agg_start].timestamp.isoformat(),
                                    "oos_end": ctx.bars[sl.oos_end].timestamp.isoformat(),
                                    "bars_count": sl.oos_end - agg_start + 1,
                                    "excluded_overlap_bars": overlap_here,
                                    "segment_return_pct": str(agg_ret_raw)
                                    if agg_ret_raw is not None
                                    else "Unavailable",
                                }
                            )

                        tr_ret_raw = best_train_metrics.get("total_return_pct")
                        if tr_ret_raw is not None and str(tr_ret_raw) != "Unavailable":
                            train_returns.append(Decimal(str(tr_ret_raw)))
                        tr_sh_raw = best_train_metrics.get("sharpe_ratio")
                        if tr_sh_raw is not None and str(tr_sh_raw) != "Unavailable":
                            train_sharpes.append(Decimal(str(tr_sh_raw)))
                        val_ret_raw = best_val_metrics.get("total_return_pct")
                        if val_ret_raw is not None and str(val_ret_raw) != "Unavailable":
                            val_returns.append(Decimal(str(val_ret_raw)))
                        val_sh_raw = best_val_metrics.get("sharpe_ratio")
                        if val_sh_raw is not None and str(val_sh_raw) != "Unavailable":
                            val_sharpes.append(Decimal(str(val_sh_raw)))
                        cur_hash = canonical_params_hash(best_cand)
                        if prev_cand_hash is not None and cur_hash != prev_cand_hash:
                            param_drift_events += 1
                        prev_cand_hash = cur_hash
                        chosen_hashes.append(cur_hash)

                        insufficient = (
                            len(oos_sim.trades) == 0 and oos_sim.metrics.get("sharpe_ratio") is None
                        )
                        win_model = WalkForwardWindowModel(
                            experiment_id=exp_id,
                            window_index=sl.window_index,
                            window_mode=window_mode.strip().upper(),
                            train_start=ctx.bars[sl.train_start].timestamp,
                            train_end=ctx.bars[sl.train_end].timestamp,
                            val_start=ctx.bars[sl.val_start].timestamp,
                            val_end=ctx.bars[sl.val_end].timestamp,
                            oos_start=ctx.bars[sl.oos_start].timestamp,
                            oos_end=ctx.bars[sl.oos_end].timestamp,
                            purge_bars=purge_bars,
                            embargo_bars=embargo_bars,
                            warmup_bars=warmup_bars,
                            selected_params_json=dict(serialize_json_value(best_cand)),
                            selection_objective=clean_obj,
                            train_metrics_json=best_train_metrics,
                            val_metrics_json=best_val_metrics,
                            oos_metrics_json=oos_metrics_ser,
                            oos_initial_equity=round_money(initial_capital),
                            oos_final_equity=oos_final,
                            oos_net_return_pct=round_money(oos_ret_dec)
                            if oos_ret_dec is not None
                            else None,
                            oos_trades_count=len(oos_sim.trades),
                            insufficient_data=insufficient,
                            status="COMPLETED",
                            created_at=datetime.now(UTC),
                        )
                        with open_job_session(factory, session) as step_sess:
                            step_sess.add(win_model)
                            exp_row = step_sess.get(ResearchExperimentModel, exp_id)
                            if exp_row is not None:
                                exp_row.progress_completed = sl.window_index + 1
                            step_sess.flush()
                        windows_persisted += 1

                    compounded_ret_pct = round_money(
                        ((oos_compounded_equity - initial_capital) / initial_capital)
                        * Decimal("100")
                    )
                    mean_train_ret = (
                        round_money(sum(train_returns, ZERO) / Decimal(len(train_returns)))
                        if train_returns
                        else None
                    )
                    mean_val_ret = (
                        round_money(sum(val_returns, ZERO) / Decimal(len(val_returns)))
                        if val_returns
                        else None
                    )
                    mean_oos_ret = (
                        round_money(sum(oos_returns, ZERO) / Decimal(len(oos_returns)))
                        if oos_returns
                        else None
                    )
                    mean_train_sh = (
                        round_money(sum(train_sharpes, ZERO) / Decimal(len(train_sharpes)))
                        if train_sharpes
                        else None
                    )
                    mean_val_sh = (
                        round_money(sum(val_sharpes, ZERO) / Decimal(len(val_sharpes)))
                        if val_sharpes
                        else None
                    )
                    mean_oos_sh = (
                        round_money(sum(oos_sharpes, ZERO) / Decimal(len(oos_sharpes)))
                        if oos_sharpes
                        else None
                    )
                    val_vs_oos_decay = (
                        round_money(
                            ((mean_val_ret - mean_oos_ret) / abs(mean_val_ret)) * Decimal("100")
                        )
                        if mean_val_ret is not None
                        and mean_oos_ret is not None
                        and mean_val_ret > ZERO
                        else None
                    )
                    train_vs_oos_decay = (
                        round_money(
                            ((mean_train_ret - mean_oos_ret) / abs(mean_train_ret)) * Decimal("100")
                        )
                        if mean_train_ret is not None
                        and mean_oos_ret is not None
                        and mean_train_ret > ZERO
                        else None
                    )
                    sharpe_degradation_pct = (
                        round_money(
                            ((mean_val_sh - mean_oos_sh) / abs(mean_val_sh)) * Decimal("100")
                        )
                        if mean_val_sh is not None
                        and mean_oos_sh is not None
                        and mean_val_sh > ZERO
                        else None
                    )
                    is_to_oos_sharpe_ratio: Decimal | None = (
                        round_money(mean_val_sh / mean_oos_sh)
                        if mean_val_sh is not None
                        and mean_oos_sh is not None
                        and mean_oos_sh > ZERO
                        else None
                    )
                    overfit_warning = bool(
                        mean_val_sh is not None
                        and mean_val_sh > ZERO
                        and (
                            mean_oos_sh is None
                            or mean_oos_sh <= ZERO
                            or mean_val_sh > (Decimal("1.5") * mean_oos_sh)
                        )
                    )
                    if overfit_warning and mean_val_sh is not None:
                        val_sh_lbl = format_decimal(mean_val_sh)
                        oos_sh_lbl = (
                            format_decimal(mean_oos_sh)
                            if mean_oos_sh is not None
                            else "Unavailable"
                        )
                        overfit_note = (
                            f"Overfit warning: validation Sharpe ({val_sh_lbl}) "
                            f"exceeds 1.5x OOS Sharpe ({oos_sh_lbl})."
                        )
                    elif mean_val_sh is not None and mean_oos_sh is not None:
                        overfit_note = "Pass: validation vs OOS Sharpe within 1.5x guardrail."
                    else:
                        overfit_note = (
                            "Insufficient Sharpe series for 1.5x overfit guardrail check."
                        )
                    positive_oos_windows = sum(1 for r in oos_returns if r > ZERO)
                    unique_param_sets = len(set(chosen_hashes))
                    denom_windows = len(chosen_hashes)
                    param_stability_ratio = (
                        round_money(
                            Decimal("1") - (Decimal(unique_param_sets - 1) / Decimal(denom_windows))
                        )
                        if denom_windows > 1
                        else (Decimal("1.00") if denom_windows == 1 else ZERO)
                    )

                    with open_job_session(factory, session) as fin_sess:
                        exp_fin = fin_sess.get(ResearchExperimentModel, exp_id)
                        if exp_fin is not None:
                            exp_fin.status = "CANCELLED" if cancelled else "COMPLETED"
                            exp_fin.completed_at = datetime.now(UTC)
                            exp_fin.summary_json = {
                                "windows_count": windows_persisted,
                                "cancelled": cancelled,
                                "positive_oos_windows": positive_oos_windows,
                                "oos_compounded_final_equity": format_decimal(
                                    oos_compounded_equity
                                ),
                                "oos_compounded_return_pct": format_decimal(compounded_ret_pct),
                                "total_oos_trades": total_oos_trades,
                                "mean_train_return_pct": format_decimal(mean_train_ret)
                                if mean_train_ret is not None
                                else "Unavailable",
                                "mean_val_return_pct": format_decimal(mean_val_ret)
                                if mean_val_ret is not None
                                else "Unavailable",
                                "mean_oos_return_pct": format_decimal(mean_oos_ret)
                                if mean_oos_ret is not None
                                else "Unavailable",
                                "train_vs_oos_return_decay_pct": format_decimal(train_vs_oos_decay)
                                if train_vs_oos_decay is not None
                                else "Unavailable",
                                "val_vs_oos_return_decay_pct": format_decimal(val_vs_oos_decay)
                                if val_vs_oos_decay is not None
                                else "Unavailable",
                                "mean_train_sharpe": format_decimal(mean_train_sh)
                                if mean_train_sh is not None
                                else "Unavailable",
                                "mean_val_sharpe": format_decimal(mean_val_sh)
                                if mean_val_sh is not None
                                else "Unavailable",
                                "mean_oos_sharpe": format_decimal(mean_oos_sh)
                                if mean_oos_sh is not None
                                else "Unavailable",
                                "sharpe_degradation_pct": format_decimal(sharpe_degradation_pct)
                                if sharpe_degradation_pct is not None
                                else "Unavailable",
                                "is_to_oos_sharpe_ratio": format_decimal(is_to_oos_sharpe_ratio)
                                if is_to_oos_sharpe_ratio is not None
                                else "Unavailable",
                                "overfit_warning": overfit_warning,
                                "overfit_note": overfit_note,
                                "unique_selected_param_sets": unique_param_sets,
                                "parameter_drift_events": param_drift_events,
                                "parameter_stability_ratio": format_decimal(param_stability_ratio),
                                "step_vs_test_relationship": step_relation,
                                "overlap_double_counting_prevented": True,
                                "excluded_oos_overlap_bars": excluded_overlap_bars,
                                "excluded_oos_gap_bars": excluded_gap_bars,
                                "excluded_single_bar_segments": excluded_single_bar_segments,
                                "included_oos_periods": included_oos_periods,
                                "oos_stitched_bar_returns": oos_stitched_bar_returns[:5000],
                                "oos_stitched_trade_pnls": oos_stitched_trade_pnls[:5000],
                                "oos_stitched_equity_curve": oos_stitched_equity_curve,
                                "selection_used_oos": False,
                            }
                            self._audit.record(
                                fin_sess,
                                request_id=request_id,
                                event_type="RESEARCH_WALK_FORWARD_FINISHED",
                                entity_type="research_experiment",
                                entity_id=str(exp_id),
                                actor="walk_forward_service",
                                payload={
                                    "status": exp_fin.status,
                                    "windows_count": windows_persisted,
                                    "overlap_prevented": True,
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
            win_out = list(
                out_sess.execute(
                    select(WalkForwardWindowModel)
                    .where(WalkForwardWindowModel.experiment_id == exp_id)
                    .order_by(WalkForwardWindowModel.window_index.asc())
                )
                .scalars()
                .all()
            )
            if factory is not None:
                out_sess.expunge(exp_out)
                for w in win_out:
                    out_sess.expunge(w)
            return exp_out, win_out
