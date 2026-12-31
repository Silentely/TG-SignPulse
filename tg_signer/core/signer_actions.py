"""UserSigner 动作执行器 Mixin（从 runtime.py 拆分）。

动作类型对应的点击/发送/AI 调用执行逻辑；判定工具见 signer_matchers.py。
方法经 self 解析，跨 Mixin 方法（_log_received_target_message 等）运行时可用。
"""

from __future__ import annotations

import asyncio
import json
import random
import time
from datetime import datetime, timedelta
from typing import Any, Optional, Union

from croniter import croniter

from tg_signer.ai_call import ai_attempt_summary, ai_failure_code, capture_ai_attempts
from tg_signer.compat import (
    InlineKeyboardMarkup,
    Message,
    ParseMode,
    ReplyKeyboardMarkup,
    clean_text_for_match,
    collect_clickable_buttons,
    errors,
    matching_text_buttons,
    parse_click_targets,
)
from tg_signer.config import (
    ActionT,
    AiGroupReplyAction,
    ChooseOptionByImageAction,
    ClickButtonByCalculationProblemAction,
    ClickKeyboardByTextAction,
    JoinChatAction,
    KeywordNotifyAction,
    PluginAction,
    ReplyByCalculationProblemAction,
    ReplyByImageRecognitionAction,
    ReplyByPoetryAction,
    SendDiceAction,
    SendTextAction,
    SignChatV3,
)
from tg_signer.context_vars import interactive_debug
from tg_signer.core.client import (
    Client,
    _is_callback_confirmation_unavailable,
    _is_callback_data_invalid,
    get_now,
)
from tg_signer.core.context import chat_scope_key
from tg_signer.core.gateway.rate_limit import FloodWaitActiveError
from tg_signer.core.humanize import simulate_typing_action
from tg_signer.core.plugin_host import PluginProcessHost
from tg_signer.core.plugins import (
    PluginAccountUnavailableError,
    PluginContext,
    PluginExecutionIdentity,
    PluginRegistry,
    PluginTimeoutError,
    resolve_plugin_params,
)
from tg_signer.core.signer_config import FLOOD_WAIT_RETRY_MAX_SECONDS
from tg_signer.core.telegram_actions import click_inline_button_unified
from tg_signer.core.timeout_defaults import DEFAULT_ACTION_TIMEOUT_SECONDS
from tg_signer.log_utils import (
    safe_ai_request_meta,
    safe_ai_result_meta,
    safe_text_preview,
)
from tg_signer.runtime.errors import is_retry_blocked
from tg_signer.semantic.action_policy import (
    resolve_action_semantic_policy,
    semantic_decision_summary,
    semantic_runtime_unavailable_reason,
)
from tg_signer.utils import (
    print_to_user,
    read_positive_float_env,
    read_positive_int_env,
)

_OrigPluginProcessHost = PluginProcessHost


def _get_message_text(message: Any) -> str:
    """提取消息的题干文本，优先 text，回退 caption，缺失返回空字符串"""
    if not message:
        return ""
    text = getattr(message, "text", None) or getattr(message, "caption", None) or ""
    return str(text).strip()


def _normalize_button_text(text: Any) -> str:
    """归一化按钮与选项文本，消除空白字符并小写化，实现高容错匹配"""
    if not text:
        return ""
    return "".join(str(text).split()).lower()


class SequenceClickPartialError(RuntimeError):
    """顺序点击部分执行后失败，标记为不可重试以防破坏已完成的前置步骤。"""

    non_retryable = True


class AiGroupReplyActionError(RuntimeError):
    """记录群聊回复失败，并结束当前自动执行尝试。"""

    non_retryable = True
    failure_code = "ai_group_reply_failed"


class SignerActionsMixin:
    _get_message_text = staticmethod(_get_message_text)
    _normalize_button_text = staticmethod(_normalize_button_text)

    @staticmethod
    def _next_click_action_is_available(message: Message, next_action: Any) -> bool:
        """Return whether the next click action is already available on this menu."""
        if not isinstance(next_action, ClickKeyboardByTextAction):
            return False
        exact = next_action.match_mode == "exact"
        matches = matching_text_buttons(
            message,
            next_action.text,
            exact=exact,
            button_index=next_action.button_index,
        )
        return len(matches) == 1 if exact else bool(matches)

    @staticmethod
    def _can_skip_to_next_click(action: Any, next_action: Any) -> bool:
        return bool(
            getattr(action, "continue_on_error", False)
            and isinstance(next_action, ClickKeyboardByTextAction)
        )

    async def _next_click_action_is_semantically_available(
        self, message: Message, next_action: Any
    ) -> bool:
        """Check the next menu through JEV without clicking or marking side effects."""
        if self._next_click_action_is_available(message, next_action):
            return True
        if not isinstance(next_action, ClickKeyboardByTextAction):
            return False
        return await self._resolve_semantic_button(message, next_action) is not None

    async def _resolve_semantic_button(self, message: Message, action: Any) -> Any:
        if getattr(action, "match_mode", None) == "exact":
            return None
        policy = resolve_action_semantic_policy(
            getattr(action, "semantic_button", None)
        )
        if policy.get("mode") != "assist":
            return None
        from tg_signer.core.signer_runner import (
            _resolve_task_name,
            resolve_current_config_revision,
        )
        from tg_signer.semantic.buttons import (
            build_button_replay_evidence,
            build_button_snapshot,
            resolve_button,
        )
        from tg_signer.semantic.models import DecisionRequest
        from tg_signer.semantic.policy import accept_decision
        from tg_signer.semantic.runtime_port import get_registered_semantic_runtime

        try:
            snapshot = build_button_snapshot(message)
            if not snapshot.candidates:
                return None
            runtime = get_registered_semantic_runtime()
            service = runtime.service if runtime else None
            if service is None:
                if getattr(self, "_jev_unavailable_logged", False) is not True:
                    self.log(
                        "[JEV 按钮] 未调用："
                        f"{semantic_runtime_unavailable_reason(runtime)}；继续文字匹配"
                    )
                    self._jev_unavailable_logged = True
                return None
            goal = policy.get("goal") or action.text
            input_text = _get_message_text(message)
            cfg_revision = resolve_current_config_revision(self)
            task_name = _resolve_task_name(
                getattr(self, "task_config", None)
            ) or _resolve_task_name(getattr(self, "raw_task_config", None))
            cache_key = (
                id(service),
                snapshot.revision,
                action.text,
                json.dumps(policy, sort_keys=True, default=str),
                cfg_revision,
            )
            cache = getattr(self, "_jev_button_cache", None)
            if not isinstance(cache, dict):
                cache = self._jev_button_cache = {}
            if cache_key in cache:
                selected_ref = cache[cache_key]
                return (
                    resolve_button(snapshot, message, selected_ref)
                    if selected_ref
                    else None
                )
            if len(cache) >= 128:
                cache.clear()
            req = DecisionRequest(
                kind="button",
                scope=f"{getattr(self, '_account', '')}:{task_name}:{snapshot.chat_id}:{snapshot.thread_id or 0}:{snapshot.message_id}",
                state={
                    "goal": goal,
                    "target": action.text,
                    "revision": snapshot.revision,
                    "text": input_text,
                },
                choices={
                    **{c.ref: c.text for c in snapshot.candidates},
                    "none": "没有符合的按钮",
                },
                instructions=f"请选出最符合业务目标的按钮: {goal}",
                request_key=f"btn:{snapshot.chat_id}:{snapshot.message_id}:{snapshot.revision}:{action.text}:{goal}",
                config_revision=cfg_revision,
            )
            run_id = getattr(getattr(self, "context", None), "run_id", "")
            self.log(
                f"[JEV 按钮] 开始语义判断：目标={safe_text_preview(goal, 120)} | "
                f"匹配词={safe_text_preview(action.text, 80)} | "
                f"消息={safe_text_preview(input_text, 240)} | "
                f"候选={safe_text_preview(json.dumps(req.choices, ensure_ascii=False), 500)}"
            )
            decision = await service.evaluate(
                req, deadline=time.monotonic() + 10.0, run_id=run_id
            )
            accepted = accept_decision(
                decision,
                min_probability=float(policy.get("min_probability", 0.98)),
                min_margin=float(policy.get("min_margin", 0.30)),
                abstain=frozenset({"none", "unknown"}),
            )
            button = (
                resolve_button(snapshot, message, decision.selected)
                if accepted
                else None
            )
            if not interactive_debug.get():
                runtime.record_observation(
                    req,
                    decision,
                    rule_result="unmatched",
                    run_id=run_id,
                    button_replay=(
                        build_button_replay_evidence(message, snapshot)
                        if not accepted or button is not None
                        else None
                    ),
                    accepted_button=button is not None,
                )
            self.log(f"[JEV 按钮] 判断返回：{semantic_decision_summary(decision)}")
            if not accepted:
                if decision.status == "ok":
                    cache[cache_key] = None
                self.log(
                    "[JEV 按钮] 未采纳：结果不确定或未达到阈值，继续等待", level="INFO"
                )
                return None
            if button is not None:
                cache[cache_key] = decision.selected
                self.log(
                    f"[JEV 按钮] 采纳语义匹配：[{safe_text_preview(button.text, 80)}] (目标: {safe_text_preview(goal, 120)})"
                )
            else:
                self.log("[JEV 按钮] 未采纳：菜单已变化或候选无效，继续等待")
            return button
        except Exception as exc:
            if interactive_debug.get():
                from tg_signer.core.operation_receipts import (
                    OperationAttemptState,
                    current_operation,
                )

                receipt = current_operation.get()
                if (
                    receipt is not None
                    and receipt.state == OperationAttemptState.ATTEMPTED
                ):
                    raise
            self.log(
                f"[JEV 按钮] 调用异常，继续原流程：{safe_text_preview(exc, 160)}",
                level="WARNING",
            )
            return None

    def _mark_action_already_satisfied(self) -> None:
        context = getattr(self, "context", None)
        if context is not None:
            context._action_already_satisfied = True

    def _plugin_execution_identity(self, chat, message=None):
        context = getattr(self, "context", None)
        event_id = str(getattr(message, "id", "")) if message is not None else None
        event_revision = getattr(message, "message_revision", None)
        if message is not None and not event_revision:
            from hashlib import sha256

            from tg_signer.core.plugin_ipc import serialize_message_for_worker

            snapshot = serialize_message_for_worker(message)
            event_revision = sha256(
                json.dumps(
                    snapshot, sort_keys=True, ensure_ascii=False, default=str
                ).encode()
            ).hexdigest()
        storage_account_id = str(
            getattr(self, "_storage_account_id", None)
            or getattr(self, "_account", "")
            or ""
        )
        return PluginExecutionIdentity(
            account_id=storage_account_id,
            task_id=str(getattr(self, "task_name", "") or ""),
            run_id=str(getattr(context, "run_id", "") or ""),
            step_id=str(
                getattr(context, "plugin_step_id", None)
                or getattr(context, "current_step_id", None)
                or getattr(context, "current_action_index", "")
                or ""
            ),
            chat_id=chat.chat_id,
            thread_id=chat.message_thread_id,
            event_id=event_id,
            event_revision=event_revision,
        )

    async def _click_inline_button(self, message: Message, btn) -> bool:
        callback_data = getattr(btn, "callback_data", None)
        chat = getattr(message, "chat", None)
        msg_id = getattr(message, "id", None)
        if callback_data is not None and chat is not None and msg_id is not None:
            ans = await self.request_callback_answer(
                self.app,
                chat.id,
                msg_id,
                callback_data,
            )
            if ans is not None:
                if getattr(self, "context", None) is not None:
                    self.context.pulseflow_side_effect_started = True
                return True
            strict_confirm = (
                read_positive_int_env("TG_SIGNER_STRICT_CALLBACK_CONFIRMATION", 0, 0)
                == 1
            )
            if not strict_confirm and getattr(
                getattr(self, "context", None), "last_callback_unconfirmed", False
            ):
                if getattr(self, "context", None) is not None:
                    self.context.pulseflow_side_effect_started = True
                self.log(
                    "按钮点击已发送至 Telegram，未收到 API 显式回调（Bot 通常以发送新消息或编辑方式响应），继续推进流程",
                    level="INFO",
                )
                return True
            return False

        if await self._execute_callback_write(
            getattr(self, "app", None),
            lambda: click_inline_button_unified(
                message, btn, log_func=self.log, raise_on_error=True
            ),
        ):
            if getattr(self, "context", None) is not None:
                self.context.pulseflow_side_effect_started = True
            return True

        if callback_data is None:
            self.log(
                "按钮没有可用 callback_data，且 Message.click 未确认点击结果，将等待后续消息判断",
                level="WARNING",
            )
        else:
            self.log(
                "按钮回调未被 Telegram API 确认，将等待后续消息判断是否已推进",
                level="WARNING",
            )
        return False

    async def _click_keyboard_by_text_result(
        self,
        action: ClickKeyboardByTextAction,
        message: Message,
        *,
        message_thread_id: Optional[int] = None,
        before_click=None,
        log_not_found: bool = True,
    ) -> tuple[bool, bool]:
        exact = action.match_mode == "exact"
        target_text = (
            action.text.strip() if exact else clean_text_for_match(action.text)
        )
        if not target_text:
            self.log("点击按钮动作的目标文本为空（清理后无匹配内容）", level="WARNING")
            return False, False

        matches = matching_text_buttons(
            message, action.text, exact=exact, button_index=action.button_index
        )
        if exact and len(matches) > 1:
            self.log(f"当前键盘有多个同名按钮 [{action.text}]", level="WARNING")
            return False, False
        if matches:
            kind, button, label = matches[0]
            if kind == "inline":
                self.context.last_callback_answer = None
                self.log(f"成功匹配到并点击按钮: [{label}] (匹配词: {action.text})")
                if before_click:
                    await before_click()
                return await self._click_inline_button(message, button), True

            self.log(f"成功匹配并发送回复键盘文本: [{label}] (匹配词: {action.text})")
            kwargs = {}
            if message_thread_id is not None:
                kwargs["message_thread_id"] = message_thread_id
            if before_click:
                await before_click()
            async with simulate_typing_action(
                getattr(self, "app", None), message.chat.id, label
            ):
                await self.send_message(message.chat.id, label, **kwargs)
            return True, True

        reply_markup = message.reply_markup
        if isinstance(reply_markup, InlineKeyboardMarkup) and not exact:
            # Match semantics without clicking, then execute only after validation.
            target_btn = await self._resolve_semantic_button(message, action)
            if target_btn is not None:
                if before_click:
                    await before_click()
                return await self._click_inline_button(message, target_btn), True
        if log_not_found and isinstance(
            reply_markup, (InlineKeyboardMarkup, ReplyKeyboardMarkup)
        ):
            kind = (
                "inline" if isinstance(reply_markup, InlineKeyboardMarkup) else "reply"
            )
            self.log(
                f"Target button '{action.text}' not found in {kind} keyboard.",
                level="WARNING",
            )
        return False, False

    async def _click_keyboard_by_text(
        self,
        action: ClickKeyboardByTextAction,
        message: Message,
        *,
        message_thread_id: Optional[int] = None,
    ):
        clicked, _matched = await self._click_keyboard_by_text_result(
            action,
            message,
            message_thread_id=message_thread_id,
        )
        return clicked

    async def _execute_ai_action(
        self,
        *,
        method: str,
        ai_call: Any,
        model: str,
        request_meta: dict,
        result_meta: dict | Any,
        action_log: str,
        empty_result_log: str | None = None,
        result_empty_check: Any = None,
        success_log: str | None = None,
    ) -> Any:
        """统一 AI 调用样板：计时 → 请求日志 → 调用 → 响应日志 → 异常标准化。

        `result_meta` 支持两种形态：
        - dict：直接展开为 safe_ai_result_meta 关键字参数（适用于静态元数据）
        - callable(result, elapsed_ms) -> dict：从原始结果动态派生元数据（如 selected_options）
        """
        self.log(action_log)
        self.log(
            f"AI 请求 | {safe_ai_request_meta(method=method, model=model, **request_meta)}"
        )
        _start = time.monotonic()
        attempts: list[str] = []
        try:
            if interactive_debug.get():
                from tg_signer.core.operation_receipts import mark_operation_attempted

                mark_operation_attempted()
            with capture_ai_attempts() as attempts:
                result = await ai_call()
        except asyncio.CancelledError:
            self.log(
                f"AI 调用中断 | method={method} reason=AI_CANCELLED | {ai_attempt_summary(attempts)}",
                level="WARNING",
            )
            raise
        except Exception as exc:
            _elapsed = (time.monotonic() - _start) * 1000
            self.log(
                f"AI 调用失败 | method={method} model={model} elapsed_ms={_elapsed:.0f}"
                f" error={type(exc).__name__} reason={ai_failure_code(exc)}"
                f" | {ai_attempt_summary(attempts)}",
                level="ERROR",
            )
            raise
        _elapsed = (time.monotonic() - _start) * 1000
        _meta = (
            result_meta(result, _elapsed)
            if callable(result_meta)
            else dict(result_meta)
        )
        self.log(
            f"AI 响应 | {safe_ai_result_meta(method=method, model=model, elapsed_ms=_elapsed, **_meta)}"
            f" | {ai_attempt_summary(attempts)}"
        )
        # 空结果检查：result_empty_check 是接收结果的可调用对象（如 lambda r: (r or "").strip()），
        # 返回值为空（falsy）即视为空结果，原实现误写为 not result_empty_check 导致恒不触发
        if (
            empty_result_log
            and result_empty_check is not None
            and not result_empty_check(result)
        ):
            self.log(empty_result_log, level="WARNING")
            return None
        if success_log:
            self.log(success_log(result), level="DEBUG")
        return result

    async def _reply_by_calculation_problem(
        self, action: ReplyByCalculationProblemAction, message
    ):
        question_text = _get_message_text(message)
        if question_text:
            self._log_received_target_message(message)
            self.log("AI 正在分析计算题")
            self.log(f"题目内容：{self._normalize_log_text(question_text, 220)}")
            ai_prompt = action.ai_prompt if (action.ai_prompt or "").strip() else None
            if ai_prompt:
                self.log("当前 AI 动作使用自定义提示词")
            model = self.get_ai_tools().default_model
            answer = await self._execute_ai_action(
                method="calculate_problem",
                ai_call=lambda: self.get_ai_tools().calculate_problem(
                    question_text,
                    system_prompt=ai_prompt,
                ),
                model=model,
                request_meta={
                    "query_chars": len(question_text),
                    "custom_prompt": bool(ai_prompt),
                    "question_preview": question_text,
                },
                result_meta=lambda result, _elapsed_ms: {
                    "response_chars": len(result or ""),
                    "selected_options": [],
                },
                action_log="AI 正在分析计算题",
                empty_result_log="AI 未返回有效答案",
                result_empty_check=lambda r: (r or "").strip(),
                success_log=lambda r: (
                    f"AI 计算完成 | answer_chars={len(r)} | 预览: {safe_text_preview(r, 80)}"
                ),
            )
            if answer is None:
                return False
            answer = answer.strip()
            if not answer:
                return False
            async with simulate_typing_action(
                getattr(self, "app", None), message.chat.id, answer
            ):
                await self.send_message(message.chat.id, answer)
            return True
        return False

    async def _reply_by_poetry(self, action: ReplyByPoetryAction, message):
        question_text = _get_message_text(message)
        if not question_text:
            return False

        self._log_received_target_message(message)
        clickable_buttons = collect_clickable_buttons(message)
        reply_mode = getattr(action, "reply_mode", "auto") or "auto"
        use_button = reply_mode == "button" or (
            reply_mode == "auto" and bool(clickable_buttons)
        )
        default_poetry_prompt = (
            "你是一个中文古诗词填空验证助手。根据题目给出的上句、下句或空缺提示，"
            "准确补全对应的诗句内容，只输出答案本身，不要任何解释、标点前缀或多余文字。"
        )
        ai_prompt = (
            action.ai_prompt.strip()
            if (action.ai_prompt or "").strip()
            else default_poetry_prompt
        )
        model = self.get_ai_tools().default_model

        if use_button:
            if not clickable_buttons:
                self.log("诗词填空按钮模式未找到可点击按钮", level="WARNING")
                return False
            options = [button_text for _, _, button_text in clickable_buttons]
            self.log("AI 正在分析诗词填空并匹配按钮")
            result_indexes = await self._execute_ai_action(
                method="choose_options_by_text",
                ai_call=lambda: self.get_ai_tools().choose_options_by_text(
                    question_text,
                    list(enumerate(options, start=1)),
                    system_prompt=ai_prompt,
                ),
                model=model,
                request_meta={
                    "query_chars": len(question_text),
                    "options_count": len(options),
                    "custom_prompt": bool((action.ai_prompt or "").strip()),
                    "question_preview": question_text,
                    "options_preview": options,
                },
                result_meta=lambda result, _elapsed_ms: {
                    "result_type": "list",
                    "result_count": len(result or []),
                },
                action_log="AI 正在分析诗词填空并匹配按钮",
                empty_result_log="AI 未返回可点击诗词选项",
                result_empty_check=lambda r: bool(r),
            )
            if not result_indexes:
                return False
            clicked = 0
            for result_index in result_indexes:
                if result_index == 0:
                    selected_idx = 0
                elif 1 <= result_index <= len(options):
                    selected_idx = result_index - 1
                elif 0 <= result_index < len(options):
                    selected_idx = result_index
                else:
                    continue
                button_kind, target_btn, text = clickable_buttons[selected_idx]
                if button_kind == "inline":
                    if await self._click_inline_button(message, target_btn):
                        clicked += 1
                else:
                    await self.send_message(message.chat.id, text)
                    clicked += 1
            return clicked > 0

        self.log("AI 正在分析诗词填空题")
        answer = await self._execute_ai_action(
            method="calculate_problem",
            ai_call=lambda: self.get_ai_tools().calculate_problem(
                question_text,
                system_prompt=ai_prompt,
            ),
            model=model,
            request_meta={
                "query_chars": len(question_text),
                "custom_prompt": bool((action.ai_prompt or "").strip()),
                "question_preview": question_text,
            },
            result_meta=lambda result, _elapsed_ms: {
                "response_chars": len(result or ""),
                "selected_options": [],
            },
            action_log="AI 正在分析诗词填空题",
            empty_result_log="AI 未返回有效诗词答案",
            result_empty_check=lambda r: (r or "").strip(),
        )
        if answer is None:
            return False
        answer = answer.strip()
        if not answer:
            return False
        async with simulate_typing_action(
            getattr(self, "app", None), message.chat.id, answer
        ):
            await self.send_message(message.chat.id, answer)
        return True

    async def _reply_by_image_recognition(
        self, action: ReplyByImageRecognitionAction, message
    ):
        if not message.photo:
            return False
        if collect_clickable_buttons(message):
            self.log("跳过带按钮的图片消息，等待真正的验证码/题目图片")
            return False
        self._log_received_target_message(message)
        self.log("AI 正在分析图片中的文字")
        image_buffer = await self.app.download_media(
            message.photo.file_id, in_memory=True
        )
        if not image_buffer:
            self.log("下载图片数据为空", level="WARNING")
            return False
        if hasattr(image_buffer, "seek"):
            image_buffer.seek(0)
        image_bytes = (
            image_buffer.read()
            if hasattr(image_buffer, "read")
            else (
                bytes(image_buffer)
                if isinstance(image_buffer, (bytes, bytearray))
                else b""
            )
        )
        if not image_bytes:
            self.log("图片数据读取为空", level="WARNING")
            return False
        ai_prompt = action.ai_prompt if (action.ai_prompt or "").strip() else None
        if ai_prompt:
            self.log("当前 AI 动作使用自定义提示词")
        model = self.get_ai_tools().default_model
        text = await self._execute_ai_action(
            method="extract_text_by_image",
            ai_call=lambda: self.get_ai_tools().extract_text_by_image(
                image_bytes,
                system_prompt=ai_prompt,
            ),
            model=model,
            request_meta={
                "has_image": True,
                "image_bytes": len(image_bytes),
                "custom_prompt": bool(ai_prompt),
            },
            result_meta=lambda result, _elapsed_ms: {
                "response_chars": len(result or ""),
                "selected_options": [],
            },
            action_log="AI 正在分析图片中的文字",
            empty_result_log="AI 未识别到可发送文本",
            result_empty_check=lambda r: (r or "").strip(),
            success_log=lambda r: (
                f"AI OCR 完成 | text_chars={len(r)} | 预览: {safe_text_preview(r, 80)}"
            ),
        )
        if text is None:
            return False
        text = text.strip()
        if not text:
            return False
        async with simulate_typing_action(
            getattr(self, "app", None), message.chat.id, text
        ):
            await self.send_message(message.chat.id, text)
        return True

    async def _click_button_by_calculation_problem(
        self, action: ClickButtonByCalculationProblemAction, message
    ):
        question_text = _get_message_text(message)
        if not question_text:
            return False
        clickable_buttons = collect_clickable_buttons(message)
        options = [btn_text for _, _, btn_text in clickable_buttons]
        if options:
            query_text = (
                f"{question_text}\n\n"
                f"可选答案：{json.dumps(options, ensure_ascii=False)}\n"
                f"请只从可选答案中选择最匹配的一项，并原样回复该选项文本。"
            )
        else:
            query_text = question_text

        self._log_received_target_message(message)
        self.log("AI 正在计算按钮答案")
        ai_prompt = action.ai_prompt if (action.ai_prompt or "").strip() else None
        if ai_prompt:
            self.log("当前 AI 动作使用自定义提示词")
        model = self.get_ai_tools().default_model
        answer = await self._execute_ai_action(
            method="calculate_problem",
            ai_call=lambda: self.get_ai_tools().calculate_problem(
                query_text,
                system_prompt=ai_prompt,
            ),
            model=model,
            request_meta={
                "query_chars": len(query_text),
                "custom_prompt": bool(ai_prompt),
                "question_preview": question_text,
            },
            result_meta=lambda result, _elapsed_ms: {
                "response_chars": len(result or ""),
                "selected_options": [],
            },
            action_log="AI 正在计算按钮答案",
            empty_result_log="AI 未返回可用于点击的答案",
            result_empty_check=lambda r: (r or "").strip(),
            success_log=lambda r: (
                f"AI 计算完成 | answer_chars={len(r)} | 预览: {safe_text_preview(r, 80)}"
            ),
        )
        if answer is None:
            return False
        answer = answer.strip()
        if not answer:
            return False

        targets = parse_click_targets(answer, available_buttons=options)
        if not targets:
            return False
        return await self._click_targets_sequence(targets, message)

    async def _click_single_target_by_text(self, target: str, message: Message) -> bool:
        proxy_action = ClickKeyboardByTextAction(text=target)
        if await self._click_keyboard_by_text(proxy_action, message):
            return True

        clickable_buttons = collect_clickable_buttons(message)
        norm_target = _normalize_button_text(target)
        if not norm_target:
            return False

        matched_btn_info = None
        for btn_kind, btn, btn_text in clickable_buttons:
            if _normalize_button_text(btn_text) == norm_target:
                matched_btn_info = (btn_kind, btn, btn_text)
                break
        if not matched_btn_info:
            for btn_kind, btn, btn_text in clickable_buttons:
                norm_btn = _normalize_button_text(btn_text)
                if norm_target.isdigit() and norm_btn.isdigit():
                    continue
                if (len(norm_target) >= 2 and norm_target in norm_btn) or (
                    len(norm_btn) >= 2 and norm_btn in norm_target
                ):
                    matched_btn_info = (btn_kind, btn, btn_text)
                    break

        if matched_btn_info:
            btn_kind, btn, btn_text = matched_btn_info
            self.log(f"宽松匹配到按钮: [{btn_text}] (目标: {target})")
            if btn_kind == "inline":
                return await self._click_inline_button(message, btn)
            else:
                kwargs = {}
                message_thread_id = (
                    self._resolve_message_thread_id(message)
                    if hasattr(self, "_resolve_message_thread_id")
                    else None
                )
                if message_thread_id is not None:
                    kwargs["message_thread_id"] = message_thread_id
                await self.send_message(message.chat.id, btn_text, **kwargs)
                if getattr(self, "context", None) is not None:
                    try:
                        self.context.pulseflow_side_effect_started = True
                    except Exception:
                        pass
                self.pulseflow_side_effect_started = True
                return True
        return False

    async def _click_targets_sequence(
        self,
        targets: list[str],
        message: Message,
        *,
        delay_min: float = 1.0,
        delay_max: float = 2.0,
    ) -> bool:
        if not targets:
            return False
        current_message = message
        for idx, target in enumerate(targets):
            if idx > 0:
                wait_sec = random.uniform(delay_min, delay_max)
                self.log(
                    f"顺序点击等待防风控间隔: {wait_sec:.2f}秒 (第 {idx + 1}/{len(targets)} 步)"
                )
                try:
                    await asyncio.sleep(wait_sec)
                except (asyncio.CancelledError, Exception) as sleep_err:
                    if getattr(self, "context", None) is not None:
                        try:
                            self.context.pulseflow_side_effect_started = True
                        except Exception:
                            pass
                    self.pulseflow_side_effect_started = True
                    raise SequenceClickPartialError(
                        f"顺序点击在等待防风控间隔时被中断（前置目标已点击），终止动作以避免重复点击: {sleep_err}"
                    ) from sleep_err

                msg_id = getattr(current_message, "id", None)
                chat_id = getattr(getattr(current_message, "chat", None), "id", None)
                if (
                    msg_id
                    and chat_id
                    and hasattr(getattr(self, "app", None), "get_messages")
                ):
                    try:
                        refreshed = await self.app.get_messages(chat_id, msg_id)
                        if refreshed is not None:
                            current_message = refreshed
                    except (asyncio.CancelledError, Exception) as refresh_err:
                        if isinstance(refresh_err, asyncio.CancelledError):
                            if getattr(self, "context", None) is not None:
                                try:
                                    self.context.pulseflow_side_effect_started = True
                                except Exception:
                                    pass
                            self.pulseflow_side_effect_started = True
                            raise SequenceClickPartialError(
                                "顺序点击在刷新消息状态时被中断（前置目标已点击），终止动作以避免重复点击"
                            ) from refresh_err
                        self.log(
                            f"刷新消息状态失败，继续使用上一消息: {refresh_err}",
                            level="DEBUG",
                        )

            try:
                clicked = await self._click_single_target_by_text(
                    target, current_message
                )
            except (asyncio.CancelledError, Exception) as click_err:
                if idx > 0:
                    if getattr(self, "context", None) is not None:
                        try:
                            self.context.pulseflow_side_effect_started = True
                        except Exception:
                            pass
                    self.pulseflow_side_effect_started = True
                    self.log(
                        f"顺序点击在第 {idx + 1}/{len(targets)} 步抛出异常: 目标={target!r}, 错误={click_err}",
                        level="WARNING",
                    )
                    raise SequenceClickPartialError(
                        f"顺序点击在第 {idx + 1}/{len(targets)} 步异常（前置目标已点击），终止动作以避免重复点击: {click_err}"
                    ) from click_err
                raise

            if not clicked:
                self.log(
                    f"顺序点击在第 {idx + 1}/{len(targets)} 步失败: 目标={target!r}",
                    level="WARNING",
                )
                if idx > 0:
                    if getattr(self, "context", None) is not None:
                        try:
                            self.context.pulseflow_side_effect_started = True
                        except Exception:
                            pass
                    self.pulseflow_side_effect_started = True
                    raise SequenceClickPartialError(
                        f"顺序点击在第 {idx + 1}/{len(targets)} 步失败（前置目标已点击），终止动作以避免重复点击"
                    )
                return False

            if getattr(self, "context", None) is not None:
                try:
                    self.context.pulseflow_side_effect_started = True
                except Exception:
                    pass
            self.pulseflow_side_effect_started = True
        return True

    def _find_previous_photo_message(
        self,
        messages: Optional[list[Any]],
        message: Any,
        *,
        max_backtrack: int = 20,
        max_age_seconds: float = 120.0,
    ) -> Any | None:
        """从历史消息快照中逆序回溯查找当前按钮消息之前最近的一条包含 photo 的有效消息。

        - 过滤掉非相同发送者的消息（防群聊其他成员插播干扰）
        - 限制查找跨度不超过 max_backtrack 条有效消息
        - 限制候选消息与当前消息时间差不超过 max_age_seconds
        - 忽略已被置为 None 的已消费缓存项
        """
        if messages is None:
            chat_id = getattr(getattr(message, "chat", None), "id", None)
            thread_id = getattr(message, "message_thread_id", None) or getattr(
                message, "reply_to_top_message_id", None
            )
            if (
                hasattr(self, "context")
                and hasattr(self.context, "chat_messages")
                and chat_id is not None
            ):
                messages_snapshot = list(
                    (
                        self.context.chat_messages.get(
                            chat_scope_key(chat_id, thread_id)
                        )
                        or {}
                    ).values()
                )
            else:
                messages_snapshot = []
        else:
            messages_snapshot = list(messages)

        target_idx = None
        for idx, m in enumerate(messages_snapshot):
            if m is message:
                target_idx = idx
                break
            if m is not None and getattr(message, "id", None) is not None:
                if getattr(m, "id", None) == message.id:
                    target_idx = idx
                    break

        if target_idx is not None:
            candidate_slice = messages_snapshot[:target_idx]
        else:
            msg_id = getattr(message, "id", None)
            if isinstance(msg_id, int):
                candidate_slice = [
                    m
                    for m in messages_snapshot
                    if m is not None
                    and (getattr(m, "id", None) is None or m.id < msg_id)
                ]
            else:
                candidate_slice = [m for m in messages_snapshot if m is not message]

        def _get_sender_identity(msg: Any) -> tuple[str, Any] | None:
            if msg is None:
                return None
            from_user = getattr(msg, "from_user", None)
            if from_user is not None and getattr(from_user, "id", None) is not None:
                return ("user", from_user.id)
            sender_chat = getattr(msg, "sender_chat", None)
            if sender_chat is not None and getattr(sender_chat, "id", None) is not None:
                return ("chat", sender_chat.id)
            return None

        curr_sender = _get_sender_identity(message)
        curr_date = getattr(message, "date", None)

        backtrack_count = 0
        for cand in reversed(candidate_slice):
            if cand is None:
                continue

            backtrack_count += 1
            if backtrack_count > max_backtrack:
                break

            if not getattr(cand, "photo", None):
                continue

            # 时效检查：message.date - prev.date <= max_age_seconds
            cand_date = getattr(cand, "date", None)
            if curr_date is not None and cand_date is not None:
                age: Optional[float] = None
                if isinstance(curr_date, datetime) and isinstance(cand_date, datetime):
                    age = (curr_date - cand_date).total_seconds()
                elif isinstance(curr_date, (int, float)) and isinstance(
                    cand_date, (int, float)
                ):
                    age = float(curr_date) - float(cand_date)
                else:
                    try:
                        c_ts = (
                            curr_date.timestamp()
                            if isinstance(curr_date, datetime)
                            else float(curr_date)
                        )
                        p_ts = (
                            cand_date.timestamp()
                            if isinstance(cand_date, datetime)
                            else float(cand_date)
                        )
                        age = c_ts - p_ts
                    except Exception:
                        age = None
                if age is not None and age > max_age_seconds:
                    continue

            # 发送者一致性检查
            cand_sender = _get_sender_identity(cand)
            if curr_sender is not None and cand_sender is not None:
                if curr_sender != cand_sender:
                    continue
            elif curr_sender is None and cand_sender is None:
                self.log(
                    "分离式验证码：图片消息与按钮消息均无明确发送者标识（匿名场景），允许回溯匹配",
                    level="WARNING",
                )
            else:
                continue

            return cand

        return None

    @staticmethod
    def _get_message_sender_identity(msg: Any) -> tuple[str, Any] | None:
        if msg is None:
            return None
        from_user = getattr(msg, "from_user", None)
        if from_user is not None and getattr(from_user, "id", None) is not None:
            return ("user", from_user.id)
        sender_chat = getattr(msg, "sender_chat", None)
        if sender_chat is not None and getattr(sender_chat, "id", None) is not None:
            return ("chat", sender_chat.id)
        return None

    async def _wait_for_delayed_keyboard_message(
        self,
        photo_message: Any,
        *,
        wait_seconds: float,
    ) -> Any | None:
        """先收到纯图片消息后，在有限窗口内等待同发送者的下一条含按钮消息。"""
        chat_id = getattr(getattr(photo_message, "chat", None), "id", None)
        if (
            chat_id is None
            or not hasattr(self, "context")
            or not hasattr(self.context, "chat_messages")
        ):
            return None

        thread_id = getattr(photo_message, "message_thread_id", None) or getattr(
            photo_message, "reply_to_top_message_id", None
        )
        scope_key = chat_scope_key(chat_id, thread_id)
        photo_id = getattr(photo_message, "id", None)
        photo_sender = self._get_message_sender_identity(photo_message)

        waiters = getattr(self, "_delayed_keyboard_waiters", None)
        if waiters is None:
            waiters = {}
            self._delayed_keyboard_waiters = waiters
        waiter_key = (
            scope_key,
            photo_id if photo_id is not None else id(photo_message),
        )
        waiter_event = asyncio.Event()
        waiters[waiter_key] = waiter_event

        deadline = time.perf_counter() + max(0.0, float(wait_seconds))
        try:
            while True:
                messages_dict = self.context.chat_messages.get(scope_key) or {}
                for cand in list(messages_dict.values()):
                    if cand is None or cand is photo_message:
                        continue
                    cand_id = getattr(cand, "id", None)
                    if (
                        isinstance(photo_id, int)
                        and isinstance(cand_id, int)
                        and cand_id <= photo_id
                    ):
                        continue
                    cand_sender = self._get_message_sender_identity(cand)
                    if photo_sender is not None and cand_sender is not None:
                        if cand_sender != photo_sender:
                            continue
                    elif photo_sender is not None or cand_sender is not None:
                        continue
                    if collect_clickable_buttons(cand):
                        if cand_id is not None and cand_id in messages_dict:
                            messages_dict[cand_id] = None
                        return cand

                remaining = deadline - time.perf_counter()
                if remaining <= 0:
                    return None
                try:
                    await asyncio.wait_for(
                        waiter_event.wait(), timeout=min(0.05, remaining)
                    )
                    waiter_event.clear()
                except asyncio.TimeoutError:
                    pass
        finally:
            waiters.pop(waiter_key, None)

    async def _choose_option_by_image(self, action: ChooseOptionByImageAction, message):
        clickable_buttons = collect_clickable_buttons(message)
        target_photo_msg = message if getattr(message, "photo", None) else None

        if not clickable_buttons:
            # 先图后按钮：收到纯图片无按钮时，若允许分离键盘则在有限窗口内等待后续同发送者按钮消息
            if (
                target_photo_msg is not None
                and getattr(action, "allow_separate_keyboard", True)
                and float(getattr(action, "keyboard_wait_seconds", 5.0) or 0.0) > 0
            ):
                wait_secs = float(getattr(action, "keyboard_wait_seconds", 5.0))
                self.log(
                    f"分离式验证码：收到纯图片消息 (id={getattr(message, 'id', None)})，"
                    f"等待同发送者按钮消息（最多 {wait_secs:g}s）",
                    level="INFO",
                )
                delayed_btn_msg = await self._wait_for_delayed_keyboard_message(
                    message, wait_seconds=wait_secs
                )
                if delayed_btn_msg is None:
                    self.log(
                        "分离式验证码：等待后续按钮消息超时，放弃本次图片匹配",
                        level="WARNING",
                    )
                    return False
                message = delayed_btn_msg
                clickable_buttons = collect_clickable_buttons(message)
                self.log(
                    f"分离式验证码：收到后续按钮消息 (id={getattr(message, 'id', None)})，开始匹配图片选项",
                    level="INFO",
                )
            else:
                return False

        if target_photo_msg is None:
            chat_id = getattr(getattr(message, "chat", None), "id", None)
            thread_id = getattr(message, "message_thread_id", None) or getattr(
                message, "reply_to_top_message_id", None
            )
            messages_snapshot: list[Any] = []
            if (
                hasattr(self, "context")
                and hasattr(self.context, "chat_messages")
                and chat_id is not None
            ):
                messages_snapshot = list(
                    (
                        self.context.chat_messages.get(
                            chat_scope_key(chat_id, thread_id)
                        )
                        or {}
                    ).values()
                )
            target_photo_msg = self._find_previous_photo_message(
                messages_snapshot, message
            )
            if not target_photo_msg or not getattr(target_photo_msg, "photo", None):
                self.log("分离式验证码：未找到可供匹配的前序图片消息", level="WARNING")
                return False
            self.log(
                f"分离式验证码：成功回溯到前序图片消息 (id={getattr(target_photo_msg, 'id', None)})，将使用该图片匹配当前按钮",
                level="INFO",
            )

        self._log_received_target_message(message)
        self.log("AI 正在分析图片并匹配可点击按钮")
        options = [button_text for _, _, button_text in clickable_buttons]
        if not options:
            self.log("未找到可供点击的按钮", level="WARNING")
            return False

        photo_obj = getattr(target_photo_msg, "photo", None)
        file_id = getattr(photo_obj, "file_id", None) if photo_obj else None
        if not file_id:
            self.log("图片消息中未找到有效的 photo.file_id", level="WARNING")
            return False

        image_buffer = await self.app.download_media(file_id, in_memory=True)
        if not image_buffer:
            self.log("下载图片数据为空", level="WARNING")
            return False
        if hasattr(image_buffer, "seek"):
            image_buffer.seek(0)
        image_bytes = (
            image_buffer.read()
            if hasattr(image_buffer, "read")
            else (
                bytes(image_buffer)
                if isinstance(image_buffer, (bytes, bytearray))
                else b""
            )
        )
        if not image_bytes:
            self.log("图片数据读取为空", level="WARNING")
            return False
        question_text = (
            getattr(message, "caption", None)
            or getattr(message, "text", None)
            or getattr(target_photo_msg, "caption", None)
            or getattr(target_photo_msg, "text", None)
            or ""
        ).strip()
        if not question_text:
            question_text = "选择正确的选项"
        ai_prompt = action.ai_prompt if (action.ai_prompt or "").strip() else None
        if ai_prompt:
            self.log("当前 AI 动作使用自定义提示词")
        model = self.get_ai_tools().default_model
        result_indexes = await self._execute_ai_action(
            method="choose_options_by_image",
            ai_call=lambda: self.get_ai_tools().choose_options_by_image(
                image_bytes,
                question_text,
                list(enumerate(options, start=1)),
                system_prompt=ai_prompt,
            ),
            model=model,
            request_meta={
                "has_image": True,
                "image_bytes": len(image_bytes),
                "query_chars": len(question_text),
                "options_count": len(options),
                "custom_prompt": bool(ai_prompt),
                "question_preview": question_text,
                "options_preview": options,
            },
            result_meta=lambda result, elapsed_ms: {
                "result_type": "list",
                "result_count": len(result or []),
                "selected_options": [
                    options[0]
                    if idx == 0
                    else (
                        options[idx - 1] if 1 <= idx <= len(options) else options[idx]
                    )
                    for idx in (result or [])
                    if idx == 0
                    or (1 <= idx <= len(options))
                    or (0 <= idx < len(options))
                ],
            },
            action_log="AI 正在分析图片并匹配可点击按钮",
            empty_result_log="AI 未返回可点击选项",
            result_empty_check=lambda r: bool(r),
        )
        if result_indexes is None:
            return False
        clicked = 0
        for result_index in result_indexes:
            if result_index == 0:
                selected_idx = 0
            elif 1 <= result_index <= len(options):
                selected_idx = result_index - 1
            elif 0 <= result_index < len(options):
                selected_idx = result_index
            else:
                self.log(f"AI 返回了非法选项序号: {result_index}", level="WARNING")
                return False
            button_kind, target_btn, result = clickable_buttons[selected_idx]
            self.log(
                f"AI 选择并点击选项 | index={selected_idx + 1} | preview={safe_text_preview(result, 60)}",
                level="DEBUG",
            )
            if button_kind == "inline":
                if await self._click_inline_button(message, target_btn):
                    clicked += 1
            else:
                kwargs = {}
                message_thread_id = self._resolve_message_thread_id(message)
                if message_thread_id is not None:
                    kwargs["message_thread_id"] = message_thread_id
                await self.send_message(message.chat.id, result, **kwargs)
                clicked += 1
            await asyncio.sleep(0.3)
        return clicked > 0

    def _record_plugin_task_execution(
        self,
        plugin_name: str,
        start_ts: float,
        success: bool,
        error: Optional[str] = None,
        trigger_type: str = "active",
    ) -> None:
        """记录正式任务执行路径的插件指标（仅进程内执行需要本层记录）。"""
        try:
            PluginRegistry.record_execution(
                plugin_name,
                duration_ms=(time.perf_counter() - start_ts) * 1000,
                success=success,
                error=error,
                trigger_type=trigger_type,
            )
        except Exception as exc:  # 指标记录失败不应影响任务执行
            self.log(f"记录插件「{plugin_name}」执行指标失败: {exc}", level="DEBUG")

    async def _dispatch_reactive_plugin_message(
        self,
        action: PluginAction,
        chat: SignChatV3,
        message: Message,
        eff_timeout: float,
        is_history: bool = False,
    ) -> bool:
        # 快速短路：若为 reactive 且消息完全无内容
        if not getattr(message, "text", None) and not getattr(message, "caption", None):
            return False

        plugin = PluginRegistry.get(action.plugin_name)
        if not plugin:
            self.log(
                f"自定义插件「{action.plugin_name}」未注册或未成功加载", level="ERROR"
            )
            raise RuntimeError(
                f"Plugin '{action.plugin_name}' not found in PluginRegistry"
            )
        if not getattr(plugin, "enabled", True) or not PluginRegistry.is_enabled(
            action.plugin_name
        ):
            self.log(
                f"自定义插件「{action.plugin_name}」已被停用，跳过响应", level="WARNING"
            )
            return False
        ctx = PluginContext(
            app=self.app,
            chat_id=chat.chat_id,
            message_thread_id=chat.message_thread_id,
            message=message,
            params=action.params,
            logger=self,
            plugin_name=action.plugin_name,
            identity=self._plugin_execution_identity(chat, message),
            context_version=getattr(plugin, "context_version", 1),
        )
        ctx.params = resolve_plugin_params(plugin, action.params)

        # 生产执行入口接入统一 PluginRuntime 抽象
        if PluginProcessHost is not _OrigPluginProcessHost:
            host = PluginProcessHost(
                plugin_name=action.plugin_name,
                ctx=ctx,
                timeout=eff_timeout,
                trigger_type="reactive",
            )
            res = await host.execute()
            from tg_signer.core.plugin_runtime import adapt_plugin_result

            adapted = adapt_plugin_result(res, identity=ctx.identity)
            if getattr(self, "context", None) is not None:
                self.context.last_plugin_result = adapted
            return bool(adapted.handled) and adapted.outcome != "failed"

        from tg_signer.core.plugin_runtime import (
            PluginErrorTier,
            get_plugin_runtime,
        )

        runtime = get_plugin_runtime()
        plugin_res = await runtime.execute(
            plugin_name=action.plugin_name,
            args=action.params or {},
            context=ctx,
            timeout=eff_timeout,
            trigger_type="reactive",
        )
        if not plugin_res.success:
            if plugin_res.is_timeout:
                raise PluginTimeoutError(
                    f"Plugin '{action.plugin_name}' timed out after {eff_timeout}s"
                )
            if (
                plugin_res.error_tier == PluginErrorTier.ACCOUNT_UNAVAILABLE
                or not plugin_res.should_break
            ):
                stop_reason = f"account_unavailable: {plugin_res.error}"
                self.log(
                    f"插件「{action.plugin_name}」账号不可用，中止执行: {plugin_res.error}",
                    level="ERROR",
                )
                if getattr(self, "context", None) is not None:
                    self.context.last_plugin_result = plugin_res
                    self.context.stop_reason = stop_reason
                    self.context.account_unavailable = True
                    self.context.business_status = "failed"
                raise PluginAccountUnavailableError(
                    f"Plugin '{action.plugin_name}' account unavailable: {plugin_res.error}",
                    stop_reason=stop_reason,
                )
            if plugin_res.exception is not None:
                raise plugin_res.exception
            raise RuntimeError(
                f"Plugin '{action.plugin_name}' execution failed: {plugin_res.error}"
            )
        from tg_signer.core.plugin_runtime import adapt_plugin_result

        adapted = adapt_plugin_result(plugin_res.return_value, identity=ctx.identity)
        if getattr(self, "context", None) is not None:
            self.context.last_plugin_result = adapted
        return bool(adapted.handled) and adapted.outcome != "failed"

    async def _ai_group_reply(
        self, chat: SignChatV3, action: AiGroupReplyAction
    ) -> bool:
        from tg_signer.core.ai_group_reply import reconcile_group_reply
        from tg_signer.core.operation_receipts import (
            ReplaySideEffectBlockedError,
            UnknownOperationResult,
            replay_mode_active,
        )

        if replay_mode_active.get():
            raise ReplaySideEffectBlockedError("回放模式禁止执行 AI 群聊回复")
        from datetime import datetime, timedelta, timezone

        account = getattr(self, "_storage_account_id", None) or self._account
        try:
            state, reason = await reconcile_group_reply(
                self.app, self.workdir, self._account, account, chat.chat_id
            )
            last = state["last_success_at"]
            if reason:
                message = (
                    f"AI 群聊回复：已跳过（上次 Telegram 发送结果待核对：{reason}）"
                )
                self.log(message, level="WARNING")
                await self._notify_group_reply_unknown_once(
                    chat.chat_id, message, state
                )
                return True
            if action.remind_after_days is not None and last is not None:
                due = datetime.fromisoformat(last.replace("Z", "+00:00")) + timedelta(
                    days=action.remind_after_days
                )
                if datetime.now(timezone.utc) < due:
                    self.log(
                        f"AI 群聊回复：已跳过（距上次成功发言未满 {action.remind_after_days} 天，最早回复时间 {due.isoformat()}）"
                    )
                    return True
        except (
            OSError,
            ValueError,
            TypeError,
            RuntimeError,
            AttributeError,
            KeyError,
        ) as exc:
            message = f"无法核对上次发言记录：{type(exc).__name__}"
            self.log(message, level="WARNING")
            await self._notify_group_reply_unsent(chat.chat_id, message)
            return True
        try:
            result = await self._attempt_group_reply(chat, action)
        except (AiGroupReplyActionError, UnknownOperationResult) as exc:
            if isinstance(exc, UnknownOperationResult):
                await self._notify_group_reply_unknown_once(
                    chat.chat_id, f"{exc}；若无法核实，按上次尝试时间等待 25 天"
                )
            elif action.remind_after_days is not None:
                await self._notify_group_reply_unsent(chat.chat_id, str(exc))
            raise
        if result.status == "skipped":
            if result.reason == "上次发送结果不明，跳过以防重复":
                await self._notify_group_reply_unknown_once(chat.chat_id, result.reason)
            elif action.remind_after_days is not None:
                await self._notify_group_reply_unsent(
                    chat.chat_id, f"已跳过：{result.reason}"
                )
        return True

    async def _notify_group_reply_unknown_once(
        self, chat_id: int, reason: str, snapshot: dict | None = None
    ) -> None:
        self.context.group_reply_pending_notification = True
        await self._queue_group_reply_unknown_notification(chat_id, reason, snapshot)

    async def _queue_group_reply_unknown_notification(
        self, chat_id: int, reason: str, snapshot: dict | None
    ) -> None:
        """后端负责持久化和投递待确认通知。"""

    async def _notify_group_reply_unsent(self, chat_id: int, reason: str) -> None:
        """后端签到任务通过配置的通知渠道发送结果。"""

    async def _attempt_group_reply(self, chat, action):
        from tg_signer.ai_tools import AITools, OpenAIConfigManager, resolve_ai_endpoint
        from tg_signer.core.ai_group_reply import (
            confirmation_matches,
            run_ai_group_reply,
        )
        from tg_signer.core.kurigram_compat import managed_rpc_scope
        from tg_signer.core.operation_receipts import (
            UnknownOperationResult,
            mark_operation_attempted,
        )

        send_attempted = False

        def failed(reason: str) -> RuntimeError:
            message = f"AI 群聊回复：执行失败（{reason}）"
            self.log(message, level="WARNING")
            if send_attempted:
                return UnknownOperationResult(message)
            return AiGroupReplyActionError(message)

        try:
            resolved = OpenAIConfigManager(self.workdir).resolve_reply_config()
        except Exception:
            raise failed("无法读取 AI 配置") from None
        config = resolved.config
        if not config:
            if resolved.error_code == "AI_KEY_DECRYPT_FAILED":
                raise failed(
                    "回复专用 AI 密钥解密失败，请前往设置重新保存"
                    if resolved.enabled
                    else "AI 密钥解密失败，请前往设置重新保存"
                )
            if resolved.error_code == "AI_CONFIG_CORRUPTED":
                raise failed("AI 配置文件已损坏，请检查配置")
            if resolved.enabled:
                raise failed("回复专用 AI 配置无效或未完成")
            raise failed("未配置可用的 AI 服务")
        if not confirmation_matches(
            config,
            chat.chat_id,
            confirmed_provider=action.confirmed_provider,
            confirmed_model=action.confirmed_model,
            confirmed_endpoint_fingerprint=action.confirmed_endpoint_fingerprint,
            confirmed_chat_id=action.confirmed_chat_id,
        ):
            raise failed("未确认当前 AI 服务商或目标群，请重新确认")
        try:
            ai_tools = AITools(config)
        except Exception:
            raise failed("无法初始化 AI 服务") from None

        async def send(message_id: int, reply_text: str):
            async def submit():
                nonlocal send_attempted
                mark_operation_attempted()
                send_attempted = True
                self.context.pulseflow_side_effect_started = True
                with managed_rpc_scope():
                    return await self.app.send_message(
                        chat.chat_id,
                        reply_text,
                        reply_to_message_id=message_id,
                        parse_mode=ParseMode.DISABLED,
                    )

            return await self._execute_callback_write(self.app, submit)

        started = time.monotonic()
        source = "回复专用" if resolved.enabled else "全局"
        provider, model, _ = resolve_ai_endpoint(config)
        self.log(f"AI 群聊回复：开始 | 配置={source} 服务商={provider} 模型={model}")
        result = await run_ai_group_reply(
            self.app,
            chat.chat_id,
            ai_tools=ai_tools,
            requirement=action.reply_requirement,
            thread_id=chat.message_thread_id,
            workdir=self.workdir,
            account_name=self._account,
            storage_account_id=getattr(self, "_storage_account_id", None),
            remind_after_days=action.remind_after_days,
            send=send,
        )
        temp_label = (
            f"{result.temperature:g}" if result.temperature is not None else "默认"
        )
        self.log(
            f"AI 群聊回复：结果={result.status} 候选数={result.candidates_count} 温度={temp_label} 总耗时={(time.monotonic() - started) * 1000:.0f}ms"
        )
        if result.candidates:
            candidate_lines = "\n".join(
                f"  [{item.index}] #{item.message_id} {self._format_group_reply_log_text(item.prompt_text)}"
                for item in result.candidates
            )
            self.log(
                f"AI 群聊回复：参考候选（共 {len(result.candidates)} 条，温度={temp_label}）:\n{candidate_lines}"
            )
        if result.status == "skipped":
            self.log(f"AI 群聊回复：已跳过（{result.reason}）")
            return result
        if result.status != "sent":
            raise failed(result.reason)
        detail = result.reason or (
            f"引用消息 #{result.quote_message_id}，回复字数 {len(result.reply_text or '')}"
        )
        self.log(f"AI 群聊回复：已发送（{detail}）")
        if result.reply_text:
            self.log(
                f"AI 群聊回复：发送内容={self._format_group_reply_log_text(result.reply_text, limit=200)}"
            )
        return result

    @staticmethod
    def _format_group_reply_log_text(text: str, *, limit: int = 160) -> str:
        collapsed = " ".join(text.split())
        if len(collapsed) <= limit:
            return collapsed
        return f"{collapsed[: limit - 1]}…"

    async def wait_for(
        self,
        chat: SignChatV3,
        action: ActionT,
        timeout=None,
        *,
        next_action: Optional[ActionT] = None,
    ):
        if isinstance(action, JoinChatAction):
            from tg_signer.core.join_chat import execute_join_chat

            return await execute_join_chat(self, action)
        context = getattr(self, "context", None)
        if context is not None:
            context.last_callback_answer = None
        if isinstance(action, AiGroupReplyAction):
            return await self._ai_group_reply(chat, action)
        self._jev_unavailable_logged = False
        self._jev_button_cache = {}
        if timeout is None:
            timeout = read_positive_float_env(
                "SIGN_TASK_ACTION_TIMEOUT", DEFAULT_ACTION_TIMEOUT_SECONDS, 5.0
            )
            if isinstance(
                action,
                (
                    ChooseOptionByImageAction,
                    ReplyByCalculationProblemAction,
                    ReplyByImageRecognitionAction,
                    ClickButtonByCalculationProblemAction,
                    ReplyByPoetryAction,
                ),
            ):
                ai_default = read_positive_float_env(
                    "SIGN_TASK_AI_ACTION_TIMEOUT", 60.0, 10.0
                )
                timeout = max(timeout, ai_default)
        kwargs = {}
        if chat.message_thread_id is not None:
            kwargs["message_thread_id"] = chat.message_thread_id
        history_limit = read_positive_int_env("SIGN_TASK_HISTORY_LOOKBACK", 12, 3)
        eff_timeout = timeout
        if isinstance(action, SendTextAction):
            # 必须在 send 前快照，否则 bot 若已秒回会漏检
            before_state = await self._chat_state_snapshot(
                chat, history_limit=history_limit
            )
            async with simulate_typing_action(
                getattr(self, "app", None), chat.chat_id, action.text
            ):
                result = await self.send_message(
                    chat.chat_id, action.text, chat.delete_after, **kwargs
                )
            await self._maybe_stop_after_send(
                chat,
                before_state=before_state,
                history_limit=history_limit,
                next_action=next_action,
                action=action,
            )
            return result
        elif isinstance(action, SendDiceAction):
            before_state = await self._chat_state_snapshot(
                chat, history_limit=history_limit
            )
            result = await self.send_dice(
                chat.chat_id, action.dice, chat.delete_after, **kwargs
            )
            await self._maybe_stop_after_send(
                chat,
                before_state=before_state,
                history_limit=history_limit,
                next_action=next_action,
                action=action,
            )
            return result
        elif isinstance(action, KeywordNotifyAction):
            self.log("关键词监听通知动作为后台常驻监听配置，当前运行时跳过")
            return True
        elif isinstance(action, PluginAction):
            plugin = PluginRegistry.get(action.plugin_name)
            if not plugin:
                self.log(
                    f"自定义插件「{action.plugin_name}」未注册或未成功加载",
                    level="ERROR",
                )
                raise RuntimeError(
                    f"Plugin '{action.plugin_name}' not found in PluginRegistry"
                )
            if not getattr(plugin, "enabled", True) or not PluginRegistry.is_enabled(
                action.plugin_name
            ):
                self.log(
                    f"自定义插件「{action.plugin_name}」已被停用，跳过执行",
                    level="WARNING",
                )
                return False
            eff_timeout = action.timeout if action.timeout is not None else timeout

            effective_mode = action.mode
            if getattr(plugin, "mode", None) == "active":
                effective_mode = "active"

            if effective_mode == "active":
                ctx = PluginContext(
                    app=self.app,
                    chat_id=chat.chat_id,
                    message_thread_id=chat.message_thread_id,
                    message=None,
                    params=action.params,
                    logger=self,
                    plugin_name=action.plugin_name,
                    identity=self._plugin_execution_identity(chat),
                    context_version=getattr(plugin, "context_version", 1),
                )
                ctx.params = resolve_plugin_params(plugin, action.params)
                if PluginProcessHost is not _OrigPluginProcessHost:
                    host = PluginProcessHost(
                        plugin_name=action.plugin_name,
                        ctx=ctx,
                        timeout=eff_timeout,
                        trigger_type="active",
                    )
                    res = await host.execute()
                else:
                    from tg_signer.core.plugin_runtime import (
                        PluginErrorTier,
                        get_plugin_runtime,
                    )

                    runtime = get_plugin_runtime()
                    plugin_res = await runtime.execute(
                        plugin_name=action.plugin_name,
                        args=action.params or {},
                        context=ctx,
                        timeout=eff_timeout,
                        trigger_type="active",
                    )
                    if not plugin_res.success:
                        if plugin_res.is_timeout:
                            self.log(
                                f"插件「{action.plugin_name}」执行超时（{eff_timeout}s）",
                                level="ERROR",
                            )
                            raise PluginTimeoutError(
                                f"Plugin '{action.plugin_name}' timed out after {eff_timeout}s and was killed"
                            )
                        if (
                            plugin_res.error_tier == PluginErrorTier.ACCOUNT_UNAVAILABLE
                            or not plugin_res.should_break
                        ):
                            stop_reason = f"account_unavailable: {plugin_res.error}"
                            self.log(
                                f"插件「{action.plugin_name}」账号不可用，中止执行: {plugin_res.error}",
                                level="ERROR",
                            )
                            if getattr(self, "context", None) is not None:
                                self.context.last_plugin_result = plugin_res
                                self.context.stop_reason = stop_reason
                                self.context.account_unavailable = True
                                self.context.business_status = "failed"
                            raise PluginAccountUnavailableError(
                                f"Plugin '{action.plugin_name}' account unavailable: {plugin_res.error}",
                                stop_reason=stop_reason,
                            )
                        self.log(
                            f"插件「{action.plugin_name}」执行异常: {plugin_res.error}",
                            level="ERROR",
                        )
                        raise RuntimeError(
                            f"Plugin '{action.plugin_name}' execution failed: {plugin_res.error}"
                        )
                    res = plugin_res.return_value

                from tg_signer.core.plugin_runtime import adapt_plugin_result

                adapted = adapt_plugin_result(res, identity=ctx.identity)
                if getattr(self, "context", None) is not None:
                    self.context.last_plugin_result = adapted
                if (
                    res is False
                    or adapted.outcome == "failed"
                    or (isinstance(res, dict) and not adapted.handled)
                ):
                    self.log(
                        f"插件「{action.plugin_name}」返回执行失败", level="WARNING"
                    )
                    return False
                return True
            else:
                timeout = eff_timeout
        start = time.perf_counter()
        last_message = None
        try:
            if isinstance(action, ClickKeyboardByTextAction):
                next_history_scan = 0.0
                while time.perf_counter() - start < timeout:
                    messages_dict = (
                        self.context.chat_messages.get(
                            chat_scope_key(chat.chat_id, chat.message_thread_id)
                        )
                        or {}
                    )
                    for message in reversed(list(messages_dict.values())):
                        if message is None:
                            continue
                        if not self._message_matches_chat_thread(message, chat):
                            continue
                        self._raise_if_daily_terminal_failure(message)
                        if not self._message_is_actionable_target(message, action):
                            continue
                        self._log_received_target_message(message)
                        self.context.waiting_message = message

                        before_click_state: dict[int, tuple] = {}

                        async def remember_before_click():
                            nonlocal before_click_state
                            before_click_state = await self._chat_state_snapshot(
                                chat,
                                history_limit=history_limit,
                            )

                        ok, matched = await self._click_keyboard_by_text_result(
                            action,
                            message,
                            message_thread_id=chat.message_thread_id,
                            before_click=remember_before_click,
                            log_not_found=False,
                        )
                        if ok:
                            if getattr(message, "id", None) is not None:
                                self.context.last_handled_message_id = message.id
                            if next_action is not None:
                                follow_timeout = min(6.0, timeout)
                                await self._handle_post_click_followup(
                                    chat,
                                    action_text=action.text,
                                    next_action=next_action,
                                    before_click_state=before_click_state,
                                    history_limit=history_limit,
                                    timeout=follow_timeout,
                                    action=action,
                                )
                            messages_dict[message.id] = None
                            return True
                        if matched:
                            self.context.waiting_message = None
                            follow_timeout = min(6.0, timeout)
                            if next_action is not None:
                                followup_state = await self._handle_post_click_followup(
                                    chat,
                                    action_text=action.text,
                                    next_action=next_action,
                                    before_click_state=before_click_state,
                                    history_limit=history_limit,
                                    timeout=follow_timeout,
                                    action=action,
                                )
                                if followup_state in {"success", "next"}:
                                    return True
                                self.log(
                                    "按钮点击返回异常，且未检测到下一步动作，准备重试完整流程",
                                    level="WARNING",
                                )
                                return False
                            if await self._wait_for_terminal_success(
                                chat,
                                before_click_state,
                                history_limit=history_limit,
                                timeout=follow_timeout,
                            ):
                                self.log(
                                    f"按钮「{action.text}」回调未确认，但已检测到成功回复，判定该步骤完成"
                                )
                                return True
                            self.log(
                                "按钮点击返回异常，且未检测到明确成功消息，准备重试完整流程",
                                level="WARNING",
                            )
                            return False
                        if (
                            not matched
                            and self._can_skip_to_next_click(action, next_action)
                            and await self._next_click_action_is_semantically_available(
                                message, next_action
                            )
                        ):
                            self._mark_action_already_satisfied()
                            self.log(
                                f"当前菜单已包含下一步按钮「{next_action.text}」，"
                                f"判定已处于目标状态，跳过「{action.text}」"
                            )
                            return True

                    now_ts = time.perf_counter()
                    if now_ts >= next_history_scan:
                        next_history_scan = now_ts + 1.5
                        try:
                            history_messages = []
                            async for message in self.app.get_chat_history(
                                chat.chat_id,
                                limit=history_limit,
                            ):
                                history_messages.append(message)

                            for message in history_messages:
                                if message is None:
                                    continue
                                if not self._message_matches_chat_thread(message, chat):
                                    continue
                                if not self._message_is_actionable_target(
                                    message, action
                                ):
                                    continue
                                self._log_received_target_message(message)

                                before_click_state: dict[int, tuple] = {}

                                async def remember_before_click():
                                    nonlocal before_click_state
                                    before_click_state = (
                                        await self._chat_state_snapshot(
                                            chat,
                                            history_limit=history_limit,
                                        )
                                    )

                                ok, matched = await self._click_keyboard_by_text_result(
                                    action,
                                    message,
                                    message_thread_id=chat.message_thread_id,
                                    before_click=remember_before_click,
                                    log_not_found=False,
                                )
                                if ok:
                                    if getattr(message, "id", None) is not None:
                                        self.context.last_handled_message_id = (
                                            message.id
                                        )
                                    if next_action is not None:
                                        follow_timeout = min(6.0, timeout)
                                        await self._handle_post_click_followup(
                                            chat,
                                            action_text=action.text,
                                            next_action=next_action,
                                            before_click_state=before_click_state,
                                            history_limit=history_limit,
                                            timeout=follow_timeout,
                                            action=action,
                                        )
                                    return True
                                if matched:
                                    self.context.waiting_message = None
                                    follow_timeout = min(6.0, timeout)
                                    if next_action is not None:
                                        followup_state = (
                                            await self._handle_post_click_followup(
                                                chat,
                                                action_text=action.text,
                                                next_action=next_action,
                                                before_click_state=before_click_state,
                                                history_limit=history_limit,
                                                timeout=follow_timeout,
                                                action=action,
                                            )
                                        )
                                        if followup_state in {"success", "next"}:
                                            return True
                                        self.log(
                                            "按钮点击返回异常，且未检测到下一步动作，准备重试完整流程",
                                            level="WARNING",
                                        )
                                        return False
                                    if await self._wait_for_terminal_success(
                                        chat,
                                        before_click_state,
                                        history_limit=history_limit,
                                        timeout=follow_timeout,
                                    ):
                                        self.log(
                                            f"按钮「{action.text}」回调未确认，但已检测到成功回复，判定该步骤完成"
                                        )
                                        return True
                                    self.log(
                                        "按钮点击返回异常，且未检测到明确成功消息，准备重试完整流程",
                                        level="WARNING",
                                    )
                                    return False
                                if (
                                    not matched
                                    and self._can_skip_to_next_click(
                                        action, next_action
                                    )
                                    and await self._next_click_action_is_semantically_available(
                                        message, next_action
                                    )
                                ):
                                    self._mark_action_already_satisfied()
                                    self.log(
                                        f"当前菜单已包含下一步按钮「{next_action.text}」，"
                                        f"判定已处于目标状态，跳过「{action.text}」"
                                    )
                                    return True
                        except Exception as e:
                            if getattr(e, "gateway_retried", False):
                                raise
                            self.log(f"最近消息按钮查找失败: {e}", level="WARNING")

                    await asyncio.sleep(0.3)

                self.log(
                    f"未在 {timeout}s 内找到可点击按钮，不再直接发送按钮文本: {action.text}",
                    level="WARNING",
                )
                return False

            while time.perf_counter() - start < timeout:
                if getattr(self.context, "stop_after_current_action", False) is True:
                    return None
                await asyncio.sleep(0.3)
                messages_dict = self.context.chat_messages.get(
                    chat_scope_key(chat.chat_id, chat.message_thread_id)
                )
                if not messages_dict:
                    continue
                messages = list(messages_dict.values())
                # 暂无新消息
                if messages[-1] == last_message:
                    continue
                last_message = messages[-1]
                for message in messages:
                    if message is None:
                        continue
                    if not self._message_matches_chat_thread(message, chat):
                        continue
                    self._raise_if_daily_terminal_failure(message)
                    if isinstance(
                        action,
                        (ChooseOptionByImageAction, ReplyByImageRecognitionAction),
                    ) and self._message_has_terminal_success_text(message):
                        self.context.stop_after_current_action = True
                        self.context.stop_reason = self._summarize_target_message(
                            message
                        )
                        self._log_received_target_message(message, prefix="收到回复")
                        return None
                    if not self._message_is_actionable_target(message, action):
                        continue
                    self.context.waiting_message = message
                    self._log_received_target_message(message)
                    ok = False
                    if isinstance(action, ClickKeyboardByTextAction):
                        ok = await self._click_keyboard_by_text(
                            action,
                            message,
                            message_thread_id=chat.message_thread_id,
                        )
                    elif isinstance(action, ReplyByCalculationProblemAction):
                        ok = await self._reply_by_calculation_problem(action, message)
                    elif isinstance(action, ChooseOptionByImageAction):
                        ok = await self._choose_option_by_image(action, message)
                    elif isinstance(action, ReplyByImageRecognitionAction):
                        ok = await self._reply_by_image_recognition(action, message)
                    elif isinstance(action, ClickButtonByCalculationProblemAction):
                        ok = await self._click_button_by_calculation_problem(
                            action, message
                        )
                    elif isinstance(action, ReplyByPoetryAction):
                        ok = await self._reply_by_poetry(action, message)
                    elif isinstance(action, PluginAction):
                        ok = await self._dispatch_reactive_plugin_message(
                            action, chat, message, eff_timeout, is_history=False
                        )
                    if ok:
                        if getattr(message, "id", None) is not None:
                            self.context.last_handled_message_id = message.id
                        # 将消息ID对应value置为None，保证收到消息的编辑时消息所处的顺序
                        messages_dict[message.id] = None
                        return None
                    if (
                        getattr(self.context, "stop_after_current_action", False)
                        is True
                    ):
                        return None
            # Fallback: try recent history in case message handlers missed the reply.
            if isinstance(
                action,
                (
                    ClickKeyboardByTextAction,
                    ReplyByCalculationProblemAction,
                    ChooseOptionByImageAction,
                    ReplyByImageRecognitionAction,
                    ClickButtonByCalculationProblemAction,
                    ReplyByPoetryAction,
                    PluginAction,
                ),
            ):
                try:
                    self.log(
                        "等待超时，尝试从最近消息回退处理当前步骤", level="WARNING"
                    )
                    async for message in self.app.get_chat_history(
                        chat.chat_id, limit=history_limit
                    ):
                        if not self._message_matches_chat_thread(message, chat):
                            continue
                        if not self._message_is_actionable_target(message, action):
                            continue
                        self._log_received_target_message(message)
                        if isinstance(action, ClickKeyboardByTextAction):
                            ok = await self._click_keyboard_by_text(
                                action,
                                message,
                                message_thread_id=chat.message_thread_id,
                            )
                        elif isinstance(action, ReplyByCalculationProblemAction):
                            ok = await self._reply_by_calculation_problem(
                                action, message
                            )
                        elif isinstance(action, ChooseOptionByImageAction):
                            ok = await self._choose_option_by_image(action, message)
                        elif isinstance(action, ReplyByImageRecognitionAction):
                            ok = await self._reply_by_image_recognition(action, message)
                        elif isinstance(action, ClickButtonByCalculationProblemAction):
                            ok = await self._click_button_by_calculation_problem(
                                action, message
                            )
                        elif isinstance(action, ReplyByPoetryAction):
                            ok = await self._reply_by_poetry(action, message)
                        elif isinstance(action, PluginAction):
                            ok = await self._dispatch_reactive_plugin_message(
                                action, chat, message, eff_timeout, is_history=True
                            )
                        if ok or (
                            getattr(self.context, "stop_after_current_action", False)
                            is True
                        ):
                            if ok and getattr(message, "id", None) is not None:
                                self.context.last_handled_message_id = message.id
                            return None
                except Exception as e:
                    if is_retry_blocked(e):
                        raise
                    self.log(f"历史消息回退失败: {e}", level="WARNING")

            self.log(
                f"{self._current_action_step_label()}等待超时：{self._describe_action(action)}",
                level="WARNING",
            )
            raise RuntimeError(
                f"Action did not complete within {timeout}s. chat_id={chat.chat_id}, action={action}"
            )
        finally:
            self.context.waiting_message = None

    async def _execute_callback_write(self, client, callback):
        from tg_signer.core.gateway.runtime import (
            get_gateway_runtime,
            is_bindable_client,
            is_gateway_enabled,
        )

        if not is_gateway_enabled():
            return await callback()

        runtime = get_gateway_runtime()
        binding = (
            runtime.binding_for_client(client) if is_bindable_client(client) else None
        )
        spec = getattr(self, "_gateway_spec", None)
        account = (
            binding.spec.account_name
            if binding is not None
            else (
                spec.account_name
                if spec is not None
                else getattr(self, "_account", None)
            )
        )
        if not account:
            return await callback()

        attempted = False

        async def submit():
            nonlocal attempted
            attempted = True
            return await callback()

        if binding is not None:
            try:
                return await binding.execute_write(
                    submit, allow_retry=False, max_attempts=1
                )
            except (ConnectionError, OSError):
                if attempted:
                    raise
                # 失效绑定尚未提交 RPC，转到共用账号锁下尝试发送。
        return await runtime.rate_limiter.execute_unbound(
            account, submit, allow_retry=False, max_attempts=1
        )

    async def request_callback_answer(
        self,
        client: Client,
        chat_id: Union[int, str],
        message_id: int,
        callback_data: Union[str, bytes],
        **kwargs,
    ):
        timeout = kwargs.pop(
            "timeout",
            read_positive_float_env("TG_SIGNER_CALLBACK_TIMEOUT", 5.0, 1.0),
        )
        max_retries = read_positive_int_env("TG_SIGNER_CALLBACK_MAX_RETRIES", 2, 1)
        from tg_signer.core.gateway.runtime import is_gateway_enabled
        from tg_signer.core.operation_receipts import (
            ReplaySideEffectBlockedError,
            current_operation,
            mark_operation_attempted,
        )

        if current_operation.get() is not None or is_gateway_enabled():
            max_retries = 1
        if hasattr(self, "context"):
            self.context.last_callback_unconfirmed = False

        async def _request_callback_answer():
            mark_operation_attempted()
            return await client.request_callback_answer(
                chat_id,
                message_id,
                callback_data=callback_data,
                timeout=int(timeout),
                **kwargs,
            )

        for attempt in range(1, max_retries + 1):
            try:
                answer = await self._execute_callback_write(
                    client, _request_callback_answer
                )
                callback_message = self._normalize_log_text(
                    getattr(answer, "message", None), 220
                )
                callback_url = self._normalize_log_text(
                    getattr(answer, "url", None), 220
                )
                if hasattr(self, "context"):
                    self.context.last_callback_answer = callback_message or None
                    self.context.last_callback_unconfirmed = False
                self.log("点击完成")
                if callback_message:
                    self.log(f"收到回复（按钮提示）：{callback_message}")
                if callback_url:
                    self.log(f"按钮回调跳转：{callback_url}")
                return answer
            except (FloodWaitActiveError, ReplaySideEffectBlockedError):
                raise
            except errors.FloodWait as e:
                wait_seconds = max(int(getattr(e, "value", 1) or 1), 1)
                if wait_seconds > FLOOD_WAIT_RETRY_MAX_SECONDS:
                    self.log(
                        f"触发长时 FloodWait ({wait_seconds}s > {FLOOD_WAIT_RETRY_MAX_SECONDS}s)，放弃重试以避免阻塞调度",
                        level="WARNING",
                    )
                    # 上抛而非返回 None：让 runner 走失败历史与 FloodWait 冷却登记，
                    # 否则本次运行会被记为成功而实际上并未点击成功。
                    raise
                self.log(
                    f"触发 FloodWait，{wait_seconds}s 后重试 ({attempt}/{max_retries})",
                    level="WARNING",
                )
                if attempt >= max_retries:
                    self.log(e, level="ERROR")
                    return None
                await asyncio.sleep(wait_seconds)
            except (TimeoutError, asyncio.TimeoutError):
                # MTProto 请求已成功由底层 socket 发出，但 Bot 未调用 answerCallbackQuery
                if attempt < max_retries:
                    self.log(
                        f"按钮回调暂未响应，1s 后重试确认 ({attempt}/{max_retries})",
                        level="WARNING",
                    )
                    await asyncio.sleep(1.0)
                else:
                    self.log(
                        "按钮回调在预期时间内未收到 API 显式应答（Bot 通常以发送新消息或编辑方式响应），点击请求已发出",
                        level="INFO",
                    )
                    if hasattr(self, "context"):
                        self.context.last_callback_unconfirmed = True
                    return None
            except (ConnectionError, OSError) as e:
                self.log(
                    f"网络连接异常，尝试重连 ({attempt}/{max_retries}): {e}",
                    level="WARNING",
                )
                if attempt >= max_retries:
                    self.log(e, level="ERROR")
                    return None
                try:
                    await self._ensure_app_ready()
                except Exception as reconnect_exc:
                    self.log(
                        f"按钮回调重连失败: {type(reconnect_exc).__name__}: {reconnect_exc}",
                        level="WARNING",
                    )
                await asyncio.sleep(1.0)
            except errors.BadRequest as e:
                if _is_callback_data_invalid(e):
                    self.log(
                        "Telegram 返回 DATA_INVALID，按钮点击结果无法由 callback API 确认，将改用后续消息判断",
                        level="WARNING",
                    )
                    if hasattr(self, "context"):
                        self.context.last_callback_unconfirmed = True
                    return None
                if _is_callback_confirmation_unavailable(e):
                    self.log(
                        f"Telegram 无法确认按钮回调({type(e).__name__})，将改用后续消息判断",
                        level="WARNING",
                    )
                    if hasattr(self, "context"):
                        self.context.last_callback_unconfirmed = True
                    return None
                self.log(e, level="ERROR")
                return None
            except Exception as e:
                self.log(f"按钮回调发生未知异常: {e}", level="ERROR")
                return None
        return None

    async def schedule_messages(
        self,
        chat_id: Union[int, str],
        text: str,
        crontab: str = None,
        next_times: int = 1,
        random_seconds: int = 0,
    ):
        now = get_now()
        it = croniter(crontab, start_time=now)
        if self.user is None:
            await self.login(print_chat=False)
        results = []
        async with self.app:
            for n in range(next_times):
                next_dt: datetime = it.next(ret_type=datetime) + timedelta(
                    seconds=random.randint(0, random_seconds)
                )
                results.append({"at": next_dt.isoformat(), "text": text})
                await self._call_with_retry(
                    lambda _next_dt=next_dt: self.app.send_message(
                        chat_id,
                        text,
                        schedule_date=_next_dt,
                    ),
                    operation=f"计划发送消息到 {chat_id}",
                )
                await asyncio.sleep(0.1)
                print_to_user(f"已配置次数：{n + 1}")
        self.log(f"已配置定时发送消息，次数{next_times}")
        return results

    async def get_schedule_messages(self, chat_id):
        if self.user is None:
            await self.login(print_chat=False)
        async with self.app:
            messages = await self.app.get_scheduled_messages(chat_id)
            for message in messages:
                print_to_user(f"{message.date}: {message.text}")


UserSignerActionsMixin = SignerActionsMixin
