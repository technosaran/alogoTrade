"""Comprehensive deterministic tests for Phase 8 corporate-action & research remediation."""

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
import uuid
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker

from backend.backtesting.engine import BacktestingEngine
from backend.core.config import Settings
from backend.core.domain import AssetClass, MarketBar, MarketRegion
from backend.core.exceptions import DomainValidationError
from backend.execution.fees import FeeScheduleService
from backend.execution.oms import OrderManagementService  # noqa: F401
from backend.governance.eligibility import EligibilityPolicyConfig, ResearchEligibilityEvaluator
from backend.governance.service import PromotionGovernanceService
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.corporate_actions import CorporateActionRegistryService
from backend.market_data.datasets import HistoricalDatasetService
from backend.market_data.ingestion import MarketDataIngestionService
from backend.market_data.instruments import InstrumentService
from backend.market_data.providers.csv_provider import CsvMarketDataProvider
from backend.research.evaluation import StrategyEvaluationService
from backend.research.optimizer import ParameterAxisSpec, StrategyOptimizationService
from backend.research.regime import MarketRegimeService
from backend.research.robustness import RobustnessAnalysisService
from backend.research.service import ResearchIndicatorService
from backend.research.walk_forward import WalkForwardService
from backend.storage.base import Base
import backend.storage.models  # noqa: F401
from backend.storage.models.market_data import InstrumentCorporateActionModel, OhlcvBarModel
from backend.storage.models.research import (
    BacktestEquityPointModel,
    HistoricalDatasetBarModel,
)


def _make_session() -> tuple[Session, sessionmaker[Session]]:
    engine = create_engine("sqlite+pysqlite:///:memory:", future=True)

    @event.listens_for(engine, "connect")
    def _enable_fk(dbapi_conn: Any, _conn_record: Any) -> None:
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)
    return factory(), factory


def _seed_nse_instrument(
    session: Session, symbol: str = "RELIANCE"
) -> tuple[uuid.UUID, InstrumentService]:
    cal_svc = MarketCalendarService()
    cal_svc.seed_defaults(session)
    FeeScheduleService().seed_defaults(session)
    inst_svc = InstrumentService(cal_svc)
    inst = inst_svc.register_instrument(
        session,
        symbol=symbol,
        exchange="NSE",
        region=MarketRegion.INDIA,
        asset_class=AssetClass.EQUITY,
        currency="INR",
        tick_size=Decimal("0.05"),
        lot_size=Decimal("1"),
        calendar_code="NSE_CASH",
    )
    return inst.id, inst_svc


def _seed_trading_csv(session: Session, *, n_bars: int = 80, split_index: int | None = None) -> str:
    cal_svc = MarketCalendarService()
    ist = ZoneInfo("Asia/Kolkata")
    cur_date = date(2025, 1, 2)
    rows = ["timestamp,open,high,low,close,volume"]
    added = 0
    while added < n_bars:
        probe_utc = datetime.combine(cur_date, time(10, 30), tzinfo=ist).astimezone(UTC)
        if cal_svc.evaluate_session(session, "NSE_CASH", probe_utc).is_open:
            px = Decimal("200.00") + Decimal(str(added % 7)) * Decimal("2")
            vol = Decimal("10000")
            if split_index is not None and added >= split_index:
                px = (px / Decimal("2")).quantize(Decimal("0.05"))
                vol = Decimal("20000")
            rows.append(
                f"{cur_date.isoformat()},{px - Decimal('0.5')},{px + Decimal('1.0')},"
                f"{px - Decimal('1.0')},{px},{vol}"
            )
            added += 1
        cur_date += timedelta(days=1)
    return "\n".join(rows)


def test_verified_vs_unverified_eligibility_and_no_silent_upgrade() -> None:
    session, _ = _make_session()
    try:
        inst_id, inst_svc = _seed_nse_instrument(session)
        spec = inst_svc.to_spec(inst_svc.get_instrument(session, inst_id))
        csv_text = (
            "timestamp,open,high,low,close,volume\n"
            "2026-01-08,100,102,99,100,1000\n"
            "2026-01-09,100,102,99,100,1000\n"
            "2026-01-12,50,51,49,50,2000\n"
        )
        batch = CsvMarketDataProvider().parse_csv_text(csv_text, spec, timeframe="1d")
        MarketDataIngestionService(inst_svc).ingest_batch(session, inst_id, batch)

        ca_svc = CorporateActionRegistryService(inst_svc)
        split_manual = ca_svc.record_action(
            session,
            instrument_id=inst_id,
            action_type="SPLIT",
            ex_date=date(2026, 1, 12),
            ratio=Decimal("2"),
            verification_status="UNVERIFIED_MANUAL",
        )
        bonus_attested = ca_svc.record_action(
            session,
            instrument_id=inst_id,
            action_type="BONUS",
            ex_date=date(2026, 1, 12),
            ratio=Decimal("1.5"),
            verification_status="USER_ATTESTED",
        )

        # Fail closed under VERIFIED_ONLY default
        strict = ca_svc.compute_adjusted_series(session, inst_id, timeframe="1d")
        assert strict.eligibility_policy == "VERIFIED_ONLY"
        assert strict.is_verified_adjustment is True
        assert strict.adjustment_available is True
        assert len(strict.applied_actions) == 0
        assert {e.id for e in strict.excluded_actions} == {split_manual.id, bonus_attested.id}
        assert strict.bars[0].adjusted_close == Decimal("100.00000000")
        assert len(strict.warnings) >= 2

        # Never silently promote via attest_action
        with pytest.raises(DomainValidationError, match="VERIFIED"):
            ca_svc.attest_action(session, bonus_attested.id, verification_status="VERIFIED")

        # External VERIFIED row works under VERIFIED_ONLY while excluding unverified
        verified_row = InstrumentCorporateActionModel(
            instrument_id=inst_id,
            action_type="DIVIDEND",
            ex_date=date(2026, 1, 12),
            ratio=Decimal("1"),
            cash_amount=Decimal("5"),
            source="test_verified_feed",
            verification_status="VERIFIED",
            is_manual_override=False,
            note="Test verified dividend",
            idempotency_key=f"ver-div-{inst_id}",
        )
        session.add(verified_row)
        session.flush()

        mixed_strict = ca_svc.compute_adjusted_series(
            session, inst_id, timeframe="1d", include_dividends=True
        )
        assert [a.id for a in mixed_strict.applied_actions] == [verified_row.id]
        assert {e.id for e in mixed_strict.excluded_actions} == {split_manual.id, bonus_attested.id}
        assert mixed_strict.is_verified_adjustment is True
        assert mixed_strict.bars[1].adjusted_close == Decimal("95.00000000")

        # Exploratory opt-in includes manual + attested actions (is_verified_adjustment=False)
        exploratory = ca_svc.compute_adjusted_series(
            session,
            inst_id,
            timeframe="1d",
            include_dividends=False,
            eligibility_policy="INCLUDE_UNVERIFIED",
        )
        assert exploratory.eligibility_policy == "INCLUDE_UNVERIFIED"
        assert exploratory.is_verified_adjustment is False
        assert len(exploratory.applied_actions) == 2
        assert any("Exploratory adjustment" in w for w in exploratory.warnings)
    finally:
        session.close()


def test_rights_terp_math_validation_and_missing_inputs() -> None:
    session, _ = _make_session()
    try:
        inst_id, inst_svc = _seed_nse_instrument(session, "RIGHTSCO")
        spec = inst_svc.to_spec(inst_svc.get_instrument(session, inst_id))
        csv_text = (
            "timestamp,open,high,low,close,volume\n"
            "2026-01-08,98,101,97,100,1000\n"
            "2026-01-09,100,102,99,100,1000\n"
            "2026-01-12,95,97,94,95,1200\n"
        )
        batch = CsvMarketDataProvider().parse_csv_text(csv_text, spec, timeframe="1d")
        MarketDataIngestionService(inst_svc).ingest_batch(session, inst_id, batch)

        ca_svc = CorporateActionRegistryService(inst_svc)
        # Missing subscription_price rejected
        with pytest.raises(DomainValidationError, match="subscription_price"):
            ca_svc.record_action(
                session,
                instrument_id=inst_id,
                action_type="RIGHTS",
                ex_date=date(2026, 1, 12),
                ratio=Decimal("0.25"),
            )
        # Mismatched ratio vs R/N rejected
        with pytest.raises(DomainValidationError, match="R/N"):
            ca_svc.record_action(
                session,
                instrument_id=inst_id,
                action_type="RIGHTS",
                ex_date=date(2026, 1, 12),
                ratio=Decimal("0.5"),
                subscription_price=Decimal("75"),
                rights_existing_shares=Decimal("4"),
                rights_new_shares=Decimal("1"),
            )

        # Valid 1-for-4 rights @ S=75, P=100: TERP = (100*4 + 75*1)/5 = 95 -> factor=0.95
        ca_svc.record_action(
            session,
            instrument_id=inst_id,
            action_type="RIGHTS",
            ex_date=date(2026, 1, 12),
            subscription_price=Decimal("75"),
            rights_existing_shares=Decimal("4"),
            rights_new_shares=Decimal("1"),
        )
        res = ca_svc.compute_adjusted_series(
            session, inst_id, timeframe="1d", include_unverified=True
        )
        assert res.adjustment_available is True
        assert res.applied_actions[0].methodology == "RIGHTS_TERP"
        assert res.applied_actions[0].single_event_factor == Decimal("0.95000000")
        assert res.applied_actions[0].calculation_details["terp"] == "95"
        assert res.bars[0].adjusted_close == Decimal("95.00000000")
        assert res.bars[1].adjusted_close == Decimal("95.00000000")
        assert res.bars[2].adjusted_close == Decimal("95.00000000")
        assert res.bars[0].raw_close == Decimal("100")

        # Unresolved prior close via resolver -> explicit MISSING_PRE_EX_CLOSE, no fabrication
        real_bars = [
            MarketBar(
                instrument=spec.instrument_id,
                timestamp=pt.bar_timestamp,
                open=pt.raw_open,
                high=pt.raw_high,
                low=pt.raw_low,
                close=pt.raw_close,
                volume=pt.raw_volume,
            )
            for pt in res.bars
        ]
        res_missing_prior = ca_svc.adjust_market_bars(
            session,
            spec=spec,
            instrument_id=inst_id,
            timeframe="1d",
            bars=real_bars,
            include_unverified=True,
            prior_close_resolver=lambda _d: None,
        )
        assert res_missing_prior.adjustment_available is False
        assert any(
            u.reason_code == "MISSING_PRE_EX_CLOSE" for u in res_missing_prior.unavailable_actions
        )

        # Legacy DB RIGHTS row with NULL subscription_price -> fails closed explicitly
        session.add(
            InstrumentCorporateActionModel(
                id=uuid.uuid4(),
                instrument_id=inst_id,
                action_type="RIGHTS",
                ex_date=date(2026, 1, 13),
                ratio=Decimal("0.20000000"),
                cash_amount=Decimal("0"),
                subscription_price=None,
                rights_existing_shares=None,
                rights_new_shares=None,
                verification_status="VERIFIED",
                source="legacy_seed",
                idempotency_key=f"legacy-rights-{uuid.uuid4()}",
            )
        )
        session.flush()
        res_legacy = ca_svc.compute_adjusted_series(
            session, inst_id, timeframe="1d", include_unverified=True
        )
        assert res_legacy.adjustment_available is False
        assert any(
            u.reason_code == "MISSING_RIGHTS_SUBSCRIPTION_PRICE"
            for u in res_legacy.unavailable_actions
        )
    finally:
        session.close()


def test_dividend_prior_close_outside_query_range_timezone_and_oversized_dividend() -> None:
    session, _ = _make_session()
    try:
        inst_id, inst_svc = _seed_nse_instrument(session, "DIVCO")
        spec = inst_svc.to_spec(inst_svc.get_instrument(session, inst_id))
        # Friday 2026-01-09 close = 100.00 IST; Sat/Sun closed; Mon 2026-01-12 ex-date
        csv_text = (
            "timestamp,open,high,low,close,volume\n"
            "2026-01-09,99,101,98,100,1000\n"
            "2026-01-12,90,92,89,90,1000\n"
            "2026-01-13,91,93,90,92,1000\n"
        )
        batch = CsvMarketDataProvider().parse_csv_text(csv_text, spec, timeframe="1d")
        MarketDataIngestionService(inst_svc).ingest_batch(session, inst_id, batch)

        ca_svc = CorporateActionRegistryService(inst_svc)
        ca_svc.record_action(
            session,
            instrument_id=inst_id,
            action_type="DIVIDEND",
            ex_date=date(2026, 1, 12),
            cash_amount=Decimal("10"),
        )
        # Even if queried ONLY up to 2026-01-09 (narrow range), ex-date lookup finds 100 & adjusts
        narrow_pre = ca_svc.compute_adjusted_series(
            session,
            inst_id,
            timeframe="1d",
            end=datetime(2026, 1, 9, 23, 59, tzinfo=UTC),
            include_dividends=True,
            include_unverified=True,
        )
        assert narrow_pre.adjustment_available is True
        assert narrow_pre.bars[0].adjusted_close == Decimal("90.00000000")

        # Dividend exceeding prior close (>= 100) withheld cleanly with explicit diagnostic
        ca_svc.record_action(
            session,
            instrument_id=inst_id,
            action_type="DIVIDEND",
            ex_date=date(2026, 1, 13),
            cash_amount=Decimal("120"),
            idempotency_key="huge-div",
        )
        bad_div = ca_svc.compute_adjusted_series(
            session, inst_id, timeframe="1d", include_dividends=True, include_unverified=True
        )
        assert bad_div.adjustment_available is False
        assert any(
            u.reason_code == "DIVIDEND_EXCEEDS_OR_EQUALS_CLOSE" for u in bad_div.unavailable_actions
        )
    finally:
        session.close()


def test_more_than_500_actions_and_same_date_multi_action_determinism() -> None:
    session, _ = _make_session()
    try:
        inst_id, inst_svc = _seed_nse_instrument(session, "MANYCA")
        spec = inst_svc.to_spec(inst_svc.get_instrument(session, inst_id))
        csv_text = (
            "timestamp,open,high,low,close,volume\n"
            "2024-01-02,1000,1010,990,1000,100\n"
            "2026-01-05,500,505,495,500,200\n"
        )
        batch = CsvMarketDataProvider().parse_csv_text(csv_text, spec, timeframe="1d")
        MarketDataIngestionService(inst_svc).ingest_batch(session, inst_id, batch)

        # Create 515 historical actions BEFORE 2024-01-02 and 2 VERIFIED splits AFTER 2024-01-02
        base_d = date(2020, 1, 1)
        for idx in range(515):
            session.add(
                InstrumentCorporateActionModel(
                    instrument_id=inst_id,
                    action_type="DIVIDEND",
                    ex_date=base_d + timedelta(days=idx),
                    ratio=Decimal("1"),
                    cash_amount=Decimal("1"),
                    source="bulk_seed",
                    verification_status="VERIFIED",
                    is_manual_override=False,
                    idempotency_key=f"bulk-{idx}",
                )
            )
        # Same-date verified SPLIT + BONUS on 2026-01-05 (both apply after >515 earlier rows)
        session.add(
            InstrumentCorporateActionModel(
                instrument_id=inst_id,
                action_type="BONUS",
                ex_date=date(2026, 1, 5),
                ratio=Decimal("2"),
                cash_amount=Decimal("0"),
                source="bulk_seed",
                verification_status="VERIFIED",
                is_manual_override=False,
                idempotency_key="same-day-bonus",
            )
        )
        session.add(
            InstrumentCorporateActionModel(
                instrument_id=inst_id,
                action_type="SPLIT",
                ex_date=date(2026, 1, 5),
                ratio=Decimal("2"),
                cash_amount=Decimal("0"),
                source="bulk_seed",
                verification_status="VERIFIED",
                is_manual_override=False,
                idempotency_key="same-day-split",
            )
        )
        session.flush()

        ca_svc = CorporateActionRegistryService(inst_svc)
        res = ca_svc.compute_adjusted_series(session, inst_id, timeframe="1d")
        assert len(res.applied_actions) == 2
        # Priority order on same date is SPLIT first then BONUS (both verified -> factor 0.25)
        assert [a.action_type for a in res.applied_actions] == ["SPLIT", "BONUS"]
        assert res.bars[0].adjusted_close == Decimal("250.00000000")
        assert any("Multiple corporate actions share ex_date" in w for w in res.warnings)
    finally:
        session.close()


def test_research_backtesting_and_governance_ca_provenance_integration() -> None:
    session, factory = _make_session()
    try:
        inst_id, inst_svc = _seed_nse_instrument(session, "RESEARCHCA")
        raw_csv = _seed_trading_csv(session, n_bars=80, split_index=50)
        ds_svc = HistoricalDatasetService(inst_svc)
        imp = ds_svc.import_csv_dataset(
            session, instrument_id=inst_id, timeframe="1d", csv_text=raw_csv
        )
        raw_ds = imp.dataset
        _, _, raw_bars = ds_svc.load_market_bars(session, raw_ds.id)
        split_ex_date = raw_bars[50].timestamp.astimezone(ZoneInfo("Asia/Kolkata")).date()

        ca_svc = CorporateActionRegistryService(inst_svc)
        manual_split = ca_svc.record_action(
            session,
            instrument_id=inst_id,
            action_type="SPLIT",
            ex_date=split_ex_date,
            ratio=Decimal("2"),
            verification_status="UNVERIFIED_MANUAL",
        )
        session.commit()

        settings = Settings(
            _env_file=None,
            TRADING_MODE="paper",
            LIVE_TRADING_ENABLED=False,
            PROMOTION_REVIEWER_TOKENS={"rev-1": "rev-secret-1"},
            PROMOTION_REVIEWER_ROLES={"rev-1": ["RESEARCH_OWNER"]},
        )

        # 1. Derived adjusted dataset excludes unverified under VERIFIED_ONLY
        strict_derived = ds_svc.derive_adjusted_dataset(
            session, raw_dataset_id=raw_ds.id, eligibility_policy="VERIFIED_ONLY"
        )
        assert strict_derived.parent_dataset_id == raw_ds.id
        assert strict_derived.adjustment_metadata_json is not None
        assert strict_derived.adjustment_metadata_json["applied_ca_ids"] == []
        excl_strict = strict_derived.adjustment_metadata_json["excluded_actions"]
        assert isinstance(excl_strict, list) and len(excl_strict) == 1

        # Exploratory adjusted dataset applies manual split explicitly
        exp_derived = ds_svc.derive_adjusted_dataset(
            session,
            raw_dataset_id=raw_ds.id,
            eligibility_policy="INCLUDE_UNVERIFIED",
            include_unverified=True,
        )
        assert exp_derived.adjustment_metadata_json is not None
        assert exp_derived.adjustment_metadata_json["is_verified_adjustment"] is False
        assert exp_derived.adjustment_metadata_json["applied_ca_ids"] == [str(manual_split.id)]

        # Cannot load exploratory unverified dataset under VERIFIED_ONLY
        with pytest.raises(DomainValidationError, match="VERIFIED_ONLY"):
            ds_svc.load_market_bars(session, exp_derived.id, ca_eligibility_policy="VERIFIED_ONLY")

        # 2. Indicator calculation preserves raw vs exploratory adjusted closes
        ind_svc = ResearchIndicatorService(ds_svc)
        ind_raw = ind_svc.calculate_for_dataset(
            session, dataset_id=raw_ds.id, indicators=["sma"], sma_period=5
        )
        ind_adj = ind_svc.calculate_for_dataset(
            session,
            dataset_id=raw_ds.id,
            indicators=["sma"],
            sma_period=5,
            adjustment_mode="CA_ADJUSTED",
            ca_eligibility_policy="INCLUDE_UNVERIFIED",
        )
        assert ind_raw.closes[0] == Decimal("200.00")
        assert ind_adj.closes[0] == Decimal("100.00000000")
        assert ind_adj.adjustment_provenance is not None
        assert ind_adj.adjustment_provenance["raw_dataset_id"] == str(raw_ds.id)

        # 3. Backtesting preserves raw baseline & embeds CA provenance when CA_ADJUSTED
        bt_engine = BacktestingEngine(settings=settings, dataset_service=ds_svc)
        bt_raw = bt_engine.run_backtest(
            session,
            dataset_id=raw_ds.id,
            strategy_id="sma_crossover",
            strategy_params={"fast_period": 5, "slow_period": 15},
            initial_capital=Decimal("100000"),
        )
        assert "ca_adjustment_provenance" not in bt_raw.assumptions

        bt_adj = bt_engine.run_backtest(
            session,
            dataset_id=raw_ds.id,
            strategy_id="sma_crossover",
            strategy_params={"fast_period": 5, "slow_period": 15},
            initial_capital=Decimal("100000"),
            adjustment_mode="CA_ADJUSTED",
            ca_eligibility_policy="INCLUDE_UNVERIFIED",
        )
        assert "ca_adjustment_provenance" in bt_adj.assumptions
        bt_ca_prov = bt_adj.assumptions["ca_adjustment_provenance"]
        assert isinstance(bt_ca_prov, dict)
        assert bt_ca_prov["applied_ca_ids"] == [str(manual_split.id)]
        session.commit()

        # 4. Walk-Forward, Optimizer, Regime & Monte Carlo preserve CA provenance
        wf_exp, _ = WalkForwardService(settings=settings).run_walk_forward(
            session,
            name="wf-ca-test",
            dataset_id=raw_ds.id,
            strategy_id="sma_crossover",
            base_params={"fast_period": 5, "slow_period": 15},
            candidate_params_list=[{"fast_period": 5, "slow_period": 15}],
            train_bars=25,
            val_bars=15,
            test_bars=15,
            step_bars=15,
            adjustment_mode="CA_ADJUSTED",
            ca_eligibility_policy="INCLUDE_UNVERIFIED",
            session_factory=factory,
        )
        wf_ca_prov = wf_exp.assumptions_json["ca_adjustment_provenance"]
        assert isinstance(wf_ca_prov, dict)
        assert wf_ca_prov["applied_ca_ids"] == [str(manual_split.id)]

        opt_exp, _ = StrategyOptimizationService(settings=settings).run_optimization(
            session,
            name="opt-ca-test",
            dataset_id=raw_ds.id,
            strategy_id="sma_crossover",
            axes=[
                ParameterAxisSpec(name="fast_period", values=(5, 6)),
                ParameterAxisSpec(name="slow_period", values=(15,)),
            ],
            adjustment_mode="CA_ADJUSTED",
            ca_eligibility_policy="INCLUDE_UNVERIFIED",
            session_factory=factory,
        )
        opt_ca_prov = opt_exp.assumptions_json["ca_adjustment_provenance"]
        assert isinstance(opt_ca_prov, dict)
        assert opt_ca_prov["is_verified_adjustment"] is False

        reg_exp, _ = MarketRegimeService(settings=settings).analyze_regimes(
            session,
            name="reg-ca-test",
            backtest_run_id=bt_adj.id,
        )
        reg_ca_prov = reg_exp.assumptions_json["ca_adjustment_provenance"]
        assert isinstance(reg_ca_prov, dict)
        assert reg_ca_prov["applied_ca_ids"] == [str(manual_split.id)]

        rob_mc_exp, _ = RobustnessAnalysisService(settings=settings).run_monte_carlo(
            session,
            name="mc-ca-test",
            backtest_run_id=bt_adj.id,
            simulations=50,
            random_seed=7,
        )
        mc_ca_prov = rob_mc_exp.assumptions_json["ca_adjustment_provenance"]
        assert isinstance(mc_ca_prov, dict)
        assert mc_ca_prov["applied_ca_ids"] == [str(manual_split.id)]

        # 5. Pre-derived static adjusted dataset fails closed for intra-period simulation,
        # while per-bar CA_ADJUSTED backtest preserves governance REVIEW_REQUIRED for unverified CAs
        with pytest.raises(DomainValidationError, match="intra-period look-ahead"):
            bt_engine.run_backtest(
                session,
                dataset_id=exp_derived.id,
                strategy_id="sma_crossover",
                strategy_params={"fast_period": 5, "slow_period": 15},
                initial_capital=Decimal("100000"),
                ca_eligibility_policy="INCLUDE_UNVERIFIED",
            )

        session.commit()
        strat_ver, _ = PromotionGovernanceService(settings=settings).create_strategy_version(
            session,
            backtest_run_id=bt_adj.id,
            created_by="rev-1",
            provided_token="rev-secret-1",
            version_tag="1.0.1-ca-exp",
        )
        eval_res = ResearchEligibilityEvaluator().evaluate(
            session,
            version=strat_ver,
            backtest=bt_adj,
            dataset=raw_ds,
            calendar=MarketCalendarService().get_calendar(session, "NSE_CASH"),
            policy=EligibilityPolicyConfig(require_valid_dataset=True),
        )
        raw_checks = eval_res["checks"]
        assert isinstance(raw_checks, list)
        ca_check = next(
            c
            for c in raw_checks
            if isinstance(c, dict) and c.get("code") == "corporate_action_handling"
        )
        assert ca_check["status"] == "REVIEW_REQUIRED"
        assert "exploratory/unverified" in str(ca_check["summary"])

        # Forced retrospective backtest on static pre-derived dataset is BLOCKED by governance
        bt_retro_ds = bt_engine.run_backtest(
            session,
            dataset_id=exp_derived.id,
            strategy_id="sma_crossover",
            strategy_params={"fast_period": 5, "slow_period": 15},
            initial_capital=Decimal("100000"),
            ca_eligibility_policy="INCLUDE_UNVERIFIED",
            ca_cutoff_mode="CURRENT_RETROSPECTIVE",
        )
        session.commit()
        strat_retro_ver, _ = PromotionGovernanceService(settings=settings).create_strategy_version(
            session,
            backtest_run_id=bt_retro_ds.id,
            created_by="rev-1",
            provided_token="rev-secret-1",
            version_tag="1.0.2-ca-retro",
        )
        eval_retro = ResearchEligibilityEvaluator().evaluate(
            session,
            version=strat_retro_ver,
            backtest=bt_retro_ds,
            dataset=exp_derived,
            calendar=MarketCalendarService().get_calendar(session, "NSE_CASH"),
            policy=EligibilityPolicyConfig(require_valid_dataset=True),
        )
        retro_checks = eval_retro["checks"]
        assert isinstance(retro_checks, list)
        retro_ca = next(
            c
            for c in retro_checks
            if isinstance(c, dict) and c.get("code") == "corporate_action_handling"
        )
        assert retro_ca["status"] == "BLOCKED"

        # Verify raw DB bars remain completely unmodified
        persisted_raw_bars = list(
            session.execute(
                select(HistoricalDatasetBarModel)
                .where(HistoricalDatasetBarModel.dataset_id == raw_ds.id)
                .order_by(HistoricalDatasetBarModel.bar_index.asc())
            )
            .scalars()
            .all()
        )
        assert persisted_raw_bars[0].close == Decimal("200.00")
        assert isinstance(
            session.execute(select(OhlcvBarModel)).first(),
            (type(None), object),
        )
        _ = StrategyEvaluationService
    finally:
        session.close()


def test_rights_ratio_never_invented_at_record_and_compute_time() -> None:
    session, _ = _make_session()
    try:
        inst_id, inst_svc = _seed_nse_instrument(session, "RIGHTSNODEF")
        spec = inst_svc.to_spec(inst_svc.get_instrument(session, inst_id))
        csv_text = (
            "timestamp,open,high,low,close,volume\n"
            "2026-01-08,98,101,97,100,1000\n"
            "2026-01-09,100,102,99,100,1000\n"
            "2026-01-12,90,92,89,90,1200\n"
        )
        batch = CsvMarketDataProvider().parse_csv_text(csv_text, spec, timeframe="1d")
        MarketDataIngestionService(inst_svc).ingest_batch(session, inst_id, batch)

        ca_svc = CorporateActionRegistryService(inst_svc)
        # Missing N, R AND omitted ratio must fail closed rather than defaulting 1:1
        with pytest.raises(DomainValidationError, match="1:1 ratio is never defaulted"):
            ca_svc.record_action(
                session,
                instrument_id=inst_id,
                action_type="RIGHTS",
                ex_date=date(2026, 1, 12),
                subscription_price=Decimal("75"),
            )

        # Partial N without R fails closed
        with pytest.raises(DomainValidationError, match="rights_existing_shares"):
            ca_svc.record_action(
                session,
                instrument_id=inst_id,
                action_type="RIGHTS",
                ex_date=date(2026, 1, 12),
                subscription_price=Decimal("75"),
                rights_existing_shares=Decimal("4"),
            )

        # Explicit ratio without N/R works when explicitly attested
        ca_explicit = ca_svc.record_action(
            session,
            instrument_id=inst_id,
            action_type="RIGHTS",
            ex_date=date(2026, 1, 12),
            ratio=Decimal("0.25"),
            subscription_price=Decimal("75"),
        )
        assert ca_explicit.raw_payload_json["rights_ratio_source"] == "EXPLICIT_RATIO"
        res_ok = ca_svc.compute_adjusted_series(
            session, inst_id, timeframe="1d", include_unverified=True
        )
        assert res_ok.adjustment_available is True
        assert res_ok.applied_actions[0].single_event_factor == Decimal("0.95000000")

        # Legacy unattested RIGHTS DB row with N=None, R=None, ratio=1 fails closed
        session.add(
            InstrumentCorporateActionModel(
                id=uuid.uuid4(),
                instrument_id=inst_id,
                action_type="RIGHTS",
                ex_date=date(2026, 1, 13),
                ratio=Decimal("1"),
                cash_amount=Decimal("0"),
                subscription_price=Decimal("75"),
                rights_existing_shares=None,
                rights_new_shares=None,
                raw_payload_json={},
                verification_status="UNVERIFIED_MANUAL",
                source="legacy_unattested",
                idempotency_key=f"legacy-unattested-{uuid.uuid4()}",
            )
        )
        session.flush()
        res_bad = ca_svc.compute_adjusted_series(
            session, inst_id, timeframe="1d", include_unverified=True
        )
        assert res_bad.adjustment_available is False
        assert any(u.reason_code == "MISSING_RIGHTS_RATIO" for u in res_bad.unavailable_actions)
    finally:
        session.close()


def test_point_in_time_cutoff_prevents_future_ca_lookahead() -> None:
    session, _ = _make_session()
    try:
        inst_id, inst_svc = _seed_nse_instrument(session, "PITCA")
        spec = inst_svc.to_spec(inst_svc.get_instrument(session, inst_id))
        csv_lines = ["timestamp,open,high,low,close,volume"]
        start_d = date(2026, 1, 1)
        written = 0
        offset = 0
        while written < 35:
            d = start_d + timedelta(days=offset)
            offset += 1
            if d.weekday() >= 5 or d == date(2026, 1, 26):
                continue
            price = Decimal("100") if written < 25 else Decimal("50")
            hi, lo = price + Decimal("1"), price - Decimal("1")
            csv_lines.append(f"{d.isoformat()},{price},{hi},{lo},{price},1000")
            written += 1
        csv_text = "\n".join(csv_lines) + "\n"

        ds_svc = HistoricalDatasetService(inst_svc)
        raw_ds = ds_svc.import_csv_dataset(
            session, instrument_id=inst_id, timeframe="1d", csv_text=csv_text
        ).dataset
        MarketDataIngestionService(inst_svc).ingest_batch(
            session,
            inst_id,
            CsvMarketDataProvider().parse_csv_text(csv_text, spec, timeframe="1d"),
        )
        _, _, raw_bars = ds_svc.load_market_bars(session, raw_ds.id)
        ist = ZoneInfo("Asia/Kolkata")
        early_end_ts = raw_bars[15].timestamp
        early_end_date = early_end_ts.astimezone(ist).date()
        future_ex_date = raw_bars[25].timestamp.astimezone(ist).date()
        assert future_ex_date > early_end_date

        # Baseline indicator calculation BEFORE recording the future 2026-02 corporate action
        ind_svc = ResearchIndicatorService(ds_svc)
        ind_before = ind_svc.calculate_for_dataset(
            session,
            dataset_id=raw_ds.id,
            indicators=["sma"],
            sma_period=5,
            end=early_end_ts,
            adjustment_mode="CA_ADJUSTED",
            ca_eligibility_policy="INCLUDE_UNVERIFIED",
        )

        # Record a future split after early_end_date
        ca_svc = CorporateActionRegistryService(inst_svc)
        ca_svc.record_action(
            session,
            instrument_id=inst_id,
            action_type="SPLIT",
            ex_date=future_ex_date,
            ratio=Decimal("2"),
            verification_status="UNVERIFIED_MANUAL",
        )

        # 1. Research indicator run with default POINT_IN_TIME is bit-identical (zero look-ahead)
        ind_after_pit = ind_svc.calculate_for_dataset(
            session,
            dataset_id=raw_ds.id,
            indicators=["sma"],
            sma_period=5,
            end=early_end_ts,
            adjustment_mode="CA_ADJUSTED",
            ca_eligibility_policy="INCLUDE_UNVERIFIED",
        )
        assert ind_after_pit.closes == ind_before.closes
        assert ind_after_pit.series == ind_before.series
        assert ind_after_pit.adjustment_provenance is not None
        assert ind_after_pit.adjustment_provenance["is_point_in_time_safe"] is True
        assert ind_after_pit.adjustment_provenance["applied_ca_ids"] == []
        excl = ind_after_pit.adjustment_provenance["excluded_actions"]
        assert isinstance(excl, list) and len(excl) == 1

        # 2. Chart retrospective view applies future split when requested explicitly & flags it
        chart_retro = ca_svc.compute_adjusted_series(
            session,
            inst_id,
            timeframe="1d",
            end=early_end_ts,
            cutoff_mode="CURRENT_RETROSPECTIVE",
            include_unverified=True,
        )
        assert chart_retro.is_point_in_time_safe is False
        assert chart_retro.bars[0].adjusted_close == Decimal("50.00000000")

        # 3. Chart POINT_IN_TIME excludes future split cleanly
        chart_pit = ca_svc.compute_adjusted_series(
            session,
            inst_id,
            timeframe="1d",
            end=early_end_ts,
            cutoff_mode="POINT_IN_TIME",
            include_unverified=True,
        )
        assert chart_pit.is_point_in_time_safe is True
        assert chart_pit.bars[0].adjusted_close == Decimal("100")

        # 4. Pre-derived full dataset cannot be loaded for an earlier POINT_IN_TIME slice
        full_derived = ds_svc.derive_adjusted_dataset(
            session,
            raw_dataset_id=raw_ds.id,
            eligibility_policy="INCLUDE_UNVERIFIED",
            include_unverified=True,
        )
        with pytest.raises(DomainValidationError, match="beyond point-in-time cutoff"):
            ds_svc.load_market_bars(
                session,
                full_derived.id,
                end=early_end_ts,
                ca_eligibility_policy="INCLUDE_UNVERIFIED",
            )

        # 5. Backtesting with explicit ca_cutoff_date excludes post-cutoff corporate actions
        bt_engine = BacktestingEngine(settings=Settings(_env_file=None, TRADING_MODE="paper"))
        bt_pit = bt_engine.run_backtest(
            session,
            dataset_id=raw_ds.id,
            strategy_id="sma_crossover",
            strategy_params={"fast_period": 3, "slow_period": 8},
            initial_capital=Decimal("100000"),
            end_timestamp=early_end_ts,
            adjustment_mode="CA_ADJUSTED",
            ca_eligibility_policy="INCLUDE_UNVERIFIED",
        )
        bt_prov = bt_pit.assumptions["ca_adjustment_provenance"]
        assert isinstance(bt_prov, dict)
        assert bt_prov["applied_ca_ids"] == []
        assert bt_prov["is_point_in_time_safe"] is True
    finally:
        session.close()


def test_intraday_1m_prior_close_exceeding_20_bars_on_ex_date() -> None:
    session, _ = _make_session()
    try:
        inst_id, inst_svc = _seed_nse_instrument(session, "MIN1CO")
        spec = inst_svc.to_spec(inst_svc.get_instrument(session, inst_id))
        ist = ZoneInfo("Asia/Kolkata")
        rows = ["timestamp,open,high,low,close,volume"]
        # Prior trading day 2026-01-09 final 5 minute bars closing at 100.00
        for m in range(5):
            ts = datetime(2026, 1, 9, 15, 25 + m, tzinfo=ist)
            close_p = Decimal("99") if m < 4 else Decimal("100")
            rows.append(f"{ts.isoformat()},99,101,98,{close_p},500")
        # Ex-date 2026-01-12 has 45 1m bars (> 20!) starting 09:15 IST
        for m in range(45):
            ts = datetime(2026, 1, 12, 9, 15 + m, tzinfo=ist)
            rows.append(f"{ts.isoformat()},90,91,89,90,400")
        csv_text = "\n".join(rows) + "\n"

        batch = CsvMarketDataProvider().parse_csv_text(csv_text, spec, timeframe="1m")
        MarketDataIngestionService(inst_svc).ingest_batch(session, inst_id, batch)
        ds = (
            HistoricalDatasetService(inst_svc)
            .import_csv_dataset(session, instrument_id=inst_id, timeframe="1m", csv_text=csv_text)
            .dataset
        )

        ca_svc = CorporateActionRegistryService(inst_svc)
        ca_svc.record_action(
            session,
            instrument_id=inst_id,
            action_type="DIVIDEND",
            ex_date=date(2026, 1, 12),
            cash_amount=Decimal("10"),
        )
        # Direct 1m OHLCV prior close resolves 2026-01-09 15:29 IST despite 45 bars on ex-date
        prior_ohlcv = ca_svc.resolve_ohlcv_prior_close(
            session,
            instrument_id=inst_id,
            timeframe="1m",
            ex_date=date(2026, 1, 12),
            timezone_name="Asia/Kolkata",
        )
        assert prior_ohlcv is not None
        assert prior_ohlcv[0] == Decimal("100")

        # Adjusted 1m dataset resolves prior close = 100 and applies (100 - 10)/100 = 0.9
        adj_res = ca_svc.compute_adjusted_series(
            session,
            inst_id,
            timeframe="1m",
            include_dividends=True,
            include_unverified=True,
        )
        assert adj_res.adjustment_available is True
        assert adj_res.bars[0].adjusted_close == Decimal("89.10000000")
        assert adj_res.bars[4].adjusted_close == Decimal("90.00000000")

        derived = HistoricalDatasetService(inst_svc).derive_adjusted_dataset(
            session,
            raw_dataset_id=ds.id,
            include_dividends=True,
            eligibility_policy="INCLUDE_UNVERIFIED",
            include_unverified=True,
        )
        assert derived.adjustment_metadata_json is not None
        assert derived.adjustment_metadata_json["adjustment_available"] is True
    finally:
        session.close()


def test_backtest_intra_period_split_and_dividend_no_march_lookahead() -> None:
    """Prove intra-period split/dividend cannot alter earlier March signals, fills, or equity."""
    session, _ = _make_session()
    try:
        inst_id, inst_svc = _seed_nse_instrument(session, "PITBTCO")
        ds_svc = HistoricalDatasetService(inst_svc)
        spec = inst_svc.to_spec(inst_svc.get_instrument(session, inst_id))

        # Construct 60 NSE trading days starting 2026-02-02:
        # Bars 0..37 include an early BUY/SELL cycle followed by a rally & hold across
        # bar 38 (2:1 SPLIT where raw close halves 220 -> 110) and bar 42 (DIVIDEND).
        csv_lines = ["timestamp,open,high,low,close,volume"]
        cur = date(2026, 2, 2)
        closes: list[Decimal] = []
        pattern = (
            [200, 198, 196, 194, 192]
            + [202, 206, 210, 214, 218, 222, 224, 226]
            + [205, 195, 185, 178, 175, 174, 173, 172]
            + [185, 192, 200, 208, 212, 214, 216, 218, 219, 220]
            + [220] * 7
        )
        assert len(pattern) == 38
        # Bars 38..59: 2:1 split at bar 38 (close = 110, then dividend = 5 at bar 42 -> 105)
        after_pattern = [110, 110, 111, 112] + [105] * 18
        for p_int in pattern + after_pattern:
            closes.append(Decimal(str(p_int)))

        idx_written = 0
        while idx_written < len(closes):
            if cur.weekday() < 5:
                c = closes[idx_written]
                csv_lines.append(
                    f"{cur.isoformat()},{c},{c + Decimal('2')},{c - Decimal('2')},{c},10000"
                )
                idx_written += 1
            cur += timedelta(days=1)
        csv_text = "\n".join(csv_lines) + "\n"

        MarketDataIngestionService(inst_svc).ingest_batch(
            session,
            inst_id,
            CsvMarketDataProvider().parse_csv_text(csv_text, spec, timeframe="1d"),
        )
        raw_ds = ds_svc.import_csv_dataset(
            session, instrument_id=inst_id, timeframe="1d", csv_text=csv_text
        ).dataset
        _, _, raw_bars = ds_svc.load_market_bars(session, raw_ds.id)
        ist = ZoneInfo("Asia/Kolkata")
        split_ex_date = raw_bars[38].timestamp.astimezone(ist).date()
        div_ex_date = raw_bars[42].timestamp.astimezone(ist).date()

        engine = BacktestingEngine(
            settings=Settings(_env_file=None, TRADING_MODE="paper", LIVE_TRADING_ENABLED=False),
            dataset_service=ds_svc,
        )
        # Baseline run BEFORE recording bar 38 SPLIT and bar 42 DIVIDEND
        bt_before = engine.run_backtest(
            session,
            dataset_id=raw_ds.id,
            strategy_id="sma_crossover",
            strategy_params={"fast_period": 3, "slow_period": 6, "allocation_pct": "0.50"},
            initial_capital=Decimal("100000"),
            slippage_bps=Decimal("0"),
            max_participation_rate=Decimal("1.0"),
        )

        # Now record intra-period bar 38 2:1 SPLIT and bar 42 cash DIVIDEND=5
        ca_svc = CorporateActionRegistryService(inst_svc)
        ca_svc.record_action(
            session,
            instrument_id=inst_id,
            action_type="SPLIT",
            ex_date=split_ex_date,
            ratio=Decimal("2"),
            verification_status="UNVERIFIED_MANUAL",
        )
        ca_svc.record_action(
            session,
            instrument_id=inst_id,
            action_type="DIVIDEND",
            ex_date=div_ex_date,
            cash_amount=Decimal("5"),
            verification_status="UNVERIFIED_MANUAL",
        )
        session.flush()

        bt_pit = engine.run_backtest(
            session,
            dataset_id=raw_ds.id,
            strategy_id="sma_crossover",
            strategy_params={"fast_period": 3, "slow_period": 6, "allocation_pct": "0.50"},
            initial_capital=Decimal("100000"),
            slippage_bps=Decimal("0"),
            max_participation_rate=Decimal("1.0"),
            adjustment_mode="CA_ADJUSTED",
            ca_eligibility_policy="INCLUDE_UNVERIFIED",
            include_dividend_adjustments=True,
        )

        assert bt_pit.assumptions["ca_accounting_model"] == (
            "RAW_EXECUTION_PER_BAR_AS_OF_CA_ACCOUNTING"
        )

        # 1. Every bar STRICTLY BEFORE split_ex_date (indices 0..37) MUST be bit-for-bit identical:
        eq_before = list(
            session.execute(
                select(BacktestEquityPointModel)
                .where(
                    BacktestEquityPointModel.backtest_run_id == bt_before.id,
                    BacktestEquityPointModel.bar_index < 38,
                )
                .order_by(BacktestEquityPointModel.bar_index.asc())
            )
            .scalars()
            .all()
        )
        eq_pit_pre = list(
            session.execute(
                select(BacktestEquityPointModel)
                .where(
                    BacktestEquityPointModel.backtest_run_id == bt_pit.id,
                    BacktestEquityPointModel.bar_index < 38,
                )
                .order_by(BacktestEquityPointModel.bar_index.asc())
            )
            .scalars()
            .all()
        )
        assert len(eq_before) == 38 and len(eq_pit_pre) == 38
        for eb, ep in zip(eq_before, eq_pit_pre, strict=True):
            assert ep.position_quantity == eb.position_quantity
            assert ep.cash_balance == eb.cash_balance
            assert ep.equity == eb.equity

        pre_trades_before = [
            t for t in engine.list_trades(session, bt_before.id) if t.exit_bar_index < 38
        ]
        pre_trades_pit = [
            t for t in engine.list_trades(session, bt_pit.id) if t.exit_bar_index < 38
        ]
        assert len(pre_trades_before) >= 1
        assert [
            (
                t.entry_bar_index,
                t.exit_bar_index,
                t.quantity,
                t.entry_price,
                t.exit_price,
                t.net_pnl,
            )
            for t in pre_trades_pit
        ] == [
            (
                t.entry_bar_index,
                t.exit_bar_index,
                t.quantity,
                t.entry_price,
                t.exit_price,
                t.net_pnl,
            )
            for t in pre_trades_before
        ]

        # 2. On bar 38 (split ex_date), open position scales 2x on raw unadjusted bars cleanly,
        # preserving equity across the split and crediting dividend on bar 42
        eq_pit_post = list(
            session.execute(
                select(BacktestEquityPointModel)
                .where(
                    BacktestEquityPointModel.backtest_run_id == bt_pit.id,
                    BacktestEquityPointModel.bar_index.in_([37, 38, 42]),
                )
                .order_by(BacktestEquityPointModel.bar_index.asc())
            )
            .scalars()
            .all()
        )
        pt37, pt38, pt42 = eq_pit_post
        assert pt37.position_quantity > Decimal("0")
        assert pt38.position_quantity == pt37.position_quantity * Decimal("2")
        assert pt38.equity == pt37.equity  # 2x shares * 110 == 1x shares * 220 + same cash
        assert int(str(bt_pit.metrics["splits_applied_count"])) == 1
        assert Decimal(
            str(bt_pit.metrics["dividends_received"])
        ) == pt42.position_quantity * Decimal("5")
        assert Decimal(str(bt_pit.metrics["dividends_received"])) > Decimal("0")
    finally:
        session.close()


def test_backtest_rights_entitlement_policies_and_no_phantom_cash() -> None:
    """Verify explicit SUBSCRIBE / SELL_ENTITLEMENT / EXPIRE / IGNORE policies without TERP cash."""
    session, _ = _make_session()
    try:
        from backend.portfolio.ledger import PortfolioAccountingService
        from backend.storage.models.portfolio import JournalEntryModel
        from backend.validation.reference_verifier import IndependentValidationService

        inst_id, inst_svc = _seed_nse_instrument(session, "RGHTPOL")
        ds_svc = HistoricalDatasetService(inst_svc)
        spec = inst_svc.to_spec(inst_svc.get_instrument(session, inst_id))

        pattern = (
            [95, 94, 93, 92, 91]
            + [95, 97, 99, 101]
            + [95, 93, 91]
            + [95, 97, 99, 100, 100, 100, 100, 100]
            + [95, 95, 96, 97, 98, 99, 100, 90, 88, 86, 84, 82, 82, 82, 82]
        )
        assert len(pattern) == 35
        csv_lines = ["timestamp,open,high,low,close,volume"]
        cur = date(2026, 2, 2)
        idx_w = 0
        while idx_w < len(pattern):
            if cur.weekday() < 5:
                p = Decimal(str(pattern[idx_w]))
                lo, hi = p - Decimal("1"), p + Decimal("1")
                csv_lines.append(f"{cur.isoformat()},{p},{hi},{lo},{p},10000")
                idx_w += 1
            cur += timedelta(days=1)
        csv_text = "\n".join(csv_lines) + "\n"

        MarketDataIngestionService(inst_svc).ingest_batch(
            session,
            inst_id,
            CsvMarketDataProvider().parse_csv_text(csv_text, spec, timeframe="1d"),
        )
        raw_ds = ds_svc.import_csv_dataset(
            session, instrument_id=inst_id, timeframe="1d", csv_text=csv_text
        ).dataset
        _, _, raw_bars = ds_svc.load_market_bars(session, raw_ds.id)
        ist = ZoneInfo("Asia/Kolkata")
        rights_ex_date = raw_bars[20].timestamp.astimezone(ist).date()

        engine = BacktestingEngine(
            settings=Settings(_env_file=None, TRADING_MODE="paper", LIVE_TRADING_ENABLED=False),
            dataset_service=ds_svc,
        )
        bt_no_rights = engine.run_backtest(
            session,
            dataset_id=raw_ds.id,
            strategy_id="sma_crossover",
            strategy_params={"fast_period": 3, "slow_period": 6, "allocation_pct": "0.50"},
            initial_capital=Decimal("10000"),
            slippage_bps=Decimal("0"),
            max_participation_rate=Decimal("1.0"),
        )

        # Record 1-for-4 rights (N=4, R=1) @ S=75 on bar 20 (prior close=100, TERP=95)
        ca_svc = CorporateActionRegistryService(inst_svc)
        ca_svc.record_action(
            session,
            instrument_id=inst_id,
            action_type="RIGHTS",
            ex_date=rights_ex_date,
            subscription_price=Decimal("75"),
            rights_existing_shares=Decimal("4"),
            rights_new_shares=Decimal("1"),
            verification_status="UNVERIFIED_MANUAL",
        )
        session.flush()

        # 0. Retrospective chart adjustment NEVER creates portfolio ledger entries or cash
        chart_retro = ca_svc.compute_adjusted_series(
            session,
            inst_id,
            timeframe="1d",
            cutoff_mode="CURRENT_RETROSPECTIVE",
            include_unverified=True,
        )
        assert chart_retro.adjustment_available is True
        assert session.execute(select(JournalEntryModel)).scalars().all() == []

        # 1. Missing rights_entitlement_policy fails closed
        with pytest.raises(DomainValidationError, match="rights_entitlement_policy"):
            engine.run_backtest(
                session,
                dataset_id=raw_ds.id,
                strategy_id="sma_crossover",
                strategy_params={"fast_period": 3, "slow_period": 6, "allocation_pct": "0.50"},
                initial_capital=Decimal("10000"),
                adjustment_mode="CA_ADJUSTED",
                ca_eligibility_policy="INCLUDE_UNVERIFIED",
            )

        # 2. SELL_ENTITLEMENT without explicit sale price fails closed
        with pytest.raises(DomainValidationError, match="SELL_ENTITLEMENT"):
            engine.run_backtest(
                session,
                dataset_id=raw_ds.id,
                strategy_id="sma_crossover",
                strategy_params={"fast_period": 3, "slow_period": 6, "allocation_pct": "0.50"},
                initial_capital=Decimal("10000"),
                adjustment_mode="CA_ADJUSTED",
                ca_eligibility_policy="INCLUDE_UNVERIFIED",
                rights_entitlement_policy="SELL_ENTITLEMENT",
            )

        # 3. EXPIRE and IGNORE do not credit cash or add shares (no phantom TERP cash!)
        bt_expire = engine.run_backtest(
            session,
            dataset_id=raw_ds.id,
            strategy_id="sma_crossover",
            strategy_params={"fast_period": 3, "slow_period": 6, "allocation_pct": "0.50"},
            initial_capital=Decimal("10000"),
            slippage_bps=Decimal("0"),
            max_participation_rate=Decimal("1.0"),
            adjustment_mode="CA_ADJUSTED",
            ca_eligibility_policy="INCLUDE_UNVERIFIED",
            rights_entitlement_policy="EXPIRE",
        )
        assert Decimal(str(bt_expire.metrics["dividends_received"])) == Decimal("0")
        assert Decimal(str(bt_expire.metrics["rights_sale_proceeds"])) == Decimal("0")
        assert Decimal(str(bt_expire.metrics["rights_subscribed_shares"])) == Decimal("0")
        assert Decimal(str(bt_expire.metrics["reconciliation_diff"])) == Decimal("0")
        exp_audit_raw = bt_expire.assumptions["rights_audit_events"]
        assert isinstance(exp_audit_raw, list) and len(exp_audit_raw) == 1
        assert isinstance(exp_audit_raw[0], dict)
        assert exp_audit_raw[0]["status"] == "EXPIRED"

        # Earlier bars strictly before bar 20 remain bit-identical to pre-CA baseline
        eq_base_pre = list(
            session.execute(
                select(BacktestEquityPointModel)
                .where(
                    BacktestEquityPointModel.backtest_run_id == bt_no_rights.id,
                    BacktestEquityPointModel.bar_index < 20,
                )
                .order_by(BacktestEquityPointModel.bar_index.asc())
            )
            .scalars()
            .all()
        )
        eq_exp_pre = list(
            session.execute(
                select(BacktestEquityPointModel)
                .where(
                    BacktestEquityPointModel.backtest_run_id == bt_expire.id,
                    BacktestEquityPointModel.bar_index < 20,
                )
                .order_by(BacktestEquityPointModel.bar_index.asc())
            )
            .scalars()
            .all()
        )
        assert [(p.cash_balance, p.position_quantity, p.equity) for p in eq_exp_pre] == [
            (p.cash_balance, p.position_quantity, p.equity) for p in eq_base_pre
        ]

        # 4. SELL_ENTITLEMENT with explicit price=12 credits entitled_lots * 12 (NOT 100-95=5)
        bt_sell = engine.run_backtest(
            session,
            dataset_id=raw_ds.id,
            strategy_id="sma_crossover",
            strategy_params={"fast_period": 3, "slow_period": 6, "allocation_pct": "0.50"},
            initial_capital=Decimal("10000"),
            slippage_bps=Decimal("0"),
            max_participation_rate=Decimal("1.0"),
            adjustment_mode="CA_ADJUSTED",
            ca_eligibility_policy="INCLUDE_UNVERIFIED",
            rights_entitlement_policy="SELL_ENTITLEMENT",
            rights_entitlement_sale_price=Decimal("12"),
        )
        sell_audit_raw = bt_sell.assumptions["rights_audit_events"]
        assert isinstance(sell_audit_raw, list) and isinstance(sell_audit_raw[0], dict)
        expected_ent_lots = Decimal(str(sell_audit_raw[0]["entitled_lots"]))
        assert expected_ent_lots > Decimal("0")
        assert Decimal(str(bt_sell.metrics["dividends_received"])) == Decimal("0")
        assert Decimal(str(bt_sell.metrics["rights_sale_proceeds"])) == expected_ent_lots * Decimal(
            "12"
        )
        assert Decimal(str(bt_sell.metrics["reconciliation_diff"])) == Decimal("0")

        # 5. SUBSCRIBE with sufficient cash debits subscribed*75 and adds shares
        bt_sub = engine.run_backtest(
            session,
            dataset_id=raw_ds.id,
            strategy_id="sma_crossover",
            strategy_params={"fast_period": 3, "slow_period": 6, "allocation_pct": "0.50"},
            initial_capital=Decimal("10000"),
            slippage_bps=Decimal("0"),
            max_participation_rate=Decimal("1.0"),
            adjustment_mode="CA_ADJUSTED",
            ca_eligibility_policy="INCLUDE_UNVERIFIED",
            rights_entitlement_policy="SUBSCRIBE",
        )
        assert Decimal(str(bt_sub.metrics["rights_subscribed_shares"])) == expected_ent_lots
        assert Decimal(
            str(bt_sub.metrics["rights_subscription_cost"])
        ) == expected_ent_lots * Decimal("75")
        assert Decimal(str(bt_sub.metrics["dividends_received"])) == Decimal("0")
        assert Decimal(str(bt_sub.metrics["reconciliation_diff"])) == Decimal("0")

        # Independent verifier reconciles both SELL_ENTITLEMENT and SUBSCRIBE runs cleanly
        gov_settings = Settings(
            _env_file=None,
            TRADING_MODE="paper",
            LIVE_TRADING_ENABLED=False,
            PROMOTION_REVIEWER_TOKENS={"rev-1": "rev-secret-1"},
            PROMOTION_REVIEWER_ROLES={"rev-1": ["RESEARCH_OWNER"]},
        )
        gov = PromotionGovernanceService(settings=gov_settings)
        verifier = IndependentValidationService()
        for tag, run_obj in (("sell", bt_sell), ("sub", bt_sub)):
            session.commit()
            sv, _ = gov.create_strategy_version(
                session,
                backtest_run_id=run_obj.id,
                created_by="rev-1",
                provided_token="rev-secret-1",
                version_tag=f"1.0.0-rights-{tag}",
            )
            session.commit()
            val_run = verifier.run_validation(
                session,
                sv.id,
                authenticated_trigger="rev-1",
            )
            checks_list = val_run.results_summary_json.get("checks", [])
            assert isinstance(checks_list, list)
            recon_chk = next(
                c
                for c in checks_list
                if isinstance(c, dict) and c.get("check") == "fees_cash_equity_reconciliation"
            )
            assert recon_chk["passed"] is True

        # 6. SUBSCRIBE with 95% allocation (low remaining cash) caps subscription >= 0 cash
        bt_low_cash = engine.run_backtest(
            session,
            dataset_id=raw_ds.id,
            strategy_id="sma_crossover",
            strategy_params={"fast_period": 3, "slow_period": 6, "allocation_pct": "0.95"},
            initial_capital=Decimal("10000"),
            slippage_bps=Decimal("0"),
            max_participation_rate=Decimal("1.0"),
            adjustment_mode="CA_ADJUSTED",
            ca_eligibility_policy="INCLUDE_UNVERIFIED",
            rights_entitlement_policy="SUBSCRIBE",
        )
        lc_audit_raw = bt_low_cash.assumptions["rights_audit_events"]
        assert isinstance(lc_audit_raw, list) and isinstance(lc_audit_raw[0], dict)
        lc_audit = lc_audit_raw[0]
        assert Decimal(str(lc_audit["subscribed_shares"])) < Decimal(str(lc_audit["entitled_lots"]))
        assert lc_audit["status"] in {"PARTIAL_INSUFFICIENT_CASH", "LAPSED_INSUFFICIENT_CASH"}
        lc_eq_pts = list(
            session.execute(
                select(BacktestEquityPointModel).where(
                    BacktestEquityPointModel.backtest_run_id == bt_low_cash.id
                )
            )
            .scalars()
            .all()
        )
        assert all(p.cash_balance >= Decimal("0") for p in lc_eq_pts)
        assert Decimal(str(bt_low_cash.metrics["reconciliation_diff"])) == Decimal("0")
        _ = PortfolioAccountingService
    finally:
        session.close()


def test_portfolio_ledger_rights_accounting_reconciliation_and_idempotency() -> None:
    """Test PortfolioAccountingService & ExecutionReconciliationService across RIGHTS policies."""
    session, _ = _make_session()
    try:
        from backend.core.domain import ExecutionEnvironment, FeeBreakdown, OrderSide
        from backend.core.exceptions import ConflictError
        from backend.execution.reconciliation import ExecutionReconciliationService
        from backend.portfolio.ledger import PortfolioAccountingService
        from backend.storage.models.orders_and_audit import OrderFillModel, OrderModel

        inst_id, inst_svc = _seed_nse_instrument(session, "PORTCA")
        inst = inst_svc.get_instrument(session, inst_id)
        ledger = PortfolioAccountingService(MarketDataIngestionService(inst_svc))
        recon = ExecutionReconciliationService(
            settings=Settings(_env_file=None, TRADING_MODE="paper", LIVE_TRADING_ENABLED=False)
        )

        acct = ledger.create_account(
            session,
            name="rights-paper-acct",
            base_currency="INR",
            initial_cash=Decimal("10000"),
            reporting_timezone="Asia/Kolkata",
            environment=ExecutionEnvironment.PAPER,
        )
        fill_time = datetime(2026, 2, 2, 10, 0, tzinfo=UTC)
        ord_id = uuid.uuid4()
        fill_id = uuid.uuid4()
        session.add(
            OrderModel(
                id=ord_id,
                account_id=acct.id,
                instrument_id=inst.id,
                paper_session_id=None,
                idempotency_key=f"ord-{ord_id}",
                client_order_id=f"cli-{ord_id}",
                request_hash="a" * 64,
                environment="PAPER",
                strategy_id="manual_test",
                side="BUY",
                order_type="MARKET",
                time_in_force="DAY",
                quantity=Decimal("80"),
                filled_quantity=Decimal("80"),
                status="FILLED",
                fee_schedule_code="ZERO_FEE",
                reserved_cash_amount=Decimal("0"),
                created_at=fill_time,
                updated_at=fill_time,
            )
        )
        session.flush()
        session.add(
            OrderFillModel(
                id=fill_id,
                order_id=ord_id,
                external_fill_id=f"ext-{fill_id}",
                fill_quantity=Decimal("80"),
                fill_price=Decimal("100"),
                reference_price=Decimal("100"),
                slippage_bps=Decimal("0"),
                slippage_cost=Decimal("0"),
                commission=Decimal("0"),
                tax_cost=Decimal("0"),
                exchange_fee=Decimal("0"),
                other_charges=Decimal("0"),
                fee_schedule_code="ZERO_FEE",
                fees_are_estimate=False,
                net_cash_delta=Decimal("-8000"),
                filled_at=fill_time,
            )
        )
        session.flush()
        ledger.apply_fill_settlement(
            session,
            account_id=acct.id,
            instrument=inst,
            order_id=ord_id,
            fill_id=fill_id,
            side=OrderSide.BUY,
            fill_quantity=Decimal("80"),
            fill_price=Decimal("100"),
            fees=FeeBreakdown(
                commission=Decimal("0"),
                slippage_cost=Decimal("0"),
                tax_cost=Decimal("0"),
                exchange_fee=Decimal("0"),
                other_charges=Decimal("0"),
                is_estimate=False,
                schedule_id="ZERO_FEE",
            ),
            order_reserved_remaining=Decimal("0"),
            occurred_at=fill_time,
        )

        # Missing rights_policy rejected
        with pytest.raises(DomainValidationError, match="rights_entitlement_policy"):
            ledger.apply_corporate_action(
                session,
                account_id=acct.id,
                instrument_id=inst.id,
                action_type="RIGHTS",
                ex_date=date(2026, 2, 10),
                ratio=Decimal("0.25"),
                idempotency_key="rights-missing-pol",
            )

        # 1-for-4 rights (ratio=0.25 -> entitled=20) @ S=150 -> cost=3000 > cash 2000!
        with pytest.raises(DomainValidationError, match="Insufficient unreserved cash"):
            ledger.apply_corporate_action(
                session,
                account_id=acct.id,
                instrument_id=inst.id,
                action_type="RIGHTS",
                ex_date=date(2026, 2, 10),
                ratio=Decimal("0.25"),
                rights_policy="SUBSCRIBE",
                subscription_price=Decimal("150"),
                idempotency_key="rights-sub-insuff",
            )
        assert acct.cash_balance == Decimal("2000.00")

        # Partial subscription with allow_partial_subscription=True subscribes 13 @ 150 = 1950
        ca_sub = ledger.apply_corporate_action(
            session,
            account_id=acct.id,
            instrument_id=inst.id,
            action_type="RIGHTS",
            ex_date=date(2026, 2, 10),
            ratio=Decimal("0.25"),
            rights_policy="SUBSCRIBE",
            subscription_price=Decimal("150"),
            allow_partial_subscription=True,
            idempotency_key="rights-sub-partial",
            effective_at=datetime(2026, 2, 10, 4, 0, tzinfo=UTC),
        )
        assert ca_sub.entitled_quantity == Decimal("20")
        assert ca_sub.subscribed_quantity == Decimal("13")
        assert ca_sub.post_action_quantity == Decimal("93")
        assert ca_sub.cash_delta_amount == Decimal("-1950.00")
        assert acct.cash_balance == Decimal("50.00")

        # Replay with identical Idempotency-Key returns existing row idempotently
        ca_sub_replay = ledger.apply_corporate_action(
            session,
            account_id=acct.id,
            instrument_id=inst.id,
            action_type="RIGHTS",
            ex_date=date(2026, 2, 10),
            ratio=Decimal("0.25"),
            rights_policy="SUBSCRIBE",
            subscription_price=Decimal("150"),
            allow_partial_subscription=True,
            idempotency_key="rights-sub-partial",
            effective_at=datetime(2026, 2, 10, 4, 0, tzinfo=UTC),
        )
        assert ca_sub_replay.id == ca_sub.id
        assert acct.cash_balance == Decimal("50.00")

        # Same key with different policy fails closed (IDEMPOTENCY_CONFLICT)
        with pytest.raises(ConflictError, match="Idempotency-Key"):
            ledger.apply_corporate_action(
                session,
                account_id=acct.id,
                instrument_id=inst.id,
                action_type="RIGHTS",
                ex_date=date(2026, 2, 10),
                ratio=Decimal("0.25"),
                rights_policy="IGNORE",
                idempotency_key="rights-sub-partial",
            )

        # Duplicate natural ex_date RIGHTS fails closed
        with pytest.raises(ConflictError, match="Duplicate RIGHTS"):
            ledger.apply_corporate_action(
                session,
                account_id=acct.id,
                instrument_id=inst.id,
                action_type="RIGHTS",
                ex_date=date(2026, 2, 10),
                ratio=Decimal("0.25"),
                rights_policy="IGNORE",
                idempotency_key="rights-sub-dup-date",
            )

        # SELL_ENTITLEMENT on subsequent ex_date (entitled=floor(93*0.25)=23 @ 10 = 230)
        ca_sale = ledger.apply_corporate_action(
            session,
            account_id=acct.id,
            instrument_id=inst.id,
            action_type="RIGHTS",
            ex_date=date(2026, 2, 20),
            ratio=Decimal("0.25"),
            rights_policy="SELL_ENTITLEMENT",
            entitlement_sale_price=Decimal("10"),
            idempotency_key="rights-sell-1",
            effective_at=datetime(2026, 2, 20, 4, 0, tzinfo=UTC),
        )
        assert ca_sale.entitled_quantity == Decimal("23")
        assert ca_sale.applied_cash_amount == Decimal("230.00")
        assert acct.cash_balance == Decimal("280.00")

        # EXPIRE on another ex_date -> zero cash/share impact
        ca_exp = ledger.apply_corporate_action(
            session,
            account_id=acct.id,
            instrument_id=inst.id,
            action_type="RIGHTS",
            ex_date=date(2026, 2, 25),
            ratio=Decimal("0.25"),
            rights_policy="EXPIRE",
            idempotency_key="rights-exp-1",
            effective_at=datetime(2026, 2, 25, 4, 0, tzinfo=UTC),
        )
        assert ca_exp.post_action_quantity == Decimal("93")
        assert ca_exp.applied_cash_amount == Decimal("0")
        assert acct.cash_balance == Decimal("280.00")

        # Trial balance + full portfolio reconciliation report ZERO discrepancies
        from backend.storage.models.portfolio import JournalEntryModel

        journal_entries = (
            session.execute(
                select(JournalEntryModel).where(JournalEntryModel.account_id == acct.id)
            )
            .scalars()
            .all()
        )
        assert journal_entries
        assert all(len(je.reference_type) <= 32 for je in journal_entries)
        tb = ledger.verify_trial_balance(session, acct.id)
        assert tb.is_balanced is True
        rec_report = recon.reconcile_account(session, account_id=acct.id, persist=False)
        assert rec_report.discrepancy_count == 0, rec_report.discrepancies
    finally:
        session.close()
