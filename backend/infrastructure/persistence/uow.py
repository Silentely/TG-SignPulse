from __future__ import annotations

import time
from typing import Callable, Optional, TypeVar

from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from backend.core.database import get_session_local
from backend.infrastructure.persistence.execution_repositories import (
    CheckpointRepository,
    ExecutionRepository,
    OperationIntentRepository,
)
from backend.infrastructure.persistence.outbox_repository import EventOutboxRepository
from backend.infrastructure.persistence.queue_repositories import (
    ExecutionQueueRepository,
    SchedulePlanRepository,
)
from backend.infrastructure.persistence.repositories import (
    MigrationLedgerRepository,
    TaskHistoryRepository,
    TaskRepository,
    WildcardTombstoneRepository,
)

T = TypeVar("T")


def is_sqlite_busy_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return "database is locked" in msg or "sqlite_busy" in msg


def run_with_sqlite_retry(
    operation: Callable[[], T],
    *,
    max_retries: int = 5,
    base_delay: float = 0.03,
) -> T:
    """Retry transient SQLite lock contention errors with bounded linear/exp backoff."""
    attempts = max(1, int(max_retries))
    for attempt in range(attempts):
        try:
            return operation()
        except OperationalError as exc:
            if not is_sqlite_busy_error(exc) or attempt >= attempts - 1:
                raise
            time.sleep(base_delay * (attempt + 1))
    raise RuntimeError("unreachable")  # pragma: no cover


class UnitOfWork:
    """Single-transaction Unit of Work binding core persistence repositories."""

    def __init__(
        self,
        session_factory: Optional[sessionmaker] = None,
        *,
        immediate_write: bool = False,
    ) -> None:
        self._session_factory = session_factory or get_session_local()
        self._immediate_write = immediate_write
        self._session: Optional[Session] = None
        self._tasks: Optional[TaskRepository] = None
        self._histories: Optional[TaskHistoryRepository] = None
        self._migrations: Optional[MigrationLedgerRepository] = None
        self._tombstones: Optional[WildcardTombstoneRepository] = None
        self._executions: Optional[ExecutionRepository] = None
        self._checkpoints: Optional[CheckpointRepository] = None
        self._operation_intents: Optional[OperationIntentRepository] = None
        self._queue: Optional[ExecutionQueueRepository] = None
        self._schedule_plans: Optional[SchedulePlanRepository] = None
        self._outbox: Optional[EventOutboxRepository] = None

    @property
    def session(self) -> Session:
        if self._session is None:
            raise RuntimeError("UnitOfWork must be entered via 'with' before use")
        return self._session

    @property
    def tasks(self) -> TaskRepository:
        if self._tasks is None:
            self._tasks = TaskRepository(self.session)
        return self._tasks

    @property
    def histories(self) -> TaskHistoryRepository:
        if self._histories is None:
            self._histories = TaskHistoryRepository(self.session)
        return self._histories

    @property
    def migrations(self) -> MigrationLedgerRepository:
        if self._migrations is None:
            self._migrations = MigrationLedgerRepository(self.session)
        return self._migrations

    @property
    def tombstones(self) -> WildcardTombstoneRepository:
        if self._tombstones is None:
            self._tombstones = WildcardTombstoneRepository(self.session)
        return self._tombstones

    @property
    def executions(self) -> ExecutionRepository:
        if self._executions is None:
            self._executions = ExecutionRepository(self.session)
        return self._executions

    @property
    def checkpoints(self) -> CheckpointRepository:
        if self._checkpoints is None:
            self._checkpoints = CheckpointRepository(self.session)
        return self._checkpoints

    @property
    def operation_intents(self) -> OperationIntentRepository:
        if self._operation_intents is None:
            self._operation_intents = OperationIntentRepository(self.session)
        return self._operation_intents

    @property
    def queue(self) -> ExecutionQueueRepository:
        if self._queue is None:
            self._queue = ExecutionQueueRepository(self.session)
        return self._queue

    @property
    def schedule_plans(self) -> SchedulePlanRepository:
        if self._schedule_plans is None:
            self._schedule_plans = SchedulePlanRepository(self.session)
        return self._schedule_plans

    @property
    def outbox(self) -> EventOutboxRepository:
        if self._outbox is None:
            self._outbox = EventOutboxRepository(self.session)
        return self._outbox

    def __enter__(self) -> "UnitOfWork":
        self._session = self._session_factory()
        if self._immediate_write:
            try:
                bind = self._session.get_bind()
                if bind is not None and bind.dialect.name == "sqlite":
                    self._session.execute(text("BEGIN IMMEDIATE"))
            except BaseException:
                # __enter__ 抛错时 with 不会调用 __exit__，必须自行归还连接，
                # 否则重试路径会持续泄漏 checked-out session 直至连接池耗尽。
                self._session.close()
                self._session = None
                raise
        return self

    def commit(self) -> None:
        self.session.commit()

    def rollback(self) -> None:
        self.session.rollback()

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self._session is None:
            return
        try:
            if exc_type is not None:
                self._session.rollback()
        finally:
            self._session.close()
            self._session = None
            self._tasks = None
            self._histories = None
            self._migrations = None
            self._tombstones = None
            self._executions = None
            self._checkpoints = None
            self._operation_intents = None
            self._queue = None
            self._schedule_plans = None
            self._outbox = None
