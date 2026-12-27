"""持久 PulseFlow worker 集成控制器。

把实验已通过故障注入的 Durable PulseFlow（持久 run + 每步检查点 + 外部副作用
Operation Intent/Receipt + ``UNCERTAIN``）接入持久执行队列 Worker 默认执行链路：

* 普通签到执行使用 ``run_pulseflow_with_checkpoints`` 逐步落检查点；
* 崩溃/重启后在队列 Worker 重领同一作业，按聊天作用域恢复、跳过已完成节点、
  不重复外部副作用；
* 外部操作已发出但回执未提交时标记 ``UNCERTAIN``，禁止盲目重发与切旧引擎重跑；
* 开关 ``durable_execution_enabled`` / ``APP_DURABLE_EXECUTION_ENABLED``（默认开启）
  或初始化失败时，回退既有 ``run_task_with_logs`` 直接执行链路。

本模块只做生命周期与状态机编排，不改变任务成功/失败判定语义。
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any, Dict, List, Optional

from backend.core.config import get_settings
from backend.core.database import get_session_local
from backend.infrastructure.persistence import (
    DbCheckpointSink,
    DbOperationIntentSink,
    UnitOfWork,
)
from backend.infrastructure.persistence.execution_repositories import (
    DURABLE_RUN_PRUNE_BATCH_SIZE,
)
from backend.infrastructure.persistence.time_utils import utc_now
from backend.infrastructure.queue import ClaimedJob
from tg_signer.core.flow_checkpoint_adapter import (
    CheckpointRevisionMismatchError,
    assess_run_start_safety,
)
from tg_signer.core.flow_durable import (
    TERMINAL_EXECUTION_STATUSES,
    BusinessResult,
    ExecutionSnapshot,
    ExecutionStatus,
    build_execution_snapshot,
)
from tg_signer.core.flow_durable_binding import DurableRunBinding
from tg_signer.core.flow_side_effects import (
    UncertainSideEffectError,
    UncertainSideEffectPolicy,
)
from tg_signer.semantic.models import normalize_config_revision

logger = logging.getLogger("backend.services.durable_execution")


def prune_durable_run_history() -> int:
    """每轮最多清理十批过期记录，每批独立提交。"""
    try:
        cutoff = utc_now() - timedelta(days=get_settings().durable_run_retention_days)
    except OverflowError:
        # 保留期超出日期范围时，没有可清理的记录。
        return 0
    total = 0
    for _ in range(10):
        with UnitOfWork(immediate_write=True) as uow:
            pruned = uow.executions.prune_expired_runs(cutoff)
            uow.commit()
        total += pruned
        if pruned < DURABLE_RUN_PRUNE_BATCH_SIZE:
            break
    return total


def _normalize_config_revision(raw: Any) -> str:
    """归一化配置修订：委托给统一语义模型 helper（保留历史占位兼容）。"""
    return normalize_config_revision(raw)


class DurableUnavailable(RuntimeError):
    """durable 无法建立（开关/表缺失/初始化异常），由调用方回退旧执行链路。"""


class DurableExecutionController:
    """封装一次队列作业的 durable 运行生命周期（prepare / execute / conclude）。"""

    def __init__(
        self,
        job: ClaimedJob,
        *,
        session_factory: Any = None,
        uncertain_policy: UncertainSideEffectPolicy = (
            UncertainSideEffectPolicy.TERMINATE_UNCERTAIN
        ),
    ) -> None:
        self.job = job
        self.run_id = job.run_id or ""
        self.account_name = job.account_name
        self.task_name = job.task_name
        self._factory = session_factory or get_session_local()
        self._policy = uncertain_policy
        self._binding: Optional[DurableRunBinding] = None
        self._uncertain = False
        self._uncertain_reason = ""

    # ---------- 读取辅助 ----------

    def _get_run_row(self):
        with UnitOfWork(self._factory) as uow:
            return uow.executions.get_by_run_id(self.run_id)

    def _snapshot_for_run(self):
        payload = self.job.payload or {}
        graph_definition = payload.get(
            "graph_definition",
            {"entry": "sign_task", "task_name": self.task_name},
        )
        return build_execution_snapshot(
            run_id=self.run_id,
            account_name=self.account_name,
            task_name=self.task_name,
            config_revision=_normalize_config_revision(payload.get("config_revision")),
            graph_definition=graph_definition,
            policy={
                "force": bool(payload.get("force", False)),
                "trigger_source": self.job.trigger_source.value,
                "durable_execution": True,
            },
        )

    def _resolve_run_config_revision(self, row: Any) -> str:
        if row is not None:
            rev = _normalize_config_revision(getattr(row, "config_revision", ""))
            if rev:
                return rev
            raw_snapshot = getattr(row, "snapshot_json", None)
            if raw_snapshot:
                try:
                    snap = ExecutionSnapshot.from_json(raw_snapshot)
                    rev = _normalize_config_revision(snap.config_revision)
                    if rev:
                        return rev
                except Exception:  # noqa: BLE001
                    logger.debug(
                        "解析 run snapshot config_revision 失败", exc_info=True
                    )
        payload = self.job.payload or {}
        return _normalize_config_revision(payload.get("config_revision"))

    def _ensure_run_row(self) -> None:
        """作业的 run_id 通常由入队事务创建；缺失（旧库/手工入队）时补建。"""

        def _tx(uow: UnitOfWork) -> None:
            row = uow.executions.get_by_run_id(self.run_id)
            if row is not None:
                return
            uow.executions.create_run(
                self._snapshot_for_run(),
                initial_status=ExecutionStatus.QUEUED,
            )

        with UnitOfWork(self._factory, immediate_write=True) as uow:
            _tx(uow)
            uow.commit()

    def _scope_run_ids(self) -> List[str]:
        with UnitOfWork(self._factory) as uow:
            scopes = set(uow.checkpoints.distinct_run_ids_for_prefix(self.run_id))
            scopes.update(
                uow.operation_intents.distinct_run_ids_for_prefix(self.run_id)
            )
        return sorted(s for s in scopes if s != self.run_id)

    def _intent_sink(self) -> DbOperationIntentSink:
        return DbOperationIntentSink(self._factory)

    def _checkpoint_sink(self) -> DbCheckpointSink:
        return DbCheckpointSink(self._factory)

    # ---------- 状态机迁移 ----------

    def _transition(
        self,
        target_status: ExecutionStatus,
        *,
        business_status: Optional[BusinessResult] = None,
        failure_code: Optional[str] = None,
        error_message: Optional[str] = None,
    ) -> bool:
        """CAS 迁移当前行到目标状态（跨非法中间态先落 RECOVERING 再落目标）。"""
        from tg_signer.core.flow_durable import (
            InvalidStateTransitionError,
            validate_status_transition,
        )

        with UnitOfWork(self._factory, immediate_write=True) as uow:
            row = uow.executions.get_by_run_id(self.run_id)
            if row is None:
                return False
            current = ExecutionStatus(row.execution_status)
            if current in TERMINAL_EXECUTION_STATUSES:
                return current == target_status
            if current == target_status:
                # 已在目标态（如重领一条崩溃残留的 RUNNING 行）：无状态变更，直接接续执行。
                return True
            expected = row.state_version
            try:
                validate_status_transition(current, target_status)
            except InvalidStateTransitionError:
                # 跨越非法的“当前->目标”边（如 RUNNING->RUNNING、WAITING->RUNNING）
                # 时，先持久化 RECOVERING 中间态，再落目标态。
                try:
                    validate_status_transition(current, ExecutionStatus.RECOVERING)
                except InvalidStateTransitionError:
                    return False
                if not uow.executions.cas_transition(
                    self.run_id,
                    expected_version=expected,
                    target_status=ExecutionStatus.RECOVERING,
                ):
                    return False
                expected += 1
            ok = uow.executions.cas_transition(
                self.run_id,
                expected_version=expected,
                target_status=target_status,
                business_status=business_status,
                failure_code=failure_code,
                error_message=error_message,
            )
            if ok:
                uow.commit()
            else:
                # 目标态 CAS 失败时回滚，避免把行残留在 RECOVERING 中间态。
                uow.rollback()
            return ok

    # ---------- prepare ----------

    def prepare(self) -> str:
        if not self.run_id:
            raise DurableUnavailable("durable 运行需要 run_id，作业由非持久入口触发")
        try:
            return self._prepare_inner()
        except DurableUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("durable prepare 初始化失败: %s", exc)
            raise DurableUnavailable(f"durable prepare 失败: {exc}") from exc

    def _prepare_inner(self) -> str:
        self._ensure_run_row()
        row = self._get_run_row()
        if row is not None:
            status = ExecutionStatus(row.execution_status)
            if status in TERMINAL_EXECUTION_STATUSES:
                if status == ExecutionStatus.UNCERTAIN:
                    self._uncertain = True
                return "terminal"

        self._binding = DurableRunBinding(
            run_id=self.run_id,
            account_name=self.account_name,
            task_name=self.task_name,
            checkpoint_sink=self._checkpoint_sink(),
            intent_sink=self._intent_sink(),
            workflow_version="pulseflow-v4",
            config_revision=self._resolve_run_config_revision(row),
            uncertain_policy=self._policy,
        )
        # 复活为可执行态（RUNNING）。崩溃后重领作业时行状态可能仍是 RUNNING。
        self._transition(ExecutionStatus.RUNNING)

        if self._scan_unsafe_scopes():
            self._uncertain = True
            self._uncertain_reason = self._binding_info()
            self._mark_uncertain(
                reason=self._uncertain_reason,
                operation_ids=list(self._binding.uncertain_operation_ids),
            )
            return "uncertain"
        return "run"

    def _binding_info(self) -> str:
        ops = list(self._binding.uncertain_operation_ids) if self._binding else []
        if not ops:
            return "run 存在不确定的外部副作用回执，自动恢复被阻断"
        return f"run 存在不确定的外部副作用: {', '.join(ops)}"

    def _scan_unsafe_scopes(self) -> bool:
        for scope_id in self._scope_run_ids():
            try:
                assess_run_start_safety(
                    scope_id,
                    intent_sink=self._intent_sink(),
                    checkpoint_sink=self._checkpoint_sink(),
                    policy=self._policy,
                )
            except UncertainSideEffectError as exc:
                if self._binding is not None:
                    self._binding.note_uncertain(exc.operation_ids)
                self._uncertain = True
                return True
            except Exception:
                # 非“不确定”类异常（如表缺失）不阻断，交给执行链路兜底。
                logger.warning(
                    "durable scope %s 安全检查失败（忽略）", scope_id, exc_info=True
                )
        return bool(self._binding is not None and self._binding.uncertain_operation_ids)

    def _mark_uncertain(
        self,
        *,
        reason: str,
        operation_ids: Optional[List[str]] = None,
        failure_code: str = "uncertain_side_effect",
    ) -> bool:
        ops = ", ".join(operation_ids or [])

        return self._transition(
            ExecutionStatus.UNCERTAIN,
            business_status=BusinessResult.NEEDS_REVIEW,
            failure_code=failure_code,
            error_message=f"{reason} [operations: {ops}]" if ops else reason,
        )

    def _revision_mismatch_reason(self, exc: Optional[BaseException] = None) -> str:
        if isinstance(exc, CheckpointRevisionMismatchError):
            return str(exc) or "durable checkpoint revision or graph hash mismatch"
        if self._binding is not None and self._binding.revision_mismatch_reason:
            return self._binding.revision_mismatch_reason
        return ""

    # ---------- binding 注入 ----------

    def binding(self) -> Optional[DurableRunBinding]:
        return self._binding

    def _rescan_uncertain(self) -> bool:
        """以持久化为权威：重扫全部作用域是否有不确定回执/不可恢复检查点。"""
        if self._uncertain:
            return True
        if self._binding is not None and (
            self._binding.uncertain_operation_ids
            or self._binding.revision_mismatch_reason
        ):
            return True
        try:
            row = self._get_run_row()
            if (
                row is not None
                and ExecutionStatus(row.execution_status) == ExecutionStatus.UNCERTAIN
            ):
                return True
            intents = self._intent_sink()
            checkpoints = self._checkpoint_sink()
            for scope_id in self._scope_run_ids():
                if intents.list_uncertain_for_run(scope_id):
                    return True
                latest = checkpoints.load_latest(scope_id)
                if latest is not None and latest.business_status == "unknown":
                    return True
        except Exception:  # noqa: BLE001
            # 扫描失败不掩盖已记录的异常分类。
            logger.warning("durable 不确定回执重扫失败（忽略）", exc_info=True)
        return False

    def is_uncertain(self) -> bool:
        return self._rescan_uncertain()

    # ---------- conclude ----------

    def conclude(self, result: Dict[str, Any]) -> BusinessResult:
        """运行结束后在 DB 中落终态，并返回业务结果给 Worker。"""
        mismatch_reason = self._revision_mismatch_reason()
        if mismatch_reason:
            self._uncertain = True
            self._uncertain_reason = mismatch_reason
            self._mark_uncertain(
                reason=mismatch_reason,
                failure_code=CheckpointRevisionMismatchError.failure_code,
            )
            return BusinessResult.NEEDS_REVIEW
        # 以持久回执为准：只要存在不确定回执，必须标记 UNCERTAIN，禁止重发。
        if self.is_uncertain():
            self._mark_uncertain(reason=self._uncertain_reason or self._binding_info())
            return BusinessResult.NEEDS_REVIEW

        if result.get("skipped"):
            self._transition(
                ExecutionStatus.SUCCEEDED,
                business_status=BusinessResult.ALREADY_DONE,
            )
            return BusinessResult.ALREADY_DONE
        if result.get("success"):
            self._transition(
                ExecutionStatus.SUCCEEDED,
                business_status=BusinessResult.CONFIRMED,
            )
            return BusinessResult.CONFIRMED
        if result.get("timed_out"):
            self._transition(
                ExecutionStatus.TIMED_OUT,
                business_status=BusinessResult.FAILED,
                failure_code="runtime_timeout",
                error_message=str(result.get("error") or "timeout"),
            )
            return BusinessResult.FAILED
        target_categories = {
            target.get("failure_category")
            for target in result.get("targets") or []
            if isinstance(target, dict)
        }
        join_failure = next(
            (
                code
                for code in ("join_chat_needs_manual", "join_chat_pending_approval")
                if code in target_categories
            ),
            None,
        )
        self._transition(
            ExecutionStatus.FAILED,
            business_status=BusinessResult.FAILED,
            failure_code=join_failure,
            error_message=str(result.get("error") or "sign task failed"),
        )
        return BusinessResult.FAILED

    def mark_not_executed(self, *, reason: str = "task_absent_or_disabled") -> None:
        """任务在入队后已失效：best-effort 将已存在的持久运行置为 CANCELLED。

        仅对入队时已建立的运行结账（调度入队都带快照）；没有运行行的作业
        不做处理，绝不凭空补造运行记录。
        """
        if not self.run_id:
            return
        try:
            self._transition(
                ExecutionStatus.CANCELLED,
                business_status=BusinessResult.ALREADY_DONE,
                error_message=reason,
            )
        except Exception:  # noqa: BLE001
            logger.debug("标记 durable 运行为未执行失败（可忽略）", exc_info=True)

    def conclude_on_cancelled(self, reason: str = "cancelled_during_execution") -> None:
        """执行中断（取消/停机）：不落终态，交由 Worker 的队列语义处理。"""
        self._binding = None

    def conclude_on_exception(self, exc: BaseException) -> Optional[BusinessResult]:
        """执行抛异常后的收尾：修订不一致或不确定性时落 UNCERTAIN，其它交给 Worker 重试。"""
        mismatch_reason = self._revision_mismatch_reason(exc)
        if mismatch_reason:
            self._uncertain = True
            self._uncertain_reason = mismatch_reason
            self._mark_uncertain(
                reason=mismatch_reason,
                failure_code=CheckpointRevisionMismatchError.failure_code,
            )
            return BusinessResult.NEEDS_REVIEW
        if self.is_uncertain():
            self._mark_uncertain(reason=self._uncertain_reason or self._binding_info())
            return BusinessResult.NEEDS_REVIEW
        return None
