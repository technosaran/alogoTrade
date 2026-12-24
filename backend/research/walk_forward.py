"""Phase 5 chronological walk-forward validation engine with zero future leakage."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
import uuid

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
from backend.core.exceptions import DomainValidationError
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
from backend.storage.models.phase5_research import ResearchExperimentModel, WalkForwardWindowModel
from backend.strategies.registry import StrategyRegistry


@dataclass(frozen=True)
class WalkForwardSliceIndices:
    """Strict non-overlapping bar index boundaries for a single walk-forward window."""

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

        # Strict chronological isolation assertion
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
    """Executes chronological walk-forward validation and persists window-level results."""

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
        random_seed: int | None = None,
        idempotency_key: str | None = None,
        request_id: str = "walk-forward",
    ) -> tuple[ResearchExperimentModel, list[WalkForwardWindowModel]]:
        """Run strict zero-leakage chronological walk-forward validation."""
        if warmup_bars < 0:
            raise DomainValidationError("warmup_bars must be non-negative.")
        clean_obj = selection_objective.strip().upper()
        if clean_obj not in OBJECTIVE_METRICS:
            raise DomainValidationError(f"Unsupported selection_objective '{selection_objective}'.")

        if idempotency_key:
            existing = session.execute(
                select(ResearchExperimentModel).where(
                    ResearchExperimentModel.idempotency_key == idempotency_key
                )
            ).scalar_one_or_none()
            if existing is not None:
                windows = list(
                    session.execute(
                        select(WalkForwardWindowModel)
                        .where(WalkForwardWindowModel.experiment_id == existing.id)
                        .order_by(WalkForwardWindowModel.window_index.asc())
                    )
                    .scalars()
                    .all()
                )
                return existing, windows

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
        candidates: list[dict[str, object]]
        if candidate_params_list:
            if len(candidate_params_list) > self._settings.MAX_OPTIMIZATION_TRIALS_CAP:
                raise DomainValidationError(
                    f"candidate_params_list length ({len(candidate_params_list)}) exceeds "
                    f"cap ({self._settings.MAX_OPTIMIZATION_TRIALS_CAP})."
                )
            candidates = []
            for cand in candidate_params_list:
                inst = StrategyRegistry.create(strategy_id, params=dict(cand))
                inst.validate_compatibility(ctx.spec, ctx.dataset.timeframe)
                candidates.append(dict(inst.params))
        else:
            inst = StrategyRegistry.create(
                strategy_id, params=dict(base_params) if base_params else None
            )
            inst.validate_compatibility(ctx.spec, ctx.dataset.timeframe)
            candidates = [dict(inst.params)]

        slices = build_walk_forward_slices(
            total_bars=len(ctx.bars),
            window_mode=window_mode,
            train_bars=train_bars,
            val_bars=val_bars,
            test_bars=test_bars,
            step_bars=step_bars,
            purge_bars=purge_bars,
            embargo_bars=embargo_bars,
        )

        warnings: list[str] = []
        if train_bars < 20 or val_bars < 10 or test_bars < 5:
            warnings.append(
                "Short walk-forward window lengths may produce noisy metrics or unavailable ratios."
            )
        if ctx.dataset.missing_bars_count > 0:
            warnings.append(
                f"Dataset has {ctx.dataset.missing_bars_count} missing bars permitted via "
                f"gap_policy='{ctx.gap_policy}'."
            )
        if ctx.fee_schedule.is_estimate:
            warnings.append(
                f"Fee schedule '{ctx.fee_schedule.schedule_id}' uses research estimates."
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
            "warmup_policy": (
                "Strictly causal prior bars [max(0, split_start - warmup_bars) : split_start] "
                "warm indicators only; zero trades/metrics occur outside "
                "[split_start : split_end], and OOS test data is never visible during selection."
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
        config_snapshot = {
            "name": name,
            "candidate_count": len(candidates),
            "candidates": serialize_json_value(candidates),
            "initial_capital": format_decimal(initial_capital),
            "risk_config": (risk_config or BacktestRiskConfig()).to_json_dict(
                (risk_config or BacktestRiskConfig()).validate(initial_capital)
            ),
        }

        now_utc = datetime.now(UTC)
        experiment = ResearchExperimentModel(
            experiment_type="WALK_FORWARD",
            name=name.strip(),
            status="RUNNING",
            strategy_id=strategy_meta.strategy_id,
            strategy_version=strategy_meta.version,
            dataset_id=ctx.dataset.id,
            dataset_version=ctx.dataset.version,
            dataset_checksum_sha256=ctx.dataset.checksum_sha256,
            timeframe=ctx.dataset.timeframe,
            random_seed=random_seed,
            config_json=config_snapshot,
            assumptions_json=assumptions,
            warnings_json=warnings,
            progress_completed=0,
            progress_total=len(slices),
            idempotency_key=idempotency_key,
            started_at=now_utc,
            created_at=now_utc,
        )
        session.add(experiment)
        session.flush()

        window_models: list[WalkForwardWindowModel] = []
        oos_compounded_equity = round_money(initial_capital)
        total_oos_trades = 0
        chosen_hashes: list[str] = []
        val_sharpes: list[Decimal] = []
        oos_sharpes: list[Decimal] = []
        val_returns: list[Decimal] = []
        oos_returns: list[Decimal] = []

        with ResearchConcurrencyGuard(self._settings.MAX_CONCURRENT_RESEARCH_JOBS):
            try:
                for sl in slices:
                    # Strictly select parameters using ONLY train & validation slices.
                    best_cand = candidates[0]
                    best_val_score: Decimal | None = None
                    best_train_score: Decimal | None = None
                    best_train_metrics: dict[str, object] = {}
                    best_val_metrics: dict[str, object] = {}

                    for cand in candidates:
                        train_slice = ctx.bars[sl.train_start : sl.train_end + 1]
                        train_sim = self._engine.simulate_in_memory(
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
                        val_ctx_start = max(0, sl.val_start - warmup_bars)
                        val_slice = ctx.bars[val_ctx_start : sl.val_end + 1]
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
                            eval_start_bar_index=sl.val_start - val_ctx_start,
                        )
                        val_score = extract_objective_score(val_sim.metrics, clean_obj)
                        train_score = extract_objective_score(train_sim.metrics, clean_obj)
                        # Fallback to NET_RETURN_PCT if ratio is unavailable in short slice
                        eff_val = (
                            val_score
                            if val_score is not None
                            else extract_objective_score(val_sim.metrics, "NET_RETURN_PCT")
                        )
                        eff_train = (
                            train_score
                            if train_score is not None
                            else extract_objective_score(train_sim.metrics, "NET_RETURN_PCT")
                        )
                        better = False
                        if best_val_score is None and eff_val is not None:
                            better = True
                        elif (
                            eff_val is not None
                            and best_val_score is not None
                            and (
                                eff_val > best_val_score
                                or (
                                    eff_val == best_val_score
                                    and eff_train is not None
                                    and (best_train_score is None or eff_train > best_train_score)
                                )
                            )
                        ):
                            better = True

                        if better or not best_val_metrics:
                            best_cand = cand
                            best_val_score = eff_val
                            best_train_score = eff_train
                            best_train_metrics = serialize_metrics(train_sim.metrics)
                            best_val_metrics = serialize_metrics(val_sim.metrics)

                    # Evaluate selected parameters ONCE on the isolated OOS window.
                    oos_ctx_start = max(0, sl.oos_start - warmup_bars)
                    oos_slice = ctx.bars[oos_ctx_start : sl.oos_end + 1]
                    oos_sim = self._engine.simulate_in_memory(
                        spec=ctx.spec,
                        timeframe=ctx.dataset.timeframe,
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
                        dataset_checksum_sha256=ctx.dataset.checksum_sha256,
                        dataset_status=ctx.dataset.status,
                        eval_start_bar_index=sl.oos_start - oos_ctx_start,
                    )
                    oos_metrics_ser = serialize_metrics(oos_sim.metrics)
                    oos_final = oos_sim.final_equity
                    oos_ret_pct = oos_sim.metrics.get("total_return_pct")
                    oos_ret_dec = Decimal(str(oos_ret_pct)) if oos_ret_pct is not None else None
                    if oos_ret_dec is not None:
                        oos_compounded_equity = round_money(
                            oos_compounded_equity * (Decimal("1") + (oos_ret_dec / Decimal("100")))
                        )
                        oos_returns.append(oos_ret_dec)
                    val_ret_raw = best_val_metrics.get("total_return_pct")
                    if val_ret_raw is not None:
                        val_returns.append(Decimal(str(val_ret_raw)))
                    val_sh_raw = best_val_metrics.get("sharpe_ratio")
                    if val_sh_raw is not None:
                        val_sharpes.append(Decimal(str(val_sh_raw)))
                    oos_sh_raw = oos_sim.metrics.get("sharpe_ratio")
                    if oos_sh_raw is not None:
                        oos_sharpes.append(Decimal(str(oos_sh_raw)))

                    total_oos_trades += len(oos_sim.trades)
                    chosen_hashes.append(canonical_params_hash(best_cand))

                    insufficient = (
                        len(oos_sim.trades) == 0 and oos_sim.metrics.get("sharpe_ratio") is None
                    )
                    win_model = WalkForwardWindowModel(
                        experiment_id=experiment.id,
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
                    session.add(win_model)
                    window_models.append(win_model)
                    experiment.progress_completed = sl.window_index + 1
                    session.flush()

                compounded_ret_pct = round_money(
                    ((oos_compounded_equity - initial_capital) / initial_capital) * Decimal("100")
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
                positive_oos_windows = sum(1 for r in oos_returns if r > ZERO)
                unique_param_sets = len(set(chosen_hashes))
                param_stability_ratio = (
                    round_money(
                        Decimal("1") - (Decimal(unique_param_sets - 1) / Decimal(len(slices)))
                    )
                    if len(slices) > 1
                    else Decimal("1.00")
                )

                experiment.status = "COMPLETED"
                experiment.completed_at = datetime.now(UTC)
                experiment.summary_json = {
                    "windows_count": len(window_models),
                    "positive_oos_windows": positive_oos_windows,
                    "oos_compounded_final_equity": format_decimal(oos_compounded_equity),
                    "oos_compounded_return_pct": format_decimal(compounded_ret_pct),
                    "total_oos_trades": total_oos_trades,
                    "mean_val_return_pct": format_decimal(mean_val_ret)
                    if mean_val_ret is not None
                    else "Unavailable",
                    "mean_oos_return_pct": format_decimal(mean_oos_ret)
                    if mean_oos_ret is not None
                    else "Unavailable",
                    "mean_val_sharpe": format_decimal(mean_val_sh)
                    if mean_val_sh is not None
                    else "Unavailable",
                    "mean_oos_sharpe": format_decimal(mean_oos_sh)
                    if mean_oos_sh is not None
                    else "Unavailable",
                    "unique_selected_param_sets": unique_param_sets,
                    "parameter_stability_ratio": format_decimal(param_stability_ratio),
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
            event_type="RESEARCH_WALK_FORWARD_COMPLETED",
            entity_type="research_experiment",
            entity_id=str(experiment.id),
            actor="walk_forward_service",
            payload={
                "strategy_id": strategy_id,
                "dataset_id": str(ctx.dataset.id),
                "windows_count": len(window_models),
                "selection_used_oos": False,
            },
            occurred_at=datetime.now(UTC),
        )
        return experiment, window_models
