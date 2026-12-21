"""Append-only audit event recording and query service."""

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.storage.models.orders_and_audit import AuditEventModel


class AuditService:
    """Persists and queries immutable audit trail records."""

    def record(
        self,
        session: Session,
        *,
        request_id: str,
        event_type: str,
        entity_type: str,
        entity_id: str,
        actor: str = "system",
        payload: dict[str, object] | None = None,
        occurred_at: datetime | None = None,
    ) -> AuditEventModel:
        """Append an immutable audit event to the active transaction."""
        event = AuditEventModel(
            request_id=request_id,
            event_type=event_type,
            entity_type=entity_type,
            entity_id=entity_id,
            actor=actor,
            payload=payload or {},
            occurred_at=(occurred_at or datetime.now(UTC)).astimezone(UTC),
        )
        session.add(event)
        session.flush()
        return event

    def list_events(
        self,
        session: Session,
        *,
        entity_type: str | None = None,
        entity_id: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[AuditEventModel]:
        """Return audit events in reverse chronological order."""
        stmt = select(AuditEventModel)
        if entity_type is not None:
            stmt = stmt.where(AuditEventModel.entity_type == entity_type)
        if entity_id is not None:
            stmt = stmt.where(AuditEventModel.entity_id == entity_id)
        stmt = stmt.order_by(AuditEventModel.id.desc()).limit(limit).offset(offset)
        return list(session.execute(stmt).scalars().all())
