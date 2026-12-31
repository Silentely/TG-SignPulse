"""签到 AI 群聊回复的读取、校验和发送去重。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal
from unicodedata import category, normalize

import httpx
from filelock import FileLock

from tg_signer.ai_call import (
    ai_attempt_summary,
    ai_failure_code,
    bounded_ai_action,
    capture_ai_attempts,
)
from tg_signer.ai_failover import AIProviderConfigError
from tg_signer.ai_tools import (
    GroupReplyOutputError,
    ai_endpoint_fingerprint,
    resolve_ai_endpoint,
)
from tg_signer.atomic_io import ensure_private_dir, path_write_lock, write_json_atomic
from tg_signer.compat import ChatType, errors
from tg_signer.core.gateway.rate_limit import FloodWaitActiveError
from tg_signer.core.gateway.runtime import (
    get_gateway_runtime,
    is_bindable_client,
    is_gateway_enabled,
)
from tg_signer.core.kurigram_compat import managed_rpc_scope, private_rpc_scope
from tg_signer.core.operation_receipts import ReplaySideEffectBlockedError

logger = logging.getLogger(__name__)

HISTORY_LIMIT = 20
MAX_REPLY_CHARS = 200
_MAX_HANDLED = 500
_UNCONFIRMED_SEND_WAIT = timedelta(days=25)
_LINK = re.compile(
    r"(?i)(?:[a-z][a-z0-9+.-]*://|www\.|mailto:|tel:|tg:)[^\s<>]+"
    r"|(?:[^\W\d_]{1,63}\.(?:com|net|org|中国|公司|网络|cn|me))(?![a-z0-9-])(?:[/?:#][^\s<>]*)?"
    r"|(?:t|telegram)[。.]me/[^\s<>]+"
    r"|(?<![A-Za-z0-9_.])(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+"
    r"(?:[a-z]{2,63}|xn--[a-z0-9-]+)(?![a-z0-9-])(?:[/?:#][^\s<>]*)?"
    r"|(?<!\d)(?:\d{1,3}\.){3}\d{1,3}(?!\d)(?:[:/][^\s<>]*)?"
)
_EMAIL = re.compile(r"[^\s<>@]+@[^\s<>@]+\.[a-z]{2,}", re.IGNORECASE)
_MENTION = re.compile(r"@[\w]+")
_PHONE = re.compile(r"(?<!\d)\+?(?:\(\d{2,4}\)|\d)[\d ().-]{5,}\d(?!\d)")
# 中文标签可紧接账号；英文缩写须带分隔符，QQ 另支持紧接数字。
_CONTACT = re.compile(
    r"(?:"
    r"(?:微信|扣扣|电报|纸飞机|v信)\s*(?:号|id)?\s*[:：]?\s*"
    r"|(?<![a-z0-9_])(?:weixin|wechat|vx|wx|qq|whatsapp|telegram|tg|line|instagram|ins)"
    r"(?:\s*(?:号|id\b)\s*[:：]?\s*|\s*[:：]\s*|\s+)"
    r")[a-z0-9_][a-z0-9_-]{2,}"
    r"|(?<![a-z0-9_])qq[0-9]{5,}",
    re.IGNORECASE | re.ASCII,
)
_COMMAND = re.compile(r"(?<![A-Za-z0-9_/])/[A-Za-z][A-Za-z0-9_]{0,31}")
_PRIVATE_ENTITIES = {
    "URL",
    "TEXT_LINK",
    "EMAIL",
    "PHONE_NUMBER",
    "MENTION",
    "TEXT_MENTION",
    "BANK_CARD",
    "BOT_COMMAND",
}


@dataclass(frozen=True)
class GroupReplyCandidateInfo:
    index: int
    message_id: int
    text: str = field(repr=False)
    prompt_text: str = field(repr=False)
    speaker: str | None = None
    reply_to_index: int | None = None


@dataclass(frozen=True)
class GroupReplyResult:
    status: Literal["ready", "skipped", "failed", "sent"]
    reason: str
    quote_message_id: int | None = None
    quote_text: str | None = field(default=None, repr=False)
    reply_text: str | None = field(default=None, repr=False)
    candidates_count: int = 0
    temperature: float | None = None
    candidates: list[GroupReplyCandidateInfo] = field(default_factory=list, repr=False)


@dataclass(frozen=True)
class Candidate:
    message_id: int
    text: str = field(repr=False)
    speaker: str | None = None
    reply_to_index: int | None = None

    def prompt_text(self) -> str:
        prefix_parts: list[str] = []
        if self.speaker:
            prefix_parts.append(f"[{self.speaker}]")
        if self.reply_to_index is not None:
            prefix_parts.append(f"(回#{self.reply_to_index})")
        if not prefix_parts:
            return self.text
        return f"{''.join(prefix_parts)} {self.text}"


def confirmation_matches(
    config: Mapping[str, Any] | None,
    chat_id: int,
    *,
    confirmed_provider: str | None,
    confirmed_model: str | None,
    confirmed_chat_id: int | None,
    confirmed_endpoint_fingerprint: str | None = None,
) -> bool:
    if not config or not config.get("api_key") or not confirmed_endpoint_fingerprint:
        return False
    provider, model, _ = resolve_ai_endpoint(config)
    return (
        confirmed_provider == provider
        and confirmed_model == model
        and confirmed_chat_id == chat_id
        and confirmed_endpoint_fingerprint == ai_endpoint_fingerprint(config)
    )


def sanitize_text(text: str, entities=()) -> str:
    # Telegram entity 的 offset/length 以 UTF-16 code unit 计。
    encoded = text.encode("utf-16-le")
    spans = (
        (entity.offset * 2, (entity.offset + entity.length) * 2)
        for entity in entities or ()
        if entity.type.name in _PRIVATE_ENTITIES
    )
    cursor = 0
    parts = []
    for start, end in sorted(spans):
        if start > cursor:
            parts.append(encoded[cursor:start].decode("utf-16-le", errors="ignore"))
        cursor = max(cursor, end)
    parts.append(encoded[cursor:].decode("utf-16-le", errors="ignore"))
    cleaned = normalize("NFKC", " ".join(parts))
    cleaned = "".join(
        char for char in cleaned if char.isspace() or category(char)[0] != "C"
    )
    for pattern in (_EMAIL, _LINK, _MENTION, _CONTACT, _PHONE):
        cleaned = pattern.sub(" ", cleaned)
    return cleaned.strip()


def _is_own(message) -> bool:
    return bool(
        getattr(message, "outgoing", False)
        or getattr(getattr(message, "from_user", None), "is_self", False)
    )


def _message_text(message) -> str:
    if (
        not message
        or getattr(message, "empty", False)
        or getattr(message, "service", None)
    ):
        return ""
    sender = getattr(message, "from_user", None)
    if (
        _is_own(message)
        or getattr(sender, "is_bot", False)
        or getattr(message, "via_bot", None)
    ):
        return ""
    if getattr(message, "text", None):
        return sanitize_text(message.text, getattr(message, "entities", None))
    return sanitize_text(
        getattr(message, "caption", None) or "",
        getattr(message, "caption_entities", None),
    )


def _message_sender_key(message) -> tuple[str, int] | None:
    sender = getattr(message, "from_user", None)
    sender_id = getattr(sender, "id", None)
    if type(sender_id) is int:
        return ("user", sender_id)
    sender_chat = getattr(message, "sender_chat", None)
    sender_chat_id = getattr(sender_chat, "id", None)
    if type(sender_chat_id) is int:
        return ("chat", sender_chat_id)
    return None


def _reply_to_message_id(message) -> int | None:
    reply_id = getattr(message, "reply_to_message_id", None)
    if type(reply_id) is int:
        return reply_id
    replied = getattr(message, "reply_to_message", None)
    replied_id = getattr(replied, "id", None)
    if type(replied_id) is int:
        return replied_id
    return None


def _is_forum(chat) -> bool:
    return bool(
        getattr(chat, "is_forum", False)
        or getattr(getattr(chat, "type", None), "value", None) == "forum"
    )


async def _read_telegram(app, account_name: str | None, callback):
    with private_rpc_scope():
        if account_name is None:
            return await callback()
        runtime = get_gateway_runtime()
        if is_gateway_enabled() and is_bindable_client(app):
            binding = runtime.binding_for_client(app)
            if binding is not None:
                return await binding.execute_read(
                    callback,
                    allow_retry=False,
                    max_attempts=1,
                )
        # 预览和未绑定的客户端也使用相同账号的冷却，且只读取一次。
        with managed_rpc_scope():
            return await runtime.rate_limiter.execute(
                account_name,
                callback,
                allow_retry=False,
                max_attempts=1,
            )


async def collect_candidates(
    app,
    chat_id: int,
    thread_id: int | None = None,
    *,
    account_name: str | None = None,
) -> list[Candidate] | GroupReplyResult:
    if thread_id is not None:
        return GroupReplyResult("skipped", "首版暂不支持开启话题的群")

    async def read():
        chat = await app.get_chat(chat_id)
        if _is_forum(chat):
            return GroupReplyResult("skipped", "首版暂不支持开启话题的群")
        if (
            chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}
            or getattr(chat, "id", chat_id) != chat_id
        ):
            return GroupReplyResult("skipped", "仅支持普通群和未开启话题的超级群")
        history = []
        async for message in app.get_chat_history(chat_id, limit=HISTORY_LIMIT):
            if _is_forum(getattr(message, "chat", None)) or getattr(
                message, "topic", None
            ):
                return GroupReplyResult("skipped", "首版暂不支持开启话题的群")
            if not history and _is_own(message):
                return GroupReplyResult("skipped", "最近一条是自己的发言")
            history.append(message)
            if len(history) == HISTORY_LIMIT:
                break
        candidates: list[Candidate] = []
        speaker_labels: dict[tuple[str, int], str] = {}
        id_to_index: dict[int, int] = {}
        for message in reversed(history):
            if getattr(getattr(message, "chat", None), "id", chat_id) != chat_id:
                continue
            text = _message_text(message)
            if not text:
                continue
            sender_key = _message_sender_key(message)
            speaker: str | None = None
            if sender_key is not None:
                speaker = speaker_labels.get(sender_key)
                if speaker is None:
                    speaker = f"U{len(speaker_labels) + 1}"
                    speaker_labels[sender_key] = speaker
            reply_to_id = _reply_to_message_id(message)
            reply_to_index = (
                id_to_index.get(reply_to_id) if reply_to_id is not None else None
            )
            candidates.append(
                Candidate(
                    message.id,
                    text,
                    speaker=speaker,
                    reply_to_index=reply_to_index,
                )
            )
            id_to_index[message.id] = len(candidates)
        return candidates or GroupReplyResult("skipped", "没有可回复的消息")

    try:
        return await _read_telegram(app, account_name, read)
    except FloodWaitActiveError:
        return GroupReplyResult("failed", "Telegram 账号正在冷却，无法读取群历史")
    except Exception as exc:
        logger.warning("无法读取群历史 | 异常类型=%s", type(exc).__name__)
        return GroupReplyResult("failed", "无法读取群历史")


def validate_reply(reply: str) -> str | None:
    if not reply.strip() or len(reply) > MAX_REPLY_CHARS:
        return "回复必须为 1–200 字"
    if any(char not in "\n\t" and category(char)[0] == "C" for char in reply):
        return "回复含有控制字符"
    checked = normalize("NFKC", reply).strip()
    if checked.startswith("/") or _COMMAND.search(checked):
        return "回复含有命令"
    if "@" in checked:
        return "回复含有 @ 提及或联系方式"
    if any(pattern.search(checked) for pattern in (_LINK, _CONTACT, _PHONE)):
        return "回复含有链接或联系方式"
    return None


def _state_path(workdir: Path, account_name: str, chat_id: int) -> Path:
    # 保留合法中文账号，只有特殊路径段需要单独编码。
    safe_account = account_name
    if (
        account_name in {"", ".", ".."}
        or any(c in account_name for c in "/\\%\0")
        or len(account_name.encode()) > 240
    ):
        safe_account = "%" + hashlib.sha256(account_name.encode()).hexdigest()
    return Path(workdir) / "ai_group_reply" / safe_account / f"{int(chat_id)}.json"


def _read_state(path: Path, account_name: str, chat_id: int) -> dict:
    try:
        with path.open(encoding="utf-8") as stream:
            state = json.load(stream)
    except FileNotFoundError:
        return {
            "version": 1,
            "account": account_name,
            "chat_id": chat_id,
            "last_success_at": None,
            "last_success_message_id": None,
            "handled": {},
            "reminders": {},
            "retired_through": 0,
        }
    if (
        not isinstance(state, dict)
        or state.get("version") != 1
        or state.get("account") != account_name
        or state.get("chat_id") != chat_id
        or not isinstance(state.get("handled"), dict)
        or not isinstance(state.get("reminders"), dict)
        or type(state.get("retired_through")) is not int
        or "last_success_at" not in state
        or "last_success_message_id" not in state
    ):
        raise ValueError("群聊回复状态格式无效")
    return state


def read_group_reply_state(workdir: Path, account_name: str, chat_id: int) -> dict:
    return _read_state(
        _state_path(workdir, account_name, chat_id), account_name, chat_id
    )


@contextmanager
def edit_group_reply_state(
    workdir: Path,
    account_name: str,
    chat_id: int,
) -> Iterator[dict]:
    path = _state_path(workdir, account_name, chat_id)
    ensure_private_dir(path.parent.parent)
    ensure_private_dir(path.parent)
    with path_write_lock(path), FileLock(f"{path}.lock", timeout=2.0, mode=0o600):
        state = _read_state(path, account_name, chat_id)
        before = json.dumps(state)
        yield state
        if json.dumps(state) != before:
            write_json_atomic(path, state)


def _record_pending(state: dict, message_id: int) -> str | None:
    handled = state["handled"]
    entry = handled.get(str(message_id))
    if entry is not None:
        return (
            "该消息已回复过"
            if entry["status"] == "replied"
            else "该消息已处理或发送结果不明，跳过以防重复"
        )
    if message_id <= state["retired_through"]:
        return "该消息早于去重保留范围，跳过以防重复"
    handled[str(message_id)] = {
        "status": "pending",
        "at": datetime.now(timezone.utc).isoformat(),
    }
    if len(handled) > _MAX_HANDLED:
        # 已裁剪记录仍由消息 ID 水位保护，包括后来因删除消息再次进入历史窗口的旧消息。
        retired = sorted(handled, key=int)[: len(handled) - _MAX_HANDLED]
        for key in retired:
            del handled[key]
        state["retired_through"] = max(state["retired_through"], int(retired[-1]))
    return None


def _pending_entries(state: dict) -> dict:
    return {
        key: entry
        for key, entry in state["handled"].items()
        if entry["status"] == "pending"
    }


def queue_pending_reply_notification(
    workdir: Path, account: str, chat_id: int, snapshot: dict | None, notice: dict
) -> None:
    with edit_group_reply_state(workdir, account, chat_id) as state:
        pending = _pending_entries(state)
        if not pending or (
            snapshot is not None and pending != _pending_entries(snapshot)
        ):
            return
        notices = state.setdefault("reply_notifications", {})
        for key, entry in pending.items():
            # 旧版本只有发送前的占用标记，无法区分已推送和未送达。
            if not (
                entry.get("notification_sent") or entry.get("notification_claimed")
            ):
                notice_id = f"{key}:{entry['at']}"
                notices.setdefault(notice_id, notice)


def finish_pending_reply_notification(
    workdir: Path, account: str, chat_id: int, notice_id: str
) -> None:
    with edit_group_reply_state(workdir, account, chat_id) as state:
        key, started = notice_id.split(":", 1)
        entry = state["handled"].get(key)
        if entry and entry["at"] == started:
            entry["notification_sent"] = True
        state["reply_notifications"].pop(notice_id, None)


async def reconcile_group_reply(
    app, workdir: Path, account_name: str, storage_account: str, chat_id: int
) -> tuple[dict, str | None]:
    """核对待确认发送；无回执和可见发言时保守等待。"""
    state = read_group_reply_state(workdir, storage_account, chat_id)
    pending = _pending_entries(state)
    if not pending:
        return state, None
    if len(pending) != 1:
        return state, "存在多条待确认记录，无法安全重试"
    key, entry = next(iter(pending.items()))
    target = int(key)
    started = datetime.fromisoformat(entry["at"])
    window_start = started - timedelta(minutes=1)
    window_end = started + timedelta(minutes=5)
    retry_at = started + _UNCONFIRMED_SEND_WAIT
    now = datetime.now(timezone.utc)

    def wait_reason(detail: str) -> str:
        return (
            f"{detail}；按上次尝试时间等待 25 天，最早回复时间 {retry_at.isoformat()}"
        )

    def matches(message):
        if (
            not _is_own(message)
            or getattr(getattr(message, "chat", None), "id", None) != chat_id
            or getattr(message, "reply_to_message_id", None) != target
            or not getattr(message, "date", None)
            or not window_start <= message.date.astimezone(timezone.utc) <= window_end
        ):
            return False
        digest = entry.get("reply_sha256")
        return (
            not digest
            or hashlib.sha256((message.text or "").encode()).hexdigest() == digest
        )

    async def search_own():
        async for message in app.search_messages(
            chat_id,
            from_user="me",
            min_date=window_start,
            max_date=window_end,
            limit=20,
        ):
            if matches(message):
                return message
        return None

    async def inspect_history():
        # 搜索索引可能延迟，必须用群历史确认没有发言。直接从发送窗口末尾翻页。
        async for message in app.get_chat_history(chat_id, offset_date=window_end):
            if getattr(
                getattr(message, "chat", None), "id", None
            ) != chat_id or getattr(message, "empty", False):
                return None
            if not message.date:
                return None
            posted = message.date.astimezone(timezone.utc)
            if posted < window_start or message.id <= target:
                break
            if getattr(message, "service", None):
                continue
            if not getattr(message, "from_user", None) and not _is_own(message):
                return None
            if matches(message):
                return message
        return None

    if now < window_end:
        return state, wait_reason("上次发送仍可能在途")

    detail = "群历史未找到匹配发言，消息可能已被删除"
    try:
        found = await _read_telegram(app, account_name, search_own)
        if found is None:
            found = await _read_telegram(app, account_name, inspect_history)
    except Exception as exc:
        found = None
        detail = f"读取 Telegram 群历史失败：{type(exc).__name__}"
    if found is None and now < retry_at:
        return state, wait_reason(detail)

    with edit_group_reply_state(workdir, storage_account, chat_id) as current:
        latest = _pending_entries(current)
        if latest.keys() != pending.keys() or latest[key]["at"] != entry["at"]:
            return current, "核对期间发送记录已变化，等待下次检查"
        if found is None:
            # 等满后允许回复新消息，旧引用仍受去重保护。
            current["handled"][key] = {"status": "unconfirmed", "at": entry["at"]}
        else:
            sent_at = found.date.astimezone(timezone.utc).isoformat()
            current["handled"][key] = {"status": "replied", "at": sent_at}
            last = current["last_success_at"]
            if last is None or found.date.astimezone(
                timezone.utc
            ) >= datetime.fromisoformat(last):
                current["last_success_at"] = sent_at
                current["last_success_message_id"] = found.id
    return current, None


async def _send_group_reply(
    app,
    chat_id: int,
    candidate: Candidate,
    reply: str,
    candidates_count: int,
    *,
    workdir: Path,
    account_name: str,
    send: Callable[[int, str], Awaitable[Any]],
    storage_account_id: str | None = None,
    temperature: float | None = None,
    candidate_infos: list[GroupReplyCandidateInfo] | None = None,
    remind_after_days: int | None = None,
) -> GroupReplyResult:
    message_id = candidate.message_id
    state_account = storage_account_id or account_name
    infos = list(candidate_infos or ())

    def make_result(
        status: Literal["ready", "skipped", "failed", "sent"],
        reason: str,
        *,
        quote_message_id: int | None = None,
        quote_text: str | None = None,
        reply_text: str | None = None,
    ) -> GroupReplyResult:
        return GroupReplyResult(
            status,
            reason,
            quote_message_id=quote_message_id,
            quote_text=quote_text,
            reply_text=reply_text,
            candidates_count=candidates_count,
            temperature=temperature,
            candidates=infos,
        )

    async def get_original():
        return await app.get_messages(chat_id, message_id, replies=0)

    try:
        original = await _read_telegram(app, account_name, get_original)
        original_chat = getattr(original, "chat", None)
        if (
            not original
            or original.id != message_id
            or getattr(original_chat, "id", None) != chat_id
            or _is_forum(original_chat)
            or getattr(original, "topic", None)
            or _message_text(original) != candidate.text
        ):
            return make_result("skipped", "引用消息已不可回复")
    except FloodWaitActiveError:
        return make_result("failed", "Telegram 账号正在冷却，无法复核引用消息")
    except Exception as exc:
        return make_result("failed", f"无法复核引用消息：{type(exc).__name__}")

    def reserve():
        with edit_group_reply_state(workdir, state_account, chat_id) as state:
            if _pending_entries(state):
                return "上次发送结果不明，跳过以防重复"
            if remind_after_days is not None and state["last_success_at"]:
                last = datetime.fromisoformat(
                    state["last_success_at"].replace("Z", "+00:00")
                )
                due = last + timedelta(days=remind_after_days)
                if datetime.now(timezone.utc) < due:
                    return f"距上次成功发言未满 {remind_after_days} 天，最早回复时间 {due.isoformat()}"
            reason = _record_pending(state, message_id)
            if not reason:
                state["handled"][str(message_id)]["reply_sha256"] = hashlib.sha256(
                    reply.encode()
                ).hexdigest()
            return reason

    try:
        skip = await asyncio.to_thread(reserve)
        if skip:
            return make_result("skipped", skip)
    except Exception:
        return make_result("failed", "无法保存回复去重记录")

    try:
        with private_rpc_scope():
            sent = await send(message_id, reply)
        sent_id = getattr(sent, "id", None)
        if type(sent_id) is not int or sent_id <= 0 or getattr(sent, "empty", False):
            raise ValueError("Telegram 未返回发送确认")
    except ReplaySideEffectBlockedError:
        raise
    except FloodWaitActiveError:
        return make_result("failed", "Telegram 账号正在冷却，已记录防止重复发送")
    except errors.FloodWait as exc:
        get_gateway_runtime().rate_limiter.record_flood_wait(
            account_name, max(1, int(getattr(exc, "value", 1) or 1))
        )
        return make_result("failed", "Telegram 账号正在冷却，已记录防止重复发送")
    except Exception as exc:
        return make_result(
            "failed", f"发送结果不明，已记录防止重复发送：{type(exc).__name__}"
        )

    def confirm():
        with edit_group_reply_state(workdir, state_account, chat_id) as state:
            telegram_date = getattr(sent, "date", None)
            sent_at = (
                telegram_date.astimezone(timezone.utc)
                if isinstance(telegram_date, datetime)
                else datetime.now(timezone.utc)
            ).isoformat()
            if str(message_id) in state["handled"]:
                state["handled"][str(message_id)] = {"status": "replied", "at": sent_at}
            state["last_success_at"] = sent_at
            state["last_success_message_id"] = sent_id

    try:
        await asyncio.to_thread(confirm)
    except Exception:
        return make_result(
            "sent",
            "已发送，无法更新成功发言状态",
            quote_message_id=message_id,
            quote_text=candidate.text,
            reply_text=reply,
        )
    return make_result(
        "sent",
        "",
        quote_message_id=message_id,
        quote_text=candidate.text,
        reply_text=reply,
    )


async def send_group_reply_draft(
    app,
    chat_id: int,
    candidate: Candidate,
    reply: str,
    *,
    workdir: Path,
    account_name: str,
    storage_account_id: str,
    remind_after_days: int | None,
    send: Callable[[int, str], Awaitable[Any]],
) -> GroupReplyResult:
    """核对已预览的文本，并沿用自动回复的发送回执和去重状态。"""
    error = validate_reply(reply)
    if error:
        return GroupReplyResult("failed", f"AI 回复未通过校验（{error}）")
    _, pending = await reconcile_group_reply(
        app, workdir, account_name, storage_account_id, chat_id
    )
    if pending:
        return GroupReplyResult("skipped", f"上次 Telegram 发送结果待核对：{pending}")
    return await _send_group_reply(
        app,
        chat_id,
        candidate,
        reply,
        0,
        workdir=workdir,
        account_name=account_name,
        storage_account_id=storage_account_id,
        remind_after_days=remind_after_days,
        send=send,
    )


def _describe_ai_failure(exc: Exception) -> str:
    """生成不含异常正文或群聊内容的脱敏失败原因。"""
    err_category = getattr(exc, "category", None)
    if (
        isinstance(exc, (asyncio.TimeoutError, TimeoutError, httpx.TimeoutException))
        or err_category == "timeout"
    ):
        return "AI 调用超时（请求超过时限，可检查网络或在系统设置调大超时时间）"
    if isinstance(exc, GroupReplyOutputError):
        if exc.diagnostic:
            return f"AI 输出异常（{exc.diagnostic}）"
        return "AI 输出异常（模型未返回约定的 JSON 格式）"
    if err_category == "empty_answer":
        return "AI 输出异常（模型返回空内容，请检查模型兼容性或输出上限）"

    raw_status = getattr(exc, "status_code", None)
    if (
        raw_status is None
        and isinstance(exc, httpx.HTTPStatusError)
        and exc.response is not None
    ):
        raw_status = exc.response.status_code
    status = (
        raw_status if type(raw_status) is int and 100 <= raw_status <= 599 else None
    )

    raw_codes = getattr(exc, "error_codes", ()) or ()
    codes = tuple(code for code in raw_codes if type(code) is int)[:3]
    cf_suffix = f"，错误码 {', '.join(str(code) for code in codes)}" if codes else ""

    if status is not None:
        if status == 400:
            return (
                f"AI 调用失败（HTTP 400：请求参数或模型输入不被服务端接受{cf_suffix}）"
            )
        if status in {401, 403}:
            return (
                f"AI 调用失败（HTTP {status}：API Key / Token 无效或缺少权限"
                f"{cf_suffix}）"
            )
        if status == 404:
            return f"AI 调用失败（HTTP 404：模型名称或接口地址不存在{cf_suffix}）"
        if status == 429:
            return f"AI 调用失败（HTTP 429：触发限流或配额已用尽{cf_suffix}）"
        if 500 <= status < 600:
            return f"AI 调用失败（HTTP {status}：AI 服务端异常，请稍后重试{cf_suffix}）"
        return f"AI 调用失败（HTTP {status}{cf_suffix}）"

    from tg_signer.ai_failover import AIProviderResponseError

    if isinstance(exc, AIProviderResponseError):
        if isinstance(exc.__cause__, json.JSONDecodeError):
            return "AI 调用失败（服务端返回非 JSON 响应，请检查接口路径和代理）"
        if isinstance(exc.__cause__, httpx.RequestError):
            return _describe_ai_failure(exc.__cause__)
        return "AI 调用失败（响应缺少有效回复，请检查模型和接口返回格式）"
    if err_category == "api_error":
        return f"AI 调用失败（AI 服务端返回业务错误{cf_suffix}）"
    if err_category == "invalid_json":
        return "AI 调用失败（AI 服务端返回非 JSON 响应）"
    if err_category == "network" or isinstance(exc, httpx.RequestError):
        err_type = getattr(exc, "error_type", None)
        if not isinstance(err_type, str) or not err_type.isidentifier():
            err_type = type(exc).__name__
        return f"AI 调用失败（网络连接异常：{err_type}，请检查网络或代理设置）"
    if isinstance(exc, (AIProviderConfigError, ValueError)):
        return "AI 调用失败（AI 端点或配置无效，请检查 Base URL、模型或内网端点设置）"
    return f"AI 调用失败（{type(exc).__name__}）"


async def run_ai_group_reply(
    app,
    chat_id: int,
    *,
    ai_tools,
    requirement: str | None = None,
    thread_id: int | None = None,
    workdir: Path | None = None,
    account_name: str | None = None,
    storage_account_id: str | None = None,
    remind_after_days: int | None = None,
    send: Callable[[int, str], Awaitable[Any]] | None = None,
) -> GroupReplyResult:
    candidates = await collect_candidates(
        app, chat_id, thread_id, account_name=account_name
    )
    if isinstance(candidates, GroupReplyResult):
        return candidates
    count = len(candidates)
    temp_getter = getattr(ai_tools, "group_reply_temperature", None)
    temperature = temp_getter() if callable(temp_getter) else None
    candidate_infos = [
        GroupReplyCandidateInfo(
            index=idx,
            message_id=item.message_id,
            text=item.text,
            prompt_text=item.prompt_text(),
            speaker=item.speaker,
            reply_to_index=item.reply_to_index,
        )
        for idx, item in enumerate(candidates, 1)
    ]
    try:
        with capture_ai_attempts() as attempts:
            choice = await bounded_ai_action(ai_tools.choose_group_reply)(
                [item.prompt_text for item in candidate_infos],
                (sanitize_text(requirement) or None) if requirement else None,
            )
    except Exception as exc:
        reason = (
            f"{_describe_ai_failure(exc)} | 异常类型={type(exc).__name__}"
            f" 候选消息数={count} reason={ai_failure_code(exc)} | {ai_attempt_summary(attempts)}"
        )
        logger.warning(
            "AI 群聊回复调用失败 | reason=%s exc_type=%s",
            reason,
            type(exc).__name__,
        )
        return GroupReplyResult(
            "failed",
            reason,
            candidates_count=count,
            temperature=temperature,
            candidates=candidate_infos,
        )

    if choice is None:
        return GroupReplyResult(
            "skipped",
            "AI 判断没有合适话题",
            candidates_count=count,
            temperature=temperature,
            candidates=candidate_infos,
        )
    index, reply = choice
    error = validate_reply(reply)
    if error:
        return GroupReplyResult(
            "failed",
            f"AI 回复未通过校验（{error}）",
            candidates_count=count,
            temperature=temperature,
            candidates=candidate_infos,
        )

    candidate = candidates[index - 1]
    if send is None:
        return GroupReplyResult(
            "ready",
            "",
            candidate.message_id,
            candidate.text,
            reply,
            count,
            temperature=temperature,
            candidates=candidate_infos,
        )
    if workdir is None or account_name is None:
        return GroupReplyResult(
            "failed",
            "缺少回复去重配置",
            candidates_count=count,
            temperature=temperature,
            candidates=candidate_infos,
        )
    return await _send_group_reply(
        app,
        chat_id,
        candidate,
        reply,
        count,
        workdir=workdir,
        account_name=account_name,
        storage_account_id=storage_account_id,
        remind_after_days=remind_after_days,
        send=send,
        temperature=temperature,
        candidate_infos=candidate_infos,
    )
