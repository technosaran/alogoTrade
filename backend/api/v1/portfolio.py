"""Portfolio accounts, double-entry ledger, and valuation endpoints."""

from typing import Annotated
import uuid

from fastapi import APIRouter, Header, Query, status
from sqlalchemy import select

from backend.api.deps import AppSettings, DbSession, RequestId
from backend.api.v1.schemas import (
    AccountSnapshotResponse,
    ApplyPortfolioCorporateActionRequest,
    CreateAccountRequest,
    JournalEntryResponse,
    LedgerPostingResponse,
    PortfolioCorporateActionResponse,
    PositionValuationResponse,
    TrialBalanceResponse,
)
from backend.core.responses import ApiResponse, build_success_response
from backend.monitoring.audit import AuditService
from backend.portfolio.ledger import AccountValuationSnapshot, PortfolioAccountingService
from backend.storage.models.portfolio import PortfolioAccountModel

router = APIRouter(prefix="/portfolio", tags=["portfolio"])


def _to_snapshot_response(snap: AccountValuationSnapshot) -> AccountSnapshotResponse:
    return AccountSnapshotResponse(
        account_id=snap.account_id,
        name=snap.name,
        environment=snap.environment,
        base_currency=snap.base_currency,
        reporting_timezone=snap.reporting_timezone,
        cash_balance=snap.cash_balance,
        reserved_cash=snap.reserved_cash,
        available_cash=snap.available_cash,
        realized_pnl=snap.realized_pnl,
        unrealized_pnl=snap.unrealized_pnl,
        equity_value=snap.equity_value,
        positions=[
            PositionValuationResponse(
                instrument_id=p.instrument_id,
                symbol=p.symbol,
                exchange=p.exchange,
                currency=p.currency,
                quantity=p.quantity,
                avg_entry_price=p.avg_entry_price,
                realized_pnl=p.realized_pnl,
                latest_close=p.latest_close,
                latest_bar_timestamp=p.latest_bar_timestamp,
                market_value=p.market_value,
                unrealized_pnl=p.unrealized_pnl,
            )
            for p in snap.positions
        ],
    )


@router.post(
    "/accounts",
    response_model=ApiResponse[AccountSnapshotResponse],
    status_code=status.HTTP_201_CREATED,
)
def create_account(
    body: CreateAccountRequest,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[AccountSnapshotResponse]:
    """Create a Phase 1 paper trading portfolio account."""
    svc = PortfolioAccountingService()
    account = svc.create_account(
        session,
        name=body.name,
        base_currency=body.base_currency,
        initial_cash=body.initial_cash,
        reporting_timezone=body.reporting_timezone,
    )
    AuditService().record(
        session,
        request_id=request_id,
        event_type="ACCOUNT_CREATED",
        entity_type="portfolio_account",
        entity_id=str(account.id),
        payload={
            "name": account.name,
            "base_currency": account.base_currency,
            "reporting_timezone": account.reporting_timezone,
        },
    )
    snap = svc.get_account_snapshot(session, account.id)
    return build_success_response(
        data=_to_snapshot_response(snap),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/accounts", response_model=ApiResponse[list[AccountSnapshotResponse]])
def list_accounts(
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[list[AccountSnapshotResponse]]:
    """List paper portfolio accounts with live valuation snapshots."""
    svc = PortfolioAccountingService()
    accounts = list(
        session.execute(
            select(PortfolioAccountModel).order_by(PortfolioAccountModel.created_at.asc())
        )
        .scalars()
        .all()
    )
    snapshots = [_to_snapshot_response(svc.get_account_snapshot(session, a.id)) for a in accounts]
    return build_success_response(
        data=snapshots,
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get("/accounts/{account_id}", response_model=ApiResponse[AccountSnapshotResponse])
def get_account(
    account_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[AccountSnapshotResponse]:
    """Return cash, reserved cash, positions, and P&L for an account."""
    snap = PortfolioAccountingService().get_account_snapshot(session, account_id)
    return build_success_response(
        data=_to_snapshot_response(snap),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get(
    "/accounts/{account_id}/ledger",
    response_model=ApiResponse[list[JournalEntryResponse]],
)
def get_account_ledger(
    account_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ApiResponse[list[JournalEntryResponse]]:
    """Return immutable balanced double-entry journal entries for an account."""
    svc = PortfolioAccountingService()
    svc.get_account_snapshot(session, account_id)
    entries = svc.list_journal_entries(session, account_id, limit=limit, offset=offset)
    data = [
        JournalEntryResponse(
            id=header.id,
            reference_type=header.reference_type,
            reference_id=header.reference_id,
            currency=header.currency,
            memo=header.memo,
            occurred_at=header.occurred_at,
            postings=[
                LedgerPostingResponse(
                    id=p.id,
                    account_code=p.account_code,
                    account_category=p.account_category,
                    side=p.side,
                    currency=p.currency,
                    amount=p.amount,
                    description=p.description,
                )
                for p in postings
            ],
        )
        for header, postings in entries
    ]
    return build_success_response(
        data=data,
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get(
    "/accounts/{account_id}/trial-balance",
    response_model=ApiResponse[TrialBalanceResponse],
)
def get_account_trial_balance(
    account_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[TrialBalanceResponse]:
    """Verify and return double-entry trial balance reconciliation for an account."""
    report = PortfolioAccountingService().verify_trial_balance(session, account_id)
    return build_success_response(
        data=TrialBalanceResponse(
            account_id=report.account_id,
            currency=report.currency,
            total_debits=report.total_debits,
            total_credits=report.total_credits,
            ledger_available_cash=report.ledger_available_cash,
            ledger_reserved_cash=report.ledger_reserved_cash,
            account_cash_balance=report.account_cash_balance,
            account_reserved_cash=report.account_reserved_cash,
            is_balanced=report.is_balanced,
        ),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.post(
    "/accounts/{account_id}/corporate-actions",
    response_model=ApiResponse[PortfolioCorporateActionResponse],
    status_code=status.HTTP_201_CREATED,
)
def apply_account_corporate_action(
    account_id: uuid.UUID,
    body: ApplyPortfolioCorporateActionRequest,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)],
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
) -> ApiResponse[PortfolioCorporateActionResponse]:
    """Apply a manual-provenance SPLIT, DIVIDEND, or RIGHTS action to a portfolio position."""
    ca = PortfolioAccountingService().apply_corporate_action(
        session,
        account_id=account_id,
        instrument_id=body.instrument_id,
        action_type=body.action_type,
        ex_date=body.ex_date,
        ratio=body.ratio,
        idempotency_key=idempotency_key,
        effective_at=body.effective_at,
        rounding_mode=body.rounding_mode,
        rights_policy=body.rights_policy,
        subscription_price=body.subscription_price,
        entitlement_sale_price=body.entitlement_sale_price,
        allow_partial_subscription=body.allow_partial_subscription,
        source=body.source,
        note=body.note,
        is_manual_override=body.is_manual_override,
    )
    AuditService().record(
        session,
        request_id=request_id,
        event_type="CORPORATE_ACTION_APPLIED",
        entity_type="corporate_action",
        entity_id=str(ca.id),
        payload={
            "account_id": str(account_id),
            "instrument_id": str(body.instrument_id),
            "action_type": ca.action_type,
            "ratio": str(ca.ratio),
            "rights_policy": ca.rights_policy,
            "cash_delta_amount": str(ca.cash_delta_amount or "0"),
            "subscribed_quantity": str(ca.subscribed_quantity or "0"),
            "source": ca.source,
        },
    )
    return build_success_response(
        data=PortfolioCorporateActionResponse.model_validate(ca, from_attributes=True),
        request_id=request_id,
        version=settings.APP_VERSION,
    )


@router.get(
    "/accounts/{account_id}/corporate-actions",
    response_model=ApiResponse[list[PortfolioCorporateActionResponse]],
)
def list_account_corporate_actions(
    account_id: uuid.UUID,
    session: DbSession,
    settings: AppSettings,
    request_id: RequestId,
    instrument_id: uuid.UUID | None = None,
) -> ApiResponse[list[PortfolioCorporateActionResponse]]:
    """List persisted corporate actions and provenance for a portfolio account."""
    rows = PortfolioAccountingService().list_corporate_actions(
        session, account_id=account_id, instrument_id=instrument_id
    )
    return build_success_response(
        data=[
            PortfolioCorporateActionResponse.model_validate(r, from_attributes=True) for r in rows
        ],
        request_id=request_id,
        version=settings.APP_VERSION,
    )
