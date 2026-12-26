"""调试会话的事务边界及调试 Intent 的写入栅栏。"""

from __future__ import annotations

from dataclasses import dataclass
from time import time

from sqlalchemy import delete, select, update

from backend.infrastructure.persistence.flow_adapters import DbOperationIntentSink
from backend.infrastructure.persistence.uow import UnitOfWork, run_with_sqlite_retry
from backend.models.debug_session import DebugSessionModel
from backend.models.execution import FlowOperationIntentModel

DEBUG_TTL_SECONDS = 30 * 60
CLOSED_RETENTION_SECONDS = 24 * 3600
CLAIM_LEASE_SECONDS = 45
ACTIVE_STEP_STATES = ("running", "cancelling")


class DebugConflict(RuntimeError):
    pass


class DebugNotFound(LookupError):
    pass


def debug_run_id(session_id: str, version: int) -> str:
    return f"debug:{session_id}:{version}"


@dataclass(frozen=True)
class DebugClaim:
    id: str
    account_name: str
    account_storage_id: str
    chat_id: int
    target_username: str | None
    version: int
    index: int
    actions: list[dict]
    checkpoint: dict

    @property
    def run_id(self) -> str:
        return debug_run_id(self.id, self.version)


class DebugIntentSink(DbOperationIntentSink):
    """发出写 RPC 前，在同一事务中验证领取仍有效并写入 ATTEMPTED。"""

    def __init__(self, factory, claim: DebugClaim):
        super().__init__(factory)
        self.claim = claim

    def _fence(self, session, user_id=None):
        statement = update(DebugSessionModel).where(
            DebugSessionModel.id == self.claim.id,
            DebugSessionModel.version == self.claim.version,
            DebugSessionModel.status == "running",
            DebugSessionModel.claim_deadline > time(),
        )
        if user_id is None:
            statement = statement.values(version=DebugSessionModel.version)
        else:
            statement = statement.where(
                DebugSessionModel.telegram_user_id.is_(None)
                | (DebugSessionModel.telegram_user_id == user_id)
            ).values(telegram_user_id=user_id)
        if session.execute(statement).rowcount != 1:
            raise DebugConflict("领取已撤销或 Telegram 账号身份已变化")

    def ensure_claim(self):
        self._run_write(lambda uow: self._fence(uow.session))

    def bind_telegram_user(self, user_id: int):
        self._run_write(lambda uow: self._fence(uow.session, user_id))

    def record_attempted(
        self,
        *,
        operation_id: str,
        run_id: str,
        node_id: str,
        attempt: int,
        kind: str,
        evidence=None,
    ):
        def _record(uow: UnitOfWork):
            self._fence(uow.session)
            uow.operation_intents.record_attempted(
                operation_id=operation_id,
                run_id=run_id,
                node_id=node_id,
                attempt=attempt,
                kind=kind,
                evidence=evidence,
            )

        self._run_write(_record)

    def mark_attempted(self, operation_id, *, evidence=None):
        def mark(uow: UnitOfWork):
            self._fence(uow.session)
            if (
                uow.operation_intents.mark_attempted(operation_id, evidence=evidence)
                is None
            ):
                raise RuntimeError("调试 Intent 不存在")

        self._run_write(mark)


class DebugSessionStore:
    def __init__(self, factory, *, clock=time):
        self.factory = factory
        self.clock = clock

    def write(self, operation):
        def run():
            with UnitOfWork(self.factory, immediate_write=True) as uow:
                result = operation(uow.session)
                uow.commit()
                return result

        return run_with_sqlite_retry(run)

    @staticmethod
    def owned_row(session, owner_id, session_id):
        row = session.scalar(
            select(DebugSessionModel)
            .where(
                DebugSessionModel.id == session_id,
                DebugSessionModel.owner_id == owner_id,
            )
            .with_for_update()
        )
        if row is None:
            raise DebugNotFound("调试会话不存在")
        return row

    def refresh(self, session, row, now):
        """失联领取保守地进入人工核查。正常运行中的卡片由执行预算约束。"""
        if row.status in ACTIVE_STEP_STATES:
            if row.claim_deadline > now:
                return
            claim_version = row.version - int(row.status == "cancelling")
            previous = row.last_result or {}
            if previous.get("index") != row.next_index:
                previous = {}
            intents = session.scalars(
                select(FlowOperationIntentModel.operation_id).where(
                    FlowOperationIntentModel.run_id
                    == debug_run_id(row.id, claim_version)
                )
            ).all()
            row.version += 1
            row.claim_deadline = None
            row.expires_at = now + DEBUG_TTL_SECONDS
            row.last_result = {
                **previous,
                "operation_ids": list(
                    dict.fromkeys([*previous.get("operation_ids", []), *intents])
                ),
                "index": row.next_index,
                "status": "unknown",
                "message": "上次执行中断，请在 Telegram 客户端核查结果",
            }
            if row.status == "cancelling":
                row.status = "cancelled"
                row.active_account = None
            else:
                row.status = "unknown"
        elif row.active_account is not None and row.expires_at <= now:
            row.version += 1
            row.status = "expired"
            row.active_account = None
            row.actions = []
            row.checkpoint = {}
            row.last_result = None

    def cleanup(self):
        now = self.clock()

        def clean(session):
            rows = session.scalars(
                select(DebugSessionModel)
                .where(
                    (
                        DebugSessionModel.active_account.is_not(None)
                        & DebugSessionModel.claim_deadline.is_(None)
                        & (DebugSessionModel.expires_at <= now)
                    )
                    | (DebugSessionModel.claim_deadline <= now)
                    | (DebugSessionModel.expires_at <= now - CLOSED_RETENTION_SECONDS)
                )
                .order_by(DebugSessionModel.id)
                .with_for_update()
            ).all()
            for row in rows:
                self.refresh(session, row, now)
                if (
                    row.active_account is None
                    and row.expires_at <= now - CLOSED_RETENTION_SECONDS
                ):
                    session.execute(
                        delete(FlowOperationIntentModel).where(
                            FlowOperationIntentModel.run_id.like(f"debug:{row.id}:%")
                        )
                    )
                    session.delete(row)

        self.write(clean)

    def is_running(self, claim, *, renew=False):
        now = self.clock()
        filters = (
            DebugSessionModel.id == claim.id,
            DebugSessionModel.version == claim.version,
            DebugSessionModel.status == "running",
            DebugSessionModel.claim_deadline > now,
        )
        if renew:
            return self.write(
                lambda session: (
                    session.execute(
                        update(DebugSessionModel)
                        .where(*filters)
                        .values(claim_deadline=now + CLAIM_LEASE_SECONDS)
                    ).rowcount
                    == 1
                )
            )
        with self.factory() as session:
            return (
                session.scalar(select(DebugSessionModel.version).where(*filters))
                is not None
            )
