"""调试会话生命周期。每次执行请求只领取一张卡片。"""

from __future__ import annotations

import asyncio
import logging
from time import monotonic, time
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from backend.core.database import get_session_local
from backend.infrastructure.persistence.debug_sessions import (
    CLAIM_LEASE_SECONDS,
    DEBUG_TTL_SECONDS,
    DebugClaim,
    DebugConflict,
    DebugIntentSink,
    DebugNotFound,
    DebugSessionStore,
)
from backend.models.debug_session import DebugSessionModel
from backend.schemas.debug_session import DebugSessionOut
from backend.services.debug_actions import normalize_actions, side_effects
from backend.utils.tg_session import get_account_storage_id
from tg_signer.core.gateway.rate_limit import FloodWaitActiveError
from tg_signer.core.operation_receipts import (
    OperationAttemptState,
    UnknownOperationResult,
)

logger = logging.getLogger(__name__)
STEP_SETUP_SECONDS = 30
STEP_MAX_SECONDS = 3600 + 300 + 300 + STEP_SETUP_SECONDS


class DebugGone(RuntimeError):
    pass


def _view(row) -> DebugSessionOut:
    next_step = None
    if row.status == "paused" and row.next_index < len(row.actions):
        action = row.actions[row.next_index]
        observing = bool(row.checkpoint.get("pending"))
        effects = side_effects(action, observing=observing)
        next_step = {
            "index": row.next_index,
            "action": action,
            "side_effects": effects,
            "requires_confirmation": bool(effects),
            "retry_observation_only": observing,
        }
    return DebugSessionOut(
        id=row.id,
        account_name=row.account_name,
        chat_id=row.chat_id,
        resolved_target={"username": row.target_username}
        if row.target_username
        else None,
        status=row.status,
        version=row.version,
        expires_at=row.expires_at,
        next_index=row.next_index,
        actions=row.actions,
        next_step=next_step,
        last_result=row.last_result,
    )


class DebugService:
    def __init__(self, factory=None, *, execute=None, clock=time):
        if execute is None:
            from backend.services.debug_telegram import execute_debug_card

            execute = execute_debug_card
        self.store = DebugSessionStore(factory or get_session_local(), clock=clock)
        self.execute = execute

    def create(self, owner, payload, *, actions=None):
        actions = (
            normalize_actions(payload.actions or []) if actions is None else actions
        )

        identity = get_account_storage_id(payload.account_name)

        def insert(session):
            now = self.store.clock()
            active = session.scalar(
                select(DebugSessionModel)
                .where(DebugSessionModel.active_account == identity)
                .with_for_update()
            )
            if active is not None:
                self.store.refresh(session, active, now)
                if active.active_account is not None:
                    return DebugConflict("该账号已有活动调试会话")
                session.flush()
            row = DebugSessionModel(
                id=uuid4().hex,
                owner_id=owner,
                account_name=payload.account_name,
                account_storage_id=identity,
                active_account=identity,
                chat_id=payload.chat_id,
                target_username=payload.resolved_target.username
                if payload.resolved_target
                else None,
                status="paused",
                version=1,
                next_index=0,
                expires_at=now + DEBUG_TTL_SECONDS,
                actions=actions,
                checkpoint={},
            )
            session.add(row)
            return _view(row)

        try:
            result = self.store.write(insert)
        except IntegrityError as exc:
            raise DebugConflict("该账号已有活动调试会话") from exc
        if isinstance(result, DebugConflict):
            raise result
        return result

    def _change(self, owner, session_id, change):
        def mutate(session):
            row = self.store.owned_row(session, owner, session_id)
            now = self.store.clock()
            self.store.refresh(session, row, now)
            try:
                return change(row, now)
            except (DebugConflict, DebugGone) as exc:
                return exc

        result = self.store.write(mutate)
        if isinstance(result, Exception):
            raise result
        return result

    def get(self, owner, session_id):
        return self._change(owner, session_id, lambda row, _: _view(row))

    @staticmethod
    def _require_version(row, version):
        if row.status == "expired":
            raise DebugGone("调试会话已过期")
        if row.version != version:
            raise DebugConflict("调试会话版本已变化，请刷新后重试")

    @staticmethod
    def _bump(row, now):
        row.version += 1
        row.expires_at = now + DEBUG_TTL_SECONDS

    def edit(self, owner, session_id, payload):
        actions = normalize_actions(payload.actions)

        def change(row, now):
            self._require_version(row, payload.version)
            if row.status != "paused":
                raise DebugConflict("仅暂停的调试会话可修改后续动作")
            boundary = row.next_index + int(bool(row.checkpoint.get("pending")))
            if len(actions) < boundary or actions[:boundary] != row.actions[:boundary]:
                raise DebugConflict("已执行或等待回复的动作不可修改")
            row.actions = actions
            self._bump(row, now)
            return _view(row)

        return self._change(owner, session_id, change)

    def cancel(self, owner, session_id, payload):
        def change(row, now):
            self._require_version(row, payload.version)
            if row.status in ("cancelled", "cancelling"):
                return _view(row)
            self._bump(row, now)
            if row.status == "running":
                row.status = "cancelling"
            else:
                row.status = "cancelled"
                row.active_account = None
            return _view(row)

        return self._change(owner, session_id, change)

    def resolve(self, owner, session_id, payload):
        def change(row, now):
            self._require_version(row, payload.version)
            observation_failed = (
                row.status == "paused"
                and bool(row.checkpoint.get("pending"))
                and row.last_result["status"] == "failed"
            )
            if row.status != "unknown" and not (
                observation_failed and payload.disposition == "applied"
            ):
                raise DebugConflict("当前卡片无需人工确认")
            row.last_result = {
                **row.last_result,
                "manual_disposition": payload.disposition,
            }
            resolutions = dict(row.checkpoint.get("manual_resolutions", {}))
            resolutions[str(row.next_index)] = {
                "disposition": payload.disposition,
                "operation_ids": row.last_result.get("operation_ids", []),
                "verified_at": now,
            }
            row.checkpoint = {**row.checkpoint, "manual_resolutions": resolutions}
            if payload.disposition == "applied":
                row.next_index += 1
                row.checkpoint = {**row.checkpoint, "pending": None}
            row.status = "paused"
            self._bump(row, now)
            return _view(row)

        return self._change(owner, session_id, change)

    def _claim(self, owner, session_id, payload):
        def change(row, now):
            self._require_version(row, payload.version)
            preview = _view(row).next_step
            if preview is None:
                raise DebugConflict("当前没有可执行的下一步")
            if preview.requires_confirmation and not payload.confirm_side_effects:
                raise DebugConflict("请先确认下一步会产生的真实副作用")
            self._bump(row, now)
            row.status = "running"
            row.claim_deadline = now + CLAIM_LEASE_SECONDS
            return DebugClaim(
                row.id,
                row.account_name,
                row.account_storage_id,
                row.chat_id,
                row.target_username,
                row.version,
                row.next_index,
                row.actions,
                row.checkpoint,
            )

        return self._change(owner, session_id, change)

    async def _watch_claim(self, claim):
        next_renewal = monotonic() + CLAIM_LEASE_SECONDS / 3
        while True:
            renew = monotonic() >= next_renewal
            if not await asyncio.to_thread(self.store.is_running, claim, renew=renew):
                return
            if renew:
                next_renewal = monotonic() + CLAIM_LEASE_SECONDS / 3
            await asyncio.sleep(0.25)

    async def _execute_claim(self, claim, sink):
        execute = asyncio.create_task(
            asyncio.wait_for(self.execute(claim, sink), timeout=STEP_MAX_SECONDS)
        )
        watch = asyncio.create_task(self._watch_claim(claim))
        try:
            done, _ = await asyncio.wait(
                (execute, watch), return_when=asyncio.FIRST_COMPLETED
            )
            if execute in done:
                return execute.result()
            watch.result()
            return {"status": "failed", "message": "调试步骤已取消"}, claim.checkpoint
        finally:
            for task in (watch, execute):
                if not task.done():
                    task.cancel()
            await asyncio.gather(watch, execute, return_exceptions=True)

    async def step(self, owner, session_id, payload):
        claim_task = asyncio.create_task(
            asyncio.to_thread(self._claim, owner, session_id, payload)
        )
        try:
            claim = await asyncio.shield(claim_task)
        except asyncio.CancelledError:
            # 即使请求在数据库提交前断开，也要把随后领到的卡片归还。
            try:
                claim = await claim_task
            except (DebugConflict, DebugGone, DebugNotFound):
                raise asyncio.CancelledError from None
            await asyncio.to_thread(
                self._finish,
                owner,
                claim,
                {"status": "failed", "message": "请求已取消"},
                claim.checkpoint,
            )
            raise
        sink = DebugIntentSink(self.store.factory, claim)
        checkpoint = claim.checkpoint
        result = {"status": "failed", "message": "调试步骤已中断"}
        cancelled = False
        try:
            result, checkpoint = await self._execute_claim(claim, sink)
        except asyncio.CancelledError:
            cancelled = True
        except FloodWaitActiveError as exc:
            result = {
                "status": "failed",
                "message": "Telegram 账号正在冷却",
                "retry_after_seconds": exc.value,
            }
        except TimeoutError:
            result = {"status": "failed", "message": "调试步骤超时"}
        except UnknownOperationResult:
            result = {"status": "unknown", "message": "Telegram 操作结果不确定"}
        except Exception as exc:
            logger.warning("调试步骤失败 (%s)", type(exc).__name__)
            result = {
                "status": "failed",
                "message": "调试步骤失败，请检查账号连接和动作配置",
            }
        finally:
            state = await asyncio.to_thread(
                self._finish, owner, claim, result, checkpoint
            )
        if cancelled:
            raise asyncio.CancelledError
        return state

    def _finish(self, owner, claim, result, checkpoint):
        from backend.infrastructure.persistence.execution_repositories import (
            OperationIntentRepository,
        )

        def change(row, now, session):
            cancelling = row.version == claim.version + 1 and row.status == "cancelling"
            if not cancelling and (
                row.version != claim.version or row.status != "running"
            ):
                return _view(row)
            records = OperationIntentRepository(session).list_for_run(claim.run_id)
            unsure = any(
                rec.state
                in (OperationAttemptState.ATTEMPTED, OperationAttemptState.UNKNOWN)
                for rec in records
            )
            # 确认回执存在但执行在返回检查点前中断时，禁止将游标留在可重发状态。
            confirmed = any(
                rec.state == OperationAttemptState.CONFIRMED for rec in records
            )
            if unsure or (
                confirmed
                and result["status"] == "failed"
                and checkpoint is claim.checkpoint
            ):
                result.update(
                    status="unknown", message="请在 Telegram 客户端核查操作结果"
                )
            row.last_result = {
                **result,
                "index": claim.index,
                "operation_ids": (
                    list(
                        dict.fromkeys(
                            [
                                *(
                                    (row.last_result or {}).get("operation_ids", [])
                                    if claim.checkpoint.get("pending")
                                    else []
                                ),
                                *(rec.operation_id for rec in records),
                            ]
                        )
                    )
                ),
            }
            row.checkpoint = checkpoint
            row.claim_deadline = None
            if cancelling:
                row.status = "cancelled"
                row.active_account = None
            elif result["status"] == "unknown":
                row.status = "unknown"
            else:
                row.status = "paused"
                if result["status"] in ("success", "skipped"):
                    row.next_index += 1
            self._bump(row, now)
            return _view(row)

        def finish(session):
            row = self.store.owned_row(session, owner, claim.id)
            now = self.store.clock()
            self.store.refresh(session, row, now)
            return change(row, now, session)

        return self.store.write(finish)


async def cleanup_debug_sessions():
    from backend.services.backup_restore import restore_in_progress

    while True:
        await asyncio.sleep(60)
        if not restore_in_progress():
            try:
                await asyncio.to_thread(DebugSessionStore(get_session_local()).cleanup)
            except Exception:
                logger.exception("清理过期调试会话失败")
