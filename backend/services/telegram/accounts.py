"""TelegramService mixin: accounts."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from backend.core.config import get_settings
from backend.services.sign_task_chats import is_invalid_session_error
from backend.services.telegram.sessions import (
    _login_sessions,
    _qr_login_sessions,
    _release_login_session,
)
from backend.utils.account_locks import (
    AccountLockTimeout,
    acquire_account_lock_with_timeout,
)
from backend.utils.names import natural_sort_key, validate_storage_name
from backend.utils.proxy import build_proxy_dict
from backend.utils.storage import move_storage_path
from backend.utils.tg_session import (
    AccountProxyDecryptionError,
    clear_account_credentials_relogin,
    delete_account_session_string,
    delete_session_string_file,
    get_account_license_credentials_for_api,
    get_account_profile,
    get_account_session_string,
    get_account_status,
    get_session_mode,
    is_string_session_mode,
    list_account_names,
    load_account_session_string,
    load_session_string_file,
    set_account_status,
)
from backend.utils.time import utc_now_iso_z

# 账号列表缓存 TTL（秒）：profile 变更后最多 N 秒内自动刷新，
# 与登录/删除流程的显式置 None 失效互补
ACCOUNTS_CACHE_TTL_SECONDS = 5.0

settings = get_settings()


logger = logging.getLogger("backend.telegram.accounts")


def _session_file_info(session_file) -> tuple[bool, int]:
    """单次 stat 返回 (exists, size)，避免 exists()+stat() 双重系统调用竞态。"""
    try:
        p = Path(session_file)
        return True, p.stat().st_size
    except (OSError, ValueError, TypeError):
        return False, 0


# 与设备画像池约定的画像字段，注入 Pyrogram Client 时逐项透传
_DEVICE_PROFILE_KEYS = (
    "device_model",
    "system_version",
    "app_version",
    "lang_code",
    "system_lang_code",
)


def _resolve_proxy_and_device_kwargs(
    account_name: str,
) -> tuple[Optional[dict], Dict[str, Any]]:
    """解析账号生效代理与设备画像参数。

    代理字符串非法时抛出 ValueError("PROXY_INVALID_BLOCKED")，而不是静默降级为
    直连——静默降级等价于绕过全局代理策略与出口 IP 校验。
    """
    from backend.services.config import get_config_service

    try:
        profile = get_account_profile(account_name) or {}
    except AccountProxyDecryptionError:
        raise
    except Exception as e:
        logger.debug("读取账号 profile 失败 %s: %s", account_name, e)
        profile = {}

    proxy_value = profile.get("proxy")
    if not proxy_value:
        proxy_value = get_config_service().get_global_proxy()

    proxy_dict = None
    if proxy_value and str(proxy_value).strip():
        proxy_dict = build_proxy_dict(str(proxy_value).strip())
        if not proxy_dict:
            raise ValueError("PROXY_INVALID_BLOCKED")

    device_kwargs: Dict[str, Any] = {}
    device_profile = profile.get("device_profile")
    if isinstance(device_profile, dict):
        for key in _DEVICE_PROFILE_KEYS:
            if device_profile.get(key):
                device_kwargs[key] = device_profile[key]

    return proxy_dict, device_kwargs


def mark_account_connected(account_name: str) -> None:
    """标记账号登录成功（status=connected），供手机号/扫码登录成功路径统一调用。"""
    set_account_status(
        account_name,
        status="connected",
        message="",
        code="OK",
        needs_relogin=False,
    )
    # 新会话已用当前凭据完成授权，清除「凭据变更需重登」标记
    try:
        clear_account_credentials_relogin(account_name)
    except Exception as exc:
        logger.debug("清除账号凭据重登标记失败 %s: %s", account_name, exc)


class TelegramAccountsMixin:
    @staticmethod
    def _lookup_chat_username(chat_id: int, account_name: str) -> Optional[str]:
        """尝试从本地会话缓存中反查 chat_id 对应的 username。"""
        from backend.core.config import get_settings
        from backend.services.sign_task_chats import load_chats_cache_file

        settings = get_settings()
        signs_dir = settings.resolve_workdir()
        accounts_to_check = [account_name]
        try:
            if signs_dir.exists():
                for p in signs_dir.iterdir():
                    if (
                        p.is_dir()
                        and p.name != account_name
                        and not p.name.startswith(".")
                    ):
                        accounts_to_check.append(p.name)
        except Exception:
            pass

        for acc in accounts_to_check:
            cache_file = signs_dir / acc / "chats_cache.json"
            chats = load_chats_cache_file(cache_file)
            if chats:
                for c in chats:
                    if isinstance(c, dict) and c.get("id") == chat_id:
                        uname = c.get("username")
                        if uname and isinstance(uname, str) and uname.strip():
                            return uname.strip()
        return None

    @staticmethod
    def _normalize_account_name(account_name: str) -> str:
        return validate_storage_name(account_name, field_name="account_name")

    @staticmethod
    def _account_status_payload(account_name: str) -> Dict[str, Any]:
        status = get_account_status(account_name)
        return {
            "status": status.get("status") or "connected",
            "status_message": status.get("message") or "",
            "status_code": status.get("code"),
            "status_checked_at": status.get("checked_at"),
            "needs_relogin": bool(status.get("needs_relogin", False)),
        }

    @staticmethod
    def _move_path(source, target) -> None:
        # 实现上提至 backend.utils.storage，与签到任务目录改名共用同一份语义
        move_storage_path(source, target)

    @staticmethod
    def _rename_pending_login_records(
        old_account_name: str, new_account_name: str
    ) -> None:
        for store in (_login_sessions, _qr_login_sessions):
            replacements = []
            for key, value in list(store.items()):
                if not isinstance(value, dict):
                    continue
                if str(value.get("account_name") or "").strip() != old_account_name:
                    continue
                next_key = (
                    key.replace(f"{old_account_name}_", f"{new_account_name}_", 1)
                    if isinstance(key, str) and key.startswith(f"{old_account_name}_")
                    else key
                )
                replacements.append(
                    (key, next_key, {**value, "account_name": new_account_name})
                )

            for old_key, next_key, next_value in replacements:
                store.pop(old_key, None)
                store[next_key] = next_value

    @staticmethod
    def _account_entry(
        account_name: str,
        session_file: Path,
        session_exists: bool,
        session_size: int,
        profile: Dict[str, Any],
    ) -> Dict[str, Any]:
        """构造账号列表条目：session 文件、profile 元数据与运行状态合并为单一 dict。"""
        try:
            credential_fields = get_account_license_credentials_for_api(account_name)
        except Exception as exc:
            # 密钥不可用等场景也不能让整个账号列表 500：明确标记为自定义但无法展示
            logger.warning("读取账号 API 凭据失败 %s: %s", account_name, exc)
            credential_fields = {
                "use_custom_api": bool(profile.get("has_api_hash")),
                "api_id": profile.get("api_id"),
                "has_api_hash": bool(profile.get("has_api_hash")),
                "api_hash_masked": None,
                "api_credentials_source": "custom"
                if profile.get("has_api_hash")
                else "global",
                "needs_relogin": bool(profile.get("needs_relogin", False)),
            }
        return {
            "name": account_name,
            "session_file": str(session_file),
            "exists": session_exists,
            "size": session_size,
            "remark": profile.get("remark"),
            "proxy": profile.get("proxy"),
            "tags": profile.get("tags") or [],
            "device_family": profile.get("device_family"),
            "device_profile": profile.get("device_profile"),
            **credential_fields,
        }

    def list_accounts(self, force_refresh: bool = False) -> List[Dict[str, Any]]:
        """
        获取所有账号列表（基于 session 文件）

        Returns:
            账号列表，每个账号包含：
            - name: 账号名称
            - session_file: session 文件路径
            - exists: session 文件是否存在
            - size: 文件大小（字节）
        """
        # 账号列表缓存带短 TTL：防止 profile（备注/代理）变更后缓存永久过期，
        # 又不至于让每次请求都重扫 session 目录
        if self._accounts_cache is not None and not force_refresh:
            if (
                time.monotonic() - getattr(self, "_accounts_cache_ts", 0.0)
                < ACCOUNTS_CACHE_TTL_SECONDS
            ):
                return [
                    {**acc, **self._account_status_payload(acc.get("name", ""))}
                    for acc in self._accounts_cache
                ]
            # TTL 过期：降级为强制重扫
            self._accounts_cache = None

        accounts = []

        pending_accounts = set()
        for data in _login_sessions.values():
            name = data.get("account_name")
            if name:
                pending_accounts.add(name)
        for data in _qr_login_sessions.values():
            name = data.get("account_name")
            status = data.get("status")
            if name and status != "success":
                pending_accounts.add(name)

        # 扫描 session 目录
        try:
            if is_string_session_mode():
                seen = set()
                for session_file in self.session_dir.glob("*.session_string"):
                    account_name = session_file.stem
                    if not account_name:
                        continue
                    seen.add(account_name)
                    if account_name in pending_accounts:
                        continue
                    profile = get_account_profile(account_name, for_display=True)
                    # 单次 stat 取两值：避免 exists/stat 双调用的开销与间隙不一致
                    session_exists, session_size = _session_file_info(session_file)
                    accounts.append(
                        {
                            **self._account_entry(
                                account_name,
                                session_file,
                                session_exists,
                                session_size,
                                profile,
                            ),
                            **self._account_status_payload(account_name),
                        }
                    )

                for account_name in list_account_names():
                    if account_name in seen:
                        continue
                    if account_name in pending_accounts:
                        continue
                    session_file = self.session_dir / f"{account_name}.session_string"
                    profile = get_account_profile(account_name, for_display=True)
                    session_exists, session_size = _session_file_info(session_file)
                    accounts.append(
                        {
                            **self._account_entry(
                                account_name,
                                session_file,
                                session_exists,
                                session_size,
                                profile,
                            ),
                            **self._account_status_payload(account_name),
                        }
                    )
            else:
                for session_file in self.session_dir.glob("*.session"):
                    account_name = session_file.stem  # 文件名（不含扩展名）
                    if not account_name:
                        continue
                    profile = get_account_profile(account_name, for_display=True)

                    if account_name in pending_accounts:
                        continue

                    session_exists, session_size = _session_file_info(session_file)
                    if session_size == 0:
                        try:
                            session_file.unlink(missing_ok=True)
                        except Exception:
                            pass
                        continue
                    accounts.append(
                        {
                            **self._account_entry(
                                account_name,
                                session_file,
                                session_exists,
                                session_size,
                                profile,
                            ),
                            **self._account_status_payload(account_name),
                        }
                    )

            self._accounts_cache = sorted(
                accounts, key=lambda x: natural_sort_key(x["name"])
            )
            self._accounts_cache_ts = time.monotonic()
            return [
                {**acc, **self._account_status_payload(acc.get("name", ""))}
                for acc in self._accounts_cache
            ]
        except Exception as exc:
            # 扫描失败返回空列表是降级行为，但必须留痕：
            # 否则权限/IO/profile 损坏会表现为账号「凭空消失」且无法排查
            logger.warning("账号列表扫描失败，按空列表返回: %s", exc, exc_info=True)
            return []

    def account_exists(self, account_name: str) -> bool:
        """检查账号是否存在"""
        # 优先查缓存
        account_name = self._normalize_account_name(account_name)
        if self._accounts_cache is not None:
            for acc in self._accounts_cache:
                if acc["name"] == account_name:
                    return True
            # 如果缓存里没有，可能是缓存过期，也可是真的没有
            # 保险起见，如果没有找到，还是查一下文件，或者信任缓存？
            # 考虑到 start_login 会更新缓存，应该可以信任。
            # 但为了稳妥，如果缓存没命中，再查文件
            pass

        if is_string_session_mode():
            if get_account_session_string(account_name):
                return True
            if load_session_string_file(self.session_dir, account_name):
                return True
            return False

        session_file = self.session_dir / f"{account_name}.session"
        return session_file.is_file() and session_file.stat().st_size > 0

    async def download_account_avatar(self, account_name: str) -> Optional[bytes]:
        """
        下载账号的 Telegram 头像。

        Returns:
            头像的 JPEG 字节数据，如果没有头像则返回 None
        Raises:
            瞬时错误（网络/会话/限流）向上抛出，由调用方决定是否缓存判定
        """

        account_name = self._normalize_account_name(account_name)

        if not self.account_exists(account_name):
            return None

        try:
            client, proxy_dict = self._build_account_client(
                account_name, no_updates=True
            )
            await self.verify_account_proxy(account_name, proxy_dict)
        except ValueError:
            return None

        try:
            async with acquire_account_lock_with_timeout(account_name, timeout=15.0):
                async with client:
                    me = await asyncio.wait_for(client.get_me(), timeout=10)
                    if not me or not getattr(me, "photo", None):
                        return None

                    # Download the small profile photo
                    photo_bytes = await asyncio.wait_for(
                        client.download_media(me.photo.small_file_id, in_memory=True),
                        timeout=15,
                    )
                    if photo_bytes:
                        photo_bytes.seek(0)
                        return photo_bytes.read()
                    return None
        except Exception as e:
            # 瞬时错误（网络/限流/会话失效）不能与"无头像"混为一谈：抛出让路由层区分
            logger.warning("下载账号头像失败 %s: %s", account_name, e, exc_info=True)
            raise

    async def download_chat_avatar(
        self, account_name: str, chat_id: int
    ) -> Optional[bytes]:
        """
        下载 Chat 对象的头像。

        Returns:
            头像的 JPEG 字节数据，如果没有头像则返回 None
        Raises:
            瞬时错误（网络/会话/限流）向上抛出，由调用方决定是否缓存判定
        """

        account_name = self._normalize_account_name(account_name)

        if not self.account_exists(account_name):
            return None

        try:
            client, proxy_dict = self._build_account_client(
                account_name, no_updates=True
            )
            await self.verify_account_proxy(account_name, proxy_dict)
        except ValueError:
            return None

        try:
            async with acquire_account_lock_with_timeout(account_name, timeout=15.0):
                async with client:
                    chat = None
                    # 1. 直接尝试通过 chat_id 获取
                    try:
                        chat = await asyncio.wait_for(
                            client.get_chat(chat_id), timeout=8
                        )
                    except Exception as e:
                        logger.debug(
                            "直接 get_chat(%s) 失败: %s，尝试通过 username 或预热解析",
                            chat_id,
                            e,
                        )

                    # 2. 若直接获取失败（常因临时 client 缺少 peer access_hash），尝试从本地缓存查 username
                    if not chat:
                        username = self._lookup_chat_username(chat_id, account_name)
                        if username:
                            try:
                                chat = await asyncio.wait_for(
                                    client.get_chat(f"@{username.lstrip('@')}"),
                                    timeout=8,
                                )
                            except Exception as e:
                                logger.debug(
                                    "通过 username @%s 获取 chat 失败: %s", username, e
                                )

                    # 3. 若仍未获取到，遍历少量会话以使服务端推送 peer 灌入内存缓存
                    if not chat:
                        try:
                            count = 0
                            async for _ in client.get_dialogs(limit=30):
                                count += 1
                                if count >= 30:
                                    break
                            chat = await asyncio.wait_for(
                                client.get_chat(chat_id), timeout=8
                            )
                        except Exception as e:
                            logger.debug(
                                "预热会话后重新 get_chat(%s) 失败: %s", chat_id, e
                            )

                    if not chat or not getattr(chat, "photo", None):
                        return None

                    # 4. 下载头像数据：优先 small_file_id，若为空则回退至 big_file_id
                    photo = chat.photo
                    candidate_ids = [
                        getattr(photo, "small_file_id", None),
                        getattr(photo, "big_file_id", None),
                    ]
                    for fid in candidate_ids:
                        if not fid:
                            continue
                        try:
                            photo_bytes = await asyncio.wait_for(
                                client.download_media(fid, in_memory=True),
                                timeout=15,
                            )
                            if photo_bytes:
                                photo_bytes.seek(0)
                                return photo_bytes.read()
                        except Exception as e:
                            logger.debug("download_media(%s) 失败: %s", fid, e)
                    return None
        except Exception as e:
            # 瞬时错误不能与"该 chat 无头像"混为一谈：抛出让路由层区分
            logger.warning(
                "下载 Chat 头像失败 %s/%s: %s",
                account_name,
                chat_id,
                e,
                exc_info=True,
            )
            raise

    def _build_account_client(
        self,
        account_name: str,
        no_updates: bool = True,
    ):
        """
        构建账号客户端（辅助方法，减少代码重复）。

        返回 (client, proxy_dict) 元组。
        """
        from tg_signer.core import get_client

        account_name = self._normalize_account_name(account_name)

        proxy_dict, device_kwargs = _resolve_proxy_and_device_kwargs(account_name)

        session_file = self.session_dir / f"{account_name}.session"
        if not is_string_session_mode() and not (
            session_file.is_file() and session_file.stat().st_size > 0
        ):
            raise FileNotFoundError(f"账号 {account_name} 的 session 文件不存在或为空")

        session_mode = get_session_mode()
        session_string = None
        in_memory = False
        if session_mode == "string":
            session_string = load_account_session_string(
                account_name,
                session_dir=self.session_dir,
                session_mode=session_mode,
            )
            if not session_string:
                raise ValueError("session_string 不存在或已失效")
            in_memory = True

        # 全局硬熔断检查：若开启但无任何代理，立即阻断
        from backend.services.config import get_config_service

        cfg_svc = get_config_service()
        global_settings = (
            cfg_svc.get_global_settings()
            if hasattr(cfg_svc, "get_global_settings")
            else {}
        )
        if (
            bool(global_settings.get("require_proxy_for_telegram", False))
            and not proxy_dict
        ):
            raise RuntimeError("PROXY_REQUIRED_BLOCKED: Global policy requires proxy")

        from backend.services.telegram.credentials import (
            ensure_session_credentials_match,
            resolve_account_credentials,
        )

        credentials = resolve_account_credentials(account_name)
        ensure_session_credentials_match(
            account_name, credentials, session_dir=self.session_dir
        )

        client = get_client(
            account_name,
            proxy=proxy_dict,
            workdir=self.session_dir,
            session_string=session_string,
            in_memory=in_memory,
            no_updates=no_updates,
            api_id=credentials.api_id,
            api_hash=credentials.api_hash,
            **device_kwargs,
        )

        return client, proxy_dict

    async def verify_account_proxy(
        self,
        account_name: str,
        proxy_dict: Optional[dict] = None,
    ) -> None:
        """
        连接前置门禁（在取账号锁前执行）：
        1. 若全局 require_proxy_for_telegram 为 True 且无代理，抛出 PROXY_REQUIRED_BLOCKED；
        2. 若配置了代理，调用 probe_proxy_exit 探测出口 IP：
           - FAILED -> 抛出 RuntimeError("PROXY_PROBE_FAILED: Proxy leaks host IP")
           - UNAVAILABLE -> 若账号策略为 "warn"，记录警告并放行；若为 "strict"（默认），抛出 RuntimeError("PROXY_PROBE_UNAVAILABLE: Proxy endpoint unreachable")
           - OK -> 放行
        """
        from backend.utils.proxy import (
            ProxyProbeStatus,
            build_proxy_dict,
            probe_proxy_exit,
        )

        account_name = self._normalize_account_name(account_name)
        profile = get_account_profile(account_name) or {}

        if proxy_dict is None:
            proxy_value = profile.get("proxy")
            if not proxy_value:
                from backend.services.config import get_config_service

                proxy_value = get_config_service().get_global_proxy()
            if proxy_value and str(proxy_value).strip():
                proxy_dict = build_proxy_dict(str(proxy_value).strip())
                if not proxy_dict:
                    raise ValueError(
                        "PROXY_INVALID_BLOCKED: Configured proxy string is invalid"
                    )

        from backend.services.config import get_config_service

        cfg_svc = get_config_service()
        global_settings = (
            cfg_svc.get_global_settings()
            if hasattr(cfg_svc, "get_global_settings")
            else {}
        )
        if (
            bool(global_settings.get("require_proxy_for_telegram", False))
            and not proxy_dict
        ):
            raise RuntimeError("PROXY_REQUIRED_BLOCKED: Global policy requires proxy")

        if not proxy_dict:
            return

        status, detail = await probe_proxy_exit(proxy_dict)
        if status == ProxyProbeStatus.FAILED:
            logger.error(
                "代理探测硬熔断：账号 %s 代理出口 IP 泄漏宿主机 IP: %s",
                account_name,
                detail,
            )
            raise RuntimeError("PROXY_PROBE_FAILED: Proxy leaks host IP")
        elif status == ProxyProbeStatus.UNAVAILABLE:
            policy = (profile.get("proxy_probe_policy") or "strict").strip().lower()
            if policy == "warn":
                logger.warning(
                    "代理探测不可达（warn 策略放行 MTProto 连接）：账号 %s, 详情: %s",
                    account_name,
                    detail,
                )
            else:
                logger.error(
                    "代理探测失败阻断（strict 策略）：账号 %s, 详情: %s",
                    account_name,
                    detail,
                )
                raise RuntimeError(
                    f"PROXY_PROBE_UNAVAILABLE: Proxy endpoint unreachable ({detail})"
                )

    async def check_account_status(
        self,
        account_name: str,
        timeout_seconds: float = 8.0,
        no_updates: bool = True,
    ) -> Dict[str, Any]:
        """
        检测账号 session 是否可用。

        设计目标：
        1. 复用共享 Client，不主动关闭正在运行中的任务连接。
        2. 使用单次 get_me 探活，避免执行重操作。
        3. 将“会话失效”与“临时网络错误”分开，前端可据此决定是否引导重新登录。
        """
        from tg_signer.core import get_client

        account_name = self._normalize_account_name(account_name)
        checked_at = utc_now_iso_z()

        if not self.account_exists(account_name):
            return {
                "account_name": account_name,
                "ok": False,
                "status": "not_found",
                "message": "账号不存在",
                "code": "ACCOUNT_NOT_FOUND",
                "checked_at": checked_at,
                "needs_relogin": True,
            }

        session_mode = get_session_mode()
        session_string = None
        in_memory = False
        if session_mode == "string":
            session_string = load_account_session_string(
                account_name,
                session_dir=self.session_dir,
                session_mode=session_mode,
            )
            if not session_string:
                set_account_status(
                    account_name,
                    status="invalid",
                    message="session_string 不存在或已失效",
                    code="ACCOUNT_SESSION_INVALID",
                    needs_relogin=True,
                )
                return {
                    "account_name": account_name,
                    "ok": False,
                    "status": "invalid",
                    "message": "session_string 不存在或已失效",
                    "code": "ACCOUNT_SESSION_INVALID",
                    "checked_at": checked_at,
                    "needs_relogin": True,
                }
            in_memory = True

        proxy_dict: Optional[dict] = None
        device_kwargs: Dict[str, Any] = {}
        try:
            proxy_dict, device_kwargs = _resolve_proxy_and_device_kwargs(account_name)
            await self.verify_account_proxy(account_name, proxy_dict)
        except (RuntimeError, ValueError) as e:
            err_msg = str(e)
            code = "PROXY_BLOCKED"
            if "PROXY_INVALID_BLOCKED" in err_msg:
                code = "PROXY_INVALID_BLOCKED"
            elif "PROXY_REQUIRED_BLOCKED" in err_msg:
                code = "PROXY_REQUIRED_BLOCKED"
            elif "PROXY_PROBE_FAILED" in err_msg:
                code = "PROXY_PROBE_FAILED"
            elif "PROXY_PROBE_UNAVAILABLE" in err_msg:
                code = "PROXY_PROBE_UNAVAILABLE"
            set_account_status(
                account_name,
                status="blocked",
                message=err_msg,
                code=code,
                needs_relogin=False,
            )
            return {
                "account_name": account_name,
                "ok": False,
                "status": "blocked",
                "message": err_msg,
                "code": code,
                "checked_at": checked_at,
                "needs_relogin": False,
            }

        timeout_seconds = max(1.0, min(float(timeout_seconds or 8.0), 20.0))

        from backend.services.telegram.credentials import (
            TelegramCredentialsError,
            ensure_session_credentials_match,
            resolve_account_credentials,
        )

        try:
            credentials = resolve_account_credentials(account_name)
            ensure_session_credentials_match(
                account_name, credentials, session_dir=self.session_dir
            )
            client = get_client(
                account_name,
                proxy=proxy_dict,
                workdir=self.session_dir,
                session_string=session_string,
                in_memory=in_memory,
                no_updates=no_updates,
                api_id=credentials.api_id,
                api_hash=credentials.api_hash,
                **device_kwargs,
            )
        except TelegramCredentialsError as e:
            code = getattr(e, "code", "API_CREDENTIALS_INVALID")
            needs_relogin = code == "API_CREDENTIALS_MISMATCH"
            set_account_status(
                account_name,
                status="blocked",
                message=str(e),
                code=code,
                needs_relogin=needs_relogin,
            )
            return {
                "account_name": account_name,
                "ok": False,
                "status": "blocked",
                "message": str(e),
                "code": code,
                "checked_at": checked_at,
                "needs_relogin": needs_relogin,
            }
        except Exception as e:
            return {
                "account_name": account_name,
                "ok": False,
                "status": "error",
                "message": str(e) or "client init failed",
                "code": "CLIENT_INIT_FAILED",
                "checked_at": checked_at,
                "needs_relogin": False,
            }

        from tg_signer.core.client import borrow_cached_client

        try:
            # 受管借用共享客户端：保持先账号锁后客户端锁顺序；
            # 若已有其它引用则仅递减不关闭，若仅本次探活持有则退出时关闭并移出缓存。
            async with acquire_account_lock_with_timeout(
                account_name, timeout=timeout_seconds
            ):
                async with borrow_cached_client(
                    client, connect_timeout=timeout_seconds
                ):
                    me = await asyncio.wait_for(
                        client.get_me(), timeout=timeout_seconds
                    )
            set_account_status(
                account_name,
                status="connected",
                message="",
                code="OK",
                needs_relogin=False,
            )
            return {
                "account_name": account_name,
                "ok": True,
                "status": "connected",
                "message": "",
                "code": "OK",
                "checked_at": checked_at,
                "needs_relogin": False,
                "user_id": getattr(me, "id", None),
            }
        except AccountLockTimeout as e:
            logger.warning("检查账号状态获取锁超时 %s: %s", account_name, e)
            return {
                "account_name": account_name,
                "ok": False,
                "status": "busy",
                "message": "ACCOUNT_BUSY",
                "code": "ACCOUNT_BUSY",
                "checked_at": checked_at,
                "needs_relogin": False,
            }
        except asyncio.TimeoutError:
            return {
                "account_name": account_name,
                "ok": False,
                "status": "checking",
                "message": "Request timed out",
                "code": "TIMEOUT",
                "checked_at": checked_at,
                "needs_relogin": False,
            }
        except ConnectionError as e:
            return {
                "account_name": account_name,
                "ok": False,
                "status": "checking",
                "message": str(e),
                "code": "CONNECTION_ERROR",
                "checked_at": checked_at,
                "needs_relogin": False,
            }
        except Exception as e:
            err_text = str(e) or type(e).__name__
            err_upper = err_text.upper()
            err_lower = err_text.lower()
            if (
                "READONLY DATABASE" in err_upper
                or "PERMISSION DENIED" in err_upper
                or "ATTEMPT TO WRITE A READONLY DATABASE" in err_upper
            ):
                return {
                    "account_name": account_name,
                    "ok": False,
                    "status": "checking",
                    "message": err_text,
                    "code": "STORAGE_PERMISSION_DENIED",
                    "checked_at": checked_at,
                    "needs_relogin": False,
                }
            # 会话失效判定统一走 is_invalid_session_error，与任务执行路径同集合
            if is_invalid_session_error(e):
                set_account_status(
                    account_name,
                    status="invalid",
                    message=err_text,
                    code="ACCOUNT_SESSION_INVALID",
                    needs_relogin=True,
                )
                return {
                    "account_name": account_name,
                    "ok": False,
                    "status": "invalid",
                    "message": err_text,
                    "code": "ACCOUNT_SESSION_INVALID",
                    "checked_at": checked_at,
                    "needs_relogin": True,
                }
            if "FLOOD_WAIT" in err_upper or "TRANSPORT FLOOD" in err_lower:
                return {
                    "account_name": account_name,
                    "ok": False,
                    "status": "checking",
                    "message": err_text,
                    "code": "FLOOD_WAIT",
                    "checked_at": checked_at,
                    "needs_relogin": False,
                }
            if (
                "TIMEOUT" in err_upper
                or "TIMED OUT" in err_upper
                or "REQUEST TIMED OUT" in err_upper
                or "REQUEST TIME OUT" in err_upper
            ):
                return {
                    "account_name": account_name,
                    "ok": False,
                    "status": "checking",
                    "message": err_text,
                    "code": "TIMEOUT",
                    "checked_at": checked_at,
                    "needs_relogin": False,
                }
            if (
                "CONNECTION" in err_upper
                or "NETWORK" in err_upper
                or "CONNECTION RESET" in err_upper
                or "BROKEN PIPE" in err_upper
            ):
                return {
                    "account_name": account_name,
                    "ok": False,
                    "status": "checking",
                    "message": err_text,
                    "code": "CONNECTION_ERROR",
                    "checked_at": checked_at,
                    "needs_relogin": False,
                }
            return {
                "account_name": account_name,
                "ok": False,
                "status": "error",
                "message": err_text,
                "code": type(e).__name__.upper(),
                "checked_at": checked_at,
                "needs_relogin": False,
            }

    def invalidate_accounts_cache(self) -> None:
        """Reload stored account data on the next read."""
        self._accounts_cache = None

    async def delete_account(self, account_name: str) -> bool:
        """Delete session material while respecting active account work."""
        account_name = self._normalize_account_name(account_name)
        from backend.services.account_lifecycle import assert_account_idle
        from backend.services.sign_tasks import get_sign_task_service

        tasks = get_sign_task_service()
        try:
            assert_account_idle(tasks, account_name)
        except ValueError as exc:
            raise ValueError(
                "ACCOUNT_BUSY: legacy session deletion requires an idle account"
            ) from exc
        async with acquire_account_lock_with_timeout(account_name, timeout=5.0):
            assert_account_idle(tasks, account_name)
            return await self._delete_account_unlocked(account_name)

    async def reset_account_session(
        self,
        account_name: str,
        *,
        reason: str = "manual",
    ) -> Dict[str, Any]:
        """在账号锁与空闲校验保护下，安全备份并重置账号会话，标记 needs_relogin。"""
        account_name = self._normalize_account_name(account_name)
        if (
            not self.account_exists(account_name)
            and account_name not in list_account_names()
        ):
            raise FileNotFoundError("账号不存在")

        from backend.services.account_lifecycle import assert_account_idle
        from backend.services.account_session_recovery import (
            backup_and_reset_account_session,
        )
        from backend.services.sign_tasks import get_sign_task_service

        tasks = get_sign_task_service()
        assert_account_idle(tasks, account_name)

        async with acquire_account_lock_with_timeout(account_name, timeout=5.0):
            assert_account_idle(tasks, account_name)

            # 清理该账号残留的登录事务（不重复释放当前持有的账号锁）
            for store in (_login_sessions, _qr_login_sessions):
                for key, value in list(store.items()):
                    if (
                        isinstance(value, dict)
                        and str(value.get("account_name") or "").strip() == account_name
                    ):
                        old_client = value.get("client")
                        if old_client is not None:
                            with contextlib.suppress(Exception):
                                await old_client.disconnect()
                        store.pop(key, None)

            result = await backup_and_reset_account_session(
                self.session_dir,
                account_name,
                session_mode=get_session_mode(),
                reason=reason,
                trigger="manual",
            )
            set_account_status(
                account_name,
                status="invalid",
                message="会话已安全备份并重置，请重新登录",
                code="SESSION_RESET",
                needs_relogin=True,
            )
            self._accounts_cache = None
            return {
                "ok": True,
                "backed_up": bool(result.get("backed_up")),
                "backup_dir": result.get("backup_dir"),
                "message": (
                    "会话已安全备份并重置，请重新登录"
                    if result.get("backed_up")
                    else "未发现现有会话文件，已重置会话状态，请重新登录"
                ),
            }

    async def _delete_account_unlocked(self, account_name: str) -> bool:
        """Delete only Telegram session material for legacy API compatibility."""
        from tg_signer.core import close_client_by_name

        try:
            await close_client_by_name(account_name, workdir=self.session_dir)
        except Exception as exc:
            logger.debug("关闭 Account Client 失败: %s", exc)
        try:
            from tg_signer.core.gateway.runtime import invalidate_gateway_account

            await invalidate_gateway_account(account_name)
        except Exception as exc:
            logger.warning(
                "Gateway 账号运行态回收失败（忽略不阻断删除）: account=%s error=%s",
                account_name,
                exc,
            )

        session_files = [
            self.session_dir / f"{account_name}{suffix}"
            for suffix in (
                ".session",
                ".session-journal",
                ".session-shm",
                ".session-wal",
            )
        ]
        session_string_file = self.session_dir / f"{account_name}.session_string"
        has_session = any(path.exists() for path in session_files)
        has_session_string = bool(
            get_account_session_string(account_name)
            or load_session_string_file(self.session_dir, account_name)
            or session_string_file.exists()
        )
        account_in_store = account_name in list_account_names()
        if not (has_session or has_session_string or account_in_store):
            return False

        for path in session_files:
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)
        if has_session_string or account_in_store:
            with contextlib.suppress(Exception):
                delete_account_session_string(account_name)
        with contextlib.suppress(Exception):
            delete_session_string_file(self.session_dir, account_name)

        for store in (_login_sessions, _qr_login_sessions):
            for key, value in list(store.items()):
                if (
                    str((value or {}).get("account_name") or "").strip().lower()
                    != account_name.lower()
                ):
                    continue
                store.pop(key, None)
                await _release_login_session(value)
        self._accounts_cache = None
        return True

    async def rename_account(self, old_name: str, new_name: str) -> str:
        """Rename all account resources or restore their original state."""
        from backend.services.account_lifecycle import (
            apply_account_change_plan,
            build_account_change_plan,
        )

        old_name = self._normalize_account_name(old_name)
        new_name = self._normalize_account_name(new_name)
        if old_name == new_name:
            return new_name
        plan = await build_account_change_plan(
            old_name, "rename", new_name, telegram_service=self
        )
        await apply_account_change_plan(plan, telegram_service=self)
        return new_name

    async def import_session(
        self,
        account_name: str,
        payload: bytes | str,
        *,
        session_type: str = "auto",
        force: bool = False,
        proxy: Optional[str] = None,
        api_id: Optional[int | str] = None,
        api_hash: Optional[str] = None,
    ) -> Dict[str, Any]:
        """导入外部 Telegram 会话（Telethon SQLite, Pyrogram SQLite, Pyrogram StringSession）"""
        from backend.services.telegram.session_importer import (
            import_session as do_import_session,
        )

        res = await do_import_session(
            account_name=account_name,
            payload=payload,
            session_type=session_type,
            force=force,
            proxy=proxy,
            target_dir=self.session_dir,
            api_id=api_id,
            api_hash=api_hash,
        )
        self._accounts_cache = None
        return res

    async def import_tdata_session(
        self,
        account_name: str,
        zip_payload: bytes | Path,
        *,
        password: Optional[str] = None,
        force: bool = False,
        proxy: Optional[str] = None,
        api_id: Optional[int | str] = None,
        api_hash: Optional[str] = None,
    ) -> Dict[str, Any]:
        """导入 Telegram Desktop (TData) 归档包。"""
        from backend.services.telegram.tdata_importer import (
            import_tdata_session as do_import_tdata_session,
        )

        res = await do_import_tdata_session(
            account_name=account_name,
            zip_payload=zip_payload,
            password=password,
            force=force,
            proxy=proxy,
            target_dir=self.session_dir,
            api_id=api_id,
            api_hash=api_hash,
        )
        self._accounts_cache = None
        return res

    async def export_standalone_session(
        self,
        account_name: str,
        *,
        device_model: str = "TG-SignPulse Exported Session",
        timeout_seconds: float = 60.0,
    ):
        """派生独立 Session 导出（基于 auth.AcceptLoginToken 握手）。"""
        from backend.services.telegram.session_exporter import (
            create_standalone_session_export,
        )

        return await create_standalone_session_export(
            account_name=account_name,
            device_model=device_model,
            timeout_seconds=timeout_seconds,
            service=self,
        )


def get_telegram_account_service():
    from backend.services.telegram.runtime import get_telegram_service

    return get_telegram_service()
