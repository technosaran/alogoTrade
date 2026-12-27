"""Phase 9 configurable portfolio risk limits, fail-closed evaluation, and breach ledger."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
import hashlib
import json
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.core.config import Settings
from backend.core.exceptions import DomainValidationError, ResourceNotFoundError
from backend.core.money import ZERO, format_decimal, round_money
from backend.monitoring.audit import AuditService
from backend.risk.advanced_metrics import AdvancedRiskMetricsService
from backend.risk.correlation import CorrelationDiversificationService
from backend.risk.portfolio_intelligence import PortfolioIntelligenceService
from backend.storage.models.portfolio import PortfolioAccountModel
from backend.storage.models.portfolio_risk import (
    PortfolioRiskBreachModel,
    PortfolioRiskLimitModel,
    PortfolioRiskSnapshotModel,
)

_PCT_HUNDRED = Decimal("100")


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _limit_dict(model: PortfolioRiskLimitModel | None, account_id: uuid.UUID) -> dict[str, object]:
    if model is None:
        return {
            "id": None,
            "account_id": str(account_id),
            "version": 1,
            "is_default_unpersisted": True,
            "max_single_instrument_pct": "0.25000000",
            "warn_single_instrument_pct": "0.20000000",
            "max_sector_pct": "0.40000000",
            "warn_sector_pct": "0.32000000",
            "max_portfolio_drawdown_pct": "0.20000000",
            "warn_portfolio_drawdown_pct": "0.15000000",
            "max_gross_exposure_pct": "1.00000000",
            "warn_gross_exposure_pct": "0.90000000",
            "min_cash_reserve_pct": "0.05000000",
            "warn_cash_reserve_pct": "0.10000000",
            "max_correlated_exposure_pct": "0.50000000",
            "warn_correlated_exposure_pct": "0.40000000",
            "max_portfolio_volatility_pct": "0.35000000",
            "warn_portfolio_volatility_pct": "0.28000000",
            "correlation_threshold": "0.70000000",
            "lookback_days": 60,
            "confidence_level": "0.95000000",
            "fail_closed_on_missing_data": True,
            "updated_by": "system_default",
            "updated_at": None,
        }
    return {
        "id": str(model.id),
        "account_id": str(model.account_id),
        "version": model.version,
        "is_default_unpersisted": False,
        "max_single_instrument_pct": format_decimal(model.max_single_instrument_pct),
        "warn_single_instrument_pct": format_decimal(model.warn_single_instrument_pct),
        "max_sector_pct": format_decimal(model.max_sector_pct),
        "warn_sector_pct": format_decimal(model.warn_sector_pct),
        "max_portfolio_drawdown_pct": format_decimal(model.max_portfolio_drawdown_pct),
        "warn_portfolio_drawdown_pct": format_decimal(model.warn_portfolio_drawdown_pct),
        "max_gross_exposure_pct": format_decimal(model.max_gross_exposure_pct),
        "warn_gross_exposure_pct": format_decimal(model.warn_gross_exposure_pct),
        "min_cash_reserve_pct": format_decimal(model.min_cash_reserve_pct),
        "warn_cash_reserve_pct": format_decimal(model.warn_cash_reserve_pct),
        "max_correlated_exposure_pct": format_decimal(model.max_correlated_exposure_pct),
        "warn_correlated_exposure_pct": format_decimal(model.warn_correlated_exposure_pct),
        "max_portfolio_volatility_pct": format_decimal(model.max_portfolio_volatility_pct),
        "warn_portfolio_volatility_pct": format_decimal(model.warn_portfolio_volatility_pct),
        "correlation_threshold": format_decimal(model.correlation_threshold),
        "lookback_days": model.lookback_days,
        "confidence_level": format_decimal(model.confidence_level),
        "fail_closed_on_missing_data": True,
        "updated_by": model.updated_by,
        "updated_at": _ensure_utc(model.updated_at).isoformat(),
    }


def _default_limit_decimals() -> dict[str, object]:
    return {
        "max_single_instrument_pct": Decimal("0.25"),
        "warn_single_instrument_pct": Decimal("0.20"),
        "max_sector_pct": Decimal("0.40"),
        "warn_sector_pct": Decimal("0.32"),
        "max_portfolio_drawdown_pct": Decimal("0.20"),
        "warn_portfolio_drawdown_pct": Decimal("0.15"),
        "max_gross_exposure_pct": Decimal("1.00"),
        "warn_gross_exposure_pct": Decimal("0.90"),
        "min_cash_reserve_pct": Decimal("0.05"),
        "warn_cash_reserve_pct": Decimal("0.10"),
        "max_correlated_exposure_pct": Decimal("0.50"),
        "warn_correlated_exposure_pct": Decimal("0.40"),
        "max_portfolio_volatility_pct": Decimal("0.35"),
        "warn_portfolio_volatility_pct": Decimal("0.28"),
        "correlation_threshold": Decimal("0.70"),
        "lookback_days": 60,
        "confidence_level": Decimal("0.95"),
        "fail_closed_on_missing_data": True,
    }


class PortfolioRiskLimitService:
    """Evaluates, configures, & persists portfolio risk limits without altering orders/holdings."""

    def __init__(self, *, settings: Settings) -> None:
        self._settings = settings
        self._intel = PortfolioIntelligenceService(settings=settings)
        self._metrics = AdvancedRiskMetricsService(settings=settings)
        self._corr = CorrelationDiversificationService(settings=settings)
        self._audit = AuditService()

    def get_limits(self, session: Session, account_id: uuid.UUID) -> dict[str, object]:
        """Return configured portfolio risk limits (or defaults read-only) for an account."""
        account = session.get(PortfolioAccountModel, account_id)
        if account is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")
        row = session.execute(
            select(PortfolioRiskLimitModel).where(PortfolioRiskLimitModel.account_id == account_id)
        ).scalar_one_or_none()
        return _limit_dict(row, account_id)

    def update_limits(
        self,
        session: Session,
        account_id: uuid.UUID,
        *,
        max_single_instrument_pct: Decimal,
        warn_single_instrument_pct: Decimal,
        max_sector_pct: Decimal,
        warn_sector_pct: Decimal,
        max_portfolio_drawdown_pct: Decimal,
        warn_portfolio_drawdown_pct: Decimal,
        max_gross_exposure_pct: Decimal,
        warn_gross_exposure_pct: Decimal,
        min_cash_reserve_pct: Decimal,
        warn_cash_reserve_pct: Decimal,
        max_correlated_exposure_pct: Decimal,
        warn_correlated_exposure_pct: Decimal,
        max_portfolio_volatility_pct: Decimal,
        warn_portfolio_volatility_pct: Decimal,
        correlation_threshold: Decimal,
        lookback_days: int,
        confidence_level: Decimal,
        fail_closed_on_missing_data: bool = True,
        updated_by: str = "system_operator",
        request_id: str = "risk-limit-update",
    ) -> dict[str, object]:
        """Validate, persist/version portfolio risk limits, and emit an audit event."""
        if not fail_closed_on_missing_data:
            raise DomainValidationError(
                "fail_closed_on_missing_data cannot be disabled; missing or unreliable risk "
                "data must always remain UNAVAILABLE."
            )
        account = session.get(PortfolioAccountModel, account_id)
        if account is None:
            raise ResourceNotFoundError(f"Portfolio account '{account_id}' not found.")

        for name, warn_v, max_v, ceiling in (
            (
                "single_instrument_pct",
                warn_single_instrument_pct,
                max_single_instrument_pct,
                Decimal("1"),
            ),
            ("sector_pct", warn_sector_pct, max_sector_pct, Decimal("1")),
            (
                "portfolio_drawdown_pct",
                warn_portfolio_drawdown_pct,
                max_portfolio_drawdown_pct,
                Decimal("1"),
            ),
            ("gross_exposure_pct", warn_gross_exposure_pct, max_gross_exposure_pct, Decimal("1")),
            (
                "correlated_exposure_pct",
                warn_correlated_exposure_pct,
                max_correlated_exposure_pct,
                Decimal("1"),
            ),
            (
                "portfolio_volatility_pct",
                warn_portfolio_volatility_pct,
                max_portfolio_volatility_pct,
                Decimal("5"),
            ),
        ):
            if not (ZERO < warn_v <= max_v <= ceiling):
                raise DomainValidationError(
                    f"Invalid thresholds for {name}: require 0 < warn ({warn_v}) <= "
                    f"breach ({max_v}) <= {ceiling}."
                )
        if not (ZERO <= min_cash_reserve_pct <= warn_cash_reserve_pct <= Decimal("1")):
            raise DomainValidationError(
                "Invalid cash reserve thresholds: require 0 <= min_cash_reserve_pct <= "
                "warn_cash_reserve_pct <= 1."
            )
        if not (ZERO < correlation_threshold < Decimal("1")):
            raise DomainValidationError("correlation_threshold must be strictly in (0, 1).")
        if lookback_days < 20:
            raise DomainValidationError("lookback_days must be >= 20.")
        if not (Decimal("0.5") < confidence_level < Decimal("1")):
            raise DomainValidationError("confidence_level must be strictly in (0.5, 1.0).")

        row = session.execute(
            select(PortfolioRiskLimitModel).where(PortfolioRiskLimitModel.account_id == account_id)
        ).scalar_one_or_none()
        now_utc = datetime.now(UTC)
        if row is None:
            row = PortfolioRiskLimitModel(
                account_id=account_id,
                version=1,
                max_single_instrument_pct=max_single_instrument_pct,
                warn_single_instrument_pct=warn_single_instrument_pct,
                max_sector_pct=max_sector_pct,
                warn_sector_pct=warn_sector_pct,
                max_portfolio_drawdown_pct=max_portfolio_drawdown_pct,
                warn_portfolio_drawdown_pct=warn_portfolio_drawdown_pct,
                max_gross_exposure_pct=max_gross_exposure_pct,
                warn_gross_exposure_pct=warn_gross_exposure_pct,
                min_cash_reserve_pct=min_cash_reserve_pct,
                warn_cash_reserve_pct=warn_cash_reserve_pct,
                max_correlated_exposure_pct=max_correlated_exposure_pct,
                warn_correlated_exposure_pct=warn_correlated_exposure_pct,
                max_portfolio_volatility_pct=max_portfolio_volatility_pct,
                warn_portfolio_volatility_pct=warn_portfolio_volatility_pct,
                correlation_threshold=correlation_threshold,
                lookback_days=lookback_days,
                confidence_level=confidence_level,
                fail_closed_on_missing_data=fail_closed_on_missing_data,
                updated_by=updated_by.strip() or "system_operator",
                updated_at=now_utc,
            )
            session.add(row)
        else:
            row.version += 1
            row.max_single_instrument_pct = max_single_instrument_pct
            row.warn_single_instrument_pct = warn_single_instrument_pct
            row.max_sector_pct = max_sector_pct
            row.warn_sector_pct = warn_sector_pct
            row.max_portfolio_drawdown_pct = max_portfolio_drawdown_pct
            row.warn_portfolio_drawdown_pct = warn_portfolio_drawdown_pct
            row.max_gross_exposure_pct = max_gross_exposure_pct
            row.warn_gross_exposure_pct = warn_gross_exposure_pct
            row.min_cash_reserve_pct = min_cash_reserve_pct
            row.warn_cash_reserve_pct = warn_cash_reserve_pct
            row.max_correlated_exposure_pct = max_correlated_exposure_pct
            row.warn_correlated_exposure_pct = warn_correlated_exposure_pct
            row.max_portfolio_volatility_pct = max_portfolio_volatility_pct
            row.warn_portfolio_volatility_pct = warn_portfolio_volatility_pct
            row.correlation_threshold = correlation_threshold
            row.lookback_days = lookback_days
            row.confidence_level = confidence_level
            row.fail_closed_on_missing_data = fail_closed_on_missing_data
            row.updated_by = updated_by.strip() or "system_operator"
            row.updated_at = now_utc

        session.flush()
        payload = _limit_dict(row, account_id)
        self._audit.record(
            session,
            request_id=request_id,
            event_type="PORTFOLIO_RISK_LIMITS_UPDATED",
            entity_type="portfolio_risk_limit",
            entity_id=str(row.id),
            actor=row.updated_by,
            payload=payload,
        )
        return payload

    def evaluate_limits(
        self,
        session: Session,
        account_id: uuid.UUID,
        *,
        as_of_utc: datetime | None = None,
        persist_breaches: bool = False,
        idempotency_key: str | None = None,
        request_id: str = "risk-limit-eval",
    ) -> dict[str, object]:
        """Evaluate portfolio risk limits without ever mutating orders or holdings."""
        eval_now = _ensure_utc(as_of_utc) if as_of_utc is not None else datetime.now(UTC)
        limit_row = session.execute(
            select(PortfolioRiskLimitModel).where(PortfolioRiskLimitModel.account_id == account_id)
        ).scalar_one_or_none()
        cfg = (
            _default_limit_decimals()
            if limit_row is None
            else {
                "max_single_instrument_pct": limit_row.max_single_instrument_pct,
                "warn_single_instrument_pct": limit_row.warn_single_instrument_pct,
                "max_sector_pct": limit_row.max_sector_pct,
                "warn_sector_pct": limit_row.warn_sector_pct,
                "max_portfolio_drawdown_pct": limit_row.max_portfolio_drawdown_pct,
                "warn_portfolio_drawdown_pct": limit_row.warn_portfolio_drawdown_pct,
                "max_gross_exposure_pct": limit_row.max_gross_exposure_pct,
                "warn_gross_exposure_pct": limit_row.warn_gross_exposure_pct,
                "min_cash_reserve_pct": limit_row.min_cash_reserve_pct,
                "warn_cash_reserve_pct": limit_row.warn_cash_reserve_pct,
                "max_correlated_exposure_pct": limit_row.max_correlated_exposure_pct,
                "warn_correlated_exposure_pct": limit_row.warn_correlated_exposure_pct,
                "max_portfolio_volatility_pct": limit_row.max_portfolio_volatility_pct,
                "warn_portfolio_volatility_pct": limit_row.warn_portfolio_volatility_pct,
                "correlation_threshold": limit_row.correlation_threshold,
                "lookback_days": limit_row.lookback_days,
                "confidence_level": limit_row.confidence_level,
                "fail_closed_on_missing_data": True,
            }
        )
        limit_version = limit_row.version if limit_row is not None else 1
        fail_closed = True

        raw_lookback = cfg["lookback_days"]
        raw_conf = cfg["confidence_level"]
        raw_corr_thresh = cfg["correlation_threshold"]
        lookback_int = raw_lookback if isinstance(raw_lookback, int) else 60
        conf_dec = raw_conf if isinstance(raw_conf, Decimal) else Decimal("0.95")
        corr_thresh_dec = (
            raw_corr_thresh if isinstance(raw_corr_thresh, Decimal) else Decimal("0.70")
        )

        intel = self._intel.analyze_portfolio(session, account_id, as_of_utc=eval_now)
        risk_metrics = self._metrics.evaluate_account_risk_metrics(
            session,
            account_id,
            as_of_utc=eval_now,
            lookback_bars=lookback_int,
            confidence_level=conf_dec,
        )
        corr = self._corr.analyze_portfolio_correlations(
            session,
            account_id,
            as_of_utc=eval_now,
            lookback_bars=lookback_int,
            correlation_threshold=corr_thresh_dec,
        )

        is_empty = bool(intel["is_empty_portfolio"])
        valuation_ok = bool(intel["valuation_complete"])
        raw_positions = intel.get("positions")
        positions = raw_positions if isinstance(raw_positions, list) else []
        checks: list[dict[str, object]] = []

        def _eval_upper_limit(
            name: str,
            measured_ratio: Decimal | None,
            warn_ratio: Decimal,
            breach_ratio: Decimal,
            *,
            ok_detail: str,
            unavailable_reason: str,
        ) -> None:
            if measured_ratio is None:
                checks.append(
                    {
                        "limit_name": name,
                        "status": "UNAVAILABLE",
                        "measured_value": None,
                        "warning_threshold": format_decimal(warn_ratio),
                        "breach_threshold": format_decimal(breach_ratio),
                        "reason": unavailable_reason,
                    }
                )
                return
            if measured_ratio > breach_ratio:
                st = "BREACH"
                rsn = (
                    f"{name} measured {format_decimal(measured_ratio)} exceeds breach "
                    f"threshold {format_decimal(breach_ratio)}."
                )
            elif measured_ratio >= warn_ratio:
                st = "WARNING"
                rsn = (
                    f"{name} measured {format_decimal(measured_ratio)} reached warning "
                    f"threshold {format_decimal(warn_ratio)}."
                )
            else:
                st = "OK"
                rsn = ok_detail
            checks.append(
                {
                    "limit_name": name,
                    "status": st,
                    "measured_value": format_decimal(measured_ratio),
                    "warning_threshold": format_decimal(warn_ratio),
                    "breach_threshold": format_decimal(breach_ratio),
                    "reason": rsn,
                }
            )

        # 1. Max single instrument allocation
        raw_conc = intel.get("concentration")
        conc = raw_conc if isinstance(raw_conc, dict) else {}
        largest_pct_str = conc.get("largest_position_pct")
        single_inst_ratio = (
            round_money(Decimal(str(largest_pct_str)) / _PCT_HUNDRED)
            if isinstance(largest_pct_str, str) and valuation_ok
            else None
        )
        _eval_upper_limit(
            "MAX_SINGLE_INSTRUMENT_PCT",
            single_inst_ratio,
            cfg["warn_single_instrument_pct"],  # type: ignore[arg-type]
            cfg["max_single_instrument_pct"],  # type: ignore[arg-type]
            ok_detail="Single-instrument allocation within limit.",
            unavailable_reason="Single-instrument weight unavailable due to incomplete valuation.",
        )

        # 2. Max sector allocation (fail closed on unclassified sector when holdings exist)
        raw_sec_rows = intel.get("allocation_by_sector")
        sector_rows = raw_sec_rows if isinstance(raw_sec_rows, list) else []
        if is_empty:
            max_sector_ratio: Decimal | None = ZERO
            sec_reason = "No open holdings; sector concentration is zero."
        elif not valuation_ok or not bool(intel["sector_metadata_complete"]):
            max_sector_ratio = None
            sec_reason = (
                "Sector metadata incomplete or valuation unavailable; fail-closed sector check."
            )
        else:
            max_sec_pct = max(
                (
                    Decimal(str(r["weight_pct_equity"]))
                    for r in sector_rows
                    if isinstance(r, dict) and isinstance(r.get("weight_pct_equity"), str)
                ),
                default=ZERO,
            )
            max_sector_ratio = round_money(max_sec_pct / _PCT_HUNDRED)
            sec_reason = "Sector concentration within limit."
        _eval_upper_limit(
            "MAX_SECTOR_PCT",
            max_sector_ratio,
            cfg["warn_sector_pct"],  # type: ignore[arg-type]
            cfg["max_sector_pct"],  # type: ignore[arg-type]
            ok_detail=sec_reason,
            unavailable_reason=sec_reason,
        )

        # 3. Max portfolio drawdown
        dd_str = risk_metrics.get("current_drawdown_pct")
        if is_empty and dd_str is None:
            dd_ratio: Decimal | None = ZERO
        elif isinstance(dd_str, str) and valuation_ok:
            dd_ratio = round_money(Decimal(dd_str) / _PCT_HUNDRED)
        else:
            dd_ratio = None
        _eval_upper_limit(
            "MAX_PORTFOLIO_DRAWDOWN_PCT",
            dd_ratio,
            cfg["warn_portfolio_drawdown_pct"],  # type: ignore[arg-type]
            cfg["max_portfolio_drawdown_pct"],  # type: ignore[arg-type]
            ok_detail="Current portfolio drawdown within limit.",
            unavailable_reason="Portfolio drawdown unavailable due to incomplete valuation.",
        )

        # 4. Max gross exposure (long-only 1x ceiling)
        gross_str = intel.get("gross_exposure_pct")
        gross_ratio = (
            round_money(Decimal(str(gross_str)) / _PCT_HUNDRED)
            if isinstance(gross_str, str) and valuation_ok
            else None
        )
        _eval_upper_limit(
            "MAX_GROSS_EXPOSURE_PCT",
            gross_ratio,
            cfg["warn_gross_exposure_pct"],  # type: ignore[arg-type]
            cfg["max_gross_exposure_pct"],  # type: ignore[arg-type]
            ok_detail="Gross long exposure within 1x limit.",
            unavailable_reason="Gross exposure unavailable due to incomplete valuation.",
        )

        # 5. Min cash reserve (lower bound)
        cash_str = intel.get("cash_exposure_pct")
        raw_min_cash = cfg["min_cash_reserve_pct"]
        raw_warn_cash = cfg["warn_cash_reserve_pct"]
        min_cash_lim = raw_min_cash if isinstance(raw_min_cash, Decimal) else Decimal("0.05")
        warn_cash_lim = raw_warn_cash if isinstance(raw_warn_cash, Decimal) else Decimal("0.10")
        if not valuation_ok or not isinstance(cash_str, str):
            checks.append(
                {
                    "limit_name": "MIN_CASH_RESERVE_PCT",
                    "status": "UNAVAILABLE",
                    "measured_value": None,
                    "warning_threshold": format_decimal(warn_cash_lim),
                    "breach_threshold": format_decimal(min_cash_lim),
                    "reason": "Cash reserve ratio unavailable due to incomplete valuation.",
                }
            )
        else:
            cash_ratio = round_money(Decimal(cash_str) / _PCT_HUNDRED)
            if cash_ratio < min_cash_lim:
                c_st = "BREACH"
                c_rsn = (
                    f"Cash reserve ratio {format_decimal(cash_ratio)} is below minimum "
                    f"{format_decimal(min_cash_lim)}."
                )
            elif cash_ratio <= warn_cash_lim:
                c_st = "WARNING"
                c_rsn = (
                    f"Cash reserve ratio {format_decimal(cash_ratio)} is near minimum "
                    f"(warning <= {format_decimal(warn_cash_lim)})."
                )
            else:
                c_st = "OK"
                c_rsn = "Cash reserve above minimum requirement."
            checks.append(
                {
                    "limit_name": "MIN_CASH_RESERVE_PCT",
                    "status": c_st,
                    "measured_value": format_decimal(cash_ratio),
                    "warning_threshold": format_decimal(warn_cash_lim),
                    "breach_threshold": format_decimal(min_cash_lim),
                    "reason": c_rsn,
                }
            )

        # 6. Max correlated exposure (when >= 2 holdings)
        corr_exp_str = corr.get("correlated_exposure_pct_equity")
        pair_diags = corr.get("pair_diagnostics")
        has_unmeasured_pairs = isinstance(pair_diags, list) and any(
            isinstance(p, dict) and p.get("status") != "VALID" for p in pair_diags
        )
        if len(positions) <= 1 and valuation_ok:
            corr_ratio: Decimal | None = ZERO
            corr_reason = "Fewer than 2 open holdings; correlated exposure is zero."
        elif has_unmeasured_pairs or not isinstance(corr_exp_str, str) or not valuation_ok:
            corr_ratio = None
            corr_reason = (
                "Correlated exposure unavailable (insufficient history or calendar mismatch)."
            )
        else:
            corr_ratio = round_money(Decimal(corr_exp_str) / _PCT_HUNDRED)
            corr_reason = "Correlated cluster exposure within limit."
        _eval_upper_limit(
            "MAX_CORRELATED_EXPOSURE_PCT",
            corr_ratio,
            cfg["warn_correlated_exposure_pct"],  # type: ignore[arg-type]
            cfg["max_correlated_exposure_pct"],  # type: ignore[arg-type]
            ok_detail=corr_reason,
            unavailable_reason=corr_reason,
        )

        # 7. Max annualized portfolio volatility
        ann_vol_str = risk_metrics.get("annualized_volatility_pct")
        if is_empty:
            vol_ratio: Decimal | None = ZERO
            vol_reason = "Empty portfolio has zero asset volatility."
        elif isinstance(ann_vol_str, str) and valuation_ok:
            vol_ratio = round_money(Decimal(ann_vol_str) / _PCT_HUNDRED)
            vol_reason = "Annualized portfolio volatility within limit."
        else:
            vol_ratio = None
            vol_reason = (
                "Portfolio annualized volatility unavailable "
                "(insufficient observations or missing prices)."
            )
        _eval_upper_limit(
            "MAX_PORTFOLIO_VOLATILITY_PCT",
            vol_ratio,
            cfg["warn_portfolio_volatility_pct"],  # type: ignore[arg-type]
            cfg["max_portfolio_volatility_pct"],  # type: ignore[arg-type]
            ok_detail=vol_reason,
            unavailable_reason=vol_reason,
        )

        statuses = {str(c["status"]) for c in checks}
        if "BREACH" in statuses:
            overall = "BREACH"
        elif "UNAVAILABLE" in statuses:
            overall = "UNAVAILABLE"
        elif "WARNING" in statuses:
            overall = "WARNING"
        else:
            overall = "OK"

        recorded_breaches: list[dict[str, object]] = []
        if persist_breaches:
            base_key = (
                idempotency_key
                or hashlib.sha256(
                    f"{account_id}:{limit_version}:{eval_now.isoformat()}".encode()
                ).hexdigest()[:40]
            )
            for chk in checks:
                chk_st = str(chk["status"])
                if chk_st == "OK":
                    continue
                lim_name = str(chk["limit_name"])
                b_key = f"{base_key}:{lim_name}"
                existing_b = session.execute(
                    select(PortfolioRiskBreachModel).where(
                        PortfolioRiskBreachModel.idempotency_key == b_key
                    )
                ).scalar_one_or_none()
                if existing_b is None:
                    b_row = PortfolioRiskBreachModel(
                        account_id=account_id,
                        limit_version=limit_version,
                        limit_name=lim_name,
                        status=chk_st,
                        measured_value=(
                            Decimal(str(chk["measured_value"]))
                            if chk["measured_value"] is not None
                            else None
                        ),
                        warning_threshold=Decimal(str(chk["warning_threshold"])),
                        breach_threshold=Decimal(str(chk["breach_threshold"])),
                        reason=str(chk["reason"])[:500],
                        details_json=chk,
                        as_of_utc=eval_now,
                        recorded_at=datetime.now(UTC),
                        idempotency_key=b_key,
                    )
                    session.add(b_row)
                    session.flush()
                    recorded_breaches.append(
                        {
                            "id": str(b_row.id),
                            "limit_name": b_row.limit_name,
                            "status": b_row.status,
                            "reason": b_row.reason,
                            "as_of_utc": _ensure_utc(b_row.as_of_utc).isoformat(),
                        }
                    )
                    self._audit.record(
                        session,
                        request_id=request_id,
                        event_type="PORTFOLIO_RISK_LIMIT_EVENT",
                        entity_type="portfolio_risk_breach",
                        entity_id=str(b_row.id),
                        payload=recorded_breaches[-1],
                    )
                else:
                    recorded_breaches.append(
                        {
                            "id": str(existing_b.id),
                            "limit_name": existing_b.limit_name,
                            "status": existing_b.status,
                            "reason": existing_b.reason,
                            "as_of_utc": _ensure_utc(existing_b.as_of_utc).isoformat(),
                        }
                    )

        return {
            "account_id": str(account_id),
            "as_of_utc": eval_now.isoformat(),
            "limit_version": limit_version,
            "fail_closed_on_missing_data": fail_closed,
            "overall_status": overall,
            "checks": checks,
            "persisted_events": recorded_breaches,
            "limits": _limit_dict(limit_row, account_id),
        }

    def list_breaches(
        self,
        session: Session,
        account_id: uuid.UUID,
        *,
        limit: int = 100,
    ) -> list[dict[str, object]]:
        """List immutable historical risk limit warnings, breaches, and blocks."""
        rows = list(
            session.execute(
                select(PortfolioRiskBreachModel)
                .where(PortfolioRiskBreachModel.account_id == account_id)
                .order_by(PortfolioRiskBreachModel.recorded_at.desc())
                .limit(limit)
            )
            .scalars()
            .all()
        )
        return [
            {
                "id": str(r.id),
                "account_id": str(r.account_id),
                "limit_version": r.limit_version,
                "limit_name": r.limit_name,
                "status": r.status,
                "measured_value": (
                    format_decimal(r.measured_value) if r.measured_value is not None else None
                ),
                "warning_threshold": (
                    format_decimal(r.warning_threshold) if r.warning_threshold is not None else None
                ),
                "breach_threshold": (
                    format_decimal(r.breach_threshold) if r.breach_threshold is not None else None
                ),
                "reason": r.reason,
                "as_of_utc": _ensure_utc(r.as_of_utc).isoformat(),
                "recorded_at": _ensure_utc(r.recorded_at).isoformat(),
            }
            for r in rows
        ]

    def capture_risk_snapshot(
        self,
        session: Session,
        account_id: uuid.UUID,
        *,
        as_of_utc: datetime | None = None,
        request_id: str = "risk-snapshot",
    ) -> dict[str, object]:
        """Persist an immutable point-in-time portfolio risk & intelligence snapshot."""
        eval_now = _ensure_utc(as_of_utc) if as_of_utc is not None else datetime.now(UTC)
        intel = self._intel.analyze_portfolio(session, account_id, as_of_utc=eval_now)
        lim_eval = self.evaluate_limits(
            session,
            account_id,
            as_of_utc=eval_now,
            persist_breaches=True,
            request_id=request_id,
        )
        payload = {"intelligence": intel, "limit_evaluation": lim_eval}
        digest = hashlib.sha256(
            json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()

        snap = PortfolioRiskSnapshotModel(
            account_id=account_id,
            as_of_utc=eval_now,
            base_currency=str(intel["base_currency"]),
            equity_value=(
                Decimal(str(intel["total_equity"])) if intel["total_equity"] is not None else None
            ),
            cash_balance=Decimal(str(intel["cash_balance"])),
            reserved_cash=Decimal(str(intel["reserved_cash"])),
            invested_capital=(
                Decimal(str(intel["invested_capital"]))
                if intel["invested_capital"] is not None
                else None
            ),
            overall_risk_status=str(lim_eval["overall_status"]),
            snapshot_hash_sha256=digest,
            payload_json=payload,
            created_at=datetime.now(UTC),
        )
        session.add(snap)
        session.flush()
        self._audit.record(
            session,
            request_id=request_id,
            event_type="PORTFOLIO_RISK_SNAPSHOT_CAPTURED",
            entity_type="portfolio_risk_snapshot",
            entity_id=str(snap.id),
            payload={
                "account_id": str(account_id),
                "overall_risk_status": snap.overall_risk_status,
                "snapshot_hash_sha256": digest,
            },
        )
        return {
            "id": str(snap.id),
            "account_id": str(snap.account_id),
            "as_of_utc": _ensure_utc(snap.as_of_utc).isoformat(),
            "base_currency": snap.base_currency,
            "equity_value": (
                format_decimal(snap.equity_value) if snap.equity_value is not None else None
            ),
            "cash_balance": format_decimal(snap.cash_balance),
            "reserved_cash": format_decimal(snap.reserved_cash),
            "invested_capital": (
                format_decimal(snap.invested_capital) if snap.invested_capital is not None else None
            ),
            "overall_risk_status": snap.overall_risk_status,
            "snapshot_hash_sha256": snap.snapshot_hash_sha256,
            "created_at": _ensure_utc(snap.created_at).isoformat(),
        }

    def list_risk_snapshots(
        self,
        session: Session,
        account_id: uuid.UUID,
        *,
        limit: int = 50,
    ) -> list[dict[str, object]]:
        """List immutable historical portfolio risk snapshots."""
        rows = list(
            session.execute(
                select(PortfolioRiskSnapshotModel)
                .where(PortfolioRiskSnapshotModel.account_id == account_id)
                .order_by(PortfolioRiskSnapshotModel.as_of_utc.desc())
                .limit(limit)
            )
            .scalars()
            .all()
        )
        return [
            {
                "id": str(r.id),
                "account_id": str(r.account_id),
                "as_of_utc": _ensure_utc(r.as_of_utc).isoformat(),
                "base_currency": r.base_currency,
                "equity_value": (
                    format_decimal(r.equity_value) if r.equity_value is not None else None
                ),
                "cash_balance": format_decimal(r.cash_balance),
                "reserved_cash": format_decimal(r.reserved_cash),
                "invested_capital": (
                    format_decimal(r.invested_capital) if r.invested_capital is not None else None
                ),
                "overall_risk_status": r.overall_risk_status,
                "snapshot_hash_sha256": r.snapshot_hash_sha256,
                "created_at": _ensure_utc(r.created_at).isoformat(),
            }
            for r in rows
        ]
