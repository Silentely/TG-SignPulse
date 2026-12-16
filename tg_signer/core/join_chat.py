"""Execute JOIN_CHAT with bounded writes and stable, credential-free outcomes."""

import asyncio
import math
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from time import time

from pyrogram import Client, errors, types

from tg_signer.config import (
    JOIN_CHAT_DAILY_LIMIT,
    JOIN_CHAT_MIN_INTERVAL_SECONDS,
    JoinChatAction,
    normalize_join_chat_target,
)
from tg_signer.context_vars import task_retry_count_var
from tg_signer.core.client import get_client_lock
from tg_signer.core.flow_durable_binding import get_durable_binding
from tg_signer.core.gateway.rate_limit import FloodWaitActiveError
from tg_signer.core.gateway.runtime import get_gateway_runtime
from tg_signer.core.kurigram_compat import JOIN_APPROVAL_RPC_IDS, join_chat_before_rpc
from tg_signer.core.operation_receipts import (
    ReplaySideEffectBlockedError,
    UnknownOperationResult,
    current_operation,
    mark_operation_attempted,
    operation_attempted_hook,
    replay_mode_active,
)
from tg_signer.utils import read_positive_int_env

DAILY_JOIN_LIMIT = JOIN_CHAT_DAILY_LIMIT
MIN_JOIN_INTERVAL_SECONDS = JOIN_CHAT_MIN_INTERVAL_SECONDS
MAX_INLINE_JOIN_WAIT_SECONDS = 5


class JoinChatStatus(str, Enum):
    JOINED = "JOINED"
    PENDING_APPROVAL = "PENDING_APPROVAL"
    NEEDS_MANUAL = "NEEDS_MANUAL"
    FAILED = "FAILED"


@dataclass(frozen=True)
class JoinChatResult:
    status: JoinChatStatus
    message: str

    @property
    def text(self) -> str:
        return f"{self.status.value}：{self.message}"


class JoinChatError(RuntimeError):
    non_retryable = True

    def __init__(self, result: JoinChatResult):
        super().__init__(result.text)
        self.result = result
        self.failure_code = f"join_chat_{result.status.value.lower()}"


_JOINED = JoinChatResult(JoinChatStatus.JOINED, "已加入群组或频道")
_PENDING = JoinChatResult(JoinChatStatus.PENDING_APPROVAL, "等待管理员审批")
_MANUAL = JoinChatResult(
    JoinChatStatus.NEEDS_MANUAL, "请在 Telegram 客户端完成人工验证"
)
_FAILED = JoinChatResult(
    JoinChatStatus.FAILED, "Telegram 拒绝加群，请检查邀请和账号权限"
)


def _flood_wait_result(seconds: int) -> JoinChatResult:
    return JoinChatResult(
        JoinChatStatus.FAILED,
        f"账号触发 Telegram FloodWait，请在 {seconds} 秒后重试（FLOOD_WAIT_{seconds}）",
    )


def _reserve_join(
    path: Path,
    account: str,
    daily_limit: int | None = None,
    min_interval_seconds: int | None = None,
) -> JoinChatResult | None:
    limit = (
        DAILY_JOIN_LIMIT if daily_limit is None else min(daily_limit, DAILY_JOIN_LIMIT)
    )
    interval = (
        MIN_JOIN_INTERVAL_SECONDS
        if min_interval_seconds is None
        else max(min_interval_seconds, MIN_JOIN_INTERVAL_SECONDS)
    )
    # 同一个账号只保留当前 UTC 日期的计数。先记额度再发 RPC，崩溃也不会返还额度。
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS join_quota (
                account TEXT PRIMARY KEY, day INTEGER NOT NULL,
                attempts INTEGER NOT NULL, last_attempt REAL NOT NULL,
                cooldown_until REAL NOT NULL
            )
            """
        )
        now = time()
        day = int(now // 86400)
        row = db.execute(
            "SELECT day, attempts, last_attempt, cooldown_until FROM join_quota WHERE account = ?",
            (account,),
        ).fetchone()
        if row and row[3] > now:
            return _flood_wait_result(math.ceil(row[3] - now))
        attempts = row[1] if row and row[0] == day else 0
        if attempts >= limit:
            return JoinChatResult(
                JoinChatStatus.FAILED,
                f"账号已达到每日 {limit} 次加群请求上限（UTC），请在次日重试",
            )
        if row and now - row[2] < interval:
            return JoinChatResult(JoinChatStatus.FAILED, "加群请求过于频繁，请稍后再试")
        db.execute(
            """
            INSERT INTO join_quota VALUES (?, ?, ?, ?, 0)
            ON CONFLICT(account) DO UPDATE SET
                day = excluded.day, attempts = excluded.attempts,
                last_attempt = excluded.last_attempt
            """,
            (account, day, attempts + 1, now),
        )
    return None


def _persist_join_cooldown(path: Path, account: str, until: float) -> None:
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "UPDATE join_quota SET cooldown_until = MAX(cooldown_until, ?) WHERE account = ?",
            (until, account),
        )


def _classify_join_error(exc: Exception) -> JoinChatResult | None:
    if isinstance(exc, errors.UserAlreadyParticipant):
        return _JOINED
    if isinstance(exc, errors.InviteRequestSent):
        return _PENDING
    # Kurigram 的大类异常可能携带尚未收录的新 RPC ID。只检查标识，结果不回显原文。
    rpc_id = str(getattr(exc, "ID", "") or "").upper()
    value = getattr(exc, "value", None)
    raw_id = getattr(value, "error_message", value)
    if isinstance(raw_id, str):
        # Kurigram 的 RPCError.raise_it 用 "[400 RPC_ID]" 包装未收录的错误。
        wrapped = re.fullmatch(r"\[-?\d+ ([A-Z][A-Z0-9_]*)\]", raw_id.upper())
        raw_id = wrapped.group(1) if wrapped else raw_id.upper()
    else:
        raw_id = ""
    name = type(exc).__name__.upper().replace("_", "")
    pending_ids = JOIN_APPROVAL_RPC_IDS | {"INVITE_REQUEST_SENT"}
    if isinstance(exc, errors.RPCError) and (
        rpc_id in pending_ids or raw_id in pending_ids
    ):
        return _PENDING
    if isinstance(exc, (errors.SessionPasswordNeeded, errors.UserBotRequired)) or any(
        marker in rpc_id.replace("_", "")
        or marker in raw_id.replace("_", "")
        or marker in name
        for marker in ("CAPTCHA", "GUARDBOT", "BOTREQUIRED", "VERIFICATIONREQUIRED")
    ):
        return _MANUAL
    if isinstance(exc, (errors.BadRequest, errors.Forbidden, errors.Unauthorized)):
        return _FAILED
    return None


async def execute_join_chat(runner, action: JoinChatAction) -> JoinChatResult:
    if replay_mode_active.get():
        raise ReplaySideEffectBlockedError("回放模式禁止执行加群请求")
    if current_operation.get() is None or (
        get_durable_binding() is not None and operation_attempted_hook.get() is None
    ):
        raise JoinChatError(
            JoinChatResult(JoinChatStatus.FAILED, "当前执行模式无法记录加群回执")
        )
    try:
        target = normalize_join_chat_target(action.chat)
    except ValueError as exc:
        return JoinChatResult(JoinChatStatus.FAILED, str(exc))

    runtime = get_gateway_runtime()
    try:
        binding = await runtime.ensure_binding(
            runner.app, getattr(runner, "_gateway_spec", None)
        )
    except Exception:
        binding = None
    account = runner._account
    user = getattr(runner, "me", None) or getattr(runner.app, "me", None)
    user_id = getattr(user, "id", None)
    identity = f"user:{user_id}" if isinstance(user_id, int) else f"account:{account}"
    budget = int(
        task_retry_count_var.get()
        or read_positive_int_env("SIGN_TASK_FLOW_RETRY_ATTEMPTS", 1, 1)
    )

    quota_path = runner.workdir / "join_chat_quota.db"

    async def join() -> JoinChatResult:
        attempted = False

        async def before_join():
            nonlocal attempted
            # 用户名和数字 ID 的 peer 解析先完成，直到实际写 RPC 前才扣额度。
            try:
                rejected = await asyncio.to_thread(
                    _reserve_join,
                    quota_path,
                    identity,
                    action.daily_limit,
                    action.min_interval_seconds,
                )
            except (OSError, sqlite3.Error):
                raise JoinChatError(
                    JoinChatResult(
                        JoinChatStatus.FAILED, "无法记录账号加群配额，已停止"
                    )
                ) from None
            if rejected is not None:
                raise JoinChatError(rejected)
            mark_operation_attempted()
            attempted = True

        token = join_chat_before_rpc.set(before_join)
        try:
            if not isinstance(runner.app, Client):
                await before_join()
            result = await runner.app.join_chat(target)
        except JoinChatError as exc:
            return exc.result
        except errors.Flood as exc:
            # 服务端明确拒绝本次请求，只有这类写入失败才允许网关退避后重试。
            # 使用 420 基类覆盖 SlowmodeWait / FloodTestPhoneWait 等变体。
            seconds = max(1, exc.value) if isinstance(exc.value, int) else 1
            try:
                await asyncio.to_thread(
                    _persist_join_cooldown, quota_path, identity, time() + seconds
                )
            except (OSError, sqlite3.Error):
                # 持久记录失败仍须让统一 RateLimitManager 登记本进程冷却。
                runner.log(
                    "无法持久化加群冷却，当前进程仍会执行 Telegram 退避",
                    level="WARNING",
                )
            raise errors.FloodWait(value=seconds) from None
        except Exception as exc:
            if not attempted and isinstance(exc, (OSError, TimeoutError)):
                # 解析 peer 尚未发出 join 写入，允许网关有界退避。
                if isinstance(exc, TimeoutError):
                    raise TimeoutError("解析加群目标超时") from None
                raise ConnectionError("解析加群目标时网络连接失败") from None
            if not attempted:
                if isinstance(target, int) and isinstance(
                    exc, (errors.PeerIdInvalid, ValueError)
                ):
                    return JoinChatResult(
                        JoinChatStatus.NEEDS_MANUAL,
                        "当前账号尚无法解析群组 ID，请提供可用邀请链接或在 Telegram 客户端处理",
                    )
                if isinstance(exc, ValueError):
                    return _FAILED
            known_result = _classify_join_error(exc)
            if known_result is not None:
                return known_result
            raise UnknownOperationResult(
                "加群请求结果不确定，请在 Telegram 客户端检查"
            ) from None
        finally:
            join_chat_before_rpc.reset(token)

        if isinstance(result, (types.ChatJoinResultSuccess, types.Chat)):
            return _JOINED
        if isinstance(result, types.ChatJoinResultRequestSent):
            return _PENDING
        if isinstance(result, types.ChatJoinResultGuardBotApprovalRequired):
            return _MANUAL
        if isinstance(result, types.ChatJoinResultDeclined):
            return _FAILED
        raise UnknownOperationResult("Telegram 未返回可确认的加群结果，请在客户端检查")

    options = {
        "allow_retry": budget > 1,
        "max_attempts": budget,
        "inline_flood_wait_cap_seconds": MAX_INLINE_JOIN_WAIT_SECONDS,
    }
    try:
        if binding is not None:
            return await binding.execute_write(join, **options)
        async with get_client_lock(f"join_chat:{identity}"):
            return await runtime.rate_limiter.execute(account, join, **options)
    except FloodWaitActiveError as exc:
        return _flood_wait_result(exc.value)
    except (UnknownOperationResult, ReplaySideEffectBlockedError):
        raise
    except Exception:
        return JoinChatResult(JoinChatStatus.FAILED, "无法执行加群请求，请检查账号连接")
