"""SQLAlchemy ORM models registered with Base.metadata for Alembic migrations."""

from backend.storage.models.calendars import (
    CalendarOverrideModel,
    CalendarVerificationHistoryModel,
    TradingCalendarModel,
)
from backend.storage.models.global_markets import (
    ExchangeCorporateActionRuleModel,
    ExchangeRegistryModel,
    FxConversionAuditEventModel,
    FxRateModel,
)
from backend.storage.models.governance import (
    PaperDeploymentSnapshotModel,
    PromotionAuditEventModel,
    StrategyPromotionModel,
    StrategyVersionModel,
    ValidationRunModel,
)
from backend.storage.models.instruments import (
    InstrumentModel,
    InstrumentProviderMappingModel,
    InstrumentSymbolHistoryModel,
)
from backend.storage.models.market_data import (
    DataQualityEventModel,
    IngestionRunModel,
    InstrumentCorporateActionModel,
    OhlcvBarModel,
)
from backend.storage.models.orders_and_audit import (
    AuditEventModel,
    FeeScheduleModel,
    OrderFillModel,
    OrderModel,
    OrderStateTransitionModel,
    RiskEvaluationModel,
    RiskPolicyModel,
)
from backend.storage.models.paper_trading import (
    ExecutionReconciliationRunModel,
    PaperSessionEventModel,
    PaperTradingSessionModel,
)
from backend.storage.models.phase5_research import (
    OptimizationTrialModel,
    PortfolioResearchRunModel,
    ResearchExperimentModel,
    RobustnessResultModel,
    StrategyComparisonRunModel,
    StrategyEvaluationReportModel,
    WalkForwardWindowModel,
)
from backend.storage.models.portfolio import (
    JournalEntryModel,
    LedgerPostingModel,
    PortfolioAccountModel,
    PortfolioCorporateActionModel,
    PositionModel,
)
from backend.storage.models.portfolio_construction import (
    PortfolioConstructionConfigModel,
    PortfolioConstructionRunModel,
    PortfolioRebalanceSimulationModel,
)
from backend.storage.models.portfolio_lifecycle import (
    PortfolioAllocationAuditEventModel,
    PortfolioAllocationVersionModel,
    PortfolioHealthCheckModel,
    PortfolioRebalanceOrderLinkModel,
    PortfolioRebalanceProposalModel,
)
from backend.storage.models.portfolio_risk import (
    PortfolioRiskBreachModel,
    PortfolioRiskLimitModel,
    PortfolioRiskSnapshotModel,
    StressScenarioRunModel,
)
from backend.storage.models.research import (
    BacktestEquityPointModel,
    BacktestOrderModel,
    BacktestRunModel,
    BacktestTradeModel,
    HistoricalDatasetBarModel,
    HistoricalDatasetModel,
)

__all__ = [
    "AuditEventModel",
    "BacktestEquityPointModel",
    "BacktestOrderModel",
    "BacktestRunModel",
    "BacktestTradeModel",
    "CalendarOverrideModel",
    "CalendarVerificationHistoryModel",
    "DataQualityEventModel",
    "ExchangeCorporateActionRuleModel",
    "ExchangeRegistryModel",
    "ExecutionReconciliationRunModel",
    "FeeScheduleModel",
    "FxConversionAuditEventModel",
    "FxRateModel",
    "HistoricalDatasetBarModel",
    "HistoricalDatasetModel",
    "IngestionRunModel",
    "InstrumentCorporateActionModel",
    "InstrumentModel",
    "InstrumentProviderMappingModel",
    "InstrumentSymbolHistoryModel",
    "JournalEntryModel",
    "LedgerPostingModel",
    "OhlcvBarModel",
    "OptimizationTrialModel",
    "OrderFillModel",
    "OrderModel",
    "OrderStateTransitionModel",
    "PaperDeploymentSnapshotModel",
    "PaperSessionEventModel",
    "PaperTradingSessionModel",
    "PortfolioAccountModel",
    "PortfolioAllocationAuditEventModel",
    "PortfolioAllocationVersionModel",
    "PortfolioConstructionConfigModel",
    "PortfolioConstructionRunModel",
    "PortfolioCorporateActionModel",
    "PortfolioHealthCheckModel",
    "PortfolioRebalanceOrderLinkModel",
    "PortfolioRebalanceProposalModel",
    "PortfolioRebalanceSimulationModel",
    "PortfolioResearchRunModel",
    "PortfolioRiskBreachModel",
    "PortfolioRiskLimitModel",
    "PortfolioRiskSnapshotModel",
    "PositionModel",
    "PromotionAuditEventModel",
    "ResearchExperimentModel",
    "RiskEvaluationModel",
    "RiskPolicyModel",
    "RobustnessResultModel",
    "StrategyComparisonRunModel",
    "StrategyEvaluationReportModel",
    "StrategyPromotionModel",
    "StrategyVersionModel",
    "StressScenarioRunModel",
    "TradingCalendarModel",
    "ValidationRunModel",
    "WalkForwardWindowModel",
]
