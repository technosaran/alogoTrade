"""Phase 3 deterministic, event-driven paper trading session engine."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_DOWN, Decimal
import hashlib
import json
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.config import Settings
from backend.core.domain import (
    TERMINAL_ORDER_STATUSES,
    ExecutionEnvironment,
    MarketBar,
    OrderSide,
    OrderStatus,
    PaperSessionStatus,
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
from backend.execution.paper_adapter import PaperExecutionAdapter
from backend.execution.state_machine import OrderStateMachine
from backend.market_data.calendars import (
    MarketCalendarService,
    is_order_expired_at,
    validate_timezone_name,
)
from backend.market_data.ingestion import (
    SUPPORTED_BAR_TIMEFRAMES,
    MarketDataIngestionService,
    validate_execution_bar,
)
from backend.market_data.instruments import InstrumentService
from backend.monitoring.audit import AuditService
from backend.portfolio.ledger import PortfolioAccountingService
from backend.risk.validator import PreTradeRiskValidator
from backend.storage.models.calendars import CalendarOverrideModel, TradingCalendarModel
from backend.storage.models.governance import (
    PaperDeploymentSnapshotModel,
    StrategyPromotionModel,
    StrategyVersionModel,
)
from backend.storage.models.instruments import InstrumentModel
from backend.storage.models.market_data import OhlcvBarModel
from backend.storage.models.orders_and_audit import OrderModel, RiskPolicyModel
from backend.storage.models.paper_trading import PaperSessionEventModel, PaperTradingSessionModel
from backend.storage.models.portfolio import PortfolioAccountModel, PositionModel
from backend.strategies.base import StrategyContext
from backend.strategies.registry import StrategyRegistry

GAP_POLICIES: frozenset[str] = frozenset({"REJECT_INCOMPLETE", "ALLOW_GAPS_EXPLICIT"})

_TIMEFRAME_EXPECTED_DELTAS: dict[str, timedelta] = {
    "1m": timedelta(minutes=1),
    "5m": timedelta(minutes=5),
    "15m": timedelta(minutes=15),
    "1h": timedelta(hours=1),
    "1d": timedelta(days=1),
}


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class BarProcessingResult:
    """Structured result of processing one persisted market-data bar event."""

    session_id: uuid.UUID
    bar_id: int
    bar_timestamp: datetime
    status: str  # PROCESSED | IDEMPOTENT_REPLAY | GAP_BLOCKED | STALE_DATA | NO_LIQUIDITY
    idempotent_replay: bool
    gap_detected: bool
    orders_evaluated: int
    orders_filled: int
    orders_expired: int
    strategy_orders_submitted: int
    summary: str
    order_outcomes: list[dict[str, object]]
    gap_policy: str = "REJECT_INCOMPLETE"
    execution_decision: str = "EXECUTED"


class PaperTradingEngine:
    """Coordinates persistent paper trading sessions and chronological market-data events."""

    def __init__(
        self,
        *,
        settings: Settings,
        instruments: InstrumentService | None = None,
        ingestion: MarketDataIngestionService | None = None,
        portfolio: PortfolioAccountingService | None = None,
        fees: FeeScheduleService | None = None,
        calendars: MarketCalendarService | None = None,
        audit: AuditService | None = None,
        risk_validator: PreTradeRiskValidator | None = None,
        paper_adapter: PaperExecutionAdapter | None = None,
        oms: OrderManagementService | None = None,
    ) -> None:
        self._settings = settings
        self._instruments = instruments or InstrumentService()
        self._ingestion = ingestion or MarketDataIngestionService(self._instruments)
        self._portfolio = portfolio or PortfolioAccountingService(self._ingestion)
        self._fees = fees or FeeScheduleService()
        self._calendars = calendars or MarketCalendarService()
        self._audit = audit or AuditService()
        self._risk = risk_validator or PreTradeRiskValidator(
            settings=settings,
            calendar_service=self._calendars,
            ingestion_service=self._ingestion,
            audit_service=self._audit,
            portfolio_service=self._portfolio,
        )
        self._adapter = paper_adapter or PaperExecutionAdapter(settings)
        self._oms = oms or OrderManagementService(
            settings=settings,
            instruments=self._instruments,
            ingestion=self._ingestion,
            portfolio=self._portfolio,
            fees=self._fees,
            calendars=self._calendars,
            risk_validator=self._risk,
            paper_adapter=self._adapter,
            audit=self._audit,
        )

    def _assert_paper_runtime_safe(self) -> None:
        if self._settings.LIVE_TRADING_ENABLED:
            raise LiveTradingDisabledError("LIVE_TRADING_ENABLED must remain false.")
        if self._settings.TRADING_MODE != "paper":
            raise DomainValidationError(
                f"TRADING_MODE is '{self._settings.TRADING_MODE}'; "
                "must be 'paper' to manage active paper trading sessions."
            )

    def _assert_active_risk_policy_clear(self, session: Session) -> None:
        policy = session.execute(
            select(RiskPolicyModel)
            .where(RiskPolicyModel.is_active.is_(True))
            .order_by(RiskPolicyModel.updated_at.desc())
            .limit(1)
        ).scalar_one_or_none()
        if policy is None:
            raise ConflictError("No active risk policy configured; paper execution blocked.")
        if getattr(policy, "kill_switch_enabled", False):
            raise ConflictError(
                "Emergency risk policy kill switch is enabled; paper execution halted."
            )

    def _assert_governed_snapshot_integrity(
        self,
        session: Session,
        paper_sess: PaperTradingSessionModel,
        *,
        allow_paused: bool = False,
    ) -> None:
        if paper_sess.strategy_version_id is None:
            return
        sv = session.get(StrategyVersionModel, paper_sess.strategy_version_id)
        if sv is None:
            raise ConflictError("Bound StrategyVersion missing; halting governed paper execution.")
        promo = session.execute(
            select(StrategyPromotionModel).where(
                StrategyPromotionModel.strategy_version_id == sv.id
            )
        ).scalar_one_or_none()
        snap = session.execute(
            select(PaperDeploymentSnapshotModel).where(
                PaperDeploymentSnapshotModel.paper_session_id == paper_sess.id
            )
        ).scalar_one_or_none()
        allowed_promo = ("PAPER_ACTIVE", "PAPER_PAUSED") if allow_paused else ("PAPER_ACTIVE",)
        allowed_snap = ("ACTIVE", "PAUSED") if allow_paused else ("ACTIVE",)
        if (
            promo is None
            or snap is None
            or promo.current_state not in allowed_promo
            or promo.approval_decision != "APPROVED"
            or snap.deployment_status not in allowed_snap
        ):
            raise ConflictError(
                "Governed paper session requires ACTIVE deployment snapshot and "
                "PAPER_ACTIVE approved promotion."
            )
        recomputed_sv = hashlib.sha256(
            json.dumps(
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
                },
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            ).encode("utf-8")
        ).hexdigest()
        if recomputed_sv != sv.config_hash_sha256:
            raise ConflictError("StrategyVersion config fingerprint compromised during execution.")

        recomputed_snap = hashlib.sha256(
            json.dumps(
                {
                    "strategy_version_id": str(snap.strategy_version_id),
                    "snapshot_version": snap.snapshot_version,
                    "account_id": str(snap.account_id),
                    "instrument_id": str(snap.instrument_id),
                    "parameters": dict(snap.parameters_json or {}),
                    "risk_config": dict(snap.risk_config_json or {}),
                    "starting_paper_capital": format_decimal(
                        round_money(snap.starting_paper_capital)
                    ),
                    "fee_schedule_code": snap.fee_schedule_code,
                    "dataset_checksum_sha256": snap.dataset_checksum_sha256,
                    "session_config": dict(snap.session_config_json or {}),
                },
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            ).encode("utf-8")
        ).hexdigest()
        if recomputed_snap != snap.snapshot_checksum_sha256:
            raise ConflictError("PaperDeploymentSnapshot checksum compromised during execution.")

        exec_cfg = dict(snap.execution_assumptions_json or {})
        if (
            paper_sess.account_id != snap.account_id
            or paper_sess.instrument_id != snap.instrument_id
            or paper_sess.strategy_id != sv.strategy_id
            or dict(paper_sess.strategy_params or {}) != dict(snap.parameters_json or {})
            or paper_sess.fee_schedule_code != snap.fee_schedule_code
            or paper_sess.timeframe != sv.timeframe
            or paper_sess.slippage_bps != Decimal(str(exec_cfg.get("slippage_bps", "5")))
            or paper_sess.max_participation_rate
            != Decimal(str(exec_cfg.get("max_participation_rate", "0.10")))
            or paper_sess.gap_policy != str(exec_cfg.get("gap_policy", "REJECT_INCOMPLETE"))
        ):
            raise ConflictError(
                "Paper session configuration diverged from approved deployment snapshot."
            )

    def _lock_session(
        self, session: Session, paper_session_id: uuid.UUID
    ) -> PaperTradingSessionModel:
        stmt = select(PaperTradingSessionModel).where(
            PaperTradingSessionModel.id == paper_session_id
        )
        if session.get_bind().dialect.name == "postgresql":
            stmt = stmt.with_for_update()
        row = session.execute(stmt).scalar_one_or_none()
        if row is None:
            raise ResourceNotFoundError(f"Paper trading session '{paper_session_id}' not found.")
        return row

    def create_session(
        self,
        session: Session,
        *,
        name: str,
        account_id: uuid.UUID,
        instrument_id: uuid.UUID,
        strategy_id: str = "manual-paper",
        strategy_version_id: uuid.UUID | None = None,
        strategy_params: dict[str, object] | None = None,
        timeframe: str = "1d",
        slippage_bps: Decimal | None = None,
        max_participation_rate: Decimal | None = None,
        fee_schedule_code: str | None = None,
        gap_policy: str = "REJECT_INCOMPLETE",
        request_id: str = "system",
    ) -> PaperTradingSessionModel:
        """Create a persistent paper trading session bound to an account and instrument."""
        self._assert_paper_runtime_safe()
        clean_name = name.strip()
        if not clean_name:
            raise DomainValidationError("Session name cannot be empty.")

        clean_gap_policy = gap_policy.strip().upper()
        if clean_gap_policy not in GAP_POLICIES:
            raise DomainValidationError(
                f"Invalid gap_policy '{gap_policy}'; expected one of {sorted(GAP_POLICIES)}."
            )

        account = session.get(PortfolioAccountModel, account_id)
        if account is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")
        if account.environment != ExecutionEnvironment.PAPER.value:
            raise DomainValidationError("Paper sessions may only bind to PAPER portfolio accounts.")

        instrument = self._instruments.get_instrument(session, instrument_id)
        spec = self._instruments.to_spec(instrument)
        if account.base_currency.upper() != instrument.currency.upper():
            raise DomainValidationError(
                f"Account currency {account.base_currency} != instrument {instrument.currency}."
            )

        clean_tf = timeframe.strip()
        if clean_tf not in SUPPORTED_BAR_TIMEFRAMES:
            raise DomainValidationError(
                f"Unsupported timeframe '{timeframe}'; expected one of "
                f"{sorted(SUPPORTED_BAR_TIMEFRAMES)}."
            )

        clean_strategy = strategy_id.strip().lower()
        normalized_params: dict[str, object] = {}
        if clean_strategy != "manual-paper":
            strat = StrategyRegistry.create(clean_strategy, dict(strategy_params or {}))
            strat.validate_compatibility(spec, clean_tf)
            normalized_params = {
                k: format_decimal(v) if isinstance(v, Decimal) else v
                for k, v in strat.params.items()
            }

        resolved_fee = self._fees.resolve_for_instrument(
            session,
            schedule_code=fee_schedule_code,
            region=spec.instrument_id.region,
            exchange=spec.instrument_id.exchange,
            segment=spec.segment,
            currency=spec.instrument_id.currency,
            as_of_date=datetime.now(UTC).date(),
        )

        eff_slip = slippage_bps if slippage_bps is not None else self._settings.PAPER_SLIPPAGE_BPS
        eff_part = (
            max_participation_rate
            if max_participation_rate is not None
            else self._settings.PAPER_MAX_PARTICIPATION_RATE
        )
        if eff_slip < ZERO:
            raise DomainValidationError("slippage_bps cannot be negative.")
        if eff_part <= ZERO or eff_part > Decimal("1"):
            raise DomainValidationError("max_participation_rate must be in (0, 1].")

        if strategy_version_id is None:
            conflicting_snap = session.execute(
                select(PaperDeploymentSnapshotModel.id)
                .where(
                    PaperDeploymentSnapshotModel.account_id == account.id,
                    PaperDeploymentSnapshotModel.instrument_id == instrument.id,
                    PaperDeploymentSnapshotModel.deployment_status.in_(
                        ("APPROVED_READY", "ACTIVE", "PAUSED")
                    ),
                )
                .limit(1)
            ).first()
            if conflicting_snap is not None:
                raise ConflictError(
                    "Account and instrument are currently allocated to an approved or active "
                    "governed deployment; ungoverned sessions on the same pair are forbidden.",
                    code="GOVERNED_ALLOCATION_CONFLICT",
                )

        now_utc = datetime.now(UTC)
        paper_sess = PaperTradingSessionModel(
            name=clean_name,
            account_id=account.id,
            instrument_id=instrument.id,
            strategy_id=clean_strategy,
            strategy_version_id=strategy_version_id,
            strategy_params=normalized_params,
            timeframe=clean_tf,
            status=PaperSessionStatus.CREATED.value,
            slippage_bps=eff_slip,
            max_participation_rate=eff_part,
            fee_schedule_code=resolved_fee.schedule_id,
            gap_policy=clean_gap_policy,
            last_processed_bar_ts=None,
            processed_bars_count=0,
            created_at=now_utc,
            updated_at=now_utc,
        )
        session.add(paper_sess)
        session.flush()

        session.add(
            PaperSessionEventModel(
                paper_session_id=paper_sess.id,
                event_type="SESSION_CREATED",
                idempotency_key=f"CREATED:{paper_sess.id}",
                summary=(
                    f"Created paper trading session '{clean_name}' "
                    f"({clean_strategy}, {clean_tf}, gap_policy={clean_gap_policy})."
                ),
                details_json={
                    "strategy_id": clean_strategy,
                    "timeframe": clean_tf,
                    "fee_schedule_code": resolved_fee.schedule_id,
                    "gap_policy": clean_gap_policy,
                },
                occurred_at=now_utc,
            )
        )
        self._audit.record(
            session,
            request_id=request_id,
            event_type="PAPER_SESSION_CREATED",
            entity_type="paper_session",
            entity_id=str(paper_sess.id),
            actor="paper_engine",
            payload={
                "account_id": str(account.id),
                "instrument_id": str(instrument.id),
                "strategy_id": clean_strategy,
                "timeframe": clean_tf,
            },
            occurred_at=now_utc,
        )
        session.flush()
        return paper_sess

    def start_session(
        self,
        session: Session,
        paper_session_id: uuid.UUID,
        *,
        request_id: str = "system",
        allow_governed_caller: bool = False,
    ) -> PaperTradingSessionModel:
        """Start a newly created paper trading session."""
        self._assert_paper_runtime_safe()
        self._assert_active_risk_policy_clear(session)
        paper_sess = self._lock_session(session, paper_session_id)
        if paper_sess.strategy_version_id is not None and not allow_governed_caller:
            raise ConflictError(
                "Governed paper sessions must be started via governance deployment activation."
            )
        if paper_sess.status == PaperSessionStatus.STOPPED.value:
            raise ConflictError("Stopped paper trading session cannot be restarted.")
        if paper_sess.status == PaperSessionStatus.PAUSED.value:
            raise ConflictError("Paused session must use resume_session.")
        if paper_sess.status == PaperSessionStatus.RUNNING.value:
            return paper_sess

        now_utc = datetime.now(UTC)
        paper_sess.status = PaperSessionStatus.RUNNING.value
        paper_sess.started_at = paper_sess.started_at or now_utc
        paper_sess.updated_at = now_utc
        session.add(
            PaperSessionEventModel(
                paper_session_id=paper_sess.id,
                event_type="SESSION_STARTED",
                idempotency_key=f"STARTED:{paper_sess.id}:{uuid.uuid4().hex[:12]}",
                summary="Paper trading session started.",
                details_json={},
                occurred_at=now_utc,
            )
        )
        self._audit.record(
            session,
            request_id=request_id,
            event_type="PAPER_SESSION_STARTED",
            entity_type="paper_session",
            entity_id=str(paper_sess.id),
            actor="paper_engine",
            payload={"status": paper_sess.status},
            occurred_at=now_utc,
        )
        session.flush()
        return paper_sess

    def pause_session(
        self,
        session: Session,
        paper_session_id: uuid.UUID,
        *,
        reason: str = "Paused by operator",
        request_id: str = "system",
        allow_governed_caller: bool = False,
    ) -> PaperTradingSessionModel:
        """Pause an active RUNNING paper trading session (halting execution)."""
        paper_sess = self._lock_session(session, paper_session_id)
        if paper_sess.strategy_version_id is not None and not allow_governed_caller:
            raise ConflictError(
                "Governed paper sessions must be paused via the "
                "governance deployment lifecycle API."
            )
        if paper_sess.status == PaperSessionStatus.PAUSED.value:
            return paper_sess
        if paper_sess.status != PaperSessionStatus.RUNNING.value:
            raise ConflictError(
                f"Cannot pause session in status {paper_sess.status}; must be RUNNING."
            )
        now_utc = datetime.now(UTC)
        paper_sess.status = PaperSessionStatus.PAUSED.value
        paper_sess.paused_at = now_utc
        paper_sess.updated_at = now_utc
        session.add(
            PaperSessionEventModel(
                paper_session_id=paper_sess.id,
                event_type="SESSION_PAUSED",
                idempotency_key=f"PAUSED:{paper_sess.id}:{uuid.uuid4().hex[:12]}",
                summary=reason,
                details_json={},
                occurred_at=now_utc,
            )
        )
        self._audit.record(
            session,
            request_id=request_id,
            event_type="PAPER_SESSION_PAUSED",
            entity_type="paper_session",
            entity_id=str(paper_sess.id),
            actor="paper_engine",
            payload={"reason": reason},
            occurred_at=now_utc,
        )
        session.flush()
        return paper_sess

    def resume_session(
        self,
        session: Session,
        paper_session_id: uuid.UUID,
        *,
        reason: str = "Resumed by operator",
        request_id: str = "system",
        allow_governed_caller: bool = False,
    ) -> PaperTradingSessionModel:
        """Resume a PAUSED paper trading session."""
        self._assert_paper_runtime_safe()
        self._assert_active_risk_policy_clear(session)
        paper_sess = self._lock_session(session, paper_session_id)
        if paper_sess.strategy_version_id is not None:
            if not allow_governed_caller:
                raise ConflictError(
                    "Governed paper sessions must be resumed via the "
                    "governance deployment lifecycle API."
                )
            self._assert_governed_snapshot_integrity(session, paper_sess, allow_paused=True)
        if paper_sess.status == PaperSessionStatus.RUNNING.value:
            return paper_sess
        if paper_sess.status != PaperSessionStatus.PAUSED.value:
            raise ConflictError(
                f"Cannot resume session in status {paper_sess.status}; must be PAUSED."
            )
        now_utc = datetime.now(UTC)
        paper_sess.status = PaperSessionStatus.RUNNING.value
        paper_sess.updated_at = now_utc
        session.add(
            PaperSessionEventModel(
                paper_session_id=paper_sess.id,
                event_type="SESSION_RESUMED",
                idempotency_key=f"RESUMED:{paper_sess.id}:{uuid.uuid4().hex[:12]}",
                summary=reason,
                details_json={},
                occurred_at=now_utc,
            )
        )
        self._audit.record(
            session,
            request_id=request_id,
            event_type="PAPER_SESSION_RESUMED",
            entity_type="paper_session",
            entity_id=str(paper_sess.id),
            actor="paper_engine",
            payload={"reason": reason},
            occurred_at=now_utc,
        )
        session.flush()
        return paper_sess

    def stop_session(
        self,
        session: Session,
        paper_session_id: uuid.UUID,
        *,
        cancel_open_orders: bool = False,
        reason: str = "Stopped by operator",
        request_id: str = "system",
        allow_governed_caller: bool = False,
    ) -> PaperTradingSessionModel:
        """Stop a paper trading session cleanly and optionally cancel resting orders."""
        paper_sess = self._lock_session(session, paper_session_id)
        if paper_sess.strategy_version_id is not None and not allow_governed_caller:
            raise ConflictError(
                "Governed paper sessions must be stopped via governance revoke/archive/revise."
            )
        if paper_sess.status == PaperSessionStatus.STOPPED.value:
            return paper_sess

        now_utc = datetime.now(UTC)
        cancelled_ids: list[str] = []
        if cancel_open_orders:
            terminal_vals = [s.value for s in TERMINAL_ORDER_STATUSES]
            open_orders = list(
                session.execute(
                    select(OrderModel)
                    .where(
                        OrderModel.paper_session_id == paper_sess.id,
                        OrderModel.status.notin_(terminal_vals),
                    )
                    .order_by(OrderModel.created_at.asc(), OrderModel.id.asc())
                )
                .scalars()
                .all()
            )
            for ord_row in open_orders:
                self._oms.cancel_order(
                    session,
                    order_id=ord_row.id,
                    reason=f"Session stopped: {reason}",
                    request_id=request_id,
                    cancelled_at=now_utc,
                    allow_governed_caller=allow_governed_caller,
                )
                cancelled_ids.append(str(ord_row.id))

        paper_sess.status = PaperSessionStatus.STOPPED.value
        paper_sess.stopped_at = now_utc
        paper_sess.updated_at = now_utc
        session.add(
            PaperSessionEventModel(
                paper_session_id=paper_sess.id,
                event_type="SESSION_STOPPED",
                idempotency_key=f"STOPPED:{paper_sess.id}:{uuid.uuid4().hex[:12]}",
                summary=reason,
                details_json={"cancelled_open_orders": cancelled_ids},
                occurred_at=now_utc,
            )
        )
        self._audit.record(
            session,
            request_id=request_id,
            event_type="PAPER_SESSION_STOPPED",
            entity_type="paper_session",
            entity_id=str(paper_sess.id),
            actor="paper_engine",
            payload={"reason": reason, "cancelled_orders": len(cancelled_ids)},
            occurred_at=now_utc,
        )
        session.flush()
        return paper_sess

    def list_sessions(
        self,
        session: Session,
        *,
        account_id: uuid.UUID | None = None,
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[PaperTradingSessionModel]:
        stmt = select(PaperTradingSessionModel)
        if account_id is not None:
            stmt = stmt.where(PaperTradingSessionModel.account_id == account_id)
        if status is not None:
            stmt = stmt.where(PaperTradingSessionModel.status == status.strip().upper())
        stmt = stmt.order_by(PaperTradingSessionModel.created_at.desc()).limit(limit).offset(offset)
        return list(session.execute(stmt).scalars().all())

    def list_session_events(
        self,
        session: Session,
        paper_session_id: uuid.UUID,
        *,
        limit: int = 200,
        offset: int = 0,
    ) -> list[PaperSessionEventModel]:
        paper_sess = session.get(PaperTradingSessionModel, paper_session_id)
        if paper_sess is None:
            raise ResourceNotFoundError(f"Paper trading session '{paper_session_id}' not found.")
        return list(
            session.execute(
                select(PaperSessionEventModel)
                .where(PaperSessionEventModel.paper_session_id == paper_session_id)
                .order_by(PaperSessionEventModel.id.desc())
                .limit(limit)
                .offset(offset)
            )
            .scalars()
            .all()
        )

    def process_market_bar_event(
        self,
        session: Session,
        *,
        paper_session_id: uuid.UUID,
        bar_id: int,
        as_of_utc: datetime | None = None,
        generate_strategy_signal: bool = True,
        request_id: str = "system",
    ) -> BarProcessingResult:
        """Process one chronological, idempotent market-data bar event for a RUNNING session."""
        self._assert_paper_runtime_safe()
        self._assert_active_risk_policy_clear(session)
        paper_sess = self._lock_session(session, paper_session_id)
        if paper_sess.status != PaperSessionStatus.RUNNING.value:
            raise ConflictError(
                f"Paper session '{paper_sess.id}' is {paper_sess.status}; "
                "must be RUNNING to execute market-data events.",
                code="SESSION_NOT_RUNNING",
            )
        self._assert_governed_snapshot_integrity(session, paper_sess)

        bar = session.get(OhlcvBarModel, bar_id)
        if bar is None:
            raise ResourceNotFoundError(f"Market bar '{bar_id}' not found.")
        if bar.instrument_id != paper_sess.instrument_id:
            raise DomainValidationError(
                "Market bar instrument does not match paper session instrument."
            )
        if bar.timeframe != paper_sess.timeframe:
            raise DomainValidationError(
                f"Market bar timeframe '{bar.timeframe}' does not match session "
                f"timeframe '{paper_sess.timeframe}'."
            )

        bar_ts = _ensure_utc(bar.bar_timestamp)
        event_key = f"BAR:{bar.id}:{bar_ts.isoformat()}"
        existing_evt = session.execute(
            select(PaperSessionEventModel).where(
                PaperSessionEventModel.paper_session_id == paper_sess.id,
                PaperSessionEventModel.idempotency_key == event_key,
            )
        ).scalar_one_or_none()
        if existing_evt is not None:
            raw_sig_cnt = existing_evt.details_json.get("strategy_orders_submitted", 0)
            sig_cnt = raw_sig_cnt if isinstance(raw_sig_cnt, int) else 0
            raw_outcomes = existing_evt.details_json.get("order_outcomes", [])
            replay_outcomes = list(raw_outcomes) if isinstance(raw_outcomes, list) else []
            return BarProcessingResult(
                session_id=paper_sess.id,
                bar_id=bar.id,
                bar_timestamp=bar_ts,
                status="IDEMPOTENT_REPLAY",
                idempotent_replay=True,
                gap_detected=bool(existing_evt.details_json.get("gap_detected", False)),
                orders_evaluated=existing_evt.orders_evaluated,
                orders_filled=existing_evt.orders_filled,
                orders_expired=existing_evt.orders_expired,
                strategy_orders_submitted=sig_cnt,
                summary=existing_evt.summary,
                order_outcomes=replay_outcomes,
                gap_policy=str(existing_evt.details_json.get("gap_policy", paper_sess.gap_policy)),
                execution_decision=str(
                    existing_evt.details_json.get("execution_decision", "IDEMPOTENT_REPLAY")
                ),
            )

        if paper_sess.last_processed_bar_ts is not None:
            last_ts = _ensure_utc(paper_sess.last_processed_bar_ts)
            if bar_ts <= last_ts:
                raise ConflictError(
                    f"Out-of-order market bar {bar_ts.isoformat()} <= last processed "
                    f"{last_ts.isoformat()}.",
                    code="OUT_OF_ORDER_BAR",
                )

        instrument = self._instruments.get_instrument(session, paper_sess.instrument_id)
        eval_now = _ensure_utc(as_of_utc) if as_of_utc is not None else datetime.now(UTC)

        bar_ok, bar_status, bar_reason = validate_execution_bar(
            bar,
            instrument_timezone=instrument.timezone,
            as_of_utc=eval_now,
            settings=self._settings,
            expected_timeframe=paper_sess.timeframe,
        )
        if bar_status in {"FUTURE_DATA", "INVALID_DATA"}:
            raise DomainValidationError(bar_reason)
        if not bar_ok:
            stale_evt = PaperSessionEventModel(
                paper_session_id=paper_sess.id,
                event_type="BAR_STALE",
                bar_id=bar.id,
                bar_timestamp=bar_ts,
                idempotency_key=f"STALE:{bar.id}:{bar_ts.isoformat()}:{eval_now.isoformat()}",
                orders_evaluated=0,
                orders_filled=0,
                orders_expired=0,
                summary=bar_reason,
                details_json={"status": bar_status, "as_of_utc": eval_now.isoformat()},
                occurred_at=eval_now,
            )
            session.add(stale_evt)
            session.flush()
            return BarProcessingResult(
                session_id=paper_sess.id,
                bar_id=bar.id,
                bar_timestamp=bar_ts,
                status=bar_status,
                idempotent_replay=False,
                gap_detected=False,
                orders_evaluated=0,
                orders_filled=0,
                orders_expired=0,
                strategy_orders_submitted=0,
                summary=bar_reason,
                order_outcomes=[],
                gap_policy=paper_sess.gap_policy,
                execution_decision="BLOCKED_STALE",
            )

        gap_detected, gap_detail, gap_metadata = self._detect_interval_gap(
            session,
            cal=self._calendars.get_calendar(session, instrument.calendar_code),
            timeframe=paper_sess.timeframe,
            last_bar_ts=paper_sess.last_processed_bar_ts,
            current_bar_ts=bar_ts,
        )

        account = self._oms._lock_account(session, paper_sess.account_id)
        spec = self._instruments.to_spec(instrument)
        fee_schedule = self._fees.resolve_for_instrument(
            session,
            schedule_code=paper_sess.fee_schedule_code,
            region=spec.instrument_id.region,
            exchange=spec.instrument_id.exchange,
            segment=spec.segment,
            currency=spec.instrument_id.currency,
            as_of_date=bar_ts.date(),
        )

        terminal_vals = [s.value for s in TERMINAL_ORDER_STATUSES]
        open_orders_stmt = (
            select(OrderModel)
            .where(
                OrderModel.paper_session_id == paper_sess.id,
                OrderModel.status.notin_(terminal_vals),
            )
            .order_by(OrderModel.created_at.asc(), OrderModel.id.asc())
        )
        if session.get_bind().dialect.name == "postgresql":
            open_orders_stmt = open_orders_stmt.with_for_update()
        open_orders = list(session.execute(open_orders_stmt).scalars().all())

        # Fail-closed gap safety: under REJECT_INCOMPLETE, expire overdue DAY orders at/after
        # expiry boundary but preserve all active orders untouched without new fills or signals.
        if gap_detected and paper_sess.gap_policy == "REJECT_INCOMPLETE":
            blocked_evaluated = 0
            blocked_expired = 0
            blocked_outcomes: list[dict[str, object]] = []
            affected_order_ids: list[str] = []

            for ord_row in open_orders:
                affected_order_ids.append(str(ord_row.id))
                if ord_row.time_in_force == TimeInForce.DAY.value and is_order_expired_at(
                    ord_row.expires_at_utc, bar_ts
                ):
                    self._oms.expire_order(
                        session,
                        order_id=ord_row.id,
                        reason=(
                            f"DAY order expired at session close "
                            f"{_ensure_utc(ord_row.expires_at_utc).isoformat()} "
                            f"(bar {bar_ts.isoformat()})."
                            if ord_row.expires_at_utc is not None
                            else "DAY order expired."
                        ),
                        request_id=request_id,
                        expired_at=bar_ts,
                        allow_governed_caller=True,
                    )
                    blocked_evaluated += 1
                    blocked_expired += 1
                    blocked_outcomes.append(
                        {
                            "order_id": str(ord_row.id),
                            "outcome": "EXPIRED",
                            "reason": "DAY expiry boundary reached",
                        }
                    )
                else:
                    blocked_outcomes.append(
                        {
                            "order_id": str(ord_row.id),
                            "outcome": "DEFERRED_GAP_BLOCKED",
                            "reason": gap_detail or "Market-data gap blocks execution.",
                        }
                    )

            last_ts_tag = (
                _ensure_utc(paper_sess.last_processed_bar_ts).isoformat()
                if paper_sess.last_processed_bar_ts is not None
                else "NONE"
            )
            gap_key = f"GAP_BLOCKED:{bar.id}:{last_ts_tag}:{bar_ts.isoformat()}"
            block_summary = (
                f"Blocked bar {bar.id} ({bar_ts.isoformat()}) under "
                f"gap_policy='REJECT_INCOMPLETE': {gap_detail}"
            )
            existing_gap_evt = session.execute(
                select(PaperSessionEventModel).where(
                    PaperSessionEventModel.paper_session_id == paper_sess.id,
                    PaperSessionEventModel.idempotency_key == gap_key,
                )
            ).scalar_one_or_none()
            if existing_gap_evt is None:
                session.add(
                    PaperSessionEventModel(
                        paper_session_id=paper_sess.id,
                        event_type="BAR_GAP_BLOCKED",
                        bar_id=bar.id,
                        bar_timestamp=bar_ts,
                        idempotency_key=gap_key,
                        orders_evaluated=blocked_evaluated,
                        orders_filled=0,
                        orders_expired=blocked_expired,
                        summary=block_summary[:500],
                        details_json={
                            "gap_detected": True,
                            "gap_detail": gap_detail,
                            "gap_metadata": gap_metadata,
                            "gap_policy": paper_sess.gap_policy,
                            "execution_decision": "BLOCKED",
                            "affected_order_ids": affected_order_ids,
                            "order_outcomes": blocked_outcomes,
                            "strategy_orders_submitted": 0,
                        },
                        occurred_at=eval_now,
                    )
                )
                self._audit.record(
                    session,
                    request_id=request_id,
                    event_type="PAPER_BAR_GAP_BLOCKED",
                    entity_type="paper_session",
                    entity_id=str(paper_sess.id),
                    actor="paper_engine",
                    payload={
                        "bar_id": bar.id,
                        "bar_timestamp": bar_ts.isoformat(),
                        "gap_policy": paper_sess.gap_policy,
                        "gap_detail": gap_detail or "",
                        "affected_orders": len(affected_order_ids),
                    },
                    occurred_at=eval_now,
                )
                session.flush()
            return BarProcessingResult(
                session_id=paper_sess.id,
                bar_id=bar.id,
                bar_timestamp=bar_ts,
                status="GAP_BLOCKED",
                idempotent_replay=existing_gap_evt is not None,
                gap_detected=True,
                orders_evaluated=blocked_evaluated,
                orders_filled=0,
                orders_expired=blocked_expired,
                strategy_orders_submitted=0,
                summary=block_summary,
                order_outcomes=blocked_outcomes,
                gap_policy=paper_sess.gap_policy,
                execution_decision="BLOCKED",
            )

        orders_evaluated = 0
        orders_filled = 0
        orders_expired = 0
        order_outcomes: list[dict[str, object]] = []

        for ord_row in open_orders:
            # 1. Exchange-calendar DAY expiry with inclusive boundary (>= expires_at_utc)
            if ord_row.time_in_force == TimeInForce.DAY.value and is_order_expired_at(
                ord_row.expires_at_utc, bar_ts
            ):
                self._oms.expire_order(
                    session,
                    order_id=ord_row.id,
                    reason=(
                        f"DAY order expired at session close "
                        f"{_ensure_utc(ord_row.expires_at_utc).isoformat()} "
                        f"(bar {bar_ts.isoformat()})."
                        if ord_row.expires_at_utc is not None
                        else "DAY order expired."
                    ),
                    request_id=request_id,
                    expired_at=bar_ts,
                )
                orders_evaluated += 1
                orders_expired += 1
                order_outcomes.append(
                    {
                        "order_id": str(ord_row.id),
                        "outcome": "EXPIRED",
                        "reason": "DAY close boundary reached",
                    }
                )
                continue

            # 2. Zero-lookahead eligibility check
            if ord_row.eligible_after_ts is not None and bar_ts <= _ensure_utc(
                ord_row.eligible_after_ts
            ):
                order_outcomes.append(
                    {
                        "order_id": str(ord_row.id),
                        "outcome": "DEFERRED_NOT_ELIGIBLE",
                        "reason": (
                            f"Bar {bar_ts.isoformat()} <= eligible_after_ts "
                            f"{_ensure_utc(ord_row.eligible_after_ts).isoformat()}."
                        ),
                    }
                )
                continue

            orders_evaluated += 1

            # 3. Pre-execution risk re-validation
            risk_decision = self._risk.revalidate_resting_order(
                session,
                order=ord_row,
                account=account,
                instrument=instrument,
                reference_bar=bar,
                fee_schedule=fee_schedule,
                request_id=request_id,
                evaluated_at=eval_now,
            )
            if not risk_decision.approved or risk_decision.validated_order is None:
                if ord_row.reserved_cash_amount > ZERO:
                    released = self._portfolio.release_reserved_cash(
                        session,
                        ord_row.account_id,
                        ord_row.id,
                        ord_row.reserved_cash_amount,
                        reason=f"Pre-execution risk rejected: {risk_decision.reason}",
                    )
                    ord_row.reserved_cash_amount = round_money(
                        ord_row.reserved_cash_amount - released
                    )
                target_fail_state = (
                    OrderStatus.EXPIRED
                    if ord_row.status == OrderStatus.PARTIALLY_FILLED.value
                    else OrderStatus.FAILED
                )
                OrderStateMachine.transition(
                    session,
                    ord_row,
                    target_fail_state,
                    reason=f"Risk check failed before execution: {risk_decision.reason}",
                    occurred_at=bar_ts,
                )
                order_outcomes.append(
                    {
                        "order_id": str(ord_row.id),
                        "outcome": "RISK_REJECTED_AT_EXECUTION",
                        "reason": risk_decision.reason,
                    }
                )
                continue

            # 4. Conservative OHLC execution evaluation
            remaining_qty = ord_row.quantity - ord_row.filled_quantity
            outcome = self._adapter.simulate_fill(
                order=risk_decision.validated_order,
                instrument=instrument,
                remaining_quantity=remaining_qty,
                reference_bar=bar,
                fee_schedule=fee_schedule,
                as_of_utc=eval_now,
                expected_timeframe=paper_sess.timeframe,
                stop_already_triggered=ord_row.stop_triggered,
                slippage_bps_override=paper_sess.slippage_bps,
                max_participation_rate_override=paper_sess.max_participation_rate,
                market_fill_on_open=True,
            )
            ord_row.last_evaluated_bar_ts = bar_ts
            if outcome.stop_triggered_now and not ord_row.stop_triggered:
                ord_row.stop_triggered = True

            if outcome.filled and outcome.fees is not None and outcome.external_fill_id:
                self._oms.apply_fill(
                    session,
                    order_id=ord_row.id,
                    external_fill_id=outcome.external_fill_id,
                    fill_quantity=outcome.fill_quantity,
                    fill_price=outcome.fill_price,
                    reference_price=outcome.reference_price,
                    slippage_bps=outcome.slippage_bps,
                    fees=outcome.fees,
                    request_id=request_id,
                    filled_at=bar_ts,
                )
                orders_filled += 1
                order_outcomes.append(
                    {
                        "order_id": str(ord_row.id),
                        "outcome": outcome.status,
                        "fill_quantity": str(outcome.fill_quantity),
                        "fill_price": str(outcome.fill_price),
                    }
                )
            else:
                order_outcomes.append(
                    {
                        "order_id": str(ord_row.id),
                        "outcome": outcome.status,
                        "reason": outcome.reason,
                    }
                )

            if (
                ord_row.time_in_force == TimeInForce.IOC.value
                and ord_row.filled_quantity < ord_row.quantity
                and not OrderStateMachine.is_terminal(ord_row.status)
            ):
                self._oms.expire_order(
                    session,
                    order_id=ord_row.id,
                    reason="IOC order remainder expired on evaluation bar.",
                    request_id=request_id,
                    expired_at=bar_ts,
                    allow_governed_caller=True,
                )
                orders_expired += 1

        strategy_orders_submitted = 0
        if paper_sess.strategy_id != "manual-paper" and generate_strategy_signal:
            strategy_orders_submitted = self._evaluate_strategy_on_bar(
                session,
                paper_sess=paper_sess,
                account=account,
                instrument=instrument,
                current_bar=bar,
                as_of_utc=eval_now,
                request_id=request_id,
            )

        paper_sess.last_processed_bar_ts = bar_ts
        paper_sess.processed_bars_count += 1
        paper_sess.updated_at = eval_now

        exec_decision = "ALLOWED_EXPLICIT_GAP" if gap_detected else "EXECUTED"
        summary = (
            f"Processed bar {bar.id} ({bar_ts.isoformat()}): "
            f"evaluated={orders_evaluated}, filled={orders_filled}, "
            f"expired={orders_expired}, strategy_signals={strategy_orders_submitted}."
        )
        if gap_detail:
            summary = f"{summary} Warning (gap_policy={paper_sess.gap_policy}): {gap_detail}"

        session.add(
            PaperSessionEventModel(
                paper_session_id=paper_sess.id,
                event_type="BAR_PROCESSED",
                bar_id=bar.id,
                bar_timestamp=bar_ts,
                idempotency_key=event_key,
                orders_evaluated=orders_evaluated,
                orders_filled=orders_filled,
                orders_expired=orders_expired,
                summary=summary[:500],
                details_json={
                    "gap_detected": gap_detected,
                    "gap_detail": gap_detail,
                    "gap_metadata": gap_metadata,
                    "gap_policy": paper_sess.gap_policy,
                    "execution_decision": exec_decision,
                    "affected_order_ids": [str(o.id) for o in open_orders],
                    "strategy_orders_submitted": strategy_orders_submitted,
                    "order_outcomes": order_outcomes,
                },
                occurred_at=eval_now,
            )
        )
        self._audit.record(
            session,
            request_id=request_id,
            event_type="PAPER_BAR_PROCESSED",
            entity_type="paper_session",
            entity_id=str(paper_sess.id),
            actor="paper_engine",
            payload={
                "bar_id": bar.id,
                "bar_timestamp": bar_ts.isoformat(),
                "orders_filled": orders_filled,
                "gap_detected": gap_detected,
                "gap_policy": paper_sess.gap_policy,
                "execution_decision": exec_decision,
            },
            occurred_at=eval_now,
        )
        session.flush()
        return BarProcessingResult(
            session_id=paper_sess.id,
            bar_id=bar.id,
            bar_timestamp=bar_ts,
            status="PROCESSED",
            idempotent_replay=False,
            gap_detected=gap_detected,
            orders_evaluated=orders_evaluated,
            orders_filled=orders_filled,
            orders_expired=orders_expired,
            strategy_orders_submitted=strategy_orders_submitted,
            summary=summary,
            order_outcomes=order_outcomes,
            gap_policy=paper_sess.gap_policy,
            execution_decision=exec_decision,
        )

    @staticmethod
    def _detect_interval_gap(
        session: Session,
        *,
        cal: TradingCalendarModel,
        timeframe: str,
        last_bar_ts: datetime | None,
        current_bar_ts: datetime,
    ) -> tuple[bool, str | None, dict[str, object]]:
        """Detect genuine missing trading bars vs normal weekends/holidays using declared calendars.

        Never invents or assumes calendar coverage: if coverage bounds are absent or do not
        cover [last_local_date, current_local_date], treats interval as unknown coverage gap.
        """
        if last_bar_ts is None:
            return False, None, {"type": "FIRST_BAR"}

        last_utc = _ensure_utc(last_bar_ts)
        cur_utc = _ensure_utc(current_bar_ts)
        tz = validate_timezone_name(cal.timezone)
        last_local = last_utc.astimezone(tz)
        cur_local = cur_utc.astimezone(tz)
        last_date = last_local.date()
        cur_date = cur_local.date()

        if (
            cal.coverage_start_date is None
            or cal.coverage_end_date is None
            or last_date < cal.coverage_start_date
            or cur_date > cal.coverage_end_date
        ):
            reason = (
                f"Calendar '{cal.code}' coverage "
                f"({cal.coverage_start_date}..{cal.coverage_end_date}) does not cover "
                f"[{last_date.isoformat()}..{cur_date.isoformat()}]; failing closed on unknown "
                "holiday/session schedule."
            )
            return (
                True,
                reason,
                {
                    "type": "UNKNOWN_CALENDAR_COVERAGE",
                    "calendar_code": cal.code,
                    "interval_start": last_utc.isoformat(),
                    "interval_end": cur_utc.isoformat(),
                },
            )

        overrides = {
            row.session_date: row
            for row in session.execute(
                select(CalendarOverrideModel).where(
                    CalendarOverrideModel.calendar_code == cal.code,
                    CalendarOverrideModel.session_date >= last_date,
                    CalendarOverrideModel.session_date <= cur_date,
                )
            )
            .scalars()
            .all()
        }
        trading_weekdays = set(cal.trading_weekdays)

        def _session_bounds(day: date) -> tuple[bool, datetime | None, datetime | None]:
            ov = overrides.get(day)
            if ov is not None:
                if ov.is_closed:
                    return False, None, None
                open_t = ov.open_local or cal.session_open_local
                close_t = ov.close_local or cal.session_close_local
            else:
                if day.weekday() not in trading_weekdays:
                    return False, None, None
                open_t = cal.session_open_local
                close_t = cal.session_close_local
            open_dt = datetime(
                day.year, day.month, day.day, open_t.hour, open_t.minute, open_t.second, tzinfo=tz
            ).astimezone(UTC)
            close_dt = datetime(
                day.year,
                day.month,
                day.day,
                close_t.hour,
                close_t.minute,
                close_t.second,
                tzinfo=tz,
            ).astimezone(UTC)
            return True, open_dt, close_dt

        if timeframe == "1d":
            missing_dates: list[str] = []
            probe = last_date + timedelta(days=1)
            while probe < cur_date:
                is_open, _, _ = _session_bounds(probe)
                if is_open:
                    missing_dates.append(probe.isoformat())
                probe += timedelta(days=1)
            if missing_dates:
                reason = (
                    f"Missing daily session bar(s) between {last_date.isoformat()} and "
                    f"{cur_date.isoformat()}: {missing_dates[:5]}."
                )
                return (
                    True,
                    reason,
                    {
                        "type": "MISSING_DAILY_SESSION",
                        "missing_dates": missing_dates,
                        "missing_count": len(missing_dates),
                    },
                )
            return False, None, {"type": "NONE"}

        step = _TIMEFRAME_EXPECTED_DELTAS[timeframe]
        if last_date == cur_date:
            is_open, open_dt, close_dt = _session_bounds(last_date)
            diff = cur_utc - last_utc
            if is_open and diff > step:
                missing_slots: list[str] = []
                slot = last_utc + step
                while slot < cur_utc:
                    if open_dt is not None and close_dt is not None and open_dt <= slot <= close_dt:
                        missing_slots.append(slot.isoformat())
                    slot += step
                if missing_slots:
                    reason = (
                        f"Missing {len(missing_slots)} {timeframe} bar(s) between "
                        f"{last_utc.isoformat()} and {cur_utc.isoformat()}."
                    )
                    return (
                        True,
                        reason,
                        {
                            "type": "MISSING_INTRADAY_BARS",
                            "missing_count": len(missing_slots),
                            "missing_slots": missing_slots[:10],
                        },
                    )
            return False, None, {"type": "NONE"}

        # Multi-day intraday jump: verify trailing slots of last_date, intermediate open days,
        # and leading slots of cur_date. Normal weekends/holidays pass cleanly with 0 gaps!
        missing_dates_intra: list[str] = []
        last_open, _, last_close_dt = _session_bounds(last_date)
        if last_open and last_close_dt is not None and (last_close_dt - last_utc) > step:
            missing_dates_intra.append(f"{last_date.isoformat()} (trailing)")

        probe = last_date + timedelta(days=1)
        while probe < cur_date:
            mid_open, _, _ = _session_bounds(probe)
            if mid_open:
                missing_dates_intra.append(probe.isoformat())
            probe += timedelta(days=1)

        cur_open, cur_open_dt, _ = _session_bounds(cur_date)
        if cur_open and cur_open_dt is not None and (cur_utc - cur_open_dt) > step:
            missing_dates_intra.append(f"{cur_date.isoformat()} (opening)")

        if missing_dates_intra:
            reason = (
                f"Missing {timeframe} interval(s) across trading sessions: "
                f"{missing_dates_intra[:5]}."
            )
            return (
                True,
                reason,
                {
                    "type": "MISSING_INTRADAY_SESSIONS",
                    "missing_windows": missing_dates_intra,
                },
            )
        return False, None, {"type": "NONE"}

    def _evaluate_strategy_on_bar(
        self,
        session: Session,
        *,
        paper_sess: PaperTradingSessionModel,
        account: PortfolioAccountModel,
        instrument: InstrumentModel,
        current_bar: OhlcvBarModel,
        as_of_utc: datetime,
        request_id: str,
    ) -> int:
        bar_ts = _ensure_utc(current_bar.bar_timestamp)
        # Strict zero-lookahead query: only bars <= current_bar.bar_timestamp
        hist_rows = list(
            session.execute(
                select(OhlcvBarModel)
                .where(
                    OhlcvBarModel.instrument_id == instrument.id,
                    OhlcvBarModel.timeframe == paper_sess.timeframe,
                    OhlcvBarModel.bar_timestamp <= bar_ts,
                )
                .order_by(OhlcvBarModel.bar_timestamp.asc())
            )
            .scalars()
            .all()
        )
        spec = self._instruments.to_spec(instrument)
        market_bars = [
            MarketBar(
                instrument=spec.instrument_id,
                timestamp=_ensure_utc(row.bar_timestamp),
                open=row.open,
                high=row.high,
                low=row.low,
                close=row.close,
                volume=row.volume,
            )
            for row in hist_rows
        ]
        pos = session.execute(
            select(PositionModel).where(
                PositionModel.account_id == account.id,
                PositionModel.instrument_id == instrument.id,
            )
        ).scalar_one_or_none()
        held_qty = pos.quantity if pos is not None else ZERO
        avail_cash = round_money(account.cash_balance - account.reserved_cash)
        equity = round_money(account.cash_balance + (held_qty * current_bar.close))
        if paper_sess.strategy_version_id is not None:
            gov_snap = session.execute(
                select(PaperDeploymentSnapshotModel)
                .where(PaperDeploymentSnapshotModel.paper_session_id == paper_sess.id)
                .order_by(PaperDeploymentSnapshotModel.snapshot_version.desc())
                .limit(1)
            ).scalar_one_or_none()
            if gov_snap is not None:
                pos_mv = round_money(held_qty * current_bar.close)
                remaining_alloc = max(ZERO, round_money(gov_snap.starting_paper_capital - pos_mv))
                avail_cash = min(avail_cash, remaining_alloc)
                equity = min(equity, gov_snap.starting_paper_capital)

        strategy = StrategyRegistry.create(paper_sess.strategy_id, paper_sess.strategy_params)
        decision = strategy.evaluate_bar(
            StrategyContext(
                instrument=spec,
                timeframe=paper_sess.timeframe,
                bars_up_to_now=market_bars,
                position_quantity=held_qty,
                available_cash=avail_cash,
                equity_value=equity,
            )
        )
        if decision.action == "HOLD":
            return 0

        if decision.action == "BUY":
            if held_qty > ZERO:
                return 0
            target_alloc = min(decision.target_allocation_pct or Decimal("0.20"), Decimal("0.25"))
            budget = round_money(equity * target_alloc)
            usable = min(budget, avail_cash)
            if usable <= ZERO:
                return 0
            raw_qty = usable / current_bar.close
            qty = quantize_to_step(raw_qty, instrument.lot_size, rounding=ROUND_DOWN)
            if qty <= ZERO:
                return 0
            side = OrderSide.BUY
        else:
            if held_qty <= ZERO:
                return 0
            qty = quantize_to_step(held_qty, instrument.lot_size, rounding=ROUND_DOWN)
            if qty <= ZERO:
                return 0
            side = OrderSide.SELL

        signal_tif = TimeInForce.GTC if paper_sess.timeframe == "1d" else TimeInForce.DAY
        idem_key = f"SIG:{paper_sess.id}:{current_bar.id}:{side.value}"
        res = self._oms.submit_order(
            session,
            account_id=account.id,
            instrument_id=instrument.id,
            idempotency_key=idem_key,
            side=side,
            order_type=decision.order_type,
            quantity=qty,
            limit_price=decision.limit_price,
            stop_price=decision.stop_price,
            time_in_force=signal_tif,
            strategy_id=paper_sess.strategy_id,
            fee_schedule_code=paper_sess.fee_schedule_code,
            reference_timeframe=paper_sess.timeframe,
            simulate_fill=False,  # Next-bar (t+1) execution only: zero same-bar lookahead
            request_id=request_id,
            as_of_utc=as_of_utc,
            paper_session_id=paper_sess.id,
            eligible_after_ts=bar_ts,
            allow_governed_caller=True,
        )
        return 0 if res.idempotent_replay else 1

    def process_pending_bars(
        self,
        session: Session,
        *,
        paper_session_id: uuid.UUID,
        as_of_utc: datetime | None = None,
        limit: int = 500,
        request_id: str = "system",
    ) -> list[BarProcessingResult]:
        """Process all chronologically newer persisted bars for a RUNNING session."""
        paper_sess = session.get(PaperTradingSessionModel, paper_session_id)
        if paper_sess is None:
            raise ResourceNotFoundError(f"Paper trading session '{paper_session_id}' not found.")
        stmt = select(OhlcvBarModel).where(
            OhlcvBarModel.instrument_id == paper_sess.instrument_id,
            OhlcvBarModel.timeframe == paper_sess.timeframe,
        )
        if paper_sess.last_processed_bar_ts is not None:
            stmt = stmt.where(OhlcvBarModel.bar_timestamp > paper_sess.last_processed_bar_ts)
        stmt = stmt.order_by(OhlcvBarModel.bar_timestamp.asc()).limit(limit)
        bars = list(session.execute(stmt).scalars().all())
        results: list[BarProcessingResult] = []
        for bar in bars:
            res = self.process_market_bar_event(
                session,
                paper_session_id=paper_session_id,
                bar_id=bar.id,
                as_of_utc=as_of_utc,
                request_id=request_id,
            )
            results.append(res)
            if res.status in {"GAP_BLOCKED", "STALE_DATA"}:
                break
        return results
