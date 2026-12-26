"""Phase 5.5 immutable versioning, promotion state machine, approval, and paper deployment."""

from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
import hashlib
import hmac
import json
import uuid

from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.core.config import (
    ALLOWED_REVIEWER_ROLES,
    FORBIDDEN_REVIEWER_IDS,
    Settings,
    get_settings,
    verify_reviewer_token_hash,
)
from backend.core.domain import ExecutionEnvironment, PaperSessionStatus
from backend.core.exceptions import (
    AuthorizationError,
    ConflictError,
    DomainValidationError,
    LiveTradingDisabledError,
    ResourceNotFoundError,
)
from backend.core.money import ZERO, format_decimal, round_money
from backend.execution.fees import FeeScheduleService
from backend.execution.paper_engine import GAP_POLICIES, PaperTradingEngine
from backend.execution.reconciliation import ExecutionReconciliationService
from backend.governance.eligibility import EligibilityPolicyConfig, ResearchEligibilityEvaluator
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.ingestion import MarketDataIngestionService
from backend.market_data.instruments import InstrumentService
from backend.monitoring.audit import AuditService
from backend.portfolio.ledger import PortfolioAccountingService
from backend.research.context_loader import serialize_json_value
from backend.risk.policies import RiskPolicyService
from backend.storage.models.calendars import TradingCalendarModel
from backend.storage.models.governance import (
    PROMOTION_ALLOWED_TRANSITIONS,
    PaperDeploymentSnapshotModel,
    PromotionAuditEventModel,
    StrategyPromotionModel,
    StrategyVersionModel,
    ValidationRunModel,
)
from backend.storage.models.orders_and_audit import (
    OrderFillModel,
    OrderModel,
    RiskEvaluationModel,
)
from backend.storage.models.paper_trading import (
    ExecutionReconciliationRunModel,
    PaperTradingSessionModel,
)
from backend.storage.models.phase5_research import ResearchExperimentModel
from backend.storage.models.portfolio import PortfolioAccountModel, PositionModel
from backend.storage.models.research import BacktestRunModel, HistoricalDatasetModel
from backend.strategies.registry import StrategyRegistry
from backend.validation.reference_verifier import (
    IndependentValidationService,
    verify_persisted_validation_evidence,
)

_GOVERNANCE_LOCK_KEY = 5512026

ACTION_ALLOWED_ROLES: dict[str, tuple[str, ...]] = {
    "VERSION_CREATE": ("PORTFOLIO_MANAGER", "RESEARCH_OWNER"),
    "VALIDATION_RUN": ("PORTFOLIO_MANAGER", "RISK_REVIEWER", "RESEARCH_OWNER"),
    "VALIDATION_INVALIDATE": ("PORTFOLIO_MANAGER", "RISK_REVIEWER"),
    "ELIGIBILITY_EVALUATE": ("PORTFOLIO_MANAGER", "RISK_REVIEWER", "RESEARCH_OWNER"),
    "REVIEW_APPROVE": ("PORTFOLIO_MANAGER", "RISK_REVIEWER"),
    "REVIEW_REJECT": ("PORTFOLIO_MANAGER", "RISK_REVIEWER", "RESEARCH_OWNER"),
    "REVIEW_REVOKE": ("PORTFOLIO_MANAGER", "RISK_REVIEWER"),
    "DEPLOYMENT_ACTIVATE": ("PORTFOLIO_MANAGER",),
    "DEPLOYMENT_PAUSE": ("PORTFOLIO_MANAGER", "RISK_REVIEWER"),
    "DEPLOYMENT_RESUME": ("PORTFOLIO_MANAGER",),
    "DEPLOYMENT_REVISE": ("PORTFOLIO_MANAGER",),
    "DEPLOYMENT_ARCHIVE": ("PORTFOLIO_MANAGER", "RISK_REVIEWER"),
}


def _canonical_sha256(payload: Mapping[str, object]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _json_dict(value: Mapping[str, object]) -> dict[str, object]:
    normalized = serialize_json_value(dict(value))
    return dict(normalized) if isinstance(normalized, dict) else {}


def _committed_paper_capital(
    session: Session,
    account_id: uuid.UUID,
    *,
    exclude_snapshot_id: uuid.UUID | None = None,
) -> Decimal:
    """Sum capital already committed by live READY/ACTIVE/PAUSED snapshots on an account."""
    rows = list(
        session.execute(
            select(PaperDeploymentSnapshotModel).where(
                PaperDeploymentSnapshotModel.account_id == account_id,
                PaperDeploymentSnapshotModel.deployment_status.in_(
                    ("APPROVED_READY", "ACTIVE", "PAUSED")
                ),
            )
        )
        .scalars()
        .all()
    )
    total = ZERO
    for row in rows:
        if exclude_snapshot_id is not None and row.id == exclude_snapshot_id:
            continue
        total += round_money(row.starting_paper_capital)
    return round_money(total)


class PromotionGovernanceService:
    """Orchestrates strategy versioning, eligibility, human approval, and paper deployment."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        instruments: InstrumentService | None = None,
        calendars: MarketCalendarService | None = None,
        fees: FeeScheduleService | None = None,
        ingestion: MarketDataIngestionService | None = None,
        portfolio: PortfolioAccountingService | None = None,
        risk_policies: RiskPolicyService | None = None,
        paper_engine: PaperTradingEngine | None = None,
        reconciliation: ExecutionReconciliationService | None = None,
        audit: AuditService | None = None,
        evaluator: ResearchEligibilityEvaluator | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._instruments = instruments or InstrumentService()
        self._calendars = calendars or MarketCalendarService()
        self._fees = fees or FeeScheduleService()
        self._ingestion = ingestion or MarketDataIngestionService(self._instruments)
        self._portfolio = portfolio or PortfolioAccountingService(self._ingestion)
        self._risk_policies = risk_policies or RiskPolicyService()
        self._audit = audit or AuditService()
        self._evaluator = evaluator or ResearchEligibilityEvaluator(self._calendars)
        self._paper_engine = paper_engine or PaperTradingEngine(
            settings=self._settings,
            instruments=self._instruments,
            ingestion=self._ingestion,
            portfolio=self._portfolio,
            fees=self._fees,
            calendars=self._calendars,
            audit=self._audit,
        )
        self._reconciliation = reconciliation or ExecutionReconciliationService(
            settings=self._settings,
            portfolio=self._portfolio,
            audit=self._audit,
        )
        self._verifier = IndependentValidationService(audit=self._audit)

    def _acquire_governance_lock(self, session: Session) -> None:
        if session.get_bind().dialect.name == "postgresql":
            session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _GOVERNANCE_LOCK_KEY})

    def _assert_no_live_trading(self) -> None:
        if self._settings.LIVE_TRADING_ENABLED:
            raise LiveTradingDisabledError("LIVE_TRADING_ENABLED must remain permanently false.")

    def _lock_promotion(self, session: Session, promotion_id: uuid.UUID) -> StrategyPromotionModel:
        stmt = select(StrategyPromotionModel).where(StrategyPromotionModel.id == promotion_id)
        if session.get_bind().dialect.name == "postgresql":
            stmt = stmt.with_for_update()
        row = session.execute(stmt).scalar_one_or_none()
        if row is None:
            raise ResourceNotFoundError(f"Strategy promotion '{promotion_id}' not found.")
        return row

    def _record_transition(
        self,
        session: Session,
        *,
        promo: StrategyPromotionModel,
        version: StrategyVersionModel,
        to_state: str,
        action: str,
        actor: str,
        request_id: str,
        reason: str,
        evidence: dict[str, object] | None = None,
    ) -> None:
        from_state = promo.current_state
        if to_state != from_state:
            allowed = PROMOTION_ALLOWED_TRANSITIONS.get(from_state, frozenset())
            if to_state not in allowed:
                raise ConflictError(
                    f"Forbidden promotion state transition: {from_state} -> {to_state}."
                )
        now_utc = datetime.now(UTC)
        promo.current_state = to_state
        promo.updated_at = now_utc
        version.lifecycle_status = to_state
        if to_state not in {"DRAFT", "RESEARCH_REJECTED"}:
            version.is_locked = True
        session.add(
            PromotionAuditEventModel(
                promotion_id=promo.id,
                strategy_version_id=version.id,
                from_state=from_state,
                to_state=to_state,
                action=action,
                actor=actor,
                request_id=request_id,
                reason=reason[:500],
                evidence_json=dict(evidence or {}),
                occurred_at=now_utc,
            )
        )
        self._audit.record(
            session,
            request_id=request_id,
            event_type=f"PROMOTION_{action.upper()}",
            entity_type="strategy_promotion",
            entity_id=str(promo.id),
            actor=actor,
            payload={
                "strategy_version_id": str(version.id),
                "strategy_id": version.strategy_id,
                "version_number": version.version_number,
                "from_state": from_state,
                "to_state": to_state,
                "reason": reason[:250],
            },
            occurred_at=now_utc,
        )
        session.flush()

    def validate_reviewer_authorization(
        self,
        *,
        required_action: str,
        claimed_reviewer_id: str | None = None,
        claimed_reviewer_role: str | None = None,
        provided_token: str | None = None,
    ) -> tuple[str, str]:
        """Fail-closed server-side identity & role binding; rejects client privilege escalation."""
        allowed_for_action = ACTION_ALLOWED_ROLES.get(required_action)
        if not allowed_for_action:
            raise AuthorizationError(f"Unsupported governance action '{required_action}'.")

        if not provided_token or not provided_token.strip():
            raise AuthorizationError("Missing required X-Reviewer-Token credential.")
        candidate_token = provided_token.strip()

        raw_allowlist = [
            r.strip() for r in self._settings.PROMOTION_AUTHORIZED_REVIEWERS if r.strip()
        ]
        allowlist_lower = [r.lower() for r in raw_allowlist]
        if len(allowlist_lower) != len(set(allowlist_lower)):
            raise AuthorizationError(
                "Ambiguous duplicate reviewer IDs in PROMOTION_AUTHORIZED_REVIEWERS; fail-closed."
            )

        token_hash_map = self._settings.PROMOTION_REVIEWER_TOKEN_HASHES
        token_map = self._settings.PROMOTION_REVIEWER_TOKENS
        authenticated_reviewer: str | None = None

        if token_hash_map or token_map:
            matched_reviewers: list[str] = []
            for rid, hash_obj in token_hash_map.items():
                if verify_reviewer_token_hash(candidate_token, hash_obj.get_secret_value()):
                    matched_reviewers.append(rid.strip())
            for rid, secret_obj in token_map.items():
                if rid.strip().lower() in {k.lower() for k in token_hash_map}:
                    continue
                if hmac.compare_digest(candidate_token, secret_obj.get_secret_value()):
                    matched_reviewers.append(rid.strip())
            if len(matched_reviewers) > 1:
                raise AuthorizationError(
                    "Ambiguous reviewer credential matches multiple identities; fail-closed."
                )
            if len(matched_reviewers) == 1:
                authenticated_reviewer = matched_reviewers[0]
        else:
            if not raw_allowlist:
                raise AuthorizationError(
                    "Server reviewer allowlist PROMOTION_AUTHORIZED_REVIEWERS is empty; "
                    "fail-closed."
                )
            if len(raw_allowlist) > 1:
                raise AuthorizationError(
                    "Multiple reviewers configured without distinct PROMOTION_REVIEWER_TOKENS or "
                    "PROMOTION_REVIEWER_TOKEN_HASHES; fail-closed."
                )
            expected_secret = self._settings.PROMOTION_REVIEWER_TOKEN
            if expected_secret is None:
                raise AuthorizationError(
                    "Server reviewer secret PROMOTION_REVIEWER_TOKEN is not configured; "
                    "fail-closed."
                )
            if hmac.compare_digest(candidate_token, expected_secret.get_secret_value()):
                authenticated_reviewer = raw_allowlist[0]

        if not authenticated_reviewer:
            raise AuthorizationError("Invalid X-Reviewer-Token credential.")

        if (
            len(authenticated_reviewer) < 2
            or authenticated_reviewer.lower() in FORBIDDEN_REVIEWER_IDS
        ):
            raise AuthorizationError(
                "Configured reviewer identity is forbidden (cannot be bot/system/anonymous)."
            )

        disabled_lower = {r.strip().lower() for r in self._settings.PROMOTION_DISABLED_REVIEWERS}
        if authenticated_reviewer.lower() in disabled_lower:
            raise AuthorizationError(
                f"Reviewer identity '{authenticated_reviewer}' is disabled; fail-closed."
            )

        exp_map = self._settings.PROMOTION_REVIEWER_TOKEN_EXPIRES_AT
        for exp_id, exp_at in exp_map.items():
            if exp_id.strip().lower() == authenticated_reviewer.lower():
                if datetime.now(UTC) >= exp_at:
                    raise AuthorizationError(
                        f"Reviewer credential for '{authenticated_reviewer}' expired at "
                        f"{exp_at.isoformat()}; fail-closed."
                    )

        if raw_allowlist and authenticated_reviewer.lower() not in set(allowlist_lower):
            raise AuthorizationError(
                f"Reviewer identity '{authenticated_reviewer}' is not in "
                "PROMOTION_AUTHORIZED_REVIEWERS; fail-closed."
            )

        # Look up server-bound permitted roles (never derived from client payloads)
        roles_map = self._settings.PROMOTION_REVIEWER_ROLES
        matching_role_keys = [
            k for k in roles_map if k.strip().lower() == authenticated_reviewer.lower()
        ]
        if len(matching_role_keys) > 1:
            raise AuthorizationError(
                "Ambiguous duplicate role bindings for authenticated reviewer; fail-closed."
            )
        if not matching_role_keys:
            raise AuthorizationError(
                f"No server-side role binding configured for reviewer '{authenticated_reviewer}' "
                "in PROMOTION_REVIEWER_ROLES; fail-closed."
            )
        raw_bound_roles = roles_map[matching_role_keys[0]]
        bound_roles = [r.strip().upper() for r in raw_bound_roles if r.strip()]
        if not bound_roles or any(r not in ALLOWED_REVIEWER_ROLES for r in bound_roles):
            raise AuthorizationError(
                f"Invalid or empty role binding for reviewer '{authenticated_reviewer}'; "
                "fail-closed."
            )

        if claimed_reviewer_id is not None and claimed_reviewer_id.strip():
            if claimed_reviewer_id.strip().lower() != authenticated_reviewer.lower():
                raise AuthorizationError(
                    "Spoofed reviewer identity: request identity does not match token."
                )

        if claimed_reviewer_role is not None and claimed_reviewer_role.strip():
            clean_claimed_role = claimed_reviewer_role.strip().upper()
            if clean_claimed_role not in ALLOWED_REVIEWER_ROLES:
                raise AuthorizationError(
                    f"Reviewer role '{claimed_reviewer_role}' is invalid; must be one of "
                    f"{sorted(ALLOWED_REVIEWER_ROLES)}."
                )
            if clean_claimed_role not in bound_roles:
                raise AuthorizationError(
                    f"Role escalation rejected: reviewer '{authenticated_reviewer}' holds "
                    f"{bound_roles}, not '{clean_claimed_role}'."
                )
            if clean_claimed_role not in allowed_for_action:
                raise AuthorizationError(
                    f"Reviewer role '{clean_claimed_role}' is not authorized for action "
                    f"'{required_action}' (requires one of {list(allowed_for_action)})."
                )
            return authenticated_reviewer, clean_claimed_role

        for permitted_role in bound_roles:
            if permitted_role in allowed_for_action:
                return authenticated_reviewer, permitted_role

        raise AuthorizationError(
            f"Reviewer '{authenticated_reviewer}' with server roles {bound_roles} is not "
            f"authorized for action '{required_action}' "
            f"(requires one of {list(allowed_for_action)})."
        )

    def _verify_strategy_version_hash(self, sv: StrategyVersionModel) -> None:
        recomputed = _canonical_sha256(
            {
                "strategy_id": sv.strategy_id,
                "version_number": sv.version_number,
                "source_ref": sv.strategy_source_ref,
                "parameters": dict(sv.parameters_json or {}),
                "universe": list(sv.instrument_universe_json or []),
                "timeframe": sv.timeframe,
                "risk_config": dict(sv.risk_config_json or {}),
                "backtest_run_id": str(sv.backtest_run_id),
                "dataset_checksum_sha256": sv.dataset_checksum_sha256,
                "fee_schedule_code": sv.fee_schedule_code,
                "slippage_bps": format_decimal(sv.slippage_bps),
            }
        )
        if recomputed != sv.config_hash_sha256:
            raise ConflictError(
                "StrategyVersion config_hash_sha256 mismatch; version integrity compromised."
            )
        risk_cfg = dict(sv.risk_config_json or {})
        if bool(risk_cfg.get("allow_short_selling", False)) or str(
            risk_cfg.get("leverage", "1.0")
        ) not in {"1", "1.0"}:
            raise ConflictError("StrategyVersion violates 1x long-only cash-settled invariants.")

    def _verify_snapshot_integrity(
        self,
        sv: StrategyVersionModel,
        snap: PaperDeploymentSnapshotModel,
    ) -> None:
        self._verify_strategy_version_hash(sv)
        if snap.strategy_version_id != sv.id:
            raise ConflictError("Snapshot strategy_version_id mismatch.")
        if dict(snap.parameters_json or {}) != dict(sv.parameters_json or {}):
            raise ConflictError("Deployment snapshot parameters diverged from StrategyVersion.")
        if list(snap.instrument_universe_json or []) != list(sv.instrument_universe_json or []):
            raise ConflictError("Deployment snapshot universe diverged from StrategyVersion.")
        if (
            snap.dataset_id != sv.dataset_id
            or snap.dataset_checksum_sha256 != sv.dataset_checksum_sha256
        ):
            raise ConflictError(
                "Deployment snapshot dataset reference diverged from StrategyVersion."
            )
        snap_rc = dict(snap.risk_config_json or {})
        if bool(snap_rc.get("allow_short_selling", False)) or str(
            snap_rc.get("leverage", "1.0")
        ) not in {"1", "1.0"}:
            raise ConflictError("Deployment snapshot violates 1x long-only risk invariants.")
        recomputed_snap = _canonical_sha256(
            {
                "strategy_version_id": str(snap.strategy_version_id),
                "snapshot_version": snap.snapshot_version,
                "account_id": str(snap.account_id),
                "instrument_id": str(snap.instrument_id),
                "parameters": dict(snap.parameters_json or {}),
                "risk_config": dict(snap.risk_config_json or {}),
                "starting_paper_capital": format_decimal(round_money(snap.starting_paper_capital)),
                "fee_schedule_code": snap.fee_schedule_code,
                "dataset_checksum_sha256": snap.dataset_checksum_sha256,
                "session_config": dict(snap.session_config_json or {}),
            }
        )
        if recomputed_snap != snap.snapshot_checksum_sha256:
            raise ConflictError(
                "PaperDeploymentSnapshot snapshot_checksum_sha256 mismatch; "
                "deployment snapshot integrity compromised."
            )

    def create_strategy_version(
        self,
        session: Session,
        *,
        backtest_run_id: uuid.UUID,
        created_by: str | None = None,
        provided_token: str | None = None,
        version_tag: str | None = None,
        walk_forward_experiment_id: uuid.UUID | None = None,
        monte_carlo_experiment_id: uuid.UUID | None = None,
        bootstrap_experiment_id: uuid.UUID | None = None,
        overfitting_experiment_id: uuid.UUID | None = None,
        sensitivity_experiment_id: uuid.UUID | None = None,
        portfolio_experiment_id: uuid.UUID | None = None,
        idempotency_key: str | None = None,
        request_id: str = "governance-create-version",
    ) -> tuple[StrategyVersionModel, StrategyPromotionModel]:
        """Create an immutable StrategyVersion and initial DRAFT StrategyPromotion."""
        self._assert_no_live_trading()
        auth_actor, auth_role = self.validate_reviewer_authorization(
            required_action="VERSION_CREATE",
            claimed_reviewer_id=created_by,
            provided_token=provided_token,
        )
        if idempotency_key:
            existing_sv = session.execute(
                select(StrategyVersionModel).where(
                    StrategyVersionModel.idempotency_key == idempotency_key
                )
            ).scalar_one_or_none()
            if existing_sv is not None:
                if existing_sv.backtest_run_id != backtest_run_id:
                    raise ConflictError(
                        "idempotency_key is already bound to a different backtest_run_id."
                    )
                existing_promo = session.execute(
                    select(StrategyPromotionModel).where(
                        StrategyPromotionModel.strategy_version_id == existing_sv.id
                    )
                ).scalar_one()
                return existing_sv, existing_promo

        backtest = session.get(BacktestRunModel, backtest_run_id)
        if backtest is None:
            raise ResourceNotFoundError(f"Backtest run '{backtest_run_id}' not found.")
        if backtest.status != "SUCCEEDED":
            raise DomainValidationError(
                f"Cannot create strategy version from non-SUCCEEDED backtest ({backtest.status})."
            )
        dataset = session.get(HistoricalDatasetModel, backtest.dataset_id)
        if dataset is None:
            raise ResourceNotFoundError(f"Dataset '{backtest.dataset_id}' not found.")
        instrument = self._instruments.get_instrument(session, backtest.instrument_id)
        calendar = session.get(TradingCalendarModel, instrument.calendar_code)

        strat_meta = StrategyRegistry.get_metadata(backtest.strategy_id)
        strat_inst = StrategyRegistry.create(
            backtest.strategy_id, dict(backtest.strategy_params or {})
        )
        strat_cls = type(strat_inst)
        source_ref = f"{strat_cls.__module__}.{strat_cls.__qualname__}@{strat_meta.version}"

        # Enforce zero-leverage, cash-settled 1x long-only invariants on captured risk config
        risk_cfg = dict(backtest.risk_config or {})
        if bool(risk_cfg.get("allow_short_selling", False)):
            raise DomainValidationError("Short selling is forbidden; strategy must be long-only.")
        risk_cfg["allow_short_selling"] = False
        risk_cfg["leverage"] = "1.0"
        risk_cfg["settlement"] = "CASH"

        if portfolio_experiment_id is not None:
            risk_cfg["portfolio_experiment_id"] = str(portfolio_experiment_id)
        else:
            risk_cfg.pop("portfolio_experiment_id", None)

        for exp_id, exp_label, expected_type in (
            (walk_forward_experiment_id, "walk_forward_experiment_id", "WALK_FORWARD"),
            (monte_carlo_experiment_id, "monte_carlo_experiment_id", "ROBUSTNESS"),
            (bootstrap_experiment_id, "bootstrap_experiment_id", "ROBUSTNESS"),
            (overfitting_experiment_id, "overfitting_experiment_id", "ROBUSTNESS"),
            (sensitivity_experiment_id, "sensitivity_experiment_id", "ROBUSTNESS"),
            (portfolio_experiment_id, "portfolio_experiment_id", "PORTFOLIO_RESEARCH"),
        ):
            if exp_id is not None:
                exp = session.get(ResearchExperimentModel, exp_id)
                if exp is None:
                    raise ResourceNotFoundError(f"Experiment '{exp_id}' ({exp_label}) not found.")
                if exp.experiment_type != expected_type:
                    raise DomainValidationError(
                        f"{exp_label} must reference a '{expected_type}' experiment."
                    )

        clean_actor = auth_actor
        self._acquire_governance_lock(session)
        next_ver_num = (
            session.execute(
                select(func.coalesce(func.max(StrategyVersionModel.version_number), 0)).where(
                    StrategyVersionModel.strategy_id == strat_meta.strategy_id
                )
            ).scalar_one()
            + 1
        )
        universe = [
            {
                "instrument_id": str(instrument.id),
                "symbol": instrument.symbol,
                "exchange": instrument.exchange,
                "region": instrument.region,
                "asset_class": instrument.asset_class,
                "currency": instrument.currency,
                "timezone": instrument.timezone,
                "calendar_code": instrument.calendar_code,
                "lot_size": format_decimal(instrument.lot_size),
                "tick_size": format_decimal(instrument.tick_size),
            }
        ]
        clean_params: dict[str, object] = {
            k: format_decimal(v) if isinstance(v, Decimal) else v
            for k, v in strat_inst.params.items()
        }
        indicator_cfg = {
            "parameters": clean_params,
            "timeframe": backtest.timeframe,
            "engine_version": backtest.engine_version,
        }
        data_provenance = {
            "source": dataset.source,
            "license_note": dataset.license_note,
            "is_adjusted": dataset.is_adjusted,
            "status": dataset.status,
            "record_count": dataset.record_count,
            "missing_bars_count": dataset.missing_bars_count,
            "start_timestamp": dataset.start_timestamp.isoformat(),
            "end_timestamp": dataset.end_timestamp.isoformat(),
            "normalized_timezone": dataset.normalized_timezone,
        }
        cal_status = calendar.verification_status if calendar is not None else "MISSING"
        cal_provenance = (
            {
                "calendar_code": calendar.code,
                "exchange": calendar.exchange,
                "version": calendar.version,
                "verification_status": calendar.verification_status,
                "source_name": calendar.source_name,
                "verification_method": calendar.verification_method,
                "coverage_start_date": calendar.coverage_start_date.isoformat()
                if calendar.coverage_start_date
                else None,
                "coverage_end_date": calendar.coverage_end_date.isoformat()
                if calendar.coverage_end_date
                else None,
                "verified_at": calendar.verified_at.isoformat() if calendar.verified_at else None,
            }
            if calendar is not None
            else {"calendar_code": instrument.calendar_code, "verification_status": "MISSING"}
        )
        raw_ca_backtest = (backtest.assumptions or {}).get("corporate_actions")
        ca_list = list(raw_ca_backtest) if isinstance(raw_ca_backtest, list) else []
        raw_ca_prov = (backtest.assumptions or {}).get("ca_adjustment_provenance")
        if not isinstance(raw_ca_prov, dict) and isinstance(
            getattr(dataset, "adjustment_metadata_json", None), dict
        ):
            raw_ca_prov = dict(dataset.adjustment_metadata_json)  # type: ignore[arg-type]
        exec_assumptions: dict[str, object] = {
            "slippage_bps": format_decimal(backtest.slippage_bps),
            "volume_impact_bps": format_decimal(backtest.volume_impact_bps),
            "max_participation_rate": format_decimal(backtest.max_participation_rate),
            "execution_model": backtest.execution_model,
            "gap_policy": backtest.gap_policy,
            "session_minutes_per_day": backtest.session_minutes_per_day,
            "corporate_actions": ca_list,
        }
        if isinstance(raw_ca_prov, dict):
            exec_assumptions["ca_adjustment_provenance"] = raw_ca_prov

        clean_risk_cfg = _json_dict(risk_cfg)
        config_payload = {
            "strategy_id": strat_meta.strategy_id,
            "version_number": next_ver_num,
            "source_ref": source_ref,
            "parameters": clean_params,
            "universe": universe,
            "timeframe": backtest.timeframe,
            "risk_config": clean_risk_cfg,
            "backtest_run_id": str(backtest.id),
            "dataset_checksum_sha256": dataset.checksum_sha256,
            "fee_schedule_code": backtest.fee_schedule_code,
            "slippage_bps": format_decimal(backtest.slippage_bps),
        }
        config_hash = _canonical_sha256(config_payload)
        tag = (
            version_tag.strip()
            if version_tag and version_tag.strip()
            else f"v{next_ver_num}-{strat_meta.version}-{config_hash[:8]}"
        )

        now_utc = datetime.now(UTC)
        sv = StrategyVersionModel(
            strategy_id=strat_meta.strategy_id,
            version_number=next_ver_num,
            version_tag=tag[:64],
            config_hash_sha256=config_hash,
            strategy_source_ref=source_ref,
            strategy_code_version=strat_meta.version,
            parameters_json=clean_params,
            instrument_universe_json=universe,
            market_region=instrument.region,
            timeframe=backtest.timeframe,
            indicator_config_json=indicator_cfg,
            entry_rules=strat_meta.entry_conditions,
            exit_rules=strat_meta.exit_conditions,
            position_sizing_rule=strat_meta.position_sizing,
            risk_constraints_rule=strat_meta.risk_constraints,
            risk_config_json=_json_dict(risk_cfg),
            backtest_run_id=backtest.id,
            walk_forward_experiment_id=walk_forward_experiment_id,
            monte_carlo_experiment_id=monte_carlo_experiment_id,
            bootstrap_experiment_id=bootstrap_experiment_id,
            overfitting_experiment_id=overfitting_experiment_id,
            sensitivity_experiment_id=sensitivity_experiment_id,
            dataset_id=dataset.id,
            dataset_version=dataset.version,
            dataset_checksum_sha256=dataset.checksum_sha256,
            data_provenance_json=data_provenance,
            calendar_code=instrument.calendar_code,
            calendar_verification_status=cal_status,
            calendar_provenance_json=cal_provenance,
            fee_schedule_code=backtest.fee_schedule_code,
            fee_assumptions_json=_json_dict(backtest.fee_schedule_snapshot or {}),
            slippage_bps=backtest.slippage_bps,
            execution_assumptions_json=_json_dict(exec_assumptions),
            is_locked=False,
            lifecycle_status="DRAFT",
            created_by=clean_actor,
            idempotency_key=idempotency_key,
            created_at=now_utc,
        )
        session.add(sv)
        session.flush()

        promo = StrategyPromotionModel(
            strategy_version_id=sv.id,
            current_state="DRAFT",
            eligibility_status="NOT_EVALUATED",
            eligibility_policy_json={},
            created_at=now_utc,
            updated_at=now_utc,
        )
        session.add(promo)
        session.flush()

        session.add(
            PromotionAuditEventModel(
                promotion_id=promo.id,
                strategy_version_id=sv.id,
                from_state=None,
                to_state="DRAFT",
                action="VERSION_CREATED",
                actor=clean_actor,
                request_id=request_id,
                reason=(
                    f"Created immutable strategy version {sv.version_tag} "
                    f"from backtest {backtest.id}."
                ),
                evidence_json={
                    "config_hash_sha256": config_hash,
                    "backtest_run_id": str(backtest.id),
                },
                occurred_at=now_utc,
            )
        )
        self._audit.record(
            session,
            request_id=request_id,
            event_type="STRATEGY_VERSION_CREATED",
            entity_type="strategy_version",
            entity_id=str(sv.id),
            actor=clean_actor,
            payload={
                "strategy_id": sv.strategy_id,
                "version_number": sv.version_number,
                "config_hash_sha256": config_hash,
                "promotion_id": str(promo.id),
            },
            occurred_at=now_utc,
        )
        session.flush()
        return sv, promo

    def evaluate_eligibility(
        self,
        session: Session,
        promotion_id: uuid.UUID,
        *,
        policy: EligibilityPolicyConfig | None = None,
        actor: str | None = None,
        provided_token: str | None = None,
        request_id: str = "governance-evaluate",
    ) -> tuple[StrategyPromotionModel, dict[str, object]]:
        """Transition version into RESEARCH_VALIDATION_PENDING and evaluate eligibility gates."""
        self._assert_no_live_trading()
        auth_actor, auth_role = self.validate_reviewer_authorization(
            required_action="ELIGIBILITY_EVALUATE",
            claimed_reviewer_id=actor,
            provided_token=provided_token,
        )
        promo = self._lock_promotion(session, promotion_id)
        sv = session.get(StrategyVersionModel, promo.strategy_version_id)
        if sv is None:
            raise ResourceNotFoundError(
                f"Strategy version '{promo.strategy_version_id}' not found."
            )
        self._verify_strategy_version_hash(sv)

        if promo.approval_decision == "REVOKED":
            raise ConflictError(
                "Cannot re-evaluate a revoked promotion; create a new strategy version instead."
            )
        if promo.current_state in {
            "APPROVED_FOR_PAPER",
            "PAPER_ACTIVE",
            "PAPER_PAUSED",
            "PAPER_REJECTED",
        }:
            raise ConflictError(
                f"Cannot re-run research eligibility gate while in state '{promo.current_state}'; "
                "create a new strategy version instead."
            )

        backtest = session.get(BacktestRunModel, sv.backtest_run_id)
        dataset = session.get(HistoricalDatasetModel, sv.dataset_id)
        if backtest is None or dataset is None:
            raise ResourceNotFoundError("Linked backtest or dataset no longer exists.")

        # Re-evaluating PAPER_ARCHIVED, DRAFT, or RESEARCH_REJECTED must enter PENDING cleanly
        if promo.current_state != "RESEARCH_VALIDATION_PENDING":
            self._record_transition(
                session,
                promo=promo,
                version=sv,
                to_state="RESEARCH_VALIDATION_PENDING",
                action="SUBMITTED_FOR_VALIDATION",
                actor="system:eligibility_evaluator",
                request_id=request_id,
                reason="Submitted strategy version to research eligibility gate.",
                evidence={"triggered_by": auth_actor, "reviewer_role": auth_role},
            )

        calendar = session.get(TradingCalendarModel, sv.calendar_code)
        eff_policy = policy or EligibilityPolicyConfig()
        report = self._evaluator.evaluate(
            session,
            version=sv,
            backtest=backtest,
            dataset=dataset,
            calendar=calendar,
            policy=eff_policy,
        )
        overall = str(report["overall_status"])
        promo.eligibility_status = overall
        promo.eligibility_policy_json = eff_policy.to_json_dict()
        promo.eligibility_report_json = report
        promo.validation_evidence_json = {
            "backtest_run_id": str(backtest.id),
            "dataset_checksum_sha256": dataset.checksum_sha256,
            "calendar_verification_status": calendar.verification_status if calendar else "MISSING",
            "evaluated_at": report["evaluated_at"],
            "overall_status": overall,
        }
        # Clear any prior approval metadata on fresh re-validation of archived versions
        promo.approval_decision = None
        promo.approval_timestamp = None
        promo.reviewer_id = None
        promo.reviewer_role = None
        promo.approval_notes = None
        promo.rejection_reason = None
        promo.approved_risk_config_json = None

        target_state = "RESEARCH_REJECTED" if overall == "BLOCKED" else "ELIGIBLE_FOR_REVIEW"
        self._record_transition(
            session,
            promo=promo,
            version=sv,
            to_state=target_state,
            action="ELIGIBILITY_EVALUATED",
            actor="system:eligibility_evaluator",
            request_id=request_id,
            reason=f"Research eligibility evaluated as {overall}.",
            evidence={
                "overall_status": overall,
                "summary": report.get("summary"),
                "triggered_by": auth_actor,
                "reviewer_role": auth_role,
            },
        )
        return promo, report

    def revoke_promotion(
        self,
        session: Session,
        promotion_id: uuid.UUID,
        *,
        reason: str,
        actor: str | None = None,
        reviewer_role: str | None = None,
        provided_token: str | None = None,
        request_id: str = "governance-revoke",
    ) -> StrategyPromotionModel:
        """Explicitly revoke an approved/paused promotion, disabling deployment activation."""
        self._assert_no_live_trading()
        auth_actor, auth_role = self.validate_reviewer_authorization(
            required_action="REVIEW_REVOKE",
            claimed_reviewer_id=actor,
            claimed_reviewer_role=reviewer_role,
            provided_token=provided_token,
        )
        clean_reason = reason.strip()
        if len(clean_reason) < 3:
            raise DomainValidationError("Revocation reason must be at least 3 characters.")

        self._acquire_governance_lock(session)
        promo = self._lock_promotion(session, promotion_id)
        sv = session.get(StrategyVersionModel, promo.strategy_version_id)
        if sv is None:
            raise ResourceNotFoundError(
                f"Strategy version '{promo.strategy_version_id}' not found."
            )
        if (
            promo.current_state not in {"APPROVED_FOR_PAPER", "PAPER_PAUSED"}
            or promo.approval_decision != "APPROVED"
        ):
            raise ConflictError(
                "Can only revoke approved promotions in 'APPROVED_FOR_PAPER' or 'PAPER_PAUSED' "
                f"state (current: '{promo.current_state}', decision: '{promo.approval_decision}')."
            )

        snaps = list(
            session.execute(
                select(PaperDeploymentSnapshotModel).where(
                    PaperDeploymentSnapshotModel.promotion_id == promo.id
                )
            )
            .scalars()
            .all()
        )
        now_utc = datetime.now(UTC)
        for snap in snaps:
            if snap.paper_session_id is not None:
                ps = session.get(PaperTradingSessionModel, snap.paper_session_id)
                if ps is not None and ps.status != PaperSessionStatus.STOPPED.value:
                    self._paper_engine.stop_session(
                        session,
                        ps.id,
                        cancel_open_orders=True,
                        reason=f"Approval revoked: {clean_reason}",
                        request_id=request_id,
                        allow_governed_caller=True,
                    )
            if snap.deployment_status != "ARCHIVED":
                snap.deployment_status = "ARCHIVED"
                snap.updated_at = now_utc

        promo.reviewer_id = auth_actor
        promo.reviewer_role = auth_role
        promo.approval_decision = "REVOKED"
        promo.rejection_reason = clean_reason[:500]
        self._record_transition(
            session,
            promo=promo,
            version=sv,
            to_state="PAPER_REJECTED",
            action="HUMAN_REVOKED",
            actor=auth_actor,
            request_id=request_id,
            reason=clean_reason[:500],
            evidence={"reviewer_role": auth_role},
        )
        return promo

    def review_promotion(
        self,
        session: Session,
        promotion_id: uuid.UUID,
        *,
        decision: str,
        reviewer_id: str | None = None,
        reviewer_role: str | None = None,
        provided_token: str | None = None,
        approval_notes: str = "",
        rejection_reason: str | None = None,
        account_id: uuid.UUID | None = None,
        starting_paper_capital: Decimal | None = None,
        slippage_bps: Decimal | None = None,
        max_participation_rate: Decimal | None = None,
        fee_schedule_code: str | None = None,
        gap_policy: str = "REJECT_INCOMPLETE",
        override_warnings: bool = False,
        idempotency_key: str | None = None,
        request_id: str = "governance-review",
    ) -> tuple[StrategyPromotionModel, PaperDeploymentSnapshotModel | None]:
        """Execute authenticated human approval or rejection for paper promotion."""
        self._assert_no_live_trading()
        clean_decision = decision.strip().upper()
        if clean_decision not in {"APPROVED", "REJECTED"}:
            raise DomainValidationError("decision must be 'APPROVED' or 'REJECTED'.")
        req_action = "REVIEW_APPROVE" if clean_decision == "APPROVED" else "REVIEW_REJECT"
        clean_reviewer, clean_role = self.validate_reviewer_authorization(
            required_action=req_action,
            claimed_reviewer_id=reviewer_id,
            claimed_reviewer_role=reviewer_role,
            provided_token=provided_token,
        )

        self._acquire_governance_lock(session)

        req_hash = _canonical_sha256(
            {
                "promotion_id": str(promotion_id),
                "decision": clean_decision,
                "reviewer_id": clean_reviewer,
                "account_id": str(account_id) if account_id else None,
                "starting_paper_capital": (
                    format_decimal(round_money(starting_paper_capital))
                    if starting_paper_capital is not None
                    else None
                ),
                "slippage_bps": format_decimal(slippage_bps) if slippage_bps is not None else None,
                "max_participation_rate": (
                    format_decimal(max_participation_rate)
                    if max_participation_rate is not None
                    else None
                ),
                "fee_schedule_code": fee_schedule_code,
                "gap_policy": gap_policy.strip().upper(),
                "override_warnings": override_warnings,
            }
        )

        if idempotency_key:
            existing_promo_idem = session.execute(
                select(StrategyPromotionModel).where(
                    StrategyPromotionModel.idempotency_key == idempotency_key
                )
            ).scalar_one_or_none()
            if existing_promo_idem is not None:
                if (
                    existing_promo_idem.id != promotion_id
                    or existing_promo_idem.approval_decision != clean_decision
                ):
                    raise ConflictError(
                        "idempotency_key replay with mismatched promotion or decision rejected."
                    )
                return existing_promo_idem, None

            existing_snap = session.execute(
                select(PaperDeploymentSnapshotModel).where(
                    PaperDeploymentSnapshotModel.idempotency_key == idempotency_key
                )
            ).scalar_one_or_none()
            if existing_snap is not None:
                if existing_snap.promotion_id != promotion_id or (
                    existing_snap.idempotency_request_hash is not None
                    and existing_snap.idempotency_request_hash != req_hash
                ):
                    raise ConflictError(
                        "idempotency_key replay with mismatched promotion or parameters rejected."
                    )
                promo_existing = self._lock_promotion(session, existing_snap.promotion_id)
                return promo_existing, existing_snap

        promo = self._lock_promotion(session, promotion_id)
        sv = session.get(StrategyVersionModel, promo.strategy_version_id)
        if sv is None:
            raise ResourceNotFoundError(
                f"Strategy version '{promo.strategy_version_id}' not found."
            )
        self._verify_strategy_version_hash(sv)

        if promo.approval_decision == "REVOKED":
            raise ConflictError("Revoked promotions cannot be reviewed or restored.")
        if promo.current_state != "ELIGIBLE_FOR_REVIEW":
            raise ConflictError(
                "Human review requires state ELIGIBLE_FOR_REVIEW "
                f"(current: '{promo.current_state}')."
            )

        now_utc = datetime.now(UTC)
        if clean_decision == "REJECTED":
            reason_txt = (rejection_reason or approval_notes or "").strip()
            if not reason_txt:
                raise DomainValidationError(
                    "rejection_reason is required when rejecting promotion."
                )
            promo.reviewer_id = clean_reviewer
            promo.reviewer_role = clean_role
            promo.approval_timestamp = now_utc
            promo.approval_decision = "REJECTED"
            promo.approval_notes = approval_notes.strip() or None
            promo.rejection_reason = reason_txt[:500]
            if idempotency_key:
                promo.idempotency_key = idempotency_key
            self._record_transition(
                session,
                promo=promo,
                version=sv,
                to_state="PAPER_REJECTED",
                action="HUMAN_REJECTED",
                actor=clean_reviewer,
                request_id=request_id,
                reason=reason_txt[:500],
                evidence={"reviewer_role": clean_role},
            )
            return promo, None

        # Approval branch: prevent self-approval & fail-closed on eligibility/risk/kill-switch
        if sv.created_by.strip().lower() == clean_reviewer.lower():
            raise AuthorizationError(
                f"Self-approval forbidden: reviewer '{clean_reviewer}' cannot approve "
                "their own strategy version submission."
            )
        if self._settings.TRADING_MODE != "paper":
            raise ConflictError(
                f"Approval blocked: TRADING_MODE is '{self._settings.TRADING_MODE}' "
                "(must be 'paper')."
            )
        if promo.eligibility_status == "BLOCKED" or promo.eligibility_status == "NOT_EVALUATED":
            raise ConflictError(
                f"Cannot approve promotion when eligibility_status is '{promo.eligibility_status}'."
            )
        if promo.eligibility_status == "REVIEW_REQUIRED" and not (
            override_warnings and approval_notes.strip()
        ):
            raise DomainValidationError(
                "Eligibility status is REVIEW_REQUIRED; reviewer must set override_warnings=true "
                "and record explicit approval_notes."
            )

        dataset = session.get(HistoricalDatasetModel, sv.dataset_id)
        if dataset is None or dataset.checksum_sha256 != sv.dataset_checksum_sha256:
            raise ConflictError("Dataset missing or checksum changed since version capture.")
        if dataset.status != "VALID":
            raise ConflictError(
                f"Cannot promote version using invalidated/non-VALID dataset ({dataset.status})."
            )

        # Re-verify persistent independent validation evidence atomically at approval time
        backtest = session.get(BacktestRunModel, sv.backtest_run_id)
        if backtest is None:
            raise ConflictError("Approval blocked: linked BacktestRunModel is missing.")
        latest_val = session.execute(
            select(ValidationRunModel)
            .where(ValidationRunModel.strategy_version_id == sv.id)
            .order_by(ValidationRunModel.validation_timestamp.desc())
            .limit(1)
        ).scalar_one_or_none()
        max_val_hours = min(
            max(
                1,
                int(
                    str((promo.eligibility_policy_json or {}).get("max_validation_age_hours", 168))
                ),
            ),
            720,
        )
        req_portfolio = bool(
            (promo.eligibility_policy_json or {}).get("require_portfolio_research", False)
        )
        req_cal_policy = bool(
            (promo.eligibility_policy_json or {}).get("require_verified_calendar", True)
        )
        val_failures = verify_persisted_validation_evidence(
            latest_val,
            version=sv,
            backtest=backtest,
            dataset=dataset,
            now_utc=now_utc,
            max_age_hours=max_val_hours,
            require_portfolio_research=req_portfolio,
        )
        if val_failures or latest_val is None:
            raise ConflictError(
                "Approval blocked: "
                + ("; ".join(val_failures) if val_failures else "missing validation.")
            )

        if account_id is None:
            raise DomainValidationError("account_id is required when approving for paper trading.")
        if starting_paper_capital is None or starting_paper_capital <= ZERO:
            raise DomainValidationError("starting_paper_capital must be strictly positive.")

        acct_stmt = select(PortfolioAccountModel).where(PortfolioAccountModel.id == account_id)
        if session.get_bind().dialect.name == "postgresql":
            acct_stmt = acct_stmt.with_for_update()
        account = session.execute(acct_stmt).scalar_one_or_none()
        if account is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")
        if account.environment != ExecutionEnvironment.PAPER.value:
            raise DomainValidationError("Promotions may only deploy to PAPER portfolio accounts.")
        if starting_paper_capital > account.cash_balance:
            raise DomainValidationError(
                f"starting_paper_capital ({starting_paper_capital}) exceeds PAPER account "
                f"cash balance ({account.cash_balance})."
            )

        universe = list(sv.instrument_universe_json or [])
        if not universe:
            raise DomainValidationError("StrategyVersion must define at least one instrument.")
        primary_inst_id = uuid.UUID(str(universe[0]["instrument_id"]))
        instrument = self._instruments.get_instrument(session, primary_inst_id)
        if not instrument.is_active:
            raise DomainValidationError(
                f"Instrument {instrument.exchange}:{instrument.symbol} is inactive."
            )
        if account.base_currency.upper() != instrument.currency.upper():
            raise DomainValidationError(
                f"Paper account currency {account.base_currency} != "
                f"instrument currency {instrument.currency}."
            )

        # Enforce RiskPolicy, kill-switch & calendar trust rules directly
        policy = self._risk_policies.get_active_policy(session)
        if getattr(policy, "kill_switch_enabled", False):
            raise ConflictError("Approval blocked: emergency risk policy kill switch is enabled.")
        if policy.enforce_market_hours or req_cal_policy:
            cal_row_check = session.get(TradingCalendarModel, instrument.calendar_code)
            if cal_row_check is None:
                raise ConflictError(
                    f"Cannot approve for paper trading while market-hours/calendar verification "
                    f"is required: calendar '{instrument.calendar_code}' is missing."
                )
            cal_ok, cal_msg = self._calendars.check_verified_evidence(
                session, cal_row_check, as_of_utc=now_utc
            )
            if not cal_ok:
                raise ConflictError(
                    "Cannot approve for paper trading while market-hours/calendar verification "
                    f"fails: {cal_msg}"
                )

        # Check duplicate active deployment before creating snapshot
        existing_live_snap = session.execute(
            select(PaperDeploymentSnapshotModel).where(
                PaperDeploymentSnapshotModel.strategy_version_id == sv.id,
                PaperDeploymentSnapshotModel.deployment_status.in_(
                    ["APPROVED_READY", "ACTIVE", "PAUSED"]
                ),
            )
        ).scalar_one_or_none()
        if existing_live_snap is not None:
            raise ConflictError(
                f"StrategyVersion '{sv.id}' already has active/ready snapshot "
                f"'{existing_live_snap.id}'."
            )
        conflicting_same_strategy = session.execute(
            select(PaperDeploymentSnapshotModel)
            .join(
                StrategyVersionModel,
                PaperDeploymentSnapshotModel.strategy_version_id == StrategyVersionModel.id,
            )
            .where(
                PaperDeploymentSnapshotModel.account_id == account.id,
                PaperDeploymentSnapshotModel.instrument_id == instrument.id,
                StrategyVersionModel.strategy_id == sv.strategy_id,
                PaperDeploymentSnapshotModel.deployment_status.in_(
                    ["APPROVED_READY", "ACTIVE", "PAUSED"]
                ),
            )
        ).scalar_one_or_none()
        if conflicting_same_strategy is not None:
            raise ConflictError(
                f"Active/ready deployment '{conflicting_same_strategy.id}' already exists for "
                f"{sv.strategy_id} on account '{account.id}' / instrument '{instrument.id}'."
            )

        committed_capital = _committed_paper_capital(session, account.id)
        available_for_deployment = round_money(
            account.cash_balance - account.reserved_cash - committed_capital
        )
        if starting_paper_capital > available_for_deployment:
            raise DomainValidationError(
                f"starting_paper_capital ({starting_paper_capital}) exceeds unallocated PAPER "
                f"account cash ({available_for_deployment}; balance={account.cash_balance}, "
                f"reserved={account.reserved_cash}, committed={committed_capital})."
            )

        clean_gap = gap_policy.strip().upper()
        if clean_gap not in GAP_POLICIES:
            raise DomainValidationError(f"Invalid gap_policy '{gap_policy}'.")

        eff_slip = slippage_bps if slippage_bps is not None else sv.slippage_bps
        eff_part = (
            max_participation_rate
            if max_participation_rate is not None
            else Decimal(
                str((sv.execution_assumptions_json or {}).get("max_participation_rate", "0.10"))
            )
        )
        if eff_slip < ZERO:
            raise DomainValidationError("slippage_bps cannot be negative.")
        if eff_part <= ZERO or eff_part > Decimal("1"):
            raise DomainValidationError("max_participation_rate must be in (0, 1].")
        resolved_fee = self._fees.resolve_for_instrument(
            session,
            schedule_code=fee_schedule_code or sv.fee_schedule_code,
            region=self._instruments.to_spec(instrument).instrument_id.region,
            exchange=instrument.exchange,
            segment=self._instruments.to_spec(instrument).segment,
            currency=instrument.currency,
            as_of_date=now_utc.date(),
        )
        approved_risk_cfg = {
            **dict(sv.risk_config_json or {}),
            "policy_name": policy.name,
            "policy_max_order_notional": format_decimal(policy.max_order_notional),
            "policy_max_position_pct": format_decimal(policy.max_position_pct),
            "policy_max_daily_loss": format_decimal(policy.max_daily_loss),
            "policy_max_open_orders": policy.max_open_orders,
            "enforce_market_hours": policy.enforce_market_hours,
            "allow_short_selling": False,
            "leverage": "1.0",
        }
        session_cfg = {
            "strategy_id": sv.strategy_id,
            "timeframe": sv.timeframe,
            "slippage_bps": format_decimal(eff_slip),
            "max_participation_rate": format_decimal(eff_part),
            "fee_schedule_code": resolved_fee.schedule_id,
            "gap_policy": clean_gap,
            "simulated_only": True,
        }
        next_snap_ver = (
            session.execute(
                select(
                    func.coalesce(func.max(PaperDeploymentSnapshotModel.snapshot_version), 0)
                ).where(PaperDeploymentSnapshotModel.strategy_version_id == sv.id)
            ).scalar_one()
            + 1
        )
        cal_row = session.get(TradingCalendarModel, instrument.calendar_code)
        cal_ver_status = cal_row.verification_status if cal_row else "MISSING"
        snap_payload = {
            "strategy_version_id": str(sv.id),
            "snapshot_version": next_snap_ver,
            "account_id": str(account.id),
            "instrument_id": str(instrument.id),
            "parameters": dict(sv.parameters_json or {}),
            "risk_config": approved_risk_cfg,
            "starting_paper_capital": format_decimal(round_money(starting_paper_capital)),
            "fee_schedule_code": resolved_fee.schedule_id,
            "dataset_checksum_sha256": dataset.checksum_sha256,
            "session_config": session_cfg,
        }
        snap_checksum = _canonical_sha256(snap_payload)

        snap = PaperDeploymentSnapshotModel(
            snapshot_version=next_snap_ver,
            strategy_version_id=sv.id,
            promotion_id=promo.id,
            paper_session_id=None,
            account_id=account.id,
            instrument_id=instrument.id,
            instrument_universe_json=universe,
            parameters_json=dict(sv.parameters_json or {}),
            risk_config_json=approved_risk_cfg,
            starting_paper_capital=round_money(starting_paper_capital),
            calendar_code=instrument.calendar_code,
            calendar_verification_status=cal_ver_status,
            fee_schedule_code=resolved_fee.schedule_id,
            execution_assumptions_json={
                "slippage_bps": format_decimal(eff_slip),
                "max_participation_rate": format_decimal(eff_part),
                "gap_policy": clean_gap,
            },
            dataset_id=dataset.id,
            dataset_version=dataset.version,
            dataset_checksum_sha256=dataset.checksum_sha256,
            session_config_json=session_cfg,
            snapshot_checksum_sha256=snap_checksum,
            deployment_status="APPROVED_READY",
            approved_by=clean_reviewer,
            approved_at=now_utc,
            idempotency_key=idempotency_key,
            idempotency_request_hash=req_hash if idempotency_key else None,
            created_at=now_utc,
            updated_at=now_utc,
        )
        try:
            session.add(snap)
            session.flush()
        except IntegrityError as exc:
            raise ConflictError(
                "Duplicate active deployment snapshot for strategy version."
            ) from exc

        promo.reviewer_id = clean_reviewer
        promo.reviewer_role = clean_role
        promo.approval_timestamp = now_utc
        promo.approval_decision = "APPROVED"
        promo.approval_notes = approval_notes.strip() or "Approved after manual governance review."
        promo.rejection_reason = None
        promo.approved_risk_config_json = approved_risk_cfg
        promo.validation_evidence_json = {
            **dict(promo.validation_evidence_json or {}),
            "validation_run_id": str(latest_val.id),
            "reference_validation_version": latest_val.reference_validation_version,
            "test_suite_id": latest_val.test_suite_id,
            "tolerance_profile_id": (latest_val.tolerance_profile_json or {}).get("profile_id"),
            "total_check_count": latest_val.total_check_count,
            "validation_timestamp": latest_val.validation_timestamp.isoformat(),
        }

        self._record_transition(
            session,
            promo=promo,
            version=sv,
            to_state="APPROVED_FOR_PAPER",
            action="HUMAN_APPROVED",
            actor=clean_reviewer,
            request_id=request_id,
            reason=promo.approval_notes,
            evidence={
                "reviewer_role": clean_role,
                "snapshot_id": str(snap.id),
                "snapshot_checksum_sha256": snap_checksum,
                "account_id": str(account.id),
            },
        )
        return promo, snap

    def activate_paper_deployment(
        self,
        session: Session,
        snapshot_id: uuid.UUID,
        *,
        actor: str | None = None,
        reviewer_role: str | None = None,
        provided_token: str | None = None,
        session_name: str | None = None,
        request_id: str = "governance-activate",
    ) -> tuple[PaperDeploymentSnapshotModel, PaperTradingSessionModel]:
        """Bind an approved deployment snapshot to a new RUNNING paper session atomically."""
        self._assert_no_live_trading()
        auth_actor, auth_role = self.validate_reviewer_authorization(
            required_action="DEPLOYMENT_ACTIVATE",
            claimed_reviewer_id=actor,
            claimed_reviewer_role=reviewer_role,
            provided_token=provided_token,
        )
        self._acquire_governance_lock(session)
        snap = session.get(PaperDeploymentSnapshotModel, snapshot_id)
        if snap is None:
            raise ResourceNotFoundError(f"Deployment snapshot '{snapshot_id}' not found.")
        promo = self._lock_promotion(session, snap.promotion_id)
        sv = session.get(StrategyVersionModel, snap.strategy_version_id)
        if sv is None:
            raise ResourceNotFoundError(f"Strategy version '{snap.strategy_version_id}' not found.")

        if snap.deployment_status == "ACTIVE" and snap.paper_session_id is not None:
            existing_ps = session.get(PaperTradingSessionModel, snap.paper_session_id)
            if existing_ps is not None:
                return snap, existing_ps

        if (
            promo.current_state != "APPROVED_FOR_PAPER"
            or promo.approval_decision != "APPROVED"
            or snap.deployment_status != "APPROVED_READY"
        ):
            raise ConflictError(
                f"Cannot activate snapshot in promotion state '{promo.current_state}' / "
                f"decision '{promo.approval_decision}' / "
                f"deployment_status '{snap.deployment_status}'."
            )

        self._verify_snapshot_integrity(sv, snap)

        act_policy = self._risk_policies.get_active_policy(session)
        if getattr(act_policy, "kill_switch_enabled", False):
            raise ConflictError(
                "Deployment activation blocked: emergency risk policy kill switch is enabled."
            )

        # Verify dataset integrity, independent validation, & calendar trust again at activation
        dataset = session.get(HistoricalDatasetModel, snap.dataset_id)
        if dataset is None or dataset.checksum_sha256 != snap.dataset_checksum_sha256:
            raise ConflictError(
                "Deployment activation blocked: dataset missing or checksum drifted."
            )
        act_backtest = session.get(BacktestRunModel, sv.backtest_run_id)
        if act_backtest is None:
            raise ConflictError("Deployment activation blocked: linked backtest missing.")
        act_val = session.execute(
            select(ValidationRunModel)
            .where(ValidationRunModel.strategy_version_id == sv.id)
            .order_by(ValidationRunModel.validation_timestamp.desc())
            .limit(1)
        ).scalar_one_or_none()
        act_max_age = min(
            max(
                1,
                int(
                    str((promo.eligibility_policy_json or {}).get("max_validation_age_hours", 168))
                ),
            ),
            720,
        )
        act_req_portfolio = bool(
            (promo.eligibility_policy_json or {}).get("require_portfolio_research", False)
        )
        act_req_cal = bool(
            (promo.eligibility_policy_json or {}).get("require_verified_calendar", True)
        )
        act_val_failures = verify_persisted_validation_evidence(
            act_val,
            version=sv,
            backtest=act_backtest,
            dataset=dataset,
            now_utc=datetime.now(UTC),
            max_age_hours=act_max_age,
            require_portfolio_research=act_req_portfolio,
        )
        if act_val_failures:
            raise ConflictError(
                "Deployment activation blocked by invalid/stale validation: "
                + "; ".join(act_val_failures)
            )
        policy = self._risk_policies.get_active_policy(session)
        if policy.enforce_market_hours or act_req_cal:
            cal_row_act = session.get(TradingCalendarModel, snap.calendar_code)
            if cal_row_act is None:
                raise ConflictError(
                    f"Deployment activation blocked: calendar '{snap.calendar_code}' missing."
                )
            cal_ok, cal_msg = self._calendars.check_verified_evidence(
                session, cal_row_act, as_of_utc=datetime.now(UTC)
            )
            if not cal_ok:
                raise ConflictError(
                    f"Deployment activation blocked by calendar trust policy: {cal_msg}"
                )

        # Verify account unallocated balance is sufficient at activation too
        act_account = session.get(PortfolioAccountModel, snap.account_id)
        if act_account is not None:
            other_committed = _committed_paper_capital(
                session, act_account.id, exclude_snapshot_id=snap.id
            )
            avail_act = round_money(
                act_account.cash_balance - act_account.reserved_cash - other_committed
            )
            if snap.starting_paper_capital > avail_act:
                raise ConflictError(
                    f"Activation blocked: starting_paper_capital ({snap.starting_paper_capital}) "
                    f"exceeds available cash ({avail_act})."
                )

        # Verify account balance is sufficient / non-negative and prevent duplicate active sessions
        existing_ps = session.execute(
            select(PaperTradingSessionModel).where(
                PaperTradingSessionModel.strategy_version_id == sv.id,
                PaperTradingSessionModel.status.in_(["CREATED", "RUNNING", "PAUSED"]),
            )
        ).scalar_one_or_none()
        if existing_ps is not None:
            raise ConflictError(
                f"Duplicate active paper session '{existing_ps.id}' exists for "
                f"strategy version '{sv.id}'."
            )

        exec_cfg = dict(snap.execution_assumptions_json or {})
        ps_name = session_name or f"{sv.strategy_id}-{sv.version_tag}-paper"
        try:
            paper_sess = self._paper_engine.create_session(
                session,
                name=ps_name[:128],
                account_id=snap.account_id,
                instrument_id=snap.instrument_id,
                strategy_id=sv.strategy_id,
                strategy_version_id=sv.id,
                strategy_params=dict(snap.parameters_json or {}),
                timeframe=sv.timeframe,
                slippage_bps=Decimal(str(exec_cfg.get("slippage_bps", "5"))),
                max_participation_rate=Decimal(str(exec_cfg.get("max_participation_rate", "0.10"))),
                fee_schedule_code=snap.fee_schedule_code,
                gap_policy=str(exec_cfg.get("gap_policy", "REJECT_INCOMPLETE")),
                request_id=request_id,
            )
            started_sess = self._paper_engine.start_session(
                session,
                paper_sess.id,
                request_id=request_id,
                allow_governed_caller=True,
            )
        except IntegrityError as exc:
            raise ConflictError(
                "Duplicate active paper session prevented by database lock."
            ) from exc

        now_utc = datetime.now(UTC)
        snap.paper_session_id = started_sess.id
        snap.deployment_status = "ACTIVE"
        snap.updated_at = now_utc

        self._record_transition(
            session,
            promo=promo,
            version=sv,
            to_state="PAPER_ACTIVE",
            action="PAPER_ACTIVATED",
            actor=auth_actor,
            request_id=request_id,
            reason=(
                f"Activated simulated paper session '{started_sess.id}' "
                f"from immutable snapshot v{snap.snapshot_version}."
            ),
            evidence={
                "paper_session_id": str(started_sess.id),
                "snapshot_id": str(snap.id),
                "reviewer_role": auth_role,
            },
        )
        return snap, started_sess

    def pause_paper_deployment(
        self,
        session: Session,
        snapshot_id: uuid.UUID,
        *,
        actor: str | None = None,
        reviewer_role: str | None = None,
        provided_token: str | None = None,
        reason: str = "Paused by operator",
        request_id: str = "governance-pause",
    ) -> PaperDeploymentSnapshotModel:
        """Pause an active governed paper deployment and its bound PaperTradingSession."""
        auth_actor, auth_role = self.validate_reviewer_authorization(
            required_action="DEPLOYMENT_PAUSE",
            claimed_reviewer_id=actor,
            claimed_reviewer_role=reviewer_role,
            provided_token=provided_token,
        )
        self._acquire_governance_lock(session)
        snap = session.get(PaperDeploymentSnapshotModel, snapshot_id)
        if snap is None:
            raise ResourceNotFoundError(f"Deployment snapshot '{snapshot_id}' not found.")
        promo = self._lock_promotion(session, snap.promotion_id)
        sv = session.get(StrategyVersionModel, snap.strategy_version_id)
        if sv is None:
            raise ResourceNotFoundError(f"Strategy version '{snap.strategy_version_id}' not found.")
        if promo.current_state == "PAPER_PAUSED" and snap.deployment_status == "PAUSED":
            return snap
        if promo.current_state != "PAPER_ACTIVE":
            raise ConflictError(f"Cannot pause deployment in state '{promo.current_state}'.")

        if snap.paper_session_id is not None:
            self._paper_engine.pause_session(
                session,
                snap.paper_session_id,
                reason=reason,
                request_id=request_id,
                allow_governed_caller=True,
            )
        snap.deployment_status = "PAUSED"
        snap.updated_at = datetime.now(UTC)
        self._record_transition(
            session,
            promo=promo,
            version=sv,
            to_state="PAPER_PAUSED",
            action="PAPER_PAUSED",
            actor=auth_actor,
            request_id=request_id,
            reason=reason,
            evidence={
                "paper_session_id": str(snap.paper_session_id) if snap.paper_session_id else None,
                "reviewer_role": auth_role,
            },
        )
        return snap

    def resume_paper_deployment(
        self,
        session: Session,
        snapshot_id: uuid.UUID,
        *,
        actor: str | None = None,
        reviewer_role: str | None = None,
        provided_token: str | None = None,
        reason: str = "Resumed by operator",
        request_id: str = "governance-resume",
    ) -> PaperDeploymentSnapshotModel:
        """Resume a paused governed paper deployment after verifying safety and calendar checks."""
        self._assert_no_live_trading()
        auth_actor, auth_role = self.validate_reviewer_authorization(
            required_action="DEPLOYMENT_RESUME",
            claimed_reviewer_id=actor,
            claimed_reviewer_role=reviewer_role,
            provided_token=provided_token,
        )
        self._acquire_governance_lock(session)
        snap = session.get(PaperDeploymentSnapshotModel, snapshot_id)
        if snap is None:
            raise ResourceNotFoundError(f"Deployment snapshot '{snapshot_id}' not found.")
        promo = self._lock_promotion(session, snap.promotion_id)
        sv = session.get(StrategyVersionModel, snap.strategy_version_id)
        if sv is None:
            raise ResourceNotFoundError(f"Strategy version '{snap.strategy_version_id}' not found.")
        res_policy = self._risk_policies.get_active_policy(session)
        if getattr(res_policy, "kill_switch_enabled", False):
            raise ConflictError(
                "Deployment resume blocked: emergency risk policy kill switch is enabled."
            )
        if promo.current_state == "PAPER_ACTIVE" and snap.deployment_status == "ACTIVE":
            return snap
        if promo.current_state != "PAPER_PAUSED" or promo.approval_decision != "APPROVED":
            raise ConflictError(
                f"Cannot resume deployment in state '{promo.current_state}' "
                f"(approval_decision='{promo.approval_decision}')."
            )

        self._verify_snapshot_integrity(sv, snap)
        res_dataset = session.get(HistoricalDatasetModel, snap.dataset_id)
        if res_dataset is None or res_dataset.checksum_sha256 != snap.dataset_checksum_sha256:
            raise ConflictError("Deployment resume blocked: dataset missing or checksum drifted.")
        res_bt = session.get(BacktestRunModel, sv.backtest_run_id)
        if res_bt is None:
            raise ConflictError("Deployment resume blocked: linked backtest missing.")
        res_val = session.execute(
            select(ValidationRunModel)
            .where(ValidationRunModel.strategy_version_id == sv.id)
            .order_by(ValidationRunModel.validation_timestamp.desc())
            .limit(1)
        ).scalar_one_or_none()
        res_max_age = min(
            max(
                1,
                int(
                    str((promo.eligibility_policy_json or {}).get("max_validation_age_hours", 168))
                ),
            ),
            720,
        )
        res_req_port = bool(
            (promo.eligibility_policy_json or {}).get("require_portfolio_research", False)
        )
        res_req_cal = bool(
            (promo.eligibility_policy_json or {}).get("require_verified_calendar", True)
        )
        res_failures = verify_persisted_validation_evidence(
            res_val,
            version=sv,
            backtest=res_bt,
            dataset=res_dataset,
            now_utc=datetime.now(UTC),
            max_age_hours=res_max_age,
            require_portfolio_research=res_req_port,
        )
        if res_failures:
            raise ConflictError(
                "Deployment resume blocked by invalid/stale validation: " + "; ".join(res_failures)
            )
        if res_policy.enforce_market_hours or res_req_cal:
            cal_row_res = session.get(TradingCalendarModel, snap.calendar_code)
            if cal_row_res is None:
                raise ConflictError(f"Resume blocked: calendar '{snap.calendar_code}' missing.")
            cal_ok, cal_msg = self._calendars.check_verified_evidence(
                session, cal_row_res, as_of_utc=datetime.now(UTC)
            )
            if not cal_ok:
                raise ConflictError(f"Resume blocked by calendar trust check: {cal_msg}")

        if snap.paper_session_id is not None:
            self._paper_engine.resume_session(
                session,
                snap.paper_session_id,
                reason=reason,
                request_id=request_id,
                allow_governed_caller=True,
            )
        snap.deployment_status = "ACTIVE"
        snap.updated_at = datetime.now(UTC)
        self._record_transition(
            session,
            promo=promo,
            version=sv,
            to_state="PAPER_ACTIVE",
            action="PAPER_RESUMED",
            actor=auth_actor,
            request_id=request_id,
            reason=reason,
            evidence={
                "paper_session_id": str(snap.paper_session_id) if snap.paper_session_id else None,
                "reviewer_role": auth_role,
            },
        )
        return snap

    def archive_paper_deployment(
        self,
        session: Session,
        promotion_id: uuid.UUID,
        *,
        actor: str | None = None,
        reviewer_role: str | None = None,
        provided_token: str | None = None,
        reason: str = "Archived by operator",
        request_id: str = "governance-archive",
    ) -> StrategyPromotionModel:
        """Stop active paper sessions/snapshots cleanly and archive the promotion."""
        auth_actor, auth_role = self.validate_reviewer_authorization(
            required_action="DEPLOYMENT_ARCHIVE",
            claimed_reviewer_id=actor,
            claimed_reviewer_role=reviewer_role,
            provided_token=provided_token,
        )
        self._acquire_governance_lock(session)
        promo = self._lock_promotion(session, promotion_id)
        sv = session.get(StrategyVersionModel, promo.strategy_version_id)
        if sv is None:
            raise ResourceNotFoundError(
                f"Strategy version '{promo.strategy_version_id}' not found."
            )
        if promo.current_state == "PAPER_ARCHIVED":
            return promo

        snaps = list(
            session.execute(
                select(PaperDeploymentSnapshotModel).where(
                    PaperDeploymentSnapshotModel.promotion_id == promo.id
                )
            )
            .scalars()
            .all()
        )
        now_utc = datetime.now(UTC)
        for snap in snaps:
            if snap.paper_session_id is not None:
                ps = session.get(PaperTradingSessionModel, snap.paper_session_id)
                if ps is not None and ps.status != PaperSessionStatus.STOPPED.value:
                    self._paper_engine.stop_session(
                        session,
                        ps.id,
                        reason=reason,
                        request_id=request_id,
                        allow_governed_caller=True,
                    )
            snap.deployment_status = "ARCHIVED"
            snap.updated_at = now_utc

        self._record_transition(
            session,
            promo=promo,
            version=sv,
            to_state="PAPER_ARCHIVED",
            action="ARCHIVED",
            actor=auth_actor,
            request_id=request_id,
            reason=reason,
            evidence={"reviewer_role": auth_role},
        )
        return promo

    def get_deployment_monitoring(
        self,
        session: Session,
        snapshot_id: uuid.UUID,
    ) -> dict[str, object]:
        """Return strictly separated Backtest, OOS, and live Paper performance monitoring view."""
        snap = session.get(PaperDeploymentSnapshotModel, snapshot_id)
        if snap is None:
            raise ResourceNotFoundError(f"Deployment snapshot '{snapshot_id}' not found.")
        sv = session.get(StrategyVersionModel, snap.strategy_version_id)
        promo = session.get(StrategyPromotionModel, snap.promotion_id)
        account = session.get(PortfolioAccountModel, snap.account_id)
        backtest = session.get(BacktestRunModel, sv.backtest_run_id) if sv else None
        dataset = session.get(HistoricalDatasetModel, snap.dataset_id)
        if sv is None or promo is None or account is None or backtest is None:
            raise ResourceNotFoundError("Deployment references incomplete governance entities.")

        paper_sess = (
            session.get(PaperTradingSessionModel, snap.paper_session_id)
            if snap.paper_session_id
            else None
        )
        position = session.execute(
            select(PositionModel).where(
                PositionModel.account_id == snap.account_id,
                PositionModel.instrument_id == snap.instrument_id,
            )
        ).scalar_one_or_none()
        latest_bar = self._ingestion.get_latest_execution_bar(
            session, snap.instrument_id, timeframe=sv.timeframe
        )
        mark_px = latest_bar.close if latest_bar is not None else ZERO
        pos_qty = position.quantity if position is not None else ZERO
        avg_entry = position.avg_entry_price if position is not None else ZERO
        realized_pnl = position.realized_pnl if position is not None else ZERO
        market_val = round_money(pos_qty * mark_px) if pos_qty > ZERO and mark_px > ZERO else ZERO
        unrealized_pnl = (
            round_money(pos_qty * (mark_px - avg_entry))
            if pos_qty > ZERO and mark_px > ZERO
            else ZERO
        )
        current_equity = round_money(account.cash_balance + market_val)
        drawdown_pct = ZERO
        if snap.starting_paper_capital > ZERO and current_equity < snap.starting_paper_capital:
            drawdown_pct = round_money(
                ((snap.starting_paper_capital - current_equity) / snap.starting_paper_capital)
                * Decimal("100")
            )
        gross_exposure_pct = (
            round_money((market_val / current_equity) * Decimal("100"))
            if current_equity > ZERO
            else ZERO
        )

        orders = list(
            session.execute(
                select(OrderModel)
                .where(
                    OrderModel.account_id == snap.account_id,
                    OrderModel.instrument_id == snap.instrument_id,
                )
                .order_by(OrderModel.created_at.desc())
            )
            .scalars()
            .all()
        )
        order_ids = [o.id for o in orders]
        fills_count = 0
        risk_breaches: list[dict[str, object]] = []
        if order_ids:
            fills_count = int(
                session.execute(
                    select(func.count(OrderFillModel.id)).where(
                        OrderFillModel.order_id.in_(order_ids)
                    )
                ).scalar_one()
            )
            rejected_evals = list(
                session.execute(
                    select(RiskEvaluationModel)
                    .where(
                        RiskEvaluationModel.order_id.in_(order_ids),
                        RiskEvaluationModel.approved.is_(False),
                    )
                    .order_by(RiskEvaluationModel.evaluated_at.desc())
                    .limit(10)
                )
                .scalars()
                .all()
            )
            risk_breaches = [
                {
                    "order_id": str(ev.order_id),
                    "reason": ev.reason,
                    "evaluated_at": ev.evaluated_at.isoformat(),
                }
                for ev in rejected_evals
            ]

        latest_recon = session.execute(
            select(ExecutionReconciliationRunModel)
            .where(ExecutionReconciliationRunModel.account_id == snap.account_id)
            .order_by(ExecutionReconciliationRunModel.occurred_at.desc())
            .limit(1)
        ).scalar_one_or_none()

        wf_exp = (
            session.get(ResearchExperimentModel, sv.walk_forward_experiment_id)
            if sv.walk_forward_experiment_id
            else None
        )
        wf_sum = dict(wf_exp.summary_json or {}) if wf_exp is not None else {}

        return {
            "snapshot_id": str(snap.id),
            "snapshot_version": snap.snapshot_version,
            "strategy_version_id": str(sv.id),
            "promotion_id": str(promo.id),
            "strategy_id": sv.strategy_id,
            "version_tag": sv.version_tag,
            "lifecycle_state": promo.current_state,
            "deployment_status": snap.deployment_status,
            "paper_session_id": str(snap.paper_session_id) if snap.paper_session_id else None,
            "paper_session_status": paper_sess.status if paper_sess else "NOT_STARTED",
            "simulated_only": True,
            "backtest_performance": {
                "label": "Historical Backtest Research (Simulated — Not Paper Results)",
                "backtest_run_id": str(backtest.id),
                "total_return_pct": (backtest.metrics or {}).get("total_return_pct"),
                "sharpe_ratio": (backtest.metrics or {}).get("sharpe_ratio"),
                "max_drawdown_pct": (backtest.metrics or {}).get("max_drawdown_pct"),
            },
            "out_of_sample_performance": {
                "label": "Walk-Forward Out-of-Sample Research (Simulated — Not Paper Results)",
                "walk_forward_experiment_id": str(sv.walk_forward_experiment_id)
                if sv.walk_forward_experiment_id
                else None,
                "oos_compounded_return_pct": wf_sum.get("oos_compounded_return_pct", "Unavailable"),
                "mean_oos_sharpe": wf_sum.get("mean_oos_sharpe", "Unavailable"),
                "windows_count": wf_sum.get("windows_count", 0),
            },
            "paper_performance": {
                "label": (
                    "Simulated Paper Execution Monitoring "
                    "(Live-Data Paper — Never Mixed With Backtest)"
                ),
                "account_id": str(account.id),
                "base_currency": account.base_currency,
                "starting_paper_capital": format_decimal(snap.starting_paper_capital),
                "current_paper_equity": format_decimal(current_equity),
                "cash_balance": format_decimal(account.cash_balance),
                "reserved_cash": format_decimal(account.reserved_cash),
                "available_cash": format_decimal(
                    round_money(account.cash_balance - account.reserved_cash)
                ),
                "position_quantity": format_decimal(pos_qty),
                "market_value": format_decimal(market_val),
                "realized_pnl": format_decimal(realized_pnl),
                "unrealized_pnl": format_decimal(unrealized_pnl),
                "drawdown_pct": format_decimal(drawdown_pct),
                "gross_exposure_pct": format_decimal(gross_exposure_pct),
                "orders_count": len(orders),
                "fills_count": fills_count,
                "processed_bars_count": paper_sess.processed_bars_count if paper_sess else 0,
                "last_processed_bar_ts": (
                    paper_sess.last_processed_bar_ts.isoformat()
                    if paper_sess and paper_sess.last_processed_bar_ts
                    else None
                ),
            },
            "operational_health": {
                "reconciliation_status": latest_recon.status if latest_recon else "NOT_RUN",
                "reconciliation_discrepancies": latest_recon.discrepancy_count
                if latest_recon
                else 0,
                "data_quality_status": dataset.status if dataset else "MISSING",
                "calendar_verification_status": snap.calendar_verification_status,
                "risk_breaches_count": len(risk_breaches),
                "recent_risk_breaches": risk_breaches,
            },
        }

    def create_controlled_snapshot_revision(
        self,
        session: Session,
        snapshot_id: uuid.UUID,
        *,
        reviewer_id: str | None = None,
        reviewer_role: str | None = None,
        provided_token: str | None = None,
        starting_paper_capital: Decimal,
        slippage_bps: Decimal | None = None,
        max_participation_rate: Decimal | None = None,
        gap_policy: str | None = None,
        reason: str,
        request_id: str = "governance-snapshot-revision",
    ) -> PaperDeploymentSnapshotModel:
        """Create a controlled new immutable deployment snapshot version safely."""
        self._assert_no_live_trading()
        clean_reviewer, clean_role = self.validate_reviewer_authorization(
            required_action="DEPLOYMENT_REVISE",
            claimed_reviewer_id=reviewer_id,
            claimed_reviewer_role=reviewer_role,
            provided_token=provided_token,
        )
        self._acquire_governance_lock(session)
        old_snap = session.get(PaperDeploymentSnapshotModel, snapshot_id)
        if old_snap is None:
            raise ResourceNotFoundError(f"Deployment snapshot '{snapshot_id}' not found.")
        promo = self._lock_promotion(session, old_snap.promotion_id)
        sv = session.get(StrategyVersionModel, old_snap.strategy_version_id)
        if sv is None:
            raise ResourceNotFoundError(
                f"Strategy version '{old_snap.strategy_version_id}' not found."
            )
        if promo.current_state not in {"APPROVED_FOR_PAPER", "PAPER_PAUSED"}:
            raise ConflictError(
                f"Controlled snapshot revision requires APPROVED_FOR_PAPER or PAPER_PAUSED "
                f"(current: '{promo.current_state}'; pause active sessions first)."
            )
        if promo.approval_decision != "APPROVED":
            raise ConflictError("Cannot revise snapshot for non-approved/revoked promotion.")
        self._verify_snapshot_integrity(sv, old_snap)
        if sv.created_by.strip().lower() == clean_reviewer.lower():
            raise AuthorizationError(
                "Self-approval forbidden: submitter cannot revise their own deployment capital."
            )
        if starting_paper_capital <= ZERO:
            raise DomainValidationError("starting_paper_capital must be positive.")

        rev_account = session.get(PortfolioAccountModel, old_snap.account_id)
        if rev_account is not None:
            other_committed = _committed_paper_capital(
                session, rev_account.id, exclude_snapshot_id=old_snap.id
            )
            avail_rev = round_money(
                rev_account.cash_balance - rev_account.reserved_cash - other_committed
            )
            if starting_paper_capital > avail_rev:
                raise DomainValidationError(
                    f"starting_paper_capital ({starting_paper_capital}) exceeds unallocated PAPER "
                    f"account cash ({avail_rev})."
                )

        now_utc = datetime.now(UTC)
        if old_snap.paper_session_id is not None:
            ps = session.get(PaperTradingSessionModel, old_snap.paper_session_id)
            if ps is not None and ps.status != PaperSessionStatus.STOPPED.value:
                self._paper_engine.stop_session(
                    session,
                    ps.id,
                    reason=f"Superseded by snapshot revision: {reason}",
                    request_id=request_id,
                    allow_governed_caller=True,
                )
        old_snap.deployment_status = "ARCHIVED"
        old_snap.updated_at = now_utc
        session.flush()

        old_exec = dict(old_snap.execution_assumptions_json or {})
        eff_slip = (
            slippage_bps
            if slippage_bps is not None
            else Decimal(str(old_exec.get("slippage_bps", "5")))
        )
        eff_part = (
            max_participation_rate
            if max_participation_rate is not None
            else Decimal(str(old_exec.get("max_participation_rate", "0.10")))
        )
        clean_gap = (
            (gap_policy or str(old_exec.get("gap_policy", "REJECT_INCOMPLETE"))).strip().upper()
        )
        if clean_gap not in GAP_POLICIES:
            raise DomainValidationError(f"Invalid gap_policy '{clean_gap}'.")

        next_ver = old_snap.snapshot_version + 1
        session_cfg = {
            **dict(old_snap.session_config_json or {}),
            "slippage_bps": format_decimal(eff_slip),
            "max_participation_rate": format_decimal(eff_part),
            "gap_policy": clean_gap,
        }
        snap_payload = {
            "strategy_version_id": str(sv.id),
            "snapshot_version": next_ver,
            "account_id": str(old_snap.account_id),
            "instrument_id": str(old_snap.instrument_id),
            "parameters": dict(old_snap.parameters_json or {}),
            "risk_config": dict(old_snap.risk_config_json or {}),
            "starting_paper_capital": format_decimal(round_money(starting_paper_capital)),
            "fee_schedule_code": old_snap.fee_schedule_code,
            "dataset_checksum_sha256": old_snap.dataset_checksum_sha256,
            "session_config": session_cfg,
        }
        new_snap = PaperDeploymentSnapshotModel(
            snapshot_version=next_ver,
            strategy_version_id=sv.id,
            promotion_id=promo.id,
            paper_session_id=None,
            account_id=old_snap.account_id,
            instrument_id=old_snap.instrument_id,
            instrument_universe_json=list(old_snap.instrument_universe_json or []),
            parameters_json=dict(old_snap.parameters_json or {}),
            risk_config_json=dict(old_snap.risk_config_json or {}),
            starting_paper_capital=round_money(starting_paper_capital),
            calendar_code=old_snap.calendar_code,
            calendar_verification_status=old_snap.calendar_verification_status,
            fee_schedule_code=old_snap.fee_schedule_code,
            execution_assumptions_json={
                "slippage_bps": format_decimal(eff_slip),
                "max_participation_rate": format_decimal(eff_part),
                "gap_policy": clean_gap,
            },
            dataset_id=old_snap.dataset_id,
            dataset_version=old_snap.dataset_version,
            dataset_checksum_sha256=old_snap.dataset_checksum_sha256,
            session_config_json=session_cfg,
            snapshot_checksum_sha256=_canonical_sha256(snap_payload),
            deployment_status="APPROVED_READY",
            approved_by=clean_reviewer,
            approved_at=now_utc,
            created_at=now_utc,
            updated_at=now_utc,
        )
        session.add(new_snap)
        session.flush()

        # Controlled reset to APPROVED_FOR_PAPER if previously PAPER_PAUSED -> new snapshot ready
        if promo.current_state == "PAPER_PAUSED":
            from_state = promo.current_state
            promo.current_state = "APPROVED_FOR_PAPER"
            promo.updated_at = now_utc
            sv.lifecycle_status = "APPROVED_FOR_PAPER"
            session.add(
                PromotionAuditEventModel(
                    promotion_id=promo.id,
                    strategy_version_id=sv.id,
                    from_state=from_state,
                    to_state="APPROVED_FOR_PAPER",
                    action="SNAPSHOT_REVISED",
                    actor=clean_reviewer,
                    request_id=request_id,
                    reason=reason.strip()[:500],
                    evidence_json={
                        "old_snapshot_id": str(old_snap.id),
                        "new_snapshot_id": str(new_snap.id),
                        "snapshot_version": next_ver,
                        "reviewer_role": clean_role,
                    },
                    occurred_at=now_utc,
                )
            )
            self._audit.record(
                session,
                request_id=request_id,
                event_type="PROMOTION_SNAPSHOT_REVISED",
                entity_type="strategy_promotion",
                entity_id=str(promo.id),
                actor=clean_reviewer,
                payload={
                    "strategy_version_id": str(sv.id),
                    "from_state": from_state,
                    "to_state": "APPROVED_FOR_PAPER",
                    "old_snapshot_id": str(old_snap.id),
                    "new_snapshot_id": str(new_snap.id),
                },
                occurred_at=now_utc,
            )
        else:
            session.add(
                PromotionAuditEventModel(
                    promotion_id=promo.id,
                    strategy_version_id=sv.id,
                    from_state=promo.current_state,
                    to_state=promo.current_state,
                    action="SNAPSHOT_REVISED",
                    actor=clean_reviewer,
                    request_id=request_id,
                    reason=reason.strip()[:500],
                    evidence_json={
                        "old_snapshot_id": str(old_snap.id),
                        "new_snapshot_id": str(new_snap.id),
                        "snapshot_version": next_ver,
                        "reviewer_role": clean_role,
                    },
                    occurred_at=now_utc,
                )
            )
            self._audit.record(
                session,
                request_id=request_id,
                event_type="PROMOTION_SNAPSHOT_REVISED",
                entity_type="strategy_promotion",
                entity_id=str(promo.id),
                actor=clean_reviewer,
                payload={
                    "strategy_version_id": str(sv.id),
                    "from_state": promo.current_state,
                    "to_state": promo.current_state,
                    "old_snapshot_id": str(old_snap.id),
                    "new_snapshot_id": str(new_snap.id),
                },
                occurred_at=now_utc,
            )
        session.flush()
        return new_snap

    def list_versions(self, session: Session) -> list[StrategyVersionModel]:
        return list(
            session.execute(
                select(StrategyVersionModel).order_by(StrategyVersionModel.created_at.desc())
            )
            .scalars()
            .all()
        )

    def list_promotions(self, session: Session) -> list[StrategyPromotionModel]:
        return list(
            session.execute(
                select(StrategyPromotionModel).order_by(StrategyPromotionModel.updated_at.desc())
            )
            .scalars()
            .all()
        )

    def list_snapshots(self, session: Session) -> list[PaperDeploymentSnapshotModel]:
        return list(
            session.execute(
                select(PaperDeploymentSnapshotModel).order_by(
                    PaperDeploymentSnapshotModel.created_at.desc()
                )
            )
            .scalars()
            .all()
        )

    def run_independent_validation(
        self,
        session: Session,
        strategy_version_id: uuid.UUID,
        *,
        actor: str | None = None,
        provided_token: str | None = None,
        portfolio_experiment_id: uuid.UUID | None = None,
        idempotency_key: str | None = None,
        request_id: str = "governance-validate",
    ) -> ValidationRunModel:
        """Execute machine-generated independent checks using authenticated trigger identity."""
        auth_trigger, _ = self.validate_reviewer_authorization(
            required_action="VALIDATION_RUN",
            claimed_reviewer_id=actor,
            provided_token=provided_token,
        )
        sv = session.get(StrategyVersionModel, strategy_version_id)
        if sv is not None:
            self._verify_strategy_version_hash(sv)
        eff_port_id = portfolio_experiment_id
        if sv is not None:
            raw_pid = (sv.risk_config_json or {}).get("portfolio_experiment_id")
            linked_pid = uuid.UUID(str(raw_pid)) if raw_pid else None
            if eff_port_id is not None and eff_port_id != linked_pid:
                raise DomainValidationError(
                    "Requested portfolio_experiment_id does not match the StrategyVersion's "
                    "immutable linked portfolio_experiment_id."
                )
            if eff_port_id is None:
                eff_port_id = linked_pid
        return self._verifier.run_validation(
            session,
            strategy_version_id,
            authenticated_trigger=auth_trigger,
            untrusted_client_actor_claim=actor,
            portfolio_experiment_id=eff_port_id,
            idempotency_key=idempotency_key,
            request_id=request_id,
        )

    def invalidate_validation(
        self,
        session: Session,
        validation_run_id: uuid.UUID,
        *,
        reason: str,
        actor: str | None = None,
        reviewer_role: str | None = None,
        provided_token: str | None = None,
        request_id: str = "governance-invalidate-validation",
    ) -> ValidationRunModel:
        auth_actor, _ = self.validate_reviewer_authorization(
            required_action="VALIDATION_INVALIDATE",
            claimed_reviewer_id=actor,
            claimed_reviewer_role=reviewer_role,
            provided_token=provided_token,
        )
        return self._verifier.invalidate_validation_run(
            session,
            validation_run_id,
            reason=reason,
            actor=auth_actor,
            request_id=request_id,
        )

    def list_validations(
        self, session: Session, *, strategy_version_id: uuid.UUID | None = None
    ) -> list[ValidationRunModel]:
        stmt = select(ValidationRunModel).order_by(ValidationRunModel.validation_timestamp.desc())
        if strategy_version_id is not None:
            stmt = stmt.where(ValidationRunModel.strategy_version_id == strategy_version_id)
        return list(session.execute(stmt).scalars().all())

    def list_audit_events(
        self, session: Session, *, promotion_id: uuid.UUID | None = None
    ) -> list[PromotionAuditEventModel]:
        stmt = select(PromotionAuditEventModel).order_by(
            PromotionAuditEventModel.occurred_at.desc()
        )
        if promotion_id is not None:
            stmt = stmt.where(PromotionAuditEventModel.promotion_id == promotion_id)
        return list(session.execute(stmt).scalars().all())
