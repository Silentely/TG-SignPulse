"""UserSigner 判定/等待工具 Mixin（从 runtime.py 拆分）。

纯判定、状态标记、日志摘要与等待轮询助手；动作执行见 signer_actions.py。
方法经 self 解析，不依赖本模块之外的 Mixin 实现。
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from typing import Optional

from tg_signer.compat import (
    InlineKeyboardMarkup,
    Message,
    ReplyKeyboardMarkup,
    collect_clickable_buttons,
    matching_text_buttons,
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
    SendDiceAction,
    SendTextAction,
    SignChatV3,
)
from tg_signer.core.context import chat_scope_key
from tg_signer.core.flow_models import WaitEventNode
from tg_signer.core.plugins import PluginRegistry
from tg_signer.reply_settings import BotTerminalFailure, is_daily_terminal_failure

# 只去掉结果行首的常见 Emoji，保留引号等可能表示示例的标记。
_REPLY_DECORATION = re.compile(r"^[\s\u2600-\u27bf\ufe0f\U0001f300-\U0001faff]+")
_CHECKIN_SUCCESS_LINE = re.compile(
    r"""
    (?:
        (?:欢迎回来[!！,，]\s*)?
        (?:您|你)?(?:今日|今天|本日)?
        (?:
            (?:签到|打卡)\s*(?:成功|已(?:完成|登记|记录))
            | 已(?:经)?(?:签到(?:过了?|了)?|打卡(?:了)?|签过到|完成(?:今日|今天|本日)?(?:签到|打卡))
            | 签到过了
            | 每日成功出勤
            | 出席率\s*成功
            | 已登记(?:今日|今天|本日)出勤
        )
        (?:
            [\s!！。，,：:]*
            (?:
                (?:已?获得了?|收到的奖励\s*[：:])\s*(?:\+?\s*\d+\s*)?(?:积分|金币|硬币|经验|能量|点数)
                | \+\s*\d+\s*(?:积分|金币|硬币|经验|能量|点数)
                | (?:请)?(?:明天|明日)再来(?:签到|打卡|吧)?
                | (?:请勿|无需|不可|不能)重复签到
            )
        )?
        | (?:daily\s+)?check[- ]?in\s+(?:successful|succeeded|(?:(?:is|was|has\s+been)\s+)?(?:completed|recorded))
        | successful\s+check[- ]?in
        | (?:you\s+(?:have|are)\s+|you['’]ve\s+)?(?:(?:already|successfully)\s+)?checked\s+in
          (?:\s+successfully)?(?:\s+(?:for\s+)?today)?
        | (?:daily\s+)?attendance\s+(?:recorded|confirmed|marked\s+as\s+present)(?:\s+for\s+today)?
    )
    [\s.!！。]*
    """,
    re.IGNORECASE | re.VERBOSE,
)
_CHECKIN_INCOMPLETE_LINE = re.compile(
    r"^(?:(?:今日|今天)?(?:签到|打卡)\s*(?:失败|未完成|尚未完成|待验证)"
    r"|(?:请先|请完成)\s*验证"
    r"|(?:daily\s+)?check[- ]?in\s+(?:(?:is|was)\s+)?(?:failed|failure|pending|unsuccessful|not\b)"
    r"|you\s+(?:have\s+not|haven['’]t)\s+(?:completed\s+check[- ]?in|checked\s+in)"
    r"|(?:please\s+)?(?:complete\s+(?:the\s+)?verification|verify\s+first)\b)",
    re.IGNORECASE,
)
_CHECKIN_INSTRUCTION_HEADING = re.compile(
    r"(?:请|如果|若|当|例如|示例|验证后|成功后|please\b|if\b|when\b|example\b|"
    r"(?:complete|after)\s+(?:the\s+)?verification\b).*[:：]",
    re.IGNORECASE,
)


class SignerMatchersMixin:
    def _message_matches_chat_thread(self, message: Message, chat: SignChatV3) -> bool:
        if message is None:
            return False
        if chat.message_thread_id is None:
            return True
        msg_thread_id = getattr(message, "message_thread_id", None) or getattr(
            message, "reply_to_top_message_id", None
        )
        return msg_thread_id == chat.message_thread_id

    @staticmethod
    def _normalize_log_text(text: Optional[str], limit: int = 280) -> str:
        safe_limit = max(4, int(limit or 280))
        value = " / ".join(
            line.strip() for line in str(text or "").splitlines() if line.strip()
        )
        if len(value) > safe_limit:
            return value[: safe_limit - 3] + "..."
        return value

    def _describe_chat_run(self, chat: SignChatV3) -> str:
        if isinstance(chat, SignChatV3) and chat.has_ai_group_reply:
            return "开始执行含 AI 群聊回复的任务对象"
        parts = [f"开始执行任务对象: Chat ID={chat.chat_id}"]
        if chat.message_thread_id is not None:
            parts.append(f"话题ID={chat.message_thread_id}")
        if chat.name:
            parts.append(f"名称={self._normalize_log_text(chat.name, 60)}")
        if getattr(chat, "steps", None) is not None:
            parts.append(f"工作流步骤数={len(chat.steps)}")
        else:
            parts.append(f"动作数={len(chat.actions or [])}")
        return " | ".join(parts)

    def _describe_action(self, action: ActionT) -> str:
        if action is None:
            return "未知动作"
        if isinstance(action, SendTextAction):
            return f"发送文本消息：{self._normalize_log_text(action.text, 120)}"
        if isinstance(action, SendDiceAction):
            return f"发送骰子：{self._normalize_log_text(str(action.dice), 40)}"
        if isinstance(action, ClickKeyboardByTextAction):
            return f"点击文字按钮：{self._normalize_log_text(action.text, 80)}"
        if isinstance(action, ChooseOptionByImageAction):
            return "识图后点按钮"
        if isinstance(action, ReplyByCalculationProblemAction):
            return "识别计算题并发送答案"
        if isinstance(action, ReplyByImageRecognitionAction):
            return "识图后发送文本"
        if isinstance(action, ClickButtonByCalculationProblemAction):
            return "计算答案后点击按钮"
        if isinstance(action, (AiGroupReplyAction, JoinChatAction)):
            return action.action.desc
        if isinstance(action, KeywordNotifyAction):
            keywords = ", ".join(
                self._normalize_log_text(keyword, 24) for keyword in action.keywords[:3]
            )
            if len(action.keywords) > 3:
                keywords += ", ..."
            return f"关键词监听：{keywords or '未配置关键词'}"
        if isinstance(action, PluginAction):
            mode = action.mode
            plugin = PluginRegistry.get(action.plugin_name)
            if plugin and getattr(plugin, "mode", None) == "active":
                mode = "active"
            return f"自定义插件「{action.plugin_name}」({mode})"
        return str(action)

    def _current_action_step_label(self) -> str:
        index = getattr(self.context, "current_action_index", None)
        total = getattr(self.context, "current_action_total", None)
        if index and total:
            return f"第 {index}/{total} 步"
        if index:
            return f"第 {index} 步"
        return "当前步骤"

    def _set_current_action_context(
        self,
        index: int,
        total: int,
        action: ActionT,
    ) -> str:
        description = self._describe_action(action)
        self.context.current_action_index = index
        self.context.current_action_total = total
        self.context.current_action_description = description
        self.context.logged_action_message_markers.clear()
        return description

    def _clear_current_action_context(self) -> None:
        self.context.current_action_index = None
        self.context.current_action_total = None
        self.context.current_action_description = ""
        self.context.logged_action_message_markers.clear()

    def _log_received_target_message(
        self,
        message: Optional[Message],
        *,
        prefix: Optional[str] = None,
        allow_duplicate: bool = False,
    ) -> None:
        if message is None:
            return

        marker = self._message_state_marker(message)
        if not allow_duplicate:
            markers = getattr(self.context, "logged_action_message_markers", None)
            if markers is not None:
                if marker in markers:
                    return
                markers.add(marker)

        summary = self._summarize_target_message(message)
        if not summary:
            return

        if prefix is None:
            if getattr(message, "photo", None):
                prefix = "收到图片"
            elif getattr(message, "text", None) or getattr(message, "caption", None):
                prefix = "收到回复"
            else:
                prefix = "收到任务对象消息"
        self.log(f"{prefix}：{summary}")

    def _summarize_target_message(self, message: Optional[Message]) -> str:
        if message is None:
            return ""
        chat_id = getattr(getattr(message, "chat", None), "id", None)
        chats = getattr(self.context, "sign_chats", {}).get(chat_id, ())
        if any(
            isinstance(chat, SignChatV3) and chat.has_ai_group_reply for chat in chats
        ):
            return ""

        parts: list[str] = []
        text = self._normalize_log_text(
            getattr(message, "text", None) or getattr(message, "caption", None)
        )
        if text:
            parts.append(text)
        elif getattr(message, "photo", None):
            parts.append("[图片消息]")
        elif getattr(message, "media", None):
            parts.append(f"[{getattr(message.media, 'value', 'media')}]")

        reply_markup = getattr(message, "reply_markup", None)
        button_texts: list[str] = []
        if isinstance(reply_markup, InlineKeyboardMarkup):
            for row in reply_markup.inline_keyboard:
                for button in row:
                    label = self._normalize_log_text(getattr(button, "text", None), 40)
                    if label:
                        button_texts.append(label)
        elif isinstance(reply_markup, ReplyKeyboardMarkup):
            for row in reply_markup.keyboard:
                for button in row:
                    raw_text = (
                        button
                        if isinstance(button, str)
                        else getattr(button, "text", "")
                    )
                    label = self._normalize_log_text(raw_text, 40)
                    if label:
                        button_texts.append(label)

        if button_texts:
            preview = " | ".join(button_texts[:4])
            if len(button_texts) > 4:
                preview += " | ..."
            parts.append(f"按钮: {preview}")

        summary = " | ".join(part for part in parts if part).strip()
        if not summary:
            summary = f"message_id={getattr(message, 'id', '-')}"
        return summary

    def _log_target_message(
        self,
        message: Optional[Message],
        *,
        prefix: str = "任务对象消息",
        level: str = "INFO",
    ) -> None:
        summary = self._summarize_target_message(message)
        if summary:
            self.log(f"{prefix}: {summary}", level=level)

    def _reply_markup_marker(self, reply_markup):
        if isinstance(reply_markup, InlineKeyboardMarkup):
            return (
                "inline",
                tuple(
                    tuple(getattr(button, "text", "") for button in row)
                    for row in reply_markup.inline_keyboard
                ),
            )
        if isinstance(reply_markup, ReplyKeyboardMarkup):
            return (
                "reply",
                tuple(
                    tuple(
                        button
                        if isinstance(button, str)
                        else getattr(button, "text", "")
                        for button in row
                    )
                    for row in reply_markup.keyboard
                ),
            )
        return None

    def _message_state_marker(self, message: Message):
        return (
            getattr(message, "id", None),
            getattr(message, "text", None),
            getattr(message, "caption", None),
            getattr(message, "edit_date", None),
            self._reply_markup_marker(getattr(message, "reply_markup", None)),
        )

    async def _chat_state_snapshot(
        self,
        chat: SignChatV3,
        *,
        history_limit: int,
    ) -> dict[int, tuple]:
        state: dict[int, tuple] = {}
        messages_dict = (
            self.context.chat_messages.get(
                chat_scope_key(chat.chat_id, chat.message_thread_id)
            )
            or {}
        )
        for message in messages_dict.values():
            if not self._message_matches_chat_thread(message, chat):
                continue
            state[message.id] = self._message_state_marker(message)

        try:
            async for message in self.app.get_chat_history(
                chat.chat_id,
                limit=history_limit,
            ):
                if not self._message_matches_chat_thread(message, chat):
                    continue
                state[message.id] = self._message_state_marker(message)
        except Exception as e:
            self.log(f"点击前消息状态快照失败: {e}", level="WARNING")
        return state

    async def _wait_for_chat_advance(
        self,
        chat: SignChatV3,
        before_state: dict[int, tuple],
        *,
        history_limit: int,
        timeout: float,
    ) -> bool:
        deadline = time.perf_counter() + max(timeout, 0.5)
        while time.perf_counter() < deadline:
            await asyncio.sleep(0.25)
            current_state = await self._chat_state_snapshot(
                chat,
                history_limit=history_limit,
            )
            for message_id, marker in current_state.items():
                if before_state.get(message_id) != marker:
                    return True
        return False

    def _message_has_button_text(
        self,
        message: Message,
        text: str,
        *,
        exact: bool = False,
        button_index: int | None = None,
    ) -> bool:
        matches = matching_text_buttons(
            message, text, exact=exact, button_index=button_index
        )
        return len(matches) == 1 if exact else bool(matches)

    def _resolve_message_thread_id(self, message: Message) -> Optional[int]:
        return getattr(message, "message_thread_id", None) or getattr(
            message, "reply_to_top_message_id", None
        )

    def _message_supports_next_action(self, action: ActionT, message: Message) -> bool:
        if message is None:
            return False
        reply_markup = getattr(message, "reply_markup", None)
        if isinstance(action, ClickKeyboardByTextAction):
            return self._message_has_button_text(
                message,
                action.text,
                exact=action.match_mode == "exact",
                button_index=action.button_index,
            )
        if isinstance(action, ChooseOptionByImageAction):
            return bool(message.photo and collect_clickable_buttons(message))
        if isinstance(action, ReplyByCalculationProblemAction):
            return bool(message.text or message.caption)
        if isinstance(action, ReplyByImageRecognitionAction):
            return bool(message.photo)
        if isinstance(action, ClickButtonByCalculationProblemAction):
            return bool((message.text or message.caption) and reply_markup)
        return False

    async def _chat_has_action_candidate(
        self,
        chat: SignChatV3,
        action: ActionT,
        *,
        history_limit: int,
    ) -> bool:
        messages_dict = (
            self.context.chat_messages.get(
                chat_scope_key(chat.chat_id, chat.message_thread_id)
            )
            or {}
        )
        for message in reversed(list(messages_dict.values())):
            if self._message_matches_chat_thread(message, chat) and (
                self._message_supports_next_action(action, message)
            ):
                return True

        try:
            async for message in self.app.get_chat_history(
                chat.chat_id,
                limit=history_limit,
            ):
                if self._message_matches_chat_thread(message, chat) and (
                    self._message_supports_next_action(action, message)
                ):
                    return True
        except Exception as e:
            self.log(f"下一步动作候选消息检查失败: {e}", level="WARNING")
        return False

    async def _wait_for_next_action_candidate(
        self,
        chat: SignChatV3,
        next_action: ActionT,
        before_state: dict[int, tuple],
        *,
        history_limit: int,
        timeout: float,
    ) -> bool:
        deadline = time.perf_counter() + max(timeout, 0.5)
        while time.perf_counter() < deadline:
            await asyncio.sleep(0.3)
            current_state = await self._chat_state_snapshot(
                chat,
                history_limit=history_limit,
            )
            changed_ids = {
                message_id
                for message_id, marker in current_state.items()
                if before_state.get(message_id) != marker
            }

            messages_dict = (
                self.context.chat_messages.get(
                    chat_scope_key(chat.chat_id, chat.message_thread_id)
                )
                or {}
            )
            for message in messages_dict.values():
                if (
                    self._message_matches_chat_thread(message, chat)
                    and getattr(message, "id", None) in changed_ids
                    and self._message_supports_next_action(next_action, message)
                ):
                    return True

            try:
                async for message in self.app.get_chat_history(
                    chat.chat_id,
                    limit=history_limit,
                ):
                    if (
                        self._message_matches_chat_thread(message, chat)
                        and getattr(message, "id", None) in changed_ids
                        and self._message_supports_next_action(next_action, message)
                    ):
                        return True
            except Exception as e:
                self.log(f"下一步动作候选消息检查失败: {e}", level="WARNING")
        return False

    def _raise_if_daily_terminal_failure(self, message: Message) -> None:
        sender = getattr(message, "from_user", None)
        if getattr(message, "outgoing", False) or (
            sender is not None and not getattr(sender, "is_bot", False)
        ):
            return
        text = "\n".join(
            str(value)
            for value in (
                getattr(message, "text", None),
                getattr(message, "caption", None),
            )
            if value
        )
        if is_daily_terminal_failure(text):
            self._log_received_target_message(message, prefix="收到回复")
            raise BotTerminalFailure(text)

    def _text_has_terminal_success_text(self, text: Optional[str]) -> bool:
        normalized = str(text or "").strip()
        if not normalized or is_daily_terminal_failure(normalized):
            return False

        confirmed = False
        example_follows = False
        for line in normalized.splitlines():
            line = _REPLY_DECORATION.sub("", line.strip()).strip()
            if not line:
                continue
            if _CHECKIN_INSTRUCTION_HEADING.fullmatch(line):
                confirmed = False
                example_follows = True
                continue
            if _CHECKIN_INCOMPLETE_LINE.match(line):
                confirmed = False
            elif not example_follows and _CHECKIN_SUCCESS_LINE.fullmatch(line):
                confirmed = True
            example_follows = False
        return confirmed

    def _callback_text_has_terminal_success_text(self, text: Optional[str]) -> bool:
        return self._text_has_terminal_success_text(text)

    def _message_has_terminal_success_text(self, message: Message) -> bool:
        text = "\n".join(
            item
            for item in [
                getattr(message, "text", None),
                getattr(message, "caption", None),
            ]
            if item
        )
        return self._text_has_terminal_success_text(text)

    def _message_is_actionable_target(
        self,
        message: Optional[Message],
        action: Optional[ActionT] = None,
    ) -> bool:
        """当前步骤是否应处理该消息。

        跳过已终态成功文案（避免重复点击签到），但允许点击该成功消息上
        与当前导航动作匹配的按钮；同时跳过群聊中非 bot 用户消息。
        from_user 为空（频道帖等）仍允许处理。
        """
        if message is None:
            return False
        if isinstance(action, PluginAction):
            plugin = PluginRegistry.get(action.plugin_name)
            if getattr(plugin, "output_contract", None) == "reply_classification":
                from_user = getattr(message, "from_user", None)
                return from_user is None or bool(getattr(from_user, "is_bot", False))
        if self._message_has_terminal_success_text(message):
            if not isinstance(action, ClickKeyboardByTextAction):
                return False
            if not self._message_has_button_text(
                message,
                action.text,
                exact=action.match_mode == "exact",
                button_index=action.button_index,
            ):
                return False
        from_user = getattr(message, "from_user", None)
        if from_user is not None and not getattr(from_user, "is_bot", False):
            return False
        return True

    def _post_send_terminal_timeout(self) -> float:
        """发送文本/骰子后等待 bot 终态回复的秒数；0 表示不等待。"""
        raw = os.getenv("SIGN_TASK_POST_SEND_TERMINAL_TIMEOUT")
        if raw is None or str(raw).strip() == "":
            return 3.0
        try:
            return max(float(raw), 0.0)
        except (TypeError, ValueError):
            return 3.0

    def _should_stop_flow_after_action(
        self,
        *,
        action: Optional[ActionT] = None,
        next_action: Optional[ActionT] = None,
    ) -> bool:
        """判断是否应在当前动作完成后终止后续动作流程。

        - 若当前动作显式配置了 stop_flow_on_terminal=True，则允许终止流程；
        - 若没有后续动作（next_action is None），则当前已是最后一步，允许标记终态收尾；
        - 若存在后续动作（next_action is not None）且未显式配置 stop_flow_on_terminal=True，
          则默认继续执行后续动作，不应中断编排流水线。
        """
        if getattr(action, "stop_flow_on_terminal", False):
            return True
        if next_action is None:
            return True
        return False

    async def _maybe_stop_after_send(
        self,
        chat: SignChatV3,
        *,
        before_state: dict,
        history_limit: int,
        next_action: Optional[ActionT] = None,
        action: Optional[ActionT] = None,
    ) -> None:
        """发送后短等 bot 终态（已签到/签到成功），命中则视策略停止后续步骤。

        before_state 必须在 send 之前快照；仅认发送后的消息变更，不会把未变更的历史成功当完成。
        """
        # 图片题由下一步立即处理，避免发送后额外等待挤占机器人答题期限。
        if isinstance(
            next_action, (ChooseOptionByImageAction, ReplyByImageRecognitionAction)
        ):
            return
        timeout = self._post_send_terminal_timeout()
        if timeout <= 0:
            return
        if await self._wait_for_terminal_success(
            chat,
            before_state,
            history_limit=history_limit,
            timeout=timeout,
        ):
            if not self._should_stop_flow_after_action(
                action=action, next_action=next_action
            ):
                reason = (self.context.stop_reason or "").strip()
                self.log(
                    "发送后检测到步骤成功响应"
                    + (f": {reason}" if reason else "")
                    + "，继续执行后续动作"
                )
                self.context.stop_after_current_action = False
                return

            self.context.stop_after_current_action = True
            reason = (self.context.stop_reason or "").strip()
            self.log(
                "发送后检测到任务完成响应，将停止后续动作"
                + (f": {reason}" if reason else "")
            )

    async def _wait_for_terminal_success(
        self,
        chat: SignChatV3,
        before_state: dict[int, tuple],
        *,
        history_limit: int,
        timeout: float,
    ) -> bool:
        deadline = time.perf_counter() + max(timeout, 0.5)
        while time.perf_counter() < deadline:
            await asyncio.sleep(0.3)
            current_state = await self._chat_state_snapshot(
                chat,
                history_limit=history_limit,
            )
            changed_ids = {
                message_id
                for message_id, marker in current_state.items()
                if before_state.get(message_id) != marker
            }

            messages_dict = (
                self.context.chat_messages.get(
                    chat_scope_key(chat.chat_id, chat.message_thread_id)
                )
                or {}
            )
            for message in messages_dict.values():
                if (
                    self._message_matches_chat_thread(message, chat)
                    and getattr(message, "id", None) in changed_ids
                ):
                    self._raise_if_daily_terminal_failure(message)
                if (
                    self._message_matches_chat_thread(message, chat)
                    and getattr(message, "id", None) in changed_ids
                    and self._message_has_terminal_success_text(message)
                ):
                    self.context.stop_reason = self._summarize_target_message(message)
                    self._log_received_target_message(message, prefix="收到回复")
                    return True

            try:
                async for message in self.app.get_chat_history(
                    chat.chat_id,
                    limit=history_limit,
                ):
                    if (
                        self._message_matches_chat_thread(message, chat)
                        and getattr(message, "id", None) in changed_ids
                    ):
                        self._raise_if_daily_terminal_failure(message)
                    if (
                        self._message_matches_chat_thread(message, chat)
                        and getattr(message, "id", None) in changed_ids
                        and self._message_has_terminal_success_text(message)
                    ):
                        self.context.stop_reason = self._summarize_target_message(
                            message
                        )
                        self._log_received_target_message(message, prefix="收到回复")
                        return True
            except Exception as e:
                if getattr(e, "non_retryable", False):
                    raise
                self.log(f"最终成功消息检查失败: {e}", level="WARNING")
        return False

    async def _handle_post_click_followup(
        self,
        chat: SignChatV3,
        *,
        action_text: str,
        next_action: Optional[ActionT],
        before_click_state: dict[int, tuple],
        history_limit: int,
        timeout: float,
        action: Optional[ActionT] = None,
    ) -> str:
        callback_text = (self.context.last_callback_answer or "").strip()
        if (
            callback_text
            and isinstance(next_action, WaitEventNode)
            and next_action.metadata.get("action_node_id")
        ):
            # 关联的回复确认节点会用配置的规则判定这次回调。
            return "next"
        if self._callback_text_has_terminal_success_text(callback_text):
            if not self._should_stop_flow_after_action(
                action=action, next_action=next_action
            ):
                self.log(
                    f"按钮「{action_text}」回调提示表明当前步骤完成: {callback_text}，继续后续动作"
                )
                return "next"
            self.context.stop_after_current_action = True
            self.context.stop_reason = callback_text
            self.log(
                f"按钮「{action_text}」回调提示表明任务已完成，将跳过后续动作: {callback_text}"
            )
            return "success"

        if await self._wait_for_terminal_success(
            chat,
            before_click_state,
            history_limit=history_limit,
            timeout=timeout,
        ):
            if not self._should_stop_flow_after_action(
                action=action, next_action=next_action
            ):
                self.log(
                    f"按钮「{action_text}」后已检测到当前步骤完成响应，继续后续动作"
                )
                return "next"
            self.context.stop_after_current_action = True
            self.log(f"按钮「{action_text}」后已检测到任务完成响应，将跳过后续动作")
            return "success"

        if next_action is not None and await self._wait_for_next_action_candidate(
            chat,
            next_action,
            before_click_state,
            history_limit=history_limit,
            timeout=timeout,
        ):
            self.log(f"按钮「{action_text}」后已检测到下一步动作可执行，继续流程")
            return "next"

        return "none"
