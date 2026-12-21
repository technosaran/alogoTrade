"""Deterministic Decimal monetary and quantity utilities (no floating-point math)."""

from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation

MONEY_SCALE = Decimal("0.00000001")
ZERO = Decimal("0")
TEN_THOUSAND = Decimal("10000")


class MonetaryError(ValueError):
    """Base error for invalid monetary, currency, or precision operations."""


class CurrencyMismatchError(MonetaryError):
    """Raised when an operation attempts to combine incompatible currencies."""


def to_decimal(value: Decimal | int | str) -> Decimal:
    """Convert an exact Decimal, int, or numeric string to Decimal; reject float."""
    if isinstance(value, bool):
        raise MonetaryError("Boolean values cannot be converted to Decimal.")
    if isinstance(value, float):
        raise MonetaryError(
            "Floating-point values are forbidden for monetary/quantity math; pass Decimal or str."
        )
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise MonetaryError("Non-finite Decimal values (NaN/Infinity) are forbidden.")
        return value
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            raise MonetaryError("Empty string cannot be parsed as Decimal.")
        try:
            parsed = Decimal(cleaned)
        except InvalidOperation as exc:
            raise MonetaryError(f"Invalid numeric string '{value}'.") from exc
        if not parsed.is_finite():
            raise MonetaryError("Non-finite Decimal values (NaN/Infinity) are forbidden.")
        return parsed
    raise MonetaryError(f"Unsupported numeric type: {type(value).__name__}")


def round_money(value: Decimal, scale: Decimal = MONEY_SCALE) -> Decimal:
    """Round a Decimal monetary value using banker's rounding (ROUND_HALF_EVEN)."""
    return value.quantize(scale, rounding=ROUND_HALF_EVEN)


def quantize_to_step(
    value: Decimal,
    step: Decimal,
    *,
    rounding: str = ROUND_HALF_EVEN,
) -> Decimal:
    """Quantize a value to an exact multiple of tick_size or lot_size."""
    if step <= ZERO:
        raise MonetaryError("Step size (tick_size/lot_size) must be strictly positive.")
    units = (value / step).quantize(Decimal("1"), rounding=rounding)
    return units * step


def is_exact_step_multiple(value: Decimal, step: Decimal) -> bool:
    """Return True if value is an exact integer multiple of positive step size."""
    if step <= ZERO:
        raise MonetaryError("Step size must be strictly positive.")
    return (value % step) == ZERO


def format_decimal(value: Decimal) -> str:
    """Format Decimal as a non-scientific plain string for JSON API serialization."""
    normalized = value.normalize()
    if normalized == ZERO:
        return "0"
    rendered = format(normalized, "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return rendered


def assert_positive(value: Decimal, label: str) -> Decimal:
    """Ensure a Decimal value is strictly greater than zero."""
    if value <= ZERO:
        raise MonetaryError(f"{label} must be strictly positive.")
    return value


def assert_non_negative(value: Decimal, label: str) -> Decimal:
    """Ensure a Decimal value is greater than or equal to zero."""
    if value < ZERO:
        raise MonetaryError(f"{label} must not be negative.")
    return value


def assert_same_currency(expected: str, actual: str, context: str = "operation") -> None:
    """Reject cross-currency arithmetic or settlement without explicit conversion."""
    if expected.upper() != actual.upper():
        raise CurrencyMismatchError(
            f"Currency mismatch in {context}: expected {expected.upper()}, got {actual.upper()}."
        )


def bps_of(notional: Decimal, bps: Decimal) -> Decimal:
    """Compute basis points (1 bps = 0.01% = 1/10000) of notional with banker's rounding."""
    if bps < ZERO:
        raise MonetaryError("Basis points must not be negative.")
    return round_money((notional * bps) / TEN_THOUSAND)
