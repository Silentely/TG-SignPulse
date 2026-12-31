"""PulseFlow TelegramNodeExecutor 适配器。

将基于 ExecutionGraph 的节点执行请求适配至旧版 UserSigner / runner 机制。
在迁移过渡期内保证对旧版动作逻辑、模板渲染、延迟配置与异常重试策略的 100% 行为兼容。
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import random
import re
from typing import Any, Optional

from tg_signer.compat import ChatType
from tg_signer.config import (
    ACTION_MODEL_MAP,
    AiGroupReplyAction,
    ClickKeyboardByTextAction,
    JoinChatAction,
    PluginAction,
    SendTextAction,
    SignChatV3,
    SupportAction,
)
from tg_signer.core.flow_compat import FlowCompatibilityBridge
from tg_signer.core.flow_context import ScopedFlowContext
from tg_signer.core.flow_models import (
    BaseFlowNode,
    ExecutionGraph,
    FlowSignal,
    NodeStatus,
    StepOutcome,
)
from tg_signer.core.join_chat import JoinChatError, JoinChatResult, JoinChatStatus
from tg_signer.core.plugins import PluginRegistry
from tg_signer.core.template import (
    render_template,
    render_template_recursive,
)
from tg_signer.runtime.errors import is_retry_blocked

_GRAPH_ACTION_TYPES = {
    **{action.name: action for action in SupportAction},
    **{str(action.value): action for action in SupportAction},
    "CLICK_KEYBOARD": SupportAction.CLICK_KEYBOARD_BY_TEXT,
    "CLICK_BUTTON_BY_CALCULATION": SupportAction.CLICK_BUTTON_BY_CALCULATION_PROBLEM,
    "REPLY_BY_CALCULATION": SupportAction.REPLY_BY_CALCULATION_PROBLEM,
    "PLUGIN": SupportAction.CUSTOM_PLUGIN,
}


def copy_action_with(action: Any, **updates: Any) -> Any:
    """浅拷贝动作对象并应用字段更新，兼容 Pydantic v2/v1 与普通对象。"""
    if hasattr(action, "model_copy"):
        try:
            return action.model_copy(update=updates)
        except Exception:
            pass
    if hasattr(action, "copy"):
        try:
            return action.copy(update=updates)
        except Exception:
            pass
    try:
        cloned = copy.copy(action)
        for k, v in updates.items():
            setattr(cloned, k, v)
        return cloned
    except Exception:
        return action


_copy_action_with = copy_action_with


class TelegramNodeExecutor:
    """包装旧版 UserSigner 执行能力，为 PulseFlowEngine 提供标准化的节点执行接口。"""

    def __init__(
        self,
        runner: Any,
        chat: SignChatV3,
        graph: Optional[ExecutionGraph] = None,
        compat_bridge: Optional[FlowCompatibilityBridge] = None,
        *,
        allow_retries: bool = True,
    ):
        self.runner = runner
        self.chat = chat
        self.compat = compat_bridge or FlowCompatibilityBridge(runner, chat, graph)
        self._allow_retries = allow_retries
        self._executed_action_count: int = 0
        self._runner_state_lock = asyncio.Lock()

    def _log(self, msg: str, level: str = "INFO") -> None:
        log_fn = getattr(self.runner, "log", None)
        if callable(log_fn):
            try:
                log_fn(msg, level=level)
                return
            except TypeError:
                try:
                    log_fn(msg)
                    return
                except Exception:
                    pass
        import logging

        logging.getLogger("tg_signer.flow_adapter").log(
            getattr(logging, level.upper(), logging.INFO), msg
        )

    @staticmethod
    def _extract_flood_wait_seconds(exc: BaseException) -> Optional[int]:
        value = getattr(exc, "value", None)
        if isinstance(value, int) and value > 0:
            return value
        for attr in ("seconds", "x"):
            val = getattr(exc, attr, None)
            if isinstance(val, int) and val > 0:
                return val
        msg = str(exc)
        match = re.search(r"(?:wait of|FLOOD_WAIT_)(\d+)", msg, re.IGNORECASE)
        if match:
            try:
                return int(match.group(1))
            except ValueError:
                return None
        return None

    def materialize_action(self, node: BaseFlowNode) -> Any:
        cached = node.metadata.get("raw_action")
        if cached is not None:
            return cached

        raw_act = getattr(node, "action", None)
        if raw_act is None:
            raw_act = node.metadata.get("raw_action")

        raw_type = getattr(node, "action_type", "")
        params = dict(getattr(node, "params", {}) or {})
        if isinstance(raw_act, dict):
            params.update(raw_act)

        if isinstance(raw_type, SupportAction):
            support_act = raw_type
        else:
            name = str(raw_type).strip().upper()
            support_act = _GRAPH_ACTION_TYPES.get(name)
            # Older handwritten IR used "2" for clicking with a text parameter.
            if name == "2" and "text" in params and "dice" not in params:
                support_act = SupportAction.CLICK_KEYBOARD_BY_TEXT

        if (
            hasattr(node, "terminal_policy")
            and getattr(node.terminal_policy, "value", "") == "stop_flow"
        ):
            params.setdefault("stop_flow_on_terminal", True)
        if hasattr(node, "skip_if") and node.skip_if:
            params.setdefault("skip_if", node.skip_if)

        if support_act and support_act in ACTION_MODEL_MAP:
            target_cls = ACTION_MODEL_MAP[support_act]
            try:
                params_copy = dict(params)
                params_copy.setdefault("action", support_act)
                inst = target_cls(**params_copy)
                node.metadata["raw_action"] = inst
                return inst
            except Exception:
                if support_act == SupportAction.JOIN_CHAT:
                    raise JoinChatError(
                        JoinChatResult(JoinChatStatus.FAILED, "加群目标配置无效")
                    ) from None

        return raw_act or params

    @staticmethod
    def _runner_supports_timeout(fn: Any) -> bool:
        """检测 runner.wait_for（包括 mock 对象的 side_effect）是否支持 timeout 参数"""
        target = getattr(fn, "side_effect", None) or fn
        try:
            sig = inspect.signature(target)
            params = sig.parameters
            return "timeout" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except Exception:
            return True

    async def _runner_wait_for(
        self,
        chat: Any,
        action: Any,
        step_timeout: Optional[float] = None,
        next_action: Any = None,
    ) -> Any:
        wait_for_fn = getattr(self.runner, "wait_for", None)
        if step_timeout is not None and self._runner_supports_timeout(wait_for_fn):
            return await self.runner.wait_for(
                chat,
                action,
                timeout=step_timeout,
                next_action=next_action,
            )
        try:
            return await self.runner.wait_for(chat, action, next_action=next_action)
        except TypeError:
            return await self.runner.wait_for(chat, action)

    async def __call__(
        self, node: BaseFlowNode, context: ScopedFlowContext
    ) -> StepOutcome:
        """线程/协程安全执行，确保状态锁在异常或取消时 100% 释放。"""
        async with self._runner_state_lock:
            from tg_signer.core.operation_receipts import (
                OperationAttemptState,
                UnknownOperationResult,
                current_operation,
            )

            attempt = 1 + sum(r.node_id == node.id for r in context.operation_receipts)
            receipt = context.begin_operation(
                f"{node.id}:{attempt}", node.id, attempt, "telegram"
            )
            runner_ctx = self.compat.runner_context
            previous_side_effect = (
                getattr(runner_ctx, "pulseflow_side_effect_started", False) is True
            )
            if runner_ctx is not None:
                runner_ctx.pulseflow_side_effect_started = False
            token = current_operation.set(receipt)
            try:
                result = await self._call_unlocked(node, context)
                if join_status := result.details.get("join_status"):
                    receipt.evidence["join_status"] = join_status
                if receipt.state == OperationAttemptState.ATTEMPTED:
                    context.mark_operation_confirmed(
                        receipt.operation_id, {"node_id": node.id, **receipt.evidence}
                    )
                return result
            except asyncio.CancelledError:
                # Cancellation is control flow, not a business failure. Keep an
                # in-flight external operation unknown, then preserve the
                # cancellation signal so the runner can unwind and clean up.
                legacy_mark = (
                    getattr(runner_ctx, "pulseflow_side_effect_started", False) is True
                )
                if legacy_mark or receipt.state != OperationAttemptState.NOT_STARTED:
                    receipt.state = OperationAttemptState.UNKNOWN
                raise
            except Exception as exc:
                legacy_mark = (
                    getattr(runner_ctx, "pulseflow_side_effect_started", False) is True
                )
                if legacy_mark or receipt.state != OperationAttemptState.NOT_STARTED:
                    receipt.state = OperationAttemptState.UNKNOWN
                    raise UnknownOperationResult(
                        f"External operation result is unknown; automatic replay stopped: {exc}"
                    ) from exc
                raise
            finally:
                if runner_ctx is not None:
                    runner_ctx.pulseflow_side_effect_started = (
                        previous_side_effect
                        or getattr(runner_ctx, "pulseflow_side_effect_started", False)
                        is True
                        or receipt.state != OperationAttemptState.NOT_STARTED
                    )
                current_operation.reset(token)

    async def _call_unlocked(
        self, node: BaseFlowNode, context: ScopedFlowContext
    ) -> StepOutcome:
        raw_act = self.materialize_action(node)

        classifier_action = (
            isinstance(raw_act, PluginAction)
            and getattr(
                PluginRegistry.get(raw_act.plugin_name), "output_contract", None
            )
            == "reply_classification"
        )
        if classifier_action:
            # Skip, failure and retries must never reuse a previous reply label.
            context.vars.pop("reply_classification", None)

        # 1. 检查 skip_if_matched 条件跳过
        skip_pat = getattr(raw_act, "skip_if_matched", None)
        if isinstance(raw_act, dict) and skip_pat is None:
            skip_pat = raw_act.get("skip_if_matched")
        if skip_pat:
            skip_pat_str = str(skip_pat).strip()
            match_src = self.compat.skip_match_source(context)
            matched = False
            if skip_pat_str and match_src:
                if skip_pat_str in match_src:
                    matched = True
                else:
                    try:
                        if re.search(skip_pat_str, match_src, re.IGNORECASE):
                            matched = True
                    except re.error:
                        pass
            if matched:
                self._log(
                    f"步骤 {node.id} 满足跳过条件（skip_if_matched='{skip_pat_str}'），跳过此步骤"
                )
                return StepOutcome(
                    node_id=node.id,
                    status=NodeStatus.SKIPPED,
                    output_text=f"Skipped by skip_if_matched: {skip_pat_str}",
                    # 跳过诊断文本属于内部控制信息，不应覆盖后续动作可见的 Telegram 输出。
                    updates_last_output=False,
                )

        # 2. 构建模板上下文并渲染动态变量
        me_user = getattr(self.runner, "me", None)
        tmpl_ctx = self.compat.build_template_context(
            context,
            me_user=me_user,
            account_name=getattr(self.runner, "_account", ""),
        )

        exec_action = raw_act
        if isinstance(raw_act, SendTextAction):
            rendered_text = render_template(raw_act.text, tmpl_ctx)
            if rendered_text != raw_act.text:
                exec_action = _copy_action_with(raw_act, text=rendered_text)
        elif (
            isinstance(raw_act, ClickKeyboardByTextAction)
            and raw_act.match_mode != "exact"
        ):
            rendered_text = render_template(raw_act.text, tmpl_ctx)
            if rendered_text != raw_act.text:
                exec_action = _copy_action_with(raw_act, text=rendered_text)
        elif isinstance(raw_act, JoinChatAction) and isinstance(raw_act.chat, str):
            exec_action = _copy_action_with(
                raw_act,
                chat=render_template(
                    raw_act.chat, tmpl_ctx, expand_inserted_macros=False
                ),
            )
        elif isinstance(raw_act, PluginAction):
            rendered_params = render_template_recursive(raw_act.params, tmpl_ctx)
            exec_action = _copy_action_with(raw_act, params=rendered_params)
        elif hasattr(raw_act, "ai_prompt") and getattr(raw_act, "ai_prompt", None):
            rendered_prompt = render_template(raw_act.ai_prompt, tmpl_ctx)
            if rendered_prompt != raw_act.ai_prompt:
                exec_action = _copy_action_with(raw_act, ai_prompt=rendered_prompt)
        elif isinstance(raw_act, dict):
            exec_action = render_template_recursive(raw_act, tmpl_ctx)

        # 3. 处理执行延迟 delay（支持固定秒数、随机区间 "1-3" 及 chat.action_interval 兜底）
        action_delay = 0.0
        fallback_delay = 0.0
        if getattr(self.chat, "action_interval", None) is not None:
            try:
                if self._executed_action_count > 0:
                    fallback_delay = float(self.chat.action_interval or 0.0)
            except (ValueError, TypeError):
                fallback_delay = 0.0

        if hasattr(self.runner, "_resolve_action_delay"):
            try:
                res_delay = self.runner._resolve_action_delay(
                    exec_action, fallback_delay
                )
                if isinstance(res_delay, (int, float)):
                    action_delay = float(res_delay)
            except TypeError:
                try:
                    res_delay = self.runner._resolve_action_delay(exec_action)
                    if isinstance(res_delay, (int, float)):
                        action_delay = float(res_delay)
                except Exception:
                    action_delay = 0.0
            except Exception:
                action_delay = 0.0
        elif getattr(exec_action, "delay", None) is not None:
            raw_d = str(exec_action.delay).strip()
            if "-" in raw_d:
                try:
                    p1, p2 = raw_d.split("-", 1)
                    action_delay = random.uniform(float(p1), float(p2))
                except Exception:
                    action_delay = 0.0
            else:
                try:
                    action_delay = float(raw_d or 0.0)
                except (ValueError, TypeError):
                    action_delay = 0.0
        elif fallback_delay > 0:
            action_delay = fallback_delay

        if action_delay > 0:
            self._log(f"步骤 {node.id} 将在 {action_delay:g} 秒后执行")
            await asyncio.sleep(action_delay)
        self._executed_action_count += 1

        # 4. 严格重置并隔离旧 context 污染
        self.compat.reset_before_action()

        cont_on_error = getattr(exec_action, "continue_on_error", False)
        if isinstance(exec_action, dict) and not cont_on_error:
            cont_on_error = exec_action.get("continue_on_error", False)

        # 5. 调用 runner.wait_for 执行动作
        action_desc = (
            getattr(exec_action, "description", None)
            or getattr(node, "name", "")
            or f"Action-{node.id}"
        )
        self._log(f"步骤 [{node.id}] 开始执行：{action_desc}")

        # 同步 runner 当前动作上下文，保证消息标记去重与进度展示不脱钩
        total_nodes = (
            len(self.compat.graph.nodes)
            if (
                self.compat
                and self.compat.graph
                and getattr(self.compat.graph, "nodes", None)
            )
            else 1
        )
        step_idx = 1
        if node.id.startswith("step_") and node.id[5:].isdigit():
            step_idx = int(node.id[5:]) + 1
        elif node.id.isdigit():
            step_idx = int(node.id)
        elif (
            self.compat
            and self.compat.graph
            and getattr(self.compat.graph, "nodes", None)
        ):
            node_keys = list(self.compat.graph.nodes.keys())
            if node.id in node_keys:
                step_idx = node_keys.index(node.id) + 1

        self.compat.set_current_action_context(step_idx, total_nodes, exec_action)

        runner_context = getattr(self.runner, "context", None)

        async def run_action():
            if classifier_action and runner_context is not None:
                runner_context.last_plugin_result = None
            return await self._runner_wait_for(
                self.chat,
                exec_action,
                step_timeout=step_timeout,
                next_action=next_action,
            )

        def successful_outcome(text: str, matched: bool) -> StepOutcome:
            extracted_vars = {}
            if classifier_action:
                from tg_signer.core.plugin_runtime import (
                    REPLY_CLASSIFICATIONS,
                    PluginResult,
                )

                result = getattr(runner_context, "last_plugin_result", None)
                if not isinstance(result, PluginResult) or not result.handled:
                    raise ValueError(
                        "PLUGIN_RESULT_INVALID: missing reply classification"
                    )
                classification = (
                    result.outputs.get("reply_classification")
                    if isinstance(result.outputs, dict)
                    else None
                )
                if (
                    type(classification) is not str
                    or classification not in REPLY_CLASSIFICATIONS
                ):
                    raise ValueError("PLUGIN_RESULT_INVALID: reply classification")
                extracted_vars["reply_classification"] = classification
            return StepOutcome(
                node_id=node.id,
                status=NodeStatus.SUCCESS,
                matched_terminal=matched,
                output_text=text,
                extracted_vars=extracted_vars,
                updates_last_output=not classifier_action,
                callback_answer=self.compat.get_last_callback_answer(),
            )

        step_timeout = getattr(node, "timeout_seconds", None)
        next_action = self.compat.resolve_next_action(node)
        try:
            import time as _t

            if runner_context is not None:
                runner_context._action_already_satisfied = False
            context.system.pop("last_private_text_send", None)
            context.system["last_action_started_at"] = _t.time()
            res = await run_action()
            if isinstance(res, JoinChatResult):
                joined = res.status == JoinChatStatus.JOINED
                self._log(res.text, level="INFO" if joined else "WARNING")
                return StepOutcome(
                    node_id=node.id,
                    status=NodeStatus.SUCCESS if joined else NodeStatus.FAILED,
                    signal=FlowSignal.PROCEED if joined else FlowSignal.HALT_FAIL,
                    error=None if joined else JoinChatError(res),
                    output_text=res.text,
                    updates_last_output=joined,
                    details={"join_status": res.status.value},
                )
            already_satisfied = (
                runner_context is not None
                and getattr(runner_context, "_action_already_satisfied", False) is True
            )
            if already_satisfied:
                runner_context._action_already_satisfied = False
            elif res is not False:
                # 群聊回复的跳过也是 True，只有发送回调会标记实际副作用。
                if (
                    not isinstance(exec_action, AiGroupReplyAction)
                    and not classifier_action
                ):
                    self.compat.mark_side_effect_started()
                msg_id = getattr(res, "id", None)
                if msg_id:
                    context.system["last_sent_message_id"] = msg_id
                    context.system["last_message_id"] = msg_id
                    sent_chat = getattr(res, "chat", None)
                    if isinstance(exec_action, SendTextAction) and getattr(
                        sent_chat, "type", None
                    ) in {ChatType.BOT, ChatType.PRIVATE}:
                        # 简短发送回执中的机器人会话也可能标记为 PRIVATE。
                        context.system["last_private_text_send"] = [
                            node.id,
                            sent_chat.id,
                            msg_id,
                        ]
                handled_id = getattr(runner_context, "last_handled_message_id", None)
                if handled_id:
                    context.system["last_handled_message_id"] = handled_id
                    curr_last = context.system.get("last_message_id")
                    try:
                        if curr_last is None or int(handled_id) > int(curr_last):
                            context.system["last_message_id"] = handled_id
                    except (ValueError, TypeError):
                        context.system["last_message_id"] = handled_id
                import time as _t

                context.system["last_action_finished_at"] = _t.time()
                if isinstance(exec_action, SendTextAction):
                    self._log("签到命令已发送")
            matched_term = self.compat.consume_stop_signal()
            if matched_term:
                self._log("检测到任务已完成，停止执行后续动作")
            output_text = self.compat.output_text(res=res, action=exec_action)

            if already_satisfied:
                self._log(
                    f"步骤 [{node.id}] 已满足前置状态，跳过当前动作", level="INFO"
                )
                return StepOutcome(
                    node_id=node.id,
                    status=NodeStatus.SKIPPED,
                    matched_terminal=matched_term,
                    output_text=output_text or "Action precondition already satisfied",
                    updates_last_output=False,
                )

            if res is False:
                self._log(f"步骤 [{node.id}] 执行未达预期/失败", level="WARNING")
                if cont_on_error:
                    self._log(
                        f"步骤 {node.id} 执行返回失败，已配置容错继续（continue_on_error）",
                        level="WARNING",
                    )
                    return StepOutcome(
                        node_id=node.id,
                        status=NodeStatus.SKIPPED,
                        matched_terminal=matched_term,
                        output_text=output_text or "Failed but continue_on_error",
                    )
                return StepOutcome(
                    node_id=node.id,
                    status=NodeStatus.FAILED,
                    matched_terminal=matched_term,
                    output_text=output_text
                    or f"Action {node.id} execution returned False",
                )

            self._log(f"步骤 [{node.id}] 执行完成（成功）", level="INFO")
            return successful_outcome(output_text, matched_term)
        except Exception as exc:
            if not self._allow_retries or isinstance(exec_action, JoinChatAction):
                raise
            from tg_signer.core.operation_receipts import (
                OperationAttemptState,
                current_operation,
            )

            current_rcpt = current_operation.get()
            runner_ctx = self.compat.runner_context
            has_side_effect = (
                getattr(runner_ctx, "pulseflow_side_effect_started", False) is True
                or getattr(self.runner, "pulseflow_side_effect_started", False) is True
                or (
                    current_rcpt is not None
                    and current_rcpt.state != OperationAttemptState.NOT_STARTED
                )
            )

            retry_blocked = is_retry_blocked(exc)
            flood_sec = None if retry_blocked else self._extract_flood_wait_seconds(exc)
            if flood_sec is not None and flood_sec <= 60:
                if has_side_effect:
                    self._log(
                        f"步骤 {node.id} 触发 Telegram FloodWait ({flood_sec}s)，但检测到已产生外部发送副作用或操作已进入执行状态 (receipt={getattr(current_rcpt, 'state', None)})，为避免重复发送拒绝重试: {exc}",
                        level="WARNING",
                    )
                else:
                    self._log(
                        f"步骤 {node.id} 触发 Telegram FloodWait ({flood_sec}s)，自适应休眠后重试...",
                        level="WARNING",
                    )
                    await asyncio.sleep(flood_sec + 1)
                    try:
                        res = await run_action()
                        if res is not False and not classifier_action:
                            self.compat.mark_side_effect_started()
                        matched_term = self.compat.consume_stop_signal()
                        output_text = self.compat.output_text(
                            res=res, action=exec_action
                        )
                        if res is not False:
                            self._log(f"步骤 {node.id} FloodWait 休眠后重试执行成功")
                            return successful_outcome(output_text, matched_term)
                    except Exception as retry_exc:
                        exc = retry_exc
            elif not retry_blocked:
                is_transient_fn = getattr(self.runner, "_is_transient_step_error", None)
                if callable(is_transient_fn) and is_transient_fn(exc) is True:
                    if has_side_effect:
                        self._log(
                            f"步骤 [{node.id}] 发生瞬时错误，但检测到已产生外部发送副作用或操作已进入执行状态 (receipt={getattr(current_rcpt, 'state', None)})，为避免重复发送拒绝重新重发动作: {exc}",
                            level="WARNING",
                        )
                    else:
                        from tg_signer.log_utils import safe_text_preview

                        step_label = (
                            self.runner._current_action_step_label()
                            if hasattr(self.runner, "_current_action_step_label")
                            else f"步骤 [{node.id}]"
                        )
                        self._log(
                            f"{step_label}瞬时错误，1/2 次重试: "
                            f"{type(exc).__name__}: {safe_text_preview(exc, 120)}",
                            level="WARNING",
                        )
                        await asyncio.sleep(1.0)
                        try:
                            res = await run_action()
                            if res is not False and not classifier_action:
                                self.compat.mark_side_effect_started()
                            matched_term = self.compat.consume_stop_signal()
                            output_text = self.compat.output_text(
                                res=res, action=exec_action
                            )
                            if res is not False:
                                self._log(
                                    f"步骤 [{node.id}] 执行完成（成功）", level="INFO"
                                )
                                return successful_outcome(output_text, matched_term)
                        except Exception as retry_exc:
                            exc = retry_exc

            self._log(f"步骤 {node.id} 执行抛出异常: {exc}", level="ERROR")
            if cont_on_error:
                self._log(
                    f"步骤 {node.id} 出现错误，已配置容错继续（continue_on_error）: {exc}",
                    level="WARNING",
                )
                return StepOutcome(
                    node_id=node.id,
                    status=NodeStatus.SKIPPED,
                    error=exc,
                    output_text=str(exc),
                    updates_last_output=False,
                )
            # 未配置 continue_on_error 的异常向上抛出，使 PulseFlowEngine 的 RetryPolicy 重试机制生效
            raise exc
        finally:
            self.compat.clear_current_action_context()
