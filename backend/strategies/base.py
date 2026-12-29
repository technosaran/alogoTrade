"""Base contracts for deterministic, zero-lookahead Python trading strategies."""

from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
import json
from typing import Any, Literal

from backend.core.domain import (
    AssetClass,
    InstrumentSpec,
    MarketBar,
    MarketRegion,
    OrderType,
)
from backend.core.exceptions import DomainValidationError
from backend.core.money import ZERO, to_decimal


@dataclass(frozen=True, slots=True)
class StrategyParameterSpec:
    """Typed parameter definition & bounds checked prior to strategy instantiation."""

    name: str
    param_type: Literal["int", "decimal", "choice", "json"]
    default: int | str
    description: str
    min_value: int | Decimal | None = None
    max_value: int | Decimal | None = None
    choices: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class StrategyMetadata:
    """Complete strategy specification exposed via Research API and UI."""

    strategy_id: str
    name: str
    description: str
    version: str
    supported_asset_classes: tuple[AssetClass, ...]
    supported_regions: tuple[MarketRegion, ...]
    supported_timeframes: tuple[str, ...]
    parameters: tuple[StrategyParameterSpec, ...]
    entry_conditions: str
    exit_conditions: str
    position_sizing: str
    risk_constraints: str
    disclaimer: str = "Research example strategy only; not investment advice."


@dataclass(frozen=True, slots=True)
class StrategyContext:
    """Point-in-time read-only state visible at bar `t` (never includes future bars)."""

    instrument: InstrumentSpec
    timeframe: str
    bars_up_to_now: Sequence[MarketBar]
    position_quantity: Decimal
    available_cash: Decimal
    equity_value: Decimal


@dataclass(frozen=True, slots=True)
class StrategySignalDecision:
    """Normalized strategy signal emitted at bar `t` close for `t + 1` execution."""

    action: Literal["BUY", "SELL", "HOLD"]
    target_allocation_pct: Decimal = ZERO
    order_type: OrderType = OrderType.MARKET
    limit_price: Decimal | None = None
    stop_price: Decimal | None = None
    reason: str = ""
    indicators: dict[str, Decimal | None] | None = None


def validate_and_normalize_params(
    metadata: StrategyMetadata,
    raw_params: dict[str, Any] | None,
) -> dict[str, Any]:
    """Strictly validate user-supplied parameter overrides without eval/exec."""
    supplied = dict(raw_params or {})
    spec_map = {p.name: p for p in metadata.parameters}
    unknown = set(supplied) - set(spec_map)
    if unknown:
        raise DomainValidationError(
            f"Unknown parameter(s) {sorted(unknown)} for strategy '{metadata.strategy_id}'."
        )

    normalized: dict[str, Any] = {}
    for spec in metadata.parameters:
        raw_val = supplied.get(spec.name, spec.default)
        if spec.param_type == "int":
            if isinstance(raw_val, bool):
                raise DomainValidationError(f"Parameter '{spec.name}' must be an integer.")
            if isinstance(raw_val, str):
                try:
                    val_int = int(raw_val.strip())
                except ValueError as exc:
                    raise DomainValidationError(
                        f"Parameter '{spec.name}' must be an integer."
                    ) from exc
            elif isinstance(raw_val, int):
                val_int = raw_val
            else:
                raise DomainValidationError(f"Parameter '{spec.name}' must be an integer.")
            if spec.min_value is not None and val_int < int(spec.min_value):
                raise DomainValidationError(
                    f"Parameter '{spec.name}' ({val_int}) must be >= {spec.min_value}."
                )
            if spec.max_value is not None and val_int > int(spec.max_value):
                raise DomainValidationError(
                    f"Parameter '{spec.name}' ({val_int}) must be <= {spec.max_value}."
                )
            normalized[spec.name] = val_int
        elif spec.param_type == "decimal":
            try:
                val_dec = to_decimal(raw_val)
            except Exception as exc:
                raise DomainValidationError(
                    f"Parameter '{spec.name}' must be a string or Decimal: {exc}"
                ) from exc
            if spec.min_value is not None and val_dec < Decimal(str(spec.min_value)):
                raise DomainValidationError(
                    f"Parameter '{spec.name}' ({val_dec}) must be >= {spec.min_value}."
                )
            if spec.max_value is not None and val_dec > Decimal(str(spec.max_value)):
                raise DomainValidationError(
                    f"Parameter '{spec.name}' ({val_dec}) must be <= {spec.max_value}."
                )
            normalized[spec.name] = val_dec
        elif spec.param_type == "choice":
            val_str = str(raw_val).strip().lower()
            if val_str not in spec.choices:
                raise DomainValidationError(
                    f"Parameter '{spec.name}' ('{val_str}') must be one of {list(spec.choices)}."
                )
            normalized[spec.name] = val_str
        elif spec.param_type == "json":
            if isinstance(raw_val, str):
                try:
                    parsed_obj = json.loads(raw_val)
                except ValueError as exc:
                    raise DomainValidationError(
                        f"Parameter '{spec.name}' must be valid JSON: {exc}"
                    ) from exc
            elif isinstance(raw_val, dict):
                parsed_obj = raw_val
            else:
                raise DomainValidationError(
                    f"Parameter '{spec.name}' must be a JSON string or mapping."
                )
            if not isinstance(parsed_obj, dict):
                raise DomainValidationError(
                    f"Parameter '{spec.name}' must decode to a JSON object."
                )
            normalized[spec.name] = json.dumps(parsed_obj, sort_keys=True, separators=(",", ":"))
    return normalized


class BaseResearchStrategy(ABC):
    """Abstract base class for pure, deterministic Phase 2 research strategies."""

    METADATA: StrategyMetadata

    def __init__(self, params: dict[str, Any] | None = None) -> None:
        self._params = validate_and_normalize_params(self.METADATA, params)
        self.validate_cross_parameters(self._params)

    @property
    def strategy_id(self) -> str:
        """Unique identifier for this strategy."""
        return self.METADATA.strategy_id

    @property
    def params(self) -> dict[str, Any]:
        """Validated parameter dictionary."""
        return dict(self._params)

    def validate_compatibility(self, instrument: InstrumentSpec, timeframe: str) -> None:
        """Verify strategy supports the target instrument and bar timeframe."""
        if instrument.instrument_id.asset_class not in self.METADATA.supported_asset_classes:
            raise DomainValidationError(
                f"Strategy '{self.strategy_id}' does not support asset class "
                f"'{instrument.instrument_id.asset_class.value}'."
            )
        if instrument.instrument_id.region not in self.METADATA.supported_regions:
            raise DomainValidationError(
                f"Strategy '{self.strategy_id}' does not support region "
                f"'{instrument.instrument_id.region.value}'."
            )
        if timeframe not in self.METADATA.supported_timeframes:
            raise DomainValidationError(
                f"Strategy '{self.strategy_id}' does not support timeframe '{timeframe}'."
            )

    def validate_cross_parameters(self, params: dict[str, Any]) -> None:
        """Hook for relational parameter invariants (e.g. fast < slow)."""
        _ = params

    @abstractmethod
    def evaluate_bar(self, ctx: StrategyContext) -> StrategySignalDecision:
        """Evaluate strictly historical bars up to current bar close and emit signal."""
