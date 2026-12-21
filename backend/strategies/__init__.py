"""Trading strategy boundary; strategies emit OrderIntent and never call brokers."""

from backend.core.domain import OrderIntent
from backend.core.interfaces import Strategy

__all__ = ["OrderIntent", "Strategy"]
