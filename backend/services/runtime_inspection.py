"""Read sanitized runtime metadata through persistence and Telegram adapters."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import Iterator, TypeVar

from sqlalchemy.exc import SQLAlchemyError

from backend.core.config import get_settings
from backend.core.database import get_session_local
from backend.infrastructure.persistence.migration import StorageMigrationOrchestrator
from backend.infrastructure.persistence.queue_repositories import QueueJobStatus
from backend.infrastructure.persistence.uow import UnitOfWork
from backend.schemas.runtime import (
    RuntimeAccount,
    RuntimeAccounts,
    RuntimeCheckpoint,
    RuntimeMigration,
    RuntimeOperation,
    RuntimePage,
    RuntimeQueueItem,
    RuntimeRecord,
    RuntimeRun,
    RuntimeRunDetail,
    RuntimeStorage,
)
from backend.services.flood_backoff import get_flood_backoff_manager
from tg_signer.core.client import count_connected_clients_by_account
from tg_signer.core.flow_durable import ExecutionStatus

logger = logging.getLogger(__name__)
Record = TypeVar("Record", bound=RuntimeRecord)


class RuntimeDataUnavailable(RuntimeError):
    """Persistent runtime records could not be read."""


@contextmanager
def _read_uow() -> Iterator[UnitOfWork]:
    try:
        with UnitOfWork(get_session_local()) as uow:
            yield uow
    except SQLAlchemyError as exc:
        logger.warning("无法读取运行时记录 (%s)", type(exc).__name__)
        raise RuntimeDataUnavailable from exc


def _page(record: type[Record], rows: list, limit: int) -> RuntimePage[Record]:
    return RuntimePage[Record](
        items=[record.from_orm(row) for row in rows[:limit]],
        has_more=len(rows) > limit,
    )


def list_queue(
    *, status: QueueJobStatus | None, limit: int, offset: int
) -> RuntimePage[RuntimeQueueItem]:
    with _read_uow() as uow:
        rows = uow.queue.list_recent_metadata(
            status=status, limit=limit + 1, offset=offset
        )
        return _page(RuntimeQueueItem, rows, limit)


def list_runs(
    *, status: ExecutionStatus | None, limit: int, offset: int
) -> RuntimePage[RuntimeRun]:
    with _read_uow() as uow:
        rows = uow.executions.list_runs(
            execution_status=status, limit=limit + 1, offset=offset, metadata_only=True
        )
        return _page(RuntimeRun, rows, limit)


def read_run(
    run_id: str, *, limit: int, offset: int, operation_offset: int
) -> RuntimeRunDetail | None:
    with _read_uow() as uow:
        run = uow.executions.get_by_run_id(run_id, metadata_only=True)
        if run is None:
            return None
        latest = uow.checkpoints.get_latest_metadata(run_id)
        checkpoints = uow.checkpoints.list_metadata(
            run_id, limit=limit + 1, offset=offset
        )
        uncertain = uow.operation_intents.list_uncertain_for_run(
            run_id, limit=limit + 1, offset=operation_offset, metadata_only=True
        )
        return RuntimeRunDetail(
            run=RuntimeRun.from_orm(run),
            checkpoints=_page(RuntimeCheckpoint, checkpoints, limit),
            latest_checkpoint=RuntimeCheckpoint.from_orm(latest) if latest else None,
            uncertain_operations=_page(RuntimeOperation, uncertain, limit),
        )


def read_accounts() -> RuntimeAccounts:
    connected = count_connected_clients_by_account(get_settings().resolve_session_dir())
    cooldowns = get_flood_backoff_manager().get_all_cooling_accounts()
    items = []
    for name in sorted(connected.keys() | cooldowns.keys()):
        cooldown = cooldowns.get(name, {})
        items.append(
            RuntimeAccount(
                account_name=name,
                connected_clients=connected.get(name, 0),
                cooldown_until=cooldown.get("cooldown_until"),
                cooldown_seconds=cooldown.get("remaining_seconds", 0),
            )
        )
    return RuntimeAccounts(items=items)


def read_storage() -> RuntimeStorage:
    signs_dir = get_settings().resolve_workdir() / "signs"
    migration = StorageMigrationOrchestrator(signs_dir)
    with _read_uow() as uow:
        runs = uow.migrations.list_runs(limit=1)
        latest = RuntimeMigration.from_orm(runs[0]) if runs else None
    return RuntimeStorage(
        migration_mode=migration.get_storage_mode(),
        # The migration marker reflects the orchestrator state. The live sign-task
        # service still reads JSON files as its authority.
        task_storage="json",
        latest_migration=latest,
    )
