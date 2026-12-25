"""
账号会话（Chat）缓存检索与 dialog 映射

从 SignTaskService 抽离的纯逻辑，便于单测；网络拉取仍由服务类负责。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, MutableMapping, Optional

# re-export：api 凭据解析为 telegram 包公共逻辑，保留旧导入路径兼容。
# 注意：不能在此处模块级导入 telegram.credentials —— telegram/accounts 会
# 回头导入本模块（is_invalid_session_error），模块级环会导致部分测试/入口
# 直接导入本模块时 ImportError；改为使用处延迟导入
from backend.utils.atomic_io import write_json_atomic

# 判定实现收敛到 tg_signer（唯一实现），本模块仅保留后端公共入口名
from tg_signer.compat import is_session_invalid_error as _is_session_invalid_error

_logger = logging.getLogger("backend.sign_task_chats")

# 会话列表缓存有效期（秒）：Telegram 会话可能新增，超过 TTL 强制刷新
# 避免新会话在面板上永不出现；环境变量可覆盖
CHATS_CACHE_TTL_SECONDS = int(os.getenv("CHATS_CACHE_TTL_SECONDS", "1800") or "1800")


def _chats_cache_expired(cache_file: Path, now: Optional[float] = None) -> bool:
    """按文件 mtime 判断缓存是否过期（纯本地，不触发网络）。"""
    try:
        mtime = cache_file.stat().st_mtime
    except OSError:
        return True
    return (now if now is not None else time.time()) - mtime > CHATS_CACHE_TTL_SECONDS


def clamp_chat_search_page(limit: Any, offset: Any) -> tuple[int, int]:
    """规范化分页参数。"""
    try:
        lim = int(limit)
    except (TypeError, ValueError):
        lim = 50
    try:
        off = int(offset)
    except (TypeError, ValueError):
        off = 0
    return max(1, min(lim, 200)), max(0, off)


def empty_chat_search_page(*, limit: int = 50, offset: int = 0) -> Dict[str, Any]:
    limit, offset = clamp_chat_search_page(limit, offset)
    return {"items": [], "total": 0, "limit": limit, "offset": offset}


def search_chats_in_cache(
    data: Any,
    query: str,
    *,
    limit: int = 50,
    offset: int = 0,
) -> Dict[str, Any]:
    """
    在已加载的 chats 列表中按关键词分页搜索。

    - 数字 / -100 前缀：按 id 子串匹配
    - 其它：title / username 不区分大小写包含
    """
    limit, offset = clamp_chat_search_page(limit, offset)
    if not isinstance(data, list):
        return empty_chat_search_page(limit=limit, offset=offset)

    q = (query or "").strip()
    if not q:
        total = len(data)
        return {
            "items": data[offset : offset + limit],
            "total": total,
            "limit": limit,
            "offset": offset,
        }

    is_numeric = q.lstrip("-").isdigit()
    if is_numeric or q.startswith("-100"):

        def match(chat: Dict[str, Any]) -> bool:
            if not isinstance(chat, dict):
                return False
            chat_id = chat.get("id")
            if chat_id is not None and q in str(chat_id):
                return True
            title = str(chat.get("title") or "").lower()
            username = str(chat.get("username") or "").lower()
            return q.lower() in title or q.lower() in username

    else:
        q_lower = q.lower()

        def match(chat: Dict[str, Any]) -> bool:
            if not isinstance(chat, dict):
                return False
            title = (chat.get("title") or "").lower()
            username = (chat.get("username") or "").lower()
            return q_lower in title or q_lower in username

    filtered = [c for c in data if match(c)]
    total = len(filtered)
    return {
        "items": filtered[offset : offset + limit],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


def load_chats_cache_file(cache_file: Path) -> Optional[List[Dict[str, Any]]]:
    """读取 chats_cache.json；失败或非 list 返回 None。"""
    if not cache_file.exists():
        return None
    try:
        with open(cache_file, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (
        OSError,
        json.JSONDecodeError,
        UnicodeDecodeError,
        TypeError,
        ValueError,
    ) as exc:
        # 缓存损坏：后续会触发全量 get_dialogs 拉取，属异常路径需留痕
        _logger.warning("读取 chat 缓存失败 %s: %s", cache_file, exc)
        return None
    if not isinstance(data, list):
        _logger.warning("读取 chat 缓存失败 %s: 内容非列表", cache_file)
        return None
    return data


def validate_chat_id(chat_id: Any) -> int:
    """校验并转换 Telegram chat_id。

    合法值：
    - 正整数（用户/机器人）：如 123456
    - 负整数（超级群/频道）：如 -1001234567890
    - 对应的数字字符串形式：如 "123456", "-1001234567890"

    非法值（抛出 ValueError）：
    - 0 或 "0"（严禁使用 chat_id > 0 规则误杀负数频道）
    - None、空字符串、纯空白字符
    - 布尔值（Python 中 True == 1, False == 0）
    - 非数字字符串或无法转换为整数的类型
    """
    if chat_id is None:
        raise ValueError("chat_id 不能为空")
    if isinstance(chat_id, bool):
        raise ValueError(f"chat_id 必须为整数，收到布尔值: {chat_id}")
    if isinstance(chat_id, str):
        chat_id = chat_id.strip()
        if not chat_id:
            raise ValueError("chat_id 不能为空")
        try:
            val = int(chat_id)
        except (ValueError, TypeError):
            raise ValueError(f"chat_id 必须为有效整数，收到: {chat_id}")
    elif isinstance(chat_id, int):
        val = chat_id
    else:
        try:
            val = int(chat_id)
        except (ValueError, TypeError):
            raise ValueError(f"chat_id 必须为整数，收到: {chat_id}")

    if val == 0:
        raise ValueError("chat_id 不能为 0（正数为用户/机器人，负数为频道/群组）")
    return val


def _normalize_chat_id(val: Any) -> Optional[int | str]:
    """统一解析 chat_id，优先转为 int。若为非法值返回 None。"""
    if val is None or val == "" or isinstance(val, bool):
        return None
    try:
        parsed = int(val)
        if parsed == 0:
            return None
        return parsed
    except (ValueError, TypeError):
        s = str(val).strip()
        return s if s else None


def _is_existing_newer(
    existing_chat: Dict[str, Any], fresh_chat: Dict[str, Any]
) -> bool:
    """仅当双方均包含 updated_at 且 existing 明确大于 fresh 时返回 True。"""
    exist_up = existing_chat.get("updated_at")
    fresh_up = fresh_chat.get("updated_at")
    if exist_up is not None and fresh_up is not None:
        try:
            return exist_up > fresh_up
        except TypeError:
            return False
    return False


def merge_chats_cache(
    existing_chats: Optional[List[Dict[str, Any]]],
    fresh_chats: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """合并本地缓存与新拉取的会话列表。

    - 主键为 id（兼容 int 与 str 表示）。
    - 冲突时 fresh 优先（若双方均有 updated_at 且旧数据明确更新，则旧数据胜出；否则 fresh 胜出）。
    - 历史缓存中不在 fresh 列表的会话必须完整保留。
    """
    if not existing_chats and not fresh_chats:
        return []
    if not existing_chats:
        return [dict(c) for c in (fresh_chats or []) if isinstance(c, dict)]
    if not fresh_chats:
        return [dict(c) for c in (existing_chats or []) if isinstance(c, dict)]

    merged: Dict[Any, Dict[str, Any]] = {}
    order: List[Any] = []

    # 1. 放入 fresh_chats，保持新鲜度与最新 Telegram dialogs 顺序
    for c in fresh_chats:
        if not isinstance(c, dict):
            continue
        key = _normalize_chat_id(c.get("id"))
        if key is None:
            continue
        if key not in merged:
            order.append(key)
        chat_copy = dict(c)
        if isinstance(key, int):
            chat_copy["id"] = key
        merged[key] = chat_copy

    # 2. 合并 existing_chats
    for c in existing_chats:
        if not isinstance(c, dict):
            continue
        key = _normalize_chat_id(c.get("id"))
        if key is None:
            continue
        chat_copy = dict(c)
        if isinstance(key, int):
            chat_copy["id"] = key

        if key not in merged:
            # 历史会话未在 fresh 中出现，保留
            order.append(key)
            merged[key] = chat_copy
        else:
            if _is_existing_newer(chat_copy, merged[key]):
                merged[key] = chat_copy

    return [merged[k] for k in order]


def save_chats_cache_file(
    cache_file: Path,
    chats: List[Dict[str, Any]],
    *,
    merge_existing: bool = True,
) -> bool:
    """写入 chats 缓存；失败返回 False。

    默认会读取 cache_file 中现存缓存进行 merge_chats_cache，确保历史会话不丢失。
    若显式指定 merge_existing=False 则直接全量写入 chats。
    """
    try:
        final_chats = chats
        if merge_existing and cache_file.exists():
            existing = load_chats_cache_file(cache_file)
            if existing:
                final_chats = merge_chats_cache(existing, chats)
        write_json_atomic(cache_file, final_chats)
        return True
    except (OSError, TypeError, ValueError) as exc:
        _logger.warning("保存 chat 缓存失败 %s: %s", cache_file, exc)
        return False


def resolve_account_session_for_chats(
    account_name: str,
    *,
    session_dir: Path,
    session_mode: str,
    get_session_string,
    load_session_string_file_fn,
) -> Dict[str, Any]:
    """
    解析刷新会话列表所需的 session 参数。

    返回 dict:
      session_string, fallback_session_string, used_fallback_session, session_file
    失败抛 ValueError。
    """
    session_file = session_dir / f"{account_name}.session"
    session_string = None
    fallback_session_string = None
    used_fallback_session = False

    if session_mode == "string":
        session_string = get_session_string(
            account_name
        ) or load_session_string_file_fn(session_dir, account_name)
        if not session_string:
            raise ValueError(f"账号 {account_name} 登录已失效，请重新登录")
    else:
        fallback_session_string = get_session_string(
            account_name
        ) or load_session_string_file_fn(session_dir, account_name)
        if not session_file.exists():
            if fallback_session_string:
                session_string = fallback_session_string
                used_fallback_session = True
            else:
                raise ValueError(f"账号 {account_name} 登录已失效，请重新登录")

    return {
        "session_string": session_string,
        "fallback_session_string": fallback_session_string,
        "used_fallback_session": used_fallback_session,
        "session_file": session_file,
    }


def map_pyrogram_chat(chat: Any) -> Optional[Dict[str, Any]]:
    """
    将 Pyrogram Chat 对象映射为缓存条目。
    chat 无效或缺 id 时返回 None。
    """
    if chat is None:
        return None
    chat_id = getattr(chat, "id", None)
    if chat_id is None:
        return None
    chat_type = getattr(chat, "type", None)
    type_name = chat_type.name.lower() if chat_type else "private"
    return {
        "id": chat_id,
        "title": getattr(chat, "title", None)
        or getattr(chat, "first_name", None)
        or getattr(chat, "username", None)
        or str(chat_id),
        "username": getattr(chat, "username", None),
        "type": type_name,
    }


SEARCH_GLOBAL_FALLBACK_TERMS = ("", "a", "1")


def append_mapped_chat(
    local_chats: List[Dict[str, Any]],
    chat: Any,
    *,
    seen_ids: Optional[set] = None,
) -> bool:
    """
    将 Pyrogram chat 映射并追加到列表。

    seen_ids 非空时按 id 去重；成功追加返回 True。
    """
    mapped = map_pyrogram_chat(chat)
    if mapped is None:
        return False
    chat_id = mapped.get("id")
    if seen_ids is not None:
        if chat_id in seen_ids:
            return False
        seen_ids.add(chat_id)
    local_chats.append(mapped)
    return True


def build_chat_client_kwargs(
    *,
    account_name: str,
    workdir: Path,
    api_id: int,
    api_hash: str,
    session_string: Optional[str],
    in_memory: bool,
    proxy: Any = None,
    no_updates: bool = True,
) -> Dict[str, Any]:
    """构造 get_client 刷新会话列表用的参数。"""
    return {
        "name": account_name,
        "workdir": workdir,
        "api_id": api_id,
        "api_hash": api_hash,
        "session_string": session_string,
        "in_memory": in_memory,
        "proxy": proxy,
        "no_updates": no_updates,
    }


def client_kwargs_with_fallback_session(
    client_kwargs: Dict[str, Any],
    fallback_session_string: str,
) -> Dict[str, Any]:
    """session 失效后改用 string session 重试的 kwargs。"""
    retry = dict(client_kwargs)
    retry["session_string"] = fallback_session_string
    retry["in_memory"] = True
    retry["no_updates"] = True
    return retry


# ---------------------------------------------------------------------------
# 网络拉取：刷新 Telegram dialogs 并写缓存（原 SignTaskService.refresh_account_chats）
# ---------------------------------------------------------------------------

_fetch_logger = logging.getLogger("backend.sign_task_chats")


def is_invalid_session_error(err: Exception) -> bool:
    """判断是否为 session 失效类错误（全项目唯一判定入口）。

    判定集合与实现见 ``tg_signer.compat.is_session_invalid_error``：覆盖 Pyrogram
    抛出的 Unauthorized 家族与账号停用/会话吊销，与账号状态检测保持同一判定集合，
    避免同错不同判。
    """
    return _is_session_invalid_error(err)


async def get_account_chats_cached(
    account_name: str,
    *,
    signs_dir: Path,
    force_refresh: bool = False,
    refresh_fn: Callable[[str], Awaitable[List[Dict[str, Any]]]],
    validate_name: Callable[..., str],
) -> List[Dict[str, Any]]:
    """读缓存或调用 refresh_fn 刷新。

    缓存超过 TTL（默认 30 分钟）视为过期，强制刷新——Telegram 会话列表
    可能新增会话，永久复用旧缓存会导致新会话在面板上永不出现。
    """
    account_name = validate_name(account_name, field_name="account_name")
    cache_file = signs_dir / account_name / "chats_cache.json"
    if not force_refresh:
        cached = load_chats_cache_file(cache_file)
        if cached is not None and not _chats_cache_expired(cache_file):
            return cached
    return await refresh_fn(account_name)


def search_account_chats_cached(
    account_name: str,
    query: str,
    *,
    signs_dir: Path,
    limit: int = 50,
    offset: int = 0,
    validate_name: Callable[..., str],
) -> Dict[str, Any]:
    """通过缓存搜索，不触发 get_dialogs。"""
    account_name = validate_name(account_name, field_name="account_name")
    cache_file = signs_dir / account_name / "chats_cache.json"
    data = load_chats_cache_file(cache_file)
    if data is None:
        return empty_chat_search_page(limit=limit, offset=offset)
    return search_chats_in_cache(data, query, limit=limit, offset=offset)


async def cleanup_invalid_session_and_chat_cache(
    account_name: str,
    *,
    signs_dir: Path,
    reason: str = "SESSION_INVALID",
) -> None:
    """安全备份并重置失效账号 session、标记 needs_relogin，并清理 chats 缓存。"""
    try:
        from backend.core.config import get_settings
        from backend.services.account_session_recovery import (
            backup_and_reset_account_session,
        )
        from backend.services.telegram import get_telegram_service
        from backend.utils.tg_session import get_session_mode, set_account_status

        tg_service = get_telegram_service()
        session_dir = getattr(tg_service, "session_dir", None)
        if session_dir is None:
            session_dir = get_settings().resolve_session_dir()

        await backup_and_reset_account_session(
            Path(session_dir),
            account_name,
            session_mode=get_session_mode(),
            reason=reason,
            trigger="background",
        )
        set_account_status(
            account_name,
            status="invalid",
            message="会话已失效，已安全备份并清理，请重新登录",
            code="SESSION_INVALID",
            needs_relogin=True,
        )
        tg_service.invalidate_accounts_cache()
    except Exception as e:
        _fetch_logger.warning(
            "安全备份清理无效 Session 失败 account=%s: %s", account_name, e
        )
    try:
        cache_file = signs_dir / account_name / "chats_cache.json"
        if cache_file.exists():
            cache_file.unlink()
    except Exception:
        pass


async def refresh_account_chats(
    account_name: str,
    *,
    signs_dir: Path,
    get_effective_proxy: Callable[[str], Optional[str]],
    account_locks: MutableMapping[str, Any],
    validate_name: Callable[..., str],
) -> List[Dict[str, Any]]:
    """
    连接 Telegram 并刷新 Chat 列表，写入 signs_dir/<account>/chats_cache.json。
    """
    from backend.core.config import get_settings
    from backend.services.config import get_config_service
    from backend.utils.account_locks import get_account_lock
    from backend.utils.proxy import build_proxy_dict
    from backend.utils.tg_session import (
        get_account_session_string,
        get_global_semaphore,
        get_session_mode,
        load_session_string_file,
    )
    from tg_signer.core import get_client

    account_name = validate_name(account_name, field_name="account_name")

    settings = get_settings()
    session_dir = settings.resolve_session_dir()
    session_mode = get_session_mode()
    session_info = resolve_account_session_for_chats(
        account_name,
        session_dir=session_dir,
        session_mode=session_mode,
        get_session_string=get_account_session_string,
        load_session_string_file_fn=load_session_string_file,
    )
    session_string = session_info["session_string"]
    fallback_session_string = session_info["fallback_session_string"]
    used_fallback_session = session_info["used_fallback_session"]

    config_service = get_config_service()
    tg_config = config_service.get_telegram_config()
    from backend.services.telegram.credentials import (
        ensure_session_credentials_match,
        resolve_telegram_credentials,
    )

    credentials = resolve_telegram_credentials(tg_config, account_name=account_name)
    ensure_session_credentials_match(account_name, credentials, session_dir=session_dir)
    api_id, api_hash = credentials.as_tuple()

    proxy_dict = None
    proxy_value = get_effective_proxy(account_name)
    if proxy_value:
        proxy_dict = build_proxy_dict(proxy_value)
        if not proxy_dict:
            raise ValueError(
                "PROXY_INVALID_BLOCKED: Configured proxy string is invalid"
            )
    elif config_service.require_proxy_for_telegram():
        raise ValueError(
            "PROXY_REQUIRED_BLOCKED: Global policy requires a proxy for Telegram connections"
        )

    if proxy_dict:
        from backend.services.telegram.accounts import get_telegram_account_service

        await get_telegram_account_service().verify_account_proxy(
            account_name, proxy_dict
        )
    client_kwargs = build_chat_client_kwargs(
        account_name=account_name,
        workdir=session_dir,
        api_id=api_id,
        api_hash=api_hash,
        session_string=session_string,
        in_memory=session_mode == "string",
        proxy=proxy_dict,
    )
    client = get_client(**client_kwargs)

    chats: List[Dict[str, Any]] = []
    logger = _fetch_logger
    try:
        account_lock = get_account_lock(account_name)
        if account_locks is not None:
            account_locks[account_name] = account_lock

        async def _fetch_chats(active_client) -> List[Dict[str, Any]]:
            local_chats: List[Dict[str, Any]] = []
            async with account_lock:
                async with get_global_semaphore():
                    async with active_client:
                        # 网络挂起时刷新会话不能无限等待，get_me 加超时保护
                        await asyncio.wait_for(active_client.get_me(), timeout=10)

                        try:
                            async for dialog in active_client.get_dialogs():
                                try:
                                    append_mapped_chat(
                                        local_chats,
                                        getattr(dialog, "chat", None),
                                    )
                                except Exception as e:
                                    logger.debug("映射 dialog 会话失败，跳过: %s", e)
                                    continue
                        except Exception as e:
                            logger.warning(
                                "get_dialogs 失败 (已获取 %s 个): %s: %s",
                                len(local_chats),
                                type(e).__name__,
                                e,
                            )

                        if not local_chats:
                            logger.info(
                                "get_dialogs 返回空，尝试 search_global 获取会话"
                            )
                            seen_ids: set = set()
                            for term in SEARCH_GLOBAL_FALLBACK_TERMS:
                                try:
                                    async for msg in active_client.search_global(
                                        term, limit=50
                                    ):
                                        try:
                                            append_mapped_chat(
                                                local_chats,
                                                getattr(msg, "chat", None),
                                                seen_ids=seen_ids,
                                            )
                                        except Exception as e:
                                            logger.debug(
                                                "映射 search_global 消息会话失败，跳过: %s",
                                                e,
                                            )
                                            continue
                                except Exception as e:
                                    logger.debug(
                                        "search_global(%s) 失败，跳过: %s", term, e
                                    )
                                    continue

            return local_chats

        try:
            chats = await _fetch_chats(client)
        except Exception as e:
            if is_invalid_session_error(e):
                if fallback_session_string and not used_fallback_session:
                    logger.warning(
                        "Session invalid for %s, retry with session_string: %s",
                        account_name,
                        e,
                    )
                    try:
                        from tg_signer.core import close_client_by_name

                        await close_client_by_name(account_name, workdir=session_dir)
                    except Exception:
                        pass
                    used_fallback_session = True
                    client = get_client(
                        **client_kwargs_with_fallback_session(
                            client_kwargs, fallback_session_string
                        )
                    )
                    chats = await _fetch_chats(client)
                else:
                    logger.warning(
                        "Session invalid for %s: %s",
                        account_name,
                        e,
                    )
                    await cleanup_invalid_session_and_chat_cache(
                        account_name, signs_dir=signs_dir, reason=str(e)[:120]
                    )
                    raise ValueError(f"账号 {account_name} 登录已失效，请重新登录")
            else:
                raise

        account_dir = signs_dir / account_name
        cache_file = account_dir / "chats_cache.json"
        existing = load_chats_cache_file(cache_file)
        chats = merge_chats_cache(existing, chats)
        if not save_chats_cache_file(cache_file, chats, merge_existing=False):
            logger.debug("保存 Chat 缓存失败: %s", cache_file)

        return chats

    except Exception as e:
        raise e


def __getattr__(name: str):
    """延迟 re-export 兼容：resolve_telegram_api_credentials 旧导入路径。

    模块级导入 telegram.credentials 会与 telegram/accounts → 本模块
    （is_invalid_session_error）形成导入环，故改为按需解析。
    """
    if name == "resolve_telegram_api_credentials":
        from backend.services.telegram.credentials import (
            resolve_telegram_api_credentials,
        )

        return resolve_telegram_api_credentials
    raise AttributeError(name)
