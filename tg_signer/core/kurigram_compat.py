"""Centralized Kurigram (Pyrogram fork) compatibility patches.

All SDK monkey patches are isolated here with explicit justification:
1. ``SQLiteStorage.open`` patch (REQUIRED for kurigram==2.2.26):
   Enables WAL + busy_timeout=30000 and skips exclusive-lock VACUUM on Pyrogram
   session SQLite files ONLY. Does NOT touch global ``sqlite3.connect``.
2. ``BaseClient.invoke`` patch (REQUIRED for update-polling backpressure):
   Applies bounded concurrency for GetChannelDifference/GetDifference without
   truncating FloodWait to 3s and without silently forging empty updates on
   failure.
3. ``Session.START_TIMEOUT = 5``:
   Preserves handshake tolerance on slow proxies.
4. Session logger filter suppresses sensitive join and cleanup RPC payloads.
5. Known join approval errors are translated without relying on SDK diagnostics files.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import logging
import random
import sqlite3
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from threading import Lock
from typing import Any, Awaitable, Callable, Optional

from pyrogram.raw.core import Message, MsgContainer

from tg_signer.compat import BaseClient, Session, errors, patch_kurigram_compat, raw
from tg_signer.context_vars import interactive_debug
from tg_signer.utils import read_positive_float_env, read_positive_int_env

logger = logging.getLogger("tg-signer")

_STORAGE_CLASS_CANDIDATES = (("pyrogram.storage.sqlite_storage", "SQLiteStorage"),)
_ORIGINAL_SQLITE3_CONNECT = sqlite3.connect
_ORIGINAL_INVOKE = BaseClient.invoke
_INVOKE_SIGNATURE = inspect.signature(_ORIGINAL_INVOKE)
_MANAGED_RPC = ContextVar("managed_rpc_scope", default=False)
_CLEANUP_RPC_ACTIVE = ContextVar("cleanup_rpc_scope", default=False)
_PRIVATE_RPC_ACTIVE = ContextVar("private_rpc_scope", default=False)
join_chat_before_rpc: ContextVar[Optional[Callable[[], Awaitable[None]]]] = ContextVar(
    "join_chat_before_rpc", default=None
)
JOIN_APPROVAL_RPC_IDS = frozenset(
    {
        "CHAT_JOIN_REQUEST_PENDING",
        "CHAT_JOIN_PASSWORD_REQUIRED",
    }
)
_GET_CHANNEL_DIFF_SEMAPHORE = asyncio.Semaphore(50)


@dataclass
class InvokeDiagnostics:
    """Observable diagnostics for patched update-polling invocations."""

    flood_wait_events: int = 0
    last_flood_wait_seconds: Optional[float] = None
    update_poll_failures: int = 0
    last_error: Optional[str] = None


_INVOKE_DIAGNOSTICS = InvokeDiagnostics()
_FLOOD_WAIT_OBSERVER: Optional[Callable[[float, str], None]] = None


def get_invoke_diagnostics() -> InvokeDiagnostics:
    return _INVOKE_DIAGNOSTICS


def reset_invoke_diagnostics() -> None:
    _INVOKE_DIAGNOSTICS.flood_wait_events = 0
    _INVOKE_DIAGNOSTICS.last_flood_wait_seconds = None
    _INVOKE_DIAGNOSTICS.update_poll_failures = 0
    _INVOKE_DIAGNOSTICS.last_error = None


def register_flood_wait_observer(
    observer: Optional[Callable[[float, str], None]],
) -> None:
    """Register an optional callback ``(wait_seconds, query_name)`` on FloodWait."""
    global _FLOOD_WAIT_OBSERVER
    _FLOOD_WAIT_OBSERVER = observer


def connect_session_sqlite(*args: Any, **kwargs: Any) -> sqlite3.Connection:
    """Connect to a Pyrogram session SQLite file with >=30s timeout without patching global sqlite3."""
    from tg_signer.atomic_io import ensure_sqlite_permissions

    if "timeout" in kwargs:
        if kwargs["timeout"] < 30:
            kwargs["timeout"] = 30
    else:
        kwargs["timeout"] = 30
    conn = _ORIGINAL_SQLITE3_CONNECT(*args, **kwargs)
    db_target = args[0] if args else kwargs.get("database")
    if db_target is not None:
        ensure_sqlite_permissions(db_target, 0o600)
    return conn


def _patch_storage_open(storage_cls: Any) -> None:
    if getattr(storage_cls.open, "_tg_signpulse_wal_patched", False):
        return
    original_open = storage_cls.open

    async def _patched_open(self: Any) -> Any:
        if getattr(self, "in_memory", False):
            return await original_open(self)

        from tg_signer.atomic_io import ensure_sqlite_permissions

        path = self.database
        file_exists = hasattr(path, "is_file") and path.is_file()

        self.conn = connect_session_sqlite(
            str(path), timeout=30, check_same_thread=False
        )

        try:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA busy_timeout=30000")
        except Exception as exc:
            logger.warning("会话存储启用 WAL 失败: %s", exc)

        result = self.create() if not file_exists else self.update()
        if inspect.isawaitable(result):
            await result
        ensure_sqlite_permissions(str(path), 0o600)

    _patched_open._tg_signpulse_wal_patched = True  # type: ignore[attr-defined]
    storage_cls.open = _patched_open


def install_storage_open_patch(
    candidates: Optional[tuple[tuple[str, str], ...]] = None,
) -> bool:
    """Install WAL + busy_timeout + skip-VACUUM patch on Kurigram SQLiteStorage."""
    target_candidates = (
        candidates if candidates is not None else _STORAGE_CLASS_CANDIDATES
    )
    patched = False
    for module_path, class_name in target_candidates:
        try:
            module = importlib.import_module(module_path)
        except ImportError:
            continue
        storage_cls = getattr(module, class_name, None)
        if storage_cls is None or not hasattr(storage_cls, "open"):
            continue
        _patch_storage_open(storage_cls)
        patched = True
    if not patched:
        logger.warning(
            "未能定位会话存储类，WAL/busy_timeout 与跳过 VACUUM 的优化未生效（候选: %s）",
            ", ".join(f"{m}.{c}" for m, c in target_candidates),
        )
    return patched


def _extract_flood_wait_seconds(exc: BaseException) -> Optional[float]:
    val = getattr(exc, "value", None)
    if isinstance(val, (int, float)) and val >= 0:
        return float(val)
    return None


@contextmanager
def managed_rpc_scope(active: bool = True):
    """让受管回调内的 SDK 调用使用网关的重试预算。"""
    token = _MANAGED_RPC.set(active)
    try:
        yield
    finally:
        _MANAGED_RPC.reset(token)


def managed_rpc_active() -> bool:
    return _MANAGED_RPC.get()


@contextmanager
def cleanup_rpc_scope():
    """Expose dialog FloodWait and protect peer resolution payloads during cleanup."""
    token = _CLEANUP_RPC_ACTIVE.set(True)
    try:
        yield
    finally:
        _CLEANUP_RPC_ACTIVE.reset(token)


@contextmanager
def private_rpc_scope():
    """屏蔽敏感操作的 MTProto 请求及对应响应正文。"""
    token = _PRIVATE_RPC_ACTIVE.set(True)
    try:
        yield
    finally:
        _PRIVATE_RPC_ACTIVE.reset(token)


async def patched_invoke(
    self: Any,
    query: Any,
    *args: Any,
    invoke_fn: Optional[Callable[..., Any]] = None,
    **kwargs: Any,
) -> Any:
    """Patched BaseClient.invoke for update-polling backpressure without silent data loss.

    - Respects real FloodWait seconds up to ``TG_UPDATES_MAX_FLOOD_WAIT_SECONDS``
      (default 30s); longer FloodWaits are reported and propagated instead of
      being truncated to 3 seconds.
    - Never silently forges ``ChannelDifferenceEmpty`` or ``DifferenceEmpty``
      when retries are exhausted; logs an explicit error and raises the real
      exception so callers/monitors can detect sync gaps.
    """
    delegate = invoke_fn or _ORIGINAL_INVOKE
    if _CLEANUP_RPC_ACTIVE.get() and isinstance(
        query, raw.functions.messages.GetDialogs
    ):
        # Kurigram 2.2.26 hardcodes sleep_threshold=60 in get_dialogs().
        kwargs["sleep_threshold"] = 0
    if interactive_debug.get():
        # 调试步骤由上层 Intent 守卫控制，SDK 不得隐式重发或在锁内长时间退避。
        kwargs.update(retries=1, sleep_threshold=0, retry_delay=0)
    before_join = join_chat_before_rpc.get()
    if before_join is not None and isinstance(
        query,
        (raw.functions.channels.JoinChannel, raw.functions.messages.ImportChatInvite),
    ):
        await before_join()
        # Kurigram 2.2.26 的 retries 是总尝试次数，1 表示只发一次。
        kwargs.update(retries=1, sleep_threshold=0, retry_delay=0)
    if isinstance(
        query,
        (
            raw.functions.updates.GetChannelDifference,
            raw.functions.updates.GetDifference,
        ),
    ):
        kwargs.setdefault("sleep_threshold", 0)
        invoke_retries = read_positive_int_env(
            "TG_UPDATES_INVOKE_RETRIES", 1, minimum=1
        )
        kwargs["retries"] = invoke_retries
        updates_timeout = read_positive_float_env(
            "TG_UPDATES_TIMEOUT", 10.0, minimum=2.0
        )
        kwargs.setdefault("timeout", updates_timeout)

        max_retries = read_positive_int_env("TG_UPDATES_MAX_RETRIES", 2, minimum=0)
        max_inline_flood_wait = read_positive_float_env(
            "TG_UPDATES_MAX_FLOOD_WAIT_SECONDS", 30.0, minimum=1.0
        )
        base_delay = 1.0
        query_name = type(query).__name__

        async with _GET_CHANNEL_DIFF_SEMAPHORE:
            for attempt in range(max_retries + 1):
                try:
                    return await delegate(self, query, *args, **kwargs)
                except Exception as exc:
                    err_str = str(exc).lower()
                    is_flood = (
                        "floodwait" in type(exc).__name__.lower()
                        or "flood_wait" in err_str
                        or "flood" in err_str
                    )
                    if is_flood:
                        wait_seconds = _extract_flood_wait_seconds(exc)
                        _INVOKE_DIAGNOSTICS.flood_wait_events += 1
                        _INVOKE_DIAGNOSTICS.last_flood_wait_seconds = wait_seconds
                        _INVOKE_DIAGNOSTICS.last_error = str(exc)
                        if (
                            _FLOOD_WAIT_OBSERVER is not None
                            and wait_seconds is not None
                        ):
                            try:
                                _FLOOD_WAIT_OBSERVER(wait_seconds, query_name)
                            except Exception:
                                pass
                        if (
                            wait_seconds is not None
                            and wait_seconds <= max_inline_flood_wait
                            and attempt < max_retries
                        ):
                            logger.warning(
                                "FloodWait on %s: waiting full %ss (attempt %s/%s)",
                                query_name,
                                wait_seconds,
                                attempt + 1,
                                max_retries + 1,
                            )
                            await asyncio.sleep(wait_seconds)
                            continue
                        logger.warning(
                            "Propagating FloodWait on %s (wait=%ss, inline_cap=%ss) without truncating or forging empty updates",
                            query_name,
                            wait_seconds,
                            max_inline_flood_wait,
                        )
                        _INVOKE_DIAGNOSTICS.update_poll_failures += 1
                        raise

                    is_transient = (
                        isinstance(
                            exc, (asyncio.TimeoutError, TimeoutError, ConnectionError)
                        )
                        or "timeout" in err_str
                        or "connection" in err_str
                        or "network" in err_str
                    )
                    if is_transient:
                        if attempt < max_retries:
                            delay = base_delay * (2**attempt) + random.uniform(0, 1)
                            await asyncio.sleep(delay)
                            continue
                        _INVOKE_DIAGNOSTICS.update_poll_failures += 1
                        _INVOKE_DIAGNOSTICS.last_error = str(exc)
                        logger.error(
                            "Update polling failed for %s after %s attempt(s); "
                            "propagating error instead of forging empty updates: %s",
                            query_name,
                            max_retries + 1,
                            exc,
                        )
                    raise
    if (
        managed_rpc_active()
        and not _CLEANUP_RPC_ACTIVE.get()
        and before_join is None
        and not interactive_debug.get()
    ):
        if args:
            call = _INVOKE_SIGNATURE.bind(self, query, *args, **kwargs)
            call.arguments.update(retries=1, sleep_threshold=0, retry_delay=0)
            return await delegate(*call.args, **call.kwargs)
        kwargs.update(retries=1, sleep_threshold=0, retry_delay=0)
    return await delegate(self, query, *args, **kwargs)


_SENSITIVE_REQUESTS = (
    raw.functions.channels.JoinChannel,
    raw.functions.messages.ImportChatInvite,
    raw.functions.messages.GetDialogs,
    raw.functions.contacts.Block,
    raw.functions.channels.LeaveChannel,
    raw.functions.messages.DeleteChatUser,
)
_CLEANUP_PEER_REQUESTS = (
    raw.functions.channels.GetChannels,
    raw.functions.messages.GetChats,
    raw.functions.users.GetUsers,
)
# Responses are logged by a separate SDK task. Correlate by MTProto request ID,
# with a bounded history so unanswered requests and retries cannot grow it.
_SENSITIVE_REQUEST_IDS: OrderedDict[int, None] = OrderedDict()
_MAX_SENSITIVE_REQUEST_IDS = 4096
_SENSITIVE_REQUEST_IDS_LOCK = Lock()


def _contains_sensitive_response(body: Any) -> bool:
    if isinstance(body, MsgContainer):
        return any(
            _contains_sensitive_response(message.body) for message in body.messages
        )
    if isinstance(body, raw.types.RpcResult):
        return (
            body.req_msg_id in _SENSITIVE_REQUEST_IDS
            or _contains_sensitive_response(body.result)
        )
    return isinstance(body, raw.base.messages.Dialogs)


def _filter_sensitive_rpc_payload(record: logging.LogRecord) -> bool:
    if (
        record.levelno != logging.DEBUG
        or record.msg not in ("Sent: %s", "Received: %s")
        or not isinstance(record.args, tuple)
        or len(record.args) != 1
        or not isinstance(record.args[0], Message)
    ):
        return True

    envelope = record.args[0]
    if record.msg == "Received: %s":
        with _SENSITIVE_REQUEST_IDS_LOCK:
            return not _contains_sensitive_response(envelope.body)

    # Unwrap MTProto modifiers such as InvokeWithoutUpdates and InvokeWithTakeout.
    query = envelope.body
    while query is not None:
        if (
            _PRIVATE_RPC_ACTIVE.get()
            or isinstance(query, _SENSITIVE_REQUESTS)
            or (_CLEANUP_RPC_ACTIVE.get() and isinstance(query, _CLEANUP_PEER_REQUESTS))
        ):
            with _SENSITIVE_REQUEST_IDS_LOCK:
                _SENSITIVE_REQUEST_IDS[envelope.msg_id] = None
                _SENSITIVE_REQUEST_IDS.move_to_end(envelope.msg_id)
                if len(_SENSITIVE_REQUEST_IDS) > _MAX_SENSITIVE_REQUEST_IDS:
                    _SENSITIVE_REQUEST_IDS.popitem(last=False)
            return False
        query = getattr(query, "query", None)
    return True


def _install_join_approval_rpc_patch() -> None:
    original = getattr(errors.RPCError, "raise_it", None)
    if original is None or getattr(
        original, "_tg_signpulse_join_approval_patched", False
    ):
        return

    def raise_it(rpc_error: Any, rpc_type: type) -> None:
        join_rpc = rpc_type in (
            raw.functions.channels.JoinChannel,
            raw.functions.messages.ImportChatInvite,
        ) or (
            join_chat_before_rpc.get() is not None
            and rpc_type
            in (
                raw.functions.InvokeWithoutUpdates,
                raw.functions.InvokeWithTakeout,
            )
        )
        if not join_rpc:
            original(rpc_error, rpc_type)
            return

        code = rpc_error.error_code
        rpc_id = rpc_error.error_message
        if abs(code) != 400 or rpc_id not in JOIN_APPROVAL_RPC_IDS:
            try:
                original(rpc_error, rpc_type)
                return
            except OSError:
                # 上游未知 ID 的诊断写入失败时，从已收到的 TL 错误还原异常。
                pass
        category = {
            400: errors.BadRequest,
            401: errors.Unauthorized,
            403: errors.Forbidden,
        }.get(abs(code), errors.RPCError)
        raise category(
            value=f"[{abs(code)} {rpc_id}]",
            rpc_name=rpc_type.QUALNAME,
            is_signed=code < 0,
        ) from None

    raise_it._tg_signpulse_join_approval_patched = True
    errors.RPCError.raise_it = staticmethod(raise_it)


def install_all_kurigram_patches() -> None:
    """Install all vetted Kurigram compatibility patches idempotently."""
    patch_kurigram_compat()
    install_storage_open_patch()
    _install_join_approval_rpc_patch()
    Session.START_TIMEOUT = 5
    logging.getLogger(Session.__module__).addFilter(_filter_sensitive_rpc_payload)
    if not getattr(BaseClient.invoke, "_tg_signpulse_invoke_patched", False):
        patched_invoke._tg_signpulse_invoke_patched = True  # type: ignore[attr-defined]
        BaseClient.invoke = patched_invoke
