"""Independent pre-trade and portfolio risk validation boundary."""

from typing import TYPE_CHECKING, Any

from backend.core.domain import RiskDecision, ValidatedOrder
from backend.core.interfaces import RiskValidator
from backend.risk.policies import RiskPolicyService

if TYPE_CHECKING:
    from backend.risk.validator import PreTradeRiskValidator


def __getattr__(name: str) -> Any:
    """Resolve PreTradeRiskValidator lazily to avoid backend.risk <-> backend.execution cycles."""
    if name == "PreTradeRiskValidator":
        from backend.risk.validator import PreTradeRiskValidator

        return PreTradeRiskValidator
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "PreTradeRiskValidator",
    "RiskDecision",
    "RiskPolicyService",
    "RiskValidator",
    "ValidatedOrder",
]
