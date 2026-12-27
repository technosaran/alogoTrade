"""Phase 9 integrations linking portfolio risk with backtests, paper, WFO, MC, & regimes."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
import math
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.config import Settings
from backend.core.exceptions import ResourceNotFoundError
from backend.core.money import ZERO
from backend.risk.advanced_metrics import (
    AdvancedRiskMetricsService,
    compute_risk_metrics_from_equity_series,
)
from backend.risk.attribution import RiskAttributionService
from backend.risk.correlation import CorrelationDiversificationService
from backend.risk.limits import PortfolioRiskLimitService
from backend.risk.portfolio_intelligence import PortfolioIntelligenceService
from backend.risk.scenarios import StressScenarioService
from backend.storage.models.instruments import InstrumentModel
from backend.storage.models.market_data import DataQualityEventModel, OhlcvBarModel
from backend.storage.models.orders_and_audit import RiskPolicyModel
from backend.storage.models.paper_trading import PaperTradingSessionModel
from backend.storage.models.phase5_research import (
    ResearchExperimentModel,
    RobustnessResultModel,
    WalkForwardWindowModel,
)
from backend.storage.models.portfolio import PortfolioAccountModel
from backend.storage.models.research import BacktestEquityPointModel, BacktestRunModel


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


class PortfolioRiskIntegrationService:
    """Connects Phase 9 portfolio intelligence & risk across existing Phase 0-8 engines."""

    def __init__(self, *, settings: Settings) -> None:
        self._settings = settings
        self._intel = PortfolioIntelligenceService(settings=settings)
        self._metrics = AdvancedRiskMetricsService(settings=settings)
        self._corr = CorrelationDiversificationService(settings=settings)
        self._limits = PortfolioRiskLimitService(settings=settings)
        self._scenarios = StressScenarioService(settings=settings)
        self._attr = RiskAttributionService(settings=settings)

    def evaluate_backtest_risk_profile(
        self,
        session: Session,
        backtest_run_id: uuid.UUID,
        *,
        confidence_level: Decimal = Decimal("0.95"),
        rolling_window: int = 20,
        benchmark_instrument_id: uuid.UUID | None = None,
    ) -> dict[str, object]:
        """Compute Phase 9 VaR, CVaR, downside deviation & duration on a persisted backtest."""
        run = session.get(BacktestRunModel, backtest_run_id)
        if run is None:
            raise ResourceNotFoundError(f"Backtest run '{backtest_run_id}' not found.")
        inst = session.get(InstrumentModel, run.instrument_id)
        eq_points = list(
            session.execute(
                select(BacktestEquityPointModel)
                .where(BacktestEquityPointModel.backtest_run_id == run.id)
                .order_by(BacktestEquityPointModel.bar_index.asc())
            )
            .scalars()
            .all()
        )
        timestamps = [_ensure_utc(p.bar_timestamp) for p in eq_points]
        equities = [float(p.equity) for p in eq_points]
        max_ts = timestamps[-1] if timestamps else _ensure_utc(run.created_at)

        bench_rets: dict[datetime, float] | None = None
        bench_sym: str | None = None
        bench_err: str | None = None
        if benchmark_instrument_id is not None:
            b_inst = session.get(InstrumentModel, benchmark_instrument_id)
            if b_inst is None:
                raise ResourceNotFoundError(
                    f"Benchmark instrument '{benchmark_instrument_id}' not found."
                )
            bench_sym = f"{b_inst.exchange}:{b_inst.symbol}"
            if inst is not None and b_inst.currency.upper() != inst.currency.upper():
                bench_err = (
                    f"Benchmark currency '{b_inst.currency}' mismatches strategy instrument "
                    f"currency '{inst.currency}'."
                )
            else:
                b_bars = list(
                    session.execute(
                        select(OhlcvBarModel)
                        .where(
                            OhlcvBarModel.instrument_id == b_inst.id,
                            OhlcvBarModel.timeframe == run.timeframe,
                            OhlcvBarModel.bar_timestamp <= max_ts,
                        )
                        .order_by(OhlcvBarModel.bar_timestamp.asc())
                    )
                    .scalars()
                    .all()
                )
                bench_rets = {}
                for idx in range(1, len(b_bars)):
                    p0 = float(b_bars[idx - 1].close)
                    p1 = float(b_bars[idx].close)
                    if p0 > 0 and p1 > 0:
                        ret = (p1 - p0) / p0
                        if math.isfinite(ret):
                            bench_rets[_ensure_utc(b_bars[idx].bar_timestamp)] = ret

        risk_data = compute_risk_metrics_from_equity_series(
            timestamps=timestamps,
            equities=equities,
            timeframe=run.timeframe,
            session_minutes_per_day=run.session_minutes_per_day,
            confidence_level=confidence_level,
            risk_free_rate=run.risk_free_rate,
            rolling_window=rolling_window,
            benchmark_returns_by_ts=bench_rets,
            benchmark_symbol=bench_sym,
            benchmark_incompatible_reason=bench_err,
        )
        return {
            "backtest_run_id": str(run.id),
            "strategy_id": run.strategy_id,
            "instrument_symbol": f"{inst.exchange}:{inst.symbol}" if inst is not None else None,
            "currency": inst.currency if inst is not None else None,
            "risk_metrics": risk_data,
        }

    def build_integrated_overview(
        self,
        session: Session,
        account_id: uuid.UUID,
        *,
        as_of_utc: datetime | None = None,
        lookback_bars: int = 90,
        confidence_level: Decimal = Decimal("0.95"),
        risk_free_rate: Decimal = ZERO,
        benchmark_instrument_id: uuid.UUID | None = None,
    ) -> dict[str, object]:
        """Build consolidated read-only portfolio intelligence, risk, research & market context."""
        eval_now = _ensure_utc(as_of_utc) if as_of_utc is not None else datetime.now(UTC)
        account = session.get(PortfolioAccountModel, account_id)
        if account is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")

        intel = self._intel.analyze_portfolio(session, account_id, as_of_utc=eval_now)
        metrics = self._metrics.evaluate_account_risk_metrics(
            session,
            account_id,
            as_of_utc=eval_now,
            lookback_bars=lookback_bars,
            confidence_level=confidence_level,
            risk_free_rate=risk_free_rate,
            benchmark_instrument_id=benchmark_instrument_id,
        )
        correlation = self._corr.analyze_portfolio_correlations(
            session,
            account_id,
            as_of_utc=eval_now,
            lookback_bars=lookback_bars,
        )
        limit_eval = self._limits.evaluate_limits(
            session,
            account_id,
            as_of_utc=eval_now,
            persist_breaches=False,
        )
        attribution = self._attr.analyze_attribution(
            session,
            account_id,
            as_of_utc=eval_now,
            lookback_bars=lookback_bars,
        )
        breaches = self._limits.list_breaches(session, account_id, limit=25)
        scenarios = self._scenarios.list_scenario_runs(session, account_id, limit=15)
        snapshots = self._limits.list_risk_snapshots(session, account_id, limit=15)

        # Linked active paper sessions & research context strictly <= eval_now (no look-ahead)
        paper_sessions = list(
            session.execute(
                select(PaperTradingSessionModel)
                .where(
                    PaperTradingSessionModel.account_id == account_id,
                    PaperTradingSessionModel.created_at <= eval_now,
                )
                .order_by(PaperTradingSessionModel.created_at.desc())
            )
            .scalars()
            .all()
        )
        strategy_ids = sorted({ps.strategy_id for ps in paper_sessions if ps.strategy_id})
        held_inst_ids = [
            uuid.UUID(str(p["instrument_id"]))
            for p in intel["positions"]  # type: ignore[attr-defined]
            if isinstance(p, dict)
        ]

        wf_summaries: list[dict[str, object]] = []
        mc_summaries: list[dict[str, object]] = []
        regime_summaries: list[dict[str, object]] = []

        if strategy_ids:
            exps = list(
                session.execute(
                    select(ResearchExperimentModel)
                    .where(
                        ResearchExperimentModel.strategy_id.in_(strategy_ids),
                        ResearchExperimentModel.status == "COMPLETED",
                        ResearchExperimentModel.created_at <= eval_now,
                    )
                    .order_by(ResearchExperimentModel.created_at.desc())
                    .limit(10)
                )
                .scalars()
                .all()
            )
            for exp in exps:
                if exp.experiment_type == "WALK_FORWARD":
                    win_cnt = len(
                        list(
                            session.execute(
                                select(WalkForwardWindowModel.id).where(
                                    WalkForwardWindowModel.experiment_id == exp.id
                                )
                            )
                            .scalars()
                            .all()
                        )
                    )
                    wf_summaries.append(
                        {
                            "experiment_id": str(exp.id),
                            "strategy_id": exp.strategy_id,
                            "windows_count": win_cnt,
                            "summary": exp.summary_json or {},
                        }
                    )
                elif exp.experiment_type == "ROBUSTNESS":
                    r_rows = list(
                        session.execute(
                            select(RobustnessResultModel).where(
                                RobustnessResultModel.experiment_id == exp.id,
                                RobustnessResultModel.analysis_type == "MONTE_CARLO",
                            )
                        )
                        .scalars()
                        .all()
                    )
                    for rr in r_rows:
                        mc_summaries.append(
                            {
                                "experiment_id": str(exp.id),
                                "strategy_id": exp.strategy_id,
                                "sample_size": rr.sample_size,
                                "results": rr.results_json,
                            }
                        )
                elif exp.experiment_type == "MARKET_REGIME":
                    regime_summaries.append(
                        {
                            "experiment_id": str(exp.id),
                            "strategy_id": exp.strategy_id,
                            "summary": exp.summary_json or {},
                        }
                    )

        # Latest pre-trade risk policy alignment check
        pretrade_policy = (
            session.execute(
                select(RiskPolicyModel)
                .where(RiskPolicyModel.is_active.is_(True))
                .order_by(RiskPolicyModel.updated_at.desc())
                .limit(1)
            )
            .scalars()
            .first()
        )
        dq_events: list[dict[str, object]] = []
        if held_inst_ids:
            dq_rows = list(
                session.execute(
                    select(DataQualityEventModel)
                    .where(
                        DataQualityEventModel.instrument_id.in_(held_inst_ids),
                        DataQualityEventModel.recorded_at <= eval_now,
                    )
                    .order_by(DataQualityEventModel.recorded_at.desc())
                    .limit(20)
                )
                .scalars()
                .all()
            )
            for ev in dq_rows:
                dq_events.append(
                    {
                        "id": str(ev.id),
                        "instrument_id": str(ev.instrument_id),
                        "event_type": ev.event_type,
                        "severity": ev.severity,
                        "detail": ev.summary,
                        "recorded_at": _ensure_utc(ev.recorded_at).isoformat(),
                    }
                )

        return {
            "account_id": str(account_id),
            "as_of_utc": eval_now.isoformat(),
            "intelligence": intel,
            "risk_metrics": metrics,
            "correlation": correlation,
            "limit_evaluation": limit_eval,
            "attribution": attribution,
            "recent_breaches": breaches,
            "recent_scenarios": scenarios,
            "recent_snapshots": snapshots,
            "integrations": {
                "paper_sessions_count": len(paper_sessions),
                "active_strategies": strategy_ids,
                "walk_forward_context": wf_summaries,
                "monte_carlo_context": mc_summaries,
                "regime_context": regime_summaries,
                "market_data_quality_events": dq_events,
                "pretrade_risk_policy": (
                    {
                        "name": pretrade_policy.name,
                        "max_position_pct": str(pretrade_policy.max_position_pct),
                        "max_daily_loss": str(pretrade_policy.max_daily_loss),
                        "kill_switch_enabled": bool(pretrade_policy.kill_switch_enabled),
                        "enforce_market_hours": bool(pretrade_policy.enforce_market_hours),
                        "allow_short_selling": bool(pretrade_policy.allow_short_selling),
                    }
                    if pretrade_policy is not None
                    else None
                ),
            },
        }
