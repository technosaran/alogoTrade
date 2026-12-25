"""Phase 5.5.3 tests: independent MC, Bootstrap, DSR/PBO, Portfolio, & API separation."""

from collections.abc import Generator
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
import math
from pathlib import Path
from typing import Any
import uuid
from zoneinfo import ZoneInfo

import numpy as np
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from backend.backtesting.engine import BacktestingEngine
from backend.core.config import Settings
from backend.core.domain import AssetClass, MarketRegion
from backend.core.exceptions import ConflictError
from backend.execution.fees import FeeScheduleService
from backend.governance.eligibility import EligibilityPolicyConfig
from backend.governance.service import PromotionGovernanceService
from backend.market_data.calendars import MarketCalendarService
from backend.market_data.datasets import HistoricalDatasetService
from backend.market_data.instruments import InstrumentService
from backend.portfolio.ledger import PortfolioAccountingService
from backend.research.optimizer import ParameterAxisSpec, StrategyOptimizationService
from backend.research.portfolio_research import PortfolioResearchService
from backend.research.robustness import RobustnessAnalysisService
from backend.risk.policies import RiskPolicyService
from backend.storage.base import Base
from backend.storage.models.research import HistoricalDatasetModel
from backend.validation.reference_verifier import MACHINE_VALIDATOR_IDENTITY
from tests.reference.quant_reference import (
    build_phase553_hand_calculated_fixtures,
    reference_circular_block_resample,
)


@pytest.fixture()
def p553_db(tmp_path: Path) -> Generator[tuple[sessionmaker[Session], Session], None, None]:
    """Isolated file-backed SQLite database for Phase 5.5.3 verification tests."""
    db_file = tmp_path / "phase5_5_3.db"
    engine = create_engine(
        f"sqlite+pysqlite:///{db_file}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    sess = factory()
    try:
        MarketCalendarService().seed_defaults(sess)
        FeeScheduleService().seed_defaults(sess)
        pol = RiskPolicyService().seed_default_policy(sess)
        pol.enforce_market_hours = False
        sess.commit()
        yield factory, sess
    finally:
        sess.close()
        engine.dispose()


def _seed_market_and_backtests(
    sess: Session, settings: Settings
) -> tuple[HistoricalDatasetModel, Any, Any]:
    cal_svc = MarketCalendarService()
    inst1 = InstrumentService().register_instrument(
        sess,
        symbol="P553A",
        exchange="NSE",
        region=MarketRegion.INDIA,
        asset_class=AssetClass.EQUITY,
        currency="INR",
        tick_size=Decimal("0.05"),
        lot_size=Decimal("1"),
        calendar_code="NSE_CASH",
    )
    ist = ZoneInfo("Asia/Kolkata")
    rng = np.random.default_rng(5530)
    lines = ["timestamp,open,high,low,close,volume"]
    cur = datetime(2026, 1, 2, tzinfo=UTC)
    px = 1000.0
    written = 0
    while written < 100:
        probe_utc = datetime.combine(cur.date(), time(10, 30), tzinfo=ist).astimezone(UTC)
        if cal_svc.evaluate_session(sess, "NSE_CASH", probe_utc).is_open:
            r = 0.0006 + (math.sin(written * 0.4) * 0.022) + float(rng.normal(0.0, 0.011))
            op = max(10.0, px)
            cl = max(10.0, round(op * (1.0 + r), 2))
            hi = round(max(op, cl) * 1.008, 2)
            lo = round(min(op, cl) * 0.992, 2)
            lines.append(f"{cur.date().isoformat()},{op:.2f},{hi:.2f},{lo:.2f},{cl:.2f},50000")
            px = cl
            written += 1
        cur += timedelta(days=1)

    ds = HistoricalDatasetService().import_csv_dataset(
        sess,
        instrument_id=inst1.id,
        timeframe="1d",
        csv_text="\n".join(lines),
        source="synthetic_p553",
        license_note="Synthetic Phase 5.5.3 fixture only.",
    )
    bt_eng = BacktestingEngine(settings=settings)
    bt1 = bt_eng.run_backtest(
        sess,
        dataset_id=ds.dataset.id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 5},
        initial_capital=Decimal("100000.00"),
        slippage_bps=Decimal("5"),
    )
    bt2 = bt_eng.run_backtest(
        sess,
        dataset_id=ds.dataset.id,
        strategy_id="ema_crossover",
        strategy_params={"fast_period": 3, "slow_period": 8},
        initial_capital=Decimal("100000.00"),
        slippage_bps=Decimal("5"),
    )
    sess.commit()
    return ds.dataset, bt1, bt2


def test_phase553_hand_calculated_fixtures_and_full_reproduction(
    p553_db: tuple[sessionmaker[Session], Session],
) -> None:
    """Verify hand-calculated fixtures plus full Optimization -> PBO/DSR -> MC/BS -> Portfolio."""
    factory, sess = p553_db
    fixtures = build_phase553_hand_calculated_fixtures()

    # 1. Cross-check fixed hand-calculated unavailable & CSCV zero-variance fixtures
    unavail = fixtures["unavailable_cases"]
    assert unavail["expected_zero_var_dsr"] is None
    assert unavail["expected_short_dsr"] is None
    assert unavail["expected_all_zero_pbo"] is None
    dsr_pbo_fix = fixtures["dsr_pbo"]
    assert dsr_pbo_fix["expected_pbo"] is not None
    assert 0.0 <= float(str(dsr_pbo_fix["expected_pbo"])) <= 1.0
    assert dsr_pbo_fix["expected_dsr"] is not None
    port_fix = fixtures["portfolio"]
    rc_arr = port_fix["expected_rc_pct"]
    assert isinstance(rc_arr, np.ndarray)
    assert abs(float(np.sum(rc_arr)) - 100.0) < 1e-6

    # Verify independent circular resample matches exact same generator
    blk_samp = reference_circular_block_resample(
        [10.0, 20.0, 30.0, 40.0], num_draws=3, block_size=2, seed=99
    )
    assert blk_samp.shape == (3, 4)

    # 2. Run full persisted Phase 5 optimization, overfitting (with CSCV source matrix),
    # block Monte Carlo, block Bootstrap, and Risk Parity Portfolio -> validate independently
    token = "super-secret-p553-token"
    settings = Settings(
        _env_file=None,
        TRADING_MODE="paper",
        LIVE_TRADING_ENABLED=False,
        PROMOTION_AUTHORIZED_REVIEWERS=["saran"],
        PROMOTION_REVIEWER_TOKEN=token,
        PROMOTION_REVIEWER_ROLES={"saran": ["PORTFOLIO_MANAGER"]},
    )
    ds_obj, bt1, bt2 = _seed_market_and_backtests(sess, settings)

    opt_exp, _ = StrategyOptimizationService(settings=settings).run_optimization(
        sess,
        name="OPT-553",
        dataset_id=ds_obj.id,
        strategy_id="sma_crossover",
        search_method="GRID",
        axes=[
            ParameterAxisSpec(name="fast_period", values=(2, 3)),
            ParameterAxisSpec(name="slow_period", values=(5, 7)),
        ],
        train_ratio=Decimal("0.50"),
        val_ratio=Decimal("0.25"),
        oos_ratio=Decimal("0.25"),
        warmup_bars=3,
        session_factory=factory,
    )
    rob_svc = RobustnessAnalysisService(settings=settings)
    mc_exp, _ = rob_svc.run_monte_carlo(
        sess,
        name="MC-Block-553",
        backtest_run_id=bt1.id,
        simulations=120,
        random_seed=77,
        block_size=3,
        resample_mode="BOTH",
    )
    bs_exp, _ = rob_svc.run_bootstrap(
        sess,
        name="BS-Block-553",
        backtest_run_id=bt1.id,
        resamples=200,
        confidence_level=Decimal("0.95"),
        block_size=3,
        random_seed=77,
    )
    ov_exp, ov_rob = rob_svc.run_overfitting_diagnostics(
        sess,
        name="OV-Opt-553",
        backtest_run_id=bt1.id,
        source_experiment_id=opt_exp.id,
        cscv_partitions=4,
    )
    assert "cscv_source_matrix" in ov_rob.assumptions_json
    pbo_blk = ov_rob.results_json.get("pbo_analysis")
    assert isinstance(pbo_blk, dict) and pbo_blk.get("status") == "COMPUTED"

    pr_exp, _ = PortfolioResearchService(settings=settings).run_portfolio_research(
        sess,
        name="PR-553",
        backtest_run_ids=[bt1.id, bt2.id],
        optimization_method="RISK_PARITY",
        estimation_ratio=Decimal("0.60"),
    )
    acct = PortfolioAccountingService().create_account(
        sess, name="P553PaperAcct", base_currency="INR", initial_cash=Decimal("250000.00")
    )
    sess.commit()

    gov = PromotionGovernanceService(settings=settings)
    sv, promo = gov.create_strategy_version(
        sess,
        backtest_run_id=bt1.id,
        created_by="saran",
        monte_carlo_experiment_id=mc_exp.id,
        bootstrap_experiment_id=bs_exp.id,
        overfitting_experiment_id=ov_exp.id,
        portfolio_experiment_id=pr_exp.id,
    )

    # Machine validation never trusts unauthenticated client actor claim
    vr = gov.run_independent_validation(sess, sv.id, actor="spoof_validator_claim")
    assert vr.validation_status == "PASSED"
    assert vr.failed_check_count == 0
    assert vr.validated_by == MACHINE_VALIDATOR_IDENTITY
    exec_ctx = vr.results_summary_json.get("execution_context")
    assert isinstance(exec_ctx, dict)
    assert exec_ctx["execution_mode"] == "MACHINE_AUTOMATED_REFERENCE_VERIFIER"
    assert exec_ctx["trigger_authenticated"] is False
    assert exec_ctx["untrusted_client_actor_claim"] == "spoof_validator_claim"

    raw_vr_checks = vr.results_summary_json.get("checks")
    assert isinstance(raw_vr_checks, list)
    chk_map = {str(c["check"]): c["passed"] for c in raw_vr_checks if isinstance(c, dict)}
    assert chk_map["monte_carlo_verification"] is True
    assert chk_map["bootstrap_verification"] is True
    assert chk_map["overfitting_dsr_pbo_verification"] is True
    assert chk_map["portfolio_math_verification"] is True

    # Mandatory portfolio gate passes when portfolio_experiment_id is linked & validated
    promo_ev, _ = gov.evaluate_eligibility(
        sess,
        promo.id,
        policy=EligibilityPolicyConfig(
            require_walk_forward=False,
            require_verified_calendar=False,
            require_portfolio_research=True,
            min_trades_count=1,
        ),
        actor="untrusted_eval_claim",
    )
    assert promo_ev.current_state == "ELIGIBLE_FOR_REVIEW"

    _, snap = gov.review_promotion(
        sess,
        promo.id,
        decision="APPROVED",
        provided_token=token,
        account_id=acct.id,
        starting_paper_capital=Decimal("100000.00"),
        approval_notes="Full independent reproduction verified",
        override_warnings=True,
    )
    assert snap is not None


def test_phase553_rejects_fabricated_mc_bs_pbo_and_skipped_portfolio(
    p553_db: tuple[sessionmaker[Session], Session],
) -> None:
    """Reject tampered MC quantiles, Bootstrap CIs, fabricated PBO, & skipped portfolio checks."""
    _, sess = p553_db
    token = "super-secret-p553-token"
    settings = Settings(
        _env_file=None,
        TRADING_MODE="paper",
        LIVE_TRADING_ENABLED=False,
        PROMOTION_AUTHORIZED_REVIEWERS=["saran"],
        PROMOTION_REVIEWER_TOKEN=token,
        PROMOTION_REVIEWER_ROLES={"saran": ["PORTFOLIO_MANAGER"]},
    )
    _, bt1, bt2 = _seed_market_and_backtests(sess, settings)
    rob_svc = RobustnessAnalysisService(settings=settings)
    gov = PromotionGovernanceService(settings=settings)

    mc_exp, mc_rob = rob_svc.run_monte_carlo(
        sess,
        name="MC-Tamper",
        backtest_run_id=bt1.id,
        simulations=100,
        random_seed=42,
        resample_mode="BOTH",
    )
    bs_exp, bs_rob = rob_svc.run_bootstrap(
        sess,
        name="BS-Tamper",
        backtest_run_id=bt1.id,
        resamples=150,
        random_seed=42,
    )
    ov_exp, ov_rob = rob_svc.run_overfitting_diagnostics(
        sess,
        name="OV-Tamper",
        backtest_run_id=bt1.id,
        num_trials_tested=5,
    )
    sess.commit()

    # 1. Tamper Monte Carlo median return (still respects ordering p25 <= p50 <= p75!)
    res_mc = dict(mc_rob.results_json)
    raw_ret_sim = res_mc["return_simulation"]
    assert isinstance(raw_ret_sim, dict)
    ret_sim = dict(raw_ret_sim)
    raw_ret_dist = ret_sim["return_pct_distribution"]
    assert isinstance(raw_ret_dist, dict)
    ret_dist = dict(raw_ret_dist)
    ret_dist["p50"] = str(Decimal(str(ret_dist["p50"])) + Decimal("1.50"))
    ret_sim["return_pct_distribution"] = ret_dist
    res_mc["return_simulation"] = ret_sim
    mc_rob.results_json = res_mc

    # 2. Tamper Bootstrap upper CI (still satisfies ci_low <= ci_high!)
    res_bs = dict(bs_rob.results_json)
    raw_cis = res_bs["confidence_intervals"]
    assert isinstance(raw_cis, dict)
    cis = dict(raw_cis)
    raw_m_ret = cis["mean_bar_return_pct"]
    assert isinstance(raw_m_ret, dict)
    m_ret = dict(raw_m_ret)
    m_ret["ci_high"] = str(Decimal(str(m_ret["ci_high"])) + Decimal("0.50"))
    cis["mean_bar_return_pct"] = m_ret
    res_bs["confidence_intervals"] = cis
    bs_rob.results_json = res_bs

    # 3. Fabricate COMPUTED PBO without reproducible source matrix
    res_ov = dict(ov_rob.results_json)
    res_ov["pbo_analysis"] = {"status": "COMPUTED", "pbo": "0.12"}
    ov_rob.results_json = res_ov
    sess.flush()

    sv_tampered, _ = gov.create_strategy_version(
        sess,
        backtest_run_id=bt1.id,
        monte_carlo_experiment_id=mc_exp.id,
        bootstrap_experiment_id=bs_exp.id,
        overfitting_experiment_id=ov_exp.id,
    )
    vr_fail = gov.run_independent_validation(sess, sv_tampered.id)
    assert vr_fail.validation_status == "FAILED"
    assert vr_fail.failed_check_count == 3
    raw_fail_checks = vr_fail.results_summary_json.get("checks")
    assert isinstance(raw_fail_checks, list)
    fail_map = {str(c["check"]): c["passed"] for c in raw_fail_checks if isinstance(c, dict)}
    assert fail_map["monte_carlo_verification"] is False
    assert fail_map["bootstrap_verification"] is False
    assert fail_map["overfitting_dsr_pbo_verification"] is False

    # 4. Require portfolio research when NO portfolio_experiment_id is linked -> BLOCKED
    sv_noport, promo_noport = gov.create_strategy_version(sess, backtest_run_id=bt1.id)
    assert gov.run_independent_validation(sess, sv_noport.id).validation_status == "PASSED"
    promo_blk, rep_blk = gov.evaluate_eligibility(
        sess,
        promo_noport.id,
        policy=EligibilityPolicyConfig(
            require_walk_forward=False,
            require_verified_calendar=False,
            require_portfolio_research=True,
            min_trades_count=1,
        ),
    )
    assert promo_blk.current_state == "RESEARCH_REJECTED"
    blk_list = rep_blk.get("blockers")
    assert isinstance(blk_list, list) and any("portfolio" in str(b).lower() for b in blk_list)
    acct = PortfolioAccountingService().create_account(
        sess, name="P553BlockAcct", base_currency="INR", initial_cash=Decimal("100000.00")
    )
    with pytest.raises(ConflictError):
        gov.review_promotion(
            sess,
            promo_noport.id,
            decision="APPROVED",
            provided_token=token,
            account_id=acct.id,
            starting_paper_capital=Decimal("50000.00"),
            override_warnings=True,
        )

    # 5. Tamper ValidationRunModel validated_by from machine to fake user -> rejected
    latest_vr = gov.list_validations(sess, strategy_version_id=sv_noport.id)[0]
    sv_spoof, promo_spoof = gov.create_strategy_version(sess, backtest_run_id=bt2.id)
    vr_spoof = type(latest_vr)(
        strategy_version_id=sv_spoof.id,
        strategy_id=sv_spoof.strategy_id,
        version_number=sv_spoof.version_number,
        config_hash_sha256=sv_spoof.config_hash_sha256,
        backtest_run_id=bt2.id,
        dataset_id=sv_spoof.dataset_id,
        dataset_checksum_sha256=sv_spoof.dataset_checksum_sha256,
        quant_engine_version=bt2.engine_version,
        reference_validation_version=latest_vr.reference_validation_version,
        test_suite_id=latest_vr.test_suite_id,
        tolerance_profile_json=dict(latest_vr.tolerance_profile_json),
        validation_status="PASSED",
        failed_check_count=0,
        total_check_count=latest_vr.total_check_count,
        results_summary_json=dict(latest_vr.results_summary_json),
        validated_by="human_spoof",
        validation_timestamp=datetime.now(UTC),
    )
    sess.add(vr_spoof)
    sess.flush()
    p_sp_res, rep_sp = gov.evaluate_eligibility(
        sess,
        promo_spoof.id,
        policy=EligibilityPolicyConfig(
            require_walk_forward=False, require_verified_calendar=False, min_trades_count=1
        ),
    )
    assert p_sp_res.current_state == "RESEARCH_REJECTED"
    sp_blk = rep_sp.get("blockers")
    assert isinstance(sp_blk, list) and any("machine verifier" in str(b) for b in sp_blk)


def test_phase553_state_machine_distinctions_and_eligibility_failures(
    p553_db: tuple[sessionmaker[Session], Session],
) -> None:
    """Verify DRAFT/NOT_EVALUATED vs RESEARCH_REJECTED/BLOCKED vs ELIGIBLE vs PAPER_REJECTED."""
    _, sess = p553_db
    token = "super-secret-p553-token"
    settings = Settings(
        _env_file=None,
        TRADING_MODE="paper",
        LIVE_TRADING_ENABLED=False,
        PROMOTION_AUTHORIZED_REVIEWERS=["saran"],
        PROMOTION_REVIEWER_TOKEN=token,
        PROMOTION_REVIEWER_ROLES={"saran": ["PORTFOLIO_MANAGER"]},
    )
    _, bt1, bt2 = _seed_market_and_backtests(sess, settings)
    gov = PromotionGovernanceService(settings=settings)
    acct = PortfolioAccountingService().create_account(
        sess, name="P553StateAcct", base_currency="INR", initial_cash=Decimal("100000.00")
    )
    sess.commit()

    # 1. Not evaluated / not yet eligible -> DRAFT + NOT_EVALUATED; approval rejected
    sv_unval, promo_unval = gov.create_strategy_version(
        sess, backtest_run_id=bt1.id, created_by="saran"
    )
    assert promo_unval.current_state == "DRAFT"
    assert promo_unval.eligibility_status == "NOT_EVALUATED"
    with pytest.raises(ConflictError):
        gov.review_promotion(
            sess,
            promo_unval.id,
            decision="APPROVED",
            provided_token=token,
            account_id=acct.id,
            starting_paper_capital=Decimal("50000.00"),
        )

    # 2. Failed independent validation -> RESEARCH_REJECTED + BLOCKED
    sv_fv, promo_fv = gov.create_strategy_version(sess, backtest_run_id=bt1.id, created_by="saran")
    ref_val = gov.run_independent_validation(sess, sv_unval.id)
    bad_val = type(ref_val)(
        strategy_version_id=sv_fv.id,
        strategy_id=sv_fv.strategy_id,
        version_number=sv_fv.version_number,
        config_hash_sha256=sv_fv.config_hash_sha256,
        backtest_run_id=bt1.id,
        dataset_id=sv_fv.dataset_id,
        dataset_checksum_sha256=sv_fv.dataset_checksum_sha256,
        quant_engine_version=bt1.engine_version,
        reference_validation_version=ref_val.reference_validation_version,
        test_suite_id=ref_val.test_suite_id,
        tolerance_profile_json=dict(ref_val.tolerance_profile_json),
        validation_status="FAILED",
        failed_check_count=1,
        total_check_count=ref_val.total_check_count,
        results_summary_json=dict(ref_val.results_summary_json),
        failure_reason="Injected independent verification failure",
        validated_by=MACHINE_VALIDATOR_IDENTITY,
        validation_timestamp=datetime.now(UTC),
    )
    sess.add(bad_val)
    sess.flush()
    p_failed_val, rep_fv = gov.evaluate_eligibility(
        sess,
        promo_fv.id,
        policy=EligibilityPolicyConfig(
            require_walk_forward=False, require_verified_calendar=False, min_trades_count=1
        ),
    )
    assert p_failed_val.current_state == "RESEARCH_REJECTED"
    assert p_failed_val.eligibility_status == "BLOCKED"
    fv_blk = rep_fv.get("blockers")
    assert isinstance(fv_blk, list) and any(
        "independent_validation_status" in str(b) for b in fv_blk
    )

    # 3. Missing portfolio evidence when require_portfolio_research=True -> RESEARCH_REJECTED
    p_no_port, rep_np = gov.evaluate_eligibility(
        sess,
        promo_unval.id,
        policy=EligibilityPolicyConfig(
            require_walk_forward=False,
            require_verified_calendar=False,
            require_portfolio_research=True,
            min_trades_count=1,
        ),
    )
    assert p_no_port.current_state == "RESEARCH_REJECTED"
    assert p_no_port.eligibility_status == "BLOCKED"
    np_blk = rep_np.get("blockers")
    assert isinstance(np_blk, list) and any("portfolio" in str(b).lower() for b in np_blk)

    # 4. Insufficient sample size -> RESEARCH_REJECTED + [sample_size] blocker
    p_small_sample, rep_ss = gov.evaluate_eligibility(
        sess,
        promo_unval.id,
        policy=EligibilityPolicyConfig(
            require_walk_forward=False,
            require_verified_calendar=False,
            min_sample_bars=500,
            min_trades_count=1,
        ),
    )
    assert p_small_sample.current_state == "RESEARCH_REJECTED"
    assert p_small_sample.eligibility_status == "BLOCKED"
    ss_blk = rep_ss.get("blockers")
    assert isinstance(ss_blk, list) and any("[sample_size]" in str(b) for b in ss_blk)

    # 5. Ordinary eligibility failure (tight Sharpe floor) -> RESEARCH_REJECTED + BLOCKED
    p_ord_fail, rep_of = gov.evaluate_eligibility(
        sess,
        promo_unval.id,
        policy=EligibilityPolicyConfig(
            require_walk_forward=False,
            require_verified_calendar=False,
            min_sample_bars=50,
            min_sharpe_ratio=Decimal("25.0"),
            min_trades_count=1,
        ),
    )
    assert p_ord_fail.current_state == "RESEARCH_REJECTED"
    assert p_ord_fail.eligibility_status == "BLOCKED"
    of_blk = rep_of.get("blockers")
    assert isinstance(of_blk, list) and any("sharpe" in str(b).lower() for b in of_blk)

    # 6. Re-evaluate under valid policy -> ELIGIBLE_FOR_REVIEW; human reject -> PAPER_REJECTED
    p_elig, _ = gov.evaluate_eligibility(
        sess,
        promo_unval.id,
        policy=EligibilityPolicyConfig(
            require_walk_forward=False,
            require_verified_calendar=False,
            min_sample_bars=50,
            min_trades_count=1,
        ),
    )
    assert p_elig.current_state == "ELIGIBLE_FOR_REVIEW"
    assert p_elig.eligibility_status in {"ELIGIBLE", "REVIEW_REQUIRED"}

    sv_hr, promo_hr = gov.create_strategy_version(sess, backtest_run_id=bt2.id, created_by="saran")
    assert gov.run_independent_validation(sess, sv_hr.id).validation_status == "PASSED"
    gov.evaluate_eligibility(
        sess,
        promo_hr.id,
        policy=EligibilityPolicyConfig(
            require_walk_forward=False,
            require_verified_calendar=False,
            min_sample_bars=50,
            min_trades_count=1,
        ),
    )
    promo_human_rej, snap_rej = gov.review_promotion(
        sess,
        promo_hr.id,
        decision="REJECTED",
        provided_token=token,
        rejection_reason="Human reviewer rejected excessive turnover.",
    )
    assert snap_rej is None
    assert promo_human_rej.current_state == "PAPER_REJECTED"
    assert promo_human_rej.current_state != p_ord_fail.current_state


def test_phase553_2_closes_portfolio_verification_bypass(
    p553_db: tuple[sessionmaker[Session], Session],
) -> None:
    """Reject missing/wrong/duplicate/bad backtest_run_ids, missing matrix cells, & forged RCs."""
    from backend.storage.models.phase5_research import (
        PortfolioResearchRunModel,
        ResearchExperimentModel,
    )
    from backend.validation.reference_verifier import IndependentValidationService

    _, sess = p553_db
    settings = Settings(_env_file=None, TRADING_MODE="paper", LIVE_TRADING_ENABLED=False)
    _, bt1, bt2 = _seed_market_and_backtests(sess, settings)
    pr_exp, pr_run = PortfolioResearchService(settings=settings).run_portfolio_research(
        sess,
        name="PR-Bypass-Check",
        backtest_run_ids=[bt1.id, bt2.id],
        optimization_method="RISK_PARITY",
        estimation_ratio=Decimal("0.60"),
    )
    sess.commit()

    gov = PromotionGovernanceService(settings=settings)
    sv, _ = gov.create_strategy_version(
        sess,
        backtest_run_id=bt1.id,
        created_by="saran",
        portfolio_experiment_id=pr_exp.id,
    )
    verifier = IndependentValidationService()

    # Baseline passes
    ok0, msg0 = verifier._verify_portfolio(session=sess, pr_exp=pr_exp, pr_run=pr_run, sv=sv)
    assert ok0 is True, msg0

    orig_cfg = dict(pr_exp.config_json)
    assert isinstance(pr_run.covariance_matrix_json, dict)
    assert isinstance(pr_run.correlation_matrix_json, dict)
    orig_cov = {k: dict(v) for k, v in pr_run.covariance_matrix_json.items() if isinstance(v, dict)}
    orig_corr = {
        k: dict(v) for k, v in pr_run.correlation_matrix_json.items() if isinstance(v, dict)
    }
    orig_rc = dict(pr_run.risk_contributions_json)
    labels = list(pr_run.weights_json.keys())

    # 1. Missing backtest_run_ids must fail closed
    pr_exp.config_json = {k: v for k, v in orig_cfg.items() if k != "backtest_run_ids"}
    sess.flush()
    ok1, msg1 = verifier._verify_portfolio(session=sess, pr_exp=pr_exp, pr_run=pr_run, sv=sv)
    assert ok1 is False and "backtest_run_ids" in msg1

    # Also test end-to-end validation persistence marks FAILED
    vr_bypass = gov.run_independent_validation(sess, sv.id)
    assert vr_bypass.validation_status == "FAILED"
    assert vr_bypass.failed_check_count >= 1

    # 2. Wrong number of backtest_run_ids
    pr_exp.config_json = {**orig_cfg, "backtest_run_ids": [str(bt1.id)]}
    sess.flush()
    ok2, _ = verifier._verify_portfolio(session=sess, pr_exp=pr_exp, pr_run=pr_run, sv=sv)
    assert ok2 is False

    # 3a. Duplicate backtest_run_ids
    pr_exp.config_json = {**orig_cfg, "backtest_run_ids": [str(bt1.id), str(bt1.id)]}
    sess.flush()
    ok3a, msg3a = verifier._verify_portfolio(session=sess, pr_exp=pr_exp, pr_run=pr_run, sv=sv)
    assert ok3a is False and "duplicate" in msg3a.lower()

    # 3b. Malformed/invalid UUID in backtest_run_ids
    pr_exp.config_json = {**orig_cfg, "backtest_run_ids": [str(bt1.id), "not-a-uuid"]}
    sess.flush()
    ok3b, _ = verifier._verify_portfolio(session=sess, pr_exp=pr_exp, pr_run=pr_run, sv=sv)
    assert ok3b is False

    # 4a. Missing referenced backtest ID
    pr_exp.config_json = {**orig_cfg, "backtest_run_ids": [str(bt1.id), str(uuid.uuid4())]}
    sess.flush()
    ok4, msg4 = verifier._verify_portfolio(session=sess, pr_exp=pr_exp, pr_run=pr_run, sv=sv)
    assert ok4 is False and "missing" in msg4.lower()

    # 4b. Referenced backtest with missing equity curve (< 2 points)
    from backend.storage.models.research import BacktestRunModel

    bt_no_eq = BacktestRunModel(
        dataset_id=bt2.dataset_id,
        dataset_version=bt2.dataset_version,
        dataset_checksum_sha256=bt2.dataset_checksum_sha256,
        instrument_id=bt2.instrument_id,
        timeframe=bt2.timeframe,
        strategy_id=bt2.strategy_id,
        strategy_version=bt2.strategy_version,
        strategy_params=dict(bt2.strategy_params),
        initial_capital=bt2.initial_capital,
        final_equity=bt2.final_equity,
        fee_schedule_code=bt2.fee_schedule_code,
        fee_schedule_snapshot=dict(bt2.fee_schedule_snapshot),
        slippage_bps=bt2.slippage_bps,
        volume_impact_bps=bt2.volume_impact_bps,
        max_participation_rate=bt2.max_participation_rate,
        session_minutes_per_day=bt2.session_minutes_per_day,
        risk_config=dict(bt2.risk_config),
        assumptions=dict(bt2.assumptions),
        metrics=dict(bt2.metrics),
        gap_policy=bt2.gap_policy,
        execution_model=bt2.execution_model,
        risk_free_rate=bt2.risk_free_rate,
        finished_with_open_position=bt2.finished_with_open_position,
        engine_version=bt2.engine_version,
        start_timestamp=bt2.start_timestamp,
        end_timestamp=bt2.end_timestamp,
        status="SUCCEEDED",
    )
    sess.add(bt_no_eq)
    sess.flush()
    pr_exp.config_json = {**orig_cfg, "backtest_run_ids": [str(bt1.id), str(bt_no_eq.id)]}
    sess.flush()
    ok4b, msg4b = verifier._verify_portfolio(session=sess, pr_exp=pr_exp, pr_run=pr_run, sv=sv)
    assert ok4b is False and "equity" in msg4b.lower()

    # 4c. Referenced backtest with tampered dataset checksum mismatch
    bt_bad_cs = BacktestRunModel(
        dataset_id=bt2.dataset_id,
        dataset_version=bt2.dataset_version,
        dataset_checksum_sha256="0" * 64,
        instrument_id=bt2.instrument_id,
        timeframe=bt2.timeframe,
        strategy_id=bt2.strategy_id,
        strategy_version=bt2.strategy_version,
        strategy_params=dict(bt2.strategy_params),
        initial_capital=bt2.initial_capital,
        final_equity=bt2.final_equity,
        fee_schedule_code=bt2.fee_schedule_code,
        fee_schedule_snapshot=dict(bt2.fee_schedule_snapshot),
        slippage_bps=bt2.slippage_bps,
        volume_impact_bps=bt2.volume_impact_bps,
        max_participation_rate=bt2.max_participation_rate,
        session_minutes_per_day=bt2.session_minutes_per_day,
        risk_config=dict(bt2.risk_config),
        assumptions=dict(bt2.assumptions),
        metrics=dict(bt2.metrics),
        gap_policy=bt2.gap_policy,
        execution_model=bt2.execution_model,
        risk_free_rate=bt2.risk_free_rate,
        finished_with_open_position=bt2.finished_with_open_position,
        engine_version=bt2.engine_version,
        start_timestamp=bt2.start_timestamp,
        end_timestamp=bt2.end_timestamp,
        status="SUCCEEDED",
    )
    sess.add(bt_bad_cs)
    sess.flush()
    pr_exp.config_json = {**orig_cfg, "backtest_run_ids": [str(bt1.id), str(bt_bad_cs.id)]}
    sess.flush()
    ok4c, msg4c = verifier._verify_portfolio(session=sess, pr_exp=pr_exp, pr_run=pr_run, sv=sv)
    assert ok4c is False and "dataset" in msg4c.lower()

    # Restore valid config_json before testing matrices
    pr_exp.config_json = dict(orig_cfg)

    # 5a. Missing covariance cell (previously silently substituted 0.0)
    bad_cov_row = dict(orig_cov[labels[0]])
    bad_cov_row.pop(labels[1])
    bad_cov: dict[str, object] = {k: dict(v) for k, v in orig_cov.items()}
    bad_cov[labels[0]] = bad_cov_row
    pr_run.covariance_matrix_json = bad_cov
    sess.flush()
    ok5a, msg5a = verifier._verify_portfolio(session=sess, pr_exp=pr_exp, pr_run=pr_run, sv=sv)
    assert ok5a is False and "missing" in msg5a.lower()
    pr_run.covariance_matrix_json = {k: dict(v) for k, v in orig_cov.items()}

    # 5b. Missing correlation entry
    bad_corr_row = dict(orig_corr[labels[1]])
    bad_corr_row.pop(labels[0])
    bad_corr: dict[str, object] = {k: dict(v) for k, v in orig_corr.items()}
    bad_corr[labels[1]] = bad_corr_row
    pr_run.correlation_matrix_json = bad_corr
    sess.flush()
    ok5b, _ = verifier._verify_portfolio(session=sess, pr_exp=pr_exp, pr_run=pr_run, sv=sv)
    assert ok5b is False
    pr_run.correlation_matrix_json = {k: dict(v) for k, v in orig_corr.items()}

    # 6. Fabricated risk contributions (still sum to 100%, but disagree with covariance)
    pr_run.risk_contributions_json = {labels[0]: "99.00000000", labels[1]: "1.00000000"}
    sess.flush()
    ok6, msg6 = verifier._verify_portfolio(session=sess, pr_exp=pr_exp, pr_run=pr_run, sv=sv)
    assert ok6 is False and "risk contributions" in msg6.lower()
    pr_run.risk_contributions_json = dict(orig_rc)

    # 7. Forged aligned_observations / join mismatch is rejected
    orig_cons = dict(pr_run.constraints_json)
    pr_run.constraints_json = {**orig_cons, "aligned_observations": 999}
    sess.flush()
    ok7, msg7 = verifier._verify_portfolio(session=sess, pr_exp=pr_exp, pr_run=pr_run, sv=sv)
    assert ok7 is False and "aligned_observations" in msg7
    pr_run.constraints_json = orig_cons
    sess.flush()

    # Restored valid state passes again (use stored objects directly)
    assert isinstance(pr_exp, ResearchExperimentModel) and isinstance(
        pr_run, PortfolioResearchRunModel
    )
    ok_restored, _ = verifier._verify_portfolio(session=sess, pr_exp=pr_exp, pr_run=pr_run, sv=sv)
    assert ok_restored is True


def test_phase553_2_fx_mixed_currency_portfolio_passes_validation(
    p553_db: tuple[sessionmaker[Session], Session],
) -> None:
    """Mixed-currency USD+INR portfolio with persisted USD/INR FX dataset passes validation."""
    settings = Settings(_env_file=None, TRADING_MODE="paper", LIVE_TRADING_ENABLED=False)
    cal_svc = MarketCalendarService()
    inst_svc = InstrumentService()
    ds_svc = HistoricalDatasetService()

    _, sess = p553_db
    inst_inr = inst_svc.register_instrument(
        sess,
        symbol="FXP_INR",
        exchange="NSE",
        region=MarketRegion.INDIA,
        asset_class=AssetClass.EQUITY,
        currency="INR",
        tick_size=Decimal("0.05"),
        lot_size=Decimal("1"),
        calendar_code="NSE_CASH",
    )
    inst_usd = inst_svc.register_instrument(
        sess,
        symbol="FXP_USD",
        exchange="NSE",
        region=MarketRegion.GLOBAL,
        asset_class=AssetClass.EQUITY,
        currency="USD",
        tick_size=Decimal("0.01"),
        lot_size=Decimal("1"),
        calendar_code="NSE_CASH",
    )
    inst_fx = inst_svc.register_instrument(
        sess,
        symbol="USD/INR",
        exchange="NSE",
        region=MarketRegion.INDIA,
        asset_class=AssetClass.FX,
        currency="INR",
        base_currency="USD",
        quote_currency="INR",
        tick_size=Decimal("0.0001"),
        lot_size=Decimal("1"),
        calendar_code="NSE_CASH",
    )

    ist = ZoneInfo("Asia/Kolkata")
    lines_inr = ["timestamp,open,high,low,close,volume"]
    lines_usd = ["timestamp,open,high,low,close,volume"]
    lines_fx = ["timestamp,open,high,low,close,volume"]
    cur = datetime(2026, 1, 2, tzinfo=UTC)
    px_i, px_u, px_fx = 500.0, 100.0, 83.0
    written = 0
    while written < 90:
        probe_utc = datetime.combine(cur.date(), time(10, 30), tzinfo=ist).astimezone(UTC)
        if cal_svc.evaluate_session(sess, "NSE_CASH", probe_utc).is_open:
            d_s = cur.date().isoformat()
            px_i = round(px_i * (1.0 + 0.001 + 0.012 * math.sin(written * 0.35)), 2)
            px_u = round(px_u * (1.0 + 0.0008 + 0.010 * math.cos(written * 0.25)), 2)
            px_fx = round(px_fx * (1.0 + 0.0002 + 0.002 * math.sin(written * 0.15)), 4)
            lines_inr.append(
                f"{d_s},{px_i:.2f},{px_i * 1.005:.2f},{px_i * 0.995:.2f},{px_i:.2f},10000"
            )
            lines_usd.append(
                f"{d_s},{px_u:.2f},{px_u * 1.005:.2f},{px_u * 0.995:.2f},{px_u:.2f},10000"
            )
            lines_fx.append(
                f"{d_s},{px_fx:.4f},{px_fx * 1.001:.4f},{px_fx * 0.999:.4f},{px_fx:.4f},100000"
            )
            written += 1
        cur += timedelta(days=1)

    ds_inr = ds_svc.import_csv_dataset(
        sess,
        instrument_id=inst_inr.id,
        timeframe="1d",
        csv_text="\n".join(lines_inr),
        source="synthetic_fx_test",
        license_note="Test only",
    ).dataset
    ds_usd = ds_svc.import_csv_dataset(
        sess,
        instrument_id=inst_usd.id,
        timeframe="1d",
        csv_text="\n".join(lines_usd),
        source="synthetic_fx_test",
        license_note="Test only",
    ).dataset
    ds_fx = ds_svc.import_csv_dataset(
        sess,
        instrument_id=inst_fx.id,
        timeframe="1d",
        csv_text="\n".join(lines_fx),
        source="synthetic_fx_test",
        license_note="Test only",
    ).dataset

    bt_eng = BacktestingEngine(settings=settings)
    bt_inr = bt_eng.run_backtest(
        sess,
        dataset_id=ds_inr.id,
        strategy_id="sma_crossover",
        strategy_params={"fast_period": 2, "slow_period": 5},
        initial_capital=Decimal("100000.00"),
    )
    bt_usd = bt_eng.run_backtest(
        sess,
        dataset_id=ds_usd.id,
        strategy_id="ema_crossover",
        strategy_params={"fast_period": 2, "slow_period": 5},
        initial_capital=Decimal("10000.00"),
    )
    pr_fx, pr_fx_run = PortfolioResearchService(settings=settings).run_portfolio_research(
        sess,
        name="PR-Mixed-FX",
        backtest_run_ids=[bt_inr.id, bt_usd.id],
        optimization_method="MIN_VARIANCE",
        estimation_ratio=Decimal("0.60"),
        target_currency="INR",
        fx_dataset_by_currency={"USD": ds_fx.id},
    )
    sess.commit()

    gov = PromotionGovernanceService(settings=settings)
    sv_fx, _ = gov.create_strategy_version(
        sess,
        backtest_run_id=bt_inr.id,
        created_by="saran",
        portfolio_experiment_id=pr_fx.id,
    )
    vr_fx = gov.run_independent_validation(sess, sv_fx.id)
    assert vr_fx.validation_status == "PASSED", vr_fx.failure_reason

    # Removing FX provenance from a mixed-currency portfolio must fail validation
    pr_fx_run.constraints_json = {**dict(pr_fx_run.constraints_json), "fx_datasets_used": []}
    sess.flush()
    vr_fx_missing = gov.run_independent_validation(sess, sv_fx.id)
    assert vr_fx_missing.validation_status == "FAILED"
