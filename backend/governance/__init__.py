"""Phase 5.5 research-to-paper strategy promotion governance package."""

from backend.governance.eligibility import EligibilityPolicyConfig, ResearchEligibilityEvaluator
from backend.governance.service import PromotionGovernanceService

__all__ = [
    "EligibilityPolicyConfig",
    "PromotionGovernanceService",
    "ResearchEligibilityEvaluator",
]
