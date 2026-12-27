"""Phase 11 controlled rebalance workflow, OMS orchestration, health, attribution & recovery."""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, Decimal
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.config import Settings
from backend.core.domain import (
    ExecutionEnvironment,
    MarketRegion,
    OrderSide,
    OrderStatus,
    OrderType,
    TimeInForce,
)
from backend.core.exceptions import (
    ConflictError,
    DomainValidationError,
    LiveTradingDisabledError,
    ResourceNotFoundError,
)
from backend.core.money import ZERO, format_decimal, quantize_to_step, round_money
from backend.execution.fees import FeeScheduleService
from backend.execution.oms import OrderManagementService
from backend.execution.operations_report import PaperOperationsReportService
from backend.execution.reconciliation import ExecutionReconciliationService
from backend.governance.service import PromotionGovernanceService
from backend.portfolio.ledger import PortfolioAccountingService
from backend.portfolio_lifecycle.service import PortfolioLifecycleService
from backend.risk.advanced_metrics import AdvancedRiskMetricsService
from backend.risk.limits import PortfolioRiskLimitService
from backend.risk.policies import RiskPolicyService
from backend.risk.portfolio_intelligence import PortfolioIntelligenceService
from backend.storage.models.instruments import InstrumentModel
from backend.storage.models.market_data import OhlcvBarModel
from backend.storage.models.orders_and_audit import OrderFillModel, OrderModel
from backend.storage.models.portfolio import (
    JournalEntryModel,
    LedgerPostingModel,
    PortfolioAccountModel,
)
from backend.storage.models.portfolio_lifecycle import (
    PortfolioAllocationAuditEventModel,
    PortfolioAllocationVersionModel,
    PortfolioHealthCheckModel,
    PortfolioRebalanceOrderLinkModel,
    PortfolioRebalanceProposalModel,
)

_PCT_HUNDRED = Decimal("100")
_BPS_SCALE = Decimal("10000")


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _dec_str(val: Decimal | None) -> str | None:
    return format_decimal(val) if val is not None else None


def _normalize_strat_rows(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    for row in rows:
        norm: dict[str, object] = {}
        for k, v in row.items():
            norm[k] = format_decimal(v) if isinstance(v, Decimal) else v
        out.append(norm)
    return out


class PortfolioOrchestrationService:
    """Connects approved Phase 11 allocations to OMS, risk, health, attribution & recovery."""

    def __init__(self, *, settings: Settings) -> None:
        self._settings = settings
        self._gov = PromotionGovernanceService(settings=settings)
        self._lifecycle = PortfolioLifecycleService(settings=settings)
        self._intel = PortfolioIntelligenceService(settings=settings)
        self._limits = PortfolioRiskLimitService(settings=settings)
        self._risk_metrics = AdvancedRiskMetricsService(settings=settings)
        self._ops = PaperOperationsReportService(settings=settings)
        self._recon = ExecutionReconciliationService(settings=settings)
        self._ledger = PortfolioAccountingService()
        self._fees = FeeScheduleService()
        self._risk_policies = RiskPolicyService()
        self._oms = OrderManagementService(settings=settings)

    def _assert_paper_runtime(self, account: PortfolioAccountModel) -> None:
        if self._settings.LIVE_TRADING_ENABLED:
            raise LiveTradingDisabledError("LIVE_TRADING_ENABLED must remain permanently false.")
        if account.environment.upper() != "PAPER":
            raise DomainValidationError("Only PAPER accounts can execute Phase 11 proposals.")

    def _serialize_proposal(
        self,
        row: PortfolioRebalanceProposalModel,
        *,
        links: list[PortfolioRebalanceOrderLinkModel] | None = None,
    ) -> dict[str, object]:
        return {
            "id": str(row.id),
            "account_id": str(row.account_id),
            "allocation_version_id": str(row.allocation_version_id),
            "proposal_name": row.proposal_name,
            "status": row.status,
            "as_of_utc": row.as_of_utc.isoformat(),
            "rebalance_threshold_pct": format_decimal(row.rebalance_threshold_pct),
            "min_trade_value": format_decimal(row.min_trade_value),
            "slippage_bps": format_decimal(row.slippage_bps),
            "fee_schedule_code": row.fee_schedule_code,
            "total_equity": format_decimal(row.total_equity),
            "available_cash": format_decimal(row.available_cash),
            "reserved_cash": format_decimal(row.reserved_cash),
            "max_abs_drift_pct": format_decimal(row.max_abs_drift_pct),
            "estimated_turnover_pct": format_decimal(row.estimated_turnover_pct),
            "estimated_total_fees": format_decimal(row.estimated_total_fees),
            "estimated_slippage_cost": format_decimal(row.estimated_slippage_cost),
            "proposed_orders": list(row.proposed_orders_json or []),
            "rejected_orders": list(row.rejected_orders_json or []),
            "exposure_before": dict(row.exposure_before_json or {}),
            "exposure_after": dict(row.exposure_after_json or {}),
            "risk_check_summary": dict(row.risk_check_summary_json or {}),
            "created_by": row.created_by,
            "approved_by": row.approved_by,
            "reviewer_role": row.reviewer_role,
            "approval_notes": row.approval_notes,
            "rejection_reason": row.rejection_reason,
            "approved_at": row.approved_at.isoformat() if row.approved_at else None,
            "executed_by": row.executed_by,
            "executed_at": row.executed_at.isoformat() if row.executed_at else None,
            "execution_summary": (
                dict(row.execution_summary_json) if row.execution_summary_json is not None else None
            ),
            "linked_orders": [
                {
                    "order_id": str(lnk.order_id),
                    "instrument_id": str(lnk.instrument_id),
                    "strategy_id": lnk.strategy_id,
                    "side": lnk.side,
                    "requested_quantity": format_decimal(lnk.requested_quantity),
                    "reference_price": format_decimal(lnk.reference_price),
                    "child_idempotency_key": lnk.child_idempotency_key,
                    "oms_status_at_submit": lnk.oms_status_at_submit,
                }
                for lnk in (links or [])
            ],
            "idempotency_key": row.idempotency_key,
            "created_at": row.created_at.isoformat(),
            "updated_at": row.updated_at.isoformat(),
        }

    def _serialize_health(self, row: PortfolioHealthCheckModel) -> dict[str, object]:
        return {
            "id": str(row.id),
            "account_id": str(row.account_id),
            "allocation_version_id": (
                str(row.allocation_version_id) if row.allocation_version_id else None
            ),
            "overall_status": row.overall_status,
            "blocks_new_orders": row.blocks_new_orders,
            "strategy_health": list(row.strategy_health_json or []),
            "portfolio_metrics": dict(row.portfolio_metrics_json or {}),
            "breaches": list(row.breaches_json or []),
            "reconciliation_summary": dict(row.reconciliation_summary_json or {}),
            "idempotency_key": row.idempotency_key,
            "evaluated_at": row.evaluated_at.isoformat(),
        }

    def _latest_acknowledged_health_id(
        self, session: Session, account_id: uuid.UUID
    ) -> uuid.UUID | None:
        ev = (
            session.execute(
                select(PortfolioAllocationAuditEventModel)
                .where(
                    PortfolioAllocationAuditEventModel.account_id == account_id,
                    PortfolioAllocationAuditEventModel.event_type == "HEALTH_BREACH_ACKNOWLEDGED",
                )
                .order_by(
                    PortfolioAllocationAuditEventModel.occurred_at.desc(),
                    PortfolioAllocationAuditEventModel.id.desc(),
                )
                .limit(1)
            )
            .scalars()
            .first()
        )
        if ev is None:
            return None
        raw_id = (ev.details_json or {}).get("health_check_id")
        if raw_id is None:
            return None
        try:
            return uuid.UUID(str(raw_id))
        except ValueError:
            return None

    # ------------------------------------------------------------------
    # 1. Controlled Rebalance Proposal -> Approval -> OMS Execution
    # ------------------------------------------------------------------
    def create_rebalance_proposal(
        self,
        session: Session,
        account_id: uuid.UUID,
        *,
        allocation_version_id: uuid.UUID,
        proposal_name: str,
        rebalance_threshold_pct: Decimal = Decimal("0.02"),
        min_trade_value: Decimal = Decimal("1000"),
        slippage_bps: Decimal = Decimal("5"),
        max_position_pct: Decimal = Decimal("0.40"),
        max_sector_pct: Decimal = Decimal("0.60"),
        fee_schedule_code: str | None = None,
        as_of_utc: datetime | None = None,
        provided_token: str | None = None,
        idempotency_key: str | None = None,
        request_id: str = "p11-rebal-propose",
    ) -> dict[str, object]:
        """Generate an operator-reviewable rebalance proposal (never submits OMS orders)."""
        eval_now = _ensure_utc(as_of_utc) if as_of_utc else datetime.now(UTC)
        account = session.get(PortfolioAccountModel, account_id)
        if account is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")
        self._assert_paper_runtime(account)

        actor, actor_role = self._gov.validate_reviewer_authorization(
            required_action="VERSION_CREATE",
            provided_token=provided_token,
        )
        eff_key = (
            idempotency_key.strip()
            if idempotency_key and idempotency_key.strip()
            else f"p11-prop-{uuid.uuid4()}"
        )
        existing = session.execute(
            select(PortfolioRebalanceProposalModel).where(
                PortfolioRebalanceProposalModel.idempotency_key == eff_key
            )
        ).scalar_one_or_none()
        if existing is not None:
            links = list(
                session.execute(
                    select(PortfolioRebalanceOrderLinkModel).where(
                        PortfolioRebalanceOrderLinkModel.proposal_id == existing.id
                    )
                )
                .scalars()
                .all()
            )
            return self._serialize_proposal(existing, links=links)

        clean_name = proposal_name.strip()
        if not clean_name:
            raise DomainValidationError("proposal_name must be non-empty.")

        ver = session.get(PortfolioAllocationVersionModel, allocation_version_id)
        if ver is None or ver.account_id != account.id:
            raise ResourceNotFoundError(
                f"Allocation version '{allocation_version_id}' not found on account."
            )
        if ver.lifecycle_status not in {"APPROVED", "ACTIVE_PAPER"}:
            raise DomainValidationError(
                f"Cannot create rebalance proposal from allocation in status "
                f"'{ver.lifecycle_status}'; explicit approval required first."
            )

        intel = self._intel.analyze_portfolio(session, account.id, as_of_utc=eval_now)
        if not intel["valuation_complete"] or intel["total_equity"] is None:
            raise DomainValidationError(
                "Cannot propose rebalance while portfolio market valuation is incomplete."
            )
        total_equity = Decimal(str(intel["total_equity"]))
        if total_equity <= ZERO:
            raise DomainValidationError("Account equity must be positive for rebalancing.")
        cash_bal = Decimal(str(intel["cash_balance"]))
        reserved_cash = Decimal(str(intel["reserved_cash"]))
        available_cash = round_money(max(ZERO, cash_bal - reserved_cash))

        limit_eval = self._limits.evaluate_limits(
            session, account.id, as_of_utc=eval_now, persist_breaches=False
        )
        health = self.evaluate_portfolio_health(
            session, account.id, allocation_version_id=ver.id, as_of_utc=eval_now
        )
        critical_blocked = bool(health["blocks_new_orders"])

        raw_pos = intel.get("positions")
        pos_by_iid: dict[uuid.UUID, dict[str, object]] = {}
        for p in raw_pos if isinstance(raw_pos, list) else []:
            if isinstance(p, dict):
                pos_by_iid[uuid.UUID(str(p["instrument_id"]))] = p

        # Aggregate target weights per instrument and preserve primary strategy
        tgt_by_iid: dict[uuid.UUID, Decimal] = defaultdict(lambda: ZERO)
        strategy_for_iid: dict[uuid.UUID, str] = {}
        for entry in ver.target_allocations_json or []:
            if not isinstance(entry, dict):
                continue
            iid = uuid.UUID(str(entry["instrument_id"]))
            w = Decimal(str(entry.get("target_weight", "0")))
            tgt_by_iid[iid] = round_money(tgt_by_iid[iid] + w)
            strategy_for_iid.setdefault(iid, str(entry.get("strategy_id") or "UNASSIGNED"))

        all_iids = sorted(set(pos_by_iid.keys()) | set(tgt_by_iid.keys()), key=str)
        self._fees.seed_defaults(session)
        eval_date = eval_now.date()

        proposed_sells: list[dict[str, object]] = []
        buy_candidates: list[dict[str, object]] = []
        rejected_orders: list[dict[str, object]] = []
        sector_target_sums: dict[str, Decimal] = defaultdict(lambda: ZERO)
        max_abs_drift = ZERO
        est_after_mv_by_iid: dict[uuid.UUID, Decimal] = {}

        # Validate sector caps on targets before generating buys
        inst_cache: dict[uuid.UUID, InstrumentModel] = {}
        for iid in all_iids:
            inst = session.get(InstrumentModel, iid)
            if inst is None:
                raise ResourceNotFoundError(f"Instrument '{iid}' not found.")
            inst_cache[iid] = inst
            sec = (inst.sector or "UNCLASSIFIED").upper()
            tw = tgt_by_iid.get(iid, ZERO)
            sector_target_sums[sec] = round_money(sector_target_sums[sec] + tw)

        proposal_id = uuid.uuid4()
        order_seq = 0
        for iid in all_iids:
            inst = inst_cache[iid]
            sec = (inst.sector or "UNCLASSIFIED").upper()
            tgt_w = tgt_by_iid.get(iid, ZERO)
            cur_qty = Decimal(str(pos_by_iid[iid]["quantity"])) if iid in pos_by_iid else ZERO
            cur_mv = Decimal(str(pos_by_iid[iid]["market_value"])) if iid in pos_by_iid else ZERO
            cur_w = round_money(cur_mv / total_equity)
            drift = round_money(cur_w - tgt_w)
            if abs(drift) > max_abs_drift:
                max_abs_drift = abs(drift)
            est_after_mv_by_iid[iid] = cur_mv

            # Check instrument eligibility & latest market data quality
            if not inst.is_active:
                rejected_orders.append(
                    {
                        "instrument_id": str(iid),
                        "symbol": f"{inst.exchange}:{inst.symbol}",
                        "reason": "Instrument is inactive.",
                    }
                )
                continue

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
                rejected_orders.append(
                    {
                        "instrument_id": str(iid),
                        "symbol": f"{inst.exchange}:{inst.symbol}",
                        "reason": "Missing valid market price bar <= as_of_utc.",
                    }
                )
                continue
            age_hours = (eval_now - _ensure_utc(bar.bar_timestamp)).total_seconds() / 3600.0
            if age_hours > float(self._settings.PAPER_MAX_BAR_AGE_HOURS):
                rejected_orders.append(
                    {
                        "instrument_id": str(iid),
                        "symbol": f"{inst.exchange}:{inst.symbol}",
                        "reason": f"Market data is stale ({age_hours:.1f}h old).",
                    }
                )
                continue

            if tgt_w > max_position_pct:
                rejected_orders.append(
                    {
                        "instrument_id": str(iid),
                        "symbol": f"{inst.exchange}:{inst.symbol}",
                        "reason": (
                            f"Target weight ({tgt_w}) exceeds "
                            f"max_position_pct ({max_position_pct})."
                        ),
                    }
                )
                continue
            if sector_target_sums[sec] > max_sector_pct + Decimal("0.0001") and tgt_w > ZERO:
                rejected_orders.append(
                    {
                        "instrument_id": str(iid),
                        "symbol": f"{inst.exchange}:{inst.symbol}",
                        "reason": (
                            f"Sector '{sec}' weight ({sector_target_sums[sec]}) exceeds "
                            f"max_sector_pct ({max_sector_pct})."
                        ),
                    }
                )
                continue

            if abs(drift) < rebalance_threshold_pct and cur_qty > ZERO:
                continue

            tgt_mv = round_money(tgt_w * total_equity)
            delta_val = round_money(tgt_mv - cur_mv)
            if abs(delta_val) < min_trade_value:
                if delta_val != ZERO:
                    rejected_orders.append(
                        {
                            "instrument_id": str(iid),
                            "symbol": f"{inst.exchange}:{inst.symbol}",
                            "reason": (
                                f"Suggested delta ({abs(delta_val)}) < "
                                f"min_trade_value ({min_trade_value})."
                            ),
                        }
                    )
                continue

            px = bar.close
            lot_sz = inst.lot_size if inst.lot_size > ZERO else Decimal("1")
            qty = quantize_to_step(abs(delta_val) / px, lot_sz, rounding=ROUND_DOWN)
            if delta_val < ZERO:
                qty = min(cur_qty, qty)
            if qty <= ZERO:
                continue

            side = OrderSide.SELL if delta_val < ZERO else OrderSide.BUY
            notional = round_money(qty * px)
            if notional < min_trade_value:
                rejected_orders.append(
                    {
                        "instrument_id": str(iid),
                        "symbol": f"{inst.exchange}:{inst.symbol}",
                        "side": side.value,
                        "reason": (
                            f"Lot-rounded notional ({notional}) < "
                            f"min_trade_value ({min_trade_value})."
                        ),
                    }
                )
                continue

            if side == OrderSide.BUY and critical_blocked:
                rejected_orders.append(
                    {
                        "instrument_id": str(iid),
                        "symbol": f"{inst.exchange}:{inst.symbol}",
                        "side": "BUY",
                        "requested_quantity": format_decimal(qty),
                        "reason": "Blocked by active CRITICAL portfolio health/risk breach.",
                    }
                )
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
            order_seq += 1
            intent: dict[str, object] = {
                "sequence": order_seq,
                "instrument_id": str(iid),
                "symbol": f"{inst.exchange}:{inst.symbol}",
                "strategy_id": strategy_for_iid.get(iid, "P11_ORCH"),
                "side": side.value,
                "quantity": format_decimal(qty),
                "reference_price": format_decimal(px),
                "estimated_notional": format_decimal(notional),
                "estimated_fees": format_decimal(fees.total_fees_and_taxes),
                "estimated_slippage_cost": format_decimal(slip_cost),
                "fee_schedule_code": fees.schedule_id,
                "child_idempotency_key": f"p11-prop-{proposal_id}-{order_seq}-{side.value}",
            }
            if side == OrderSide.SELL:
                proposed_sells.append(intent)
                est_after_mv_by_iid[iid] = max(ZERO, round_money(cur_mv - notional))
            else:
                buy_candidates.append(intent)

        # Enforce cash reserve floor using available cash + net SELL proceeds
        min_cash_required = round_money(ver.cash_reserve_pct * total_equity)
        sell_net_proceeds = sum(
            (
                Decimal(str(o["estimated_notional"]))
                - Decimal(str(o["estimated_fees"]))
                - Decimal(str(o["estimated_slippage_cost"]))
                for o in proposed_sells
            ),
            ZERO,
        )
        buy_budget = max(ZERO, round_money(available_cash + sell_net_proceeds - min_cash_required))
        accepted_buys: list[dict[str, object]] = []
        spent_buys = ZERO
        for bo in buy_candidates:
            need = (
                Decimal(str(bo["estimated_notional"]))
                + Decimal(str(bo["estimated_fees"]))
                + Decimal(str(bo["estimated_slippage_cost"]))
            )
            if spent_buys + need <= buy_budget:
                spent_buys += need
                accepted_buys.append(bo)
                b_iid = uuid.UUID(str(bo["instrument_id"]))
                est_after_mv_by_iid[b_iid] = round_money(
                    est_after_mv_by_iid.get(b_iid, ZERO) + Decimal(str(bo["estimated_notional"]))
                )
            else:
                rejected_orders.append(
                    {
                        "instrument_id": bo["instrument_id"],
                        "symbol": bo["symbol"],
                        "side": "BUY",
                        "requested_quantity": bo["quantity"],
                        "reason": (
                            f"Insufficient available cash after "
                            f"{format_decimal(ver.cash_reserve_pct)} cash_reserve_pct "
                            f"({buy_budget} remaining)."
                        ),
                    }
                )

        proposed_orders = [*proposed_sells, *accepted_buys]
        total_traded = sum((Decimal(str(o["estimated_notional"])) for o in proposed_orders), ZERO)
        est_fees = sum((Decimal(str(o["estimated_fees"])) for o in proposed_orders), ZERO)
        est_slip = sum((Decimal(str(o["estimated_slippage_cost"])) for o in proposed_orders), ZERO)
        turnover_pct = round_money((total_traded / total_equity) * _PCT_HUNDRED)

        after_mv_total = sum(est_after_mv_by_iid.values(), ZERO)
        after_cash = round_money(available_cash + sell_net_proceeds - spent_buys)
        exposure_before = {
            "gross_exposure_pct": intel.get("gross_exposure_pct"),
            "cash_balance": format_decimal(cash_bal),
            "available_cash": format_decimal(available_cash),
        }
        exposure_after = {
            "projected_gross_exposure_pct": format_decimal(
                round_money((after_mv_total / total_equity) * _PCT_HUNDRED)
            ),
            "projected_available_cash": format_decimal(max(ZERO, after_cash)),
            "projected_cash_pct": format_decimal(
                round_money((max(ZERO, after_cash) / total_equity) * _PCT_HUNDRED)
            ),
        }
        risk_summary: dict[str, object] = {
            "overall_limit_status": limit_eval["overall_status"],
            "health_status": health["overall_status"],
            "blocked_by_critical_breach": critical_blocked,
            "orders_submitted": 0,
            "holdings_mutated": False,
        }

        now_utc = datetime.now(UTC)
        row = PortfolioRebalanceProposalModel(
            id=proposal_id,
            account_id=account.id,
            allocation_version_id=ver.id,
            proposal_name=clean_name[:128],
            status="PROPOSED",
            as_of_utc=eval_now,
            rebalance_threshold_pct=round_money(rebalance_threshold_pct),
            min_trade_value=round_money(min_trade_value),
            slippage_bps=round_money(slippage_bps),
            fee_schedule_code=fee_schedule_code,
            total_equity=round_money(total_equity),
            available_cash=available_cash,
            reserved_cash=reserved_cash,
            max_abs_drift_pct=round_money(max_abs_drift * _PCT_HUNDRED),
            estimated_turnover_pct=turnover_pct,
            estimated_total_fees=round_money(est_fees),
            estimated_slippage_cost=round_money(est_slip),
            proposed_orders_json=proposed_orders,
            rejected_orders_json=rejected_orders,
            exposure_before_json=exposure_before,
            exposure_after_json=exposure_after,
            risk_check_summary_json=risk_summary,
            created_by=actor,
            idempotency_key=eff_key,
            created_at=now_utc,
            updated_at=now_utc,
        )
        session.add(row)
        session.flush()

        self._lifecycle._record_audit(
            session,
            account_id=account.id,
            allocation_version_id=ver.id,
            proposal_id=row.id,
            event_type="REBALANCE_PROPOSAL_CREATED",
            from_state=None,
            to_state="PROPOSED",
            actor=actor,
            actor_role=actor_role,
            request_id=request_id,
            reason=f"Created proposal '{clean_name}' ({len(proposed_orders)} orders previewed).",
            details={
                "proposed_count": len(proposed_orders),
                "rejected_count": len(rejected_orders),
            },
            occurred_at=now_utc,
        )
        return self._serialize_proposal(row, links=[])

    def approve_rebalance_proposal(
        self,
        session: Session,
        proposal_id: uuid.UUID,
        *,
        reason: str,
        notes: str | None = None,
        provided_token: str | None = None,
        request_id: str = "p11-rebal-approve",
    ) -> dict[str, object]:
        """Explicitly approve a proposed rebalance before paper OMS submission."""
        if not reason.strip():
            raise DomainValidationError("Explicit approval reason is required.")
        actor, actor_role = self._gov.validate_reviewer_authorization(
            required_action="REVIEW_APPROVE", provided_token=provided_token
        )
        prop = session.execute(
            select(PortfolioRebalanceProposalModel)
            .where(PortfolioRebalanceProposalModel.id == proposal_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if prop is None:
            raise ResourceNotFoundError(f"Rebalance proposal '{proposal_id}' not found.")

        links = list(
            session.execute(
                select(PortfolioRebalanceOrderLinkModel).where(
                    PortfolioRebalanceOrderLinkModel.proposal_id == prop.id
                )
            )
            .scalars()
            .all()
        )
        if prop.status == "APPROVED":
            return self._serialize_proposal(prop, links=links)
        if prop.status != "PROPOSED":
            raise ConflictError(f"Cannot approve rebalance proposal in status '{prop.status}'.")

        ver = session.get(PortfolioAllocationVersionModel, prop.allocation_version_id)
        if ver is None or ver.lifecycle_status not in {"APPROVED", "ACTIVE_PAPER"}:
            raise DomainValidationError(
                "Allocation version is no longer APPROVED or ACTIVE_PAPER; "
                "proposal cannot be approved."
            )

        now_utc = datetime.now(UTC)
        prop.status = "APPROVED"
        prop.approved_by = actor
        prop.reviewer_role = actor_role
        prop.approval_notes = (notes or reason)[:500]
        prop.approved_at = now_utc
        prop.updated_at = now_utc
        session.flush()

        self._lifecycle._record_audit(
            session,
            account_id=prop.account_id,
            allocation_version_id=prop.allocation_version_id,
            proposal_id=prop.id,
            event_type="REBALANCE_PROPOSAL_APPROVED",
            from_state="PROPOSED",
            to_state="APPROVED",
            actor=actor,
            actor_role=actor_role,
            request_id=request_id,
            reason=reason,
            occurred_at=now_utc,
        )
        return self._serialize_proposal(prop, links=links)

    def reject_rebalance_proposal(
        self,
        session: Session,
        proposal_id: uuid.UUID,
        *,
        reason: str,
        provided_token: str | None = None,
        request_id: str = "p11-rebal-reject",
    ) -> dict[str, object]:
        if not reason.strip():
            raise DomainValidationError("Explicit rejection reason is required.")
        actor, actor_role = self._gov.validate_reviewer_authorization(
            required_action="REVIEW_REJECT", provided_token=provided_token
        )
        prop = session.execute(
            select(PortfolioRebalanceProposalModel)
            .where(PortfolioRebalanceProposalModel.id == proposal_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if prop is None:
            raise ResourceNotFoundError(f"Rebalance proposal '{proposal_id}' not found.")
        if prop.status not in {"PROPOSED", "APPROVED"}:
            raise ConflictError(f"Cannot reject proposal in status '{prop.status}'.")
        from_state = prop.status
        now_utc = datetime.now(UTC)
        prop.status = "REJECTED"
        prop.rejection_reason = reason[:500]
        prop.updated_at = now_utc
        session.flush()

        self._lifecycle._record_audit(
            session,
            account_id=prop.account_id,
            allocation_version_id=prop.allocation_version_id,
            proposal_id=prop.id,
            event_type="REBALANCE_PROPOSAL_REJECTED",
            from_state=from_state,
            to_state="REJECTED",
            actor=actor,
            actor_role=actor_role,
            request_id=request_id,
            reason=reason,
            occurred_at=now_utc,
        )
        return self._serialize_proposal(prop, links=[])

    def execute_rebalance_proposal(
        self,
        session: Session,
        proposal_id: uuid.UUID,
        *,
        simulate_fill: bool = True,
        reference_timeframe: str = "1d",
        provided_token: str | None = None,
        request_id: str = "p11-rebal-exec",
    ) -> dict[str, object]:
        """Submit explicitly approved rebalance orders through Paper OMS & Risk Validation."""
        actor, actor_role = self._gov.validate_reviewer_authorization(
            required_action="DEPLOYMENT_ACTIVATE", provided_token=provided_token
        )
        if self._settings.TRADING_MODE != "paper" or self._settings.LIVE_TRADING_ENABLED:
            raise LiveTradingDisabledError(
                "Paper order submission requires TRADING_MODE='paper' "
                "and LIVE_TRADING_ENABLED=false."
            )
        prop = session.execute(
            select(PortfolioRebalanceProposalModel)
            .where(PortfolioRebalanceProposalModel.id == proposal_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if prop is None:
            raise ResourceNotFoundError(f"Rebalance proposal '{proposal_id}' not found.")
        account = session.get(PortfolioAccountModel, prop.account_id)
        if account is None:
            raise ResourceNotFoundError(f"Portfolio account '{prop.account_id}' not found.")
        self._assert_paper_runtime(account)

        existing_links = list(
            session.execute(
                select(PortfolioRebalanceOrderLinkModel)
                .where(PortfolioRebalanceOrderLinkModel.proposal_id == prop.id)
                .order_by(PortfolioRebalanceOrderLinkModel.id.asc())
            )
            .scalars()
            .all()
        )
        if prop.status == "EXECUTED":
            return self._serialize_proposal(prop, links=existing_links)
        if prop.status not in {"APPROVED", "PARTIALLY_EXECUTED", "FAILED"}:
            raise DomainValidationError(
                "Rebalance proposal must be APPROVED before execution "
                f"(current status='{prop.status}')."
            )

        ver = session.get(PortfolioAllocationVersionModel, prop.allocation_version_id)
        if ver is None or ver.lifecycle_status not in {"APPROVED", "ACTIVE_PAPER"}:
            raise DomainValidationError(
                "Linked allocation version must be APPROVED or ACTIVE_PAPER for execution."
            )

        now_utc = datetime.now(UTC)
        # Re-run live health check fail-closed unless non-ledger breach explicitly acknowledged
        health = self.evaluate_portfolio_health(
            session, account.id, allocation_version_id=ver.id, as_of_utc=now_utc
        )
        if health["blocks_new_orders"]:
            raise DomainValidationError(
                "Paper rebalance execution blocked by critical portfolio health/risk breach."
            )

        self._fees.seed_defaults(session)
        self._risk_policies.seed_default_policy(session)

        links_by_key = {lnk.child_idempotency_key: lnk for lnk in existing_links}
        from_state = prop.status
        submitted_count = 0
        replayed_count = 0
        filled_count = 0
        rejected_count = 0
        outcomes: list[dict[str, object]] = []

        ordered_intents = sorted(
            [dict(o) for o in (prop.proposed_orders_json or []) if isinstance(o, dict)],
            key=lambda o: (
                0 if str(o.get("side")) == "SELL" else 1,
                int(str(o.get("sequence", 0))),
            ),
        )
        for intent in ordered_intents:
            child_key = str(intent["child_idempotency_key"])
            if child_key in links_by_key:
                lnk = links_by_key[child_key]
                replayed_count += 1
                ord_row = session.get(OrderModel, lnk.order_id)
                cur_st = ord_row.status if ord_row is not None else lnk.oms_status_at_submit
                if cur_st == OrderStatus.FILLED.value:
                    filled_count += 1
                elif cur_st == OrderStatus.RISK_REJECTED.value:
                    rejected_count += 1
                outcomes.append(
                    {
                        "child_idempotency_key": child_key,
                        "order_id": str(lnk.order_id),
                        "status": cur_st,
                        "recovery_reused": True,
                    }
                )
                continue

            iid = uuid.UUID(str(intent["instrument_id"]))
            side = OrderSide(str(intent["side"]))
            qty = Decimal(str(intent["quantity"]))
            ref_px = Decimal(str(intent["reference_price"]))
            sched_code = (
                str(intent["fee_schedule_code"]) if intent.get("fee_schedule_code") else None
            )
            res = self._oms.submit_order(
                session,
                account_id=account.id,
                instrument_id=iid,
                idempotency_key=child_key,
                side=side,
                order_type=OrderType.MARKET,
                quantity=qty,
                time_in_force=TimeInForce.DAY,
                strategy_id=str(intent.get("strategy_id") or "P11_ORCH"),
                fee_schedule_code=sched_code,
                reference_timeframe=reference_timeframe,
                environment=ExecutionEnvironment.PAPER,
                simulate_fill=simulate_fill,
                request_id=request_id,
            )
            submitted_count += 1
            lnk_row = PortfolioRebalanceOrderLinkModel(
                proposal_id=prop.id,
                order_id=res.order.id,
                account_id=account.id,
                instrument_id=iid,
                strategy_id=str(intent.get("strategy_id") or "P11_ORCH")[:64],
                side=side.value,
                requested_quantity=qty,
                reference_price=ref_px,
                child_idempotency_key=child_key,
                oms_status_at_submit=res.order.status,
                created_at=now_utc,
            )
            session.add(lnk_row)
            session.flush()
            links_by_key[child_key] = lnk_row
            existing_links.append(lnk_row)

            if res.order.status == OrderStatus.FILLED.value:
                filled_count += 1
            elif res.order.status == OrderStatus.RISK_REJECTED.value:
                rejected_count += 1
            outcomes.append(
                {
                    "child_idempotency_key": child_key,
                    "order_id": str(res.order.id),
                    "status": res.order.status,
                    "rejection_reason": res.order.rejection_reason,
                    "recovery_reused": res.idempotent_replay,
                }
            )

        total_legs = len(ordered_intents)
        if total_legs == 0 or rejected_count == 0:
            new_status = "EXECUTED"
        elif rejected_count < total_legs:
            new_status = "PARTIALLY_EXECUTED"
        else:
            new_status = "FAILED"

        exec_summary: dict[str, object] = {
            "total_intents": total_legs,
            "submitted_new": submitted_count,
            "replayed_idempotent": replayed_count,
            "filled_orders": filled_count,
            "risk_rejected_orders": rejected_count,
            "outcomes": outcomes,
        }
        prop.status = new_status
        prop.executed_by = actor
        prop.executed_at = now_utc
        prop.execution_summary_json = exec_summary
        prop.updated_at = now_utc
        session.flush()

        self._lifecycle._record_audit(
            session,
            account_id=account.id,
            allocation_version_id=prop.allocation_version_id,
            proposal_id=prop.id,
            event_type="REBALANCE_PROPOSAL_EXECUTED",
            from_state=from_state,
            to_state=new_status,
            actor=actor,
            actor_role=actor_role,
            request_id=request_id,
            reason=(
                f"Executed proposal '{prop.proposal_name}': {filled_count} filled, "
                f"{rejected_count} risk-rejected, {replayed_count} recovered."
            ),
            details=exec_summary,
            occurred_at=now_utc,
        )
        return self._serialize_proposal(prop, links=existing_links)

    def list_rebalance_proposals(
        self, session: Session, account_id: uuid.UUID
    ) -> list[dict[str, object]]:
        if session.get(PortfolioAccountModel, account_id) is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")
        rows = (
            session.execute(
                select(PortfolioRebalanceProposalModel)
                .where(PortfolioRebalanceProposalModel.account_id == account_id)
                .order_by(PortfolioRebalanceProposalModel.created_at.desc())
            )
            .scalars()
            .all()
        )
        out: list[dict[str, object]] = []
        for row in rows:
            links = list(
                session.execute(
                    select(PortfolioRebalanceOrderLinkModel).where(
                        PortfolioRebalanceOrderLinkModel.proposal_id == row.id
                    )
                )
                .scalars()
                .all()
            )
            out.append(self._serialize_proposal(row, links=links))
        return out

    # ------------------------------------------------------------------
    # 2. Portfolio & Strategy Health Monitoring
    # ------------------------------------------------------------------
    def evaluate_portfolio_health(
        self,
        session: Session,
        account_id: uuid.UUID,
        *,
        allocation_version_id: uuid.UUID | None = None,
        drift_warn_pct: Decimal = Decimal("5.0"),
        drift_breach_pct: Decimal = Decimal("15.0"),
        drawdown_warn_pct: Decimal = Decimal("10.0"),
        drawdown_breach_pct: Decimal = Decimal("20.0"),
        concentration_warn_pct: Decimal = Decimal("35.0"),
        concentration_breach_pct: Decimal = Decimal("60.0"),
        stale_allocation_days: int = 30,
        rejected_orders_warn_count: int = 3,
        as_of_utc: datetime | None = None,
        persist: bool = True,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        """Monitor strategy/portfolio health, drift, risk limits, reconciliation & data quality."""
        eval_now = _ensure_utc(as_of_utc) if as_of_utc else datetime.now(UTC)
        account = session.get(PortfolioAccountModel, account_id)
        if account is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")

        if persist and idempotency_key and idempotency_key.strip():
            ex = session.execute(
                select(PortfolioHealthCheckModel).where(
                    PortfolioHealthCheckModel.idempotency_key == idempotency_key.strip()
                )
            ).scalar_one_or_none()
            if ex is not None:
                return self._serialize_health(ex)

        exposure = self._lifecycle.get_exposure_overview(
            session,
            account.id,
            allocation_version_id=allocation_version_id,
            as_of_utc=eval_now,
        )
        active_ver = exposure.get("active_allocation_version")
        ver_id = (
            uuid.UUID(str(active_ver["id"]))
            if isinstance(active_ver, dict) and active_ver.get("id")
            else None
        )
        limits = self._limits.evaluate_limits(
            session, account.id, as_of_utc=eval_now, persist_breaches=False
        )
        risk_m = self._risk_metrics.evaluate_account_risk_metrics(
            session, account.id, as_of_utc=eval_now
        )
        ops_rep = self._ops.build_account_report(session, account.id, as_of_utc=eval_now)
        recon_res = self._recon.reconcile_account(session, account_id=account.id, persist=False)

        breaches: list[dict[str, object]] = []
        hard_ledger_block = False

        if recon_res.status != "BALANCED":
            hard_ledger_block = True
            breaches.append(
                {
                    "code": "RECONCILIATION_DISCREPANCY",
                    "severity": "CRITICAL",
                    "detail": (
                        f"OMS/ledger reconciliation found {recon_res.discrepancy_count} issues."
                    ),
                }
            )

        if not exposure["valuation_complete"]:
            breaches.append(
                {
                    "code": "INCOMPLETE_MARKET_VALUATION",
                    "severity": "CRITICAL",
                    "detail": "Portfolio has unvalued positions due to missing/stale market data.",
                }
            )

        if limits["overall_status"] == "BREACH":
            breaches.append(
                {
                    "code": "RISK_LIMIT_BREACH",
                    "severity": "CRITICAL",
                    "detail": "Phase 9 portfolio risk limits are in BREACH state.",
                }
            )
        elif limits["overall_status"] == "WARNING":
            breaches.append(
                {
                    "code": "RISK_LIMIT_WARNING",
                    "severity": "WARNING",
                    "detail": "Phase 9 portfolio risk limits triggered a WARNING.",
                }
            )

        raw_drift = exposure.get("max_abs_drift_pct")
        if raw_drift is not None:
            drift_v = Decimal(str(raw_drift))
            if drift_v >= drift_breach_pct:
                breaches.append(
                    {
                        "code": "ALLOCATION_DRIFT_BREACH",
                        "severity": "CRITICAL",
                        "detail": f"Max abs drift ({drift_v}%) >= threshold ({drift_breach_pct}%).",
                    }
                )
            elif drift_v >= drift_warn_pct:
                breaches.append(
                    {
                        "code": "ALLOCATION_DRIFT_WARNING",
                        "severity": "WARNING",
                        "detail": f"Max abs drift ({drift_v}%) >= warning ({drift_warn_pct}%).",
                    }
                )

        max_dd_raw = risk_m.get("max_drawdown_pct")
        if max_dd_raw is not None:
            dd_v = Decimal(str(max_dd_raw))
            if dd_v >= drawdown_breach_pct:
                breaches.append(
                    {
                        "code": "PORTFOLIO_DRAWDOWN_BREACH",
                        "severity": "CRITICAL",
                        "detail": f"Max drawdown ({dd_v}%) >= limit ({drawdown_breach_pct}%).",
                    }
                )
            elif dd_v >= drawdown_warn_pct:
                breaches.append(
                    {
                        "code": "PORTFOLIO_DRAWDOWN_WARNING",
                        "severity": "WARNING",
                        "detail": f"Max drawdown ({dd_v}%) >= warning ({drawdown_warn_pct}%).",
                    }
                )

        # Concentration check across single holdings
        raw_insts = exposure.get("instrument_exposures")
        if isinstance(raw_insts, list):
            for row_i in raw_insts:
                if isinstance(row_i, dict) and row_i.get("current_weight_pct") is not None:
                    w_pct = Decimal(str(row_i["current_weight_pct"]))
                    if w_pct >= concentration_breach_pct:
                        breaches.append(
                            {
                                "code": "CONCENTRATION_BREACH",
                                "severity": "CRITICAL",
                                "detail": (
                                    f"{row_i['symbol']} weight ({w_pct}%) >= "
                                    f"{concentration_breach_pct}%."
                                ),
                            }
                        )
                    elif w_pct >= concentration_warn_pct:
                        breaches.append(
                            {
                                "code": "CONCENTRATION_WARNING",
                                "severity": "WARNING",
                                "detail": (
                                    f"{row_i['symbol']} weight ({w_pct}%) >= "
                                    f"{concentration_warn_pct}%."
                                ),
                            }
                        )

        rejected_cnt = int(str(ops_rep.execution_quality.get("rejected_orders", 0)))
        if rejected_cnt >= rejected_orders_warn_count:
            breaches.append(
                {
                    "code": "ELEVATED_ORDER_REJECTIONS",
                    "severity": "WARNING",
                    "detail": f"Account has {rejected_cnt} risk-rejected paper orders.",
                }
            )

        if isinstance(active_ver, dict) and active_ver.get("created_at"):
            ver_dt = _ensure_utc(datetime.fromisoformat(str(active_ver["created_at"])))
            if (eval_now - ver_dt) > timedelta(days=stale_allocation_days):
                breaches.append(
                    {
                        "code": "STALE_ALLOCATION_VERSION",
                        "severity": "WARNING",
                        "detail": (
                            f"Active allocation v{active_ver['version_number']} is older than "
                            f"{stale_allocation_days} days."
                        ),
                    }
                )

        has_crit = any(b["severity"] == "CRITICAL" for b in breaches)
        blocking_codes = {
            "RECONCILIATION_DISCREPANCY",
            "INCOMPLETE_MARKET_VALUATION",
            "RISK_LIMIT_BREACH",
            "PORTFOLIO_DRAWDOWN_BREACH",
            "CONCENTRATION_BREACH",
        }
        has_blocking_crit = any(b["code"] in blocking_codes for b in breaches)
        has_warn = any(b["severity"] == "WARNING" for b in breaches)
        if has_crit:
            overall = "CRITICAL_BREACH"
        elif not exposure["valuation_complete"] and not breaches:
            overall = "UNAVAILABLE"
        elif has_warn:
            overall = "WARNING"
        else:
            overall = "HEALTHY"

        # Determine whether latest critical health breach was explicitly acknowledged
        ack_health_id = self._latest_acknowledged_health_id(session, account.id)
        latest_prev_hc = (
            session.execute(
                select(PortfolioHealthCheckModel)
                .where(PortfolioHealthCheckModel.account_id == account.id)
                .order_by(PortfolioHealthCheckModel.evaluated_at.desc())
                .limit(1)
            )
            .scalars()
            .first()
        )
        prior_acked = (
            ack_health_id is not None
            and latest_prev_hc is not None
            and latest_prev_hc.id == ack_health_id
            and not hard_ledger_block
            and [b["code"] for b in breaches]
            == [b.get("code") for b in (latest_prev_hc.breaches_json or [])]
        )
        blocks_orders = bool(has_blocking_crit and not prior_acked)

        strategy_health = _normalize_strat_rows([dict(sa) for sa in ops_rep.strategy_performance])
        metrics_summary: dict[str, object] = {
            "total_equity": exposure["total_equity"],
            "gross_exposure_pct": exposure["gross_exposure_pct"],
            "max_abs_drift_pct": exposure["max_abs_drift_pct"],
            "hhi_concentration": exposure["hhi_concentration"],
            "max_drawdown_pct": risk_m.get("max_drawdown_pct"),
            "annualized_volatility_pct": risk_m.get("annualized_volatility_pct"),
            "sharpe_ratio": risk_m.get("sharpe_ratio"),
            "rejected_orders_count": rejected_cnt,
            "limit_status": limits["overall_status"],
        }
        recon_summary: dict[str, object] = {
            "status": recon_res.status,
            "discrepancy_count": recon_res.discrepancy_count,
            "orders_inspected": recon_res.orders_inspected,
            "fills_inspected": recon_res.fills_inspected,
            "positions_inspected": recon_res.positions_inspected,
        }

        if persist:
            hc_row = PortfolioHealthCheckModel(
                account_id=account.id,
                allocation_version_id=ver_id,
                overall_status=overall,
                blocks_new_orders=blocks_orders,
                strategy_health_json=strategy_health,
                portfolio_metrics_json=metrics_summary,
                breaches_json=breaches,
                reconciliation_summary_json=recon_summary,
                idempotency_key=(
                    idempotency_key.strip() if idempotency_key and idempotency_key.strip() else None
                ),
                evaluated_at=eval_now,
            )
            session.add(hc_row)
            session.flush()
            return self._serialize_health(hc_row)

        return {
            "id": str(uuid.uuid4()),
            "account_id": str(account.id),
            "allocation_version_id": str(ver_id) if ver_id else None,
            "overall_status": overall,
            "blocks_new_orders": blocks_orders,
            "strategy_health": strategy_health,
            "portfolio_metrics": metrics_summary,
            "breaches": breaches,
            "reconciliation_summary": recon_summary,
            "idempotency_key": idempotency_key,
            "evaluated_at": eval_now.isoformat(),
        }

    def acknowledge_health_breach(
        self,
        session: Session,
        account_id: uuid.UUID,
        health_check_id: uuid.UUID,
        *,
        reason: str,
        provided_token: str | None = None,
        request_id: str = "p11-health-ack",
    ) -> dict[str, object]:
        """Auditable operator acknowledgement of a non-ledger critical health warning/breach."""
        if not reason.strip():
            raise DomainValidationError("Acknowledgement reason is required.")
        actor, actor_role = self._gov.validate_reviewer_authorization(
            required_action="REVIEW_APPROVE", provided_token=provided_token
        )
        hc = session.get(PortfolioHealthCheckModel, health_check_id)
        if hc is None or hc.account_id != account_id:
            raise ResourceNotFoundError(
                f"Health check '{health_check_id}' not found on account '{account_id}'."
            )
        for br in hc.breaches_json or []:
            if isinstance(br, dict) and br.get("code") == "RECONCILIATION_DISCREPANCY":
                raise DomainValidationError(
                    "Ledger reconciliation discrepancies cannot be bypassed via acknowledgement."
                )

        now_utc = datetime.now(UTC)
        self._lifecycle._record_audit(
            session,
            account_id=account_id,
            allocation_version_id=hc.allocation_version_id,
            event_type="HEALTH_BREACH_ACKNOWLEDGED",
            from_state=hc.overall_status,
            to_state="ACKNOWLEDGED",
            actor=actor,
            actor_role=actor_role,
            request_id=request_id,
            reason=reason,
            details={"health_check_id": str(hc.id)},
            occurred_at=now_utc,
        )
        return {"acknowledged": True, "health_check_id": str(hc.id), "actor": actor}

    def list_health_checks(
        self, session: Session, account_id: uuid.UUID, *, limit: int = 25
    ) -> list[dict[str, object]]:
        if session.get(PortfolioAccountModel, account_id) is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")
        rows = (
            session.execute(
                select(PortfolioHealthCheckModel)
                .where(PortfolioHealthCheckModel.account_id == account_id)
                .order_by(PortfolioHealthCheckModel.evaluated_at.desc())
                .limit(limit)
            )
            .scalars()
            .all()
        )
        return [self._serialize_health(r) for r in rows]

    # ------------------------------------------------------------------
    # 3. Portfolio-Level Attribution (Reconciled Strictly with Ledger)
    # ------------------------------------------------------------------
    def compute_portfolio_attribution(
        self,
        session: Session,
        account_id: uuid.UUID,
        *,
        as_of_utc: datetime | None = None,
    ) -> dict[str, object]:
        """Compute non-double-counted P&L/fee/slippage attribution reconciled to the ledger."""
        eval_now = _ensure_utc(as_of_utc) if as_of_utc else datetime.now(UTC)
        account = session.get(PortfolioAccountModel, account_id)
        if account is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")

        trial = self._ledger.verify_trial_balance(session, account.id)
        ops_rep = self._ops.build_account_report(session, account.id, as_of_utc=eval_now)
        intel = self._intel.analyze_portfolio(session, account.id, as_of_utc=eval_now)

        total_fees = Decimal(str(ops_rep.execution_quality.get("total_fees", "0")))
        total_slippage = Decimal(str(ops_rep.execution_quality.get("total_slippage_cost", "0")))

        # Compute ledger dividend income without double-counting
        je_ids = list(
            session.execute(
                select(JournalEntryModel.id).where(
                    JournalEntryModel.account_id == account.id,
                    JournalEntryModel.occurred_at <= eval_now,
                )
            ).scalars()
        )
        dividend_income = ZERO
        if je_ids:
            postings = list(
                session.execute(
                    select(LedgerPostingModel).where(
                        LedgerPostingModel.journal_entry_id.in_(je_ids),
                        LedgerPostingModel.account_code == "INCOME:DIVIDEND",
                    )
                )
                .scalars()
                .all()
            )
            for p in postings:
                amt = Decimal(str(p.amount))
                dividend_income += amt if p.side == "CREDIT" else -amt
            dividend_income = round_money(dividend_income)

        by_instrument: list[dict[str, object]] = []
        by_sector: dict[str, dict[str, object]] = {}
        by_asset_class: dict[str, dict[str, object]] = {}

        # Attribute fill fees/slippage per instrument directly from non-overlapping fills
        ord_rows = list(
            session.execute(
                select(OrderModel).where(
                    OrderModel.account_id == account.id,
                    OrderModel.created_at <= eval_now,
                )
            )
            .scalars()
            .all()
        )
        ord_by_id = {o.id: o for o in ord_rows}
        fills = (
            list(
                session.execute(
                    select(OrderFillModel).where(
                        OrderFillModel.order_id.in_(list(ord_by_id.keys())),
                        OrderFillModel.filled_at <= eval_now,
                    )
                )
                .scalars()
                .all()
            )
            if ord_by_id
            else []
        )
        inst_fees: dict[uuid.UUID, Decimal] = defaultdict(lambda: ZERO)
        inst_slip: dict[uuid.UUID, Decimal] = defaultdict(lambda: ZERO)
        for fl in fills:
            ord_r = ord_by_id[fl.order_id]
            fee_sum = round_money(fl.commission + fl.tax_cost + fl.exchange_fee + fl.other_charges)
            slip_d = round_money(abs(fl.fill_price - fl.reference_price) * fl.fill_quantity)
            inst_fees[ord_r.instrument_id] = round_money(inst_fees[ord_r.instrument_id] + fee_sum)
            inst_slip[ord_r.instrument_id] = round_money(inst_slip[ord_r.instrument_id] + slip_d)

        raw_pos = intel.get("positions")
        pos_list = raw_pos if isinstance(raw_pos, list) else []
        sum_realized = ZERO
        sum_unrealized: Decimal | None = ZERO

        for pos in pos_list:
            if not isinstance(pos, dict):
                continue
            iid = uuid.UUID(str(pos["instrument_id"]))
            inst = session.get(InstrumentModel, iid)
            sec = str(pos.get("sector") or "UNCLASSIFIED").upper()
            ac = inst.asset_class if inst else "EQUITY"
            real_p = Decimal(str(pos.get("realized_pnl", "0")))
            unreal_p = (
                Decimal(str(pos["unrealized_pnl"]))
                if pos.get("unrealized_pnl") is not None
                else None
            )
            sum_realized = round_money(sum_realized + real_p)
            if unreal_p is None:
                sum_unrealized = None
            elif sum_unrealized is not None:
                sum_unrealized = round_money(sum_unrealized + unreal_p)

            row_f = inst_fees.get(iid, ZERO)
            row_s = inst_slip.get(iid, ZERO)
            by_instrument.append(
                {
                    "instrument_id": str(iid),
                    "symbol": pos["symbol"],
                    "sector": sec,
                    "asset_class": ac,
                    "realized_pnl": format_decimal(real_p),
                    "unrealized_pnl": _dec_str(unreal_p),
                    "fees": format_decimal(row_f),
                    "slippage": format_decimal(row_s),
                }
            )
            for grp_map, grp_key in ((by_sector, sec), (by_asset_class, ac)):
                bkt = grp_map.setdefault(
                    grp_key,
                    {
                        "name": grp_key,
                        "realized_pnl": ZERO,
                        "unrealized_pnl": ZERO,
                        "unrealized_unavailable": False,
                        "fees": ZERO,
                        "slippage": ZERO,
                    },
                )
                bkt["realized_pnl"] = round_money(Decimal(str(bkt["realized_pnl"])) + real_p)
                bkt["fees"] = round_money(Decimal(str(bkt["fees"])) + row_f)
                bkt["slippage"] = round_money(Decimal(str(bkt["slippage"])) + row_s)
                if unreal_p is None:
                    bkt["unrealized_unavailable"] = True
                elif not bkt["unrealized_unavailable"]:
                    bkt["unrealized_pnl"] = round_money(
                        Decimal(str(bkt["unrealized_pnl"])) + unreal_p
                    )

        def _fmt_buckets(raw: dict[str, dict[str, object]]) -> list[dict[str, object]]:
            res_list: list[dict[str, object]] = []
            for k in sorted(raw.keys()):
                item = raw[k]
                res_list.append(
                    {
                        "name": k,
                        "realized_pnl": format_decimal(Decimal(str(item["realized_pnl"]))),
                        "unrealized_pnl": (
                            None
                            if item["unrealized_unavailable"]
                            else format_decimal(Decimal(str(item["unrealized_pnl"])))
                        ),
                        "fees": format_decimal(Decimal(str(item["fees"]))),
                        "slippage": format_decimal(Decimal(str(item["slippage"]))),
                    }
                )
            return res_list

        sum_inst_fees = sum(inst_fees.values(), ZERO)
        reconciles = trial.is_balanced and sum_inst_fees == total_fees
        total_realized_with_div = round_money(sum_realized + dividend_income)
        return {
            "account_id": str(account.id),
            "base_currency": account.base_currency,
            "as_of_utc": eval_now.isoformat(),
            "valuation_complete": intel["valuation_complete"],
            "ledger_reconciled": reconciles,
            "cash_balance": str(intel["cash_balance"]),
            "total_equity": intel["total_equity"],
            "total_realized_pnl": format_decimal(total_realized_with_div),
            "dividend_income": format_decimal(dividend_income),
            "total_unrealized_pnl": _dec_str(sum_unrealized),
            "total_fees_and_taxes": format_decimal(total_fees),
            "total_slippage_cost": format_decimal(total_slippage),
            "by_strategy": _normalize_strat_rows([dict(sa) for sa in ops_rep.strategy_performance]),
            "by_instrument": by_instrument,
            "by_sector": _fmt_buckets(by_sector),
            "by_asset_class": _fmt_buckets(by_asset_class),
        }

    # ------------------------------------------------------------------
    # 4. Lifecycle Reconciliation & Recovery Checks
    # ------------------------------------------------------------------
    def run_lifecycle_reconciliation(
        self,
        session: Session,
        account_id: uuid.UUID,
        *,
        provided_token: str | None = None,
        request_id: str = "p11-recon",
    ) -> dict[str, object]:
        """Verify OMS-to-ledger, allocation-to-holdings, and idempotent order links."""
        actor, actor_role = self._gov.validate_reviewer_authorization(
            required_action="DEPLOYMENT_PAUSE", provided_token=provided_token
        )
        account = session.get(PortfolioAccountModel, account_id)
        if account is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")

        recon_rep = self._recon.reconcile_account(session, account_id=account.id, persist=True)
        exposure = self._lifecycle.get_exposure_overview(session, account.id)

        issues: list[dict[str, object]] = [dict(d) for d in recon_rep.discrepancies]
        # Verify Phase 11 proposal OMS links match actual OMS orders
        links = list(
            session.execute(
                select(PortfolioRebalanceOrderLinkModel).where(
                    PortfolioRebalanceOrderLinkModel.account_id == account.id
                )
            )
            .scalars()
            .all()
        )
        for lnk in links:
            ord_row = session.get(OrderModel, lnk.order_id)
            if ord_row is None or ord_row.idempotency_key != lnk.child_idempotency_key:
                issues.append(
                    {
                        "code": "PROPOSAL_ORDER_LINK_MISMATCH",
                        "severity": "CRITICAL",
                        "detail": (
                            f"Order link '{lnk.child_idempotency_key}' fails to match OMS order "
                            f"'{lnk.order_id}'."
                        ),
                    }
                )

        # Warn on APPROVED proposals pointing at PAUSED/RETIRED/REJECTED allocations
        open_props = list(
            session.execute(
                select(PortfolioRebalanceProposalModel).where(
                    PortfolioRebalanceProposalModel.account_id == account.id,
                    PortfolioRebalanceProposalModel.status.in_(("PROPOSED", "APPROVED")),
                )
            )
            .scalars()
            .all()
        )
        stale_proposals = 0
        for prop in open_props:
            ver = session.get(PortfolioAllocationVersionModel, prop.allocation_version_id)
            if ver is not None and ver.lifecycle_status in {"PAUSED", "RETIRED", "REJECTED"}:
                stale_proposals += 1
                issues.append(
                    {
                        "code": "STALE_PROPOSAL_ALLOCATION",
                        "severity": "WARNING",
                        "detail": (
                            f"Proposal '{prop.proposal_name}' references allocation in status "
                            f"'{ver.lifecycle_status}'."
                        ),
                    }
                )

        status_out = "BALANCED" if not issues else "DISCREPANCIES_FOUND"
        now_utc = datetime.now(UTC)
        self._lifecycle._record_audit(
            session,
            account_id=account.id,
            event_type="LIFECYCLE_RECONCILIATION",
            from_state=None,
            to_state=status_out,
            actor=actor,
            actor_role=actor_role,
            request_id=request_id,
            reason=(
                f"Lifecycle reconciliation completed ({status_out}; "
                f"{len(issues)} findings, {len(links)} OMS links checked)."
            ),
            details={
                "issues": issues,
                "links_checked": len(links),
                "stale_proposals": stale_proposals,
            },
            occurred_at=now_utc,
        )
        return {
            "account_id": str(account.id),
            "reconciliation_run_id": str(recon_rep.id),
            "status": status_out,
            "oms_ledger_status": recon_rep.status,
            "discrepancy_count": len(issues),
            "issues": issues,
            "links_verified": len(links),
            "stale_proposals_count": stale_proposals,
            "max_abs_drift_pct": exposure.get("max_abs_drift_pct"),
            "occurred_at": now_utc.isoformat(),
        }
