"""SQLAlchemy/UnitOfWork adapters for Durable PulseFlow side-effect and wait ports.

Lives under ``backend/infrastructure/persistence`` so ``tg_signer/`` remains
strictly free of reverse imports on ``backend/``.
"""

from __future__ import annotations

import json
import time
from typing import Any, Callable, Dict, List, Optional

from backend.infrastructure.persistence.uow import UnitOfWork, run_with_sqlite_retry
from tg_signer.core.flow_durable import (
    DurableCheckpoint,
    ExecutionStatus,
    WaitCondition,
    WaitKind,
)
from tg_signer.core.flow_side_effects import OperationIntentRecord
from tg_signer.core.flow_wait_scheduler import ClaimedWait
from tg_signer.core.operation_receipts import OperationAttemptState


class DbCheckpointSink:
    """SQLAlchemy-backed CheckpointSink for durable PulseFlow resume."""

    def __init__(self, session_factory: Any) -> None:
        self._session_factory = session_factory

    def save(self, checkpoint: DurableCheckpoint) -> None:
        def _op() -> None:
            with UnitOfWork(self._session_factory, immediate_write=True) as uow:
                uow.checkpoints.save_checkpoint(checkpoint)
                uow.commit()

        run_with_sqlite_retry(_op)

    def load_latest(self, run_id: str) -> Optional[DurableCheckpoint]:
        with UnitOfWork(self._session_factory) as uow:
            return uow.checkpoints.get_latest(run_id)


class DbOperationIntentSink:
    """SQLAlchemy-backed OperationIntentSink using UnitOfWork + SQLite retry."""

    def __init__(self, session_factory: Any) -> None:
        self._session_factory = session_factory

    def _run_write(self, fn: Callable[[UnitOfWork], None]) -> None:
        def _op() -> None:
            with UnitOfWork(self._session_factory, immediate_write=True) as uow:
                fn(uow)
                uow.commit()

        run_with_sqlite_retry(_op)

    def record_planned(
        self,
        *,
        operation_id: str,
        run_id: str,
        node_id: str,
        attempt: int,
        kind: str,
        evidence: Optional[Dict[str, Any]] = None,
    ) -> None:
        self._run_write(
            lambda uow: uow.operation_intents.record_planned(
                operation_id=operation_id,
                run_id=run_id,
                node_id=node_id,
                attempt=attempt,
                kind=kind,
                evidence=evidence,
            )
        )

    def record_attempted(
        self,
        *,
        operation_id: str,
        run_id: str,
        node_id: str,
        attempt: int,
        kind: str,
        evidence: Optional[Dict[str, Any]] = None,
    ) -> None:
        self._run_write(
            lambda uow: uow.operation_intents.record_attempted(
                operation_id=operation_id,
                run_id=run_id,
                node_id=node_id,
                attempt=attempt,
                kind=kind,
                evidence=evidence,
            )
        )

    def mark_not_started(
        self,
        operation_id: str,
        *,
        evidence: Optional[Dict[str, Any]] = None,
    ) -> None:
        self._run_write(
            lambda uow: uow.operation_intents.mark_not_started(
                operation_id, evidence=evidence
            )
        )

    def mark_attempted(
        self,
        operation_id: str,
        *,
        evidence: Optional[Dict[str, Any]] = None,
    ) -> None:
        self._run_write(
            lambda uow: uow.operation_intents.mark_attempted(
                operation_id, evidence=evidence
            )
        )

    def mark_confirmed(
        self,
        operation_id: str,
        *,
        remote_id: Optional[str] = None,
        evidence: Optional[Dict[str, Any]] = None,
    ) -> None:
        self._run_write(
            lambda uow: uow.operation_intents.mark_confirmed(
                operation_id, remote_id=remote_id, evidence=evidence
            )
        )

    def mark_unknown(
        self,
        operation_id: str,
        *,
        evidence: Optional[Dict[str, Any]] = None,
    ) -> None:
        self._run_write(
            lambda uow: uow.operation_intents.mark_unknown(
                operation_id, evidence=evidence
            )
        )

    @staticmethod
    def _to_record(row: Any) -> OperationIntentRecord:
        evidence: Dict[str, Any] = {}
        if row.evidence_json:
            try:
                evidence = json.loads(row.evidence_json)
            except Exception:
                evidence = {}
        return OperationIntentRecord(
            operation_id=row.operation_id,
            run_id=row.run_id,
            node_id=row.node_id,
            attempt=row.attempt,
            kind=row.kind,
            state=OperationAttemptState(row.state),
            remote_id=row.remote_id,
            evidence=evidence,
        )

    def list_for_run(self, run_id: str) -> List[OperationIntentRecord]:
        with UnitOfWork(self._session_factory) as uow:
            return [
                self._to_record(r) for r in uow.operation_intents.list_for_run(run_id)
            ]

    def list_uncertain_for_run(self, run_id: str) -> List[OperationIntentRecord]:
        with UnitOfWork(self._session_factory) as uow:
            return [
                self._to_record(r)
                for r in uow.operation_intents.list_uncertain_for_run(run_id)
            ]


class DurableWaitScheduler:
    """Persists wait checkpoints, transitions run status, and claims due waits via CAS."""

    def __init__(self, session_factory: Any) -> None:
        self._session_factory = session_factory

    def _run_write(self, fn: Callable[[UnitOfWork], Any]) -> Any:
        def _op() -> Any:
            with UnitOfWork(self._session_factory, immediate_write=True) as uow:
                res = fn(uow)
                uow.commit()
                return res

        return run_with_sqlite_retry(_op)

    def suspend_run_for_wait(
        self,
        *,
        run_id: str,
        expected_version: int,
        checkpoint: DurableCheckpoint,
        wait_condition: WaitCondition,
    ) -> bool:
        """Persist wait checkpoint and transition run to WAITING or RETRYING."""
        target_status = (
            ExecutionStatus.RETRYING
            if wait_condition.kind in {WaitKind.FLOOD_WAIT, WaitKind.RETRY_BACKOFF}
            else ExecutionStatus.WAITING
        )
        checkpoint.wait_condition = wait_condition

        def _tx(uow: UnitOfWork) -> bool:
            ok = uow.executions.cas_transition(
                run_id,
                expected_version=expected_version,
                target_status=target_status,
            )
            if not ok:
                return False
            uow.checkpoints.save_checkpoint(checkpoint)
            return True

        return bool(self._run_write(_tx))

    def claim_due_waits(
        self,
        *,
        now_ts: Optional[float] = None,
        limit: int = 50,
    ) -> List[ClaimedWait]:
        """Atomically claim due waiting runs by CAS transitioning into RECOVERING."""
        ts = time.time() if now_ts is None else float(now_ts)
        with UnitOfWork(self._session_factory) as uow:
            due_checkpoints = uow.checkpoints.list_due_waits(ts, limit=limit)

        claimed: List[ClaimedWait] = []
        for cp in due_checkpoints:
            if cp.wait_condition is None:
                continue

            def _claim_one(
                uow: UnitOfWork, checkpoint: DurableCheckpoint = cp
            ) -> Optional[int]:
                row = uow.executions.get_by_run_id(checkpoint.run_id)
                if row is None:
                    return None
                if row.execution_status not in {
                    ExecutionStatus.WAITING.value,
                    ExecutionStatus.RETRYING.value,
                }:
                    return None
                prev_version = row.state_version
                ok = uow.executions.cas_transition(
                    checkpoint.run_id,
                    expected_version=prev_version,
                    target_status=ExecutionStatus.RECOVERING,
                )
                if not ok:
                    return None
                return prev_version + 1

            new_version = self._run_write(_claim_one)
            if new_version is not None:
                claimed.append(
                    ClaimedWait(
                        run_id=cp.run_id,
                        state_version=new_version,
                        checkpoint=cp,
                        wait_condition=cp.wait_condition,
                    )
                )
        return claimed
