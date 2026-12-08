"""Authenticated read-only views of the runtime."""

from typing import Annotated, Iterator, Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response

from backend.core.auth import get_current_user
from backend.infrastructure.persistence.queue_repositories import QueueJobStatus
from backend.schemas.runtime import (
    RuntimeAccounts,
    RuntimePage,
    RuntimeQueueItem,
    RuntimeRun,
    RuntimeRunDetail,
    RuntimeStorage,
)
from backend.services import runtime_inspection
from tg_signer.core.flow_durable import ExecutionStatus


def _runtime_read(response: Response) -> Iterator[None]:
    response.headers["Cache-Control"] = "no-store"
    try:
        yield
    except runtime_inspection.RuntimeDataUnavailable as exc:
        raise HTTPException(status_code=503, detail="Runtime data unavailable") from exc


router = APIRouter(dependencies=[Depends(get_current_user), Depends(_runtime_read)])

# PostgreSQL and SQLite store query offsets as signed 64-bit integers.
Offset = Annotated[int, Query(ge=0, le=(1 << 63) - 1)]


@router.get("/queue", response_model=RuntimePage[RuntimeQueueItem])
def queue(
    status: Optional[QueueJobStatus] = None,
    limit: int = Query(default=20, ge=1, le=100),
    offset: Offset = 0,
) -> RuntimePage[RuntimeQueueItem]:
    return runtime_inspection.list_queue(status=status, limit=limit, offset=offset)


@router.get("/runs", response_model=RuntimePage[RuntimeRun])
def runs(
    status: Optional[ExecutionStatus] = None,
    limit: int = Query(default=20, ge=1, le=100),
    offset: Offset = 0,
) -> RuntimePage[RuntimeRun]:
    return runtime_inspection.list_runs(status=status, limit=limit, offset=offset)


@router.get("/runs/{run_id}", response_model=RuntimeRunDetail)
def run_detail(
    run_id: str = Path(max_length=64),
    limit: int = Query(default=50, ge=1, le=100),
    offset: Offset = 0,
    operation_offset: Offset = 0,
) -> RuntimeRunDetail:
    result = runtime_inspection.read_run(
        run_id, limit=limit, offset=offset, operation_offset=operation_offset
    )
    if result is None:
        raise HTTPException(status_code=404, detail="Runtime run not found")
    return result


@router.get("/accounts", response_model=RuntimeAccounts)
def accounts() -> RuntimeAccounts:
    return runtime_inspection.read_accounts()


@router.get("/storage", response_model=RuntimeStorage)
def storage() -> RuntimeStorage:
    return runtime_inspection.read_storage()
