"""Phase 11 strategy allocation lifecycle, research-to-paper promotion & exposure service."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
import hashlib
import json
import uuid

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.core.config import FORBIDDEN_REVIEWER_IDS, Settings
from backend.core.exceptions import (
    AuthorizationError,
    ConflictError,
    DomainValidationError,
    LiveTradingDisabledError,
    ResourceNotFoundError,
)
from backend.core.money import ZERO, format_decimal, round_money
from backend.governance.service import PromotionGovernanceService
from backend.monitoring.audit import AuditService
from backend.portfolio.ledger import PortfolioAccountingService
from backend.risk.advanced_metrics import AdvancedRiskMetricsService
from backend.risk.limits import PortfolioRiskLimitService
from backend.risk.portfolio_intelligence import PortfolioIntelligenceService
from backend.storage.models.governance import StrategyVersionModel
from backend.storage.models.instruments import InstrumentModel
from backend.storage.models.phase5_research import (
    ResearchExperimentModel,
    RobustnessResultModel,
    StrategyEvaluationReportModel,
    WalkForwardWindowModel,
)
from backend.storage.models.portfolio import PortfolioAccountModel
from backend.storage.models.portfolio_construction import PortfolioConstructionRunModel
from backend.storage.models.portfolio_lifecycle import (
    ALLOCATION_ALLOWED_TRANSITIONS,
    PortfolioAllocationAuditEventModel,
    PortfolioAllocationVersionModel,
)

_PCT_HUNDRED = Decimal("100")


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _dec_str(value: Decimal | None) -> str | None:
    return format_decimal(value) if value is not None else None


class PortfolioLifecycleService:
    """Manages versioned, immutable-after-approval paper allocations and exposure."""

    def __init__(self, *, settings: Settings) -> None:
        self._settings = settings
        self._gov = PromotionGovernanceService(settings=settings)
        self._ledger = PortfolioAccountingService()
        self._intel = PortfolioIntelligenceService(settings=settings)
        self._limits = PortfolioRiskLimitService(settings=settings)
        self._risk_metrics = AdvancedRiskMetricsService(settings=settings)
        self._audit = AuditService()

    def _assert_paper_only(self, account: PortfolioAccountModel) -> None:
        if self._settings.LIVE_TRADING_ENABLED:
            raise LiveTradingDisabledError("LIVE_TRADING_ENABLED must remain false.")
        if account.environment.upper() != "PAPER":
            raise DomainValidationError(
                f"Account '{account.name}' environment must be PAPER (got '{account.environment}')."
            )

    def _authorize(
        self,
        *,
        required_action: str,
        provided_token: str | None,
        claimed_actor: str | None = None,
    ) -> tuple[str, str]:
        if claimed_actor is not None and claimed_actor.strip().lower() in FORBIDDEN_REVIEWER_IDS:
            raise AuthorizationError(
                "Automated/bot actors cannot initiate or approve lifecycle transitions."
            )
        return self._gov.validate_reviewer_authorization(
            required_action=required_action,
            claimed_reviewer_id=claimed_actor,
            provided_token=provided_token,
        )

    def _serialize_version(self, row: PortfolioAllocationVersionModel) -> dict[str, object]:
        return {
            "id": str(row.id),
            "account_id": str(row.account_id),
            "version_number": row.version_number,
            "version_label": row.version_label,
            "strategy_evaluation_id": (
                str(row.strategy_evaluation_id) if row.strategy_evaluation_id else None
            ),
            "construction_run_id": (
                str(row.construction_run_id) if row.construction_run_id else None
            ),
            "strategy_version_id": (
                str(row.strategy_version_id) if row.strategy_version_id else None
            ),
            "lifecycle_status": row.lifecycle_status,
            "is_locked": row.is_locked,
            "is_live_deployment": row.is_live_deployment,
            "cash_reserve_pct": format_decimal(row.cash_reserve_pct),
            "max_gross_exposure_pct": format_decimal(row.max_gross_exposure_pct),
            "target_gross_exposure_pct": format_decimal(row.target_gross_exposure_pct),
            "spec_hash_sha256": row.spec_hash_sha256,
            "target_allocations": list(row.target_allocations_json or []),
            "source_summary": dict(row.source_summary_json or {}),
            "created_by": row.created_by,
            "reviewed_by": row.reviewed_by,
            "reviewer_role": row.reviewer_role,
            "review_notes": row.review_notes,
            "rejection_reason": row.rejection_reason,
            "approved_at": row.approved_at.isoformat() if row.approved_at else None,
            "activated_at": row.activated_at.isoformat() if row.activated_at else None,
            "paused_at": row.paused_at.isoformat() if row.paused_at else None,
            "retired_at": row.retired_at.isoformat() if row.retired_at else None,
            "idempotency_key": row.idempotency_key,
            "created_at": row.created_at.isoformat(),
            "updated_at": row.updated_at.isoformat(),
        }

    def _serialize_audit(self, row: PortfolioAllocationAuditEventModel) -> dict[str, object]:
        return {
            "id": row.id,
            "account_id": str(row.account_id),
            "allocation_version_id": (
                str(row.allocation_version_id) if row.allocation_version_id else None
            ),
            "proposal_id": str(row.proposal_id) if row.proposal_id else None,
            "event_type": row.event_type,
            "from_state": row.from_state,
            "to_state": row.to_state,
            "actor": row.actor,
            "actor_role": row.actor_role,
            "request_id": row.request_id,
            "reason": row.reason,
            "details": dict(row.details_json or {}),
            "occurred_at": row.occurred_at.isoformat(),
        }

    def _build_research_and_risk_evidence(
        self,
        session: Session,
        account: PortfolioAccountModel,
        *,
        strategy_evaluation_id: uuid.UUID | None,
        construction_run_id: uuid.UUID | None,
        strategy_version_id: uuid.UUID | None,
    ) -> dict[str, object]:
        """Connect Phase 7 evaluation, Phase 5.5 strategy version, Phase 10 run, & Phase 9 risk."""
        summary: dict[str, object] = {
            "paper_only": True,
            "auto_promote": False,
        }
        if strategy_evaluation_id is not None:
            ev = session.get(StrategyEvaluationReportModel, strategy_evaluation_id)
            if ev is None:
                raise ResourceNotFoundError(
                    f"Phase 7 strategy evaluation '{strategy_evaluation_id}' not found."
                )
            exp = session.get(ResearchExperimentModel, ev.experiment_id)
            if exp is not None and exp.status != "COMPLETED":
                raise DomainValidationError(
                    f"Strategy evaluation experiment '{ev.experiment_id}' must be COMPLETED "
                    f"(got '{exp.status}')."
                )
            wf_count = 0
            if ev.walk_forward_experiment_id is not None:
                wf_count = int(
                    session.execute(
                        select(func.count(WalkForwardWindowModel.id)).where(
                            WalkForwardWindowModel.experiment_id == ev.walk_forward_experiment_id
                        )
                    ).scalar_one()
                    or 0
                )
            mc_diag: dict[str, object] | None = None
            if ev.monte_carlo_experiment_id is not None:
                rob = (
                    session.execute(
                        select(RobustnessResultModel).where(
                            RobustnessResultModel.experiment_id == ev.monte_carlo_experiment_id,
                            RobustnessResultModel.analysis_type == "MONTE_CARLO",
                        )
                    )
                    .scalars()
                    .first()
                )
                if rob is not None:
                    mc_diag = {
                        "sample_size": rob.sample_size,
                        "sufficient_sample": rob.sufficient_sample,
                        "results": dict(rob.results_json or {}),
                    }
            summary["phase7_evaluation"] = {
                "id": str(ev.id),
                "experiment_id": str(ev.experiment_id),
                "strategy_id": ev.strategy_id,
                "strategy_version": ev.strategy_version,
                "robustness_classification": ev.robustness_classification,
                "walk_forward_windows_count": wf_count,
                "monte_carlo_diagnostics": mc_diag,
                "reproducibility_hash_sha256": ev.reproducibility_hash_sha256,
            }

        if strategy_version_id is not None:
            sv = session.get(StrategyVersionModel, strategy_version_id)
            if sv is None:
                raise ResourceNotFoundError(f"Strategy version '{strategy_version_id}' not found.")
            wf_exp = (
                session.get(ResearchExperimentModel, sv.walk_forward_experiment_id)
                if sv.walk_forward_experiment_id
                else None
            )
            summary["phase55_strategy_version"] = {
                "id": str(sv.id),
                "strategy_id": sv.strategy_id,
                "version_number": sv.version_number,
                "version_tag": sv.version_tag,
                "lifecycle_status": sv.lifecycle_status,
                "walk_forward_status": wf_exp.status if wf_exp else None,
            }

        if construction_run_id is not None:
            pcr = session.get(PortfolioConstructionRunModel, construction_run_id)
            if pcr is None:
                raise ResourceNotFoundError(
                    f"Phase 10 portfolio construction run '{construction_run_id}' not found."
                )
            if pcr.account_id != account.id:
                raise DomainValidationError(
                    "Construction run belongs to a different portfolio account."
                )
            if pcr.solver_status not in {"ANALYTICAL", "CONVERGED"}:
                raise DomainValidationError(
                    f"Cannot promote construction run '{pcr.id}' with solver_status "
                    f"'{pcr.solver_status}'."
                )
            res = dict(pcr.result_json or {})
            summary["phase10_construction"] = {
                "id": str(pcr.id),
                "run_name": pcr.run_name,
                "optimization_method": pcr.optimization_method,
                "solver_status": pcr.solver_status,
                "cash_reserve_pct": format_decimal(pcr.cash_reserve_pct),
                "config_hash_sha256": pcr.config_hash_sha256,
                "expected_return_assumptions": res.get("expected_return_assumptions"),
                "risk_budget": res.get("risk_budget"),
                "out_of_sample_performance": res.get("out_of_sample_performance"),
            }

        now_utc = datetime.now(UTC)
        intel = self._intel.analyze_portfolio(session, account.id, as_of_utc=now_utc)
        limits = self._limits.evaluate_limits(
            session, account.id, as_of_utc=now_utc, persist_breaches=False
        )
        metrics = self._risk_metrics.evaluate_account_risk_metrics(
            session, account.id, as_of_utc=now_utc
        )
        summary["phase9_risk_snapshot"] = {
            "evaluated_at": now_utc.isoformat(),
            "valuation_complete": intel["valuation_complete"],
            "overall_limit_status": limits["overall_status"],
            "gross_exposure_pct": intel.get("gross_exposure_pct"),
            "max_drawdown_pct": metrics.get("max_drawdown_pct"),
            "annualized_volatility_pct": metrics.get("annualized_volatility_pct"),
            "sharpe_ratio": metrics.get("sharpe_ratio"),
        }
        return summary

    def _normalize_target_allocations(
        self,
        session: Session,
        account: PortfolioAccountModel,
        *,
        construction_run_id: uuid.UUID | None,
        allocations_raw: Sequence[dict[str, object]] | None,
        cash_reserve_pct: Decimal,
        max_gross_exposure_pct: Decimal,
    ) -> tuple[list[dict[str, object]], Decimal]:
        if not (ZERO <= cash_reserve_pct < Decimal("1")):
            raise DomainValidationError("cash_reserve_pct must be in [0, 1).")
        if not (ZERO < max_gross_exposure_pct <= Decimal("1")):
            raise DomainValidationError(
                "max_gross_exposure_pct must be in (0, 1] (long-only, no leverage)."
            )

        items_in: list[dict[str, object]] = []
        if allocations_raw:
            items_in = [dict(x) for x in allocations_raw]
        elif construction_run_id is not None:
            pcr = session.get(PortfolioConstructionRunModel, construction_run_id)
            if pcr is None:
                raise ResourceNotFoundError(f"Construction run '{construction_run_id}' not found.")
            raw_allocs = (pcr.result_json or {}).get("allocations", [])
            if isinstance(raw_allocs, list):
                items_in = [dict(a) for a in raw_allocs if isinstance(a, dict)]

        if not items_in:
            raise DomainValidationError(
                "At least one target allocation entry or converged construction_run_id is required."
            )

        seen_pairs: set[tuple[str, str]] = set()
        normalized: list[dict[str, object]] = []
        total_w = ZERO
        for raw in items_in:
            iid_raw = raw.get("instrument_id")
            if iid_raw is None:
                raise DomainValidationError("Each allocation entry requires instrument_id.")
            iid = uuid.UUID(str(iid_raw))
            inst = session.get(InstrumentModel, iid)
            if inst is None:
                raise ResourceNotFoundError(f"Instrument '{iid}' not found.")
            if not inst.is_active:
                raise DomainValidationError(
                    f"Instrument '{inst.exchange}:{inst.symbol}' is inactive."
                )
            if inst.currency.upper() != account.base_currency.upper():
                raise DomainValidationError(
                    f"Instrument '{inst.exchange}:{inst.symbol}' currency ({inst.currency}) "
                    f"does not match account base currency ({account.base_currency})."
                )
            strat_id = str(raw.get("strategy_id") or "UNASSIGNED").strip() or "UNASSIGNED"
            pair = (str(iid), strat_id)
            if pair in seen_pairs:
                raise DomainValidationError(
                    f"Duplicate constituent '{inst.exchange}:{inst.symbol}' / '{strat_id}'."
                )
            seen_pairs.add(pair)

            w_val = round_money(Decimal(str(raw.get("target_weight", "0"))))
            if w_val < ZERO:
                raise DomainValidationError(
                    f"Short selling is forbidden: weight for {inst.symbol} ({w_val}) < 0."
                )
            if w_val > Decimal("1"):
                raise DomainValidationError(
                    f"Leverage is forbidden: weight for {inst.symbol} ({w_val}) > 1."
                )
            total_w = round_money(total_w + w_val)
            normalized.append(
                {
                    "instrument_id": str(inst.id),
                    "symbol": f"{inst.exchange}:{inst.symbol}",
                    "strategy_id": strat_id,
                    "sector": (inst.sector or "UNCLASSIFIED").upper(),
                    "asset_class": inst.asset_class,
                    "currency": inst.currency.upper(),
                    "target_weight": format_decimal(w_val),
                    "target_weight_pct": format_decimal(round_money(w_val * _PCT_HUNDRED)),
                }
            )

        max_allowed = min(max_gross_exposure_pct, Decimal("1") - cash_reserve_pct)
        if total_w > max_allowed + Decimal("0.0001"):
            raise DomainValidationError(
                f"Total target weight ({total_w}) exceeds allowed cash-settled max gross "
                f"exposure ({max_allowed})."
            )
        capped_total = min(total_w, max_gross_exposure_pct)
        normalized.sort(key=lambda r: (str(r["strategy_id"]), str(r["symbol"])))
        return normalized, capped_total

    def create_allocation_draft(
        self,
        session: Session,
        account_id: uuid.UUID,
        *,
        version_label: str,
        strategy_evaluation_id: uuid.UUID | None = None,
        construction_run_id: uuid.UUID | None = None,
        strategy_version_id: uuid.UUID | None = None,
        target_allocations: Sequence[dict[str, object]] | None = None,
        cash_reserve_pct: Decimal = Decimal("0.05"),
        max_gross_exposure_pct: Decimal = Decimal("1.00"),
        reason: str = "Created research-backed paper allocation draft.",
        created_by: str | None = None,
        provided_token: str | None = None,
        idempotency_key: str | None = None,
        request_id: str = "p11-draft",
    ) -> dict[str, object]:
        """Create a versioned DRAFT paper allocation from research & construction evidence."""
        account = session.get(PortfolioAccountModel, account_id)
        if account is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")
        self._assert_paper_only(account)

        actor, actor_role = self._authorize(
            required_action="VERSION_CREATE",
            provided_token=provided_token,
            claimed_actor=created_by,
        )
        eff_key = (
            idempotency_key.strip()
            if idempotency_key and idempotency_key.strip()
            else f"p11-alloc-{uuid.uuid4()}"
        )
        existing = session.execute(
            select(PortfolioAllocationVersionModel).where(
                PortfolioAllocationVersionModel.idempotency_key == eff_key
            )
        ).scalar_one_or_none()
        if existing is not None:
            return self._serialize_version(existing)

        clean_label = version_label.strip()
        if not clean_label:
            raise DomainValidationError("version_label must be non-empty.")

        normalized_allocs, total_gross = self._normalize_target_allocations(
            session,
            account,
            construction_run_id=construction_run_id,
            allocations_raw=target_allocations,
            cash_reserve_pct=cash_reserve_pct,
            max_gross_exposure_pct=max_gross_exposure_pct,
        )
        evidence_summary = self._build_research_and_risk_evidence(
            session,
            account,
            strategy_evaluation_id=strategy_evaluation_id,
            construction_run_id=construction_run_id,
            strategy_version_id=strategy_version_id,
        )

        max_ver = (
            session.execute(
                select(func.max(PortfolioAllocationVersionModel.version_number)).where(
                    PortfolioAllocationVersionModel.account_id == account.id
                )
            ).scalar_one()
            or 0
        )
        next_ver = int(max_ver) + 1
        spec_canonical = {
            "account_id": str(account.id),
            "version_number": next_ver,
            "strategy_evaluation_id": str(strategy_evaluation_id)
            if strategy_evaluation_id
            else None,
            "construction_run_id": str(construction_run_id) if construction_run_id else None,
            "strategy_version_id": str(strategy_version_id) if strategy_version_id else None,
            "cash_reserve_pct": format_decimal(cash_reserve_pct),
            "max_gross_exposure_pct": format_decimal(max_gross_exposure_pct),
            "target_allocations": normalized_allocs,
        }
        spec_hash = hashlib.sha256(
            json.dumps(spec_canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

        now_utc = datetime.now(UTC)
        row = PortfolioAllocationVersionModel(
            account_id=account.id,
            version_number=next_ver,
            version_label=clean_label[:64],
            strategy_evaluation_id=strategy_evaluation_id,
            construction_run_id=construction_run_id,
            strategy_version_id=strategy_version_id,
            lifecycle_status="DRAFT",
            is_locked=False,
            is_live_deployment=False,
            cash_reserve_pct=round_money(cash_reserve_pct),
            max_gross_exposure_pct=round_money(max_gross_exposure_pct),
            target_gross_exposure_pct=total_gross,
            spec_hash_sha256=spec_hash,
            target_allocations_json=normalized_allocs,
            source_summary_json=evidence_summary,
            created_by=actor,
            idempotency_key=eff_key,
            created_at=now_utc,
            updated_at=now_utc,
        )
        session.add(row)
        session.flush()

        self._record_audit(
            session,
            account_id=account.id,
            allocation_version_id=row.id,
            event_type="ALLOCATION_DRAFT_CREATED",
            from_state=None,
            to_state="DRAFT",
            actor=actor,
            actor_role=actor_role,
            request_id=request_id,
            reason=reason,
            details={"version_number": next_ver, "spec_hash_sha256": spec_hash},
            occurred_at=now_utc,
        )
        return self._serialize_version(row)

    def _record_audit(
        self,
        session: Session,
        *,
        account_id: uuid.UUID,
        allocation_version_id: uuid.UUID | None = None,
        proposal_id: uuid.UUID | None = None,
        event_type: str,
        from_state: str | None,
        to_state: str | None,
        actor: str,
        actor_role: str,
        request_id: str,
        reason: str,
        details: dict[str, object] | None = None,
        occurred_at: datetime | None = None,
    ) -> None:
        ts = occurred_at or datetime.now(UTC)
        clean_reason = reason.strip() or event_type
        session.add(
            PortfolioAllocationAuditEventModel(
                account_id=account_id,
                allocation_version_id=allocation_version_id,
                proposal_id=proposal_id,
                event_type=event_type[:48],
                from_state=from_state,
                to_state=to_state,
                actor=actor[:128],
                actor_role=actor_role[:64],
                request_id=request_id[:64],
                reason=clean_reason[:500],
                details_json=dict(details or {}),
                occurred_at=ts,
            )
        )
        self._audit.record(
            session,
            request_id=request_id,
            event_type=f"PHASE11_{event_type.upper()}",
            entity_type="portfolio_allocation_version",
            entity_id=str(allocation_version_id or proposal_id or account_id),
            actor=actor,
            payload={
                "from_state": from_state,
                "to_state": to_state,
                "reason": clean_reason[:200],
            },
            occurred_at=ts,
        )
        session.flush()

    def _transition_allocation(
        self,
        session: Session,
        version_id: uuid.UUID,
        *,
        to_state: str,
        required_action: str,
        event_type: str,
        reason: str,
        provided_token: str | None,
        request_id: str,
        notes: str | None = None,
    ) -> dict[str, object]:
        row = session.get(PortfolioAllocationVersionModel, version_id)
        if row is None:
            raise ResourceNotFoundError(f"Allocation version '{version_id}' not found.")
        account = session.get(PortfolioAccountModel, row.account_id)
        if account is None:
            raise ResourceNotFoundError(f"Portfolio account '{row.account_id}' not found.")
        self._assert_paper_only(account)

        actor, actor_role = self._authorize(
            required_action=required_action, provided_token=provided_token
        )

        from_state = row.lifecycle_status
        allowed = ALLOCATION_ALLOWED_TRANSITIONS.get(from_state, frozenset())
        if to_state not in allowed:
            raise ConflictError(
                f"Forbidden allocation lifecycle transition: {from_state} -> {to_state}."
            )

        now_utc = datetime.now(UTC)
        if to_state == "ACTIVE_PAPER":
            other_active = (
                session.execute(
                    select(PortfolioAllocationVersionModel).where(
                        PortfolioAllocationVersionModel.account_id == account.id,
                        PortfolioAllocationVersionModel.lifecycle_status == "ACTIVE_PAPER",
                        PortfolioAllocationVersionModel.id != row.id,
                    )
                )
                .scalars()
                .first()
            )
            if other_active is not None:
                raise ConflictError(
                    f"Allocation version v{other_active.version_number} is already ACTIVE_PAPER. "
                    "Pause or retire it explicitly before activating another version."
                )
            # Fail closed on missing valuation or unacknowledged CRITICAL risk breach
            limits = self._limits.evaluate_limits(
                session, account.id, as_of_utc=now_utc, persist_breaches=False
            )
            if limits["overall_status"] == "BREACH":
                raise DomainValidationError(
                    "Cannot activate allocation while critical portfolio risk limits are breached."
                )
            row.activated_at = now_utc

        row.lifecycle_status = to_state
        if to_state in {"APPROVED", "ACTIVE_PAPER", "PAUSED", "RETIRED", "REJECTED"}:
            row.is_locked = True
        if to_state == "APPROVED":
            row.reviewed_by = actor
            row.reviewer_role = actor_role
            row.review_notes = (notes or reason)[:500]
            row.approved_at = now_utc
        elif to_state == "REJECTED":
            row.reviewed_by = actor
            row.reviewer_role = actor_role
            row.rejection_reason = (notes or reason)[:500]
        elif to_state == "PAUSED":
            row.paused_at = now_utc
        elif to_state == "RETIRED":
            row.retired_at = now_utc
        row.updated_at = now_utc
        session.flush()

        self._record_audit(
            session,
            account_id=row.account_id,
            allocation_version_id=row.id,
            event_type=event_type,
            from_state=from_state,
            to_state=to_state,
            actor=actor,
            actor_role=actor_role,
            request_id=request_id,
            reason=reason,
            details={"notes": notes} if notes else {},
            occurred_at=now_utc,
        )
        return self._serialize_version(row)

    def submit_for_review(
        self,
        session: Session,
        version_id: uuid.UUID,
        *,
        reason: str = "Submitted draft allocation for human review.",
        provided_token: str | None = None,
        request_id: str = "p11-submit",
    ) -> dict[str, object]:
        return self._transition_allocation(
            session,
            version_id,
            to_state="UNDER_REVIEW",
            required_action="ELIGIBILITY_EVALUATE",
            event_type="ALLOCATION_SUBMITTED_FOR_REVIEW",
            reason=reason,
            provided_token=provided_token,
            request_id=request_id,
        )

    def approve_allocation(
        self,
        session: Session,
        version_id: uuid.UUID,
        *,
        reason: str,
        notes: str | None = None,
        provided_token: str | None = None,
        request_id: str = "p11-approve",
    ) -> dict[str, object]:
        if not reason.strip():
            raise DomainValidationError("Explicit approval reason is required.")
        return self._transition_allocation(
            session,
            version_id,
            to_state="APPROVED",
            required_action="REVIEW_APPROVE",
            event_type="ALLOCATION_APPROVED_FOR_PAPER",
            reason=reason,
            notes=notes,
            provided_token=provided_token,
            request_id=request_id,
        )

    def reject_allocation(
        self,
        session: Session,
        version_id: uuid.UUID,
        *,
        reason: str,
        provided_token: str | None = None,
        request_id: str = "p11-reject",
    ) -> dict[str, object]:
        if not reason.strip():
            raise DomainValidationError("Explicit rejection reason is required.")
        return self._transition_allocation(
            session,
            version_id,
            to_state="REJECTED",
            required_action="REVIEW_REJECT",
            event_type="ALLOCATION_REJECTED",
            reason=reason,
            notes=reason,
            provided_token=provided_token,
            request_id=request_id,
        )

    def activate_allocation(
        self,
        session: Session,
        version_id: uuid.UUID,
        *,
        reason: str = "Explicitly activated approved paper allocation.",
        provided_token: str | None = None,
        request_id: str = "p11-activate",
    ) -> dict[str, object]:
        return self._transition_allocation(
            session,
            version_id,
            to_state="ACTIVE_PAPER",
            required_action="DEPLOYMENT_ACTIVATE",
            event_type="ALLOCATION_ACTIVATED_PAPER",
            reason=reason,
            provided_token=provided_token,
            request_id=request_id,
        )

    def pause_allocation(
        self,
        session: Session,
        version_id: uuid.UUID,
        *,
        reason: str = "Paused active paper allocation.",
        provided_token: str | None = None,
        request_id: str = "p11-pause",
    ) -> dict[str, object]:
        return self._transition_allocation(
            session,
            version_id,
            to_state="PAUSED",
            required_action="DEPLOYMENT_PAUSE",
            event_type="ALLOCATION_PAUSED",
            reason=reason,
            provided_token=provided_token,
            request_id=request_id,
        )

    def retire_allocation(
        self,
        session: Session,
        version_id: uuid.UUID,
        *,
        reason: str = "Retired paper allocation version.",
        provided_token: str | None = None,
        request_id: str = "p11-retire",
    ) -> dict[str, object]:
        return self._transition_allocation(
            session,
            version_id,
            to_state="RETIRED",
            required_action="DEPLOYMENT_ARCHIVE",
            event_type="ALLOCATION_RETIRED",
            reason=reason,
            provided_token=provided_token,
            request_id=request_id,
        )

    def list_allocation_versions(
        self, session: Session, account_id: uuid.UUID
    ) -> list[dict[str, object]]:
        if session.get(PortfolioAccountModel, account_id) is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")
        rows = (
            session.execute(
                select(PortfolioAllocationVersionModel)
                .where(PortfolioAllocationVersionModel.account_id == account_id)
                .order_by(PortfolioAllocationVersionModel.version_number.desc())
            )
            .scalars()
            .all()
        )
        return [self._serialize_version(r) for r in rows]

    def list_audit_events(
        self, session: Session, account_id: uuid.UUID, *, limit: int = 100
    ) -> list[dict[str, object]]:
        if session.get(PortfolioAccountModel, account_id) is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")
        rows = (
            session.execute(
                select(PortfolioAllocationAuditEventModel)
                .where(PortfolioAllocationAuditEventModel.account_id == account_id)
                .order_by(
                    PortfolioAllocationAuditEventModel.occurred_at.desc(),
                    PortfolioAllocationAuditEventModel.id.desc(),
                )
                .limit(limit)
            )
            .scalars()
            .all()
        )
        return [self._serialize_audit(r) for r in rows]

    def get_exposure_overview(
        self,
        session: Session,
        account_id: uuid.UUID,
        *,
        allocation_version_id: uuid.UUID | None = None,
        as_of_utc: datetime | None = None,
    ) -> dict[str, object]:
        """Compute portfolio-level exposure, cash, drift & concentration from ledger truth."""
        eval_now = _ensure_utc(as_of_utc) if as_of_utc else datetime.now(UTC)
        account = session.get(PortfolioAccountModel, account_id)
        if account is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")

        target_ver: PortfolioAllocationVersionModel | None = None
        if allocation_version_id is not None:
            target_ver = session.get(PortfolioAllocationVersionModel, allocation_version_id)
            if target_ver is None or target_ver.account_id != account.id:
                raise ResourceNotFoundError(
                    f"Allocation version '{allocation_version_id}' not found on account."
                )
        else:
            target_ver = (
                session.execute(
                    select(PortfolioAllocationVersionModel)
                    .where(
                        PortfolioAllocationVersionModel.account_id == account.id,
                        PortfolioAllocationVersionModel.lifecycle_status == "ACTIVE_PAPER",
                    )
                    .limit(1)
                )
                .scalars()
                .first()
            )
            if target_ver is None:
                target_ver = (
                    session.execute(
                        select(PortfolioAllocationVersionModel)
                        .where(
                            PortfolioAllocationVersionModel.account_id == account.id,
                            PortfolioAllocationVersionModel.lifecycle_status == "APPROVED",
                        )
                        .order_by(PortfolioAllocationVersionModel.version_number.desc())
                        .limit(1)
                    )
                    .scalars()
                    .first()
                )

        trial = self._ledger.verify_trial_balance(session, account.id)
        intel = self._intel.analyze_portfolio(session, account.id, as_of_utc=eval_now)
        total_equity = (
            Decimal(str(intel["total_equity"])) if intel["total_equity"] is not None else None
        )
        cash_bal = Decimal(str(intel["cash_balance"]))
        reserved_cash = Decimal(str(intel["reserved_cash"]))
        available_cash = round_money(max(ZERO, cash_bal - reserved_cash))

        tgt_by_inst: dict[str, Decimal] = defaultdict(lambda: ZERO)
        tgt_by_strat: dict[str, Decimal] = defaultdict(lambda: ZERO)
        if target_ver is not None:
            for item in target_ver.target_allocations_json or []:
                if isinstance(item, dict):
                    w = Decimal(str(item.get("target_weight", "0")))
                    iid_s = str(item.get("instrument_id", ""))
                    st_s = str(item.get("strategy_id") or "UNASSIGNED")
                    if iid_s:
                        tgt_by_inst[iid_s] = round_money(tgt_by_inst[iid_s] + w)
                    tgt_by_strat[st_s] = round_money(tgt_by_strat[st_s] + w)

        raw_positions = intel.get("positions")
        pos_list = raw_positions if isinstance(raw_positions, list) else []
        inst_rows: list[dict[str, object]] = []
        sector_totals: dict[str, Decimal] = defaultdict(lambda: ZERO)
        asset_class_totals: dict[str, Decimal] = defaultdict(lambda: ZERO)
        currency_totals: dict[str, Decimal] = defaultdict(lambda: ZERO)
        currency_totals[account.base_currency.upper()] = round_money(
            currency_totals[account.base_currency.upper()] + cash_bal
        )

        cur_by_inst: dict[str, Decimal] = {}
        max_abs_drift = ZERO
        hhi = ZERO
        for pos in pos_list:
            if not isinstance(pos, dict):
                continue
            iid_s = str(pos["instrument_id"])
            inst_obj = session.get(InstrumentModel, uuid.UUID(iid_s))
            asset_cls = inst_obj.asset_class if inst_obj else "EQUITY"
            ccy = str(pos.get("currency") or account.base_currency).upper()
            mv = Decimal(str(pos["market_value"])) if pos.get("market_value") is not None else None
            cur_w = (
                round_money(mv / total_equity)
                if mv is not None and total_equity is not None and total_equity > ZERO
                else None
            )
            tgt_w = tgt_by_inst.get(iid_s, ZERO)
            drift = round_money(cur_w - tgt_w) if cur_w is not None else None
            if drift is not None and abs(drift) > max_abs_drift:
                max_abs_drift = abs(drift)
            if cur_w is not None:
                cur_by_inst[iid_s] = cur_w
                hhi = round_money(hhi + (cur_w * cur_w))
            sec = str(pos.get("sector") or "UNCLASSIFIED").upper()
            if cur_w is not None:
                sector_totals[sec] = round_money(sector_totals[sec] + cur_w)
                asset_class_totals[asset_cls] = round_money(asset_class_totals[asset_cls] + cur_w)
            if mv is not None:
                currency_totals[ccy] = round_money(currency_totals[ccy] + mv)
            inst_rows.append(
                {
                    "instrument_id": iid_s,
                    "symbol": pos["symbol"],
                    "sector": sec,
                    "asset_class": asset_cls,
                    "currency": ccy,
                    "quantity": pos["quantity"],
                    "market_value": pos["market_value"],
                    "current_weight_pct": (
                        format_decimal(round_money(cur_w * _PCT_HUNDRED))
                        if cur_w is not None
                        else None
                    ),
                    "target_weight_pct": format_decimal(round_money(tgt_w * _PCT_HUNDRED)),
                    "drift_pct": (
                        format_decimal(round_money(drift * _PCT_HUNDRED))
                        if drift is not None
                        else None
                    ),
                }
            )

        # Include target-only instruments currently at 0 position
        held_iids = {r["instrument_id"] for r in inst_rows}
        for iid_s, tgt_w in sorted(tgt_by_inst.items()):
            if iid_s in held_iids or tgt_w == ZERO:
                continue
            inst_obj = session.get(InstrumentModel, uuid.UUID(iid_s))
            drift_only = round_money(-tgt_w)
            if abs(drift_only) > max_abs_drift:
                max_abs_drift = abs(drift_only)
            inst_rows.append(
                {
                    "instrument_id": iid_s,
                    "symbol": f"{inst_obj.exchange}:{inst_obj.symbol}" if inst_obj else iid_s,
                    "sector": (inst_obj.sector or "UNCLASSIFIED").upper()
                    if inst_obj
                    else "UNKNOWN",
                    "asset_class": inst_obj.asset_class if inst_obj else "EQUITY",
                    "currency": inst_obj.currency if inst_obj else account.base_currency,
                    "quantity": "0",
                    "market_value": "0",
                    "current_weight_pct": "0",
                    "target_weight_pct": format_decimal(round_money(tgt_w * _PCT_HUNDRED)),
                    "drift_pct": format_decimal(round_money(drift_only * _PCT_HUNDRED)),
                }
            )

        cash_weight_pct = (
            round_money((cash_bal / total_equity) * _PCT_HUNDRED)
            if total_equity is not None and total_equity > ZERO
            else None
        )
        strategy_rows = [
            {
                "strategy_id": s_id,
                "target_weight_pct": format_decimal(round_money(w * _PCT_HUNDRED)),
            }
            for s_id, w in sorted(tgt_by_strat.items())
        ]
        gross_exp = (
            Decimal(str(intel["gross_exposure_pct"])) if intel.get("gross_exposure_pct") else None
        )
        return {
            "account_id": str(account.id),
            "account_name": account.name,
            "base_currency": account.base_currency,
            "as_of_utc": eval_now.isoformat(),
            "ledger_trial_balanced": trial.is_balanced,
            "valuation_complete": intel["valuation_complete"],
            "active_allocation_version": (
                self._serialize_version(target_ver) if target_ver is not None else None
            ),
            "total_equity": _dec_str(total_equity),
            "cash_balance": format_decimal(cash_bal),
            "available_cash": format_decimal(available_cash),
            "reserved_cash": format_decimal(reserved_cash),
            "cash_allocation_pct": _dec_str(cash_weight_pct),
            "gross_exposure_pct": _dec_str(gross_exp),
            "net_exposure_pct": _dec_str(gross_exp),
            "leverage_ratio": (
                format_decimal(round_money(gross_exp / _PCT_HUNDRED))
                if gross_exp is not None
                else None
            ),
            "max_abs_drift_pct": format_decimal(round_money(max_abs_drift * _PCT_HUNDRED))
            if intel["valuation_complete"]
            else None,
            "hhi_concentration": format_decimal(hhi) if intel["valuation_complete"] else None,
            "instrument_exposures": inst_rows,
            "strategy_allocations": strategy_rows,
            "sector_exposures_pct": {
                k: format_decimal(round_money(v * _PCT_HUNDRED))
                for k, v in sorted(sector_totals.items())
            },
            "asset_class_exposures_pct": {
                k: format_decimal(round_money(v * _PCT_HUNDRED))
                for k, v in sorted(asset_class_totals.items())
            },
            "currency_exposures": {
                k: format_decimal(v) for k, v in sorted(currency_totals.items())
            },
        }
