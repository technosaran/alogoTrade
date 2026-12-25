"""Phase 5.5.1 independent reference verification layer (isolated from production quant math)."""

from backend.validation.reference_verifier import (
    REFERENCE_VALIDATION_VERSION,
    TEST_SUITE_ID,
    IndependentValidationService,
)

__all__ = [
    "REFERENCE_VALIDATION_VERSION",
    "TEST_SUITE_ID",
    "IndependentValidationService",
]
