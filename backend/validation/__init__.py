"""Phase 5.5.2 independent reference verification layer (isolated from production quant math)."""

from backend.validation.reference_verifier import (
    APPROVED_TOLERANCE_PROFILE,
    APPROVED_TOLERANCE_PROFILE_ID,
    REFERENCE_VALIDATION_VERSION,
    TEST_SUITE_ID,
    IndependentValidationService,
    validate_approved_tolerance_profile,
    verify_persisted_validation_evidence,
)

__all__ = [
    "APPROVED_TOLERANCE_PROFILE",
    "APPROVED_TOLERANCE_PROFILE_ID",
    "REFERENCE_VALIDATION_VERSION",
    "TEST_SUITE_ID",
    "IndependentValidationService",
    "validate_approved_tolerance_profile",
    "verify_persisted_validation_evidence",
]
