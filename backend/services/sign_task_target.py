"""Read-only resolution of a task target with its source Telegram account."""

from __future__ import annotations

import asyncio
import logging
import re
from urllib.parse import unquote

from pyrogram import errors, raw, utils

from backend.services.sign_task_chats import map_pyrogram_chat
from backend.utils.account_locks import acquire_account_lock_with_timeout
from backend.utils.names import validate_storage_name
from tg_signer.compat import is_session_invalid_error
from tg_signer.core.peer_resolver import (
    PeerResolveError,
    TargetPeerInaccessible,
    resolve_peer_id,
)

logger = logging.getLogger(__name__)
_MAX_SAFE_CHAT_ID = 2**53 - 1
_LOOKUP_TIMEOUT = 15.0
_USERNAME = r"[a-zA-Z][a-zA-Z0-9_]{0,31}"
_PUBLIC_LINK = re.compile(rf"(?:https?://)?t\.me/({_USERNAME})/?(?:\?([^\s#]*))?", re.I)
_PRIVATE_LINK = re.compile(r"(?:https?://)?t\.me/(?:\+|joinchat(?:[/?#]|$))", re.I)


class TargetResolutionError(ValueError):
    """Stable API error code for a rejected lookup."""


def parse_target(value: str) -> tuple[int | str, str | None]:
    value = value.strip()
    if re.fullmatch(r"-?[0-9]{1,16}", value):
        chat_id = int(value)
        if 0 < abs(chat_id) <= _MAX_SAFE_CHAT_ID:
            try:
                utils.get_peer_type(chat_id)
            except ValueError as exc:
                raise TargetResolutionError("TARGET_INVALID") from exc
            return chat_id, None
    if re.fullmatch(rf"@{_USERNAME}", value):
        return value, None
    if _PRIVATE_LINK.match(value):
        raise TargetResolutionError("TARGET_INVITE_LINK")
    match = _PUBLIC_LINK.fullmatch(value)
    if match:
        username, query = match.groups()
        if query is None:
            return f"@{username}", None
        start = re.fullmatch(r"start=([^&]+)", query)
        if start:
            parameter = unquote(start[1])
            if re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", parameter):
                return f"@{username}", parameter
    raise TargetResolutionError("TARGET_INVALID")


def _error_code(exc: Exception) -> str:
    failures = (
        [error for _, error in exc.attempts]
        if isinstance(exc, PeerResolveError)
        else [exc]
    )
    if any(is_session_invalid_error(error) for error in failures):
        return "ACCOUNT_SESSION_INVALID"
    if any(isinstance(error, TargetPeerInaccessible) for error in failures):
        return "TARGET_INACCESSIBLE"
    invalid = (
        errors.UsernameInvalid,
        errors.UsernameNotOccupied,
        errors.InputUserDeactivated,
    )
    if any(isinstance(error, invalid) for error in failures):
        return "TARGET_INVALID"
    inaccessible = (
        errors.Forbidden,
        errors.ChannelPrivate,
        errors.ChannelInvalid,
        errors.ChatIdInvalid,
        errors.PeerIdInvalid,
        errors.UserIdInvalid,
        errors.UserIsBlocked,
        errors.UserBlocked,
    )
    if failures and all(isinstance(error, inaccessible) for error in failures):
        return "TARGET_INACCESSIBLE"
    return "TARGET_TEMPORARY_ERROR"


async def resolve_sign_task_target(account_name: str, value: str) -> dict:
    from backend.services.telegram import get_telegram_service

    target, parameter = parse_target(value)
    try:
        account_name = validate_storage_name(account_name, field_name="account_name")
    except ValueError as exc:
        raise TargetResolutionError("ACCOUNT_SESSION_INVALID") from exc
    service = get_telegram_service()
    if not service.account_exists(account_name):
        raise TargetResolutionError("ACCOUNT_SESSION_INVALID")

    try:
        client, proxy = service._build_account_client(account_name, no_updates=True)
    except FileNotFoundError as exc:
        raise TargetResolutionError("ACCOUNT_SESSION_INVALID") from exc
    except ValueError as exc:
        code = (
            "ACCOUNT_SESSION_INVALID"
            if "session_string" in str(exc)
            else _error_code(exc)
        )
        raise TargetResolutionError(code) from exc
    except Exception as exc:
        logger.warning("目标解析客户端初始化失败 (%s)", type(exc).__name__)
        raise TargetResolutionError(_error_code(exc)) from exc

    async def fetch_chat():
        if isinstance(target, int):
            resolution = await resolve_peer_id(client, target, exact_id=True)
            chat_id, chat = target, resolution.chat
        else:
            # 向 Telegram 确认用户名当前的归属，避免使用过期的本地映射。
            resolved = await client.invoke(
                raw.functions.contacts.ResolveUsername(username=target[1:])
            )
            chat_id = utils.get_peer_id(resolved.peer)
            chat = await client.get_chat(chat_id)

        if (
            not 0 < abs(chat_id) <= _MAX_SAFE_CHAT_ID
            or getattr(chat, "id", None) != chat_id
            or getattr(chat, "is_blocked", False)
            or getattr(chat, "is_banned", False)
        ):
            raise TargetPeerInaccessible(f"当前账号无法访问目标 chat_id={chat_id}")
        return chat

    inaccessible_error: Exception | None = None

    async def lookup():
        nonlocal inaccessible_error
        await service.verify_account_proxy(account_name, proxy)
        async with acquire_account_lock_with_timeout(
            account_name, timeout=_LOOKUP_TIMEOUT
        ):
            async with client:
                try:
                    return await fetch_chat()
                except Exception as exc:
                    # 客户端退出可能耗尽总时限，先保留已确认的不可达原因。
                    if _error_code(exc) == "TARGET_INACCESSIBLE":
                        inaccessible_error = exc
                    raise

    try:
        chat = await asyncio.wait_for(lookup(), timeout=_LOOKUP_TIMEOUT)
    except Exception as exc:
        if inaccessible_error is not None:
            raise TargetResolutionError("TARGET_INACCESSIBLE") from inaccessible_error
        code = _error_code(exc)
        if code == "TARGET_TEMPORARY_ERROR":
            logger.warning("目标解析暂时失败 (%s)", type(exc).__name__)
        raise TargetResolutionError(code) from exc

    info = map_pyrogram_chat(chat)
    if parameter and info["type"] != "bot":
        raise TargetResolutionError("TARGET_INVALID")
    if isinstance(target, str):
        info["username"] = target[1:]
    return {**info, "start_command": f"/start {parameter}" if parameter else None}
