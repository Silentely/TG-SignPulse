"""TG-SignPulse 插件子进程宿主隔离执行器。"""

from __future__ import annotations

import asyncio
import os
import re
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Dict, Optional, Union

from tg_signer.core.plugin_ipc import (
    decode_ipc_payload,
    encode_ipc_payload,
    serialize_message_for_worker,
    serialize_plugin_identity,
)
from tg_signer.core.plugins import (
    PluginConnectionResetError,
    PluginContext,
    PluginError,
    PluginFloodWaitError,
    PluginMessageNotFoundError,
    PluginNotSupportedError,
    PluginPermissionDeniedError,
    PluginRegistry,
    PluginTimeoutError,
    is_whitelisted_legacy_plugin,
    normalize_permissions,
    resolve_plugin_params,
)

try:
    from pyrogram.errors import ChatWriteForbidden, FloodWait, MessageIdInvalid
except ImportError:
    FloodWait = type("FloodWait", (Exception,), {})
    MessageIdInvalid = type("MessageIdInvalid", (Exception,), {})
    ChatWriteForbidden = type("ChatWriteForbidden", (Exception,), {})

_active_worker_lock = threading.Lock()
_active_worker_processes: set[Any] = set()


def register_worker_process(proc: Any) -> None:
    """注册正在运行的 Worker 进程实例以进行生命周期治理。"""
    if proc is not None:
        with _active_worker_lock:
            _active_worker_processes.add(proc)


def unregister_worker_process(proc: Any) -> None:
    """注销已结束的 Worker 进程实例。"""
    if proc is not None:
        with _active_worker_lock:
            _active_worker_processes.discard(proc)


def get_active_worker_processes() -> list[Any]:
    """获取当前所有活跃的 Worker 进程副本。"""
    with _active_worker_lock:
        return list(_active_worker_processes)


def cleanup_all_worker_processes() -> int:
    """终止所有注册的活跃插件 Worker 进程，防止孤儿进程残留。"""
    with _active_worker_lock:
        procs = list(_active_worker_processes)
        _active_worker_processes.clear()

    cleaned_count = 0
    for proc in procs:
        try:
            pid = getattr(proc, "pid", proc)
            if isinstance(pid, int) and pid > 0:
                kill_process_tree(pid)
                cleaned_count += 1
            elif hasattr(proc, "kill") and callable(proc.kill):
                proc.kill()
                cleaned_count += 1
        except Exception:
            pass
    return cleaned_count


def kill_process_tree(target: Union[int, Any]) -> None:
    """跨平台终结子进程树（含孙子进程）。支持传入 pid 整数或包含 pid 属性的进程对象。"""
    pid = getattr(target, "pid", target)
    if not isinstance(pid, int) or pid <= 0:
        return
    if os.name != "nt":
        try:
            pgid = os.getpgid(pid)
            if pgid != os.getpgrp():
                os.killpg(pgid, signal.SIGKILL)
                return
        except ProcessLookupError:
            pass
        except OSError:
            pass

        if hasattr(target, "kill") and callable(target.kill):
            try:
                target.kill()
                return
            except Exception:
                pass

        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    else:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        except Exception:
            pass


def build_sanitized_worker_env(
    base_env: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    """净化插件 Worker 子进程环境变量以阻断敏感凭据泄露。

    保留操作系统运行必需的基础环境变量，剥离应用 Secret、数据库密码、API Key、Admin 凭据等。
    """
    source = os.environ if base_env is None else base_env
    sanitized: Dict[str, str] = {}

    denylist_keywords = (
        "SECRET",
        "PASSWORD",
        "PASSWD",
        "DATABASE_URL",
        "DB_URL",
        "API_HASH",
        "API_ID",
        "API_KEY",
        "APIKEY",
        "ACCESS_KEY",
        "SECRET_KEY",
        "CLIENT_SECRET",
        "TOKEN",
        "CREDENTIAL",
        "PRIVATE",
        "ADMIN_",
        "S3_",
        "WEBDAV_",
        "OPENAI_",
        "DEEPSEEK_",
        "GEMINI_",
        "ANTHROPIC_",
        "COHERE_",
        "MISTRAL_",
        "GROQ_",
        "PERPLEXITY_",
        "XAI_",
        "CLAUDE_",
        "AWS_",
        "ALIYUN_",
        "TENCENT_",
        "QWEN_",
    )

    denylist_suffixes = (
        "_KEY",
        "_SECRET",
        "_TOKEN",
        "_PWD",
        "_CREDENTIAL",
        "_PASSWORD",
    )

    safe_keys_with_keywords = {
        "PATHEXT",
        "PYTHONKEYMAP",
    }

    allowed_prefixes = (
        "PLUGIN_",
        "LC_",
    )

    allowed_exact_keys = {
        "PATH",
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONIOENCODING",
        "PYTHONUNBUFFERED",
        "VIRTUAL_ENV",
        "LANG",
        "TZ",
        "TMPDIR",
        "TEMP",
        "TMP",
        "HOME",
        "USER",
        "LOGNAME",
        "SYSTEMROOT",
        "COMSPEC",
        "WINDIR",
        "PATHEXT",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "TERM",
        "PYTEST_CURRENT_TEST",
        # 插件目录与持久化存储通过宿主 RPC 提供，不把宿主数据目录暴露给插件进程。
        "PLUGINS_DIR",
        "BUILTIN_PLUGINS_DIR",
        "PLUGIN_ISOLATION_ENGINE",
        "PLUGIN_MAX_MEMORY_MB",
    }

    for key, val in source.items():
        key_upper = key.upper()
        if key in safe_keys_with_keywords or key_upper in safe_keys_with_keywords:
            sanitized[key] = val
            continue

        # PLUGIN_* 与 LC_* 属于插件配置与区域变量，优先放行
        if any(
            key.startswith(pfx) or key_upper.startswith(pfx) for pfx in allowed_prefixes
        ):
            sanitized[key] = val
            continue

        if any(bad in key_upper for bad in denylist_keywords):
            continue

        if any(key_upper.endswith(sfx) for sfx in denylist_suffixes):
            continue

        if key in allowed_exact_keys or key_upper in allowed_exact_keys:
            sanitized[key] = val

    return sanitized


class PluginProcessHost:
    def __init__(
        self,
        plugin_name: str,
        ctx: PluginContext,
        timeout: float = 25.0,
        trigger_type: str = "manual_test",
    ):
        self.plugin_name = plugin_name
        self.ctx = ctx
        self.timeout = timeout
        # 指标口径：manual_test=调试台模拟执行；active/reactive=正式任务执行
        self.trigger_type = trigger_type
        self.process: Optional[asyncio.subprocess.Process] = None
        self.process_terminated_by_kill = False
        self._output_contract = None
        if not getattr(self.ctx, "plugin_name", None):
            self.ctx.plugin_name = plugin_name

    def _metric_success(self, res: Any) -> bool:
        """按插件模式判定指标成功口径：active 模式返回 False 即执行失败；
        reactive 模式返回 False 仅表示消息未命中处理，仍属正常执行完成。"""
        if res is None:
            return True
        meta = PluginRegistry.get(self.plugin_name)
        if getattr(meta, "mode", "reactive") == "active":
            return bool(res)
        return True

    def _check_rpc_grant(self, method: str, params: Dict[str, Any]) -> None:
        """Enforce v2 grants at host RPC; v1 remains trusted legacy code.

        These grants constrain host operations, not arbitrary Python filesystem
        or network access inside the subprocess (which is not an OS sandbox).
        """
        if self._output_contract == "reply_classification":
            raise PluginPermissionDeniedError(
                "PLUGIN_CAPABILITY_DENIED: reply classifier cannot call host RPC"
            )
        meta = PluginRegistry.get(self.plugin_name)
        source_path = getattr(meta, "source_path", None) if meta else None
        if is_whitelisted_legacy_plugin(source_path, self.plugin_name):
            if method != "request_web_view":
                return
        else:
            context_version = getattr(meta, "context_version", 1) if meta else 1
            if context_version < 2:
                raise PluginPermissionDeniedError(
                    f"Plugin '{self.plugin_name}' requires context_version >= 2 and is not whitelisted"
                )
        raw_grants = getattr(meta, "permissions", []) or []
        grants = normalize_permissions(raw_grants)
        if method.startswith("storage_"):
            scope = params.get("scope")
            # The dispatcher gives an explicit scope precedence over the
            # legacy is_global flag. Keep authorization aligned with that
            # routing decision so a global grant cannot reach account/task/chat
            # storage by combining both parameters.
            required = "global_storage" if scope == "global" else "storage"
            if params.get("is_global") and scope in (None, "global"):
                required = "global_storage"
        elif method == "click":
            required = "buttons"
        elif method == "react":
            required = "reactions"
        elif method == "request_web_view":
            required = "web_app"
        elif method in ("get_messages", "read_chat_history"):
            required = "message_read"
        elif method in (
            "send_chat_action",
            "reply",
            "send_message",
            "send_photo",
            "send_document",
            "delete_message",
            "edit_message",
            "pin_message",
            "unpin_message",
            "forward_messages",
        ):
            required = "message_write"
        else:
            required = "message_write"
        if required not in grants:
            raise PermissionError(f"PLUGIN_CAPABILITY_DENIED: {required}")

    @staticmethod
    def _is_trigger_message_ids(mids: Any, trigger_mid: Any) -> bool:
        """请求的 message_ids 是否恰好就是触发消息本身（单值或单元素列表）。"""
        if trigger_mid is None:
            return False
        if isinstance(mids, (list, tuple)):
            return len(mids) == 1 and mids[0] == trigger_mid
        return mids == trigger_mid

    @classmethod
    def _resolve_forward_params(
        cls, ctx: Any, call_params: Dict[str, Any]
    ) -> Dict[str, Any]:
        """归一化 forward_messages 的调用参数。

        转发是唯一能跨会话搬运消息内容的方法，因此把边界钉死：
        - 插件传入的 from_chat_id 一律丢弃，源会话强制为触发消息所在会话；
        - message_ids 缺省取触发消息 id，显式传入非触发 id 时抛 ValueError。

        返回可直接传给 ctx.forward_messages 的 kwargs。
        """
        params = dict(call_params)
        params.pop("from_chat_id", None)
        trigger_mid = getattr(getattr(ctx, "message", None), "id", None)
        mids = params.pop("message_ids", None)
        if mids is None:
            mids = trigger_mid
        if mids is None:
            raise ValueError("当前上下文中没有有效消息 ID，无法执行转发")
        if not cls._is_trigger_message_ids(mids, trigger_mid):
            raise ValueError(
                "forward_messages 仅允许转发触发消息本身，不得指定其他 message_ids"
            )
        params["from_chat_id"] = ctx.chat_id
        params["message_ids"] = mids
        return params

    async def execute(self) -> Any:
        start_time = time.perf_counter()
        try:
            return await self._execute_inner(start_time)
        except Exception as e:
            duration_ms = (time.perf_counter() - start_time) * 1000
            PluginRegistry.record_execution(
                self.plugin_name,
                duration_ms,
                success=False,
                error=str(e),
                trigger_type=self.trigger_type,
            )
            raise

    async def _execute_inner(self, start_time: float) -> Any:
        meta = PluginRegistry.get(self.plugin_name)
        # 登录/调度入口之外的最后一道门禁：插件已被卸载或停用时不启动子进程
        if meta is None:
            raise PluginError(f"Plugin '{self.plugin_name}' is not loaded")
        if not PluginRegistry.is_enabled(self.plugin_name):
            raise PluginError(f"Plugin '{self.plugin_name}' is disabled")
        self._output_contract = getattr(meta, "output_contract", None)
        self.ctx.params = resolve_plugin_params(meta, getattr(self.ctx, "params", {}))
        self.ctx.context_version = getattr(meta, "context_version", 1)
        source_path = meta.source_path if meta else None

        cmd = [sys.executable, "-u", "-m", "tg_signer.core.plugin_worker"]
        kwargs = {"start_new_session": True} if os.name != "nt" else {}
        kwargs["env"] = build_sanitized_worker_env()

        self.process = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **kwargs,
        )
        register_worker_process(self.process)

        stderr_task: Optional[asyncio.Task] = None
        stdout_task: Optional[asyncio.Task] = None
        process_wait_task: Optional[asyncio.Task] = None
        active_rpc_tasks: Dict[Any, asyncio.Task] = {}

        try:
            init_payload = {
                "plugin_name": self.plugin_name,
                "source_path": source_path,
                "chat_id": self.ctx.chat_id,
                "message_thread_id": getattr(self.ctx, "message_thread_id", None),
                "message": serialize_message_for_worker(self.ctx.message),
                "params": getattr(self.ctx, "params", {}),
                "identity": serialize_plugin_identity(
                    getattr(self.ctx, "identity", None)
                ),
                "context_version": self.ctx.context_version,
                "storage_prefix": getattr(self.ctx, "storage_prefix", ""),
            }

            encoded_init = encode_ipc_payload(init_payload).encode("utf-8")
            assert self.process.stdin is not None
            self.process.stdin.write(encoded_init)
            if self.timeout is not None:
                elapsed = time.perf_counter() - start_time
                drain_timeout = max(0.001, self.timeout - elapsed)
                try:
                    await asyncio.wait_for(
                        self.process.stdin.drain(), timeout=drain_timeout
                    )
                except asyncio.TimeoutError:
                    self.process_terminated_by_kill = True
                    kill_process_tree(self.process.pid)
                    raise TimeoutError(
                        f"Plugin execution timed out during initialization after {self.timeout} seconds"
                    )
            else:
                await self.process.stdin.drain()

            loop = asyncio.get_running_loop()
            result_future: asyncio.Future[Any] = loop.create_future()

            async def stderr_reader():
                assert self.process.stderr is not None
                while True:
                    line = await self.process.stderr.readline()
                    if not line:
                        break
                    line_str = line.decode("utf-8", errors="replace").rstrip("\r\n")
                    if line_str:
                        self.ctx.log(f"[worker stderr] {line_str}", level="WARNING")

            async def dispatch_rpc_call(call_payload: Dict[str, Any]) -> None:
                call_id = call_payload.get("id")
                method = call_payload.get("method")
                params = call_payload.get("params", {}) or {}
                call_res = None
                call_ok = True
                call_err = ""
                error_code = None
                try:
                    call_params = dict(params)
                    self._check_rpc_grant(method, call_params)

                    async def _invoke() -> Any:
                        if method == "reply":
                            text = call_params.pop("text", "")
                            return await self.ctx.reply(text, **call_params)
                        elif method == "send_message":
                            text = call_params.pop("text", "")
                            return await self.ctx.send_message(text, **call_params)
                        elif method == "send_photo":
                            photo = call_params.pop("photo", "")
                            caption = call_params.pop("caption", None)
                            return await self.ctx.send_photo(
                                photo, caption=caption, **call_params
                            )
                        elif method == "send_document":
                            doc = call_params.pop("document", "")
                            caption = call_params.pop("caption", None)
                            return await self.ctx.send_document(
                                doc, caption=caption, **call_params
                            )
                        elif method == "send_chat_action":
                            action = call_params.pop("action", "typing")
                            target_action = None
                            try:
                                from pyrogram.enums import ChatAction

                                if isinstance(action, str):
                                    action_enum = getattr(
                                        ChatAction, action.upper(), None
                                    )
                                    if action_enum is None:
                                        for a in ChatAction:
                                            if str(a.value).lower() == action.lower():
                                                action_enum = a
                                                break
                                    if action_enum is None:
                                        raise PluginNotSupportedError(
                                            f"Unsupported chat action: {action}"
                                        )
                                    target_action = action_enum
                                else:
                                    target_action = action
                            except ImportError:
                                target_action = action
                            return await self.ctx.send_chat_action(
                                target_action, **call_params
                            )
                        elif method == "read_chat_history":
                            max_id = call_params.pop("max_id", 0)
                            return await self.ctx.read_chat_history(
                                max_id=max_id, **call_params
                            )
                        elif method == "click":
                            text_or_index = call_params.pop("text_or_index", None)
                            return await self.ctx.click(text_or_index, **call_params)
                        elif method == "react":
                            emoji = call_params.pop("emoji", "👍")
                            return await self.ctx.react(emoji, **call_params)
                        elif method == "edit_message":
                            text = call_params.pop("text", "")
                            return await self.ctx.edit_message(text, **call_params)
                        elif method == "delete_message":
                            return await self.ctx.delete_message(**call_params)
                        elif method == "pin_message":
                            mid = call_params.pop("message_id", None)
                            return await self.ctx.pin_message(
                                message_id=mid, **call_params
                            )
                        elif method == "unpin_message":
                            mid = call_params.pop("message_id", None)
                            return await self.ctx.unpin_message(
                                message_id=mid, **call_params
                            )
                        elif method == "get_messages":
                            mids = call_params.pop("message_ids", None)
                            return await self.ctx.get_messages(
                                message_ids=mids, **call_params
                            )
                        elif method == "forward_messages":
                            target_cid = call_params.pop("chat_id")
                            # 转发源会话固定为触发消息所在会话，message_ids 仅限
                            # 触发消息本身，防止插件越会话搬运其他聊天的内容
                            forward_kwargs = self._resolve_forward_params(
                                self.ctx, call_params
                            )
                            return await self.ctx.forward_messages(
                                target_cid, **forward_kwargs
                            )
                        elif method == "request_web_view":
                            return await self.ctx.request_web_view(**call_params)
                        elif method.startswith("storage_"):
                            scope = call_params.pop("scope", None)
                            is_global = bool(call_params.pop("is_global", False))
                            target_storage = (
                                getattr(self.ctx, "global_storage", self.ctx.storage)
                                if is_global
                                else self.ctx.storage
                            )
                            if scope is not None:
                                target_storage = self.ctx.storage_for(scope)
                            if method == "storage_get":
                                key = call_params.get("key", "")
                                default = call_params.get("default", None)
                                return await target_storage.get(key, default=default)
                            elif method == "storage_set":
                                key = call_params.get("key", "")
                                value = call_params.get("value", None)
                                ttl = call_params.get("ttl", None)
                                await target_storage.set(key, value, ttl=ttl)
                                return True
                            elif method == "storage_increment":
                                key = call_params.get("key", "")
                                delta = call_params.get(
                                    "amount", call_params.get("delta", 1)
                                )
                                default = call_params.get("default", 0)
                                ttl = call_params.get("ttl", None)
                                return await target_storage.increment(
                                    key,
                                    amount=delta,
                                    default=default,
                                    ttl=ttl,
                                )
                            elif method == "storage_delete":
                                key = call_params.get("key", "")
                                return await target_storage.delete(key)
                            elif method == "storage_clear":
                                return await target_storage.clear()
                            elif method in (
                                "storage_keys",
                                "storage_list_keys",
                            ):
                                prefix = call_params.get("prefix", "")
                                return await target_storage.keys(prefix=prefix)
                            elif method == "storage_get_all_records":
                                return await target_storage.get_all_records()
                            elif method == "storage_get_all":
                                prefix = call_params.get("prefix", "")
                                return await target_storage.get_all(prefix=prefix)
                            elif method == "storage_mget":
                                keys = call_params.get("keys", [])
                                return await target_storage.mget(keys)
                            elif method == "storage_mset":
                                mapping = call_params.get("mapping", {})
                                ttl = call_params.get("ttl", None)
                                await target_storage.mset(mapping, ttl=ttl)
                                return True
                            else:
                                raise ValueError(
                                    f"Unknown storage RPC method: {method}"
                                )
                        else:
                            raise ValueError(f"Unknown RPC method: {method}")

                    call_res = await asyncio.wait_for(_invoke(), timeout=15.0)

                    if isinstance(call_res, list):
                        call_res = [
                            serialize_message_for_worker(m)
                            if hasattr(m, "id") and hasattr(m, "chat")
                            else m
                            for m in call_res
                        ]
                    elif hasattr(call_res, "id") and hasattr(call_res, "chat"):
                        call_res = serialize_message_for_worker(call_res)
                except asyncio.CancelledError:
                    return
                except asyncio.TimeoutError:
                    call_ok = False
                    call_err = "RPC call timed out after 15 seconds"
                    error_code = "timeout"
                except PermissionError as exc:
                    call_ok = False
                    call_err = str(exc)
                    error_code = "permission_denied"
                except Exception as exc:
                    call_ok = False
                    call_err = str(exc)
                    exc_name = exc.__class__.__name__
                    if isinstance(exc, FloodWait) or exc_name == "FloodWait":
                        error_code = "flood_wait"
                        secs = getattr(exc, "value", getattr(exc, "x", None))
                        if secs is None:
                            m = re.search(r"\d+", str(exc))
                            secs = int(m.group(0)) if m else 0
                        call_err = str(secs)
                    elif (
                        isinstance(exc, ChatWriteForbidden)
                        or exc_name == "ChatWriteForbidden"
                    ):
                        error_code = "permission_denied"
                    elif (
                        isinstance(exc, MessageIdInvalid)
                        or exc_name == "MessageIdInvalid"
                        or isinstance(exc, PluginMessageNotFoundError)
                        or "message_not_found" in str(exc).lower()
                    ):
                        error_code = "message_not_found"
                    elif (
                        isinstance(exc, PluginNotSupportedError)
                        or "unsupported" in str(exc).lower()
                        or "not supported" in str(exc).lower()
                    ):
                        error_code = "unsupported"
                finally:
                    active_rpc_tasks.pop(call_id, None)

                resp = {
                    "type": "call_result",
                    "id": call_id,
                    "success": call_ok,
                }
                if call_ok:
                    resp["data"] = call_res
                else:
                    resp["error"] = call_err
                    if error_code:
                        resp["error_code"] = error_code

                encoded_resp = encode_ipc_payload(resp).encode("utf-8")
                if self.process.stdin and not self.process.stdin.is_closing():
                    try:
                        self.process.stdin.write(encoded_resp)
                        await self.process.stdin.drain()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass

            async def stdout_reader():
                while True:
                    line = await self.process.stdout.readline()
                    if not line:
                        break
                    line_str = line.decode("utf-8", errors="replace").rstrip("\r\n")
                    if not line_str:
                        continue

                    if line_str.startswith("{"):
                        try:
                            payload = decode_ipc_payload(line_str)
                        except Exception:
                            self.ctx.log(f"[worker stdout] {line_str}", level="DEBUG")
                            continue

                        if not isinstance(payload, dict):
                            self.ctx.log(f"[worker stdout] {line_str}", level="DEBUG")
                            continue

                        msg_type = payload.get("type")
                        if msg_type == "log":
                            self.ctx.log(
                                payload.get("message", ""),
                                level=payload.get("level", "INFO"),
                            )
                        elif msg_type == "return":
                            if payload.get("success"):
                                if not result_future.done():
                                    from tg_signer.core.plugin_runtime import (
                                        adapt_plugin_result,
                                    )

                                    try:
                                        validated = adapt_plugin_result(
                                            payload.get("result"),
                                            identity=getattr(
                                                self.ctx, "identity", None
                                            ),
                                            output_contract=self._output_contract,
                                        )
                                        result_future.set_result(validated.return_value)
                                    except ValueError as exc:
                                        result_future.set_exception(exc)
                            else:
                                if not result_future.done():
                                    err_code = payload.get("error_code")
                                    err_type = payload.get("error_type")
                                    err_msg = payload.get(
                                        "error_message"
                                    ) or payload.get("error", "Unknown worker error")
                                    exc_to_raise: Exception
                                    if (
                                        err_code == "permission_denied"
                                        or err_type == "PluginPermissionDeniedError"
                                    ):
                                        exc_to_raise = PluginPermissionDeniedError(
                                            err_msg
                                        )
                                    elif (
                                        err_code == "flood_wait"
                                        or err_type == "PluginFloodWaitError"
                                    ):
                                        secs = payload.get("seconds", 0)
                                        if not secs:
                                            try:
                                                secs = int(err_msg)
                                            except (ValueError, TypeError):
                                                secs = 0
                                        exc_to_raise = PluginFloodWaitError(secs)
                                    elif (
                                        err_code == "unsupported"
                                        or err_type == "PluginNotSupportedError"
                                    ):
                                        exc_to_raise = PluginNotSupportedError(err_msg)
                                    elif (
                                        err_code == "message_not_found"
                                        or err_type == "PluginMessageNotFoundError"
                                    ):
                                        exc_to_raise = PluginMessageNotFoundError(
                                            err_msg
                                        )
                                    elif (
                                        err_code == "timeout"
                                        or err_type == "PluginTimeoutError"
                                    ):
                                        exc_to_raise = PluginTimeoutError(err_msg)
                                    elif (
                                        err_code == "ipc_disconnected"
                                        or err_type == "PluginConnectionResetError"
                                    ):
                                        exc_to_raise = PluginConnectionResetError(
                                            err_msg
                                        )
                                    else:
                                        exc_to_raise = RuntimeError(
                                            payload.get("error", err_msg)
                                        )
                                    result_future.set_exception(exc_to_raise)
                        elif msg_type == "call_cancel":
                            cancel_id = payload.get("id")
                            if cancel_id in active_rpc_tasks:
                                t = active_rpc_tasks.pop(cancel_id)
                                if not t.done():
                                    t.cancel()
                        elif msg_type == "call":
                            cid = payload.get("id")
                            t = asyncio.create_task(dispatch_rpc_call(payload))
                            active_rpc_tasks[cid] = t
                    else:
                        self.ctx.log(f"[worker stdout] {line_str}", level="DEBUG")

            stderr_task = asyncio.create_task(stderr_reader())
            stdout_task = asyncio.create_task(stdout_reader())

            async def wait_process():
                return await self.process.wait()

            process_wait_task = asyncio.create_task(wait_process())

            wait_timeout = None
            if self.timeout is not None:
                elapsed = time.perf_counter() - start_time
                wait_timeout = max(0.001, self.timeout - elapsed)

            done, pending = await asyncio.wait(
                [result_future, process_wait_task],
                timeout=wait_timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )

            if result_future in done:
                duration_ms = (time.perf_counter() - start_time) * 1000
                # 先取结果再记账：future 携带异常时在此抛出，由 execute() 统一记为
                # 失败，避免“一条成功 + 一条失败”的双重计数与伪成功记录
                res = result_future.result()
                PluginRegistry.record_execution(
                    self.plugin_name,
                    duration_ms,
                    success=self._metric_success(res),
                    trigger_type=self.trigger_type,
                )
                return res

            if process_wait_task in done:
                # 子进程提前退出，等待 stdout 排空以获取任何 return 包
                try:
                    await asyncio.wait_for(stdout_task, timeout=0.5)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    pass
                if result_future.done():
                    duration_ms = (time.perf_counter() - start_time) * 1000
                    # 同上：先取结果再记账，异常交由 execute() 统一记录
                    res = result_future.result()
                    PluginRegistry.record_execution(
                        self.plugin_name,
                        duration_ms,
                        success=self._metric_success(res),
                        trigger_type=self.trigger_type,
                    )
                    return res
                exit_code = process_wait_task.result()
                raise RuntimeError(
                    f"Worker process exited prematurely with code {exit_code}"
                )

            # 超时处理
            self.process_terminated_by_kill = True
            kill_process_tree(self.process.pid)
            raise TimeoutError(
                f"Plugin execution timed out after {self.timeout} seconds"
            )

        finally:
            for t in list(active_rpc_tasks.values()):
                if not t.done():
                    t.cancel()
            if stderr_task is not None:
                stderr_task.cancel()
            if stdout_task is not None:
                stdout_task.cancel()
            if process_wait_task is not None:
                process_wait_task.cancel()
            if self.process and self.process.stdin:
                try:
                    self.process.stdin.close()
                except Exception:
                    pass

            if self.process and self.process.returncode is None:
                kill_process_tree(self.process.pid)
                try:
                    await asyncio.shield(
                        asyncio.wait_for(self.process.wait(), timeout=1.0)
                    )
                except asyncio.CancelledError:
                    # 收尾期间被取消：保持尽力而为，原始取消信号仍由上层继续传播
                    pass
                except asyncio.TimeoutError:
                    # 子进程未能及时退出：已发起 kill_process_tree，直接结束收尾
                    pass

            if self.process is not None:
                unregister_worker_process(self.process)
