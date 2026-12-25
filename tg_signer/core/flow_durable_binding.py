"""Durable PulseFlow 执行绑定：把后端 worker 的持久运行上下文带入 SDK 执行链路。

后端在消费持久执行队列时创建一次 durable run，并通过 ContextVar 把该运行的
检查点与副作用回执端口注入当前协程。``tg_signer`` 的 PulseFlow 执行入口据此
使用持久检查点适配器，而不是直接调用 ``engine.run()``。

该模块只依赖 ``tg_signer.core`` 内部协议，不反向依赖 ``backend``。
"""

from __future__ import annotations

import hashlib
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from typing import List, Optional

from tg_signer.core.flow_checkpoint_adapter import CheckpointSink
from tg_signer.core.flow_side_effects import (
    OperationIntentSink,
    UncertainSideEffectPolicy,
)

_MAX_SCOPE_ID_LEN = 64


@dataclass
class DurableRunBinding:
    """一次持久运行的执行绑定（按账号/任务隔离，跨聊天作用域派生检查点键）。"""

    run_id: str
    account_name: str
    task_name: str
    checkpoint_sink: CheckpointSink
    intent_sink: OperationIntentSink
    workflow_version: str = "pulseflow-v4"
    config_revision: str = ""
    uncertain_policy: UncertainSideEffectPolicy = (
        UncertainSideEffectPolicy.TERMINATE_UNCERTAIN
    )
    # 执行中发现的“已确认外部操作但节点未提交”等不确定情形，供 worker 落库。
    uncertain_operation_ids: List[str] = field(default_factory=list)
    # 恢复前发现检查点与当前配置修订/流程图不一致时的原因，供 worker 落 UNCERTAIN。
    revision_mismatch_reason: str = ""

    def scope_run_id(self, chat_id: object, thread_id: Optional[object]) -> str:
        """为单个聊天/话题派生稳定的检查点作用域键。

        同一任务可能包含多个聊天，节点 ID 会重复；按聊天作用域隔离检查点，
        避免跨聊天误跳过节点。键长度限制在 64 字符内（数据库列宽），超长时
        使用稳定哈希后缀。
        """
        suffix = f"chat:{chat_id}"
        if thread_id is not None:
            suffix += f":thread:{thread_id}"
        candidate = f"{self.run_id}:{suffix}"
        if len(candidate) <= _MAX_SCOPE_ID_LEN:
            return candidate
        digest = hashlib.sha1(suffix.encode("utf-8")).hexdigest()[:16]
        head = self.run_id[: _MAX_SCOPE_ID_LEN - len(digest) - 1]
        return f"{head}:{digest}"

    def note_uncertain(self, operation_ids: Optional[List[str]]) -> None:
        for op_id in operation_ids or []:
            if op_id and op_id not in self.uncertain_operation_ids:
                self.uncertain_operation_ids.append(op_id)

    def note_revision_mismatch(self, reason: str) -> None:
        if reason and not self.revision_mismatch_reason:
            self.revision_mismatch_reason = reason


_durable_binding_var: ContextVar[Optional[DurableRunBinding]] = ContextVar(
    "tg_signer_durable_run_binding", default=None
)


def set_durable_binding(
    binding: Optional[DurableRunBinding],
) -> Token[Optional[DurableRunBinding]]:
    return _durable_binding_var.set(binding)


def reset_durable_binding(token: Token[Optional[DurableRunBinding]]) -> None:
    _durable_binding_var.reset(token)


def get_durable_binding() -> Optional[DurableRunBinding]:
    return _durable_binding_var.get()
