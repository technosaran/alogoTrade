"""Broker-agnostic execution boundary supporting OMS, fee schedules, and paper fills."""

from backend.core.domain import ExecutionEnvironment, ExecutionReceipt, ValidatedOrder
from backend.core.interfaces import ExecutionAdapter
from backend.execution.fees import FeeScheduleService
from backend.execution.oms import OrderManagementService, OrderSubmissionResult
from backend.execution.paper_adapter import PaperExecutionAdapter, PaperFillOutcome
from backend.execution.state_machine import ALLOWED_ORDER_TRANSITIONS, OrderStateMachine

__all__ = [
    "ALLOWED_ORDER_TRANSITIONS",
    "ExecutionAdapter",
    "ExecutionEnvironment",
    "ExecutionReceipt",
    "FeeScheduleService",
    "OrderManagementService",
    "OrderStateMachine",
    "OrderSubmissionResult",
    "PaperExecutionAdapter",
    "PaperFillOutcome",
    "ValidatedOrder",
]
