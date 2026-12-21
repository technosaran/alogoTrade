"""Unit tests for Step 1 monetary utilities, double-entry invariants, and config rules."""

from datetime import UTC, datetime
from decimal import Decimal

from pydantic import ValidationError
import pytest

from backend.core.config import Settings
from backend.core.domain import AccountCategory, EntrySide, JournalEntry, LedgerPostingLine
from backend.core.money import (
    CurrencyMismatchError,
    MonetaryError,
    assert_same_currency,
    bps_of,
    format_decimal,
    is_exact_step_multiple,
    quantize_to_step,
    round_money,
    to_decimal,
)


def test_to_decimal_rejects_floats_and_non_finite_values() -> None:
    """Float inputs and NaN/Infinity strings must raise MonetaryError."""
    assert to_decimal("102.35") == Decimal("102.35")
    assert to_decimal(42) == Decimal("42")
    with pytest.raises(MonetaryError, match="Floating-point"):
        to_decimal(102.35)  # type: ignore[arg-type]
    with pytest.raises(MonetaryError):
        to_decimal("NaN")
    with pytest.raises(MonetaryError):
        to_decimal("Infinity")
    with pytest.raises(MonetaryError):
        to_decimal(True)


def test_tick_and_lot_quantization_uses_exact_decimal_steps() -> None:
    """Quantization aligns prices to exchange tick sizes without binary float drift."""
    tick = Decimal("0.05")
    assert quantize_to_step(Decimal("123.43"), tick) == Decimal("123.45")
    assert quantize_to_step(Decimal("123.42"), tick) == Decimal("123.40")
    assert is_exact_step_multiple(Decimal("123.45"), tick) is True
    assert is_exact_step_multiple(Decimal("123.46"), tick) is False


def test_format_decimal_returns_plain_non_scientific_string() -> None:
    """API serialization helper avoids scientific notation and trailing zero noise."""
    assert format_decimal(Decimal("1500.5000")) == "1500.5"
    assert format_decimal(Decimal("0.00000000")) == "0"
    assert format_decimal(Decimal("1E+5")) == "100000"


def test_currency_mismatch_and_bps_calculations() -> None:
    """Cross-currency operations fail loudly and bps math rounds via ROUND_HALF_EVEN."""
    assert_same_currency("INR", "inr")
    with pytest.raises(CurrencyMismatchError):
        assert_same_currency("INR", "USD", context="settlement")
    assert round_money(bps_of(Decimal("10000"), Decimal("12.5"))) == Decimal("12.50000000")


def test_journal_entry_enforces_balanced_debits_and_credits() -> None:
    """Double-entry JournalEntry rejects unbalanced lines or mixed currencies."""
    now = datetime.now(UTC)
    balanced = JournalEntry(
        reference_type="DEPOSIT",
        reference_id="dep-1",
        currency="INR",
        occurred_at=now,
        lines=(
            LedgerPostingLine(
                account_code="ASSET:CASH",
                account_category=AccountCategory.ASSET,
                side=EntrySide.DEBIT,
                currency="INR",
                amount=Decimal("100000"),
            ),
            LedgerPostingLine(
                account_code="EQUITY:CAPITAL",
                account_category=AccountCategory.EQUITY,
                side=EntrySide.CREDIT,
                currency="INR",
                amount=Decimal("100000"),
            ),
        ),
    )
    assert len(balanced.lines) == 2

    with pytest.raises(ValueError, match="Unbalanced JournalEntry"):
        JournalEntry(
            reference_type="DEPOSIT",
            reference_id="dep-bad",
            currency="INR",
            occurred_at=now,
            lines=(
                LedgerPostingLine(
                    account_code="ASSET:CASH",
                    account_category=AccountCategory.ASSET,
                    side=EntrySide.DEBIT,
                    currency="INR",
                    amount=Decimal("100000"),
                ),
                LedgerPostingLine(
                    account_code="EQUITY:CAPITAL",
                    account_category=AccountCategory.EQUITY,
                    side=EntrySide.CREDIT,
                    currency="INR",
                    amount=Decimal("99999"),
                ),
            ),
        )


def test_settings_allow_paper_mode_while_forbidding_live_trading() -> None:
    """Phase 1 permits paper trading mode while still rejecting live trading."""
    paper_settings = Settings(_env_file=None, TRADING_MODE="paper", LIVE_TRADING_ENABLED=False)
    assert paper_settings.TRADING_MODE == "paper"

    with pytest.raises(ValidationError):
        Settings(_env_file=None, LIVE_TRADING_ENABLED=True)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, TRADING_MODE="live")
