"""Repositories for persistent ExecutionQueue and SchedulePlan (Phase 5)."""

from __future__ import annotations

import json
import time
from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import func
from sqlalchemy.orm import Session, defer

from backend.infrastructure.persistence.execution_repositories import (
    ExecutionRepository,
)
from backend.infrastructure.persistence.time_utils import utc_now as _utc_now
from backend.models.execution import ExecutionQueueItemModel, SchedulePlanModel
from tg_signer.core.flow_durable import ExecutionStatus, is_terminal_status


class QueueJobStatus(str, Enum):
    QUEUED = "queued"
    LEASED = "leased"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


ACTIVE_QUEUE_STATUSES = (
    QueueJobStatus.QUEUED.value,
    QueueJobStatus.LEASED.value,
    QueueJobStatus.RUNNING.value,
)

IN_FLIGHT_QUEUE_STATUSES = (
    QueueJobStatus.LEASED.value,
    QueueJobStatus.RUNNING.value,
)

TERMINAL_QUEUE_STATUSES = (
    QueueJobStatus.SUCCEEDED.value,
    QueueJobStatus.FAILED.value,
    QueueJobStatus.CANCELLED.value,
    QueueJobStatus.EXPIRED.value,
)


class QueueCapacityExceededError(RuntimeError):
    """Raised when the persistent execution queue reaches its configured depth cap."""

    failure_code = "queue_capacity_exceeded"
    retryable = True


class ExecutionQueueRepository:
    """Atomic, fencing-token-protected repository for ExecutionQueueItemModel."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def get_by_job_id(self, job_id: str) -> Optional[ExecutionQueueItemModel]:
        return (
            self._session.query(ExecutionQueueItemModel)
            .filter_by(job_id=job_id)
            .first()
        )

    def list_recent_metadata(
        self,
        *,
        status: Optional[QueueJobStatus],
        limit: int,
        offset: int = 0,
        before_id: int | None = None,
    ) -> List[ExecutionQueueItemModel]:
        """`before_id` 接受上一页最后一行的主键，边界不包含该行。"""
        if before_id is not None and (offset != 0 or limit <= 0):
            raise ValueError("游标分页要求 offset 为 0 且 limit 大于 0")

        query = self._session.query(ExecutionQueueItemModel).options(
            defer(ExecutionQueueItemModel.payload_json, raiseload=True),
            defer(ExecutionQueueItemModel.error_message, raiseload=True),
            defer(ExecutionQueueItemModel.idempotency_key, raiseload=True),
            defer(ExecutionQueueItemModel.lease_owner, raiseload=True),
            defer(ExecutionQueueItemModel.fencing_token, raiseload=True),
        )
        if status is not None:
            query = query.filter(ExecutionQueueItemModel.status == status.value)
        query = query.order_by(ExecutionQueueItemModel.id.desc())
        if before_id is not None:
            query = query.filter(ExecutionQueueItemModel.id < before_id)
        elif offset:
            query = query.offset(offset)
        return query.limit(limit).all()

    def find_active_by_idempotency_key(
        self, idempotency_key: str
    ) -> Optional[ExecutionQueueItemModel]:
        return (
            self._session.query(ExecutionQueueItemModel)
            .filter(
                ExecutionQueueItemModel.idempotency_key == idempotency_key,
                ExecutionQueueItemModel.status.in_(ACTIVE_QUEUE_STATUSES),
            )
            .first()
        )

    def count_active(self) -> int:
        return int(
            self._session.query(func.count(ExecutionQueueItemModel.id))
            .filter(ExecutionQueueItemModel.status.in_(ACTIVE_QUEUE_STATUSES))
            .scalar()
            or 0
        )

    def enqueue(
        self,
        *,
        job_id: str,
        account_name: str,
        task_name: str,
        trigger_source: str,
        idempotency_key: str,
        run_id: Optional[str] = None,
        priority: int = 0,
        available_at: Optional[float] = None,
        expires_at: Optional[float] = None,
        max_attempts: int = 3,
        payload: Optional[Dict[str, Any]] = None,
        max_queue_depth: Optional[int] = None,
        now: Optional[datetime] = None,
    ) -> Tuple[ExecutionQueueItemModel, bool]:
        """Enqueue a job idempotently. Returns ``(row, created)``."""
        existing = self.find_active_by_idempotency_key(idempotency_key)
        if existing is not None:
            return existing, False

        if max_queue_depth is not None and self.count_active() >= int(max_queue_depth):
            raise QueueCapacityExceededError(
                f"Execution queue capacity reached ({max_queue_depth})"
            )

        ts = now or _utc_now()
        avail = time.time() if available_at is None else float(available_at)
        row = ExecutionQueueItemModel(
            job_id=job_id,
            run_id=run_id,
            account_name=account_name,
            task_name=task_name,
            trigger_source=trigger_source,
            idempotency_key=idempotency_key,
            priority=int(priority),
            status=QueueJobStatus.QUEUED.value,
            available_at=avail,
            expires_at=float(expires_at) if expires_at is not None else None,
            lease_owner=None,
            lease_expires_at=None,
            fencing_token=0,
            attempt=0,
            max_attempts=max(1, int(max_attempts)),
            payload_json=(
                json.dumps(payload, ensure_ascii=False, sort_keys=True)
                if payload is not None
                else None
            ),
            error_message=None,
            created_at=ts,
            updated_at=ts,
        )
        self._session.add(row)
        self._session.flush()
        return row, True

    def expire_overdue(self, now_ts: float, *, now: Optional[datetime] = None) -> int:
        """Mark queued jobs whose ``expires_at <= now_ts`` as expired and sync FlowRunModel."""
        ts = now or _utc_now()
        overdue_rows = list(
            self._session.query(ExecutionQueueItemModel)
            .filter(
                ExecutionQueueItemModel.status == QueueJobStatus.QUEUED.value,
                ExecutionQueueItemModel.expires_at.isnot(None),
                ExecutionQueueItemModel.expires_at <= now_ts,
            )
            .all()
        )
        if not overdue_rows:
            return 0

        exec_repo = ExecutionRepository(self._session)
        expired_count = 0
        for row in overdue_rows:
            prev_token = row.fencing_token
            run_id = row.run_id
            updated = (
                self._session.query(ExecutionQueueItemModel)
                .filter_by(
                    id=row.id,
                    status=QueueJobStatus.QUEUED.value,
                    fencing_token=prev_token,
                )
                .update(
                    {
                        "status": QueueJobStatus.EXPIRED.value,
                        "fencing_token": prev_token + 1,
                        "error_message": "Job expired before execution",
                        "updated_at": ts,
                        "finished_at": ts,
                    }
                )
            )
            if updated == 1:
                expired_count += 1
                self._session.expire(row)
                if run_id:
                    run_row = exec_repo.get_by_run_id(run_id)
                    if run_row is not None and not is_terminal_status(
                        run_row.execution_status
                    ):
                        target = (
                            ExecutionStatus.FAILED
                            if run_row.execution_status == ExecutionStatus.PENDING.value
                            else ExecutionStatus.TIMED_OUT
                        )
                        exec_repo.cas_transition(
                            run_id,
                            expected_version=run_row.state_version,
                            target_status=target,
                            failure_code="queue_job_expired",
                            error_message="Job expired before execution",
                            now=ts,
                        )
        return expired_count

    def reclaim_expired_leases(
        self, now_ts: float, *, now: Optional[datetime] = None
    ) -> Tuple[int, int]:
        """Reclaim leases whose ``lease_expires_at <= now_ts``, bump fencing_token, and sync FlowRunModel.

        Returns ``(requeued_count, failed_count)``.
        """
        ts = now or _utc_now()
        stale_rows = list(
            self._session.query(ExecutionQueueItemModel)
            .filter(
                ExecutionQueueItemModel.status.in_(IN_FLIGHT_QUEUE_STATUSES),
                ExecutionQueueItemModel.lease_expires_at.isnot(None),
                ExecutionQueueItemModel.lease_expires_at <= now_ts,
            )
            .all()
        )
        exec_repo = ExecutionRepository(self._session)
        requeued = 0
        failed = 0
        for row in stale_rows:
            prev_token = row.fencing_token
            run_id = row.run_id
            if row.attempt < row.max_attempts:
                updated = (
                    self._session.query(ExecutionQueueItemModel)
                    .filter(
                        ExecutionQueueItemModel.id == row.id,
                        ExecutionQueueItemModel.fencing_token == prev_token,
                        # 复检租约：读取与更新之间可能已被 worker 续租或完成，
                        # 仅凭 fencing_token 会把已完成作业错误复活。
                        ExecutionQueueItemModel.status.in_(IN_FLIGHT_QUEUE_STATUSES),
                        ExecutionQueueItemModel.lease_expires_at.isnot(None),
                        ExecutionQueueItemModel.lease_expires_at <= now_ts,
                    )
                    .update(
                        {
                            "status": QueueJobStatus.QUEUED.value,
                            "lease_owner": None,
                            "lease_expires_at": None,
                            "fencing_token": prev_token + 1,
                            "error_message": "Previous worker lease expired; requeued",
                            "updated_at": ts,
                        }
                    )
                )
                if updated == 1:
                    requeued += 1
                    self._session.expire(row)
                    if run_id:
                        run_row = exec_repo.get_by_run_id(run_id)
                        if (
                            run_row is not None
                            and run_row.execution_status
                            == ExecutionStatus.RUNNING.value
                        ):
                            exec_repo.cas_transition(
                                run_id,
                                expected_version=run_row.state_version,
                                target_status=ExecutionStatus.RETRYING,
                                error_message="Previous worker lease expired; requeued",
                                now=ts,
                            )
            else:
                updated = (
                    self._session.query(ExecutionQueueItemModel)
                    .filter(
                        ExecutionQueueItemModel.id == row.id,
                        ExecutionQueueItemModel.fencing_token == prev_token,
                        ExecutionQueueItemModel.status.in_(IN_FLIGHT_QUEUE_STATUSES),
                        ExecutionQueueItemModel.lease_expires_at.isnot(None),
                        ExecutionQueueItemModel.lease_expires_at <= now_ts,
                    )
                    .update(
                        {
                            "status": QueueJobStatus.FAILED.value,
                            "lease_owner": None,
                            "lease_expires_at": None,
                            "fencing_token": prev_token + 1,
                            "error_message": "Worker lease expired and max attempts exhausted",
                            "updated_at": ts,
                            "finished_at": ts,
                        }
                    )
                )
                if updated == 1:
                    failed += 1
                    self._session.expire(row)
                    if run_id:
                        run_row = exec_repo.get_by_run_id(run_id)
                        if run_row is not None and not is_terminal_status(
                            run_row.execution_status
                        ):
                            exec_repo.cas_transition(
                                run_id,
                                expected_version=run_row.state_version,
                                target_status=ExecutionStatus.FAILED,
                                failure_code="worker_lease_expired",
                                error_message="Worker lease expired and max attempts exhausted",
                                now=ts,
                            )
        return requeued, failed

    def claim_next(
        self,
        *,
        worker_id: str,
        now_ts: float,
        lease_ttl_seconds: float = 30.0,
        max_active_per_account: int = 1,
        prefer_after_account: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> Optional[ExecutionQueueItemModel]:
        """Atomically claim the next eligible job with SQL-pushed concurrency cap & fairness."""
        ts = now or _utc_now()
        self.expire_overdue(now_ts, now=ts)

        # Push per-account active concurrency cap into SQL so a noisy account with
        # >=64 queued jobs can never starve idle accounts.
        per_account_cap = max(1, int(max_active_per_account))
        saturated_accounts = (
            self._session.query(ExecutionQueueItemModel.account_name)
            .filter(ExecutionQueueItemModel.status.in_(IN_FLIGHT_QUEUE_STATUSES))
            .group_by(ExecutionQueueItemModel.account_name)
            .having(func.count(ExecutionQueueItemModel.id) >= per_account_cap)
            .subquery()
        )

        eligible = list(
            self._session.query(ExecutionQueueItemModel)
            .filter(
                ExecutionQueueItemModel.status == QueueJobStatus.QUEUED.value,
                ExecutionQueueItemModel.available_at <= now_ts,
                ~ExecutionQueueItemModel.account_name.in_(
                    self._session.query(saturated_accounts.c.account_name)
                ),
            )
            .order_by(
                ExecutionQueueItemModel.priority.desc(),
                ExecutionQueueItemModel.available_at.asc(),
                ExecutionQueueItemModel.id.asc(),
            )
            .limit(64)
            .all()
        )
        if not eligible:
            return None

        # Account fairness: within the highest priority tier, prefer accounts other than
        # ``prefer_after_account`` so one noisy account cannot starve other accounts.
        top_priority = eligible[0].priority
        if prefer_after_account is not None:
            fair = [
                c
                for c in eligible
                if c.priority == top_priority and c.account_name != prefer_after_account
            ]
            ordered = fair + [c for c in eligible if c not in fair]
        else:
            ordered = eligible

        for candidate in ordered:
            prev_token = candidate.fencing_token
            new_token = prev_token + 1
            updated = (
                self._session.query(ExecutionQueueItemModel)
                .filter_by(
                    id=candidate.id,
                    status=QueueJobStatus.QUEUED.value,
                    fencing_token=prev_token,
                )
                .update(
                    {
                        "status": QueueJobStatus.LEASED.value,
                        "lease_owner": worker_id,
                        "lease_expires_at": now_ts + float(lease_ttl_seconds),
                        "fencing_token": new_token,
                        "attempt": candidate.attempt + 1,
                        "updated_at": ts,
                    }
                )
            )
            if updated == 1:
                self._session.expire(candidate)
                return self.get_by_job_id(candidate.job_id)
        return None

    def mark_running(
        self,
        *,
        job_id: str,
        worker_id: str,
        fencing_token: int,
        now_ts: float,
        lease_ttl_seconds: float = 30.0,
        now: Optional[datetime] = None,
    ) -> bool:
        ts = now or _utc_now()
        updated = (
            self._session.query(ExecutionQueueItemModel)
            .filter_by(
                job_id=job_id,
                lease_owner=worker_id,
                fencing_token=fencing_token,
                status=QueueJobStatus.LEASED.value,
            )
            .update(
                {
                    "status": QueueJobStatus.RUNNING.value,
                    "lease_expires_at": now_ts + float(lease_ttl_seconds),
                    "started_at": ts,
                    "updated_at": ts,
                }
            )
        )
        return updated == 1

    def heartbeat(
        self,
        *,
        job_id: str,
        worker_id: str,
        fencing_token: int,
        now_ts: float,
        lease_ttl_seconds: float = 30.0,
        now: Optional[datetime] = None,
    ) -> bool:
        """Extend lease ONLY if ``(worker_id, fencing_token)`` still owns this job."""
        ts = now or _utc_now()
        updated = (
            self._session.query(ExecutionQueueItemModel)
            .filter(
                ExecutionQueueItemModel.job_id == job_id,
                ExecutionQueueItemModel.lease_owner == worker_id,
                ExecutionQueueItemModel.fencing_token == fencing_token,
                ExecutionQueueItemModel.status.in_(IN_FLIGHT_QUEUE_STATUSES),
            )
            .update(
                {
                    "lease_expires_at": now_ts + float(lease_ttl_seconds),
                    "updated_at": ts,
                }
            )
        )
        return updated == 1

    def complete_job(
        self,
        *,
        job_id: str,
        worker_id: str,
        fencing_token: int,
        now: Optional[datetime] = None,
    ) -> bool:
        ts = now or _utc_now()
        updated = (
            self._session.query(ExecutionQueueItemModel)
            .filter(
                ExecutionQueueItemModel.job_id == job_id,
                ExecutionQueueItemModel.lease_owner == worker_id,
                ExecutionQueueItemModel.fencing_token == fencing_token,
                ExecutionQueueItemModel.status.in_(IN_FLIGHT_QUEUE_STATUSES),
            )
            .update(
                {
                    "status": QueueJobStatus.SUCCEEDED.value,
                    "lease_owner": None,
                    "lease_expires_at": None,
                    "updated_at": ts,
                    "finished_at": ts,
                }
            )
        )
        return updated == 1

    def fail_job(
        self,
        *,
        job_id: str,
        worker_id: str,
        fencing_token: int,
        error_message: str,
        retryable: bool = False,
        retry_delay_seconds: float = 0.0,
        now_ts: Optional[float] = None,
        now: Optional[datetime] = None,
    ) -> bool:
        ts = now or _utc_now()
        row = self.get_by_job_id(job_id)
        if row is None:
            return False
        if (
            row.lease_owner != worker_id
            or row.fencing_token != fencing_token
            or row.status not in IN_FLIGHT_QUEUE_STATUSES
        ):
            return False

        if retryable and row.attempt < row.max_attempts:
            base = time.time() if now_ts is None else float(now_ts)
            payload: Dict[str, Any] = {
                "status": QueueJobStatus.QUEUED.value,
                "available_at": base + max(0.0, float(retry_delay_seconds)),
                "lease_owner": None,
                "lease_expires_at": None,
                "fencing_token": fencing_token + 1,
                "error_message": error_message,
                "updated_at": ts,
            }
        else:
            payload = {
                "status": QueueJobStatus.FAILED.value,
                "lease_owner": None,
                "lease_expires_at": None,
                "fencing_token": fencing_token + 1,
                "error_message": error_message,
                "updated_at": ts,
                "finished_at": ts,
            }

        updated = (
            self._session.query(ExecutionQueueItemModel)
            .filter_by(
                job_id=job_id,
                lease_owner=worker_id,
                fencing_token=fencing_token,
            )
            .update(payload)
        )
        if updated == 1:
            self._session.expire(row)
            return True
        return False

    def cancel_owned_job(
        self,
        *,
        job_id: str,
        worker_id: str,
        fencing_token: int,
        reason: str = "cancelled",
        now: Optional[datetime] = None,
    ) -> bool:
        """Cancel a job only if ``(worker_id, fencing_token)`` still owns it.

        用于执行协程被用户取消的场景。与无主 ``cancel_job`` 不同，这里必须
        校验租约所有权，避免过期 Worker 的取消动作误杀新 Worker 已接管的作业。
        """
        ts = now or _utc_now()
        row = self.get_by_job_id(job_id)
        if (
            row is None
            or row.lease_owner != worker_id
            or row.fencing_token != fencing_token
            or row.status not in IN_FLIGHT_QUEUE_STATUSES
        ):
            return False
        updated = (
            self._session.query(ExecutionQueueItemModel)
            .filter(
                ExecutionQueueItemModel.job_id == job_id,
                ExecutionQueueItemModel.lease_owner == worker_id,
                ExecutionQueueItemModel.fencing_token == fencing_token,
                ExecutionQueueItemModel.status.in_(IN_FLIGHT_QUEUE_STATUSES),
            )
            .update(
                {
                    "status": QueueJobStatus.CANCELLED.value,
                    "lease_owner": None,
                    "lease_expires_at": None,
                    "fencing_token": fencing_token + 1,
                    "error_message": reason,
                    "updated_at": ts,
                    "finished_at": ts,
                }
            )
        )
        if updated == 1:
            self._session.expire(row)
            return True
        return False

    def _cancel_queued_rows(self, rows, *, reason: str, ts: datetime) -> int:
        exec_repo = ExecutionRepository(self._session)
        count = 0
        for row in rows:
            run_id = row.run_id
            updated = (
                self._session.query(ExecutionQueueItemModel)
                .filter(
                    ExecutionQueueItemModel.id == row.id,
                    ExecutionQueueItemModel.status == QueueJobStatus.QUEUED.value,
                    ExecutionQueueItemModel.fencing_token == row.fencing_token,
                )
                .update(
                    {
                        "status": QueueJobStatus.CANCELLED.value,
                        "lease_owner": None,
                        "lease_expires_at": None,
                        "fencing_token": row.fencing_token + 1,
                        "error_message": reason,
                        "updated_at": ts,
                        "finished_at": ts,
                    }
                )
            )
            count += int(updated)
            if updated == 1 and run_id:
                # 入队事务已为每次准入建立 FlowRunModel；批量取消若不结账，
                # 运行行会永久停在 QUEUED 并出现在运行列表/诊断里。
                self._session.expire(row)
                run_row = exec_repo.get_by_run_id(run_id)
                if run_row is not None and not is_terminal_status(
                    run_row.execution_status
                ):
                    exec_repo.cas_transition(
                        run_id,
                        expected_version=run_row.state_version,
                        target_status=ExecutionStatus.CANCELLED,
                        error_message=reason,
                        now=ts,
                    )
        return count

    def cancel_queued_by_task(
        self,
        *,
        account_name: str,
        task_name: str,
        reason: str = "task_disabled_or_deleted",
        now: Optional[datetime] = None,
    ) -> int:
        """把指定 (account, task) 尚未领取的作业全部置为 cancelled。

        仅处理 ``queued``（未 claim）项，正在执行的租约作业留给 Worker 收尾，
        与旧路径移除 range-oneshot job 的语义一致：停用/删除后不再补跑。
        """
        ts = now or _utc_now()
        rows = list(
            self._session.query(ExecutionQueueItemModel)
            .filter(
                ExecutionQueueItemModel.account_name == account_name,
                ExecutionQueueItemModel.task_name == task_name,
                ExecutionQueueItemModel.status == QueueJobStatus.QUEUED.value,
            )
            .all()
        )
        return self._cancel_queued_rows(rows, reason=reason, ts=ts)

    def cancel_queued_by_account(
        self,
        *,
        account_name: str,
        reason: str = "account_renamed",
        now: Optional[datetime] = None,
    ) -> int:
        """账号重命名等场景下取消该账号所有未领取队列作业。"""
        ts = now or _utc_now()
        rows = list(
            self._session.query(ExecutionQueueItemModel)
            .filter(
                ExecutionQueueItemModel.account_name == account_name,
                ExecutionQueueItemModel.status == QueueJobStatus.QUEUED.value,
            )
            .all()
        )
        return self._cancel_queued_rows(rows, reason=reason, ts=ts)

    def cancel_job(
        self, job_id: str, *, reason: str = "cancelled", now: Optional[datetime] = None
    ) -> bool:
        ts = now or _utc_now()
        row = self.get_by_job_id(job_id)
        if row is None or row.status not in ACTIVE_QUEUE_STATUSES:
            return False
        prev_token = row.fencing_token
        updated = (
            self._session.query(ExecutionQueueItemModel)
            .filter_by(job_id=job_id, fencing_token=prev_token)
            .update(
                {
                    "status": QueueJobStatus.CANCELLED.value,
                    "lease_owner": None,
                    "lease_expires_at": None,
                    "fencing_token": prev_token + 1,
                    "error_message": reason,
                    "updated_at": ts,
                    "finished_at": ts,
                }
            )
        )
        if updated == 1:
            self._session.expire(row)
            return True
        return False

    def prune_terminal(self, before: datetime, *, limit: int = 5000) -> int:
        """删除 ``before`` 之前结束的终态队列记录，限制单次批量大小。

        队列记录用于诊断与去重，终态后不再参与调度；长期运行需定期清理，
        避免 `execution_queue` 表随触发次数无限增长。活动/延迟中的作业不受影响。
        """
        ids = [
            row[0]
            for row in self._session.query(ExecutionQueueItemModel.id)
            .filter(
                ExecutionQueueItemModel.status.in_(TERMINAL_QUEUE_STATUSES),
                ExecutionQueueItemModel.updated_at < before,
            )
            .order_by(ExecutionQueueItemModel.id.asc())
            .limit(max(1, int(limit)))
            .all()
        ]
        if not ids:
            return 0
        deleted = (
            self._session.query(ExecutionQueueItemModel)
            .filter(ExecutionQueueItemModel.id.in_(ids))
            .delete(synchronize_session=False)
        )
        return int(deleted)

    def metrics_snapshot(self, now_ts: Optional[float] = None) -> Dict[str, Any]:
        """Return queue backlog, in-flight, expired, and oldest-wait metrics for Phase 9/11."""
        ts = time.time() if now_ts is None else float(now_ts)
        counts = dict(
            self._session.query(
                ExecutionQueueItemModel.status,
                func.count(ExecutionQueueItemModel.id),
            )
            .group_by(ExecutionQueueItemModel.status)
            .all()
        )
        oldest_avail = (
            self._session.query(func.min(ExecutionQueueItemModel.available_at))
            .filter(
                ExecutionQueueItemModel.status == QueueJobStatus.QUEUED.value,
                ExecutionQueueItemModel.available_at <= ts,
            )
            .scalar()
        )
        oldest_wait = (
            max(0.0, ts - float(oldest_avail)) if oldest_avail is not None else 0.0
        )
        return {
            "queued": int(counts.get(QueueJobStatus.QUEUED.value, 0)),
            "leased": int(counts.get(QueueJobStatus.LEASED.value, 0)),
            "running": int(counts.get(QueueJobStatus.RUNNING.value, 0)),
            "succeeded": int(counts.get(QueueJobStatus.SUCCEEDED.value, 0)),
            "failed": int(counts.get(QueueJobStatus.FAILED.value, 0)),
            "cancelled": int(counts.get(QueueJobStatus.CANCELLED.value, 0)),
            "expired": int(counts.get(QueueJobStatus.EXPIRED.value, 0)),
            "oldest_ready_wait_seconds": round(oldest_wait, 3),
        }


class SchedulePlanRepository:
    """Repository for persisted fixed/cron/random-window schedule plans."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def get_by_plan_key(self, plan_key: str) -> Optional[SchedulePlanModel]:
        return (
            self._session.query(SchedulePlanModel).filter_by(plan_key=plan_key).first()
        )

    def save_plan(
        self,
        *,
        plan_key: str,
        account_name: str,
        task_name: str,
        local_date: str,
        timezone_name: str,
        config_revision: str,
        schedule_kind: str,
        planned_run_at: float,
        window_start_at: Optional[float] = None,
        window_end_at: Optional[float] = None,
        status: str = "planned",
        now: Optional[datetime] = None,
    ) -> SchedulePlanModel:
        ts = now or _utc_now()
        existing = self.get_by_plan_key(plan_key)
        if existing is not None:
            existing.timezone_name = timezone_name
            existing.config_revision = config_revision
            existing.schedule_kind = schedule_kind
            existing.planned_run_at = float(planned_run_at)
            existing.window_start_at = window_start_at
            existing.window_end_at = window_end_at
            existing.status = status
            existing.updated_at = ts
            self._session.flush()
            return existing

        row = SchedulePlanModel(
            plan_key=plan_key,
            account_name=account_name,
            task_name=task_name,
            local_date=local_date,
            timezone_name=timezone_name,
            config_revision=config_revision,
            schedule_kind=schedule_kind,
            planned_run_at=float(planned_run_at),
            window_start_at=window_start_at,
            window_end_at=window_end_at,
            status=status,
            dispatched_job_id=None,
            created_at=ts,
            updated_at=ts,
        )
        self._session.add(row)
        self._session.flush()
        return row

    def mark_dispatched(
        self, plan_key: str, job_id: str, *, now: Optional[datetime] = None
    ) -> bool:
        ts = now or _utc_now()
        updated = (
            self._session.query(SchedulePlanModel)
            # 仅允许 planned -> dispatched，避免覆盖已 skipped/completed 的计划。
            .filter_by(plan_key=plan_key, status="planned")
            .update(
                {
                    "status": "dispatched",
                    "dispatched_job_id": job_id,
                    "updated_at": ts,
                }
            )
        )
        return updated == 1

    def mark_status(
        self, plan_key: str, status: str, *, now: Optional[datetime] = None
    ) -> bool:
        ts = now or _utc_now()
        updated = (
            self._session.query(SchedulePlanModel)
            .filter_by(plan_key=plan_key)
            .update({"status": status, "updated_at": ts})
        )
        return updated == 1

    def list_due_plans(
        self, now_ts: float, *, limit: int = 100
    ) -> List[SchedulePlanModel]:
        return list(
            self._session.query(SchedulePlanModel)
            .filter(
                SchedulePlanModel.status == "planned",
                SchedulePlanModel.planned_run_at <= now_ts,
            )
            .order_by(SchedulePlanModel.planned_run_at.asc())
            .limit(limit)
            .all()
        )
