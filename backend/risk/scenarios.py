"""Phase 9 historical and hypothetical stress-testing & scenario simulation engine."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.config import Settings
from backend.core.exceptions import DomainValidationError, ResourceNotFoundError
from backend.core.money import ZERO, format_decimal, round_money
from backend.market_data.corporate_actions import CorporateActionRegistryService
from backend.monitoring.audit import AuditService
from backend.risk.advanced_metrics import AdvancedRiskMetricsService
from backend.risk.portfolio_intelligence import PortfolioIntelligenceService
from backend.storage.models.market_data import OhlcvBarModel
from backend.storage.models.portfolio import PortfolioAccountModel
from backend.storage.models.portfolio_risk import StressScenarioRunModel

_PCT_HUNDRED = Decimal("100")


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


class StressScenarioService:
    """Evaluates historical bar replay shocks and explicit hypothetical shock simulations."""

    def __init__(self, *, settings: Settings) -> None:
        self._settings = settings
        self._intel = PortfolioIntelligenceService(settings=settings)
        self._metrics = AdvancedRiskMetricsService(settings=settings)
        self._ca_registry = CorporateActionRegistryService()
        self._audit = AuditService()

    def run_hypothetical_scenario(
        self,
        session: Session,
        account_id: uuid.UUID,
        *,
        scenario_name: str,
        as_of_utc: datetime | None = None,
        market_shock_pct: Decimal | None = None,
        instrument_shocks_pct: dict[str, Decimal] | None = None,
        sector_shocks_pct: dict[str, Decimal] | None = None,
        volatility_multiplier: Decimal | None = None,
        persist: bool = True,
        request_id: str = "stress-hypothetical",
    ) -> dict[str, object]:
        """Run a clearly-labeled hypothetical stress simulation (never presented as forecast)."""
        clean_name = scenario_name.strip()
        if not clean_name:
            raise DomainValidationError("scenario_name must be non-empty.")

        eval_now = _ensure_utc(as_of_utc) if as_of_utc is not None else datetime.now(UTC)
        account = session.get(PortfolioAccountModel, account_id)
        if account is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")

        def _validate_shock(label: str, pct: Decimal) -> Decimal:
            if not pct.is_finite() or pct < Decimal("-100") or pct > Decimal("1000"):
                raise DomainValidationError(
                    f"Shock '{label}'={pct}% must lie within [-100%, +1000%] for long-only cash."
                )
            return pct

        norm_market_shock = (
            _validate_shock("market_shock_pct", market_shock_pct)
            if market_shock_pct is not None
            else None
        )
        norm_inst_shocks = {
            k.strip().upper(): _validate_shock(k, v)
            for k, v in (instrument_shocks_pct or {}).items()
        }
        norm_sector_shocks = {
            k.strip().upper(): _validate_shock(k, v) for k, v in (sector_shocks_pct or {}).items()
        }
        if volatility_multiplier is not None and (
            not volatility_multiplier.is_finite()
            or volatility_multiplier <= ZERO
            or volatility_multiplier > Decimal("20")
        ):
            raise DomainValidationError("volatility_multiplier must satisfy 0 < m <= 20.")

        if (
            norm_market_shock is None
            and not norm_inst_shocks
            and not norm_sector_shocks
            and volatility_multiplier is None
        ):
            raise DomainValidationError(
                "Provide at least one shock (market_shock_pct, instrument_shocks_pct, "
                "sector_shocks_pct, or volatility_multiplier)."
            )

        intel = self._intel.analyze_portfolio(session, account_id, as_of_utc=eval_now)
        cash_bal = Decimal(str(intel["cash_balance"]))
        eq_before = (
            Decimal(str(intel["total_equity"])) if intel["total_equity"] is not None else None
        )
        raw_pos = intel.get("positions")
        positions = raw_pos if isinstance(raw_pos, list) else []

        warnings: list[str] = [
            "SIMULATION DISCLAIMER: Hypothetical stress scenario is a counterfactual model, "
            "not a historical fact or forecast."
        ]

        if not intel["valuation_complete"]:
            raise DomainValidationError(
                "Cannot evaluate hypothetical scenario when portfolio mark-to-market valuation is "
                f"incomplete: {intel['warnings']}"
            )

        contributions: list[dict[str, object]] = []
        total_pnl_impact = ZERO
        invested_after = ZERO
        unclassified_sector_hits = False

        for p in positions:
            if not isinstance(p, dict):
                continue
            sym = str(p["symbol"]).upper()
            ex_sym = f"{p['exchange']}:{sym}"
            iid_str = str(p["instrument_id"])
            sec_raw = p.get("sector")
            sec_upper = str(sec_raw).upper() if isinstance(sec_raw, str) and sec_raw else None
            mv_before = Decimal(str(p["market_value"] or "0"))

            applied_shock = ZERO
            shock_source = "NO_SHOCK"
            if iid_str.upper() in norm_inst_shocks:
                applied_shock = norm_inst_shocks[iid_str.upper()]
                shock_source = "INSTRUMENT_OVERRIDE"
            elif ex_sym in norm_inst_shocks:
                applied_shock = norm_inst_shocks[ex_sym]
                shock_source = "INSTRUMENT_OVERRIDE"
            elif sym in norm_inst_shocks:
                applied_shock = norm_inst_shocks[sym]
                shock_source = "INSTRUMENT_OVERRIDE"
            elif sec_upper is not None and sec_upper in norm_sector_shocks:
                applied_shock = norm_sector_shocks[sec_upper]
                shock_source = f"SECTOR:{sec_upper}"
            elif norm_sector_shocks and sec_upper is None:
                unclassified_sector_hits = True
                if norm_market_shock is not None:
                    applied_shock = norm_market_shock
                    shock_source = "MARKET_FALLBACK"
            elif norm_market_shock is not None:
                applied_shock = norm_market_shock
                shock_source = "MARKET_SHOCK"

            pnl_impact = round_money(mv_before * (applied_shock / _PCT_HUNDRED))
            mv_after = max(ZERO, round_money(mv_before + pnl_impact))
            total_pnl_impact = round_money(total_pnl_impact + pnl_impact)
            invested_after = round_money(invested_after + mv_after)

            pct_of_eq = (
                round_money((pnl_impact / eq_before) * _PCT_HUNDRED)
                if eq_before is not None and eq_before > ZERO
                else ZERO
            )
            contributions.append(
                {
                    "instrument_id": iid_str,
                    "symbol": ex_sym,
                    "sector": sec_upper or "UNCLASSIFIED",
                    "market_value_before": format_decimal(mv_before),
                    "applied_shock_pct": format_decimal(applied_shock),
                    "shock_source": shock_source,
                    "pnl_impact": format_decimal(pnl_impact),
                    "market_value_after": format_decimal(mv_after),
                    "equity_impact_pct": format_decimal(pct_of_eq),
                }
            )

        if unclassified_sector_hits:
            warnings.append(
                "One or more holdings lack explicit sector classification and were not shocked by "
                "sector_shocks_pct."
            )

        contributions.sort(key=lambda item: Decimal(str(item["pnl_impact"])))
        eq_after = round_money(cash_bal + invested_after) if eq_before is not None else None
        eq_impact_pct = (
            round_money((total_pnl_impact / eq_before) * _PCT_HUNDRED)
            if eq_before is not None and eq_before > ZERO
            else ZERO
        )
        gross_exp_after = (
            round_money((invested_after / eq_after) * _PCT_HUNDRED)
            if eq_after is not None and eq_after > ZERO
            else ZERO
        )
        cash_pct_after = (
            round_money((cash_bal / eq_after) * _PCT_HUNDRED)
            if eq_after is not None and eq_after > ZERO
            else ZERO
        )

        volatility_stress: dict[str, object] | None = None
        if volatility_multiplier is not None:
            rm = self._metrics.evaluate_account_risk_metrics(
                session, account_id, as_of_utc=eval_now
            )
            base_vol_str = rm.get("annualized_volatility_pct")
            base_pvar_str = rm.get("parametric_var_amount")
            if isinstance(base_vol_str, str):
                stressed_vol = round_money(Decimal(base_vol_str) * volatility_multiplier)
                stressed_pvar = (
                    round_money(Decimal(base_pvar_str) * volatility_multiplier)
                    if isinstance(base_pvar_str, str)
                    else None
                )
                volatility_stress = {
                    "status": "AVAILABLE",
                    "volatility_multiplier": format_decimal(volatility_multiplier),
                    "baseline_annualized_volatility_pct": base_vol_str,
                    "stressed_annualized_volatility_pct": format_decimal(stressed_vol),
                    "baseline_parametric_var_amount": base_pvar_str,
                    "stressed_parametric_var_amount": (
                        format_decimal(stressed_pvar) if stressed_pvar is not None else None
                    ),
                }
            else:
                volatility_stress = {
                    "status": "UNAVAILABLE",
                    "volatility_multiplier": format_decimal(volatility_multiplier),
                    "reason": "Baseline portfolio volatility is unavailable to scale.",
                }
                warnings.append(
                    "Volatility shock marked UNAVAILABLE (baseline volatility unavailable)."
                )

        result: dict[str, object] = {
            "scenario_name": clean_name,
            "scenario_kind": "HYPOTHETICAL",
            "is_simulation": True,
            "label": "HYPOTHETICAL_SIMULATION_NOT_A_PREDICTION",
            "account_id": str(account_id),
            "base_currency": account.base_currency,
            "as_of_utc": eval_now.isoformat(),
            "portfolio_equity_before": format_decimal(eq_before) if eq_before is not None else None,
            "portfolio_equity_after": format_decimal(eq_after) if eq_after is not None else None,
            "estimated_pnl_impact": format_decimal(total_pnl_impact),
            "estimated_equity_impact_pct": format_decimal(eq_impact_pct),
            "cash_balance": format_decimal(cash_bal),
            "gross_exposure_pct_after": format_decimal(gross_exp_after),
            "cash_exposure_pct_after": format_decimal(cash_pct_after),
            "instrument_contributions": contributions,
            "volatility_stress": volatility_stress,
            "warnings": warnings,
        }

        if persist:
            run_row = StressScenarioRunModel(
                account_id=account_id,
                scenario_name=clean_name,
                scenario_kind="HYPOTHETICAL",
                is_simulation=True,
                as_of_utc=eval_now,
                base_currency=account.base_currency,
                portfolio_equity_before=eq_before,
                estimated_pnl_impact=total_pnl_impact,
                estimated_equity_impact_pct=eq_impact_pct,
                result_json=result,
                created_at=datetime.now(UTC),
            )
            session.add(run_row)
            session.flush()
            result["run_id"] = str(run_row.id)
            self._audit.record(
                session,
                request_id=request_id,
                event_type="STRESS_SCENARIO_EXECUTED",
                entity_type="stress_scenario_run",
                entity_id=str(run_row.id),
                payload={
                    "scenario_name": clean_name,
                    "scenario_kind": "HYPOTHETICAL",
                    "estimated_pnl_impact": format_decimal(total_pnl_impact),
                },
            )
        return result

    def run_historical_scenario(
        self,
        session: Session,
        account_id: uuid.UUID,
        *,
        scenario_name: str,
        start_date: date,
        end_date: date,
        as_of_utc: datetime | None = None,
        sector_filter: str | None = None,
        persist: bool = True,
        request_id: str = "stress-historical",
    ) -> dict[str, object]:
        """Replay observed OHLCV return from [start_date, end_date] on current portfolio."""
        clean_name = scenario_name.strip()
        if not clean_name:
            raise DomainValidationError("scenario_name must be non-empty.")
        if end_date <= start_date:
            raise DomainValidationError("end_date must be strictly after start_date.")

        eval_now = _ensure_utc(as_of_utc) if as_of_utc is not None else datetime.now(UTC)
        account = session.get(PortfolioAccountModel, account_id)
        if account is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")

        intel = self._intel.analyze_portfolio(session, account_id, as_of_utc=eval_now)
        if not intel["valuation_complete"]:
            raise DomainValidationError(
                "Cannot run historical stress scenario when portfolio valuation is incomplete."
            )

        raw_pos = intel.get("positions")
        positions = raw_pos if isinstance(raw_pos, list) else []
        cash_bal = Decimal(str(intel["cash_balance"]))
        eq_before = (
            Decimal(str(intel["total_equity"])) if intel["total_equity"] is not None else None
        )
        clean_sector = (
            sector_filter.strip().upper() if sector_filter and sector_filter.strip() else None
        )

        start_utc = datetime(start_date.year, start_date.month, start_date.day, tzinfo=UTC)
        end_utc = min(
            eval_now,
            datetime(end_date.year, end_date.month, end_date.day, 23, 59, 59, tzinfo=UTC),
        )

        contributions: list[dict[str, object]] = []
        missing_history_symbols: list[str] = []
        unavailable_adjustment_symbols: list[str] = []
        adjustment_warnings: list[str] = []
        total_pnl_impact = ZERO
        invested_after = ZERO

        for p in positions:
            if not isinstance(p, dict):
                continue
            iid = uuid.UUID(str(p["instrument_id"]))
            ex_sym = f"{p['exchange']}:{p['symbol']}"
            sec_raw = p.get("sector")
            sec_upper = str(sec_raw).upper() if isinstance(sec_raw, str) and sec_raw else None
            mv_before = Decimal(str(p["market_value"] or "0"))

            if clean_sector is not None and sec_upper != clean_sector:
                contributions.append(
                    {
                        "instrument_id": str(iid),
                        "symbol": ex_sym,
                        "sector": sec_upper or "UNCLASSIFIED",
                        "market_value_before": format_decimal(mv_before),
                        "applied_shock_pct": "0.00000000",
                        "shock_source": f"EXCLUDED_BY_SECTOR_FILTER:{clean_sector}",
                        "pnl_impact": "0.00000000",
                        "market_value_after": format_decimal(mv_before),
                        "equity_impact_pct": "0.00000000",
                        "data_status": "FILTERED_OUT",
                    }
                )
                invested_after = round_money(invested_after + mv_before)
                continue

            bars = list(
                session.execute(
                    select(OhlcvBarModel)
                    .where(
                        OhlcvBarModel.instrument_id == iid,
                        OhlcvBarModel.timeframe == "1d",
                        OhlcvBarModel.bar_timestamp >= start_utc,
                        OhlcvBarModel.bar_timestamp <= end_utc,
                    )
                    .order_by(OhlcvBarModel.bar_timestamp.asc())
                )
                .scalars()
                .all()
            )
            if len(bars) < 2 or bars[0].close <= ZERO:
                missing_history_symbols.append(ex_sym)
                contributions.append(
                    {
                        "instrument_id": str(iid),
                        "symbol": ex_sym,
                        "sector": sec_upper or "UNCLASSIFIED",
                        "market_value_before": format_decimal(mv_before),
                        "applied_shock_pct": None,
                        "shock_source": "MISSING_HISTORICAL_BARS",
                        "pnl_impact": None,
                        "market_value_after": None,
                        "equity_impact_pct": None,
                        "data_status": "UNAVAILABLE",
                    }
                )
                continue

            if any(b.is_adjusted for b in bars):
                unavailable_adjustment_symbols.append(ex_sym)
                adjustment_warnings.append(
                    f"{ex_sym}: raw OHLCV bars include pre-adjusted rows without verifiable "
                    "point-in-time total-return provenance."
                )
                contributions.append(
                    {
                        "instrument_id": str(iid),
                        "symbol": ex_sym,
                        "sector": sec_upper or "UNCLASSIFIED",
                        "market_value_before": format_decimal(mv_before),
                        "applied_shock_pct": None,
                        "shock_source": "CORPORATE_ACTION_ADJUSTMENT_UNAVAILABLE",
                        "pnl_impact": None,
                        "market_value_after": None,
                        "equity_impact_pct": None,
                        "data_status": "UNAVAILABLE",
                    }
                )
                continue

            adj = self._ca_registry.compute_adjusted_series(
                session,
                iid,
                timeframe="1d",
                start=start_utc,
                end=end_utc,
                include_dividends=True,
                eligibility_policy="VERIFIED_ONLY",
                cutoff_mode="POINT_IN_TIME",
            )
            min_bar_date = adj.bars[0].local_date
            max_bar_date = adj.bars[-1].local_date
            effective_cutoff = adj.ca_cutoff_date or max_bar_date
            in_window_excluded = [e for e in adj.excluded_actions if e.ex_date <= effective_cutoff]
            in_window_lifecycle = [
                ca
                for ca in self._ca_registry.fetch_actions_for_window(
                    session,
                    iid,
                    min_ex_date=min_bar_date,
                    max_ex_date=effective_cutoff,
                )
                if ca.action_type in {"MERGER", "DELISTING"}
            ]
            if (
                not adj.adjustment_available
                or adj.unavailable_actions
                or in_window_excluded
                or in_window_lifecycle
                or not adj.is_point_in_time_safe
                or not adj.is_verified_adjustment
                or adj.bars[0].adjusted_close <= ZERO
            ):
                unavailable_adjustment_symbols.append(ex_sym)
                if in_window_excluded:
                    ex_labels = [
                        f"{e.action_type}@{e.ex_date.isoformat()}" for e in in_window_excluded
                    ]
                    adjustment_warnings.append(
                        f"{ex_sym}: unverified corporate action(s) in window ({ex_labels}); "
                        "refusing raw unadjusted return."
                    )
                if adj.unavailable_actions:
                    adjustment_warnings.append(
                        f"{ex_sym}: corporate action adjustment incomplete "
                        f"({[u.reason_code for u in adj.unavailable_actions]})."
                    )
                if in_window_lifecycle:
                    lc_labels = [
                        f"{ca.action_type}@{ca.ex_date.isoformat()}" for ca in in_window_lifecycle
                    ]
                    adjustment_warnings.append(
                        f"{ex_sym}: lifecycle corporate action(s) in window ({lc_labels}) "
                        "prevent continuous total-return replay."
                    )
                contributions.append(
                    {
                        "instrument_id": str(iid),
                        "symbol": ex_sym,
                        "sector": sec_upper or "UNCLASSIFIED",
                        "market_value_before": format_decimal(mv_before),
                        "applied_shock_pct": None,
                        "shock_source": "CORPORATE_ACTION_ADJUSTMENT_UNAVAILABLE",
                        "pnl_impact": None,
                        "market_value_after": None,
                        "equity_impact_pct": None,
                        "data_status": "UNAVAILABLE",
                    }
                )
                continue

            first_adj_close = adj.bars[0].adjusted_close
            last_adj_close = adj.bars[-1].adjusted_close
            window_ret_pct = round_money(
                ((last_adj_close - first_adj_close) / first_adj_close) * _PCT_HUNDRED
            )
            pnl_impact = round_money(mv_before * (window_ret_pct / _PCT_HUNDRED))
            mv_after = max(ZERO, round_money(mv_before + pnl_impact))
            total_pnl_impact = round_money(total_pnl_impact + pnl_impact)
            invested_after = round_money(invested_after + mv_after)
            pct_of_eq = (
                round_money((pnl_impact / eq_before) * _PCT_HUNDRED)
                if eq_before is not None and eq_before > ZERO
                else ZERO
            )
            shock_prefix = "OBSERVED_CA_ADJUSTED_OHLCV" if adj.applied_actions else "OBSERVED_OHLCV"
            contributions.append(
                {
                    "instrument_id": str(iid),
                    "symbol": ex_sym,
                    "sector": sec_upper or "UNCLASSIFIED",
                    "market_value_before": format_decimal(mv_before),
                    "applied_shock_pct": format_decimal(window_ret_pct),
                    "shock_source": (
                        f"{shock_prefix}_{adj.bars[0].local_date.isoformat()}_TO_"
                        f"{adj.bars[-1].local_date.isoformat()}"
                    ),
                    "corporate_actions_applied_count": len(adj.applied_actions),
                    "pnl_impact": format_decimal(pnl_impact),
                    "market_value_after": format_decimal(mv_after),
                    "equity_impact_pct": format_decimal(pct_of_eq),
                    "data_status": "OBSERVED",
                }
            )

        warnings: list[str] = list(adjustment_warnings)
        if missing_history_symbols:
            warnings.append(
                f"Historical bars unavailable for {missing_history_symbols} during "
                f"{start_date.isoformat()}..{end_date.isoformat()}; aggregate P&L failed closed "
                "without fabricating prices."
            )
        if unavailable_adjustment_symbols:
            warnings.append(
                f"Verified corporate-action adjustment data unavailable for "
                f"{unavailable_adjustment_symbols} during "
                f"{start_date.isoformat()}..{end_date.isoformat()}; scenario failed closed "
                "without using unadjusted prices."
            )
        if missing_history_symbols or unavailable_adjustment_symbols:
            final_pnl: Decimal | None = None
            eq_after: Decimal | None = None
            eq_impact_pct: Decimal | None = None
            gross_exp_after: Decimal | None = None
        else:
            final_pnl = total_pnl_impact
            eq_after = round_money(cash_bal + invested_after) if eq_before is not None else None
            eq_impact_pct = (
                round_money((final_pnl / eq_before) * _PCT_HUNDRED)
                if eq_before is not None and eq_before > ZERO
                else ZERO
            )
            gross_exp_after = (
                round_money((invested_after / eq_after) * _PCT_HUNDRED)
                if eq_after is not None and eq_after > ZERO
                else ZERO
            )

        contributions.sort(
            key=lambda item: (
                Decimal(str(item["pnl_impact"]))
                if item["pnl_impact"] is not None
                else Decimal("-999999999")
            )
        )

        result: dict[str, object] = {
            "scenario_name": clean_name,
            "scenario_kind": "HISTORICAL",
            "is_simulation": True,
            "label": "HISTORICAL_REPLAY_COUNTERFACTUAL_ON_CURRENT_HOLDINGS",
            "account_id": str(account_id),
            "base_currency": account.base_currency,
            "as_of_utc": eval_now.isoformat(),
            "historical_window": {
                "start_date": start_date.isoformat(),
                "end_date": end_date.isoformat(),
                "sector_filter": clean_sector,
            },
            "portfolio_equity_before": format_decimal(eq_before) if eq_before is not None else None,
            "portfolio_equity_after": format_decimal(eq_after) if eq_after is not None else None,
            "estimated_pnl_impact": format_decimal(final_pnl) if final_pnl is not None else None,
            "estimated_equity_impact_pct": (
                format_decimal(eq_impact_pct) if eq_impact_pct is not None else None
            ),
            "cash_balance": format_decimal(cash_bal),
            "gross_exposure_pct_after": (
                format_decimal(gross_exp_after) if gross_exp_after is not None else None
            ),
            "instrument_contributions": contributions,
            "warnings": warnings,
        }

        if persist:
            run_row = StressScenarioRunModel(
                account_id=account_id,
                scenario_name=clean_name,
                scenario_kind="HISTORICAL",
                is_simulation=True,
                as_of_utc=eval_now,
                base_currency=account.base_currency,
                portfolio_equity_before=eq_before,
                estimated_pnl_impact=final_pnl,
                estimated_equity_impact_pct=eq_impact_pct,
                result_json=result,
                created_at=datetime.now(UTC),
            )
            session.add(run_row)
            session.flush()
            result["run_id"] = str(run_row.id)
            self._audit.record(
                session,
                request_id=request_id,
                event_type="STRESS_SCENARIO_EXECUTED",
                entity_type="stress_scenario_run",
                entity_id=str(run_row.id),
                payload={
                    "scenario_name": clean_name,
                    "scenario_kind": "HISTORICAL",
                    "estimated_pnl_impact": (
                        format_decimal(final_pnl) if final_pnl is not None else None
                    ),
                },
            )
        return result

    def list_scenario_runs(
        self,
        session: Session,
        account_id: uuid.UUID,
        *,
        limit: int = 50,
    ) -> list[dict[str, object]]:
        """List persisted historical and hypothetical stress scenario executions."""
        rows = list(
            session.execute(
                select(StressScenarioRunModel)
                .where(StressScenarioRunModel.account_id == account_id)
                .order_by(StressScenarioRunModel.created_at.desc())
                .limit(limit)
            )
            .scalars()
            .all()
        )
        return [
            {
                "id": str(r.id),
                "account_id": str(r.account_id),
                "scenario_name": r.scenario_name,
                "scenario_kind": r.scenario_kind,
                "is_simulation": bool(r.is_simulation),
                "as_of_utc": _ensure_utc(r.as_of_utc).isoformat(),
                "base_currency": r.base_currency,
                "portfolio_equity_before": (
                    format_decimal(r.portfolio_equity_before)
                    if r.portfolio_equity_before is not None
                    else None
                ),
                "estimated_pnl_impact": (
                    format_decimal(r.estimated_pnl_impact)
                    if r.estimated_pnl_impact is not None
                    else None
                ),
                "estimated_equity_impact_pct": (
                    format_decimal(r.estimated_equity_impact_pct)
                    if r.estimated_equity_impact_pct is not None
                    else None
                ),
                "created_at": _ensure_utc(r.created_at).isoformat(),
            }
            for r in rows
        ]
