"""Phase 10 research-only rebalancing preview & historical rebalancing backtest engine."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime
from decimal import ROUND_DOWN, Decimal
import math
import uuid

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.backtesting.metrics import compute_periods_per_year
from backend.core.config import Settings
from backend.core.domain import MarketRegion, OrderSide
from backend.core.exceptions import DomainValidationError, ResourceNotFoundError
from backend.core.money import ZERO, format_decimal, quantize_to_step, round_money
from backend.execution.fees import FeeScheduleService
from backend.market_data.corporate_actions import CorporateActionRegistryService
from backend.monitoring.audit import AuditService
from backend.portfolio_construction.models_and_math import (
    OPTIMIZATION_METHODS,
    ConstituentSpec,
    compute_performance_summary,
    estimate_covariance_matrix,
    estimate_expected_returns,
    solve_portfolio_weights,
)
from backend.risk.limits import PortfolioRiskLimitService
from backend.risk.portfolio_intelligence import PortfolioIntelligenceService
from backend.storage.models.instruments import InstrumentModel
from backend.storage.models.market_data import OhlcvBarModel
from backend.storage.models.portfolio import PortfolioAccountModel
from backend.storage.models.portfolio_construction import (
    PortfolioConstructionRunModel,
    PortfolioRebalanceSimulationModel,
)

_PCT_HUNDRED = Decimal("100")
_BPS_SCALE = Decimal("10000")
_REBAL_FREQS: frozenset[str] = frozenset({"WEEKLY", "MONTHLY", "QUARTERLY", "THRESHOLD", "HYBRID"})


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _safe_dec(val: float | None) -> str | None:
    if val is None or not math.isfinite(val) or abs(val) > 1e11:
        return None
    return format_decimal(round_money(Decimal(f"{val:.12g}")))


class RebalancingSimulationService:
    """Research-only rebalancing simulator; never submits orders or mutates holdings."""

    def __init__(self, *, settings: Settings) -> None:
        self._settings = settings
        self._intel = PortfolioIntelligenceService(settings=settings)
        self._limits = PortfolioRiskLimitService(settings=settings)
        self._fees = FeeScheduleService()
        self._ca = CorporateActionRegistryService()
        self._audit = AuditService()

    def preview_rebalance(
        self,
        session: Session,
        account_id: uuid.UUID,
        *,
        simulation_name: str,
        target_weights_by_instrument: dict[uuid.UUID, Decimal],
        cash_reserve_pct: Decimal = Decimal("0.05"),
        max_position_pct: Decimal = Decimal("0.40"),
        max_sector_pct: Decimal = Decimal("0.60"),
        rebalance_threshold_pct: Decimal = Decimal("0.02"),
        min_trade_value: Decimal = Decimal("1000"),
        slippage_bps: Decimal = Decimal("5"),
        rebalance_frequency: str = "MONTHLY",
        fee_schedule_code: str | None = None,
        construction_run_id: uuid.UUID | None = None,
        as_of_utc: datetime | None = None,
        persist: bool = True,
        idempotency_key: str | None = None,
        request_id: str = "p10-rebal-preview",
    ) -> dict[str, object]:
        """Compute research-only suggested rebalance trades, drift, fees, & turnover."""
        eval_now = _ensure_utc(as_of_utc) if as_of_utc is not None else datetime.now(UTC)
        clean_name = simulation_name.strip()
        if not clean_name:
            raise DomainValidationError("simulation_name must be non-empty.")
        clean_freq = rebalance_frequency.strip().upper()
        if clean_freq not in _REBAL_FREQS:
            raise DomainValidationError(f"Unsupported rebalance_frequency '{rebalance_frequency}'.")
        if not (ZERO <= cash_reserve_pct < Decimal("1")):
            raise DomainValidationError("cash_reserve_pct must be in [0, 1).")
        if min_trade_value < ZERO or slippage_bps < ZERO or rebalance_threshold_pct < ZERO:
            raise DomainValidationError(
                "min_trade_value, slippage_bps, and threshold must be >= 0."
            )

        eff_key = (
            idempotency_key.strip()
            if idempotency_key and idempotency_key.strip()
            else f"p10-reb-prev-{uuid.uuid4()}"
        )
        if persist:
            existing = session.execute(
                select(PortfolioRebalanceSimulationModel).where(
                    PortfolioRebalanceSimulationModel.idempotency_key == eff_key
                )
            ).scalar_one_or_none()
            if existing is not None:
                return dict(existing.result_json)

        account = session.get(PortfolioAccountModel, account_id)
        if account is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")

        if construction_run_id is not None:
            run_row = session.get(PortfolioConstructionRunModel, construction_run_id)
            if run_row is None:
                raise ResourceNotFoundError(
                    f"Portfolio construction run '{construction_run_id}' not found."
                )

        # Validate long-only & max 1x gross exposure target weights
        for iid, w in target_weights_by_instrument.items():
            if w < ZERO or w > max_position_pct:
                raise DomainValidationError(
                    f"Target weight for instrument '{iid}' ({w}) violates [0, {max_position_pct}]."
                )
        total_target_w = sum(target_weights_by_instrument.values(), ZERO)
        if total_target_w > Decimal("1") - cash_reserve_pct + Decimal("0.0001"):
            raise DomainValidationError(
                f"Sum of target weights ({total_target_w}) exceeds 1 - cash_reserve_pct "
                f"({Decimal('1') - cash_reserve_pct})."
            )

        intel = self._intel.analyze_portfolio(session, account_id, as_of_utc=eval_now)
        if not intel["valuation_complete"] or intel["total_equity"] is None:
            raise DomainValidationError(
                "Cannot simulate rebalancing when current portfolio valuation is incomplete."
            )

        # Run existing Phase 9 risk limit evaluation (never bypasses existing risk checks)
        limit_eval = self._limits.evaluate_limits(
            session, account_id, as_of_utc=eval_now, persist_breaches=False
        )
        total_equity = Decimal(str(intel["total_equity"]))
        current_cash = Decimal(str(intel["cash_balance"]))
        if total_equity <= ZERO:
            raise DomainValidationError("Portfolio equity must be positive to compute rebalancing.")

        raw_pos = intel.get("positions")
        pos_by_iid: dict[uuid.UUID, dict[str, object]] = {}
        for p in raw_pos if isinstance(raw_pos, list) else []:
            if isinstance(p, dict):
                pos_by_iid[uuid.UUID(str(p["instrument_id"]))] = p

        all_iids = sorted(
            set(pos_by_iid.keys()) | set(target_weights_by_instrument.keys()), key=str
        )
        self._fees.seed_defaults(session)
        warnings: list[str] = []

        # Validate sector caps on target weights
        sector_sums: dict[str, Decimal] = {}
        inst_map: dict[uuid.UUID, InstrumentModel] = {}
        latest_price_map: dict[uuid.UUID, Decimal] = {}
        for iid in all_iids:
            inst = session.get(InstrumentModel, iid)
            if inst is None:
                raise ResourceNotFoundError(f"Instrument '{iid}' not found.")
            if inst.currency.upper() != account.base_currency.upper():
                raise DomainValidationError(
                    f"Instrument '{inst.exchange}:{inst.symbol}' currency mismatches base currency."
                )
            inst_map[iid] = inst
            sec = (inst.sector or "UNCLASSIFIED").upper()
            tw = target_weights_by_instrument.get(iid, ZERO)
            sector_sums[sec] = round_money(sector_sums.get(sec, ZERO) + tw)

            if iid in pos_by_iid and pos_by_iid[iid].get("latest_close") is not None:
                latest_price_map[iid] = Decimal(str(pos_by_iid[iid]["latest_close"]))
            else:
                bar = (
                    session.execute(
                        select(OhlcvBarModel)
                        .where(
                            OhlcvBarModel.instrument_id == iid,
                            OhlcvBarModel.bar_timestamp <= eval_now,
                        )
                        .order_by(OhlcvBarModel.bar_timestamp.desc())
                        .limit(1)
                    )
                    .scalars()
                    .first()
                )
                if bar is None or bar.close <= ZERO:
                    raise DomainValidationError(
                        f"Missing market price <= {eval_now.isoformat()} for target instrument "
                        f"'{inst.exchange}:{inst.symbol}'."
                    )
                latest_price_map[iid] = bar.close

        for sec, sec_w in sector_sums.items():
            if sec_w > max_sector_pct + Decimal("0.0001"):
                raise DomainValidationError(
                    f"Target sector weight for '{sec}' ({sec_w}) exceeds max_sector_pct "
                    f"({max_sector_pct})."
                )

        # Compute drift & raw sell/buy deltas (sells first so cash proceeds fund buys cleanly)
        eval_date = eval_now.date()
        sell_trades: list[dict[str, object]] = []
        buy_candidates: list[dict[str, object]] = []
        drift_rows: list[dict[str, object]] = []
        max_abs_drift = ZERO

        for iid in all_iids:
            inst = inst_map[iid]
            px = latest_price_map[iid]
            cur_qty = Decimal(str(pos_by_iid[iid]["quantity"])) if iid in pos_by_iid else ZERO
            cur_mv = Decimal(str(pos_by_iid[iid]["market_value"])) if iid in pos_by_iid else ZERO
            cur_w = round_money(cur_mv / total_equity)
            tgt_w = target_weights_by_instrument.get(iid, ZERO)
            drift = round_money(cur_w - tgt_w)
            if abs(drift) > max_abs_drift:
                max_abs_drift = abs(drift)

            tgt_mv = round_money(tgt_w * total_equity)
            delta_val = round_money(tgt_mv - cur_mv)
            above_thresh = abs(drift) >= rebalance_threshold_pct

            drift_rows.append(
                {
                    "instrument_id": str(iid),
                    "symbol": f"{inst.exchange}:{inst.symbol}",
                    "sector": (inst.sector or "UNCLASSIFIED").upper(),
                    "current_weight_pct": format_decimal(round_money(cur_w * _PCT_HUNDRED)),
                    "target_weight_pct": format_decimal(round_money(tgt_w * _PCT_HUNDRED)),
                    "drift_pct": format_decimal(round_money(drift * _PCT_HUNDRED)),
                    "threshold_breached": above_thresh,
                }
            )

            if abs(delta_val) < min_trade_value:
                if delta_val != ZERO:
                    warnings.append(
                        f"{inst.exchange}:{inst.symbol}: suggested delta ({abs(delta_val)}) < "
                        f"min_trade_value ({min_trade_value}); skipped."
                    )
                continue

            raw_qty = abs(delta_val) / px
            lot_sz = inst.lot_size if inst.lot_size > ZERO else Decimal("1")
            qty = quantize_to_step(raw_qty, lot_sz, rounding=ROUND_DOWN)
            if delta_val < ZERO:
                qty = min(cur_qty, qty)
            if qty <= ZERO:
                continue

            side = OrderSide.SELL if delta_val < ZERO else OrderSide.BUY
            notional = round_money(qty * px)
            if notional < min_trade_value:
                continue

            sched = self._fees.resolve_for_instrument(
                session,
                schedule_code=fee_schedule_code,
                region=MarketRegion(inst.region),
                segment="CASH",
                currency=inst.currency,
                as_of_date=eval_date,
                exchange=inst.exchange,
            )
            fees = self._fees.calculate_fees(sched, side=side, notional=notional)
            slip_cost = round_money((notional * slippage_bps) / _BPS_SCALE)

            trade_rec: dict[str, object] = {
                "instrument_id": str(iid),
                "symbol": f"{inst.exchange}:{inst.symbol}",
                "side": side.value,
                "suggested_quantity": format_decimal(qty),
                "reference_price": format_decimal(px),
                "estimated_notional": format_decimal(notional),
                "estimated_fees": format_decimal(fees.total_fees_and_taxes),
                "estimated_slippage_cost": format_decimal(slip_cost),
                "fee_schedule_code": fees.schedule_id,
                "status": "PROPOSED_SIMULATION_ONLY",
            }
            if side == OrderSide.SELL:
                sell_trades.append(trade_rec)
            else:
                buy_candidates.append(trade_rec)

        # Enforce cash reserve floor on BUY trades
        min_cash_required = round_money(cash_reserve_pct * total_equity)
        sell_proceeds = sum(
            (
                Decimal(str(t["estimated_notional"]))
                - Decimal(str(t["estimated_fees"]))
                - Decimal(str(t["estimated_slippage_cost"]))
                for t in sell_trades
            ),
            ZERO,
        )
        available_for_buys = max(
            ZERO, round_money(current_cash + sell_proceeds - min_cash_required)
        )
        accepted_buys: list[dict[str, object]] = []
        spent_buys = ZERO
        for bt in buy_candidates:
            need = (
                Decimal(str(bt["estimated_notional"]))
                + Decimal(str(bt["estimated_fees"]))
                + Decimal(str(bt["estimated_slippage_cost"]))
            )
            if spent_buys + need <= available_for_buys:
                spent_buys += need
                accepted_buys.append(bt)
            else:
                bt_copy = dict(bt)
                bt_copy["status"] = "CONSTRAINED_BY_CASH_RESERVE"
                warnings.append(
                    f"BUY for {bt['symbol']} constrained to preserve cash_reserve_pct "
                    f"({format_decimal(round_money(cash_reserve_pct * _PCT_HUNDRED))}%)."
                )
                accepted_buys.append(bt_copy)

        suggested_trades = sell_trades + accepted_buys
        executed_sim_trades = [
            t for t in suggested_trades if t["status"] == "PROPOSED_SIMULATION_ONLY"
        ]
        gross_traded = sum(
            (Decimal(str(t["estimated_notional"])) for t in executed_sim_trades), ZERO
        )
        total_fees = sum((Decimal(str(t["estimated_fees"])) for t in executed_sim_trades), ZERO)
        total_slippage = sum(
            (Decimal(str(t["estimated_slippage_cost"])) for t in executed_sim_trades), ZERO
        )
        turnover_pct = round_money(((gross_traded / Decimal("2")) / total_equity) * _PCT_HUNDRED)
        projected_cash = round_money(current_cash + sell_proceeds - spent_buys)

        result: dict[str, object] = {
            "account_id": str(account_id),
            "construction_run_id": str(construction_run_id) if construction_run_id else None,
            "simulation_name": clean_name,
            "simulation_kind": "PREVIEW",
            "is_simulation": True,
            "orders_submitted": 0,
            "holdings_mutated": False,
            "as_of_utc": eval_now.isoformat(),
            "base_currency": account.base_currency,
            "rebalance_frequency": clean_freq,
            "rebalance_threshold_pct": format_decimal(
                round_money(rebalance_threshold_pct * _PCT_HUNDRED)
            ),
            "threshold_triggered": max_abs_drift >= rebalance_threshold_pct,
            "max_abs_drift_pct": format_decimal(round_money(max_abs_drift * _PCT_HUNDRED)),
            "portfolio_equity": format_decimal(total_equity),
            "current_cash": format_decimal(current_cash),
            "projected_cash_after": format_decimal(projected_cash),
            "cash_reserve_target": format_decimal(min_cash_required),
            "estimated_turnover_pct": format_decimal(turnover_pct),
            "gross_traded_notional": format_decimal(gross_traded),
            "estimated_total_fees": format_decimal(total_fees),
            "estimated_slippage_cost": format_decimal(total_slippage),
            "pre_rebalance_risk_limit_status": limit_eval["overall_status"],
            "drifts": drift_rows,
            "suggested_trades": suggested_trades,
            "warnings": warnings,
        }

        if persist:
            sim_row = PortfolioRebalanceSimulationModel(
                account_id=account_id,
                construction_run_id=construction_run_id,
                simulation_name=clean_name,
                simulation_kind="PREVIEW",
                is_simulation=True,
                as_of_utc=eval_now,
                base_currency=account.base_currency,
                rebalance_frequency=clean_freq,
                rebalance_threshold_pct=rebalance_threshold_pct,
                estimated_turnover_pct=turnover_pct,
                estimated_total_fees=total_fees,
                estimated_slippage_cost=total_slippage,
                idempotency_key=eff_key[:128],
                result_json=result,
                created_at=datetime.now(UTC),
            )
            session.add(sim_row)
            session.flush()
            result["simulation_id"] = str(sim_row.id)
            self._audit.record(
                session,
                request_id=request_id,
                event_type="PORTFOLIO_REBALANCE_SIMULATED",
                entity_type="portfolio_rebalance_simulation",
                entity_id=str(sim_row.id),
                payload={
                    "simulation_kind": "PREVIEW",
                    "estimated_turnover_pct": format_decimal(turnover_pct),
                    "orders_submitted": 0,
                },
            )
        return result

    def run_rebalancing_backtest(
        self,
        session: Session,
        account_id: uuid.UUID,
        *,
        simulation_name: str,
        instrument_ids: Sequence[uuid.UUID],
        start_date: date,
        end_date: date,
        optimization_method: str = "RISK_PARITY",
        covariance_method: str = "LEDOIT_WOLF_SHRINKAGE",
        expected_return_method: str = "NONE",
        rebalance_frequency: str = "MONTHLY",
        rebalance_every_n_days: int | None = None,
        rebalance_threshold_pct: Decimal = Decimal("0.05"),
        lookback_days: int = 30,
        cash_reserve_pct: Decimal = Decimal("0.05"),
        max_position_pct: Decimal = Decimal("0.50"),
        max_sector_pct: Decimal = Decimal("0.70"),
        fee_bps: Decimal = Decimal("10"),
        slippage_bps: Decimal = Decimal("5"),
        initial_capital: Decimal = Decimal("100000"),
        benchmark_instrument_id: uuid.UUID | None = None,
        user_weights_by_instrument: dict[uuid.UUID, Decimal] | None = None,
        as_of_utc: datetime | None = None,
        persist: bool = True,
        idempotency_key: str | None = None,
        request_id: str = "p10-rebal-backtest",
    ) -> dict[str, object]:
        """Run strict out-of-sample historical rebalancing simulation with PIT CA adjustments."""
        if end_date <= start_date:
            raise DomainValidationError("end_date must be strictly after start_date.")
        if lookback_days < 15:
            raise DomainValidationError("lookback_days must be >= 15 for rebalancing backtest.")
        if initial_capital <= ZERO:
            raise DomainValidationError("initial_capital must be positive.")
        clean_name = simulation_name.strip()
        if not clean_name:
            raise DomainValidationError("simulation_name must be non-empty.")
        clean_method = optimization_method.strip().upper()
        if clean_method not in (*OPTIMIZATION_METHODS, "USER_DEFINED"):
            raise DomainValidationError(f"Unsupported optimization_method '{optimization_method}'.")
        clean_freq = rebalance_frequency.strip().upper()
        if clean_freq not in _REBAL_FREQS:
            raise DomainValidationError(f"Unsupported rebalance_frequency '{rebalance_frequency}'.")

        eval_now = _ensure_utc(as_of_utc) if as_of_utc is not None else datetime.now(UTC)
        eff_key = (
            idempotency_key.strip()
            if idempotency_key and idempotency_key.strip()
            else f"p10-reb-bt-{uuid.uuid4()}"
        )
        if persist:
            existing = session.execute(
                select(PortfolioRebalanceSimulationModel).where(
                    PortfolioRebalanceSimulationModel.idempotency_key == eff_key
                )
            ).scalar_one_or_none()
            if existing is not None:
                return dict(existing.result_json)

        account = session.get(PortfolioAccountModel, account_id)
        if account is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")

        start_utc = datetime(start_date.year, start_date.month, start_date.day, tzinfo=UTC)
        end_utc = min(
            eval_now,
            datetime(end_date.year, end_date.month, end_date.day, 23, 59, 59, tzinfo=UTC),
        )

        constituents: list[ConstituentSpec] = []
        adj_closes_by_iid: dict[uuid.UUID, dict[date, Decimal]] = {}
        for iid in instrument_ids:
            inst = session.get(InstrumentModel, iid)
            if inst is None:
                raise ResourceNotFoundError(f"Instrument '{iid}' not found.")
            if inst.currency.upper() != account.base_currency.upper():
                raise DomainValidationError(
                    f"Instrument '{inst.exchange}:{inst.symbol}' currency mismatches base currency."
                )
            constituents.append(
                ConstituentSpec(
                    key=f"inst:{inst.id}",
                    label=f"{inst.exchange}:{inst.symbol}",
                    instrument_id=inst.id,
                    symbol=inst.symbol,
                    exchange=inst.exchange,
                    sector=(inst.sector or "UNCLASSIFIED").upper(),
                )
            )
            adj = self._ca.compute_adjusted_series(
                session,
                iid,
                timeframe="1d",
                start=start_utc,
                end=end_utc,
                include_dividends=True,
                eligibility_policy="VERIFIED_ONLY",
                cutoff_mode="POINT_IN_TIME",
            )
            if len(adj.bars) < lookback_days + 5:
                raise DomainValidationError(
                    f"Insufficient verified daily bars for '{inst.exchange}:{inst.symbol}' "
                    f"({len(adj.bars)} < {lookback_days + 5} required)."
                )
            eff_cutoff = adj.ca_cutoff_date or adj.bars[-1].local_date
            in_win_unver = [e for e in adj.excluded_actions if e.ex_date <= eff_cutoff]
            if not adj.adjustment_available or adj.unavailable_actions or in_win_unver:
                raise DomainValidationError(
                    f"Verified corporate-action data unavailable for "
                    f"'{inst.exchange}:{inst.symbol}'."
                )
            adj_closes_by_iid[iid] = {b.local_date: b.adjusted_close for b in adj.bars}

        common_dates = sorted(
            set.intersection(*(set(m.keys()) for m in adj_closes_by_iid.values()))
        )
        if len(common_dates) < lookback_days + 5:
            raise DomainValidationError(
                f"Insufficient overlapping trading days ({len(common_dates)}) across universe."
            )

        # Build adjusted price matrix (T x N) & simple daily return matrix ((T-1) x N)
        px_mat = np.asarray(
            [
                [float(adj_closes_by_iid[c.instrument_id][d]) for c in constituents]
                for d in common_dates
            ],
            dtype=float,
        )
        ret_mat = np.diff(px_mat, axis=0) / px_mat[:-1, :]
        # ret_mat[k] corresponds to return from common_dates[k] -> common_dates[k+1]
        # To prevent ANY look-ahead bias at date index t (common_dates[t]), in-sample returns
        # are strictly ret_mat[t - lookback_days : t - 1] (closes up to t-1, never t+1!).

        n_assets = len(constituents)
        fee_rate = float(fee_bps) / 10000.0
        slip_rate = float(slippage_bps) / 10000.0

        cur_shares = np.zeros(n_assets, dtype=float)
        cur_cash = float(initial_capital)
        total_fees_paid = 0.0
        total_slip_paid = 0.0
        total_traded_notional = 0.0
        rebalance_events: list[dict[str, object]] = []
        oos_equity_curve: list[dict[str, object]] = []
        last_rebal_idx: int | None = None
        last_rebal_date: date | None = None

        def _is_scheduled_rebal(day_idx: int, d_cur: date) -> bool:
            if last_rebal_idx is None or last_rebal_date is None:
                return True
            if rebalance_every_n_days is not None and rebalance_every_n_days > 0:
                return (day_idx - last_rebal_idx) >= rebalance_every_n_days
            if clean_freq == "WEEKLY":
                return d_cur.isocalendar()[:2] != last_rebal_date.isocalendar()[:2]
            if clean_freq == "MONTHLY":
                return (d_cur.year, d_cur.month) != (last_rebal_date.year, last_rebal_date.month)
            if clean_freq == "QUARTERLY":
                q_cur = (d_cur.month - 1) // 3
                q_prev = (last_rebal_date.month - 1) // 3
                return (d_cur.year, q_cur) != (last_rebal_date.year, q_prev)
            return False

        target_w_active = np.zeros(n_assets, dtype=float)
        thresh_f = float(rebalance_threshold_pct)
        warnings: list[str] = []

        for t_idx in range(lookback_days, len(common_dates)):
            d_cur = common_dates[t_idx]
            prices_t = px_mat[t_idx, :]
            port_eq = cur_cash + float(np.sum(cur_shares * prices_t))
            cur_w = (cur_shares * prices_t) / port_eq if port_eq > 0 else np.zeros(n_assets)

            max_drift = (
                float(np.max(np.abs(cur_w - target_w_active)))
                if last_rebal_idx is not None
                else 1.0
            )
            should_rebal = False
            if last_rebal_idx is None:
                should_rebal = True
            elif clean_freq == "THRESHOLD":
                should_rebal = max_drift >= thresh_f
            elif clean_freq == "HYBRID":
                should_rebal = _is_scheduled_rebal(t_idx, d_cur) or (max_drift >= thresh_f)
            else:
                should_rebal = _is_scheduled_rebal(t_idx, d_cur)

            if should_rebal and port_eq > 0:
                # Strictly historical estimation window ending at t_idx - 1 (zero look-ahead)
                est_slice = ret_mat[max(0, t_idx - lookback_days) : t_idx - 1, :]
                new_w: np.ndarray | None
                if clean_method == "USER_DEFINED":
                    if not user_weights_by_instrument:
                        raise DomainValidationError(
                            "USER_DEFINED requires user_weights_by_instrument."
                        )
                    new_w = np.asarray(
                        [
                            float(user_weights_by_instrument.get(c.instrument_id, ZERO))
                            for c in constituents
                        ],
                        dtype=float,
                    )
                    solver_st = "ANALYTICAL"
                else:
                    cov_est = estimate_covariance_matrix(
                        est_slice, method=covariance_method, periods_per_year=252.0
                    )
                    exp_ret_m = (
                        "HISTORICAL_MEAN"
                        if (clean_method == "MEAN_VARIANCE" and expected_return_method == "NONE")
                        else expected_return_method
                    )
                    exp_est = estimate_expected_returns(
                        est_slice,
                        cov_est.cov_ann,
                        method=exp_ret_m,
                        periods_per_year=252.0,
                    )
                    s_res = solve_portfolio_weights(
                        method=clean_method,
                        cov_ann=cov_est.cov_ann,
                        mu_ann=exp_est.mu_ann if clean_method == "MEAN_VARIANCE" else None,
                        se_ann=exp_est.se_ann if clean_method == "MEAN_VARIANCE" else None,
                        constituents=constituents,
                        cash_reserve_pct=cash_reserve_pct,
                        max_position_pct=max_position_pct,
                        max_sector_pct=max_sector_pct,
                    )
                    solver_st = s_res.solver_status
                    new_w = s_res.weights if s_res.weights is not None else None

                if new_w is not None:
                    # Scale target notional if needed to preserve cash_reserve_pct after costs
                    target_notional = new_w * port_eq
                    delta_notional = target_notional - (cur_shares * prices_t)
                    traded_val = float(np.sum(np.abs(delta_notional)))
                    # Scale down buys if fees+slippage would dip into cash_reserve_pct
                    min_cash = float(cash_reserve_pct) * port_eq
                    est_fee = traded_val * fee_rate
                    est_slip = traded_val * slip_rate
                    if cur_cash - float(np.sum(delta_notional)) - est_fee - est_slip < min_cash:
                        avail_risky = max(0.0, port_eq - min_cash - est_fee - est_slip)
                        scale_f = avail_risky / max(1e-12, float(np.sum(target_notional)))
                        target_notional = target_notional * min(1.0, scale_f)
                        delta_notional = target_notional - (cur_shares * prices_t)
                        traded_val = float(np.sum(np.abs(delta_notional)))
                        est_fee = traded_val * fee_rate
                        est_slip = traded_val * slip_rate

                    cur_shares = target_notional / prices_t
                    cur_cash = port_eq - float(np.sum(target_notional)) - est_fee - est_slip
                    total_fees_paid += est_fee
                    total_slip_paid += est_slip
                    total_traded_notional += traded_val
                    target_w_active = new_w
                    last_rebal_idx = t_idx
                    last_rebal_date = d_cur
                    rebalance_events.append(
                        {
                            "date": d_cur.isoformat(),
                            "solver_status": solver_st,
                            "traded_notional": _safe_dec(traded_val),
                            "fees": _safe_dec(est_fee),
                            "slippage": _safe_dec(est_slip),
                        }
                    )
                else:
                    warnings.append(
                        f"Skipped rebalance on {d_cur.isoformat()}: optimizer {solver_st}."
                    )

            eq_after = cur_cash + float(np.sum(cur_shares * prices_t))
            oos_equity_curve.append(
                {
                    "date": d_cur.isoformat(),
                    "equity": _safe_dec(eq_after),
                    "cash": _safe_dec(cur_cash),
                }
            )

        eq_series = np.asarray(
            [float(str(pt["equity"])) for pt in oos_equity_curve if pt["equity"] is not None],
            dtype=float,
        )
        oos_rets = np.diff(eq_series) / eq_series[:-1] if len(eq_series) >= 2 else np.zeros(0)
        ppy_pair = compute_periods_per_year("1d")
        ppy = float(ppy_pair[0]) if ppy_pair is not None else 252.0
        perf = compute_performance_summary(oos_rets, periods_per_year=ppy)
        avg_eq = float(np.mean(eq_series)) if len(eq_series) > 0 else float(initial_capital)
        total_turnover_pct = ((total_traded_notional / 2.0) / max(1e-12, avg_eq)) * 100.0

        # Optional Benchmark comparison over identical OOS dates
        benchmark_summary: dict[str, object] | None = None
        if benchmark_instrument_id is not None:
            b_inst = session.get(InstrumentModel, benchmark_instrument_id)
            if b_inst is None:
                raise ResourceNotFoundError(f"Benchmark '{benchmark_instrument_id}' not found.")
            b_adj = self._ca.compute_adjusted_series(
                session,
                benchmark_instrument_id,
                timeframe="1d",
                start=start_utc,
                end=end_utc,
                include_dividends=True,
                eligibility_policy="VERIFIED_ONLY",
                cutoff_mode="POINT_IN_TIME",
            )
            b_map = {b.local_date: float(b.adjusted_close) for b in b_adj.bars}
            oos_dates = common_dates[lookback_days:]
            b_aligned = [b_map[d] for d in oos_dates if d in b_map]
            if len(b_aligned) == len(oos_dates) and len(b_aligned) >= 2:
                b_rets = np.diff(np.asarray(b_aligned)) / np.asarray(b_aligned[:-1])
                b_perf = compute_performance_summary(b_rets, periods_per_year=ppy)
                benchmark_summary = {
                    "symbol": f"{b_inst.exchange}:{b_inst.symbol}",
                    "status": "AVAILABLE",
                    **b_perf,
                }
            else:
                benchmark_summary = {
                    "symbol": f"{b_inst.exchange}:{b_inst.symbol}",
                    "status": "UNAVAILABLE",
                }

        result: dict[str, object] = {
            "account_id": str(account_id),
            "simulation_name": clean_name,
            "simulation_kind": "HISTORICAL_BACKTEST",
            "is_simulation": True,
            "orders_submitted": 0,
            "holdings_mutated": False,
            "as_of_utc": eval_now.isoformat(),
            "base_currency": account.base_currency,
            "optimization_method": clean_method,
            "rebalance_frequency": clean_freq,
            "rebalance_threshold_pct": format_decimal(
                round_money(rebalance_threshold_pct * _PCT_HUNDRED)
            ),
            "lookback_days": lookback_days,
            "rebalance_count": len(rebalance_events),
            "estimated_turnover_pct": _safe_dec(total_turnover_pct),
            "estimated_total_fees": _safe_dec(total_fees_paid),
            "estimated_slippage_cost": _safe_dec(total_slip_paid),
            "performance": perf,
            "benchmark": benchmark_summary,
            "rebalance_events": rebalance_events,
            "oos_equity_curve": oos_equity_curve[-300:],
            "warnings": warnings,
        }

        if persist:
            sim_row = PortfolioRebalanceSimulationModel(
                account_id=account_id,
                construction_run_id=None,
                simulation_name=clean_name,
                simulation_kind="HISTORICAL_BACKTEST",
                is_simulation=True,
                as_of_utc=eval_now,
                base_currency=account.base_currency,
                rebalance_frequency=clean_freq,
                rebalance_threshold_pct=rebalance_threshold_pct,
                estimated_turnover_pct=round_money(Decimal(f"{total_turnover_pct:.8f}")),
                estimated_total_fees=round_money(Decimal(f"{total_fees_paid:.8f}")),
                estimated_slippage_cost=round_money(Decimal(f"{total_slip_paid:.8f}")),
                idempotency_key=eff_key[:128],
                result_json=result,
                created_at=datetime.now(UTC),
            )
            session.add(sim_row)
            session.flush()
            result["simulation_id"] = str(sim_row.id)
            self._audit.record(
                session,
                request_id=request_id,
                event_type="PORTFOLIO_REBALANCE_BACKTEST_RUN",
                entity_type="portfolio_rebalance_simulation",
                entity_id=str(sim_row.id),
                payload={
                    "simulation_kind": "HISTORICAL_BACKTEST",
                    "optimization_method": clean_method,
                    "rebalance_count": len(rebalance_events),
                },
            )
        return result

    def list_simulations(
        self, session: Session, account_id: uuid.UUID, *, limit: int = 50
    ) -> list[dict[str, object]]:
        """List persisted research-only rebalancing previews and backtests."""
        rows = list(
            session.execute(
                select(PortfolioRebalanceSimulationModel)
                .where(PortfolioRebalanceSimulationModel.account_id == account_id)
                .order_by(PortfolioRebalanceSimulationModel.created_at.desc())
                .limit(limit)
            )
            .scalars()
            .all()
        )
        return [
            {
                "id": str(r.id),
                "account_id": str(r.account_id),
                "simulation_name": r.simulation_name,
                "simulation_kind": r.simulation_kind,
                "is_simulation": bool(r.is_simulation),
                "rebalance_frequency": r.rebalance_frequency,
                "estimated_turnover_pct": (
                    format_decimal(r.estimated_turnover_pct)
                    if r.estimated_turnover_pct is not None
                    else None
                ),
                "estimated_total_fees": (
                    format_decimal(r.estimated_total_fees)
                    if r.estimated_total_fees is not None
                    else None
                ),
                "estimated_slippage_cost": (
                    format_decimal(r.estimated_slippage_cost)
                    if r.estimated_slippage_cost is not None
                    else None
                ),
                "as_of_utc": _ensure_utc(r.as_of_utc).isoformat(),
                "created_at": _ensure_utc(r.created_at).isoformat(),
                "result": r.result_json,
            }
            for r in rows
        ]
