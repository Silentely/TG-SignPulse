"""UserSigner 执行编排 Mixin（从 runtime.py 拆分）。

任务对象执行主流程（sign_a_chat / normal_run / 定时调度）与消息入口；
CLI 配置见 signer_config.py，动作执行见 signer_actions.py。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import random
import re
import time
from datetime import datetime, timedelta
from typing import Any, Optional, Union

from croniter import croniter

from tg_signer.compat import (
    EditedMessageHandler,
    Message,
    MessageHandler,
    errors,
    filters,
)
from tg_signer.config import (
    ClickKeyboardByTextAction,
    PluginAction,
    SendTextAction,
    SignChatV3,
    SupportAction,
)
from tg_signer.context_vars import task_retry_count_var
from tg_signer.core.client import Client, get_now
from tg_signer.core.context import chat_scope_key, get_chat_text, set_chat_text
from tg_signer.core.flow_adapter import (
    TelegramNodeExecutor,
)
from tg_signer.core.flow_adapter import (
    copy_action_with as _copy_action_with,
)
from tg_signer.core.gateway.rate_limit import FloodWaitActiveError
from tg_signer.core.plugins import PluginAccountUnavailableError
from tg_signer.core.template import render_template, render_template_recursive
from tg_signer.log_utils import safe_text_preview
from tg_signer.runtime.errors import ErrorCategory, is_retry_blocked
from tg_signer.utils import read_positive_float_env, read_positive_int_env

logger = logging.getLogger("tg_signer.runtime.runner")
SIGN_REPLY_HANDLER_GROUP = -1


def _coerce_task_config_dict(cfg: Any) -> dict[str, Any]:
    """将 dict 或带 to_dict()/dict() 方法的配置对象规范化为字典。"""
    if cfg is None:
        return {}
    if isinstance(cfg, dict):
        return cfg
    to_dict = getattr(cfg, "to_dict", None)
    if callable(to_dict):
        res = to_dict()
        return res if isinstance(res, dict) else {}
    as_dict = getattr(cfg, "dict", None)
    if callable(as_dict):
        res = as_dict()
        return res if isinstance(res, dict) else {}
    return {}


def _resolve_task_name(cfg: Any, fallback: str = "") -> str:
    """从 dict 或配置对象中安全提取任务名。"""
    if isinstance(cfg, dict):
        return str(cfg.get("name") or fallback or "")
    return str(getattr(cfg, "name", "") or fallback or "")


def resolve_current_config_revision(signer_or_cfg: Any) -> str:
    """解析当前任务配置的业务权威 SHA-256 修订。

    传入 signer 实例时优先使用磁盘原始配置 ``raw_task_config``，回退 ``task_config``；
    也可直接传入配置 dict 或带 ``to_dict()/dict()`` 方法的配置对象。无配置时返回
    ``CONFIG_REVISION_UNKNOWN``。
    """
    from tg_signer.semantic.models import CONFIG_REVISION_UNKNOWN, config_revision

    if signer_or_cfg is None:
        return CONFIG_REVISION_UNKNOWN
    if isinstance(signer_or_cfg, dict):
        return (
            config_revision(signer_or_cfg) if signer_or_cfg else CONFIG_REVISION_UNKNOWN
        )

    cfg_dict = _coerce_task_config_dict(getattr(signer_or_cfg, "raw_task_config", None))
    if not cfg_dict:
        cfg_dict = _coerce_task_config_dict(getattr(signer_or_cfg, "task_config", None))
    if not cfg_dict:
        cfg_dict = _coerce_task_config_dict(signer_or_cfg)
    if not cfg_dict:
        return CONFIG_REVISION_UNKNOWN
    return config_revision(cfg_dict)


def _is_join_chat_kind(kind) -> bool:
    return kind == SupportAction.JOIN_CHAT or str(kind).upper() in {
        "JOIN_CHAT",
        str(SupportAction.JOIN_CHAT.value),
    }


def _chat_contains_join_chat(chat: SignChatV3) -> bool:
    """经典引擎回退前检查 actions/steps 是否包含加群动作。"""
    for action in getattr(chat, "actions", None) or []:
        kind = (
            action.get("action")
            if isinstance(action, dict)
            else getattr(action, "action", None)
        )
        if _is_join_chat_kind(kind):
            return True
    for step in getattr(chat, "steps", None) or []:
        kind = (
            step.get("action_type")
            if isinstance(step, dict)
            else getattr(step, "action_type", None)
        )
        if _is_join_chat_kind(kind):
            return True
    return False


class _CutoverNodeExecutor(TelegramNodeExecutor):
    def __init__(self, *args, executed_path=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._executed_path = executed_path

    async def _call_unlocked(self, node, context):
        if self._executed_path is not None:
            self._executed_path.append(node.id)
        outcome = await super()._call_unlocked(node, context)
        if not outcome.output_text:
            raw_act = node.metadata.get("raw_action") or getattr(node, "params", {})
            if isinstance(raw_act, dict):
                act_txt = raw_act.get("text", "")
            else:
                act_txt = getattr(raw_act, "text", "")
            if act_txt:
                outcome.output_text = act_txt
        stop_signal = (
            bool(getattr(self.runner.context, "stop_after_current_action", False))
            or outcome.matched_terminal
        )
        next_id = getattr(node, "next_node_id", None)
        graph = self.compat.graph
        next_node = graph.nodes.get(next_id) if graph and next_id else None
        explicit_successor = bool(
            next_node is not None and not next_node.metadata.get("raw_action")
        )
        raw_action = node.metadata.get("raw_action")
        explicit_stop = getattr(raw_action, "stop_flow_on_terminal", False) is True
        if explicit_successor and not explicit_stop:
            self.runner.context.stop_after_current_action = False
            return outcome
        if stop_signal:
            self.runner.context.stop_after_current_action = False
            from tg_signer.core.flow_models import (
                FlowSignal,
                NodeStatus,
            )

            if outcome.status in (
                NodeStatus.SUCCESS,
                NodeStatus.TERMINAL_EARLY,
                NodeStatus.SKIPPED,
            ):
                outcome.signal = FlowSignal.HALT_SUCCESS
            else:
                outcome.signal = FlowSignal.HALT_FAIL
        return outcome


class SignerRunnerMixin:
    async def _send_account_unavailable_alert(
        self,
        *,
        account_name: str,
        task_name: str,
        message: str,
    ) -> None:
        """账号不可用时触发告警（通过解耦的 alert 处理器分发，保持核心库纯洁）。"""
        import inspect

        alert_handler = getattr(self, "account_unavailable_alert_handler", None)
        if alert_handler is not None and callable(alert_handler):
            try:
                res = alert_handler(
                    account_name=account_name,
                    task_name=task_name,
                    message=message,
                )
                if inspect.isawaitable(res):
                    await res
            except Exception as e:
                logger.warning("Account unavailable alert handler failed: %s", e)

    def _track_event_publish(self, publication) -> asyncio.Task:
        tasks = getattr(self, "_event_publish_tasks", None)
        if tasks is None:
            tasks = self._event_publish_tasks = set()
        task = asyncio.create_task(publication)
        tasks.add(task)

        def done(completed):
            tasks.discard(completed)
            if not completed.cancelled() and completed.exception() is not None:
                logger.error("Event publication failed", exc_info=completed.exception())

        task.add_done_callback(done)
        return task

    async def _drain_event_publish_tasks(self, *, timeout: float = 1.0) -> None:
        tasks = set(getattr(self, "_event_publish_tasks", ()))
        if not tasks:
            return
        try:
            _, pending = await asyncio.wait(tasks, timeout=timeout)
        except asyncio.CancelledError:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        for task in pending:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _resolve_chat_peer(
        self,
        chat: SignChatV3,
        *,
        raise_on_error: bool = False,
    ):
        """解析 chat 的 peer（必要时用 get_dialogs 补回 access_hash）。

        ``raise_on_error=False`` 时只记录告警并返回 None，用于任务开始前的
        批量预热，避免一个坏会话阻塞整条任务。
        执行前校验已确认目标时强制刷新，避免复用预热时的可达性结果。
        """
        try:
            from tg_signer.core.peer_resolver import (
                DEFAULT_DIALOG_LIMIT,
                resolve_peer_id,
            )

            dialog_limit = read_positive_int_env(
                "SIGN_TASK_PEER_DIALOG_LIMIT", DEFAULT_DIALOG_LIMIT, 1
            )
            cache_lookup = getattr(self, "_find_cached_chat", None)
            confirmed = getattr(chat, "resolved_target", None)

            async def _resolve():
                return await resolve_peer_id(
                    self.app,
                    chat.chat_id,
                    name=chat.name,
                    expected_name=chat.name,
                    dialog_limit=dialog_limit,
                    cache_lookup=cache_lookup,
                    **(
                        {"username": confirmed.username, "exact_id": True}
                        if confirmed is not None
                        else {}
                    ),
                )

            from tg_signer.core.gateway.runtime import (
                get_gateway_runtime,
                is_bindable_client,
                is_gateway_enabled,
                peer_cache_scope,
            )

            spec = getattr(self, "_gateway_spec", None)
            runtime = get_gateway_runtime()
            try:
                binding = await runtime.ensure_binding(self.app, spec)
            except Exception:
                binding = None
            if binding is None:
                if (
                    spec is None
                    or not is_gateway_enabled()
                    or not is_bindable_client(self.app)
                ):
                    return await _resolve()
                # 未绑定时缺少 Actor 的保护，串行更新该账号的本地 peer 存储。
                return await runtime.rate_limiter.execute_unbound(
                    spec.account_name, _resolve, on_retry=self._ensure_app_ready
                )
            # peer 预热落在客户端本地存储：缓存键必须包含客户端作用域与解析
            # 输入，string session 每轮新客户端不会复用旧客户端的解析结果。
            cache_key = (
                peer_cache_scope(self.app),
                chat.chat_id,
                chat.name,
                dialog_limit,
                confirmed.username if confirmed is not None else None,
                confirmed is not None,
            )
            return await binding.resolve_peer(
                chat.chat_id,
                lambda _ref: _resolve(),
                force_refresh=raise_on_error and confirmed is not None,
                cache_key=cache_key,
                on_retry=self._ensure_app_ready,
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if raise_on_error:
                self.log(
                    f"预热会话失败: chat_id={chat.chat_id}, error={type(e).__name__}: {e}",
                    level="ERROR",
                )
                if isinstance(e, FloodWaitActiveError):
                    raise
                error = RuntimeError(f"Failed to preheat chat_id {chat.chat_id}: {e}")
                if is_retry_blocked(e):
                    error.gateway_retried = getattr(e, "gateway_retried", False)
                    error.non_retryable = getattr(e, "non_retryable", False)
                    error.error_classification = getattr(
                        e, "error_classification", None
                    )
                raise error from e
            self.log(
                f"peer 预热异常: chat_id={chat.chat_id}, {type(e).__name__}: {e}",
                level="WARNING",
            )
        return None

    async def preheat_chats(self, chats: list[SignChatV3]):
        """任务开始前统一恢复所有会话的 peer/access_hash。

        必须在注册消息 handler 之前调用：历史 chat_id 若被修正
        （例如频道缺 `-100` 前缀），handler 的 filters.chat 需要拿到修正后的 id。
        """
        for chat in chats:
            if getattr(
                chat, "resolved_target", None
            ) is None and self._starts_with_join_chat(chat):
                continue
            resolution = await self._resolve_chat_peer(chat)
            if resolution is None:
                continue
            if resolution.method.startswith("id-variant:") or resolution.method in (
                "username",
                "username-hint",
            ):
                if resolution.chat_id and resolution.chat_id != chat.chat_id:
                    self.log(
                        f"chat_id 已修正: {chat.chat_id} -> {resolution.chat_id}（方式: {resolution.method}）",
                        level="WARNING",
                    )
                    chat.chat_id = resolution.chat_id
            elif resolution.method != "direct":
                self.log(
                    f"已恢复 peer: chat_id={chat.chat_id}, 方式={resolution.method}, 扫描会话数={resolution.dialogs_scanned}",
                    level="WARNING",
                )

    @staticmethod
    def _starts_with_join_chat(chat: SignChatV3) -> bool:
        from tg_signer.core.flow_models import (
            DelayNode,
            ExecutionGraph,
            ParallelNode,
            SubflowNode,
        )

        def entry_starts_with_join(graph: ExecutionGraph) -> bool:
            entry_id = graph.resume_from_node_id or graph.entry_node_id
            seen = set()
            # 延时节点不访问聊天，后继 JOIN 仍可负责建立 peer。
            while isinstance(entry := graph.nodes.get(entry_id), DelayNode):
                if entry_id in seen:
                    return False
                seen.add(entry_id)
                entry_id = entry.next_node_id
            if isinstance(entry, SubflowNode) and entry.subflow_graph is not None:
                return entry_starts_with_join(entry.subflow_graph)
            if isinstance(entry, ParallelNode):
                return any(entry_starts_with_join(branch) for branch in entry.branches)
            return _is_join_chat_kind(getattr(entry, "action_type", None))

        if getattr(chat, "flow_graph", None) or getattr(chat, "steps", None):
            try:
                graph = ExecutionGraph.compile(chat)
            except ValueError:
                # 预热不替代正式编译，也不因一个会话的无效配置阻断其余会话。
                return False
            return entry_starts_with_join(graph)
        actions = getattr(chat, "actions", None)
        return bool(actions and _is_join_chat_kind(getattr(actions[0], "action", None)))

    async def sign_a_chat(
        self,
        chat: SignChatV3,
    ):
        if (
            hasattr(self, "app")
            and self.app is not None
            and not getattr(self, "_skip_peer_warmup", False)
            and (
                getattr(chat, "resolved_target", None) is not None
                or not self._starts_with_join_chat(chat)
            )
        ):
            resolution = await self._resolve_chat_peer(chat, raise_on_error=True)
            if resolution is not None:
                if resolution.method.startswith("id-variant:") or resolution.method in (
                    "username",
                    "username-hint",
                ):
                    if resolution.chat_id and resolution.chat_id != chat.chat_id:
                        self.log(
                            f"chat_id 已修正: {chat.chat_id} -> {resolution.chat_id}（方式: {resolution.method}）",
                            level="WARNING",
                        )
                        chat.chat_id = resolution.chat_id
                elif resolution.method != "direct":
                    self.log(
                        f"已恢复 peer: chat_id={chat.chat_id}, 方式={resolution.method}, 扫描会话数={resolution.dialogs_scanned}",
                        level="WARNING",
                    )
        self.log(self._describe_chat_run(chat))
        self.context.pulseflow_side_effect_started = False

        override_engine = os.getenv("PULSEFLOW_ENGINE_OVERRIDE", "").strip().lower()
        if override_engine in {"classic", "v3"}:
            if getattr(chat, "flow_graph", None):
                err_msg = (
                    f"任务 (chat_id={chat.chat_id}) 配置为 flow_graph 图结构任务，"
                    "旧版经典引擎 (classic/v3) 不支持执行 flow_graph，"
                    "请移除 PULSEFLOW_ENGINE_OVERRIDE 环境变量以使用 PulseFlow 引擎"
                )
                logger.error(err_msg)
                self.log(err_msg, level="ERROR")
                raise RuntimeError(err_msg)
            logger.critical("[EMERGENCY_OVERRIDE] 触发紧急回滚 Classic 引擎运行")
            self.log(
                "[EMERGENCY_OVERRIDE] 触发紧急回滚 Classic 引擎运行", level="CRITICAL"
            )
            return await self._run_classic_chat(chat)

        from tg_signer.core.flow_routing import resolve_execution_engine

        task_engine = getattr(getattr(self, "config", None), "execution_engine", None)
        global_engine = getattr(self, "execution_engine", None)
        engine_code, engine_display, engine_source = resolve_execution_engine(
            chat,
            task_engine=task_engine,
            global_engine=global_engine,
        )
        self.log(f"当前任务使用执行引擎: {engine_display} (来源: {engine_source})")
        return await self._run_pulseflow_chat(chat, engine_source=engine_source)

    async def _run_classic_chat(self, chat: SignChatV3):
        """Classic (v3) 紧急回退执行逻辑。"""
        if getattr(chat, "flow_graph", None):
            err_msg = (
                f"任务 (chat_id={chat.chat_id}) 配置为 flow_graph 图结构任务，"
                "旧版经典引擎 (classic/v3) 不支持执行 flow_graph，"
                "请移除 PULSEFLOW_ENGINE_OVERRIDE 环境变量以使用 PulseFlow 引擎"
            )
            logger.error(err_msg)
            self.log(err_msg, level="ERROR")
            raise RuntimeError(err_msg)
        if _chat_contains_join_chat(chat):
            from tg_signer.core.join_chat import (
                JoinChatError,
                JoinChatResult,
                JoinChatStatus,
            )

            err_msg = (
                f"任务 (chat_id={chat.chat_id}) 配置了加群动作，"
                "加群仅支持 PulseFlow 引擎，"
                "请移除 PULSEFLOW_ENGINE_OVERRIDE 环境变量后重试"
            )
            logger.error(err_msg)
            self.log(err_msg, level="ERROR")
            raise JoinChatError(JoinChatResult(JoinChatStatus.FAILED, err_msg))
        if getattr(chat, "steps", None) is not None:
            # 与旧版 actions 流程保持一致：任务级 retry_count 控制整个工作流重试次数。
            max_workflow_attempts = max(
                1,
                int(
                    task_retry_count_var.get()
                    or read_positive_int_env("SIGN_TASK_FLOW_RETRY_ATTEMPTS", 1, 1)
                ),
            )
            last_error: Optional[Exception] = None
            for attempt in range(1, max_workflow_attempts + 1):
                try:
                    return await self._run_workflow_chat(chat)
                except Exception as exc:
                    last_error = exc
                    if is_retry_blocked(exc) or attempt >= max_workflow_attempts:
                        raise
                    if getattr(self.context, "pulseflow_side_effect_started", False):
                        self.log(
                            "工作流已产生外部副作用，跳过整流程重试以避免重复执行",
                            level="ERROR",
                        )
                        raise
                    self.log(
                        f"工作流第 {attempt}/{max_workflow_attempts} 次执行失败，准备重试: {exc}",
                        level="WARNING",
                    )
            if last_error is not None:  # pragma: no cover - loop always returns/raises
                raise last_error
            return None
        total_actions = len(chat.actions)
        if total_actions == 0:
            raise RuntimeError("任务没有配置任何执行动作")
        # 不扫历史预跳过：手动/定时均直接执行动作流；
        # 执行中由 bot 回调/新消息（已签到、签到成功等）触发 stop_after_current_action。
        max_flow_attempts = read_positive_int_env("SIGN_TASK_FLOW_RETRY_ATTEMPTS", 1, 1)
        # 优先从上下文变量读取任务级重试次数（backend 执行器写入），回退到环境变量
        try:
            _ctx_val = task_retry_count_var.get()
            if _ctx_val and _ctx_val > 0:
                max_flow_attempts = _ctx_val
        except (ImportError, LookupError):
            pass
        retry_backoff_steps = read_positive_int_env(
            "SIGN_TASK_RETRY_BACKOFF_STEPS", 0, 0
        )
        last_error: Optional[Exception] = None
        last_successful_index = 0

        for flow_attempt in range(1, max_flow_attempts + 1):
            # 从失败步骤开始回退，而非从最后成功步骤；retry_backoff_steps=0 表示从失败步骤原地重试
            failed_index = last_successful_index + 1 if last_successful_index > 0 else 1
            start_index = (
                max(1, failed_index - retry_backoff_steps) if flow_attempt > 1 else 1
            )
            if max_flow_attempts > 1:
                if flow_attempt > 1 and start_index > 1:
                    self.log(
                        f"开始第 {flow_attempt}/{max_flow_attempts} 次脚本流程尝试，从第 {start_index} 步继续"
                    )
                else:
                    self.log(
                        f"开始第 {flow_attempt}/{max_flow_attempts} 次脚本流程尝试"
                    )
            try:
                if start_index == 1:
                    scope_key = chat_scope_key(chat.chat_id, chat.message_thread_id)
                    if scope_key in self.context.chat_messages:
                        self.context.chat_messages[scope_key].clear()
                    else:
                        self.context.chat_messages[scope_key] = {}
                    self.context.step_outputs = {}
                    set_chat_text(
                        self.context,
                        chat.chat_id,
                        chat.message_thread_id,
                        "last_output",
                        "",
                    )
                    set_chat_text(
                        self.context,
                        chat.chat_id,
                        chat.message_thread_id,
                        "last_received_text",
                        "",
                    )
                self.context.stop_after_current_action = False
                self.context.stop_reason = None
                self.context.last_callback_answer = None
                for index in range(start_index, total_actions + 1):
                    action = chat.actions[index - 1]

                    # 1. 检查 skip_if_matched 条件跳过
                    if getattr(action, "skip_if_matched", None):
                        skip_pat = str(action.skip_if_matched).strip()
                        match_src = str(
                            get_chat_text(
                                self.context,
                                chat.chat_id,
                                chat.message_thread_id,
                                "last_output",
                            )
                            or get_chat_text(
                                self.context,
                                chat.chat_id,
                                chat.message_thread_id,
                                "last_received_text",
                            )
                        )
                        matched = False
                        if skip_pat and match_src:
                            if skip_pat in match_src:
                                matched = True
                            else:
                                try:
                                    if re.search(skip_pat, match_src, re.IGNORECASE):
                                        matched = True
                                except re.error:
                                    pass
                        if matched:
                            self.log(
                                f"{self._current_action_step_label()}满足跳过条件（skip_if_matched='{skip_pat}'），跳过此步骤"
                            )
                            last_successful_index = index
                            continue

                    # 2. 构建模板上下文并渲染动态宏变量
                    me_user = getattr(self, "me", None)
                    tmpl_ctx = {
                        "account": {
                            "name": str(getattr(self, "_account", "") or ""),
                            "phone": getattr(me_user, "phone_number", ""),
                            "username": getattr(me_user, "username", ""),
                            "first_name": getattr(me_user, "first_name", ""),
                        },
                        "chat": {
                            "id": chat.chat_id,
                            "name": getattr(chat, "name", ""),
                        },
                        "step": getattr(self.context, "step_outputs", {}),
                        "prev_output": get_chat_text(
                            self.context,
                            chat.chat_id,
                            chat.message_thread_id,
                            "last_output",
                        ),
                        "prev": {
                            "output": get_chat_text(
                                self.context,
                                chat.chat_id,
                                chat.message_thread_id,
                                "last_output",
                            )
                        },
                        "last_message": get_chat_text(
                            self.context,
                            chat.chat_id,
                            chat.message_thread_id,
                            "last_received_text",
                        ),
                    }

                    exec_action = action
                    if isinstance(action, SendTextAction):
                        rendered_text = render_template(action.text, tmpl_ctx)
                        if rendered_text != action.text:
                            exec_action = _copy_action_with(action, text=rendered_text)
                    elif isinstance(action, ClickKeyboardByTextAction):
                        rendered_text = render_template(action.text, tmpl_ctx)
                        if rendered_text != action.text:
                            exec_action = _copy_action_with(action, text=rendered_text)
                    elif isinstance(action, PluginAction):
                        rendered_params = render_template_recursive(
                            action.params, tmpl_ctx
                        )
                        exec_action = _copy_action_with(action, params=rendered_params)
                    elif hasattr(action, "ai_prompt") and action.ai_prompt:
                        # 渲染仅对携带 ai_prompt 字段的动作生效；当前承载该字段的均为
                        # pydantic 模型（_copy_action_with 走 model_copy），非 pydantic
                        # 对象会因既无 model_copy 也无 copy 而静默保持原值
                        rendered_prompt = render_template(action.ai_prompt, tmpl_ctx)
                        if rendered_prompt != action.ai_prompt:
                            exec_action = _copy_action_with(
                                action, ai_prompt=rendered_prompt
                            )

                    action_description = self._set_current_action_context(
                        index,
                        total_actions,
                        exec_action,
                    )
                    action_delay = self._resolve_action_delay(
                        exec_action,
                        float(chat.action_interval or 0) if index > 1 else 0.0,
                    )
                    try:
                        if action_delay > 0:
                            self.log(
                                f"{self._current_action_step_label()}将在 {action_delay:g} 秒后执行：{action_description}"
                            )
                        self.log(
                            f"正在执行{self._current_action_step_label()}：{action_description}"
                        )
                        if action_delay > 0:
                            await asyncio.sleep(action_delay)
                        next_action = (
                            chat.actions[index] if index < total_actions else None
                        )
                        _step_max_retries = 2
                        result = None
                        step_failed = False
                        for _step_attempt in range(1, _step_max_retries + 1):
                            try:
                                result = await self.wait_for(
                                    chat,
                                    exec_action,
                                    next_action=next_action,
                                )
                                break
                            except Exception as step_exc:
                                if (
                                    self._is_transient_step_error(step_exc)
                                    and _step_attempt < _step_max_retries
                                ):
                                    self.log(
                                        f"{self._current_action_step_label()}瞬时错误，"
                                        f"{_step_attempt}/{_step_max_retries} 次重试: "
                                        f"{type(step_exc).__name__}: {safe_text_preview(step_exc, 120)}",
                                        level="WARNING",
                                    )
                                    await asyncio.sleep(1.0)
                                    continue
                                if getattr(action, "continue_on_error", False):
                                    self.log(
                                        f"{self._current_action_step_label()}出现错误，已配置容错继续（continue_on_error）: {step_exc}",
                                        level="WARNING",
                                    )
                                    step_failed = True
                                    result = None
                                    break
                                raise

                        if result is False and not step_failed:
                            if getattr(action, "continue_on_error", False):
                                self.log(
                                    f"{self._current_action_step_label()}执行返回失败，已配置容错继续（continue_on_error）",
                                    level="WARNING",
                                )
                                step_failed = True
                            else:
                                raise RuntimeError(
                                    f"{self._current_action_step_label()}执行失败：{action_description}"
                                )

                        if not step_failed:
                            self.log(
                                f"{self._current_action_step_label()}执行完成：{action_description}"
                            )
                        last_successful_index = index

                        # 记录动作执行产出至上下文供管道引用
                        out_val = ""
                        if isinstance(
                            exec_action, (SendTextAction, ClickKeyboardByTextAction)
                        ):
                            out_val = getattr(exec_action, "text", "")
                        elif isinstance(result, str):
                            out_val = result
                        elif (
                            result is not None
                            and result is not True
                            and result is not False
                        ):
                            out_val = str(result)

                        if not hasattr(self.context, "step_outputs") or not isinstance(
                            self.context.step_outputs, dict
                        ):
                            self.context.step_outputs = {}
                        self.context.step_outputs[index] = {"output": out_val}
                        self.context.step_outputs[str(index)] = {"output": out_val}
                        set_chat_text(
                            self.context,
                            chat.chat_id,
                            chat.message_thread_id,
                            "last_output",
                            out_val,
                        )
                        if self.context.stop_after_current_action:
                            stop_reason = (self.context.stop_reason or "").strip()
                            self.log(
                                "检测到任务已完成，停止执行后续动作"
                                + (f": {stop_reason}" if stop_reason else "")
                            )
                            self.context.stop_after_current_action = False
                            self.context.stop_reason = None
                            self.context.last_callback_answer = None
                            return
                    finally:
                        self.context.waiting_message = None
                        self._clear_current_action_context()
                return
            except Exception as exc:
                last_error = exc
                self.context.waiting_message = None
                if (
                    is_retry_blocked(exc)
                    or getattr(exc, "account_unavailable", None) is True
                    or getattr(self.context, "account_unavailable", None) is True
                    or flow_attempt >= max_flow_attempts
                ):
                    break
                _resume_idx = (
                    max(1, (last_successful_index + 1) - retry_backoff_steps)
                    if last_successful_index > 0
                    else 1
                )
                backoff_info = (
                    f"，从第 {_resume_idx} 步继续"
                    if _resume_idx > 1
                    else "，将从第 1 步重新开始"
                )
                self.log(
                    f"脚本流程第 {flow_attempt}/{max_flow_attempts} 次尝试失败"
                    f"{backoff_info}: {exc}",
                    level="WARNING",
                )
                base_interval = float(chat.action_interval or 0)
                if base_interval > 0:
                    exp_delay = min(base_interval * (2 ** (flow_attempt - 1)), 60.0)
                    jitter = random.uniform(0.5, 1.5)
                    retry_sleep = round(exp_delay + jitter, 1)
                else:
                    retry_sleep = read_positive_float_env(
                        "SIGN_TASK_RETRY_DELAY", 1.0, 0.01
                    )
                self.log(
                    f"触发重试退避，将在 {retry_sleep:g} 秒后进行第 {flow_attempt + 1}/{max_flow_attempts} 次重试...",
                    level="INFO",
                )
                await asyncio.sleep(retry_sleep)

        if (
            is_retry_blocked(last_error)
            or getattr(last_error, "account_unavailable", None) is True
            or getattr(self.context, "account_unavailable", False)
        ):
            raise last_error
        raise RuntimeError(
            f"脚本流程尝试 {max_flow_attempts} 次仍失败: {last_error}"
        ) from last_error

    async def run(
        self, num_of_dialogs=20, only_once: bool = False, force_rerun: bool = False
    ):
        if self.app.in_memory or self.app.session_string:
            return await self.in_memory_run(
                num_of_dialogs, only_once=only_once, force_rerun=force_rerun
            )
        return await self.normal_run(
            num_of_dialogs, only_once=only_once, force_rerun=force_rerun
        )

    async def in_memory_run(
        self, num_of_dialogs=20, only_once: bool = False, force_rerun: bool = False
    ):
        # Use the proper async context manager to integrate with ref counting
        # This avoids "Client is already terminated" when normal_run's internal
        # login() also uses 'async with app' which decrements refs to 0
        async with self.app:
            await self.normal_run(
                num_of_dialogs, only_once=only_once, force_rerun=force_rerun
            )

    async def _run_config_chats(self, config) -> list[dict]:
        from tg_signer.ai_protocols import AIResponseTruncatedError
        from tg_signer.core.run_results import aggregate_target_status

        targets = []
        last_chat_error = None
        for chat in config.chats:
            self.context.business_status = "not_evaluated"
            self.context.operation_receipts = []
            self.context.sign_chats[chat.chat_id].append(chat)
            target = {
                "account_name": getattr(self, "_account", ""),
                "chat_id": str(chat.chat_id),
                "thread_id": chat.message_thread_id,
                "execution_status": "completed",
                "business_status": "not_evaluated",
                "failure_category": None,
                "evidence": [],
                "retry_safe": False,
            }
            try:
                await self.sign_a_chat(chat)
                status = getattr(self.context, "business_status", "not_evaluated")
                target["business_status"] = (
                    status if isinstance(status, str) else "not_evaluated"
                )
                target["evidence"] = getattr(self.context, "operation_receipts", [])
            except Exception as exc:
                # 任一目标已停止重试时，后续普通失败不能触发整个任务重放。
                if not is_retry_blocked(last_chat_error) or is_retry_blocked(exc):
                    last_chat_error = exc
                is_account_err = (
                    isinstance(exc, PluginAccountUnavailableError)
                    or getattr(exc, "account_unavailable", None) is True
                    or getattr(self.context, "account_unavailable", None) is True
                )
                unknown = (
                    (
                        getattr(exc, "non_retryable", False)
                        and not getattr(exc, "gateway_retried", False)
                    )
                    or getattr(
                        getattr(exc, "error_classification", None), "category", None
                    )
                    == ErrorCategory.UNCERTAIN_SIDE_EFFECT
                    or self.context.business_status == "unknown"
                )
                stop_reason = (
                    getattr(exc, "stop_reason", None)
                    or getattr(self.context, "stop_reason", None)
                    or str(exc)
                )
                failure_category = (
                    "account_unavailable"
                    if is_account_err
                    else (
                        getattr(exc, "failure_code", None)
                        or (
                            "ai_response_truncated"
                            if isinstance(exc, AIResponseTruncatedError)
                            else "target_failed"
                        )
                    )
                )
                target.update(
                    execution_status="aborted" if is_account_err else "failed",
                    business_status="failed"
                    if is_account_err
                    or getattr(exc, "failure_code", None) == "ai_group_reply_failed"
                    or str(getattr(exc, "failure_code", "")).startswith("join_chat_")
                    else ("unknown" if unknown else "failed"),
                    failure_category=failure_category,
                    retry_safe=not (is_account_err or unknown or is_retry_blocked(exc)),
                    error=str(exc),
                    stop_reason=stop_reason if is_account_err else None,
                )
                if is_account_err:
                    self.context.business_status = "failed"
                    self.context.stop_reason = stop_reason
                    self.context.account_unavailable = True
                    acc_name = getattr(self, "_account", "") or target.get(
                        "account_name", ""
                    )
                    task_nm = (
                        getattr(self, "_task_name", "")
                        or getattr(config, "name", "")
                        or "sign_task"
                    )
                    await self._send_account_unavailable_alert(
                        account_name=acc_name,
                        task_name=task_nm,
                        message=stop_reason,
                    )
                self.log(
                    f"签到失败: {exc} (chat_id={chat.chat_id})",
                    level="WARNING",
                )
                logger.warning(
                    "Sign chat failed for chat_id=%s",
                    chat.chat_id,
                    exc_info=True,
                )
                continue
            finally:
                targets.append(target)
                scope_key = chat_scope_key(chat.chat_id, chat.message_thread_id)
                # Always clear chat messages & per-chat waiters to prevent memory accumulation
                if scope_key in self.context.chat_messages:
                    self.context.chat_messages[scope_key].clear()
                self.context.waiting_message = None
                waiters = getattr(self, "_delayed_keyboard_waiters", None)
                if isinstance(waiters, dict):
                    for wkey in [
                        k
                        for k in waiters
                        if isinstance(k, tuple) and k and k[0] == scope_key
                    ]:
                        waiters.pop(wkey, None)

            await asyncio.sleep(config.sign_interval)

        if last_chat_error is not None:
            self.context.last_chat_error = last_chat_error
        self.context.target_results = targets
        self.context.aggregate_status = aggregate_target_status(targets)
        self.context.business_status = self.context.aggregate_status
        return targets

    async def _run_workflow_chat(self, chat: SignChatV3):
        self.log(
            "WorkflowEngine 已废弃，建议迁移至 PulseFlowEngine (v4)",
            level="WARNING",
        )
        from tg_signer.config import action_from_step
        from tg_signer.core.workflow_engine import (
            WorkflowContext,
            WorkflowDefinition,
            WorkflowEngine,
            WorkflowStep,
        )

        wf_steps = [s.to_workflow_step() for s in (chat.steps or [])]
        wf_def = WorkflowDefinition(
            steps=wf_steps, initial_step_id=str(chat.initial_step_id or "")
        )

        run_id = str(
            getattr(self.context, "run_id", "") or int(asyncio.get_event_loop().time())
        )
        account_name = str(getattr(self, "_account", "") or "")
        task_name = str(getattr(self, "_task_name", "") or "")
        wf_ctx = WorkflowContext(
            run_id=run_id,
            account_name=account_name,
            task_name=task_name,
        )

        scope_key = chat_scope_key(chat.chat_id, chat.message_thread_id)
        if scope_key in self.context.chat_messages:
            self.context.chat_messages[scope_key].clear()
        else:
            self.context.chat_messages[scope_key] = {}
        self.context.step_outputs = {}
        set_chat_text(
            self.context, chat.chat_id, chat.message_thread_id, "last_output", ""
        )
        set_chat_text(
            self.context,
            chat.chat_id,
            chat.message_thread_id,
            "last_received_text",
            "",
        )
        self.context.stop_after_current_action = False
        self.context.stop_reason = None
        self.context.last_callback_answer = None

        step_cfg_map = {s.step_id: s for s in (chat.steps or [])}
        engine = WorkflowEngine()

        async def _execute_step(step: WorkflowStep, ctx: WorkflowContext) -> bool:
            step_cfg = step_cfg_map.get(step.step_id)
            if not step_cfg:
                raise RuntimeError(f"未找到步骤配置: {step.step_id}")

            action = action_from_step(step_cfg)

            # 1. 检查 skip_if_matched 条件跳过
            if getattr(action, "skip_if_matched", None):
                skip_pat = str(action.skip_if_matched).strip()
                match_src = str(
                    get_chat_text(
                        self.context,
                        chat.chat_id,
                        chat.message_thread_id,
                        "last_output",
                    )
                    or get_chat_text(
                        self.context,
                        chat.chat_id,
                        chat.message_thread_id,
                        "last_received_text",
                    )
                )
                matched = False
                if skip_pat and match_src:
                    if skip_pat in match_src:
                        matched = True
                    else:
                        try:
                            if re.search(skip_pat, match_src, re.IGNORECASE):
                                matched = True
                        except re.error:
                            pass
                if matched:
                    self.log(
                        f"步骤 {step.step_id} 满足跳过条件（skip_if_matched='{skip_pat}'），跳过此步骤"
                    )
                    return True

            # 2. 构建模板上下文并渲染动态宏变量
            me_user = getattr(self, "me", None)
            tmpl_ctx = {
                "account": {
                    "name": str(getattr(self, "_account", "") or ""),
                    "phone": getattr(me_user, "phone_number", ""),
                    "username": getattr(me_user, "username", ""),
                    "first_name": getattr(me_user, "first_name", ""),
                },
                "chat": {
                    "id": chat.chat_id,
                    "name": getattr(chat, "name", ""),
                },
                "step": getattr(self.context, "step_outputs", {}),
                "prev_output": get_chat_text(
                    self.context, chat.chat_id, chat.message_thread_id, "last_output"
                ),
                "prev": {
                    "output": get_chat_text(
                        self.context,
                        chat.chat_id,
                        chat.message_thread_id,
                        "last_output",
                    )
                },
                "last_message": get_chat_text(
                    self.context,
                    chat.chat_id,
                    chat.message_thread_id,
                    "last_received_text",
                ),
            }

            exec_action = action
            if isinstance(action, SendTextAction):
                rendered_text = render_template(action.text, tmpl_ctx)
                if rendered_text != action.text:
                    exec_action = _copy_action_with(action, text=rendered_text)
            elif isinstance(action, ClickKeyboardByTextAction):
                rendered_text = render_template(action.text, tmpl_ctx)
                if rendered_text != action.text:
                    exec_action = _copy_action_with(action, text=rendered_text)
            elif isinstance(action, PluginAction):
                rendered_params = render_template_recursive(action.params, tmpl_ctx)
                exec_action = _copy_action_with(action, params=rendered_params)
            elif hasattr(action, "ai_prompt") and action.ai_prompt:
                rendered_prompt = render_template(action.ai_prompt, tmpl_ctx)
                if rendered_prompt != action.ai_prompt:
                    exec_action = _copy_action_with(action, ai_prompt=rendered_prompt)

            total_steps = len(chat.steps or [])
            # WorkflowEngine.run 在调用 step_executor 之前已将 total_steps_executed +1，
            # 因此进入此处时该值即为当前步骤的 1-based 执行序号。
            step_index = ctx.total_steps_executed
            action_description = self._set_current_action_context(
                step_index,
                total_steps,
                exec_action,
            )
            action_delay = self._resolve_action_delay(
                exec_action,
                float(chat.action_interval or 0)
                if ctx.total_steps_executed > 1
                else 0.0,
            )
            try:
                if action_delay > 0:
                    self.log(
                        f"步骤 {step.step_id} 将在 {action_delay:g} 秒后执行：{action_description}"
                    )
                self.log(f"正在执行步骤 {step.step_id}：{action_description}")
                if action_delay > 0:
                    await asyncio.sleep(action_delay)

                next_step_cfg = (
                    step_cfg_map.get(step.next_step_id) if step.next_step_id else None
                )
                next_action = action_from_step(next_step_cfg) if next_step_cfg else None

                # 单步骤瞬时错误重试保持既有动作语义；任务级 retry_count 在外层重跑整个工作流。
                _step_max_retries = 2
                result = None
                step_failed = False
                for _step_attempt in range(1, _step_max_retries + 1):
                    try:
                        result = await self.wait_for(
                            chat,
                            exec_action,
                            next_action=next_action,
                        )
                        break
                    except Exception as step_exc:
                        if getattr(
                            self.context, "pulseflow_side_effect_started", False
                        ) or getattr(step_exc, "non_retryable", False):
                            self.log(
                                f"步骤 {step.step_id} 已产生外部副作用或不可重试，跳过步骤级重试: {step_exc}",
                                level="WARNING",
                            )
                            raise
                        if (
                            self._is_transient_step_error(step_exc)
                            and _step_attempt < _step_max_retries
                        ):
                            self.log(
                                f"步骤 {step.step_id} 瞬时错误，"
                                f"{_step_attempt}/{_step_max_retries} 次重试: "
                                f"{type(step_exc).__name__}: {safe_text_preview(step_exc, 120)}",
                                level="WARNING",
                            )
                            await asyncio.sleep(1.0)
                            continue
                        if (
                            isinstance(step_exc, PluginAccountUnavailableError)
                            or getattr(step_exc, "account_unavailable", None) is True
                            or getattr(self.context, "account_unavailable", None)
                            is True
                        ):
                            self.context.stop_reason = (
                                getattr(step_exc, "stop_reason", None)
                                or getattr(self.context, "stop_reason", None)
                                or str(step_exc)
                            )
                            self.context.account_unavailable = True
                            self.context.business_status = "failed"
                            self.log(
                                f"步骤 {step.step_id} 账号不可用，中止工作流: {step_exc}",
                                level="ERROR",
                            )
                            step_failed = True
                            result = False
                            break
                        if getattr(action, "continue_on_error", False):
                            self.log(
                                f"步骤 {step.step_id} 出现错误，已配置容错继续（continue_on_error）: {step_exc}",
                                level="WARNING",
                            )
                            result = True
                        elif is_retry_blocked(step_exc):
                            raise
                        else:
                            self.log(
                                f"步骤 {step.step_id} 出现错误: {step_exc}",
                                level="WARNING",
                            )
                            step_failed = True
                            result = None
                        break

                if self.context.stop_after_current_action:
                    ctx.current_step_id = "COMPLETE"
                    return True

                if (
                    result is False
                    and getattr(action, "continue_on_error", False)
                    and getattr(self.context, "account_unavailable", None) is not True
                ):
                    self.log(
                        f"步骤 {step.step_id} 执行返回失败，已配置容错继续（continue_on_error）",
                        level="WARNING",
                    )
                    result = True

                if result is False or step_failed:
                    self.log(
                        f"步骤 {step.step_id} 执行失败：{action_description}",
                        level="WARNING",
                    )
                    return False

                self.log(f"步骤 {step.step_id} 执行完成：{action_description}")

                out_val = ""
                if isinstance(exec_action, (SendTextAction, ClickKeyboardByTextAction)):
                    out_val = getattr(exec_action, "text", "")
                elif isinstance(result, str):
                    out_val = result
                elif result is not None and result is not True and result is not False:
                    out_val = str(result)

                if not hasattr(self.context, "step_outputs") or not isinstance(
                    self.context.step_outputs, dict
                ):
                    self.context.step_outputs = {}
                self.context.step_outputs[step.step_id] = {"output": out_val}
                self.context.step_outputs[step_index] = {"output": out_val}
                self.context.step_outputs[str(step_index)] = {"output": out_val}
                set_chat_text(
                    self.context,
                    chat.chat_id,
                    chat.message_thread_id,
                    "last_output",
                    out_val,
                )

                if self.context.stop_after_current_action:
                    stop_reason = (self.context.stop_reason or "").strip()
                    self.log(
                        "检测到任务已完成，停止执行后续动作"
                        + (f": {stop_reason}" if stop_reason else "")
                    )
                    self.context.stop_after_current_action = False
                    self.context.stop_reason = None
                    self.context.last_callback_answer = None
                    ctx.current_step_id = "COMPLETE"
                    return True

                return True
            finally:
                self.context.waiting_message = None
                self._clear_current_action_context()

        try:
            res = await engine.run(wf_def, wf_ctx, step_executor=_execute_step)
        finally:
            self.context.workflow_path = wf_ctx.execution_path
            self.context.workflow_steps = wf_ctx.total_steps_executed

        if res.get("status") != "success":
            failed_step = (
                wf_ctx.execution_path[-1] if wf_ctx.execution_path else "unknown"
            )
            if getattr(self.context, "account_unavailable", None) is True:
                raise PluginAccountUnavailableError(
                    f"工作流因账号不可用中止于步骤 {failed_step}: {self.context.stop_reason}",
                    stop_reason=self.context.stop_reason,
                )
            raise RuntimeError(f"工作流执行失败，终止于步骤: {failed_step}")
        return

    async def normal_run(
        self, num_of_dialogs=20, only_once: bool = False, force_rerun: bool = False
    ):
        if getattr(self, "user", None) is None:
            await self.login(num_of_dialogs, print_chat=True)

        config = self.load_config(self.cfg_cls)
        if any(chat.requires_ai_setup for chat in config.chats):
            self.ensure_ai_cfg()
        if not config.chats:
            raise RuntimeError("任务没有配置任何会话")

        sign_record = self.load_sign_record()
        need_update_handlers = bool(getattr(config, "requires_updates", True))
        message_handler_ref = None
        edited_handler_ref = None

        async def sign_once():
            target_results = await self._run_config_chats(config)
            success_count = sum(
                r["execution_status"] == "completed" for r in target_results
            )
            if success_count == 0 and len(config.chats) > 0:
                last_chat_err = getattr(self.context, "last_chat_error", None)
                if last_chat_err:
                    if isinstance(last_chat_err, Exception) and is_retry_blocked(
                        last_chat_err
                    ):
                        raise last_chat_err
                    raise RuntimeError(f"{last_chat_err}")
                raise RuntimeError("所有会话均执行失败（详细请看运行日志）")

            completed_targets = sign_record.setdefault("targets", {})
            for row in target_results:
                if row["business_status"] in {"confirmed", "already_done"}:
                    completed_targets[f"{row['chat_id']}:{row['thread_id']}"] = (
                        now.isoformat()
                    )
            if all(
                r["execution_status"] == "completed"
                and r["business_status"]
                not in {"partial", "unknown", "failed", "needs_review"}
                for r in target_results
            ):
                sign_record[str(now.date())] = now.isoformat()
            try:
                from tg_signer.atomic_io import write_json_atomic

                write_json_atomic(self.sign_record_file, sign_record)
            except Exception:
                with open(self.sign_record_file, "w", encoding="utf-8") as fp:
                    json.dump(sign_record, fp)

        def need_sign(last_date_str):
            if force_rerun:
                return True
            if last_date_str not in sign_record:
                return True
            _last_sign_at = datetime.fromisoformat(sign_record[last_date_str])
            _cron_it = croniter(self._validate_sign_at(config.sign_at), _last_sign_at)
            _next_run: datetime = _cron_it.next(datetime)
            if _next_run > now:
                return False
            return True

        try:
            while True:
                try:
                    entered_ctx = False
                    started_here = False
                    use_async_ctx = inspect.iscoroutinefunction(
                        getattr(self.app, "__aenter__", None)
                    ) and inspect.iscoroutinefunction(
                        getattr(self.app, "__aexit__", None)
                    )
                    if use_async_ctx:
                        await self.app.__aenter__()
                        entered_ctx = True
                    elif not getattr(self.app, "is_connected", False):
                        await self.app.start()
                        started_here = True
                    try:
                        # 先恢复 peer/access_hash，再注册 handler，
                        # 这样历史 error chat_id 被修正后 filters.chat 才能匹配到消息。
                        if not getattr(self, "_peers_preheated", False) and not getattr(
                            self, "_skip_peer_warmup", False
                        ):
                            await self.preheat_chats(config.chats)
                            self._peers_preheated = True

                        if need_update_handlers and message_handler_ref is None:
                            current_chat_ids = []
                            for c in config.chats:
                                current_chat_ids.append(c.chat_id)
                                try:
                                    current_chat_ids.append(int(c.chat_id))
                                except (ValueError, TypeError):
                                    pass
                                if isinstance(c.chat_id, int):
                                    current_chat_ids.append(str(c.chat_id))
                            # 共享客户端的同一分组只执行首个匹配的处理器。
                            message_handler_ref = self.app.add_handler(
                                MessageHandler(
                                    self.on_message,
                                    filters.chat(current_chat_ids),
                                ),
                                group=SIGN_REPLY_HANDLER_GROUP,
                            )
                            edited_handler_ref = self.app.add_handler(
                                EditedMessageHandler(
                                    self.on_edited_message,
                                    filters.chat(current_chat_ids),
                                ),
                                group=SIGN_REPLY_HANDLER_GROUP,
                            )
                        now = get_now()
                        now_date_str = str(now.date())
                        self.context = self.ensure_ctx()
                        if need_sign(now_date_str):
                            if only_once and config.random_seconds > 0:
                                delay = random.randint(0, int(config.random_seconds))
                                if delay > 0:
                                    self.log(f"单次执行随机延迟: {delay} 秒")
                                    await asyncio.sleep(delay)
                            await sign_once()
                    finally:
                        if entered_ctx:
                            try:
                                await self.app.__aexit__(None, None, None)
                            except Exception:
                                # Already terminated or stopped - ignore
                                pass
                        elif started_here:
                            try:
                                if getattr(self.app, "is_connected", False):
                                    await self.app.stop()
                            except Exception:
                                # Already terminated or stopped - ignore
                                pass

                except (OSError, errors.Unauthorized) as e:
                    logger.exception(e)
                    if only_once:
                        raise
                    await asyncio.sleep(30)
                    continue

                if only_once:
                    break
                cron_it = croniter(self._validate_sign_at(config.sign_at), now)
                next_run: datetime = cron_it.next(datetime) + timedelta(
                    seconds=random.randint(0, int(config.random_seconds))
                )
                self.log(f"下次运行时间: {next_run}")
                sleep_secs = max(0.0, (next_run - now).total_seconds())
                await asyncio.sleep(sleep_secs)
        finally:
            # Always clean up handlers, even on exception
            if message_handler_ref:
                try:
                    if isinstance(message_handler_ref, tuple):
                        self.app.remove_handler(*message_handler_ref)
                    else:
                        self.app.remove_handler(message_handler_ref)
                except Exception:
                    pass
            if edited_handler_ref:
                try:
                    if isinstance(edited_handler_ref, tuple):
                        self.app.remove_handler(*edited_handler_ref)
                    else:
                        self.app.remove_handler(edited_handler_ref)
                except Exception:
                    pass
            await self._drain_event_publish_tasks()
            # Clear context to release message references
            if hasattr(self, "context") and self.context is not None:
                self.context.chat_messages.clear()
                self.context.sign_chats.clear()

    async def run_once(self, num_of_dialogs):
        return await self.run(num_of_dialogs, only_once=True, force_rerun=True)

    async def send_text(
        self, chat_id: int, text: str, delete_after: int = None, **kwargs
    ):
        if self.user is None:
            await self.login(print_chat=False)
        async with self.app:
            await self.send_message(chat_id, text, delete_after, **kwargs)

    async def send_dice_cli(
        self,
        chat_id: Union[str, int],
        emoji: str = "🎲",
        delete_after: int = None,
        **kwargs,
    ):
        if self.user is None:
            await self.login(print_chat=False)
        async with self.app:
            await self.send_dice(chat_id, emoji, delete_after, **kwargs)

    async def _on_message(
        self, client: Client, message: Message, is_edit: bool = False
    ):
        chats = self.context.sign_chats.get(message.chat.id)
        if not chats:
            self.log("忽略意料之外的聊天", level="WARNING")
            return
        private_chat = any(
            isinstance(chat, SignChatV3) and chat.has_ai_group_reply for chat in chats
        )
        message_thread_id = getattr(message, "message_thread_id", None) or getattr(
            message, "reply_to_top_message_id", None
        )
        has_unthreaded_chat = any(chat.message_thread_id is None for chat in chats)
        topic_matched = has_unthreaded_chat or any(
            chat.message_thread_id == message_thread_id for chat in chats
        )
        if not topic_matched:
            self.log(
                f"忽略非目标话题消息: chat_id={message.chat.id}, thread_id={message_thread_id}",
                level="WARNING",
            )
            return
        scope_key = chat_scope_key(message.chat.id, message_thread_id)
        cache_keys = {scope_key}
        if has_unthreaded_chat:
            cache_keys.add(message.chat.id)
        for key in cache_keys:
            chat_msgs = self.context.chat_messages.setdefault(key, {})
            chat_msgs[message.id] = message
            # Bound each cache independently to prevent memory growth.
            if len(chat_msgs) > 200:
                oldest_keys = sorted(chat_msgs.keys())[:100]
                for k in oldest_keys:
                    chat_msgs.pop(k, None)
        msg_text = (
            getattr(message, "text", None) or getattr(message, "caption", None) or ""
        )
        # 自己发出的消息（outgoing）不是机器人回复，不能覆盖 last_received_text
        is_outgoing_msg = bool(getattr(message, "outgoing", False))
        if msg_text and not is_outgoing_msg and not private_chat:
            if message_thread_id is None or has_unthreaded_chat:
                self.context.last_received_text = str(msg_text)
            if message_thread_id is not None:
                self.context.topic_last_received_text[scope_key] = str(msg_text)
        bus = getattr(self, "_event_bus", None)
        if bus is not None:
            try:
                import time

                from tg_signer.core.flow_event_bus import (
                    TelegramMessageEvent,
                    snapshot_inline_buttons,
                    snapshot_text_links,
                )

                ev_type = "EDITED_MESSAGE" if is_edit else "NEW_MESSAGE"
                is_outgoing = bool(getattr(message, "outgoing", False))
                ev = TelegramMessageEvent(
                    is_outgoing=is_outgoing,
                    event_id=f"msg_{message.chat.id}_{message.id}_{'edit' if is_edit else 'new'}",
                    chat_id=message.chat.id,
                    message_thread_id=message_thread_id,
                    message_id=message.id,
                    sender_id=getattr(getattr(message, "from_user", None), "id", None),
                    event_type=ev_type,
                    text=str(msg_text),
                    occurred_at=time.time(),
                    button_snapshot=snapshot_inline_buttons(message),
                    text_links=snapshot_text_links(message),
                )
                return SignerRunnerMixin._track_event_publish(
                    self, bus.publish(ev, include_legacy_scope=has_unthreaded_chat)
                )
            except Exception:
                pass

    async def on_message(self, client: Client, message: Message):
        await self._on_message(client, message, is_edit=False)

    async def on_edited_message(self, client, message: Message):
        await self._on_message(client, message, is_edit=True)

    async def _recover_bot_replies(self, chat_id: int, sent_message_id: int) -> int:
        replies = []
        async for message in self.app.get_chat_history(chat_id, limit=10):
            if message.id <= sent_message_id:
                break
            if getattr(message, "outgoing", False):
                # 同账号从其他客户端发出了新消息，无法判定无引用回复属于哪次指令。
                return 0
            sender = getattr(message, "from_user", None)
            if (
                getattr(getattr(message, "chat", None), "id", None) == chat_id
                and getattr(sender, "id", None) == chat_id
                and getattr(sender, "is_bot", False)
                and getattr(message, "reply_to_message_id", None)
                in (None, sent_message_id)
                and (message.text or message.caption)
            ):
                replies.append(message)
        recovered = 0
        for message in reversed(replies):
            publication = await self._on_message(self.app, message)
            if publication is not None:
                await publication
                recovered += 1
        return recovered

    async def _run_durable_pulseflow(
        self,
        binding,
        engine,
        chat: SignChatV3,
        graph,
        ctx,
        executor,
        bus,
    ):
        """在持久检查点适配器上执行 PulseFlow（崩溃安全恢复，不重复外部副作用）。"""
        from tg_signer.core.flow_checkpoint_adapter import (
            CheckpointRevisionMismatchError,
            NonRecoverableCheckpointError,
            assess_run_start_safety_async,
            graph_hash,
            resume_pulseflow_from_checkpoint,
            retry_pulseflow_from_failed_node,
            run_pulseflow_with_checkpoints,
        )
        from tg_signer.core.flow_models import (
            TERMINAL_COMPLETE_ID,
            TERMINAL_FAIL_ID,
        )
        from tg_signer.core.flow_side_effects import (
            SideEffectSafetyReport,
            UncertainSideEffectError,
        )
        from tg_signer.semantic.models import normalize_config_revision

        scope_run_id = binding.scope_run_id(chat.chat_id, chat.message_thread_id)
        raw_ctx_rev = normalize_config_revision(
            (getattr(ctx, "system", None) or {}).get("config_revision")
        )
        raw_signer_rev = resolve_current_config_revision(self)
        raw_binding_rev = normalize_config_revision(
            getattr(binding, "config_revision", "")
        )
        expected_config_revision = raw_ctx_rev or raw_signer_rev or raw_binding_rev
        expected_graph_hash = graph_hash(graph)
        try:
            latest = await assess_run_start_safety_async(
                scope_run_id,
                intent_sink=binding.intent_sink,
                checkpoint_sink=binding.checkpoint_sink,
                policy=binding.uncertain_policy,
                expected_config_revision=expected_config_revision,
                expected_graph_hash=expected_graph_hash,
            )
            if latest is not None:
                if not latest.recoverable:
                    raise NonRecoverableCheckpointError(
                        f"Durable checkpoint for run '{scope_run_id}' is "
                        f"non-recoverable: {latest.non_recoverable_reason or 'unknown'}"
                    )
                if latest.next_node_id in (TERMINAL_COMPLETE_ID, None):
                    last_status = str(
                        (latest.node_results.get(latest.current_node_id) or {}).get(
                            "status"
                        )
                        or ""
                    )
                    if last_status in {"failed", "timeout"}:
                        raise NonRecoverableCheckpointError(
                            f"Durable checkpoint for run '{scope_run_id}' ended in "
                            f"'{last_status}'; automatic replay is blocked"
                        )
                    # 终态检查点：上次已执行完毕但未来得及提交运行结果，
                    # 直接视为成功，绝不重放任何节点。业务状态取检查点中
                    # 增量推导的值（等待节点已确认/partial 不因恢复而丢失）。
                    if latest.last_output:
                        ctx.last_output = latest.last_output
                    business_status = latest.business_status or "not_evaluated"
                    return {
                        "status": "success",
                        "steps": latest.step_index,
                        "duration_ms": 0.0,
                        "path": list(latest.completed_node_ids),
                        "trace": [],
                        "metrics": {},
                        "business_status": business_status,
                        "operation_receipts": list(latest.operation_receipts),
                    }
                if latest.next_node_id == TERMINAL_FAIL_ID:
                    # 流级重试：保留 task_retry_count 的多轮重试语义，但只允许
                    # 定点重跑“未产生任何外部操作”的失败节点。
                    return await retry_pulseflow_from_failed_node(
                        engine,
                        graph,
                        ctx,
                        executor,
                        run_id=scope_run_id,
                        sink=binding.checkpoint_sink,
                        event_bus=bus,
                        intent_sink=binding.intent_sink,
                        uncertain_policy=binding.uncertain_policy,
                        expected_config_revision=expected_config_revision,
                        expected_graph_hash=expected_graph_hash,
                    )
                return await resume_pulseflow_from_checkpoint(
                    engine,
                    graph,
                    ctx,
                    executor,
                    run_id=scope_run_id,
                    sink=binding.checkpoint_sink,
                    event_bus=bus,
                    intent_sink=binding.intent_sink,
                    uncertain_policy=binding.uncertain_policy,
                    expected_config_revision=expected_config_revision,
                    expected_graph_hash=expected_graph_hash,
                )
            return await run_pulseflow_with_checkpoints(
                engine,
                graph,
                ctx,
                executor,
                run_id=scope_run_id,
                sink=binding.checkpoint_sink,
                workflow_version=binding.workflow_version,
                config_revision=expected_config_revision,
                graph_hash=expected_graph_hash,
                event_bus=bus,
                intent_sink=binding.intent_sink,
                uncertain_policy=binding.uncertain_policy,
                initial_safety=(
                    SideEffectSafetyReport(
                        safe_to_resume=True, reason="assessed_at_run_start"
                    )
                    if binding.intent_sink is not None
                    else None
                ),
            )
        except CheckpointRevisionMismatchError as exc:
            if hasattr(binding, "note_revision_mismatch"):
                binding.note_revision_mismatch(str(exc))
            raise
        except UncertainSideEffectError as exc:
            binding.note_uncertain(exc.operation_ids)
            raise

    async def _run_pulseflow_chat(
        self, chat: SignChatV3, engine_source: str = "auto"
    ) -> bool:
        override_engine = os.getenv("PULSEFLOW_ENGINE_OVERRIDE", "").strip().lower()
        if override_engine in {"classic", "v3"}:
            if getattr(chat, "flow_graph", None):
                err_msg = (
                    f"任务 (chat_id={chat.chat_id}) 配置为 flow_graph 图结构任务，"
                    "旧版经典引擎 (classic/v3) 不支持执行 flow_graph，"
                    "请移除 PULSEFLOW_ENGINE_OVERRIDE 环境变量以使用 PulseFlow 引擎"
                )
                logger.error(err_msg)
                self.log(err_msg, level="ERROR")
                raise RuntimeError(err_msg)
            logger.critical("[EMERGENCY_OVERRIDE] 触发紧急回滚 Classic 引擎运行")
            return await self._run_classic_chat(chat)

        from tg_signer.core.flow_context import ScopedFlowContext
        from tg_signer.core.flow_engine import PulseFlowEngine
        from tg_signer.core.flow_models import ExecutionGraph

        def _reset_v4_legacy_context() -> None:
            scope_key = chat_scope_key(chat.chat_id, chat.message_thread_id)
            if scope_key in self.context.chat_messages:
                self.context.chat_messages[scope_key].clear()
            else:
                self.context.chat_messages[scope_key] = {}
            self.context.step_outputs = {}
            if chat.message_thread_id is None:
                self.context.last_output = ""
                self.context.last_received_text = ""
            else:
                self.context.topic_last_output[scope_key] = ""
                self.context.topic_last_received_text[scope_key] = ""
            self.context.stop_after_current_action = False
            self.context.stop_reason = None
            self.context.last_callback_answer = None

        self.context.pulseflow_side_effect_started = False
        graph = ExecutionGraph.compile(chat)

        if graph is not None:
            max_flow_attempts = max(
                1,
                int(
                    task_retry_count_var.get()
                    or read_positive_int_env("SIGN_TASK_FLOW_RETRY_ATTEMPTS", 1, 1)
                ),
            )
            from tg_signer.core.flow_event_bus import TelegramEventBus

            bus = TelegramEventBus()
            self._event_bus = bus
            engine = PulseFlowEngine(
                event_bus=bus, recover_bot_replies=self._recover_bot_replies
            )
            last_error: Optional[Exception] = None
            flow_succeeded = False

            for flow_attempt in range(1, max_flow_attempts + 1):
                _reset_v4_legacy_context()
                ctx = ScopedFlowContext(account={"name": getattr(self, "_account", "")})
                ctx.system["log"] = self.log
                ctx.system["chat_id"] = chat.chat_id
                if chat.message_thread_id is not None:
                    ctx.system["message_thread_id"] = chat.message_thread_id
                ctx.system["config_revision"] = resolve_current_config_revision(self)
                ctx.system["task_name"] = (
                    _resolve_task_name(getattr(self, "task_config", None))
                    or _resolve_task_name(getattr(self, "raw_task_config", None))
                    or str(getattr(chat, "name", "") or "")
                )
                ctx.system["run_id"] = (
                    getattr(self.context, "run_id", "")
                    or f"run_{int(time.time() * 1000)}"
                )
                flow_executed_path = []

                executor = _CutoverNodeExecutor(
                    self, chat, graph, executed_path=flow_executed_path
                )
                durable_binding = None
                try:
                    from tg_signer.core.flow_durable_binding import (
                        get_durable_binding,
                    )

                    candidate = get_durable_binding()
                    # 级联任务会从当前上下文派生子任务；账号/任务不匹配时
                    # 必须忽略继承来的绑定，避免不同任务复用同一批检查点。
                    if (
                        candidate is not None
                        and candidate.account_name
                        == str(getattr(self, "_account", "") or "")
                        and candidate.task_name
                        == str(getattr(self, "task_name", "") or "")
                    ):
                        durable_binding = candidate
                except Exception:
                    durable_binding = None
                try:
                    if durable_binding is not None:
                        flow_res = await self._run_durable_pulseflow(
                            durable_binding,
                            engine,
                            chat,
                            graph,
                            ctx,
                            executor,
                            bus,
                        )
                    else:
                        flow_res = await engine.run(graph, ctx, executor, event_bus=bus)
                    self.context.business_status = flow_res.get(
                        "business_status", "not_evaluated"
                    )
                    self.context.flow_trace = flow_res.get("trace", [])
                    self.context.flow_metrics = flow_res.get("metrics", {})
                    self.context.operation_receipts = flow_res.get(
                        "operation_receipts", []
                    )
                    if flow_res.get("status") == "success":
                        dur = flow_res.get("duration_ms", 0.0)
                        steps = flow_res.get("steps", 0)
                        self.log(
                            f"PulseFlow (v4) 执行成功：共推进 {steps} 个节点，耗时 {dur:.1f}ms"
                        )
                        if ctx.last_output and not chat.has_ai_group_reply:
                            scope_key = chat_scope_key(
                                chat.chat_id, chat.message_thread_id
                            )
                            if chat.message_thread_id is None:
                                self.context.last_output = ctx.last_output
                                self.context.last_received_text = ctx.last_output
                            else:
                                self.context.topic_last_output[scope_key] = (
                                    ctx.last_output
                                )
                                self.context.topic_last_received_text[scope_key] = (
                                    ctx.last_output
                                )
                        if not isinstance(
                            getattr(self.context, "step_outputs", None), dict
                        ):
                            self.context.step_outputs = {}
                        for idx, (node_id, outcome) in enumerate(
                            ctx.step_outcomes.items(), start=1
                        ):
                            out_text = outcome.output_text or ""
                            out_dict = {"output": out_text}
                            self.context.step_outputs[node_id] = out_dict
                            self.context.step_outputs[idx] = out_dict
                            self.context.step_outputs[str(idx)] = out_dict
                        flow_path = flow_res.get("path")
                        if flow_path:
                            self.context.workflow_path = list(flow_path)
                        elif flow_executed_path:
                            self.context.workflow_path = list(flow_executed_path)
                        self.context.workflow_steps = steps or len(flow_executed_path)
                        self.context.flow_trace = flow_res.get("trace")
                        self.context.flow_metrics = flow_res.get("metrics")
                        flow_succeeded = True
                        await self._drain_event_publish_tasks()
                        if getattr(self, "_event_bus", None) is bus:
                            self._event_bus = None
                        return True
                    flow_path = flow_res.get("path")
                    if flow_path:
                        self.context.workflow_path = list(flow_path)
                    elif flow_executed_path:
                        self.context.workflow_path = list(flow_executed_path)
                    if flow_res.get("steps"):
                        self.context.workflow_steps = flow_res.get("steps")
                    elif flow_executed_path:
                        self.context.workflow_steps = len(flow_executed_path)
                    if ctx.last_output:
                        scope_key = chat_scope_key(chat.chat_id, chat.message_thread_id)
                        if chat.message_thread_id is None:
                            self.context.last_output = ctx.last_output
                        else:
                            self.context.topic_last_output[scope_key] = ctx.last_output
                        err_str = str(flow_res.get("error") or "")
                        if (
                            "等待期间未收到机器人的任何回复消息" in err_str
                            or "未收到机器人的任何回复" in err_str
                        ):
                            received_text = ""
                        elif ctx.last_received_text:
                            # 流程记录了机器人真实回复（含未匹配/按钮回调/稍后重试提示），
                            # 失败时优先回传给通知，避免只展示超时汇总文本。
                            received_text = ctx.last_received_text
                        elif ctx.target_messages:
                            received_text = str(
                                getattr(ctx.target_messages[-1], "text", "") or ""
                            ).strip()
                        else:
                            received_text = ctx.last_output
                        if chat.has_ai_group_reply:
                            received_text = ""
                        if chat.message_thread_id is None:
                            self.context.last_received_text = received_text
                        else:
                            self.context.topic_last_received_text[scope_key] = (
                                received_text
                            )
                    err_detail = (
                        flow_res.get("error")
                        or f"steps={flow_res.get('steps')}, path={flow_res.get('path')}"
                    )
                    failure_code = flow_res.get("failure_code")
                    failure_cat = flow_res.get("failure_category")
                    is_non_retryable = flow_res.get("non_retryable", False)
                    gateway_retried = flow_res.get("gateway_retried", False)
                    failed_step = (
                        ctx.step_outcomes.get(flow_path[-1]) if flow_path else None
                    )
                    step_error = failed_step.error if failed_step is not None else None
                    if gateway_retried and getattr(
                        step_error, "gateway_retried", False
                    ):
                        last_error = step_error
                    elif failure_code == "semantic_review_required":
                        from tg_signer.semantic.models import SemanticReviewRequired

                        last_error = SemanticReviewRequired(err_detail)
                    elif failure_code == "semantic_stop_requested":
                        from tg_signer.semantic.models import SemanticStopRequested

                        last_error = SemanticStopRequested(err_detail)
                    elif (
                        getattr(self.context, "account_unavailable", None) is True
                        or failure_code == "account_unavailable"
                    ):
                        last_error = PluginAccountUnavailableError(
                            err_detail,
                            stop_reason=getattr(self.context, "stop_reason", None)
                            or err_detail,
                        )
                    else:
                        last_error = RuntimeError(
                            f"PulseFlow 执行失败（工作流节点执行失败）: {err_detail}"
                        )
                        if is_non_retryable:
                            last_error.non_retryable = True
                    if gateway_retried:
                        last_error.gateway_retried = True
                    if failure_code == "ai_group_reply_failed" or str(
                        failure_code
                    ).startswith("join_chat_"):
                        last_error.failure_code = failure_code
                    if failure_cat:
                        last_error.failure_category = failure_cat

                    if is_non_retryable or is_retry_blocked(last_error):
                        break
                except Exception as exc:
                    last_error = exc
                    if flow_executed_path:
                        self.context.workflow_path = list(flow_executed_path)
                        self.context.workflow_steps = len(flow_executed_path)
                    if is_retry_blocked(last_error):
                        break

                if flow_attempt < max_flow_attempts:
                    if getattr(self.context, "pulseflow_side_effect_started", False):
                        self.log(
                            "PulseFlow 触发不可重试条件或已产生外部副作用，跳过整流程重试以避免重复执行",
                            level="ERROR",
                        )
                        break
                    self.log(
                        f"PulseFlow 第 {flow_attempt}/{max_flow_attempts} 次执行失败，准备重试: {last_error}",
                        level="WARNING",
                    )

            await self._drain_event_publish_tasks()
            if getattr(self, "_event_bus", None) is bus:
                self._event_bus = None

            if not flow_succeeded:
                if getattr(self.context, "pulseflow_side_effect_started", False):
                    self.log(
                        "PulseFlow 已产生外部副作用，跳过整流程重试以避免重复执行",
                        level="ERROR",
                    )
                if last_error is not None:
                    from tg_signer.core.flow_models import (
                        FlowLoopLimitExceededError,
                    )
                    from tg_signer.core.workflow_engine import (
                        WorkflowLoopExceededError,
                    )

                    if isinstance(last_error, FlowLoopLimitExceededError):
                        raise WorkflowLoopExceededError(str(last_error)) from last_error
                    raise last_error
                raise RuntimeError(
                    "PulseFlow 执行失败（工作流节点执行失败）：没有得到执行结果"
                )
        raise ValueError("无法编译任务执行图")
