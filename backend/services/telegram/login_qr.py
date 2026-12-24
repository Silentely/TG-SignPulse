"""TelegramService mixin: login_qr."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import secrets
import time
from typing import Any, Dict, Optional

from backend.services.account_session_recovery import (
    backup_and_reset_account_session,
    is_session_invalid_error,
)
from backend.services.telegram.sessions import (
    _cleanup_expired_login_sessions,
    _qr_login_sessions,
)
from backend.utils.account_locks import AccountLockLease, get_account_lock
from backend.utils.proxy import build_proxy_dict
from backend.utils.tg_session import (
    get_global_semaphore,
    get_session_mode,
)
from backend.utils.time import utc_from_timestamp_iso_z
from tg_signer.async_utils import create_logged_task

logger = logging.getLogger("backend.telegram.login_qr")

# _export_login_token 兜底返回的特殊标记：轮询已确认进入 2FA 状态（会话状态已置位）
_PASSWORD_REQUIRED = object()


class TelegramQrLoginMixin:
    def _log_qr_state(
        self, login_id: str, state: str, data: Optional[Dict[str, Any]] = None
    ) -> None:
        if not login_id:
            return
        if data is not None:
            last_state = data.get("last_state_logged")
            if last_state == state:
                return
            data["last_state_logged"] = state
        logger.info("QR 登录状态 state=%s login_id=%s", state, login_id)

    async def _apply_migrate_auth(self, client, data: Dict[str, Any]) -> None:
        import inspect

        migrate_dc_id = data.get("migrate_dc_id")
        migrate_auth_key = data.get("migrate_auth_key")
        migrate_server_address = data.get("migrate_server_address")
        migrate_port = data.get("migrate_port")
        if migrate_dc_id and migrate_auth_key:
            try:
                if not migrate_server_address or not migrate_port:
                    from backend.services.telegram.session_importer import (
                        get_default_dc_endpoint,
                    )

                    test_mode = False
                    if hasattr(client.storage, "test_mode"):
                        tm_val = client.storage.test_mode()
                        if inspect.isawaitable(tm_val):
                            test_mode = bool(await tm_val)
                        else:
                            test_mode = bool(tm_val)
                    try:
                        addr, p = get_default_dc_endpoint(int(migrate_dc_id), test_mode)
                        migrate_server_address = migrate_server_address or addr
                        migrate_port = migrate_port or p
                    except Exception as ep_exc:
                        logger.debug(
                            "无法根据 DC %s 推导默认端点: %s", migrate_dc_id, ep_exc
                        )

                await client.storage.dc_id(migrate_dc_id)
                if (
                    migrate_server_address
                    and hasattr(client.storage, "server_address")
                    and callable(client.storage.server_address)
                ):
                    await client.storage.server_address(migrate_server_address)
                if (
                    migrate_port
                    and hasattr(client.storage, "port")
                    and callable(client.storage.port)
                ):
                    await client.storage.port(int(migrate_port))
                await client.storage.auth_key(migrate_auth_key)
            except Exception as exc:
                logger.warning(
                    "应用 QR 迁移 auth 失败 (dc_id=%s): %s", migrate_dc_id, exc
                )

    @staticmethod
    def _capture_migrate_auth(data: Dict[str, Any], session: Any) -> None:
        if not session:
            return
        try:
            auth_key = getattr(session, "auth_key", None)
            dc_id = getattr(session, "dc_id", None)
            server_address = getattr(session, "server_address", None)
            port = getattr(session, "port", None)
            if auth_key:
                data["migrate_auth_key"] = auth_key
            if dc_id:
                data["migrate_dc_id"] = dc_id
            if server_address:
                data["migrate_server_address"] = server_address
            if port:
                data["migrate_port"] = port
        except Exception as exc:
            logger.warning("捕获 QR 迁移 auth 失败: %s", exc)

    async def _cleanup_qr_login(
        self, login_id: str, preserve_session: bool = False
    ) -> None:
        data = _qr_login_sessions.pop(login_id, None)
        if not data:
            return
        expire_task = data.get("expire_task")
        current_task = asyncio.current_task()
        if (
            expire_task is not None
            and expire_task is not current_task
            and not expire_task.done()
        ):
            expire_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await expire_task
        client = data.get("client")
        handler = data.get("handler")
        if client and handler:
            try:
                client.remove_handler(*handler)
            except Exception as exc:
                logger.warning(
                    "QR 登录清理 remove_handler 失败 (login_id=%s): %s", login_id, exc
                )
        if client:
            try:
                if getattr(client, "is_initialized", False):
                    await client.stop()
                elif getattr(client, "is_connected", False):
                    await client.disconnect()
            except Exception:
                try:
                    if getattr(client, "is_connected", False):
                        await client.disconnect()
                except Exception:
                    pass
        if not preserve_session:
            session_mode = get_session_mode()
            if session_mode == "file":
                staging_base = data.get("staging_base")
                if staging_base and not data.get("_persisted"):
                    from backend.utils.tg_session import cleanup_staging_session

                    # 只清理本次登录的暂存 Session；原有正式 Session 保持可用
                    cleanup_staging_session(staging_base)
        lease = data.get("lock_lease")
        if lease is not None:
            lease.release()
        else:
            lock = data.get("lock")
            if lock and lock.locked():
                with contextlib.suppress(RuntimeError):
                    lock.release()

    def _extend_qr_expires(self, data: Dict[str, Any], min_seconds: int = 300) -> None:
        now = int(time.time())
        min_expires = now + min_seconds
        current = int(data.get("expires_ts") or 0)
        if current < min_expires:
            data["expires_ts"] = min_expires
            data["expires_at"] = utc_from_timestamp_iso_z(min_expires)

    async def _expire_qr_login(self, login_id: str, expires_ts: int) -> None:
        while True:
            wait_seconds = max(0, int(expires_ts - time.time()))
            if wait_seconds:
                await asyncio.sleep(wait_seconds)
            data = _qr_login_sessions.get(login_id)
            if not data:
                return
            current_expires = int(data.get("expires_ts") or 0)
            if current_expires > expires_ts:
                expires_ts = current_expires
                continue
            data["status"] = "expired"
            self._log_qr_state(login_id, "expired", data)
            await self._cleanup_qr_login(login_id)
            return

    def _resolve_api_credentials(
        self, data: Optional[Dict[str, Any]] = None, *, strict: bool = False
    ) -> tuple:
        """解析 api_id/api_hash：优先复用登录事务上下文中的凭据。

        QR 登录在一个事务内跨多个轮询请求，``start_qr_login`` 解析后写入
        ``data``，后续 ``ExportLoginToken`` / 2FA / 持久化必须全程复用同一套。
        """
        if data is not None:
            api_id = data.get("api_id")
            api_hash = data.get("api_hash")
            if api_id and api_hash:
                return api_id, api_hash

        from backend.services.config import get_config_service
        from backend.services.telegram.credentials import (
            resolve_telegram_credentials,
        )

        try:
            resolved = resolve_telegram_credentials(
                get_config_service().get_telegram_config(),
                account_name=(data or {}).get("account_name"),
            )
        except Exception:
            if strict:
                raise
            return None, None
        if data is not None:
            data["api_id"] = resolved.api_id
            data["api_hash"] = resolved.api_hash
            data["api_credentials_source"] = resolved.source
        return resolved.api_id, resolved.api_hash

    async def _import_login_token(
        self, client, data: Dict[str, Any], token, migrate_dc_id
    ) -> tuple:
        """ImportLoginToken 轮询（含 dc 迁移循环，最多 2 轮）。

        返回 (result, error)：
        - result：最近一次成功调用的结果（迁移轮次的部分结果会保留）
        - error：循环内吞掉的通用异常（SessionPasswordNeeded 直接抛出由调用方处理）
        """
        from pyrogram import raw
        from pyrogram.errors import SessionPasswordNeeded

        from tg_signer.compat import get_dc_session as get_session

        result = None
        error = None
        try:
            for _ in range(2):
                if migrate_dc_id:
                    session = await get_session(client, migrate_dc_id)
                    self._capture_migrate_auth(data, session)
                    result = await session.invoke(
                        raw.functions.auth.ImportLoginToken(token=token)
                    )
                else:
                    result = await client.invoke(
                        raw.functions.auth.ImportLoginToken(token=token)
                    )

                if isinstance(result, raw.types.auth.LoginTokenMigrateTo):
                    migrate_dc_id = result.dc_id
                    logger.info(
                        "QR login target DC %s differs from candidate DC, delegating export",
                        migrate_dc_id,
                    )
                    token = result.token
                    data["migrate_dc_id"] = migrate_dc_id
                    data["token"] = token
                    continue
                break
        except SessionPasswordNeeded:
            raise
        except Exception as exc:
            error = exc
        return result, error

    def _apply_login_token_update(self, data: Dict[str, Any], result: Any) -> None:
        """将 LoginToken 轮询结果（token/过期时间）回写会话数据。"""
        token_expires = getattr(result, "expires", None)
        if token_expires:
            data["expires_ts"] = self._normalize_login_token_expires(token_expires)
            data["expires_at"] = utc_from_timestamp_iso_z(data["expires_ts"])
        if getattr(result, "token", None):
            data["token"] = result.token

    async def _export_login_token(self, client, data: Dict[str, Any]) -> Any:
        """ExportLoginToken 兜底轮询（含凭据兜底解析与 dc 迁移后再导入）。

        返回约定：
        - LoginTokenSuccess：本轮已获得授权（含迁移后导入成功），调用方执行 finalize
        - LoginToken：已刷新 token/过期时间，调用方按轮询态处理
        - _PASSWORD_REQUIRED：已进入 2FA 状态（status/scan_seen/过期时间已置位）
        - None：无可用结果（凭据缺失或瞬时异常已吞）
        """
        from pyrogram import raw
        from pyrogram.errors import SessionPasswordNeeded

        from tg_signer.compat import get_dc_session as get_session

        api_id, api_hash = self._resolve_api_credentials(data)
        if not api_id or not api_hash:
            return None

        try:
            export_result = await client.invoke(
                raw.functions.auth.ExportLoginToken(
                    api_id=api_id, api_hash=api_hash, except_ids=[]
                )
            )
        except Exception:
            return None

        if isinstance(export_result, raw.types.auth.LoginTokenSuccess):
            return export_result
        if isinstance(export_result, raw.types.auth.LoginTokenMigrateTo):
            data["migrate_dc_id"] = export_result.dc_id
            logger.info(
                "QR login target DC %s differs from candidate DC, delegating export",
                export_result.dc_id,
            )
            data["token"] = export_result.token
            try:
                session = await get_session(
                    client, export_result.dc_id, export_authorization=False
                )
                self._capture_migrate_auth(data, session)
                migrate_result = await session.invoke(
                    raw.functions.auth.ImportLoginToken(token=export_result.token)
                )
            except SessionPasswordNeeded:
                self._set_qr_password_required(data, None)
                return _PASSWORD_REQUIRED
            except Exception:
                return None
            if isinstance(migrate_result, raw.types.auth.LoginTokenSuccess):
                return migrate_result
            return None
        if isinstance(export_result, raw.types.auth.LoginToken):
            self._apply_login_token_update(data, export_result)
            return export_result
        return None

    def _set_qr_password_required(
        self,
        data: Dict[str, Any],
        login_id: Optional[str] = None,
        *,
        authorized: bool = False,
        extend: bool = True,
    ) -> None:
        """将会话标记为需要 2FA 密码（login_id 提供时同步记录状态日志）。"""
        data["status"] = "password_required"
        data["scan_seen"] = True
        if authorized:
            data["authorized"] = True
        if extend:
            self._extend_qr_expires(data)
        if login_id:
            self._log_qr_state(login_id, "password_required", data)

    @staticmethod
    def _password_required_response(data: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "status": "password_required",
            "expires_at": data.get("expires_at"),
            "message": "需要 2FA 密码",
        }

    async def _store_qr_authorized_user(
        self, client, data: Dict[str, Any], login_result
    ) -> Any:
        """从 LoginTokenSuccess 解析授权用户并写入会话存储。"""
        from pyrogram import types

        user = await types.User._parse(client, login_result.authorization.user)
        await client.storage.user_id(user.id)
        await client.storage.is_bot(False)
        data["authorized"] = True
        data["authorized_user"] = user
        return user

    async def _finalize_qr_login_success(
        self, login_id: str, data: Dict[str, Any], user
    ) -> Dict[str, Any]:
        """QR 登录成功收尾：清理会话并返回成功响应（状态日志由调用方记录）。"""
        account_name = data.get("account_name")
        await self._cleanup_qr_login(login_id, preserve_session=True)

        account = None
        try:
            accounts = self.list_accounts(force_refresh=True)
            account = next(
                (acc for acc in accounts if acc.get("name") == account_name),
                None,
            )
        except Exception:
            account = None

        return {
            "status": "success",
            "message": "登录成功",
            "account": account,
            "user_id": getattr(user, "id", None),
            "first_name": getattr(user, "first_name", None),
            "username": getattr(user, "username", None),
        }

    async def _backup_existing_session_before_qr_persist(
        self, account_name: Optional[str]
    ) -> None:
        """扫码落地覆盖已有正式会话前，先留档备份防止旧会话丢失。"""
        if not account_name or not getattr(self, "session_dir", None):
            return
        try:
            session_dir = self.session_dir
            has_existing = (session_dir / f"{account_name}.session").is_file() or (
                session_dir / f"{account_name}.session_string"
            ).is_file()
            if has_existing:
                await backup_and_reset_account_session(
                    session_dir,
                    account_name,
                    session_mode=get_session_mode(),
                    reason="qr_relogin_overwrite",
                    trigger="login_qr_persist",
                )
        except Exception as exc:
            logger.warning(
                "扫码登录覆盖前备份旧会话失败 account=%s: %s", account_name, exc
            )

    async def _persist_qr_authorized(
        self, client, data: Dict[str, Any], login_id: str, user
    ) -> Any:
        """授权后统一收尾：取 me、检测 2FA、持久化会话。

        返回 _PASSWORD_REQUIRED（会话已进入 2FA 状态）或授权用户 me（登录完成）。
        """
        from pyrogram.errors import SessionPasswordNeeded

        try:
            try:
                # 网络挂起时登录轮询不能无限等待，get_me 加超时保护
                me = await asyncio.wait_for(client.get_me(), timeout=10)
            except Exception:
                me = user
            # 2FA 判定只认 ImportLoginToken/后续 RPC 抛出的 SessionPasswordNeeded
            # （见下方 except 与轮询路径）。此处不做密码状态预检：走到这里时
            # LoginTokenSuccess 已导入授权（user_id 已写入存储），仅凭「账号设有 2FA
            # 密码」判定会把已授权会话误报为需要密码，进而对已授权会话调用
            # check_password 导致登录失败。
            await self._apply_migrate_auth(client, data)
            await self._backup_existing_session_before_qr_persist(
                data.get("account_name")
            )
            await self._persist_client_session(
                client, data.get("account_name"), data.get("proxy"), login_session=data
            )
        except SessionPasswordNeeded:
            data["status"] = "password_required"
            data["scan_seen"] = True
            return _PASSWORD_REQUIRED
        return me

    async def _finalize_qr_login(
        self, client, data: Dict[str, Any], login_id: str, login_result
    ) -> Dict[str, Any]:
        """扫码确认后的授权收尾：写入会话、检查 2FA、持久化会话并返回结果。"""
        user = await self._store_qr_authorized_user(client, data, login_result)
        me = await self._persist_qr_authorized(client, data, login_id, user)
        if me is _PASSWORD_REQUIRED:
            self._set_qr_password_required(data, login_id)
            return self._password_required_response(data)

        self._log_qr_state(login_id, "success", data)
        return await self._finalize_qr_login_success(login_id, data, me)

    async def _finalize_qr_password_login(
        self,
        client,
        data: Dict[str, Any],
        login_id: str,
        password: str,
        user_fallback=None,
    ) -> Dict[str, Any]:
        """2FA 密码校验后的授权收尾：校验密码、写入会话、持久化会话并返回结果。"""
        from pyrogram import raw, types
        from pyrogram.errors import PasswordHashInvalid
        from pyrogram.utils import compute_password_check

        from tg_signer.compat import get_dc_session as get_session

        user_from_password = None
        try:
            if data.get("migrate_dc_id"):
                session = await get_session(
                    client, data.get("migrate_dc_id"), export_authorization=False
                )
                self._capture_migrate_auth(data, session)
                auth = await session.invoke(
                    raw.functions.auth.CheckPassword(
                        password=compute_password_check(
                            await session.invoke(raw.functions.account.GetPassword()),
                            password,
                        )
                    )
                )
                user_from_password = await types.User._parse(client, auth.user)
                await client.storage.user_id(user_from_password.id)
                await client.storage.is_bot(False)
                data["authorized"] = True
                data["authorized_user"] = user_from_password
            else:
                user_from_password = await client.check_password(password)
                data["authorized"] = True
                data["authorized_user"] = user_from_password
        except PasswordHashInvalid:
            await self._cleanup_qr_login(login_id)
            raise ValueError("两步验证密码错误")

        try:
            if user_from_password is not None:
                me = user_from_password
            else:
                me = await asyncio.wait_for(client.get_me(), timeout=10)
        except Exception:
            me = user_fallback

        await self._apply_migrate_auth(client, data)
        await self._backup_existing_session_before_qr_persist(data.get("account_name"))
        await self._persist_client_session(
            client, data.get("account_name"), data.get("proxy"), login_session=data
        )

        self._log_qr_state(login_id, "success", data)
        return await self._finalize_qr_login_success(login_id, data, me)

    async def _ensure_qr_authorized(
        self, client, data: Dict[str, Any], login_id: str
    ) -> Any:
        """确保会话已授权：ImportLoginToken/ExportLoginToken 轮询后返回授权用户或 None。"""
        from pyrogram import raw
        from pyrogram.errors import SessionPasswordNeeded

        if data.get("authorized"):
            return data.get("authorized_user")

        result = None
        if data.get("token"):
            try:
                result, error = await self._import_login_token(
                    client, data, data.get("token"), data.get("migrate_dc_id")
                )
            except SessionPasswordNeeded:
                self._set_qr_password_required(data, None, authorized=True)
                return data.get("authorized_user")
            if error is not None:
                result = None

        if isinstance(result, raw.types.auth.LoginTokenSuccess):
            return await self._store_qr_authorized_user(client, data, result)
        if isinstance(result, raw.types.auth.LoginToken):
            self._apply_login_token_update(data, result)

        try:
            outcome = await self._export_login_token(client, data)
        except Exception:
            outcome = None
        if outcome is _PASSWORD_REQUIRED:
            data["authorized"] = True
            return data.get("authorized_user")
        if isinstance(outcome, raw.types.auth.LoginTokenSuccess):
            try:
                return await self._store_qr_authorized_user(client, data, outcome)
            except Exception:
                pass
        return data.get("authorized_user")

    async def start_qr_login(
        self,
        account_name: str,
        proxy: Optional[str] = None,
        api_id: Optional[int | str] = None,
        api_hash: Optional[str] = None,
    ) -> Dict[str, Any]:

        account_name = self._normalize_account_name(account_name)

        from pyrogram import Client, handlers, raw
        from pyrogram.errors import FloodWait

        from tg_signer.core import close_client_by_name

        await _cleanup_expired_login_sessions()

        account_lock = get_account_lock(account_name)
        # 本次扫码登录流程的锁租约：后续轮询请求接力操作同一把锁，
        # 只有本流程获取的锁才允许释放
        lock_lease = AccountLockLease(account_lock)
        session_mode = get_session_mode()
        global_semaphore = get_global_semaphore()

        # 清理同账号残留的扫码会话
        for key, value in list(_qr_login_sessions.items()):
            if value.get("account_name") == account_name:
                await self._cleanup_qr_login(key)

        login_id = None
        staging_base = None
        client = None
        started = False
        try:
            try:
                await asyncio.wait_for(lock_lease.acquire(), timeout=15.0)
            except asyncio.TimeoutError:
                raise ValueError(
                    f"账号 {account_name} 正在被后台任务占用，请稍后再试"
                ) from None

            # 清理后台客户端
            with contextlib.suppress(Exception):
                await close_client_by_name(account_name, workdir=self.session_dir)

            # API credentials：高级设置显式凭据优先，留空回退账号/全局解析链
            from backend.services.config import get_config_service
            from backend.services.telegram.credentials import (
                parse_credential_pair,
                resolve_telegram_credentials,
            )

            config_service = get_config_service()
            provided_pair = parse_credential_pair(
                api_id, api_hash, source="account", account_name=account_name
            )
            credentials = resolve_telegram_credentials(
                config_service.get_telegram_config(),
                account_name=account_name,
                profile=(
                    {"api_id": provided_pair.api_id, "api_hash": provided_pair.api_hash}
                    if provided_pair is not None
                    else None
                ),
            )
            api_id_value = credentials.api_id
            api_hash_value = credentials.api_hash

            if not proxy:
                proxy = config_service.get_global_proxy()
            proxy_dict = build_proxy_dict(proxy) if proxy else None
            if proxy and not proxy_dict:
                raise ValueError(
                    "PROXY_INVALID_BLOCKED: Configured proxy string is invalid"
                )
            if config_service.require_proxy_for_telegram() and not proxy_dict:
                raise ValueError(
                    "PROXY_REQUIRED_BLOCKED: Global policy requires a proxy for Telegram connections"
                )
            if proxy_dict:
                await self.verify_account_proxy(account_name, proxy_dict)

            # 登录使用暂存 Session，授权成功后才原子替换正式文件。
            # 若扫码初始化阶段遇到作废会话，最多自动备份重置 1 次后重试。
            login_id = secrets.token_urlsafe(16)

            def _build_qr_client():
                local_staging = None
                if session_mode == "file":
                    local_staging = self.session_dir / (
                        f".qr_{account_name}_{secrets.token_hex(6)}"
                    )
                local_session_path = str(
                    local_staging or self.session_dir / account_name
                )
                return (
                    Client(
                        name=local_session_path,
                        api_id=api_id_value,
                        api_hash=api_hash_value,
                        proxy=proxy_dict,
                        in_memory=session_mode == "string",
                        no_updates=False,  # QR 登录依赖 UpdateLoginToken
                    ),
                    local_staging,
                )

            client, staging_base = _build_qr_client()
            auto_healed = False

            while True:
                try:
                    async with global_semaphore:
                        await client.connect()

                        if hasattr(client, "storage") and getattr(
                            client.storage, "conn", None
                        ):
                            try:
                                client.storage.conn.execute("PRAGMA journal_mode=WAL")
                                client.storage.conn.execute("PRAGMA busy_timeout=30000")
                            except Exception:
                                pass

                        result = await client.invoke(
                            raw.functions.auth.ExportLoginToken(
                                api_id=api_id_value,
                                api_hash=api_hash_value,
                                except_ids=[],
                            )
                        )
                    break
                except FloodWait:
                    raise
                except Exception as exc:
                    if not auto_healed and is_session_invalid_error(exc):
                        auto_healed = True
                        logger.warning(
                            "扫码登录初始化遇到作废会话，执行单次自动备份重置后重试 account=%s: %s",
                            account_name,
                            exc,
                        )
                        try:
                            await client.disconnect()
                        except Exception:
                            with contextlib.suppress(Exception):
                                await client.storage.close()
                        if staging_base is not None:
                            from backend.utils.tg_session import cleanup_staging_session

                            cleanup_staging_session(staging_base)
                        await backup_and_reset_account_session(
                            self.session_dir,
                            account_name,
                            session_mode=session_mode,
                            reason="QR_LOGIN_SESSION_INVALID",
                            trigger="login_qr_auto_heal",
                        )
                        client, staging_base = _build_qr_client()
                        continue
                    raise

            token_bytes = getattr(result, "token", None)
            if not token_bytes:
                raise ValueError("获取二维码 token 失败")

            token_expires = getattr(result, "expires", None)
            expires_ts = self._normalize_login_token_expires(token_expires)
            expires_at = utc_from_timestamp_iso_z(expires_ts)
            qr_uri = "tg://login?token=" + base64.urlsafe_b64encode(token_bytes).decode(
                "utf-8"
            )

            session_data = {
                "account_name": account_name,
                "proxy": proxy,
                "client": client,
                "token": token_bytes,
                "expires_ts": expires_ts,
                "expires_at": expires_at,
                "status": "waiting_scan",
                "scan_seen": False,
                "lock": account_lock,
                "lock_lease": lock_lease,
                "migrate_dc_id": getattr(result, "dc_id", None),
                "api_id": api_id_value,
                "api_hash": api_hash_value,
                "api_credentials_source": credentials.source,
                "pending_credentials": (
                    (provided_pair.api_id, provided_pair.api_hash)
                    if provided_pair is not None
                    else None
                ),
                "staging_base": staging_base,
                "_persisted": False,
                "handler": None,
                "_created_at": time.monotonic(),
            }
            _qr_login_sessions[login_id] = session_data
            self._log_qr_state(login_id, "waiting_scan", session_data)

            # 监听扫码更新
            try:
                # 初始化 updates/dispatcher，确保后续 stop 能完整关闭
                try:
                    if not getattr(client, "is_initialized", False):
                        await client.initialize()
                except Exception:
                    try:
                        await client.dispatcher.start()
                    except Exception as exc:
                        # 初始化失败不致命：后续 stop 仍会尝试完整关闭
                        logger.debug("QR 登录客户端初始化失败: %s", exc)

                async def _raw_handler(_, update, __, ___):
                    if not isinstance(update, raw.types.UpdateLoginToken):
                        return
                    data = _qr_login_sessions.get(login_id)
                    if data and data.get("status") in (
                        "waiting_scan",
                        "scanned_wait_confirm",
                    ):
                        new_token = getattr(update, "token", None)
                        if new_token:
                            data["token"] = new_token
                        token_expires = getattr(update, "expires", None)
                        if token_expires:
                            data["expires_ts"] = self._normalize_login_token_expires(
                                token_expires
                            )
                            data["expires_at"] = utc_from_timestamp_iso_z(
                                data["expires_ts"]
                            )
                        data["scan_seen"] = True
                        data["status"] = "scanned_wait_confirm"
                        self._log_qr_state(login_id, "scanned_wait_confirm", data)

                handler = client.add_handler(handlers.RawUpdateHandler(_raw_handler))
                session_data["handler"] = handler
            except Exception as exc:
                # 注册失败会导致扫码更新永远收不到，登录卡死在 waiting_scan；
                # 必须记录错误并标记状态，避免静默失败
                logger.error("QR 登录注册扫码监听失败: %s", exc)
                session_data["status"] = "error"
                session_data["error"] = "qr_handler_register_failed"
                self._log_qr_state(login_id, "error", session_data)

            session_data["expire_task"] = create_logged_task(
                self._expire_qr_login(login_id, expires_ts),
                logger=logger,
                description=f"QR login expiry watcher {login_id}",
            )

            started = True
            return {
                "login_id": login_id,
                "qr_uri": qr_uri,
                "expires_at": expires_at,
            }

        except FloodWait as e:
            raise ValueError(f"请求过于频繁，请等待 {e.value} 秒后重试")
        except ValueError:
            raise
        except Exception as e:
            raise ValueError(f"获取二维码失败: {str(e)}")
        finally:
            if not started and lock_lease.owned:
                try:
                    if login_id is not None and login_id in _qr_login_sessions:
                        await self._cleanup_qr_login(login_id)
                    elif client is not None:
                        try:
                            await client.disconnect()
                        except Exception:
                            # connect 可能在打开存储后、标记已连接前被取消。
                            with contextlib.suppress(Exception):
                                await client.storage.close()
                finally:
                    try:
                        if staging_base is not None:
                            from backend.utils.tg_session import cleanup_staging_session

                            cleanup_staging_session(staging_base)
                    finally:
                        if lock_lease.owned:
                            lock_lease.release()

    async def get_qr_login_status(self, login_id: str) -> Dict[str, Any]:
        from pyrogram import raw
        from pyrogram.errors import FloodWait, SessionPasswordNeeded

        login_id = str(login_id or "").strip()
        data = _qr_login_sessions.get(login_id)
        if not data:
            return {
                "status": "expired",
                "message": "二维码已过期或不存在",
            }

        if time.time() >= data.get("expires_ts", 0):
            self._log_qr_state(login_id, "expired", data)
            await self._cleanup_qr_login(login_id)
            return {
                "status": "expired",
                "message": "二维码已过期",
            }

        if data.get("status") == "password_required":
            self._log_qr_state(login_id, "password_required", data)
            return self._password_required_response(data)

        # 扫码后状态保持，避免回退到 waiting_scan
        if data.get("status") == "scanned_wait_confirm":
            data["scan_seen"] = True
            self._extend_qr_expires(data)

        # 未扫码时不要调用 ImportLoginToken，避免服务端轮转 token 导致二维码失效
        if not data.get("scan_seen") and data.get("status") == "waiting_scan":
            self._log_qr_state(login_id, "waiting_scan", data)
            return {
                "status": "waiting_scan",
                "expires_at": data.get("expires_at"),
            }

        client = data.get("client")

        try:
            if not client.is_connected:
                await client.connect()

            result = None
            # 扫码确认后应再次调用 ExportLoginToken（官方流程）
            if data.get("status") == "scanned_wait_confirm":
                now = time.time()
                last_import_ts = data.get("last_import_ts", 0)
                if now - last_import_ts < 2:
                    status = (
                        "scanned_wait_confirm"
                        if data.get("scan_seen")
                        else data.get("status", "waiting_scan")
                    )
                    self._log_qr_state(login_id, status, data)
                    return {
                        "status": status,
                        "expires_at": data.get("expires_at"),
                    }
                data["last_import_ts"] = now

                # 先 ImportLoginToken 轮询扫码确认；SessionPasswordNeeded 交外层处理
                if data.get("token"):
                    result, _ = await self._import_login_token(
                        client, data, data.get("token"), data.get("migrate_dc_id")
                    )

                if isinstance(result, raw.types.auth.LoginTokenSuccess):
                    return await self._finalize_qr_login(client, data, login_id, result)
                if isinstance(result, raw.types.auth.LoginToken):
                    self._apply_login_token_update(data, result)
                    data["status"] = "scanned_wait_confirm"

                # fallback: 再次调用 ExportLoginToken 获取最终状态（符合官方流程）
                last_export_ts = data.get("last_export_ts", 0)
                if (
                    result is None or isinstance(result, raw.types.auth.LoginToken)
                ) and now - last_export_ts >= 3:
                    data["last_export_ts"] = now
                    try:
                        outcome = await self._export_login_token(client, data)
                        if outcome is _PASSWORD_REQUIRED:
                            self._log_qr_state(login_id, "password_required", data)
                            return self._password_required_response(data)
                        if isinstance(outcome, raw.types.auth.LoginTokenSuccess):
                            return await self._finalize_qr_login(
                                client, data, login_id, outcome
                            )
                    except Exception:
                        pass

            status = (
                "scanned_wait_confirm"
                if data.get("scan_seen")
                else data.get("status", "waiting_scan")
            )
            self._log_qr_state(login_id, status, data)
            return {
                "status": status,
                "expires_at": data.get("expires_at"),
            }

        except FloodWait as e:
            self._log_qr_state(login_id, "failed", data)
            await self._cleanup_qr_login(login_id)
            return {
                "status": "failed",
                "message": f"请求过于频繁，请等待 {e.value} 秒后重试",
            }
        except SessionPasswordNeeded:
            data = _qr_login_sessions.get(login_id)
            if data:
                self._set_qr_password_required(data, login_id, authorized=True)
            return {
                "status": "password_required",
                "expires_at": data.get("expires_at") if data else None,
                "message": "需要 2FA 密码",
            }
        except Exception:
            self._log_qr_state(login_id, "failed", data)
            await self._cleanup_qr_login(login_id)
            return {
                "status": "failed",
                "message": "登录失败，请重试",
            }

    async def submit_qr_password(self, login_id: str, password: str) -> Dict[str, Any]:
        from pyrogram import raw
        from pyrogram.errors import (
            FloodWait,
            SessionPasswordNeeded,
            Unauthorized,
        )

        login_id = str(login_id or "").strip()
        password = (password or "").strip()
        if not password:
            raise ValueError("2FA 密码不能为空")

        data = _qr_login_sessions.get(login_id)
        if not data:
            raise ValueError("二维码已过期或不存在")

        if time.time() >= data.get("expires_ts", 0):
            if data.get("status") in {"password_required", "authorized"}:
                self._extend_qr_expires(data)
            else:
                await self._cleanup_qr_login(login_id)
                raise ValueError("二维码已过期")

        client = data.get("client")
        if not client:
            await self._cleanup_qr_login(login_id)
            raise ValueError("登录会话已失效")

        account_lock = data.get("lock")
        lock_lease = data.get("lock_lease")
        if lock_lease is None and account_lock is not None:
            # 兼容无租约的会话结构：所有权按本次请求的实际获取结果记录
            lock_lease = AccountLockLease(account_lock)
            data["lock_lease"] = lock_lease

        # 同一扫码流程的续接请求：锁由 start_qr_login 持有，按租约所有权决定补锁/跳过，
        # 绝不能释放他人持有的锁
        if lock_lease is not None and account_lock is not None:
            if lock_lease.owned:
                # 租约仍归本流程，但锁可能已被过期清理强制释放，补锁保证临界区完整
                if not account_lock.locked():
                    await account_lock.acquire()
            elif not account_lock.locked():
                # 锁空闲：本次请求自行获取并取得所有权
                await account_lock.acquire()
                lock_lease.mark_owned()
            else:
                # 锁被他人持有：会话已被接管，告警后跳过释放
                logger.warning(
                    "扫码登录会话 %s 的账号锁已被其他协程持有，本次请求将以无锁方式继续",
                    login_id,
                )

        global_semaphore = get_global_semaphore()

        try:
            async with global_semaphore:
                if not client.is_connected:
                    await client.connect()

                # 已进入 2FA 或已授权：直接校验密码完成登录
                if data.get("status") == "password_required" or data.get("authorized"):
                    try:
                        return await self._finalize_qr_password_login(
                            client,
                            data,
                            login_id,
                            password,
                            data.get("authorized_user"),
                        )
                    except Unauthorized:
                        user = await self._ensure_qr_authorized(client, data, login_id)
                        if not data.get("authorized"):
                            self._extend_qr_expires(data)
                            raise ValueError("请先在手机端确认登录")
                        return await self._finalize_qr_password_login(
                            client, data, login_id, password, user
                        )

                # 常规路径：先 ImportLoginToken 轮询扫码确认
                result = None
                try:
                    result, error = await self._import_login_token(
                        client, data, data.get("token"), data.get("migrate_dc_id")
                    )
                    if error is not None:
                        raise error
                except SessionPasswordNeeded:
                    self._set_qr_password_required(data, None, authorized=True)
                    return await self._finalize_qr_password_login(
                        client, data, login_id, password
                    )

                if isinstance(result, raw.types.auth.LoginToken):
                    self._apply_login_token_update(data, result)
                    raise ValueError("请先在手机端确认登录")

                if isinstance(result, raw.types.auth.LoginTokenSuccess):
                    user = await self._store_qr_authorized_user(client, data, result)
                    me = await self._persist_qr_authorized(client, data, login_id, user)
                    if me is _PASSWORD_REQUIRED:
                        return await self._finalize_qr_password_login(
                            client, data, login_id, password, user
                        )
                    try:
                        await client.disconnect()
                    except Exception:
                        pass
                    return await self._finalize_qr_login_success(login_id, data, me)

                raise ValueError("请先在手机端确认登录")

        except FloodWait as e:
            await self._cleanup_qr_login(login_id)
            raise ValueError(f"请求过于频繁，请等待 {e.value} 秒后重试")
        except Unauthorized:
            if data and data.get("status") in {
                "password_required",
                "scanned_wait_confirm",
            }:
                self._extend_qr_expires(data)
                raise ValueError("请先在手机端确认登录")
            await self._cleanup_qr_login(login_id)
            raise ValueError("登录失败，请重试")
        except ValueError:
            raise
        except Exception:
            if data and data.get("status") in {
                "password_required",
                "scanned_wait_confirm",
            }:
                self._extend_qr_expires(data)
                raise ValueError("登录失败，请重试")
            await self._cleanup_qr_login(login_id)
            raise ValueError("登录失败，请重试")

    async def cancel_qr_login(self, login_id: str) -> bool:
        login_id = str(login_id or "").strip()
        data = _qr_login_sessions.get(login_id)
        if not data:
            return False
        self._log_qr_state(login_id, "cancelled", data)
        await self._cleanup_qr_login(login_id)
        return True
