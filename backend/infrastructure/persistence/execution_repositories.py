from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Dict, List, Optional

from sqlalchemy import and_, func, or_, tuple_
from sqlalchemy.orm import Session, defer

from backend.infrastructure.persistence.time_utils import utc_now as _utc_now
from backend.models.execution import (
    FlowCheckpointModel,
    FlowOperationIntentModel,
    FlowRunModel,
)
from tg_signer.core.flow_durable import (
    BusinessResult,
    DurableCheckpoint,
    ExecutionSnapshot,
    ExecutionStatus,
    is_terminal_status,
    validate_status_transition,
)
from tg_signer.core.operation_receipts import OperationAttemptState

DURABLE_RUN_PRUNE_BATCH_SIZE = 500

_PRUNABLE_RUN_STATUSES = (
    ExecutionStatus.SUCCEEDED.value,
    ExecutionStatus.FAILED.value,
    ExecutionStatus.CANCELLED.value,
    ExecutionStatus.TIMED_OUT.value,
)


class ExecutionRepository:
    """Repository for FlowRunModel with strict state-machine and CAS protection."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def create_run(
        self,
        snapshot: ExecutionSnapshot,
        *,
        initial_status: ExecutionStatus = ExecutionStatus.PENDING,
        business_status: BusinessResult = BusinessResult.PENDING,
        now: Optional[datetime] = None,
    ) -> FlowRunModel:
        ts = now or _utc_now()
        row = FlowRunModel(
            run_id=snapshot.run_id,
            account_name=snapshot.account_name,
            task_name=snapshot.task_name,
            execution_status=initial_status.value,
            business_status=business_status.value,
            state_version=1,
            config_revision=snapshot.config_revision,
            workflow_version=snapshot.workflow_version,
            snapshot_sha256=snapshot.snapshot_sha256,
            snapshot_json=snapshot.to_json(),
            created_at=ts,
            updated_at=ts,
            started_at=ts if initial_status == ExecutionStatus.RUNNING else None,
        )
        self._session.add(row)
        self._session.flush()
        return row

    def _query_runs(self, *, metadata_only: bool):
        query = self._session.query(FlowRunModel)
        if metadata_only:
            query = query.options(
                defer(FlowRunModel.snapshot_json, raiseload=True),
                defer(FlowRunModel.error_message, raiseload=True),
            )
        return query

    def get_by_run_id(
        self, run_id: str, *, metadata_only: bool = False
    ) -> Optional[FlowRunModel]:
        return (
            self._query_runs(metadata_only=metadata_only)
            .filter_by(run_id=run_id)
            .first()
        )

    def get_snapshot(self, run_id: str) -> Optional[ExecutionSnapshot]:
        row = self.get_by_run_id(run_id)
        if row is None:
            return None
        return ExecutionSnapshot.from_json(row.snapshot_json)

    def cas_transition(
        self,
        run_id: str,
        *,
        expected_version: int,
        target_status: ExecutionStatus | str,
        business_status: Optional[BusinessResult | str] = None,
        failure_code: Optional[str] = None,
        error_message: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> bool:
        """Transition execution status with state-machine validation and CAS version."""
        row = self.get_by_run_id(run_id)
        if row is None:
            return False
        if row.state_version != expected_version:
            return False

        validated_target = validate_status_transition(
            row.execution_status, target_status
        )
        ts = now or _utc_now()
        payload: dict[str, object] = {
            "execution_status": validated_target.value,
            "state_version": expected_version + 1,
            "updated_at": ts,
        }
        if business_status is not None:
            coerced_biz = (
                business_status.value
                if isinstance(business_status, BusinessResult)
                else str(business_status)
            )
            payload["business_status"] = coerced_biz
        if failure_code is not None:
            payload["failure_code"] = failure_code
        if error_message is not None:
            payload["error_message"] = error_message
        if validated_target == ExecutionStatus.RUNNING and row.started_at is None:
            payload["started_at"] = ts
        if is_terminal_status(validated_target):
            payload["finished_at"] = ts

        updated = (
            self._session.query(FlowRunModel)
            .filter_by(run_id=run_id, state_version=expected_version)
            .update(payload)
        )
        if updated == 1:
            self._session.expire(row)
            return True
        return False

    def list_runs(
        self,
        *,
        account_name: Optional[str] = None,
        task_name: Optional[str] = None,
        execution_status: Optional[ExecutionStatus | str] = None,
        limit: int = 50,
        offset: int = 0,
        metadata_only: bool = False,
        before: tuple[datetime, int] | None = None,
    ) -> List[FlowRunModel]:
        """`before` 接受上一页最后一行的 `(created_at, id)`，边界不包含该行。"""
        if before is not None and (offset != 0 or limit <= 0):
            raise ValueError("游标分页要求 offset 为 0 且 limit 大于 0")

        query = self._query_runs(metadata_only=metadata_only)
        if account_name is not None:
            query = query.filter(FlowRunModel.account_name == account_name)
        if task_name is not None:
            query = query.filter(FlowRunModel.task_name == task_name)
        if execution_status is not None:
            status_val = (
                execution_status.value
                if isinstance(execution_status, ExecutionStatus)
                else str(execution_status)
            )
            query = query.filter(FlowRunModel.execution_status == status_val)
        if before is not None:
            query = query.filter(
                tuple_(FlowRunModel.created_at, FlowRunModel.id) < before
            )
        query = query.order_by(FlowRunModel.created_at.desc(), FlowRunModel.id.desc())
        if offset > 0:
            query = query.offset(offset)
        if limit > 0:
            query = query.limit(limit)
        return list(query.all())

    def list_recoverable_runs(self, *, limit: int = 50) -> List[FlowRunModel]:
        recoverable_states = [
            ExecutionStatus.INTERRUPTED.value,
            ExecutionStatus.WAITING.value,
            ExecutionStatus.PAUSED.value,
            ExecutionStatus.RETRYING.value,
        ]
        return list(
            self._session.query(FlowRunModel)
            .filter(FlowRunModel.execution_status.in_(recoverable_states))
            .order_by(FlowRunModel.updated_at.asc())
            .limit(limit)
            .all()
        )

    def prune_expired_runs(self, before: datetime) -> int:
        """Delete one batch and its dependent rows. SQLite callers use BEGIN IMMEDIATE."""
        query = self._session.query(FlowRunModel.run_id).filter(
            FlowRunModel.execution_status.in_(_PRUNABLE_RUN_STATUSES),
            FlowRunModel.finished_at < before,
        )
        if self._session.get_bind().dialect.name == "postgresql":
            query = query.with_for_update(skip_locked=True)
        run_ids = [
            run_id
            for (run_id,) in query.order_by(FlowRunModel.finished_at, FlowRunModel.id)
            .limit(DURABLE_RUN_PRUNE_BATCH_SIZE)
            .all()
        ]
        if not run_ids:
            return 0

        # 聊天检查点及操作回执使用 root:chat:… 或 root:摘要。
        # 按根键长度分组做精确匹配，避免把 run_id 里的下划线当作 LIKE 通配符。
        prefixes: dict[int, list[str]] = {}
        for run_id in run_ids:
            prefixes.setdefault(len(run_id) + 1, []).append(f"{run_id}:")
        for model in (FlowCheckpointModel, FlowOperationIntentModel):
            self._session.query(model).filter(
                or_(
                    *(
                        func.substr(model.run_id + ":", 1, length).in_(keys)
                        for length, keys in prefixes.items()
                    )
                )
            ).delete(synchronize_session=False)
        self._session.query(FlowRunModel).filter(
            FlowRunModel.run_id.in_(run_ids)
        ).delete(synchronize_session=False)
        return len(run_ids)


class CheckpointRepository:
    """Repository for durable PulseFlow node checkpoints."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def save_checkpoint(
        self,
        checkpoint: DurableCheckpoint,
        *,
        now: Optional[datetime] = None,
    ) -> FlowCheckpointModel:
        ts = now or _utc_now()
        existing = (
            self._session.query(FlowCheckpointModel)
            .filter_by(run_id=checkpoint.run_id, step_index=checkpoint.step_index)
            .first()
        )
        serialized = json.dumps(
            checkpoint.to_dict(), ensure_ascii=False, sort_keys=True
        )
        wait_kind = (
            checkpoint.wait_condition.kind.value
            if checkpoint.wait_condition is not None
            else None
        )
        resume_deadline = (
            checkpoint.wait_condition.resume_deadline
            if checkpoint.wait_condition is not None
            else None
        )
        if existing is not None:
            existing.current_node_id = checkpoint.current_node_id
            existing.next_node_id = checkpoint.next_node_id
            existing.workflow_version = checkpoint.workflow_version
            existing.recoverable = checkpoint.recoverable
            existing.non_recoverable_reason = checkpoint.non_recoverable_reason
            existing.wait_kind = wait_kind
            existing.resume_deadline = resume_deadline
            existing.checkpoint_json = serialized
            self._session.flush()
            return existing

        row = FlowCheckpointModel(
            run_id=checkpoint.run_id,
            step_index=checkpoint.step_index,
            current_node_id=checkpoint.current_node_id,
            next_node_id=checkpoint.next_node_id,
            workflow_version=checkpoint.workflow_version,
            recoverable=checkpoint.recoverable,
            non_recoverable_reason=checkpoint.non_recoverable_reason,
            wait_kind=wait_kind,
            resume_deadline=resume_deadline,
            checkpoint_json=serialized,
            created_at=ts,
        )
        self._session.add(row)
        self._session.flush()
        return row

    def _query_run_checkpoints(self, run_id: str, *, metadata_only: bool):
        query = self._session.query(FlowCheckpointModel).filter_by(run_id=run_id)
        if metadata_only:
            query = query.options(
                defer(FlowCheckpointModel.checkpoint_json, raiseload=True)
            )
        return query

    def get_latest_metadata(self, run_id: str) -> Optional[FlowCheckpointModel]:
        return (
            self._query_run_checkpoints(run_id, metadata_only=True)
            .order_by(FlowCheckpointModel.step_index.desc())
            .first()
        )

    def list_metadata(
        self, run_id: str, *, limit: int, offset: int
    ) -> List[FlowCheckpointModel]:
        return (
            self._query_run_checkpoints(run_id, metadata_only=True)
            .order_by(FlowCheckpointModel.step_index.asc())
            .offset(offset)
            .limit(limit)
            .all()
        )

    def get_latest(self, run_id: str) -> Optional[DurableCheckpoint]:
        row = (
            self._query_run_checkpoints(run_id, metadata_only=False)
            .order_by(FlowCheckpointModel.step_index.desc())
            .first()
        )
        if row is None:
            return None
        return DurableCheckpoint.from_dict(json.loads(row.checkpoint_json))

    def list_for_run(self, run_id: str) -> List[DurableCheckpoint]:
        rows = (
            self._query_run_checkpoints(run_id, metadata_only=False)
            .order_by(FlowCheckpointModel.step_index.asc())
            .all()
        )
        return [
            DurableCheckpoint.from_dict(json.loads(r.checkpoint_json)) for r in rows
        ]

    def distinct_run_ids_for_prefix(self, run_id_prefix: str) -> List[str]:
        rows = (
            self._session.query(FlowCheckpointModel.run_id)
            .filter(FlowCheckpointModel.run_id.like(f"{run_id_prefix}%"))
            .distinct()
            .all()
        )
        return [str(r[0]) for r in rows]

    def list_due_waits(
        self, now_ts: float, *, limit: int = 50
    ) -> List[DurableCheckpoint]:
        latest_per_run = (
            self._session.query(
                FlowCheckpointModel.run_id.label("run_id"),
                func.max(FlowCheckpointModel.step_index).label("max_step"),
            )
            .group_by(FlowCheckpointModel.run_id)
            .subquery()
        )
        waiting_states = [
            ExecutionStatus.WAITING.value,
            ExecutionStatus.RETRYING.value,
        ]
        rows = (
            self._session.query(FlowCheckpointModel)
            .join(
                latest_per_run,
                and_(
                    FlowCheckpointModel.run_id == latest_per_run.c.run_id,
                    FlowCheckpointModel.step_index == latest_per_run.c.max_step,
                ),
            )
            .join(FlowRunModel, FlowCheckpointModel.run_id == FlowRunModel.run_id)
            .filter(
                FlowRunModel.execution_status.in_(waiting_states),
                FlowCheckpointModel.resume_deadline.isnot(None),
                FlowCheckpointModel.resume_deadline <= now_ts,
                FlowCheckpointModel.recoverable.is_(True),
            )
            .order_by(
                FlowCheckpointModel.resume_deadline.asc(),
                FlowCheckpointModel.id.asc(),
            )
            .limit(limit)
            .all()
        )
        return [
            DurableCheckpoint.from_dict(json.loads(r.checkpoint_json)) for r in rows
        ]


class OperationIntentRepository:
    """Repository for external side-effect intents and receipts."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def record_planned(
        self,
        *,
        operation_id: str,
        run_id: str,
        node_id: str,
        attempt: int = 1,
        kind: str = "telegram",
        evidence: Optional[Dict[str, Any]] = None,
        now: Optional[datetime] = None,
    ) -> FlowOperationIntentModel:
        ts = now or _utc_now()
        existing = self.get_by_operation_id(operation_id)
        serialized = (
            json.dumps(evidence, ensure_ascii=False, sort_keys=True)
            if evidence is not None
            else None
        )
        if existing is not None:
            if serialized is not None:
                existing.evidence_json = serialized
            existing.updated_at = ts
            self._session.flush()
            return existing

        row = FlowOperationIntentModel(
            operation_id=operation_id,
            run_id=run_id,
            node_id=node_id,
            attempt=int(attempt),
            kind=kind,
            state=OperationAttemptState.NOT_STARTED.value,
            remote_id=None,
            evidence_json=serialized,
            created_at=ts,
            updated_at=ts,
        )
        self._session.add(row)
        self._session.flush()
        return row

    def record_attempted(
        self,
        *,
        operation_id: str,
        run_id: str,
        node_id: str,
        attempt: int = 1,
        kind: str = "telegram",
        evidence: Optional[Dict[str, Any]] = None,
        now: Optional[datetime] = None,
    ) -> FlowOperationIntentModel:
        """Single-transaction upsert recording an operation intent directly as ATTEMPTED."""
        ts = now or _utc_now()
        existing = self.get_by_operation_id(operation_id)
        if existing is not None:
            existing.state = OperationAttemptState.ATTEMPTED.value
            if evidence is not None:
                merged: Dict[str, Any] = {}
                if existing.evidence_json:
                    try:
                        merged.update(json.loads(existing.evidence_json))
                    except Exception:
                        pass
                merged.update(evidence)
                existing.evidence_json = json.dumps(
                    merged, ensure_ascii=False, sort_keys=True
                )
            existing.updated_at = ts
            self._session.flush()
            return existing

        serialized = (
            json.dumps(evidence, ensure_ascii=False, sort_keys=True)
            if evidence is not None
            else None
        )
        row = FlowOperationIntentModel(
            operation_id=operation_id,
            run_id=run_id,
            node_id=node_id,
            attempt=int(attempt),
            kind=kind,
            state=OperationAttemptState.ATTEMPTED.value,
            remote_id=None,
            evidence_json=serialized,
            created_at=ts,
            updated_at=ts,
        )
        self._session.add(row)
        self._session.flush()
        return row

    def mark_not_started(
        self,
        operation_id: str,
        *,
        evidence: Optional[Dict[str, Any]] = None,
        now: Optional[datetime] = None,
    ) -> Optional[FlowOperationIntentModel]:
        return self.update_state(
            operation_id,
            state=OperationAttemptState.NOT_STARTED,
            evidence=evidence,
            now=now,
        )

    def update_state(
        self,
        operation_id: str,
        *,
        state: OperationAttemptState | str,
        remote_id: Optional[str] = None,
        evidence: Optional[Dict[str, Any]] = None,
        now: Optional[datetime] = None,
    ) -> Optional[FlowOperationIntentModel]:
        row = self.get_by_operation_id(operation_id)
        if row is None:
            return None
        ts = now or _utc_now()
        state_val = (
            state.value if isinstance(state, OperationAttemptState) else str(state)
        )
        row.state = state_val
        if remote_id is not None:
            row.remote_id = remote_id
        if evidence is not None:
            merged: Dict[str, Any] = {}
            if row.evidence_json:
                try:
                    merged.update(json.loads(row.evidence_json))
                except Exception:
                    pass
            merged.update(evidence)
            row.evidence_json = json.dumps(merged, ensure_ascii=False, sort_keys=True)
        row.updated_at = ts
        self._session.flush()
        return row

    def mark_attempted(
        self,
        operation_id: str,
        *,
        evidence: Optional[Dict[str, Any]] = None,
        now: Optional[datetime] = None,
    ) -> Optional[FlowOperationIntentModel]:
        return self.update_state(
            operation_id,
            state=OperationAttemptState.ATTEMPTED,
            evidence=evidence,
            now=now,
        )

    def mark_confirmed(
        self,
        operation_id: str,
        *,
        remote_id: Optional[str] = None,
        evidence: Optional[Dict[str, Any]] = None,
        now: Optional[datetime] = None,
    ) -> Optional[FlowOperationIntentModel]:
        return self.update_state(
            operation_id,
            state=OperationAttemptState.CONFIRMED,
            remote_id=remote_id,
            evidence=evidence,
            now=now,
        )

    def mark_unknown(
        self,
        operation_id: str,
        *,
        evidence: Optional[Dict[str, Any]] = None,
        now: Optional[datetime] = None,
    ) -> Optional[FlowOperationIntentModel]:
        return self.update_state(
            operation_id,
            state=OperationAttemptState.UNKNOWN,
            evidence=evidence,
            now=now,
        )

    def get_by_operation_id(
        self, operation_id: str
    ) -> Optional[FlowOperationIntentModel]:
        return (
            self._session.query(FlowOperationIntentModel)
            .filter_by(operation_id=operation_id)
            .first()
        )

    def list_for_run(self, run_id: str) -> List[FlowOperationIntentModel]:
        return list(
            self._session.query(FlowOperationIntentModel)
            .filter_by(run_id=run_id)
            .order_by(FlowOperationIntentModel.id.asc())
            .all()
        )

    def list_uncertain_for_run(
        self,
        run_id: str,
        *,
        limit: Optional[int] = None,
        offset: int = 0,
        metadata_only: bool = False,
    ) -> List[FlowOperationIntentModel]:
        uncertain_states = [
            OperationAttemptState.ATTEMPTED.value,
            OperationAttemptState.UNKNOWN.value,
        ]
        query = (
            self._session.query(FlowOperationIntentModel)
            .filter(
                FlowOperationIntentModel.run_id == run_id,
                FlowOperationIntentModel.state.in_(uncertain_states),
            )
            .order_by(FlowOperationIntentModel.id.asc())
        )
        if metadata_only:
            query = query.options(
                defer(FlowOperationIntentModel.evidence_json, raiseload=True),
                defer(FlowOperationIntentModel.remote_id, raiseload=True),
            )
        return query.offset(offset).limit(limit).all()

    def distinct_run_ids_for_prefix(self, run_id_prefix: str) -> List[str]:
        rows = (
            self._session.query(FlowOperationIntentModel.run_id)
            .filter(FlowOperationIntentModel.run_id.like(f"{run_id_prefix}%"))
            .distinct()
            .all()
        )
        return [str(r[0]) for r in rows]
