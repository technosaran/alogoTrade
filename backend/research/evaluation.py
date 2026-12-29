"""Phase 7 unified strategy evaluation orchestrator and consolidated research report."""

from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
import hashlib
import json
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
from backend.core.money import ZERO, format_decimal
from backend.monitoring.audit import AuditService
from backend.research.context_loader import (
    ResearchConcurrencyGuard,
    load_simulation_context,
    serialize_json_value,
    serialize_metrics,
)
from backend.research.execution_analysis import ExecutionAnalysisService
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
from backend.research.optimizer import ParameterAxisSpec
from backend.research.regime import MarketRegimeService
from backend.research.robustness import RobustnessAnalysisService
from backend.research.walk_forward import WalkForwardService
from backend.storage.models.phase5_research import (
    ResearchExperimentModel,
    StrategyEvaluationReportModel,
)
from backend.strategies.registry import StrategyRegistry


def _safe_float(val: object) -> float | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s or s == "Unavailable":
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _compute_reproducibility_hash(payload: dict[str, object]) -> str:
    canonical = json.dumps(serialize_json_value(payload), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _auto_sensitivity_candidates(
    strategy_id: str,
    base_params: dict[str, object],
    param_name: str,
) -> list[int | Decimal | str]:
    """Build a bounded local neighborhood around base_params[param_name] using strategy bounds."""
    meta = StrategyRegistry.get_metadata(strategy_id)
    spec = next((p for p in meta.parameters if p.name == param_name), None)
    if spec is None:
        raise DomainValidationError(f"Unknown parameter '{param_name}' for '{strategy_id}'.")

    cur = base_params.get(param_name, spec.default)
    if spec.param_type == "choice":
        return list(spec.choices[:10])
    if spec.param_type == "int":
        base_i = int(str(cur))
        lo = int(spec.min_value) if spec.min_value is not None else max(1, base_i - 4)
        hi = int(spec.max_value) if spec.max_value is not None else base_i + 4
        step = max(1, abs(base_i) // 5 or 1)
        vals = sorted({max(lo, min(hi, base_i + offset * step)) for offset in (-2, -1, 0, 1, 2)})
        return [int(v) for v in vals]

    # Decimal parameter
    base_d = Decimal(str(cur))
    lo_d = Decimal(str(spec.min_value)) if spec.min_value is not None else ZERO
    hi_d = Decimal(str(spec.max_value)) if spec.max_value is not None else base_d * Decimal("2")
    delta = (base_d * Decimal("0.20")) if base_d > ZERO else Decimal("0.05")
    cand_set = {
        max(lo_d, min(hi_d, base_d + (Decimal(k) * delta))).quantize(Decimal("0.0001"))
        for k in (-2, -1, 0, 1, 2)
    }
    return [v for v in sorted(cand_set)]


class StrategyEvaluationService:
    """Orchestrates unified Phase 7 strategy evaluation without duplicating child engines."""

    def __init__(
        self,
        *,
        backtesting_engine: BacktestingEngine | None = None,
        walk_forward_service: WalkForwardService | None = None,
        robustness_service: RobustnessAnalysisService | None = None,
        regime_service: MarketRegimeService | None = None,
        execution_service: ExecutionAnalysisService | None = None,
        audit_service: AuditService | None = None,
        settings: Settings | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._audit = audit_service or AuditService()
        self._engine = backtesting_engine or BacktestingEngine(
            audit_service=self._audit, settings=self._settings
        )
        self._wf = walk_forward_service or WalkForwardService(
            backtesting_engine=self._engine, audit_service=self._audit, settings=self._settings
        )
        self._rob = robustness_service or RobustnessAnalysisService(
            backtesting_engine=self._engine, audit_service=self._audit, settings=self._settings
        )
        self._regime = regime_service or MarketRegimeService(
            backtesting_engine=self._engine, audit_service=self._audit, settings=self._settings
        )
        self._exec = execution_service or ExecutionAnalysisService(
            backtesting_engine=self._engine, audit_service=self._audit, settings=self._settings
        )

    def run_evaluation(
        self,
        session: Session,
        *,
        name: str,
        dataset_id: uuid.UUID,
        strategy_id: str,
        strategy_params: dict[str, object] | None = None,
        candidate_axes: Sequence[ParameterAxisSpec] = (),
        candidate_params_list: Sequence[dict[str, object]] | None = None,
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
        wf_window_mode: str = "ROLLING",
        wf_train_bars: int | None = None,
        wf_val_bars: int | None = None,
        wf_test_bars: int | None = None,
        wf_step_bars: int | None = None,
        wf_purge_bars: int = 2,
        wf_embargo_bars: int = 1,
        wf_warmup_bars: int = 0,
        selection_objective: str = "BALANCED_SCORE",
        mc_simulations: int = 500,
        bootstrap_resamples: int = 500,
        block_size: int = 1,
        drawdown_limit_pct: Decimal = Decimal("25"),
        ruin_drawdown_threshold_pct: Decimal = Decimal("40"),
        sensitivity_param: str | None = None,
        sensitivity_values: Sequence[int | Decimal | str] | None = None,
        sensitivity_secondary_param: str | None = None,
        sensitivity_secondary_values: Sequence[int | Decimal | str] | None = None,
        execution_slippage_grid: Sequence[Decimal] = (
            Decimal("0"),
            Decimal("5"),
            Decimal("15"),
        ),
        execution_fee_multipliers: Sequence[Decimal] = (Decimal("1.0"), Decimal("1.5")),
        trend_window: int = 14,
        vol_window: int = 14,
        vol_lookback: int = 60,
        random_seed: int = 42,
        execution_mode: str = "SYNC",
        session_factory: sessionmaker[Session] | None = None,
        idempotency_key: str | None = None,
        request_id: str = "strategy-evaluation",
    ) -> tuple[ResearchExperimentModel, StrategyEvaluationReportModel | None]:
        """Run unified end-to-end Phase 7 quantitative evaluation & persist consolidated report."""
        clean_exec_mode = execution_mode.strip().upper()
        if clean_exec_mode not in {"SYNC", "ASYNC"}:
            raise DomainValidationError("execution_mode must be 'SYNC' or 'ASYNC'.")
        if random_seed < 0:
            raise DomainValidationError("random_seed must be non-negative (>= 0).")
        if drawdown_limit_pct <= ZERO or drawdown_limit_pct >= Decimal("100"):
            raise DomainValidationError("drawdown_limit_pct must be in (0, 100).")

        factory = resolve_session_factory(session, session_factory)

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
        base_strat = StrategyRegistry.create(strategy_id, params=strategy_params)
        base_strat.validate_compatibility(ctx.spec, ctx.timeframe)

        # Resolve sensitivity parameter & grid before creating durable job so bad inputs fail fast
        numeric_params = [
            p.name for p in strategy_meta.parameters if p.param_type in {"int", "decimal"}
        ]
        eff_sens_param = sensitivity_param or (
            numeric_params[0] if numeric_params else strategy_meta.parameters[0].name
        )
        if sensitivity_values:
            eff_sens_values = list(sensitivity_values)
        else:
            eff_sens_values = _auto_sensitivity_candidates(
                strategy_id, base_strat.params, eff_sens_param
            )

        # Derive balanced default WF window lengths cleanly from total bars when omitted
        n_bars = len(ctx.bars)
        tr_b = wf_train_bars if wf_train_bars is not None else max(20, int(n_bars * 0.35))
        va_b = wf_val_bars if wf_val_bars is not None else max(10, int(n_bars * 0.15))
        te_b = wf_test_bars if wf_test_bars is not None else max(10, int(n_bars * 0.15))
        st_b = wf_step_bars if wf_step_bars is not None else te_b
        min_wf_bars = tr_b + wf_purge_bars + va_b + wf_purge_bars + wf_embargo_bars + te_b
        wf_possible = n_bars >= min_wf_bars and tr_b >= 5 and va_b >= 3 and te_b >= 2

        eff_risk = risk_config or BacktestRiskConfig()
        validated_risk = eff_risk.validate(initial_capital)
        repro_seed_input = {
            "engine_version": ENGINE_VERSION,
            "execution_model_version": EXECUTION_MODEL_VERSION,
            "strategy_id": strategy_id,
            "strategy_version": strategy_meta.version,
            "strategy_params": base_strat.params,
            "dataset_id": str(ctx.dataset_id),
            "dataset_version": ctx.dataset_version,
            "dataset_checksum_sha256": ctx.dataset_checksum_sha256,
            "timeframe": ctx.timeframe,
            "start_timestamp": ctx.bars[0].timestamp.isoformat(),
            "end_timestamp": ctx.bars[-1].timestamp.isoformat(),
            "initial_capital": format_decimal(initial_capital),
            "slippage_bps": format_decimal(slippage_bps),
            "volume_impact_bps": format_decimal(volume_impact_bps),
            "spread_bps": format_decimal(spread_bps),
            "execution_delay_bars": execution_delay_bars,
            "max_participation_rate": format_decimal(max_participation_rate),
            "fee_schedule_id": ctx.fee_schedule.schedule_id,
            "gap_policy": ctx.gap_policy,
            "risk_config": eff_risk.to_json_dict(validated_risk),
            "random_seed": random_seed,
            "wf_config": {
                "window_mode": wf_window_mode,
                "train_bars": tr_b,
                "val_bars": va_b,
                "test_bars": te_b,
                "step_bars": st_b,
                "purge_bars": wf_purge_bars,
                "embargo_bars": wf_embargo_bars,
                "warmup_bars": wf_warmup_bars,
            },
            "mc_simulations": mc_simulations,
            "bootstrap_resamples": bootstrap_resamples,
            "block_size": block_size,
            "drawdown_limit_pct": format_decimal(drawdown_limit_pct),
            "sensitivity": {
                "param": eff_sens_param,
                "values": [str(x) for x in eff_sens_values],
                "secondary_param": sensitivity_secondary_param,
                "secondary_values": [str(x) for x in (sensitivity_secondary_values or [])],
            },
        }
        repro_hash = _compute_reproducibility_hash(repro_seed_input)

        config_snapshot: dict[str, object] = {
            "name": name,
            "execution_mode": clean_exec_mode,
            "strategy_params": serialize_json_value(base_strat.params),
            "reproducibility_hash_sha256": repro_hash,
            "wf_possible": wf_possible,
            "steps": 7,
        }
        assumptions_snapshot: dict[str, object] = {
            "research_only": True,
            "auto_promotion_permitted": False,
            "auto_deployment_permitted": False,
            "live_trading_enabled": False,
            "exposure_policy": "1x long-only, cash-settled; no leverage or short selling",
            "ca_adjustment_provenance": ctx.ca_adjustment_provenance,
            "reproducibility_inputs": serialize_json_value(repro_seed_input),
        }

        exp_id, already_existed = create_or_get_pending_experiment(
            factory=factory,
            fallback_session=session,
            experiment_type="STRATEGY_EVALUATION",
            name=name,
            strategy_id=strategy_id,
            strategy_version=strategy_meta.version,
            dataset_id=ctx.dataset_id,
            dataset_version=ctx.dataset_version,
            dataset_checksum_sha256=ctx.dataset_checksum_sha256,
            timeframe=ctx.timeframe,
            random_seed=random_seed,
            config_json=config_snapshot,
            assumptions_json=assumptions_snapshot,
            warnings_json=[],
            progress_total=7,
            max_concurrent_jobs=self._settings.MAX_CONCURRENT_RESEARCH_JOBS,
            idempotency_key=idempotency_key,
            request_id=request_id,
            audit_service=self._audit,
        )

        if already_existed:
            with open_job_session(factory, session) as read_sess:
                exp_ex = read_sess.get(ResearchExperimentModel, exp_id)
                if exp_ex is None:
                    raise ResourceNotFoundError(f"Research experiment '{exp_id}' not found.")
                rep_ex = read_sess.execute(
                    select(StrategyEvaluationReportModel).where(
                        StrategyEvaluationReportModel.experiment_id == exp_id
                    )
                ).scalar_one_or_none()
                if factory is not None:
                    read_sess.expunge(exp_ex)
                    if rep_ex is not None:
                        read_sess.expunge(rep_ex)
                return exp_ex, rep_ex

        def _update_progress(step_idx: int) -> None:
            with open_job_session(factory, session) as psess:
                row = psess.get(ResearchExperimentModel, exp_id)
                if row is not None:
                    row.progress_completed = step_idx
                    psess.flush()

        def _execute_worker() -> None:
            cancelled = False
            all_warnings: list[str] = []
            try:
                with ResearchConcurrencyGuard(self._settings.MAX_CONCURRENT_RESEARCH_JOBS):
                    started = transition_pending_to_running(
                        factory=factory,
                        fallback_session=session,
                        experiment_id=exp_id,
                    )
                    if not started:
                        return

                    # Step 1: Deterministic historical baseline backtest
                    with open_job_session(factory, session) as step1_sess:
                        bt_run = self._engine.run_backtest(
                            step1_sess,
                            dataset_id=ctx.dataset_id,
                            strategy_id=strategy_id,
                            strategy_params=base_strat.params,
                            initial_capital=initial_capital,
                            slippage_bps=slippage_bps,
                            volume_impact_bps=volume_impact_bps,
                            max_participation_rate=max_participation_rate,
                            risk_config=eff_risk,
                            gap_policy=ctx.gap_policy,
                            fee_schedule_code=ctx.fee_schedule.schedule_id,
                            corporate_actions=ctx.corporate_actions,
                            start_timestamp=start_timestamp,
                            end_timestamp=end_timestamp,
                            request_id=f"{request_id}:bt",
                        )
                        bt_id = bt_run.id
                        bt_metrics = dict(bt_run.metrics)
                        bt_start = bt_run.start_timestamp
                        bt_end = bt_run.end_timestamp
                    _update_progress(1)

                    if is_experiment_cancelled(
                        factory=factory, fallback_session=session, experiment_id=exp_id
                    ):
                        cancelled = True

                    # Step 2: Walk-Forward Optimization & Strict OOS Validation
                    wf_exp_id: uuid.UUID | None = None
                    wf_summary: dict[str, object] = {"status": "Unavailable"}
                    wf_windows_count = 0
                    if not cancelled:
                        if wf_possible:
                            # Build candidate list if axes or explicit candidates supplied; else
                            # derive focused candidates from primary sensitivity axis
                            eff_wf_candidates = candidate_params_list
                            eff_wf_axes = list(candidate_axes)
                            if not eff_wf_candidates and not eff_wf_axes and numeric_params:
                                p_spec = next(
                                    p for p in strategy_meta.parameters if p.name == eff_sens_param
                                )
                                if p_spec.param_type in {"int", "decimal"}:
                                    eff_wf_axes = [
                                        ParameterAxisSpec(
                                            name=eff_sens_param,
                                            values=tuple(eff_sens_values[:5]),
                                        )
                                    ]
                            with open_job_session(factory, session) as step2_sess:
                                wf_exp, wf_wins = self._wf.run_walk_forward(
                                    step2_sess,
                                    name=f"{name} — Walk-Forward",
                                    dataset_id=ctx.dataset_id,
                                    strategy_id=strategy_id,
                                    window_mode=wf_window_mode,
                                    train_bars=tr_b,
                                    val_bars=va_b,
                                    test_bars=te_b,
                                    step_bars=st_b,
                                    purge_bars=wf_purge_bars,
                                    embargo_bars=wf_embargo_bars,
                                    warmup_bars=wf_warmup_bars,
                                    initial_capital=initial_capital,
                                    base_params=base_strat.params,
                                    candidate_params_list=eff_wf_candidates,
                                    axes=eff_wf_axes if eff_wf_axes else None,
                                    selection_objective=selection_objective,
                                    slippage_bps=slippage_bps,
                                    volume_impact_bps=volume_impact_bps,
                                    spread_bps=spread_bps,
                                    execution_delay_bars=execution_delay_bars,
                                    max_participation_rate=max_participation_rate,
                                    risk_config=eff_risk,
                                    gap_policy=ctx.gap_policy,
                                    fee_schedule_code=ctx.fee_schedule.schedule_id,
                                    corporate_actions=ctx.corporate_actions,
                                    start_timestamp=start_timestamp,
                                    end_timestamp=end_timestamp,
                                    random_seed=random_seed,
                                    enforce_non_overlapping_oos=True,
                                    execution_mode="SYNC",
                                    session_factory=None,
                                    request_id=f"{request_id}:wf",
                                    _internal_substep=True,
                                )
                                wf_exp_id = wf_exp.id
                                wf_windows_count = len(wf_wins)
                                wf_summary = dict(wf_exp.summary_json or {})
                                all_warnings.extend(list(wf_exp.warnings_json or []))
                        else:
                            all_warnings.append(
                                f"Walk-forward skipped/unavailable: dataset has {n_bars} bars "
                                f"(need >= {min_wf_bars} for train/val/oos slices)."
                            )
                            wf_summary = {
                                "status": "Unavailable",
                                "reason": (
                                    f"Insufficient bars ({n_bars} < {min_wf_bars}) for WF slices."
                                ),
                            }
                    _update_progress(2)

                    if is_experiment_cancelled(
                        factory=factory, fallback_session=session, experiment_id=exp_id
                    ):
                        cancelled = True

                    # Step 3 & 4: Monte Carlo + Bootstrap Resampling
                    mc_exp_id: uuid.UUID | None = None
                    mc_results: dict[str, object] = {}
                    boot_exp_id: uuid.UUID | None = None
                    boot_results: dict[str, object] = {}
                    if not cancelled:
                        with open_job_session(factory, session) as step3_sess:
                            mc_exp, mc_rob = self._rob.run_monte_carlo(
                                step3_sess,
                                name=f"{name} — Monte Carlo",
                                backtest_run_id=bt_id,
                                simulations=mc_simulations,
                                random_seed=random_seed,
                                ruin_drawdown_threshold_pct=ruin_drawdown_threshold_pct,
                                drawdown_limit_pct=drawdown_limit_pct,
                                resample_mode="BOTH",
                                block_size=block_size,
                                request_id=f"{request_id}:mc",
                                _internal_substep=True,
                            )
                            mc_exp_id = mc_exp.id
                            mc_results = dict(mc_rob.results_json)
                            all_warnings.extend(list(mc_exp.warnings_json or []))

                            boot_exp, boot_rob = self._rob.run_bootstrap(
                                step3_sess,
                                name=f"{name} — Bootstrap",
                                backtest_run_id=bt_id,
                                resamples=bootstrap_resamples,
                                block_size=block_size,
                                random_seed=random_seed,
                                request_id=f"{request_id}:boot",
                            )
                            boot_exp_id = boot_exp.id
                            boot_results = dict(boot_rob.results_json)
                            all_warnings.extend(list(boot_exp.warnings_json or []))
                    _update_progress(4)

                    if is_experiment_cancelled(
                        factory=factory, fallback_session=session, experiment_id=exp_id
                    ):
                        cancelled = True

                    # Step 5: Parameter Sensitivity (1D or 2D grid + neighbor/peak detection)
                    sens_exp_id: uuid.UUID | None = None
                    sens_results: dict[str, object] = {}
                    if not cancelled:
                        with open_job_session(factory, session) as step4_sess:
                            sens_exp, sens_rob = self._rob.run_sensitivity(
                                step4_sess,
                                name=f"{name} — Parameter Sensitivity",
                                dataset_id=ctx.dataset_id,
                                strategy_id=strategy_id,
                                base_params=base_strat.params,
                                parameter_name=eff_sens_param,
                                candidate_values=eff_sens_values,
                                secondary_parameter_name=sensitivity_secondary_param,
                                secondary_candidate_values=sensitivity_secondary_values,
                                objective=selection_objective,
                                evaluation_scope="FULL_DATASET",
                                initial_capital=initial_capital,
                                slippage_bps=slippage_bps,
                                gap_policy=ctx.gap_policy,
                                fee_schedule_code=ctx.fee_schedule.schedule_id,
                                corporate_actions=ctx.corporate_actions,
                                risk_config=eff_risk,
                                request_id=f"{request_id}:sens",
                                _internal_substep=True,
                            )
                            sens_exp_id = sens_exp.id
                            sens_results = dict(sens_rob.results_json)
                            all_warnings.extend(list(sens_exp.warnings_json or []))
                    _update_progress(5)

                    # Step 6: Statistical Overfitting Diagnostics & Market Regime Attribution
                    overfit_exp_id: uuid.UUID | None = None
                    overfit_results: dict[str, object] = {}
                    regime_exp_id: uuid.UUID | None = None
                    regime_results: dict[str, object] = {}
                    if not cancelled:
                        with open_job_session(factory, session) as step5_sess:
                            tested_cnt = int(
                                len(candidate_params_list)
                                if candidate_params_list
                                else max(1, len(eff_sens_values))
                            )
                            if wf_exp_id is not None:
                                tested_cnt = max(
                                    tested_cnt,
                                    int(str(wf_summary.get("unique_selected_param_sets", 1) or 1)),
                                )
                            of_exp, of_rob = self._rob.run_overfitting_diagnostics(
                                step5_sess,
                                name=f"{name} — Overfitting Diagnostics",
                                source_experiment_id=wf_exp_id,
                                backtest_run_id=bt_id,
                                num_trials_tested=tested_cnt,
                                strategy_params_count=len(numeric_params) or 1,
                                request_id=f"{request_id}:overfit",
                            )
                            overfit_exp_id = of_exp.id
                            overfit_results = dict(of_rob.results_json)
                            all_warnings.extend(list(of_exp.warnings_json or []))

                            reg_exp, reg_rob = self._regime.analyze_regimes(
                                step5_sess,
                                name=f"{name} — Market Regimes",
                                backtest_run_id=bt_id,
                                trend_window=trend_window,
                                vol_window=vol_window,
                                vol_lookback=vol_lookback,
                                gap_policy=ctx.gap_policy,
                                fee_schedule_code=ctx.fee_schedule.schedule_id,
                                corporate_actions=ctx.corporate_actions,
                                request_id=f"{request_id}:regime",
                                _internal_substep=True,
                            )
                            regime_exp_id = reg_exp.id
                            regime_results = dict(reg_rob.results_json)
                            all_warnings.extend(list(reg_exp.warnings_json or []))
                    _update_progress(6)

                    # Step 7: Execution Friction Sensitivity & Consolidated Assessment
                    exec_exp_id: uuid.UUID | None = None
                    exec_summary: dict[str, object] = {}
                    if not cancelled:
                        with open_job_session(factory, session) as step6_sess:
                            exec_exp = self._exec.run_execution_analysis(
                                step6_sess,
                                name=f"{name} — Execution Sensitivity",
                                dataset_id=ctx.dataset_id,
                                strategy_id=strategy_id,
                                strategy_params=base_strat.params,
                                slippage_bps_grid=execution_slippage_grid,
                                fee_multipliers=execution_fee_multipliers,
                                spread_bps_grid=(spread_bps,)
                                if spread_bps > ZERO
                                else (ZERO, Decimal("5")),
                                volume_impact_bps_grid=(volume_impact_bps,),
                                execution_delay_bars_grid=sorted({execution_delay_bars, 1}),
                                max_participation_rate=max_participation_rate,
                                initial_capital=initial_capital,
                                gap_policy=ctx.gap_policy,
                                fee_schedule_code=ctx.fee_schedule.schedule_id,
                                corporate_actions=ctx.corporate_actions,
                                risk_config=eff_risk,
                                request_id=f"{request_id}:exec",
                                _internal_substep=True,
                            )
                            exec_exp_id = exec_exp.id
                            exec_summary = dict(exec_exp.summary_json or {})
                            all_warnings.extend(list(exec_exp.warnings_json or []))

                        # Build documented non-arbitrary assessment scorecard
                        assessment, classification, assessment_warnings = self._build_assessment(
                            bt_metrics=bt_metrics,
                            n_bars=n_bars,
                            wf_summary=wf_summary,
                            wf_windows_count=wf_windows_count,
                            mc_results=mc_results,
                            sens_results=sens_results,
                            overfit_results=overfit_results,
                            regime_results=regime_results,
                            exec_summary=exec_summary,
                            drawdown_limit_pct=drawdown_limit_pct,
                        )
                        all_warnings.extend(assessment_warnings)
                        dedup_warnings = list(dict.fromkeys(all_warnings))

                        consolidated_report: dict[str, object] = {
                            "reproducibility_hash_sha256": repro_hash,
                            "robustness_classification": classification,
                            "governance_notice": (
                                "RESEARCH_ONLY: Consolidated evaluation informs human risk review; "
                                "high returns never auto-approve, deploy, or enable live trading."
                            ),
                            "baseline_backtest": {
                                "backtest_run_id": str(bt_id),
                                "metrics": serialize_metrics(bt_metrics),
                            },
                            "walk_forward": {
                                "experiment_id": str(wf_exp_id) if wf_exp_id else None,
                                "summary": wf_summary,
                            },
                            "monte_carlo": {
                                "experiment_id": str(mc_exp_id) if mc_exp_id else None,
                                "results": mc_results,
                            },
                            "bootstrap": {
                                "experiment_id": str(boot_exp_id) if boot_exp_id else None,
                                "results": boot_results,
                            },
                            "parameter_sensitivity": {
                                "experiment_id": str(sens_exp_id) if sens_exp_id else None,
                                "results": sens_results,
                            },
                            "overfitting_diagnostics": {
                                "experiment_id": str(overfit_exp_id) if overfit_exp_id else None,
                                "results": overfit_results,
                            },
                            "market_regimes": {
                                "experiment_id": str(regime_exp_id) if regime_exp_id else None,
                                "results": regime_results,
                            },
                            "execution_sensitivity": {
                                "experiment_id": str(exec_exp_id) if exec_exp_id else None,
                                "summary": exec_summary,
                            },
                            "assessment_criteria": assessment,
                        }

                        now_utc = datetime.now(UTC)
                        with open_job_session(factory, session) as fin_sess:
                            rep_row = StrategyEvaluationReportModel(
                                experiment_id=exp_id,
                                baseline_backtest_run_id=bt_id,
                                walk_forward_experiment_id=wf_exp_id,
                                monte_carlo_experiment_id=mc_exp_id,
                                bootstrap_experiment_id=boot_exp_id,
                                sensitivity_experiment_id=sens_exp_id,
                                overfitting_experiment_id=overfit_exp_id,
                                regime_experiment_id=regime_exp_id,
                                execution_experiment_id=exec_exp_id,
                                strategy_id=strategy_id,
                                strategy_version=strategy_meta.version,
                                dataset_id=ctx.dataset_id,
                                dataset_version=ctx.dataset_version,
                                dataset_checksum_sha256=ctx.dataset_checksum_sha256,
                                timeframe=ctx.timeframe,
                                random_seed=random_seed,
                                start_timestamp=bt_start,
                                end_timestamp=bt_end,
                                robustness_classification=classification,
                                report_json=consolidated_report,
                                assumptions_json=assumptions_snapshot,
                                warnings_json=dedup_warnings,
                                reproducibility_hash_sha256=repro_hash,
                                created_at=now_utc,
                            )
                            fin_sess.add(rep_row)
                            exp_fin = fin_sess.get(ResearchExperimentModel, exp_id)
                            if exp_fin is not None:
                                exp_fin.status = "COMPLETED"
                                exp_fin.progress_completed = 7
                                exp_fin.completed_at = now_utc
                                exp_fin.warnings_json = dedup_warnings
                                exp_fin.summary_json = {
                                    "evaluation_report_id": str(rep_row.id),
                                    "robustness_classification": classification,
                                    "reproducibility_hash_sha256": repro_hash,
                                    "baseline_backtest_run_id": str(bt_id),
                                    "baseline_return_pct": str(
                                        bt_metrics.get("total_return_pct", "Unavailable")
                                    ),
                                    "baseline_sharpe": str(
                                        bt_metrics.get("sharpe_ratio", "Unavailable")
                                    ),
                                    "baseline_max_drawdown_pct": str(
                                        bt_metrics.get("max_drawdown_pct", "Unavailable")
                                    ),
                                    "wf_oos_return_pct": str(
                                        wf_summary.get("oos_compounded_return_pct", "Unavailable")
                                    ),
                                    "plateau_classification": str(
                                        sens_results.get("plateau_classification", "Unavailable")
                                    ),
                                    "overfitting_warning": bool(
                                        overfit_results.get("overfitting_warning_triggered", False)
                                    ),
                                    "single_regime_dependency": bool(
                                        regime_results.get(
                                            "single_regime_dependency_warning", False
                                        )
                                    ),
                                }
                            self._audit.record(
                                fin_sess,
                                request_id=request_id,
                                event_type="STRATEGY_EVALUATION_COMPLETED",
                                entity_type="research_experiment",
                                entity_id=str(exp_id),
                                actor="strategy_evaluation_service",
                                payload={
                                    "classification": classification,
                                    "reproducibility_hash": repro_hash,
                                },
                                occurred_at=now_utc,
                            )
                    else:
                        with open_job_session(factory, session) as can_sess:
                            exp_can = can_sess.get(ResearchExperimentModel, exp_id)
                            if exp_can is not None:
                                exp_can.status = "CANCELLED"
                                exp_can.completed_at = datetime.now(UTC)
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
                return exp_pending, None

        register_active_worker(exp_id)
        try:
            _execute_worker()
        finally:
            unregister_active_worker(exp_id)

        with open_job_session(factory, session) as out_sess:
            exp_out = out_sess.get(ResearchExperimentModel, exp_id)
            if exp_out is None:
                raise ResourceNotFoundError(f"Research experiment '{exp_id}' not found.")
            rep_out = out_sess.execute(
                select(StrategyEvaluationReportModel).where(
                    StrategyEvaluationReportModel.experiment_id == exp_id
                )
            ).scalar_one_or_none()
            if factory is not None:
                out_sess.expunge(exp_out)
                if rep_out is not None:
                    out_sess.expunge(rep_out)
            return exp_out, rep_out

    def _build_assessment(
        self,
        *,
        bt_metrics: dict[str, object],
        n_bars: int,
        wf_summary: dict[str, object],
        wf_windows_count: int,
        mc_results: dict[str, object],
        sens_results: dict[str, object],
        overfit_results: dict[str, object],
        regime_results: dict[str, object],
        exec_summary: dict[str, object],
        drawdown_limit_pct: Decimal,
    ) -> tuple[list[dict[str, object]], str, list[str]]:
        """Build documented evidence criteria; high IS return never bypasses robustness gates."""
        criteria: list[dict[str, object]] = []
        notes: list[str] = []

        bt_trades = int(str(bt_metrics.get("number_of_trades", 0) or 0))
        bt_ret = _safe_float(bt_metrics.get("total_return_pct"))
        bt_dd = _safe_float(bt_metrics.get("max_drawdown_pct"))

        # 1. Sample sufficiency (empirical power & CLT SE width)
        raw_s_diag = overfit_results.get("sample_size_diagnostics")
        sample_diag = dict(raw_s_diag) if isinstance(raw_s_diag, dict) else {}
        tier = str(sample_diag.get("sample_sufficiency_tier", "INSUFFICIENT"))
        if bt_trades >= 30 and n_bars >= 120:
            s_status = "PASS"
        elif bt_trades >= 10 and n_bars >= 40:
            s_status = "WARNING"
        else:
            s_status = "FAIL"
        criteria.append(
            {
                "criterion": "sample_sufficiency",
                "status": s_status,
                "observed": f"trades={bt_trades}, bars={n_bars}, tier={tier}",
                "basis": "Minimum 30 closed trades & 120 bars for stable ratio SE (CLT).",
            }
        )

        # 2. Walk-forward OOS consistency
        if wf_windows_count == 0:
            wf_status = "UNAVAILABLE"
            wf_obs = str(wf_summary.get("reason", "Insufficient dataset length for walk-forward."))
        else:
            wf_oos_ret = _safe_float(wf_summary.get("oos_compounded_return_pct"))
            wf_pos_win = int(str(wf_summary.get("positive_oos_windows", 0) or 0))
            if wf_oos_ret is not None and wf_oos_ret > 0.0 and wf_pos_win > 0:
                wf_status = "PASS"
            elif wf_oos_ret is not None and wf_oos_ret > -5.0:
                wf_status = "WARNING"
            else:
                wf_status = "FAIL"
            wf_obs = (
                f"windows={wf_windows_count}, positive={wf_pos_win}, "
                f"oos_comp_return_pct={wf_summary.get('oos_compounded_return_pct')}, "
                f"param_stability={wf_summary.get('parameter_stability_ratio')}"
            )
        criteria.append(
            {
                "criterion": "walk_forward_oos_consistency",
                "status": wf_status,
                "observed": wf_obs,
                "basis": (
                    "Unseen OOS slices must hold net positive compounded return across >=2 windows."
                ),
            }
        )

        # 3. Overfitting & profit concentration
        of_warn = bool(overfit_results.get("overfitting_warning_triggered", False))
        raw_p_conc = overfit_results.get("profit_concentration")
        p_conc = dict(raw_p_conc) if isinstance(raw_p_conc, dict) else {}
        turns_neg_1 = bool(p_conc.get("strategy_turns_unprofitable_without_top_1", False))
        of_status = "FAIL" if (of_warn or turns_neg_1) else "PASS"
        criteria.append(
            {
                "criterion": "overfitting_and_profit_concentration",
                "status": of_status,
                "observed": (
                    f"decay_pct={overfit_results.get('is_vs_oos_decay_pct')}, "
                    f"top1_share_pct={p_conc.get('top_1_trade_profit_share_pct', 'Unavailable')}, "
                    f"overfit_warning={of_warn}"
                ),
                "basis": (
                    "IS->OOS decay <= 50%, CSCV PBO <= 0.50 (when valid), and non-reliance on "
                    "a single outlier trade."
                ),
            }
        )

        # 4. Parameter plateau stability vs isolated peak
        iso_peak = bool(sens_results.get("isolated_peak_detected", False))
        fragile = bool(sens_results.get("fragile", False))
        plateau_cls = str(sens_results.get("plateau_classification", "Unavailable"))
        p_status = "FAIL" if iso_peak else ("WARNING" if fragile else "PASS")
        criteria.append(
            {
                "criterion": "parameter_plateau_stability",
                "status": p_status,
                "observed": (
                    f"classification={plateau_cls}, isolated_peak={iso_peak}, "
                    f"pos_frac={sens_results.get('positive_fraction')}"
                ),
                "basis": (
                    "Adjacent parameter neighbors retain >= 50% of local score without cliff drops."
                ),
            }
        )

        # 5. Monte Carlo tail risk & drawdown breach limit
        raw_ret_sim = mc_results.get("return_simulation")
        ret_sim = dict(raw_ret_sim) if isinstance(raw_ret_sim, dict) else {}
        raw_tr_sim = mc_results.get("trade_simulation")
        tr_sim = dict(raw_tr_sim) if isinstance(raw_tr_sim, dict) else {}
        sim_src = tr_sim if tr_sim.get("status") == "COMPUTED" else ret_sim
        if sim_src.get("status") != "COMPUTED":
            mc_status = "UNAVAILABLE"
            mc_obs = "Monte Carlo unavailable due to small sample size."
        else:
            ruin_p = _safe_float(sim_src.get("risk_of_ruin_probability")) or 0.0
            raw_tail = sim_src.get("tail_risk")
            tail_d = dict(raw_tail) if isinstance(raw_tail, dict) else {}
            breach_p = _safe_float(tail_d.get("probability_drawdown_limit_breach")) or 0.0
            mc_status = "FAIL" if ruin_p > 0.25 else ("WARNING" if breach_p > 0.50 else "PASS")
            mc_obs = (
                f"ruin_prob={ruin_p:.2f}, dd_limit_breach_prob={breach_p:.2f}, "
                f"ES95_ret_pct={tail_d.get('expected_shortfall_95_return_pct')}"
            )
        criteria.append(
            {
                "criterion": "monte_carlo_tail_risk",
                "status": mc_status,
                "observed": mc_obs,
                "basis": "Resampled risk-of-ruin <= 0.25 & drawdown-limit breach risk < 0.50.",
            }
        )

        # 6. Historical drawdown bound
        dd_lim_f = float(drawdown_limit_pct)
        if bt_dd is None:
            dd_status = "UNAVAILABLE"
        elif bt_dd > dd_lim_f:
            dd_status = "FAIL"
        elif bt_dd > (dd_lim_f * 0.80):
            dd_status = "WARNING"
        else:
            dd_status = "PASS"
        criteria.append(
            {
                "criterion": "drawdown_risk_budget",
                "status": dd_status,
                "observed": f"max_drawdown_pct={bt_dd}, limit_pct={dd_lim_f}",
                "basis": f"Observed drawdown bounded within configured {dd_lim_f:.1f}% limit.",
            }
        )

        # 7. Execution friction resilience
        raw_scenarios = exec_summary.get("scenarios")
        scenarios = list(raw_scenarios) if isinstance(raw_scenarios, list) else []
        pos_cost = 0
        for sc in scenarios:
            if isinstance(sc, dict):
                raw_m_sc = sc.get("metrics")
                m_sc = dict(raw_m_sc) if isinstance(raw_m_sc, dict) else {}
                r_sc = _safe_float(m_sc.get("total_return_pct"))
                if r_sc is not None and r_sc > 0.0:
                    pos_cost += 1
        if not scenarios:
            ex_status = "UNAVAILABLE"
        elif pos_cost == len(scenarios):
            ex_status = "PASS"
        elif pos_cost > 0:
            ex_status = "WARNING"
        else:
            ex_status = "FAIL"
        criteria.append(
            {
                "criterion": "execution_cost_resilience",
                "status": ex_status,
                "observed": f"profitable_scenarios={pos_cost}/{len(scenarios)}",
                "basis": "Edge should survive conservative slippage, fee multipliers, and delay.",
            }
        )

        # 8. Market regime balance
        reg_dep = bool(regime_results.get("single_regime_dependency_warning", False))
        reg_status = "WARNING" if reg_dep else "PASS"
        criteria.append(
            {
                "criterion": "market_regime_balance",
                "status": reg_status,
                "observed": (
                    f"single_regime_dependency={reg_dep}, "
                    f"dominant={regime_results.get('dominant_profit_regime')}"
                ),
                "basis": "Profits must not rely disproportionately (>75%) on one minority regime.",
            }
        )

        # Aggregate classification (high historical return NEVER overrides failures/insufficiency)
        statuses = [str(c["status"]) for c in criteria]
        non_sample_failures = [
            c for c in criteria if c["status"] == "FAIL" and c["criterion"] != "sample_sufficiency"
        ]
        if non_sample_failures:
            classification = "FRAGILE_OVERFIT_RISK"
            if bt_ret is not None and bt_ret > 10.0:
                notes.append(
                    f"High baseline historical return ({bt_ret:.2f}%) did NOT qualify strategy as "
                    "robust because one or more robustness, OOS, cost, or peak checks failed."
                )
        elif s_status == "FAIL" or any(s == "UNAVAILABLE" for s in statuses):
            classification = "INSUFFICIENT_EVIDENCE"
            if bt_ret is not None and bt_ret > 10.0:
                notes.append(
                    f"High baseline historical return ({bt_ret:.2f}%) is classified as "
                    "INSUFFICIENT_EVIDENCE because sample size or downstream checks are incomplete."
                )
        elif any(s == "WARNING" for s in statuses):
            classification = "MODERATE_CAUTION"
        else:
            classification = "ROBUST_EVIDENCE"

        return criteria, classification, notes

    def compare_evaluations(
        self,
        session: Session,
        *,
        evaluation_ids: Sequence[uuid.UUID],
    ) -> dict[str, object]:
        """Compare 2 to 10 consolidated strategy evaluations side-by-side."""
        if len(evaluation_ids) < 2 or len(evaluation_ids) > 10:
            raise DomainValidationError("Supply between 2 and 10 evaluation_ids to compare.")
        if len(set(evaluation_ids)) != len(evaluation_ids):
            raise DomainValidationError("Duplicate evaluation_ids are not permitted.")

        rows: list[StrategyEvaluationReportModel] = []
        for eid in evaluation_ids:
            rep = session.execute(
                select(StrategyEvaluationReportModel).where(
                    (StrategyEvaluationReportModel.id == eid)
                    | (StrategyEvaluationReportModel.experiment_id == eid)
                )
            ).scalar_one_or_none()
            if rep is None:
                raise ResourceNotFoundError(f"Strategy evaluation '{eid}' not found.")
            rows.append(rep)

        datasets = {str(r.dataset_checksum_sha256) for r in rows}
        timeframes = {r.timeframe for r in rows}
        assumptions_matched = len(datasets) == 1 and len(timeframes) == 1
        warnings: list[str] = []
        if not assumptions_matched:
            warnings.append(
                "Compared evaluations span different dataset checksums or timeframes; interpret "
                "cross-run rankings cautiously."
            )

        def _subdict(parent: dict[str, object], k1: str, k2: str) -> dict[str, object]:
            p1 = parent.get(k1)
            if not isinstance(p1, dict):
                return {}
            p2 = p1.get(k2)
            return dict(p2) if isinstance(p2, dict) else {}

        items: list[dict[str, object]] = []
        for r in rows:
            rep_j = dict(r.report_json or {})
            bt_m = _subdict(rep_j, "baseline_backtest", "metrics")
            wf_s = _subdict(rep_j, "walk_forward", "summary")
            sens_r = _subdict(rep_j, "parameter_sensitivity", "results")
            of_r = _subdict(rep_j, "overfitting_diagnostics", "results")
            reg_r = _subdict(rep_j, "market_regimes", "results")
            mc_r = _subdict(rep_j, "monte_carlo", "results")
            mc_tr = _subdict(mc_r, "trade_simulation", "tail_risk")
            mc_ret = _subdict(mc_r, "return_simulation", "tail_risk")
            raw_tr_obj = mc_r.get("trade_simulation")
            tr_status = raw_tr_obj.get("status") if isinstance(raw_tr_obj, dict) else None
            mc_tail = mc_tr if tr_status == "COMPUTED" else mc_ret
            items.append(
                {
                    "evaluation_id": str(r.id),
                    "experiment_id": str(r.experiment_id),
                    "strategy_id": r.strategy_id,
                    "strategy_version": r.strategy_version,
                    "dataset_id": str(r.dataset_id),
                    "timeframe": r.timeframe,
                    "robustness_classification": r.robustness_classification,
                    "reproducibility_hash_sha256": r.reproducibility_hash_sha256,
                    "baseline_return_pct": bt_m.get("total_return_pct", "Unavailable"),
                    "baseline_sharpe": bt_m.get("sharpe_ratio", "Unavailable"),
                    "baseline_max_drawdown_pct": bt_m.get("max_drawdown_pct", "Unavailable"),
                    "wf_oos_return_pct": wf_s.get("oos_compounded_return_pct", "Unavailable"),
                    "wf_parameter_stability": wf_s.get("parameter_stability_ratio", "Unavailable"),
                    "plateau_classification": sens_r.get("plateau_classification", "Unavailable"),
                    "isolated_peak_detected": sens_r.get("isolated_peak_detected", False),
                    "overfitting_warning": of_r.get("overfitting_warning_triggered", False),
                    "mc_es95_return_pct": mc_tail.get(
                        "expected_shortfall_95_return_pct", "Unavailable"
                    ),
                    "single_regime_dependency": reg_r.get(
                        "single_regime_dependency_warning", False
                    ),
                    "created_at": r.created_at.isoformat(),
                }
            )
        return {
            "assumptions_matched": assumptions_matched,
            "warnings": warnings,
            "evaluations": items,
        }
