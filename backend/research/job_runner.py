"""Durable local-first Phase 5 research job lifecycle across independent DB sessions."""

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
import threading
from typing import Any
import uuid

from sqlalchemy import Engine, func, select, text, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, sessionmaker

from backend.core.exceptions import ConflictError, ResourceNotFoundError
from backend.monitoring.audit import AuditService
from backend.monitoring.logging import sanitize_sensitive_text
from backend.storage.models.phase5_research import ResearchExperimentModel

_ACTIVE_WORKERS_LOCK = threading.Lock()
_ACTIVE_WORKER_EXP_IDS: set[uuid.UUID] = set()
_ACTIVE_WORKER_THREADS: dict[uuid.UUID, threading.Thread] = {}
_SQLITE_ADMISSION_LOCK = threading.Lock()
# Dedicated 64-bit PostgreSQL transaction advisory lock key for Phase 5 research job admission.
_RESEARCH_ADMISSION_LOCK_KEY = 5052026


def resolve_session_factory(
    session: Session | None = None,
    explicit_factory: sessionmaker[Session] | None = None,
) -> sessionmaker[Session] | None:
    """Resolve a sessionmaker unless running strictly in single-connection :memory: SQLite."""
    if explicit_factory is not None:
        return explicit_factory
    if session is None:
        return None
    bind = session.get_bind()
    if isinstance(bind, Engine):
        db_name = bind.url.database
        if db_name is None or db_name == ":memory:":
            return None
        return sessionmaker(bind=bind, autocommit=False, autoflush=False)
    return None


@contextmanager
def open_job_session(
    factory: sessionmaker[Session] | None,
    fallback_session: Session | None,
) -> Iterator[Session]:
    """Open an independent committed session when available, or yield fallback in-memory session."""
    if factory is not None:
        sess = factory()
        try:
            yield sess
            sess.commit()
        except Exception:
            sess.rollback()
            raise
        finally:
            sess.close()
    elif fallback_session is not None:
        yield fallback_session
        fallback_session.flush()
    else:
        raise RuntimeError("Either session_factory or fallback_session must be provided.")


def register_active_worker(experiment_id: uuid.UUID) -> None:
    """Track an active in-process research job ID so recovery preserves live work."""
    with _ACTIVE_WORKERS_LOCK:
        _ACTIVE_WORKER_EXP_IDS.add(experiment_id)


def unregister_active_worker(experiment_id: uuid.UUID) -> None:
    """Remove a finished or aborted research job ID from live tracking."""
    with _ACTIVE_WORKERS_LOCK:
        _ACTIVE_WORKER_EXP_IDS.discard(experiment_id)
        _ACTIVE_WORKER_THREADS.pop(experiment_id, None)


def list_active_worker_ids() -> set[uuid.UUID]:
    """Return snapshot of currently executing research job IDs in this process."""
    with _ACTIVE_WORKERS_LOCK:
        return set(_ACTIVE_WORKER_EXP_IDS)


def has_active_workers() -> bool:
    """Return True if any background research worker is currently active in this process."""
    with _ACTIVE_WORKERS_LOCK:
        return bool(_ACTIVE_WORKER_THREADS)


def _target_dialect_name(
    factory: sessionmaker[Session] | None,
    fallback_session: Session | None,
) -> str:
    """Return SQLAlchemy dialect name for admission locking strategy selection."""
    if fallback_session is not None:
        bind = fallback_session.get_bind()
        return bind.dialect.name
    if factory is not None:
        temp_sess = factory()
        try:
            return temp_sess.get_bind().dialect.name
        finally:
            temp_sess.close()
    return "unknown"


def _acquire_db_admission_lock(sess: Session) -> None:
    """Acquire database-level lock BEFORE checking active jobs and hold until commit/rollback."""
    dialect = sess.get_bind().dialect.name
    if dialect == "postgresql":
        sess.execute(
            text("SELECT pg_advisory_xact_lock(:lock_key)"),
            {"lock_key": _RESEARCH_ADMISSION_LOCK_KEY},
        )
    elif dialect == "sqlite" and not sess.in_transaction():
        sess.connection().exec_driver_sql("BEGIN IMMEDIATE")


def create_or_get_pending_experiment(
    *,
    factory: sessionmaker[Session] | None,
    fallback_session: Session | None,
    experiment_type: str,
    name: str,
    strategy_id: str | None,
    strategy_version: str | None,
    dataset_id: uuid.UUID | None,
    dataset_version: int | None,
    dataset_checksum_sha256: str | None,
    timeframe: str | None,
    random_seed: int | None,
    config_json: dict[str, object],
    assumptions_json: dict[str, object],
    warnings_json: list[str],
    progress_total: int,
    max_concurrent_jobs: int,
    idempotency_key: str | None,
    request_id: str,
    audit_service: AuditService,
    enforce_concurrency_limit: bool = True,
) -> tuple[uuid.UUID, bool]:
    """Durably commit an Accepted (PENDING) experiment atomically under a DB admission lock."""
    now_utc = datetime.now(UTC)
    dialect = _target_dialect_name(factory, fallback_session)
    with ExitStack() as stack:
        if dialect == "sqlite":
            stack.enter_context(_SQLITE_ADMISSION_LOCK)
        sess = stack.enter_context(open_job_session(factory, fallback_session))
        # Acquire DB lock BEFORE checking idempotency or counting active jobs; held until commit.
        try:
            _acquire_db_admission_lock(sess)
        except OperationalError:
            sess.rollback()
            _acquire_db_admission_lock(sess)

        if idempotency_key:
            existing = sess.execute(
                select(ResearchExperimentModel).where(
                    ResearchExperimentModel.idempotency_key == idempotency_key
                )
            ).scalar_one_or_none()
            if existing is not None:
                if existing.experiment_type != experiment_type:
                    raise ConflictError(
                        f"idempotency_key '{idempotency_key}' belongs to a "
                        f"'{existing.experiment_type}' experiment, not '{experiment_type}'."
                    )
                return existing.id, True

        if enforce_concurrency_limit:
            active_count = int(
                sess.execute(
                    select(func.count())
                    .select_from(ResearchExperimentModel)
                    .where(
                        ResearchExperimentModel.status.in_(
                            ("PENDING", "RUNNING", "CANCEL_REQUESTED")
                        )
                    )
                ).scalar_one()
            )
            if active_count >= max_concurrent_jobs:
                raise ConflictError(
                    f"Maximum concurrent research jobs ({max_concurrent_jobs}) active in "
                    "storage. Wait for an active run to finish, cancel one, or recover "
                    "abandoned runs."
                )

        exp = ResearchExperimentModel(
            experiment_type=experiment_type,
            name=name.strip(),
            status="PENDING",
            strategy_id=strategy_id,
            strategy_version=strategy_version,
            dataset_id=dataset_id,
            dataset_version=dataset_version,
            dataset_checksum_sha256=dataset_checksum_sha256,
            timeframe=timeframe,
            random_seed=random_seed,
            config_json=config_json,
            assumptions_json=assumptions_json,
            warnings_json=warnings_json,
            progress_completed=0,
            progress_total=progress_total,
            idempotency_key=idempotency_key,
            created_at=now_utc,
        )
        sess.add(exp)
        try:
            sess.flush()
        except IntegrityError:
            sess.rollback()
            if idempotency_key:
                winner = sess.execute(
                    select(ResearchExperimentModel).where(
                        ResearchExperimentModel.idempotency_key == idempotency_key
                    )
                ).scalar_one_or_none()
                if winner is not None:
                    return winner.id, True
            raise
        exp_id = exp.id
        audit_service.record(
            sess,
            request_id=request_id,
            event_type="RESEARCH_EXPERIMENT_ACCEPTED",
            entity_type="research_experiment",
            entity_id=str(exp_id),
            actor="research_job_runner",
            payload={"experiment_type": experiment_type, "status": "PENDING"},
            occurred_at=now_utc,
        )
        return exp_id, False


def transition_pending_to_running(
    *,
    factory: sessionmaker[Session] | None,
    fallback_session: Session | None,
    experiment_id: uuid.UUID,
) -> bool:
    """Transition PENDING -> RUNNING cleanly; returns False if already cancelled prior to start."""
    now_utc = datetime.now(UTC)
    with open_job_session(factory, fallback_session) as sess:
        exp = sess.get(ResearchExperimentModel, experiment_id)
        if exp is None:
            raise ResourceNotFoundError(f"Research experiment '{experiment_id}' not found.")
        if exp.cancel_requested or exp.status == "CANCEL_REQUESTED":
            exp.status = "CANCELLED"
            exp.completed_at = now_utc
            sess.flush()
            return False
        exp.status = "RUNNING"
        exp.started_at = now_utc
        sess.flush()
        return True


def is_experiment_cancelled(
    *,
    factory: sessionmaker[Session] | None,
    fallback_session: Session | None,
    experiment_id: uuid.UUID,
) -> bool:
    """Check committed database cancellation state cleanly between execution steps."""
    if factory is not None:
        sess = factory()
        try:
            row = sess.execute(
                select(
                    ResearchExperimentModel.cancel_requested,
                    ResearchExperimentModel.status,
                ).where(ResearchExperimentModel.id == experiment_id)
            ).one_or_none()
            if row is None:
                return False
            return bool(row[0]) or row[1] in {"CANCEL_REQUESTED", "CANCELLED"}
        finally:
            sess.close()
    if fallback_session is not None:
        exp = fallback_session.get(ResearchExperimentModel, experiment_id)
        if exp is None:
            return False
        fallback_session.refresh(exp)
        return bool(exp.cancel_requested) or exp.status in {"CANCEL_REQUESTED", "CANCELLED"}
    return False


def mark_experiment_failed(
    *,
    factory: sessionmaker[Session] | None,
    fallback_session: Session | None,
    experiment_id: uuid.UUID,
    error: BaseException,
    request_id: str,
    audit_service: AuditService,
) -> None:
    """Persist FAILED status and sanitized error in an independent committed session."""
    sanitized = sanitize_sensitive_text(f"{type(error).__name__}: {error}")[:500]
    now_utc = datetime.now(UTC)
    with open_job_session(factory, fallback_session) as sess:
        exp = sess.get(ResearchExperimentModel, experiment_id)
        if exp is None or exp.status in {"COMPLETED", "CANCELLED"}:
            return
        exp.status = "FAILED"
        exp.completed_at = now_utc
        exp.error_message = sanitized
        sess.flush()
        audit_service.record(
            sess,
            request_id=request_id,
            event_type="RESEARCH_EXPERIMENT_FAILED",
            entity_type="research_experiment",
            entity_id=str(exp.id),
            actor="research_job_runner",
            payload={"status": "FAILED", "error_type": type(error).__name__},
            occurred_at=now_utc,
        )


def request_experiment_cancellation(
    *,
    factory: sessionmaker[Session] | None,
    fallback_session: Session | None,
    experiment_id: uuid.UUID,
    request_id: str,
    audit_service: AuditService,
) -> ResearchExperimentModel:
    """Atomically request cancellation on active jobs while protecting completed runs."""
    with open_job_session(factory, fallback_session) as sess:
        exp = sess.get(ResearchExperimentModel, experiment_id)
        if exp is None:
            raise ResourceNotFoundError(f"Research experiment '{experiment_id}' not found.")
        if exp.status in {"COMPLETED", "FAILED", "CANCELLED"}:
            raise ConflictError(
                f"Research experiment '{experiment_id}' is already terminal ('{exp.status}')."
            )

        stmt = (
            update(ResearchExperimentModel)
            .where(
                ResearchExperimentModel.id == experiment_id,
                ResearchExperimentModel.status.in_(("PENDING", "RUNNING", "CANCEL_REQUESTED")),
            )
            .values(cancel_requested=True, status="CANCEL_REQUESTED")
        )
        res = sess.execute(stmt)
        if getattr(res, "rowcount", 0) == 0:
            sess.refresh(exp)
            raise ConflictError(
                f"Research experiment '{experiment_id}' reached terminal state '{exp.status}'."
            )
        sess.flush()
        sess.refresh(exp)
        if exp.status in {"PENDING", "RUNNING", "CANCEL_REQUESTED"}:
            audit_service.record(
                sess,
                request_id=request_id,
                event_type="RESEARCH_EXPERIMENT_CANCEL_REQUESTED",
                entity_type="research_experiment",
                entity_id=str(exp.id),
                actor="research_job_runner",
                payload={"cancel_requested": True},
                occurred_at=datetime.now(UTC),
            )
        if factory is not None:
            sess.expunge(exp)
        out_exp: ResearchExperimentModel = exp
        return out_exp


def recover_abandoned_experiments(
    *,
    factory: sessionmaker[Session] | None,
    fallback_session: Session | None,
    request_id: str,
    audit_service: AuditService,
) -> list[ResearchExperimentModel]:
    """Safely reconcile abandoned PENDING/RUNNING/CANCEL_REQUESTED experiments not running live."""
    active_live = list_active_worker_ids()
    recovered: list[ResearchExperimentModel] = []
    now_utc = datetime.now(UTC)
    with open_job_session(factory, fallback_session) as sess:
        candidates = list(
            sess.execute(
                select(ResearchExperimentModel).where(
                    ResearchExperimentModel.status.in_(("PENDING", "RUNNING", "CANCEL_REQUESTED"))
                )
            )
            .scalars()
            .all()
        )
        for exp in candidates:
            if exp.id in active_live:
                continue
            new_status = "CANCELLED" if exp.cancel_requested else "FAILED"
            exp.status = new_status
            exp.completed_at = now_utc
            exp.error_message = (
                "Recovered abandoned research job after interruption/restart; terminated cleanly."
            )
            warnings = list(exp.warnings_json or [])
            warnings.append("Recovered after unexpected interruption during execution.")
            exp.warnings_json = warnings
            audit_service.record(
                sess,
                request_id=request_id,
                event_type="RESEARCH_EXPERIMENT_RECOVERED",
                entity_type="research_experiment",
                entity_id=str(exp.id),
                actor="research_recovery",
                payload={"recovered_to": new_status},
                occurred_at=now_utc,
            )
            recovered.append(exp)
        sess.flush()
        if factory is not None:
            for exp in recovered:
                sess.expunge(exp)
    return recovered


def launch_background_worker(
    *,
    experiment_id: uuid.UUID,
    worker_fn: Callable[[], Any],
) -> threading.Thread:
    """Spawn a tracked local background thread cleanly without Redis or external brokers."""

    def _run() -> None:
        register_active_worker(experiment_id)
        try:
            worker_fn()
        finally:
            unregister_active_worker(experiment_id)

    thread = threading.Thread(
        target=_run,
        name=f"phase5-job-{str(experiment_id)[:8]}",
        daemon=True,
    )
    with _ACTIVE_WORKERS_LOCK:
        _ACTIVE_WORKER_THREADS[experiment_id] = thread
    thread.start()
    return thread


def shutdown_research_workers(
    *,
    factory: sessionmaker[Session] | None,
    timeout_seconds: float = 5.0,
) -> int:
    """Cooperatively cancel live in-process workers and await graceful drain on app shutdown."""
    with _ACTIVE_WORKERS_LOCK:
        threads = list(_ACTIVE_WORKER_THREADS.items())
    if not threads:
        return 0

    audit = AuditService()
    for exp_id, _ in threads:
        if factory is not None:
            try:
                request_experiment_cancellation(
                    factory=factory,
                    fallback_session=None,
                    experiment_id=exp_id,
                    request_id="shutdown-drain",
                    audit_service=audit,
                )
            except Exception:  # noqa: BLE001, S110
                pass

    joined = 0
    for _, th in threads:
        th.join(timeout=timeout_seconds)
        if not th.is_alive():
            joined += 1

    if factory is not None:
        recover_abandoned_experiments(
            factory=factory,
            fallback_session=None,
            request_id="shutdown-recover",
            audit_service=audit,
        )
    return joined
