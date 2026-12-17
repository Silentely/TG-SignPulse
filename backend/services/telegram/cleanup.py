"""账号手动清理写服务，单次 RPC、账号串行与共享 FloodWait 冷却。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from pyrogram import errors, raw

from backend.services.sign_task_chats import map_pyrogram_chat
from backend.utils.account_locks import (
    AccountLockTimeout,
    acquire_account_lock_with_timeout,
)
from tg_signer.core.gateway.rate_limit import FloodWaitActiveError
from tg_signer.core.gateway.runtime import (
    build_account_client_spec,
    get_gateway_runtime,
)
from tg_signer.core.kurigram_compat import cleanup_rpc_scope

_CLEANUP_TIMEOUT_SECONDS = 30.0
_LOCK_TIMEOUT_SECONDS = 5.0
_GROUP_TYPES = {"group", "supergroup", "forum", "channel"}
_USER_TYPES = {"bot", "private"}


def _result(account, target, operation, status, code, message, **extra):
    return {
        "account_name": account,
        "target_id": target,
        "operation": operation,
        "status": status,
        "code": code,
        "message": message,
        **extra,
    }


def _classify_failure(exc, operation, attempted):
    """只返回固定错误码和说明，RPC 原文可能带会话或代理信息。"""
    if (
        attempted
        and operation == "leave_chat"
        and isinstance(exc, (errors.UserNotParticipant, errors.ChannelPrivate))
    ):
        return "success", "ALREADY_LEFT", "账号已不在该群组或频道"
    if attempted and operation == "block_user" and isinstance(exc, errors.UserBlocked):
        return "success", "ALREADY_BLOCKED", "目标已被屏蔽"
    if isinstance(exc, errors.Unauthorized):
        return "failed", "ACCOUNT_SESSION_INVALID", "账号登录已失效，请重新登录"
    if isinstance(exc, errors.Forbidden) or (
        not attempted and isinstance(exc, PermissionError)
    ):
        return "failed", "PERMISSION_DENIED", "Telegram 拒绝操作，请检查账号权限"
    if isinstance(exc, errors.BadRequest):
        return "failed", "TARGET_INVALID", "Telegram 拒绝操作，请检查目标和账号权限"
    if isinstance(exc, AccountLockTimeout):
        return "failed", "ACCOUNT_BUSY", "账号正在使用中，请稍后重新确认操作"
    if attempted:
        return (
            "manual_review",
            "RESULT_UNKNOWN",
            "操作结果无法确认，请在 Telegram 客户端人工核查",
        )
    return (
        "failed",
        "ACCOUNT_UNAVAILABLE",
        "无法连接账号或解析目标，请检查账号状态和代理",
    )


def _cleanup_query(peer, operation):
    # 与 SDK leave_chat(delete=False) / block_user 使用相同的 RPC。
    # 显式 invoke 参数避免 SDK 在超时后内部重发写入。
    if operation == "leave_chat":
        if isinstance(peer, raw.types.InputPeerChannel):
            return raw.functions.channels.LeaveChannel(channel=peer)
        if isinstance(peer, raw.types.InputPeerChat):
            return raw.functions.messages.DeleteChatUser(
                chat_id=peer.chat_id,
                user_id=raw.types.InputUserSelf(),
                revoke_history=False,
            )
    if operation == "block_user" and isinstance(peer, raw.types.InputPeerUser):
        return raw.functions.contacts.Block(id=peer)
    return None


def _client_spec(account_name, client, session_dir):
    # 与签到及监听的绑定规格一致，设备画像由引用计数客户端持有。
    return build_account_client_spec(
        account_name,
        workdir=session_dir,
        in_memory=bool(client.in_memory),
        session_string=client.session_string,
        proxy=getattr(client, "proxy", None),
        api_id=getattr(client, "api_id", None),
        api_hash=getattr(client, "api_hash", None),
        no_updates=getattr(client, "no_updates", None),
    )


def _flood_seconds(exc):
    if isinstance(exc, ConnectionError):
        exc = exc.__cause__
    if isinstance(exc, errors.Flood):
        return max(1, exc.value) if isinstance(exc.value, int) else 1
    return None


async def _resolve_cleanup_peer(client, target_id):
    try:
        return await client.resolve_peer(target_id)
    except (
        errors.PeerIdInvalid,
        errors.ChannelInvalid,
        errors.ChannelPrivate,
        errors.ChatIdInvalid,
        errors.UserIdInvalid,
        ValueError,
    ):
        # 内存会话的 peer 缓存随连接关闭。使用执行连接中的会话列表重新预热。
        async for dialog in client.get_dialogs():
            if dialog.chat.id == target_id:
                return await client.resolve_peer(target_id)
        raise


class _CleanupAccountMissing(ValueError):
    pass


class TelegramCleanupMixin:
    @asynccontextmanager
    async def _cleanup_client(self, account_name, rate_limiter):
        async with acquire_account_lock_with_timeout(
            account_name, timeout=_LOCK_TIMEOUT_SECONDS
        ):
            if not self.account_exists(account_name):
                raise _CleanupAccountMissing
            rate_limiter.ensure_not_cooling_down(account_name)
            client, proxy = self._build_account_client(account_name, no_updates=True)
            await self.verify_account_proxy(account_name, proxy)
            async with client:
                with cleanup_rpc_scope():
                    yield client

    async def list_cleanup_targets(self, account_name: str) -> list[dict]:
        """读取 Telegram 实际会话，复用任务目标的会话映射。"""
        account_name = self._normalize_account_name(account_name)
        rate_limiter = get_gateway_runtime().rate_limiter

        flood_wait = None

        def record_flood(exc):
            seconds = _flood_seconds(exc)
            if seconds is None:
                return None
            until = rate_limiter.record_flood_wait(account_name, seconds)
            return FloodWaitActiveError(
                account_name, retry_after_seconds=seconds, cooldown_until=until
            )

        async def collect(client):
            own_id = getattr(getattr(client, "me", None), "id", None)
            targets = []
            seen = set()
            async for dialog in client.get_dialogs():
                chat = map_pyrogram_chat(dialog.chat)
                if chat is None or chat["id"] == own_id or chat["id"] in seen:
                    continue
                kind = chat["type"]
                if kind not in _GROUP_TYPES | _USER_TYPES:
                    continue
                seen.add(chat["id"])
                targets.append(
                    {
                        "id": chat["id"],
                        "title": chat["title"],
                        "type": kind,
                        "operation": "leave_chat"
                        if kind in _GROUP_TYPES
                        else "block_user",
                    }
                )
            return targets

        async def load():
            nonlocal flood_wait
            async with self._cleanup_client(account_name, rate_limiter) as client:
                try:
                    return await collect(client)
                except Exception as exc:
                    # Preserve Telegram's reply before disconnect can time out.
                    flood_wait = record_flood(exc)
                    raise

        try:
            return await asyncio.wait_for(load(), timeout=_CLEANUP_TIMEOUT_SECONDS)
        except Exception as exc:
            known_flood = flood_wait or record_flood(exc)
            if known_flood is not None:
                raise known_flood from None
            raise

    async def execute_cleanup_item(
        self, account_name: str, target_id: int, operation: str
    ) -> dict:
        """执行已确认的单项清理。调用方负责先持久化保守回执并去重请求。"""
        account_name = self._normalize_account_name(account_name)
        attempted = False
        outcome = None

        def result(status, code, message, **extra):
            return _result(
                account_name, target_id, operation, status, code, message, **extra
            )

        if (
            type(target_id) is not int
            or not 0 < abs(target_id) <= 2**53 - 1
            or operation not in {"leave_chat", "block_user"}
            or (operation == "leave_chat" and target_id > 0)
            or (operation == "block_user" and target_id < 0)
        ):
            return result("failed", "TARGET_TYPE_INVALID", "目标类型与清理操作不匹配")

        runtime = get_gateway_runtime()

        def cooldown(seconds):
            return result(
                "cooldown",
                "FLOOD_WAIT",
                "账号触发 Telegram 限流，请等待冷却后重新确认",
                retry_after_seconds=seconds,
            )

        async def run():
            nonlocal outcome
            # 同时尊重登录、重命名、删除等生命周期锁与 Gateway 写锁。
            async with self._cleanup_client(
                account_name, runtime.rate_limiter
            ) as client:
                binding = runtime.binding_for_client(client)
                if binding is None:
                    binding = await runtime.ensure_binding(
                        client,
                        _client_spec(account_name, client, self.session_dir),
                    )
                if binding is None:
                    return result(
                        "failed",
                        "GATEWAY_UNAVAILABLE",
                        "账号写入网关不可用，请检查网关设置后重新确认",
                    )

                async def write():
                    nonlocal attempted, outcome
                    try:
                        own_id = getattr(getattr(client, "me", None), "id", None)
                        query = None
                        if target_id != own_id:
                            peer = await _resolve_cleanup_peer(client, target_id)
                            query = _cleanup_query(peer, operation)
                        if query is None:
                            outcome = result(
                                "failed",
                                "TARGET_TYPE_INVALID",
                                "目标类型与清理操作不匹配",
                            )
                            return outcome
                        attempted = True
                        response = await client.invoke(
                            query,
                            retries=1,
                            timeout=15.0,
                            sleep_threshold=0,
                            retry_delay=0,
                        )
                        confirmed = (
                            response is True
                            if operation == "block_user"
                            else isinstance(response, raw.base.Updates)
                        )
                        if confirmed:
                            outcome = result(
                                "success",
                                "OK",
                                "已退出群组或频道"
                                if operation == "leave_chat"
                                else "已屏蔽目标",
                            )
                        else:
                            outcome = result(
                                "manual_review",
                                "RESULT_UNKNOWN",
                                "Telegram 未返回可确认结果，请在客户端人工核查",
                            )
                    except errors.Flood as exc:
                        seconds = exc.value if isinstance(exc.value, int) else 1
                        # 避免把可能包含敏感参数的 RPC 异常原文留在 Actor 中。
                        raise errors.FloodWait(max(1, seconds)) from None
                    except Exception as exc:
                        outcome = result(*_classify_failure(exc, operation, attempted))
                    return outcome

                try:
                    outcome = await binding.execute_write(write, allow_retry=False)
                except FloodWaitActiveError as exc:
                    # The Gateway has recorded the wait. Keep the result if disconnect fails.
                    outcome = cooldown(exc.retry_after_seconds)
            return outcome

        try:
            return await asyncio.wait_for(run(), timeout=_CLEANUP_TIMEOUT_SECONDS)
        except FloodWaitActiveError as exc:
            return outcome if outcome is not None else cooldown(exc.retry_after_seconds)
        except _CleanupAccountMissing:
            return result("failed", "ACCOUNT_NOT_FOUND", "账号不存在")
        except Exception as exc:
            seconds = _flood_seconds(exc)
            if seconds is not None:
                runtime.rate_limiter.record_flood_wait(account_name, seconds)
                if outcome is None and not attempted:
                    return cooldown(seconds)
            # 断开连接失败也不能覆盖服务器已经确认的执行结果。
            if outcome is not None:
                return outcome
            return result(*_classify_failure(exc, operation, attempted))
