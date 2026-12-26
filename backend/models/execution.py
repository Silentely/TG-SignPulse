from __future__ import annotations

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)

from backend.core.database import Base


class FlowRunModel(Base):
    """Persistent PulseFlow execution record with immutable snapshot & CAS version."""

    __tablename__ = "flow_runs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_id = Column(String(64), unique=True, nullable=False, index=True)
    account_name = Column(String(128), nullable=False, index=True)
    task_name = Column(String(128), nullable=False, index=True)
    execution_status = Column(String(32), nullable=False, index=True)
    business_status = Column(String(32), nullable=False, default="pending")
    state_version = Column(Integer, nullable=False, default=1)
    config_revision = Column(String(64), nullable=False, default="")
    workflow_version = Column(String(32), nullable=False, default="pulseflow-v4")
    snapshot_sha256 = Column(String(64), nullable=False)
    snapshot_json = Column(Text, nullable=False)
    failure_code = Column(String(64), nullable=True)
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=False)
    started_at = Column(DateTime(timezone=True), nullable=True)
    finished_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_flow_runs_account_status", "account_name", "execution_status"),
        Index("ix_flow_runs_task_created", "account_name", "task_name", "created_at"),
        Index("ix_flow_runs_created_id", "created_at", "id"),
        Index("ix_flow_runs_status_created_id", "execution_status", "created_at", "id"),
    )


class FlowCheckpointModel(Base):
    """Durable node-level checkpoint for safe PulseFlow resume & wait recovery."""

    __tablename__ = "flow_checkpoints"

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_id = Column(String(64), nullable=False, index=True)
    step_index = Column(Integer, nullable=False)
    current_node_id = Column(String(128), nullable=False)
    next_node_id = Column(String(128), nullable=True)
    workflow_version = Column(String(32), nullable=False, default="pulseflow-v4")
    recoverable = Column(Boolean, nullable=False, default=True)
    non_recoverable_reason = Column(String(128), nullable=False, default="")
    wait_kind = Column(String(32), nullable=True)
    resume_deadline = Column(Float, nullable=True, index=True)
    checkpoint_json = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        UniqueConstraint("run_id", "step_index", name="uq_flow_checkpoint_run_step"),
        Index("ix_flow_checkpoint_run_latest", "run_id", "step_index"),
    )


class FlowOperationIntentModel(Base):
    """External side-effect intent and receipt ledger (used by Batch 3b)."""

    __tablename__ = "flow_operation_intents"

    id = Column(Integer, primary_key=True, autoincrement=True)
    operation_id = Column(String(128), unique=True, nullable=False, index=True)
    run_id = Column(String(64), nullable=False, index=True)
    node_id = Column(String(128), nullable=False)
    attempt = Column(Integer, nullable=False, default=1)
    kind = Column(String(64), nullable=False)
    state = Column(String(32), nullable=False, index=True)
    remote_id = Column(String(128), nullable=True)
    evidence_json = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        Index("ix_flow_op_intent_run_node", "run_id", "node_id", "attempt"),
    )


class ExecutionQueueItemModel(Base):
    """Persistent execution queue entry with lease, heartbeat, and fencing token (Phase 5)."""

    __tablename__ = "execution_queue"

    id = Column(Integer, primary_key=True, autoincrement=True)
    job_id = Column(String(64), unique=True, nullable=False, index=True)
    run_id = Column(String(64), nullable=True, index=True)
    account_name = Column(String(128), nullable=False, index=True)
    task_name = Column(String(128), nullable=False, index=True)
    trigger_source = Column(String(32), nullable=False, index=True)
    idempotency_key = Column(String(192), nullable=False, index=True)
    priority = Column(Integer, nullable=False, default=0, index=True)
    status = Column(String(32), nullable=False, default="queued", index=True)
    available_at = Column(Float, nullable=False, index=True)
    expires_at = Column(Float, nullable=True, index=True)
    lease_owner = Column(String(128), nullable=True, index=True)
    lease_expires_at = Column(Float, nullable=True, index=True)
    fencing_token = Column(Integer, nullable=False, default=0)
    attempt = Column(Integer, nullable=False, default=0)
    max_attempts = Column(Integer, nullable=False, default=3)
    payload_json = Column(Text, nullable=True)
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=False)
    started_at = Column(DateTime(timezone=True), nullable=True)
    finished_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_exec_queue_claim", "status", "available_at", "priority"),
        Index("ix_exec_queue_account_status", "account_name", "status"),
        Index("ix_exec_queue_idem_status", "idempotency_key", "status"),
    )


class SchedulePlanModel(Base):
    """Persisted scheduled/random-window execution plan surviving restarts (Phase 5)."""

    __tablename__ = "schedule_plans"

    id = Column(Integer, primary_key=True, autoincrement=True)
    plan_key = Column(String(192), unique=True, nullable=False, index=True)
    account_name = Column(String(128), nullable=False, index=True)
    task_name = Column(String(128), nullable=False, index=True)
    local_date = Column(String(16), nullable=False, index=True)
    timezone_name = Column(String(64), nullable=False)
    config_revision = Column(String(64), nullable=False, default="")
    schedule_kind = Column(String(32), nullable=False)
    planned_run_at = Column(Float, nullable=False, index=True)
    window_start_at = Column(Float, nullable=True)
    window_end_at = Column(Float, nullable=True)
    status = Column(String(32), nullable=False, default="planned", index=True)
    dispatched_job_id = Column(String(64), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        Index("ix_schedule_plan_acct_date", "account_name", "task_name", "local_date"),
    )


class EventOutboxModel(Base):
    """Transactional Outbox for reliable domain/integration event delivery (Phase 6)."""

    __tablename__ = "event_outbox"

    id = Column(Integer, primary_key=True, autoincrement=True)
    event_id = Column(String(64), unique=True, nullable=False, index=True)
    idempotency_key = Column(String(192), unique=True, nullable=False, index=True)
    event_type = Column(String(96), nullable=False, index=True)
    layer = Column(String(32), nullable=False, index=True)
    schema_version = Column(String(16), nullable=False, default="1.0")
    correlation_id = Column(String(128), nullable=False, default="", index=True)
    run_id = Column(String(64), nullable=True, index=True)
    task_id = Column(String(128), nullable=True, index=True)
    account_id = Column(String(128), nullable=True, index=True)
    source = Column(String(64), nullable=False, default="")
    payload_json = Column(Text, nullable=False)
    status = Column(String(32), nullable=False, default="pending", index=True)
    attempt = Column(Integer, nullable=False, default=0)
    max_attempts = Column(Integer, nullable=False, default=5)
    next_attempt_at = Column(Float, nullable=False, index=True)
    last_error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=False)
    delivered_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_event_outbox_due", "status", "next_attempt_at"),
        Index("ix_event_outbox_type_status", "event_type", "status"),
    )
