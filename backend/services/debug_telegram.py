"""在账号锁内执行一张动作卡片，并观察该目标会话的消息修订。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
from time import monotonic, time

from backend.core.config import get_settings
from backend.infrastructure.persistence.debug_sessions import DebugConflict
from backend.services.debug_actions import (
    DELAY_ACTION,
    action_kind,
    compile_card,
    matches_patterns,
)
from backend.services.sign_task_backend import BackendUserSigner
from backend.services.sign_task_runner import _runner_resolve_credentials
from backend.utils.account_locks import acquire_account_lock_with_timeout
from backend.utils.tg_session import get_account_storage_id
from tg_signer.compat import collect_clickable_buttons, errors, matching_text_buttons
from tg_signer.config import SupportAction
from tg_signer.context_vars import interactive_debug, task_retry_count_var
from tg_signer.core.context import chat_scope_key
from tg_signer.core.flow_adapter import TelegramNodeExecutor
from tg_signer.core.flow_context import ScopedFlowContext
from tg_signer.core.flow_event_bus import (
    TelegramMessageEvent,
    snapshot_inline_buttons,
    snapshot_text_links,
)
from tg_signer.core.flow_models import NodeStatus, StepOutcome
from tg_signer.core.flow_side_effects import wrap_executor_with_side_effect_guard
from tg_signer.core.gateway.rate_limit import FloodWaitActiveError
from tg_signer.core.gateway.runtime import get_gateway_runtime
from tg_signer.core.join_chat import execute_join_chat
from tg_signer.core.operation_receipts import (
    UnknownOperationResult,
    mark_operation_attempted,
)
from tg_signer.flow_delay import sample_delay_seconds
from tg_signer.reply_settings import is_daily_terminal_failure
from tg_signer.semantic.action_policy import (
    evaluate_reply_assist,
    resolve_action_semantic_policy,
)

HISTORY_LIMIT = 20
POLL_INTERVAL = 0.4
REPLY_PREVIEW_SECONDS = 2.0
TEXT_URL = re.compile(r"https?://[^\s<>]+|(?<![\w/])t\.me/[^\s<>]+", re.IGNORECASE)

AI_METHODS = {
    SupportAction.CHOOSE_OPTION_BY_IMAGE: "_choose_option_by_image",
    SupportAction.REPLY_BY_CALCULATION_PROBLEM: "_reply_by_calculation_problem",
    SupportAction.REPLY_BY_IMAGE_RECOGNITION: "_reply_by_image_recognition",
    SupportAction.CLICK_BUTTON_BY_CALCULATION_PROBLEM: "_click_button_by_calculation_problem",
    SupportAction.REPLY_BY_POETRY: "_reply_by_poetry",
}
INTERACTIVE_ACTIONS = {SupportAction.CLICK_KEYBOARD_BY_TEXT, *AI_METHODS}
REPLY_BUTTON_ACTIONS = (
    "request_contact",
    "request_location",
    "request_poll",
    "request_users",
    "request_chat",
    "request_managed_bot",
    "web_app",
)


def _text(message):
    return str(
        getattr(message, "text", None) or getattr(message, "caption", None) or ""
    )


def _message_contents(message, buttons):
    text = _text(message)
    buttons = [
        {"text": label, "url": getattr(button, "url", None)}
        for _, button, label in buttons
    ]
    links = dict.fromkeys(
        [
            *snapshot_text_links(message),
            *(
                match.group().rstrip(".,，。;；)）")
                for match in TEXT_URL.finditer(text)
            ),
            *(button["url"] for button in buttons if button["url"]),
        ]
    )
    return {
        "message_id": message.id,
        "text": text,
        "buttons": buttons,
        "links": list(links),
    }


def _revision(message, contents=None):
    if contents is None:
        contents = _message_contents(message, collect_clickable_buttons(message))
    # 回调 payload 参与版本判定，但不会随检查点或 API 返回。
    revision = json.dumps(
        [
            contents,
            snapshot_inline_buttons(message),
            getattr(message, "edit_date", None),
        ],
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(revision.encode()).hexdigest()


def _selection_revision(message, contents=None):
    # 保留键盘行结构、回调值及其类型。回复键盘的请求按钮与普通文本按钮也须区分。
    markup = getattr(message, "reply_markup", None)
    inline = getattr(markup, "inline_keyboard", None)
    keyboard = inline if inline is not None else getattr(markup, "keyboard", None)
    fields = ("callback_data",) if inline is not None else REPLY_BUTTON_ACTIONS
    identity = [
        [
            [
                (type(value).__name__, value)
                for value in (getattr(button, field, None) for field in fields)
            ]
            for button in row
        ]
        for row in (keyboard or ())
    ]
    snapshot = json.dumps(
        [_revision(message, contents), inline is not None, identity],
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(snapshot.encode()).hexdigest()


def _selectable_button(kind, button):
    if kind == "inline":
        return (
            not getattr(button, "url", None)
            and getattr(button, "callback_data", None) is not None
        )
    return not any(getattr(button, field, None) for field in REPLY_BUTTON_ACTIONS)


def _summary(message):
    buttons = collect_clickable_buttons(message)
    contents = _message_contents(message, buttons)
    selectable = [
        index
        for index, (kind, button, _) in enumerate(buttons)
        if _selectable_button(kind, button)
    ]
    if selectable:
        contents["revision"] = _selection_revision(message, contents)
        for index in selectable:
            contents["buttons"][index]["index"] = index
    return contents


def _watermarks(history):
    return {
        "max_id": max((message.id for message in history), default=0),
        "revisions": {str(message.id): _revision(message) for message in history},
    }


def _changed(message, boundary):
    if message.id > boundary["max_id"]:
        return True
    previous = boundary["revisions"].get(str(message.id))
    return previous is not None and previous != _revision(message)


def _incoming(message):
    sender = getattr(message, "from_user", None)
    return not getattr(message, "outgoing", False) and (
        sender is None or getattr(sender, "is_bot", False)
    )


class DebugSigner(BackendUserSigner):
    """复用动作匹配及 AI 动作，所有写入统一走单次 RPC。"""

    button_source: tuple[int, str | None, int | None] | None = None

    def log(self, msg, level="INFO", **kwargs):
        # 调试回复和动作内容只经鉴权的会话结果返回。
        return None

    def ensure_ai_cfg(self):
        from tg_signer.ai_tools import OpenAIConfigManager

        config = OpenAIConfigManager(self.workdir).load_config()
        if not config:
            raise RuntimeError("调试 AI 动作需要现有的 AI 配置")
        return config

    async def _request(self, callback, *, write=False):
        runtime = get_gateway_runtime()
        binding = await runtime.ensure_binding(self.app, self._gateway_spec)

        async def attempt():
            try:
                return await callback()
            except errors.Flood as exc:
                # 420 也包含 SlowmodeWait 等子类，统一登记账号冷却。
                if isinstance(exc, errors.FloodWait):
                    raise
                raise errors.FloodWait(value=max(1, int(exc.value or 1))) from None

        if binding is not None:
            execute = binding.execute_write if write else binding.execute_read
            return await execute(attempt, allow_retry=False)
        return await runtime.rate_limiter.execute(
            self._account, attempt, allow_retry=False
        )

    async def _write(self, callback):
        async def perform():
            if self.writes:
                self.ensure_claim()
            mark_operation_attempted()
            return await callback()

        try:
            value = await self._request(perform, write=True)
        except FloodWaitActiveError as exc:
            if self.writes:
                raise UnknownOperationResult("部分写入可能已经生效") from None
            self.retry_after = exc.value
            raise
        except Exception:
            # 不把 SDK 的 RPC 参数或邀请链接写入调试台账。
            raise RuntimeError("Telegram 写入失败或未确认") from None
        self.writes += 1
        return value

    async def send_message(self, chat_id, text, delete_after=None, **kwargs):
        return await self._send(lambda: self.app.send_message(chat_id, text, **kwargs))

    async def _send(self, callback):
        message = await self._write(callback)
        self.sent_id = getattr(message, "id", None)
        if not self.sent_id:
            raise UnknownOperationResult("Telegram 未返回可确认的消息 ID")
        return message

    async def _click_inline_button(self, message, button):
        data = getattr(button, "callback_data", None)
        if data is None:
            self.action_error = "该按钮没有 Telegram 回调，链接可在回复中查看"
            if self.writes:
                raise UnknownOperationResult("交互动作只完成了部分写入")
            return False
        answer = await self._write(
            lambda: self.app.request_callback_answer(
                message.chat.id, message.id, callback_data=data, timeout=5
            )
        )
        if answer is None or answer is False:
            raise UnknownOperationResult("Telegram 未确认按钮回调")
        self.context.last_callback_answer = getattr(answer, "message", None)
        self.callback_url = getattr(answer, "url", None)
        return True

    async def history(self, chat_id):
        async def collect():
            return [
                message
                async for message in self.app.get_chat_history(
                    chat_id, limit=HISTORY_LIMIT
                )
                if getattr(getattr(message, "chat", None), "id", None) == chat_id
                and getattr(message, "id", None)
                and not getattr(message, "empty", False)
            ]

        try:
            return await self._request(collect)
        except errors.PeerIdInvalid:

            async def warm_peer():
                if self.target_username:
                    target = await self.app.get_chat(f"@{self.target_username}")
                    if target.id != chat_id:
                        raise ValueError("用户名已不再属于指定目标会话")
                else:
                    async for dialog in self.app.get_dialogs(limit=100):
                        if dialog.chat.id == chat_id:
                            return

            await self._request(warm_peer)
            return await self._request(collect)

    async def wait_for(self, chat, action, timeout=None, *, next_action=None):
        try:
            if action.action == SupportAction.SEND_TEXT:
                return await self.send_message(chat.chat_id, action.text)
            if action.action == SupportAction.SEND_DICE:
                return await self._send(
                    lambda: self.app.send_dice(chat.chat_id, action.dice)
                )
            if action.action == SupportAction.JOIN_CHAT:
                return await execute_join_chat(self, action)
            return await self._react(chat, action, timeout)
        except FloodWaitActiveError as exc:
            self.retry_after = exc.value
            return False

    async def _react(self, chat, action, timeout):
        if self.button_source is not None:
            return await self._click_selected_button(chat, action)
        deadline = monotonic() + (timeout if timeout is not None else 30)
        candidates = self.candidates
        seen = set()
        scope = chat_scope_key(chat.chat_id, chat.message_thread_id)
        exact = (
            action.action == SupportAction.CLICK_KEYBOARD_BY_TEXT
            and action.match_mode == "exact"
        )
        while True:
            eligible = candidates
            if exact:
                eligible = [
                    message
                    for message in candidates
                    if self._message_is_actionable_target(message, action)
                    for _ in matching_text_buttons(
                        message,
                        action.text,
                        exact=True,
                        button_index=action.button_index,
                    )
                ]
                if len(eligible) > 1:
                    self.action_error = "存在多个同名按钮，无法确定点击目标"
                    return False
            for message in eligible:
                revision = _revision(message)
                if revision in seen or not self._message_is_actionable_target(
                    message, action
                ):
                    continue
                seen.add(revision)
                if action.action == SupportAction.CLICK_KEYBOARD_BY_TEXT:
                    ok, matched = await self._click_keyboard_by_text_result(
                        action, message, log_not_found=False
                    )
                    if not matched:
                        continue
                else:
                    ok = await getattr(self, AI_METHODS[action.action])(action, message)
                    if not ok and not self.writes:
                        continue
                if ok:
                    return True
                if self.writes:
                    raise UnknownOperationResult("交互动作只完成了部分写入")
                self.candidates = candidates
                return False
            remaining = deadline - monotonic()
            if remaining <= 0:
                self.action_error = "没有与当前动作匹配的机器人消息或按钮"
                return False
            await asyncio.sleep(min(POLL_INTERVAL, remaining))
            history = await self.history(chat.chat_id)
            candidates = [
                message
                for message in history
                if _incoming(message) and _changed(message, self.action_boundary)
            ]
            self.context.chat_messages[scope].update(
                (message.id, message) for message in reversed(candidates)
            )

    async def _click_selected_button(self, chat, action):
        message_id, revision, index = self.button_source
        if revision is None or index is None:
            self.action_error = "旧的按钮选择缺少消息版本或位置，请重新选取"
            self.action_error_code = "DEBUG_BUTTON_RESELECT_REQUIRED"
            return False

        # 在任何动作延时之后重新读菜单。版本不匹配时不搜索其他消息或按钮。
        history = [
            message
            for message in await self.history(chat.chat_id)
            if _incoming(message)
        ]
        message = next(
            (message for message in history if message.id == message_id), None
        )
        if message is not None and _selection_revision(message) == revision:
            buttons = collect_clickable_buttons(message)
            if 0 <= index < len(buttons):
                kind, button, label = buttons[index]
                if label == action.text and _selectable_button(kind, button):
                    if kind == "inline":
                        return await self._click_inline_button(message, button)
                    await self.send_message(chat.chat_id, label)
                    return True

        # 保留本步已收集的回复，同时显示复查时收到的新消息与菜单修订。
        candidates = {
            candidate.id: candidate
            for candidate in self.candidates
            if candidate.id != message_id
        }
        candidates.update(
            (candidate.id, candidate)
            for candidate in history
            if candidate.id == message_id
            or candidate.id in candidates
            or _changed(candidate, self.action_boundary)
        )
        self.candidates = [
            candidates[candidate_id]
            for candidate_id in sorted(candidates, reverse=True)
        ]
        self.action_error = "所选消息或按钮已变化或不可读取，请重新选取按钮"
        self.action_error_code = "DEBUG_BUTTON_RESELECT_REQUIRED"
        return False


def _reply_outcome(text, wait, *, reply_received):
    if is_daily_terminal_failure(text) or (
        wait and matches_patterns(text, wait.failure_patterns)
    ):
        return "failed"
    if wait and wait.success_patterns:
        return "success" if matches_patterns(text, wait.success_patterns) else None
    return "success" if reply_received else None


async def _observe(signer, chat_id, pending, wait, flow):
    """同一步内等回复。观察超时可以继续查询原窗口。"""
    deadline = monotonic() + (wait.timeout_seconds if wait else REPLY_PREVIEW_SECONDS)
    replies = {}
    decisive_reply = None
    evaluated = set()
    callback_text = pending.get("callback_text")
    callback_url = pending.get("callback_url")
    sent_id = pending.get("sent_id")
    boundary = pending["boundary"]
    observed = pending.get("observed")
    callback_status = (
        None
        if observed
        else _reply_outcome(
            callback_text or "",
            wait,
            reply_received=bool(callback_text or callback_url),
        )
    )
    while True:
        history = await signer.history(chat_id)
        reply_status = None
        for message in reversed(history):
            if (
                not _incoming(message)
                or not _changed(message, boundary)
                or (observed and not _changed(message, observed))
            ):
                continue
            if (
                sent_id
                and message.id < sent_id
                and str(message.id) not in boundary["revisions"]
            ):
                continue
            if sent_id and getattr(message, "reply_to_message_id", None) not in (
                None,
                sent_id,
            ):
                continue
            replies[message.id] = _summary(message)
            # 首个明确结果确定状态后，仍收集本批回复供展示与下一步交互。
            if reply_status is not None:
                continue
            decision = _reply_outcome(_text(message), wait, reply_received=True)
            if decision is None and wait and monotonic() < deadline:
                revision = _revision(message)
                if revision not in evaluated:
                    evaluated.add(revision)
                    event = TelegramMessageEvent(
                        event_id="",
                        chat_id=chat_id,
                        message_thread_id=None,
                        message_id=message.id,
                        sender_id=None,
                        event_type="EDITED_MESSAGE"
                        if str(message.id) in boundary["revisions"]
                        else "NEW_MESSAGE",
                        text=_text(message),
                        occurred_at=time(),
                        button_snapshot=snapshot_inline_buttons(message),
                        text_links=snapshot_text_links(message),
                    )
                    disposition, _ = await evaluate_reply_assist(
                        wait,
                        flow,
                        event,
                        deadline=deadline,
                        log=signer.log,
                    )
                    if disposition in ("success", "failure"):
                        decision = "success" if disposition == "success" else "failed"
            if decision is not None:
                reply_status = decision
                decisive_reply = {"message_id": message.id, "text": _text(message)}
        status = reply_status or callback_status
        if callback_status == "failed":
            status = callback_status
            decisive_reply = {"message_id": None, "text": callback_text or ""}
        elif callback_status is not None and (
            decisive_reply is None or not decisive_reply["text"]
        ):
            decisive_reply = {"message_id": None, "text": callback_text or ""}
        if status or monotonic() >= deadline:
            break
        await asyncio.sleep(min(POLL_INTERVAL, max(0, deadline - monotonic())))

    return (
        status or ("failed" if wait else "success"),
        list(replies.values()),
        _watermarks(history),
        decisive_reply,
    )


async def _run_card(claim, signer, sink):
    action = claim.actions[claim.index]
    chat, node, wait = compile_card(claim.chat_id, action, claim.index)
    checkpoint = dict(claim.checkpoint)
    flow = ScopedFlowContext.from_dict(checkpoint.get("flow") or {})
    signer.context.last_received_text = flow.last_received_text
    signer.context.last_output = flow.last_output
    flow.account["name"] = claim.account_name
    flow.system["chat_id"] = claim.chat_id
    flow.system["run_id"] = claim.run_id
    if wait is not None:
        wait.id = f"{node.id}_wait"
    signer.sent_id = signer.callback_url = signer.retry_after = signer.action_error = (
        None
    )
    signer.action_error_code = None
    signer.writes = 0
    signer.target_username = claim.target_username
    signer.ensure_claim = sink.ensure_claim
    pending = checkpoint.get("pending")

    if not pending:
        history = await signer.history(chat.chat_id)
        boundary = _watermarks(history)
        signer.action_boundary = boundary
        previous = checkpoint.get("boundary")
        visible = set(checkpoint.get("visible_ids", []))
        signer.candidates = [
            message
            for message in history
            if _incoming(message)
            and (not previous or message.id in visible or _changed(message, previous))
        ]
        scope = chat_scope_key(chat.chat_id, chat.message_thread_id)
        signer.context.chat_messages[scope] = {
            message.id: message for message in reversed(signer.candidates)
        }
        if not previous and action.get("match_mode") != "exact":
            signer.candidates = signer.candidates[:1]
        if "source_message_id" in action:
            signer.button_source = (
                action["source_message_id"],
                action.get("source_message_revision"),
                action.get("source_button_index"),
            )
        executor = TelegramNodeExecutor(signer, chat, allow_retries=False)

        async def execute(node, context):
            outcome = await executor(node, context)
            if signer.sent_id:
                outcome.details["message_id"] = signer.sent_id
            return outcome

        guarded = wrap_executor_with_side_effect_guard(
            execute, run_id=claim.run_id, intent_sink=sink, kind="debug_telegram"
        )
        # 安全失败保留当前卡片，用户可以改动作后显式重试。
        raw = node.metadata["raw_action"]
        node.metadata["raw_action"] = raw.copy(update={"continue_on_error": False})
        outcome = await asyncio.wait_for(
            guarded(node, flow),
            timeout=float(node.timeout_seconds or 30) + 300,
        )
        join_status = outcome.details.get("join_status")
        if join_status == "FAILED" and signer.retry_after is None:
            remaining = get_gateway_runtime().rate_limiter.remaining_cooldown(
                claim.account_name
            )
            signer.retry_after = math.ceil(remaining) or None
        if join_status in ("PENDING_APPROVAL", "NEEDS_MANUAL") and any(
            receipt.state.value == "confirmed" for receipt in flow.operation_receipts
        ):
            return {
                "status": "unknown",
                "message": outcome.output_text,
                "join_status": join_status,
            }, checkpoint
        if outcome.status != NodeStatus.SUCCESS:
            return {
                "status": "skipped"
                if outcome.status == NodeStatus.SKIPPED
                else "failed",
                "message": signer.action_error
                or (outcome.output_text if join_status else "")
                or (
                    "Telegram 账号正在冷却"
                    if signer.retry_after
                    else "动作已跳过"
                    if outcome.status == NodeStatus.SKIPPED
                    else "动作执行失败"
                ),
                "error_code": signer.action_error_code,
                "join_status": join_status,
                "retry_after_seconds": signer.retry_after,
                "replies": [_summary(message) for message in signer.candidates]
                if action_kind(action["action"]) in INTERACTIVE_ACTIONS
                else [],
            }, checkpoint
        pending = {
            "boundary": boundary,
            "sent_id": signer.sent_id,
            "callback_text": outcome.callback_answer or None,
            "callback_url": signer.callback_url,
            "join_status": join_status,
        }
        flow.record_step_outcome(outcome)
        checkpoint["flow"] = flow.to_dict()

    checkpoint["pending"] = pending
    result = {
        k: pending.get(k) for k in ("callback_text", "callback_url", "join_status")
    }
    try:
        if pending.get("join_status") and wait is None:
            return {**result, "status": "success", "message": "已加入群组或频道"}, {
                **checkpoint,
                "pending": None,
            }

        async def observe(_node, context):
            status, replies, boundary, decisive_reply = await _observe(
                signer, chat.chat_id, pending, wait, context
            )
            return StepOutcome(
                node_id=_node.id,
                status=NodeStatus(status),
                details={
                    "replies": replies,
                    "boundary": boundary,
                    "decisive_reply": decisive_reply,
                },
            )

        if (
            wait
            and resolve_action_semantic_policy(wait.semantic_result)["mode"] == "assist"
        ):
            observe_guarded = wrap_executor_with_side_effect_guard(
                observe,
                run_id=claim.run_id,
                intent_sink=sink,
                kind="debug_semantic",
            )
            observation = await observe_guarded(wait, flow)
        else:
            observation = await observe(wait or node, flow)
        status = observation.status.value
        replies = observation.details["replies"]
        boundary = observation.details["boundary"]
    except UnknownOperationResult:
        return {
            **result,
            "status": "unknown",
            "message": "请核查语义请求结果",
        }, checkpoint
    except FloodWaitActiveError as exc:
        return {
            **result,
            "status": "failed",
            "message": "Telegram 账号正在冷却，可继续读取该步回复",
            "retry_after_seconds": exc.value,
        }, checkpoint
    except Exception:
        return {
            **result,
            "status": "failed",
            "message": "读取回复失败，可重新查询该步回复",
        }, checkpoint
    if replies or pending.get("callback_text"):
        decisive_reply = observation.details["decisive_reply"]
        output = replies[-1]["text"] if replies else pending["callback_text"]
        if decisive_reply is not None:
            output = decisive_reply["text"]
        flow.last_output = flow.last_received_text = output
        if outcome := flow.step_outcomes.get(node.id):
            details = {
                "buttons": [button for reply in replies for button in reply["buttons"]],
                "links": list(
                    dict.fromkeys(
                        [link for reply in replies for link in reply["links"]]
                        + (
                            [pending["callback_url"]]
                            if pending.get("callback_url")
                            else []
                        )
                    )
                ),
            }
            outcome.output_text = output
            outcome.details["decisive_reply"] = decisive_reply
            outcome.details.update(details)
            flow.step_history[-1] = outcome
    checkpoint.update(
        boundary=boundary,
        visible_ids=[reply["message_id"] for reply in replies]
        or checkpoint.get("visible_ids", []),
        flow=flow.to_dict(),
        pending=None if status == "success" else pending,
    )
    if status == "failed":
        checkpoint["pending"] = (
            {**pending, "observed": boundary}
            if replies or pending.get("callback_text")
            else pending
        )
        result["message"] = "回复未满足成功条件，可继续查询该步回复"
    return {**result, "status": status, "replies": replies}, checkpoint


async def execute_debug_card(claim, sink):
    from backend.services.sign_tasks import get_sign_task_service

    action = claim.actions[claim.index]
    if action["action"] == DELAY_ACTION:
        await asyncio.sleep(sample_delay_seconds(action["delay_seconds"]))
        return {"status": "success", "message": "延时结束"}, claim.checkpoint

    rate_limiter = get_gateway_runtime().rate_limiter
    rate_limiter.ensure_not_cooling_down(claim.account_name)
    async with acquire_account_lock_with_timeout(claim.account_name, timeout=10.0):
        rate_limiter.ensure_not_cooling_down(claim.account_name)
        if get_account_storage_id(claim.account_name) != claim.account_storage_id:
            return {
                "status": "failed",
                "message": "账号身份已变化，请关闭后重新创建调试会话",
            }, claim.checkpoint
        svc = get_sign_task_service()
        state = {
            "svc": svc,
            "account_name": claim.account_name,
            "settings": get_settings(),
        }
        await _runner_resolve_credentials(state)
        signer = DebugSigner(
            task_name="interactive-debug",
            session_dir=str(state["session_dir"]),
            account=claim.account_name,
            workdir=svc.workdir,
            proxy=state["proxy_dict"],
            session_string=state["session_string"],
            in_memory=state["use_in_memory"],
            api_id=state["api_id"],
            api_hash=state["api_hash"],
            no_updates=True,
            storage_account_id=get_account_storage_id(claim.account_name),
        )
        retry_token = task_retry_count_var.set(1)
        rpc_token = interactive_debug.set(True)
        try:
            async with signer.app:
                signer.me = signer.app.me
                user_id = getattr(signer.me, "id", None)
                if not isinstance(user_id, int):
                    raise RuntimeError("无法确认调试账号 Telegram 用户 ID")
                try:
                    sink.bind_telegram_user(user_id)
                except DebugConflict:
                    return {
                        "status": "failed",
                        "message": "领取已撤销或账号身份已变化",
                    }, claim.checkpoint
                return await _run_card(claim, signer, sink)
        except errors.Flood as exc:
            seconds = max(1, int(exc.value or 1))
            until = rate_limiter.record_flood_wait(claim.account_name, seconds)
            raise FloodWaitActiveError(claim.account_name, seconds, until) from None
        finally:
            interactive_debug.reset(rpc_token)
            task_retry_count_var.reset(retry_token)
