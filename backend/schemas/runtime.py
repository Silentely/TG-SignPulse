"""Public read models for the runtime administration API."""

from datetime import datetime, timezone
from typing import Generic, Literal, Optional, TypeVar

from pydantic import BaseModel, Field, validator
from pydantic.generics import GenericModel

Item = TypeVar("Item")


class RuntimeRecord(BaseModel):
    class Config:
        orm_mode = True

    @validator(
        "created_at", "updated_at", "started_at", "finished_at", check_fields=False
    )
    def _utc_datetime(cls, value: Optional[datetime]) -> Optional[datetime]:
        # SQLite returns naïve values even for DateTime(timezone=True).
        if value is None:
            return None
        return value.replace(tzinfo=value.tzinfo or timezone.utc).astimezone(
            timezone.utc
        )


class RuntimePage(GenericModel, Generic[Item]):
    items: list[Item]
    has_more: bool


class RuntimeQueueItem(RuntimeRecord):
    job_id: str
    run_id: Optional[str] = Field(..., nullable=True)
    account_name: str
    task_name: str
    trigger_source: str
    priority: int
    status: str
    attempt: int
    max_attempts: int
    available_at: float
    lease_expires_at: Optional[float] = Field(..., nullable=True)
    created_at: datetime
    updated_at: datetime


class RuntimeRun(RuntimeRecord):
    run_id: str
    account_name: str
    task_name: str
    execution_status: str
    business_status: str
    config_revision: str
    workflow_version: str
    failure_code: Optional[str] = Field(..., nullable=True)
    created_at: datetime
    updated_at: datetime
    started_at: Optional[datetime] = Field(..., nullable=True)
    finished_at: Optional[datetime] = Field(..., nullable=True)


class RuntimeCheckpoint(RuntimeRecord):
    step_index: int
    current_node_id: str
    next_node_id: Optional[str] = Field(..., nullable=True)
    recoverable: bool
    non_recoverable_reason: str
    wait_kind: Optional[str] = Field(..., nullable=True)
    resume_deadline: Optional[float] = Field(..., nullable=True)
    created_at: datetime


class RuntimeOperation(RuntimeRecord):
    operation_id: str
    node_id: str
    kind: str
    state: str
    attempt: int
    updated_at: datetime


class RuntimeRunDetail(BaseModel):
    run: RuntimeRun
    checkpoints: RuntimePage[RuntimeCheckpoint]
    latest_checkpoint: Optional[RuntimeCheckpoint] = Field(..., nullable=True)
    uncertain_operations: RuntimePage[RuntimeOperation]


class RuntimeAccount(BaseModel):
    account_name: str
    connected_clients: int
    cooldown_until: Optional[float] = Field(..., nullable=True)
    cooldown_seconds: int


class RuntimeAccounts(BaseModel):
    items: list[RuntimeAccount]


class RuntimeMigration(RuntimeRecord):
    run_id: str
    status: str
    scanned_count: Optional[int] = Field(..., nullable=True)
    migrated_count: Optional[int] = Field(..., nullable=True)
    created_at: datetime


class RuntimeStorage(BaseModel):
    migration_mode: Literal["json", "orm"]
    task_storage: Literal["json"]
    latest_migration: Optional[RuntimeMigration] = Field(..., nullable=True)
