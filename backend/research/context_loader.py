"""Shared simulation context loading, metric serialization, and research job guards."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
import hashlib
import json
import threading
from typing import Any
import uuid
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from backend.backtesting.engine import CorporateActionSpec
from backend.core.domain import FeeSchedule, InstrumentSpec, MarketBar, PointInTimeCaEvent
from backend.core.exceptions import ConflictError, DomainValidationError
from backend.core.money import ZERO, format_decimal, round_money
from backend.execution.fees import FeeScheduleService
from backend.market_data.calendars import MarketCalendarService, compute_calendar_session_minutes
from backend.market_data.datasets import HistoricalDatasetService
from backend.storage.models.instruments import InstrumentModel
from backend.storage.models.research import HistoricalDatasetModel

OBJECTIVE_METRICS: tuple[str, ...] = (
    "NET_RETURN_PCT",
    "CAGR_PCT",
    "SHARPE_RATIO",
    "SORTINO_RATIO",
    "CALMAR_RATIO",
    "PROFIT_FACTOR",
    "EXPECTANCY",
    "BALANCED_SCORE",
)

_ACTIVE_JOBS_LOCK = threading.Lock()
_ACTIVE_RESEARCH_JOBS = 0


class ResearchConcurrencyGuard:
    """Process-wide bounded concurrency guard for CPU-heavy Phase 5 research runs."""

    def __init__(self, max_concurrent_jobs: int, *, bypass: bool = False) -> None:
        self._max_concurrent_jobs = max_concurrent_jobs
        self._bypass = bypass
        self._acquired = False

    def __enter__(self) -> "ResearchConcurrencyGuard":
        global _ACTIVE_RESEARCH_JOBS
        if self._bypass:
            return self
        with _ACTIVE_JOBS_LOCK:
            if _ACTIVE_RESEARCH_JOBS >= self._max_concurrent_jobs:
                raise ConflictError(
                    f"Maximum concurrent research jobs ({self._max_concurrent_jobs}) active. "
                    "Wait for an active run to complete or cancel an existing run."
                )
            _ACTIVE_RESEARCH_JOBS += 1
            self._acquired = True
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        global _ACTIVE_RESEARCH_JOBS
        if self._acquired:
            with _ACTIVE_JOBS_LOCK:
                _ACTIVE_RESEARCH_JOBS = max(0, _ACTIVE_RESEARCH_JOBS - 1)
            self._acquired = False


@dataclass(frozen=True)
class ResolvedSimulationContext:
    """Validated dataset, instrument, market bars, calendar, fees, and corporate actions."""

    dataset: HistoricalDatasetModel
    instrument: InstrumentModel
    dataset_id: uuid.UUID
    dataset_version: int
    dataset_checksum_sha256: str
    dataset_status: str
    timeframe: str
    missing_bars_count: int
    spec: InstrumentSpec
    bars: list[MarketBar]
    fee_schedule: FeeSchedule
    session_minutes: int
    corporate_actions: list[CorporateActionSpec]
    gap_policy: str
    ca_adjustment_provenance: dict[str, object] | None = None
    point_in_time_ca_events: tuple[PointInTimeCaEvent, ...] = ()
    rights_entitlement_policy: str | None = None
    rights_entitlement_sale_price: Decimal | None = None


def extract_ca_provenance_for_research(
    session: Session,
    *,
    ctx: ResolvedSimulationContext | None = None,
    backtest_run: Any | None = None,
    experiment: Any | None = None,
) -> dict[str, object] | None:
    """Resolve corporate-action adjustment provenance from context, run, experiment, or dataset."""
    if ctx is not None and ctx.ca_adjustment_provenance is not None:
        return dict(ctx.ca_adjustment_provenance)
    if backtest_run is not None:
        run_assump = getattr(backtest_run, "assumptions", None)
        if isinstance(run_assump, dict):
            raw = run_assump.get("ca_adjustment_provenance")
            if isinstance(raw, dict):
                return dict(raw)
        ds_id = getattr(backtest_run, "dataset_id", None)
        if ds_id is not None:
            ds = session.get(HistoricalDatasetModel, ds_id)
            if ds is not None and isinstance(ds.adjustment_metadata_json, dict):
                return dict(ds.adjustment_metadata_json)
    if experiment is not None:
        exp_assump = getattr(experiment, "assumptions_json", None)
        if isinstance(exp_assump, dict):
            raw = exp_assump.get("ca_adjustment_provenance")
            if isinstance(raw, dict):
                return dict(raw)
        ds_id = getattr(experiment, "dataset_id", None)
        if ds_id is not None:
            ds = session.get(HistoricalDatasetModel, ds_id)
            if ds is not None and isinstance(ds.adjustment_metadata_json, dict):
                return dict(ds.adjustment_metadata_json)
    return None


def normalize_gap_policy(gap_policy: str) -> str:
    """Validate and normalize explicit dataset gap handling policy."""
    clean = gap_policy.strip().upper()
    if clean not in {"REJECT_INCOMPLETE", "ALLOW_GAPS_EXPLICIT"}:
        raise DomainValidationError(
            "gap_policy must be 'REJECT_INCOMPLETE' or 'ALLOW_GAPS_EXPLICIT'."
        )
    return clean


def validate_corporate_actions_unique(
    corporate_actions: Sequence[CorporateActionSpec],
) -> list[CorporateActionSpec]:
    """Validate corporate actions have unique (action_type, ex_date) entries."""
    ca_list = list(corporate_actions)
    seen: set[tuple[str, str]] = set()
    for ca in ca_list:
        key = (ca.action_type.strip().upper(), ca.ex_date.isoformat())
        if key in seen:
            raise DomainValidationError(
                f"Duplicate corporate action '{ca.action_type}' on ex_date "
                f"{ca.ex_date.isoformat()} rejected to prevent double adjustment."
            )
        seen.add(key)
    return ca_list


def load_simulation_context(
    session: Session,
    *,
    dataset_id: uuid.UUID,
    start_timestamp: datetime | None = None,
    end_timestamp: datetime | None = None,
    gap_policy: str = "REJECT_INCOMPLETE",
    fee_schedule_code: str | None = None,
    corporate_actions: Sequence[CorporateActionSpec] = (),
    adjustment_mode: str = "DATASET_DEFAULT",
    ca_eligibility_policy: str = "VERIFIED_ONLY",
    include_unverified_ca: bool = False,
    include_dividend_adjustments: bool = False,
    ca_cutoff_mode: str = "POINT_IN_TIME",
    ca_cutoff_date: date | None = None,
    rights_entitlement_policy: str | None = None,
    rights_entitlement_sale_price: Decimal | None = None,
) -> ResolvedSimulationContext:
    """Load and fail-closed validate historical bars, fees, and calendar session metadata."""
    clean_gap_policy = normalize_gap_policy(gap_policy)
    ca_list = validate_corporate_actions_unique(corporate_actions)

    datasets = HistoricalDatasetService()
    fees = FeeScheduleService()
    calendars = MarketCalendarService()

    dataset, instrument, bars, ca_provenance, pit_events = datasets.load_simulation_market_bars(
        session,
        dataset_id,
        start=start_timestamp,
        end=end_timestamp,
        adjustment_mode=adjustment_mode,
        ca_eligibility_policy=ca_eligibility_policy,
        include_unverified_ca=include_unverified_ca,
        include_dividend_adjustments=include_dividend_adjustments,
        ca_cutoff_mode=ca_cutoff_mode,
        ca_cutoff_date=ca_cutoff_date,
        rights_entitlement_policy=rights_entitlement_policy,
        rights_entitlement_sale_price=rights_entitlement_sale_price,
    )
    if dataset.status in {"REJECTED", "PARTIAL_REJECTED", "INVALID_TIMESTAMPS"} or (
        dataset.rejected_count > 0
    ):
        raise DomainValidationError(
            f"Dataset '{dataset.id}' has status '{dataset.status}' with "
            f"{dataset.rejected_count} rejected rows and cannot be used for research."
        )
    if dataset.status in {"REJECTED", "PARTIAL_REJECTED", "INVALID_TIMESTAMPS"} or (
        dataset.rejected_count > 0
    ):
        raise DomainValidationError(
            f"Dataset '{dataset.id}' has status '{dataset.status}' with "
            f"{dataset.rejected_count} rejected rows and cannot be used for simulation."
        )
    if clean_gap_policy == "REJECT_INCOMPLETE" and (
        dataset.missing_bars_count > 0 or dataset.status != "VALID"
    ):
        raise DomainValidationError(
            f"Dataset '{dataset.id}' has status='{dataset.status}' "
            f"(missing_bars_count={dataset.missing_bars_count}) and "
            "gap_policy='REJECT_INCOMPLETE' requires status='VALID'."
        )
    if len(bars) < 2:
        raise DomainValidationError(
            "Dataset selection contains fewer than 2 chronological bars; cannot run simulation."
        )
    if len(ca_list) > 0 and (dataset.is_adjusted or ca_provenance is not None):
        raise DomainValidationError(
            "Corporate actions cannot be applied to a dataset marked is_adjusted=True."
        )

    spec = datasets._instruments.to_spec(instrument)
    as_of_date = bars[-1].timestamp.astimezone(ZoneInfo(spec.timezone)).date()
    fee_schedule = fees.resolve_for_instrument(
        session,
        schedule_code=fee_schedule_code,
        region=spec.instrument_id.region,
        segment=spec.segment,
        currency=spec.instrument_id.currency,
        as_of_date=as_of_date,
        exchange=spec.instrument_id.exchange,
    )
    cal = calendars.get_calendar(session, spec.calendar_code)
    session_minutes = compute_calendar_session_minutes(cal)
    return ResolvedSimulationContext(
        dataset=dataset,
        instrument=instrument,
        dataset_id=dataset.id,
        dataset_version=dataset.version,
        dataset_checksum_sha256=dataset.checksum_sha256,
        dataset_status=dataset.status,
        timeframe=dataset.timeframe,
        missing_bars_count=dataset.missing_bars_count,
        spec=spec,
        bars=bars,
        fee_schedule=fee_schedule,
        session_minutes=session_minutes,
        corporate_actions=ca_list,
        gap_policy=clean_gap_policy,
        ca_adjustment_provenance=ca_provenance,
        point_in_time_ca_events=pit_events,
        rights_entitlement_policy=rights_entitlement_policy,
        rights_entitlement_sale_price=rights_entitlement_sale_price,
    )


def serialize_json_value(value: Any) -> Any:
    """Convert Decimal/UUID/datetime recursively into deterministic JSON-serializable primitives."""
    if isinstance(value, Decimal):
        return format_decimal(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): serialize_json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [serialize_json_value(item) for item in value]
    return value


def serialize_metrics(metrics: dict[str, Any]) -> dict[str, object]:
    """Serialize computed backtest metric map with explicit string-encoded Decimals."""
    serialized = serialize_json_value(metrics)
    return serialized if isinstance(serialized, dict) else {}


def canonical_params_hash(params: dict[str, Any]) -> str:
    """Compute a stable SHA-256 hash for a strategy parameter configuration."""
    normalized = serialize_json_value(params)
    payload = json.dumps(normalized, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def extract_objective_score(metrics: dict[str, Any], objective: str) -> Decimal | None:
    """Extract scalar selection score from metrics dict without inventing missing ratios."""
    clean_obj = objective.strip().upper()
    if clean_obj not in OBJECTIVE_METRICS:
        raise DomainValidationError(
            f"Unsupported selection objective '{objective}'. "
            f"Supported: {', '.join(OBJECTIVE_METRICS)}."
        )
    metric_key_map = {
        "NET_RETURN_PCT": "total_return_pct",
        "CAGR_PCT": "cagr_pct",
        "SHARPE_RATIO": "sharpe_ratio",
        "SORTINO_RATIO": "sortino_ratio",
        "CALMAR_RATIO": "calmar_ratio",
        "PROFIT_FACTOR": "profit_factor",
        "EXPECTANCY": "expectancy",
    }
    if clean_obj in metric_key_map:
        raw = metrics.get(metric_key_map[clean_obj])
        if raw is None or str(raw).strip() == "Unavailable":
            return None
        return Decimal(str(raw))

    # BALANCED_SCORE: reward Sharpe + return while penalizing maximum drawdown.
    total_ret = metrics.get("total_return_pct")
    max_dd = metrics.get("max_drawdown_pct")
    sharpe = metrics.get("sharpe_ratio")
    if (
        total_ret is None
        or str(total_ret).strip() == "Unavailable"
        or max_dd is None
        or str(max_dd).strip() == "Unavailable"
    ):
        return None
    ret_dec = Decimal(str(total_ret))
    dd_dec = abs(Decimal(str(max_dd)))
    sharpe_dec = (
        Decimal(str(sharpe))
        if sharpe is not None and str(sharpe).strip() != "Unavailable"
        else ZERO
    )
    score = (sharpe_dec * Decimal("10")) + (ret_dec * Decimal("0.5")) - (dd_dec * Decimal("0.75"))
    return round_money(score)


def candidate_rank_key(
    val_metrics: dict[str, Any],
    train_metrics: dict[str, Any],
    objective: str,
) -> tuple[int, Decimal, int, Decimal, Decimal, Decimal]:
    """Rank candidates by true target objective without mixing return-% with ratio scales."""
    v_obj = extract_objective_score(val_metrics, objective)
    t_obj = extract_objective_score(train_metrics, objective)
    v_ret = extract_objective_score(val_metrics, "NET_RETURN_PCT") or ZERO
    t_ret = extract_objective_score(train_metrics, "NET_RETURN_PCT") or ZERO
    return (
        1 if v_obj is not None else 0,
        v_obj if v_obj is not None else ZERO,
        1 if t_obj is not None else 0,
        t_obj if t_obj is not None else ZERO,
        v_ret,
        t_ret,
    )
