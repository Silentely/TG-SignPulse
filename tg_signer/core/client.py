"""Client 生命周期与工厂（从 core 拆分）。"""

import asyncio
import contextlib
import logging
import os
import pathlib
import random
import time
import weakref
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import (
    Any,
    Optional,
    Union,
)
from urllib import parse

from pydantic import BaseModel

from tg_signer.atomic_io import write_text_atomic
from tg_signer.context_vars import interactive_debug

try:
    from pydantic import ConfigDict
except ImportError:  # pragma: no cover - pydantic v1 compatibility
    ConfigDict = None


_PYDANTIC_V2 = hasattr(BaseModel, "model_validate")

from tg_signer.compat import (  # noqa: E402
    _PYROGRAM_IMPORT_ERROR,
    BaseClient,
    Chat,
    ChatType,
    InlineKeyboardMarkup,
    Message,
    ReplyKeyboardMarkup,
    _raise_pyrogram_import_error,
    errors,
    is_valid_session_string,
    raw,
    session_check_failure,
)
from tg_signer.core import kurigram_compat as _kurigram_compat  # noqa: E402
from tg_signer.runtime import get_runtime_context  # noqa: E402
from tg_signer.runtime.diagnostics import RuntimeCounter  # noqa: E402
from tg_signer.security import (  # noqa: E402
    decrypt_secret,
    encrypt_secret,
    is_encrypted_secret,
)

_original_sqlite3_connect = _kurigram_compat._ORIGINAL_SQLITE3_CONNECT
_patched_sqlite3_connect = _kurigram_compat.connect_session_sqlite
_STORAGE_CLASS_CANDIDATES = _kurigram_compat._STORAGE_CLASS_CANDIDATES
_patch_storage_open = _kurigram_compat._patch_storage_open


def _install_storage_open_patch() -> bool:
    return _kurigram_compat.install_storage_open_patch(
        candidates=_STORAGE_CLASS_CANDIDATES
    )


_original_invoke = _kurigram_compat._ORIGINAL_INVOKE
_get_channel_diff_semaphore = _kurigram_compat._GET_CHANNEL_DIFF_SEMAPHORE

_kurigram_compat.install_all_kurigram_patches()


async def _patched_invoke(self, query, *args, **kwargs):
    """Compatibility wrapper forwarding to kurigram_compat.patched_invoke."""
    return await _kurigram_compat.patched_invoke(
        self, query, *args, invoke_fn=_original_invoke, **kwargs
    )


logger = logging.getLogger("tg-signer")

DICE_EMOJIS = ("🎲", "🎯", "🏀", "⚽", "🎳", "🎰")

OPENAI_USE_PROMPT = "当前任务需要配置大模型，请确保运行前正确设置`OPENAI_API_KEY`, `OPENAI_BASE_URL`, `OPENAI_MODEL`等环境变量，或通过`tg-signer llm-config`持久化配置。"


def _is_callback_data_invalid(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "data_invalid" in text or "encrypted data is invalid" in text


def _is_callback_confirmation_unavailable(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "channel_invalid" in text or "peer_id_invalid" in text


def readable_message(message: Message):
    s = "\nMessage: "
    s += f"\n  text: {message.text or ''}"
    if message.photo:
        s += f"\n  图片: [({message.photo.width}x{message.photo.height}) {message.caption}]"
    if message.reply_markup:
        if isinstance(message.reply_markup, InlineKeyboardMarkup):
            s += "\n  InlineKeyboard: "
            for row in message.reply_markup.inline_keyboard:
                s += "\n   "
                for button in row:
                    s += f"{button.text} | "
        elif isinstance(message.reply_markup, ReplyKeyboardMarkup):
            s += "\n  ReplyKeyboard: "
            for row in message.reply_markup.keyboard:
                s += "\n   "
                for button in row:
                    s += f"{getattr(button, 'text', str(button))} | "
    return s


def readable_chat(chat: Chat):
    if chat.type == ChatType.BOT:
        type_ = "BOT"
    elif chat.type == ChatType.GROUP:
        type_ = "群组"
    elif chat.type == ChatType.SUPERGROUP:
        type_ = "超级群组"
    elif chat.type == ChatType.CHANNEL:
        type_ = "频道"
    else:
        type_ = "个人"

    none_or_dash = lambda x: x or "-"  # noqa: E731

    return f"id: {chat.id}, username: {none_or_dash(chat.username)}, title: {none_or_dash(chat.title)}, type: {type_}, name: {none_or_dash(chat.first_name)}"


_CLIENT_INSTANCES: dict[str, "Client"] = {}


def count_connected_clients() -> int:
    """返回客户端缓存中的当前连接数，不暴露会话标识。"""
    return sum(
        bool(client.is_connected) for client in tuple(_CLIENT_INSTANCES.values())
    )


def count_connected_clients_by_account(
    workdir: Union[str, pathlib.Path],
) -> dict[str, int]:
    """汇总指定会话目录中的已连接客户端，仅返回账号名和数量。"""
    root = pathlib.Path(workdir).resolve()
    counts: dict[str, int] = {}
    for key, client in tuple(_CLIENT_INSTANCES.items()):
        if not client.is_connected:
            continue
        base = pathlib.Path(key.rsplit("::cred=", 1)[0])
        if base.parent == root:
            counts[base.name] = counts.get(base.name, 0) + 1
    return counts


# reference counts and async locks for shared client lifecycle management
# Keyed by account name. Use asyncio locks to serialize start/stop operations
# so multiple coroutines in the same process can safely share one Client.
_CLIENT_REFS: defaultdict[str, int] = defaultdict(int)

# 旧客户端在缓存中被替换后，其异步关闭任务按缓存键暂存；新客户端开始
# 连接前会等待同键的回收任务，避免同一 SQLite session 文件被新旧连接同时占用。
_PENDING_CLIENT_RETIRES: dict[str, set[asyncio.Task]] = {}

# close_client_by_name(strict=False) 等锁超时后登记的延迟关闭任务（按缓存键去重）。
# 与 _PENDING_CLIENT_RETIRES 分离存放：延迟关闭任务自身需等待客户端锁，
# 不能在持锁中的 __aenter__ 内被 await（避免死锁），但会在停机/close_cached_clients 时统一排空。
_PENDING_DEFERRED_CLOSES: dict[str, asyncio.Task] = {}

CLIENT_CLOSE_LOCK_TIMEOUT_SECONDS: float = 5.0
CLIENT_DEFERRED_CLOSE_ENABLED: bool = True

# __aenter__ 遇到 SQLite "database is locked" 时的有界/可配置重试退避参数
CLIENT_ENTER_DB_LOCK_MAX_RETRIES: int = 5
CLIENT_ENTER_DB_LOCK_BASE_DELAY_SECONDS: float = 1.5
CLIENT_ENTER_DB_LOCK_STEP_DELAY_SECONDS: float = 1.5
CLIENT_ENTER_DB_LOCK_MAX_WAIT_SECONDS: float = 5.0
CLIENT_ENTER_DB_LOCK_TOTAL_BUDGET_SECONDS: float = 15.0


def _resolve_db_lock_retry_policy() -> tuple[int, float, float, float, float]:
    """解析 __aenter__ 的 database-locked 重试策略（支持环境变量覆盖并强制有界）。"""

    def _env_int(name: str, default: int, lo: int, hi: int) -> int:
        raw_val = os.getenv(name)
        if raw_val is None or not raw_val.strip():
            return max(lo, min(int(default), hi))
        try:
            return max(lo, min(int(raw_val), hi))
        except ValueError:
            return max(lo, min(int(default), hi))

    def _env_float(name: str, default: float, lo: float, hi: float) -> float:
        raw_val = os.getenv(name)
        if raw_val is None or not raw_val.strip():
            return max(lo, min(float(default), hi))
        try:
            return max(lo, min(float(raw_val), hi))
        except ValueError:
            return max(lo, min(float(default), hi))

    max_retries = _env_int(
        "TG_CLIENT_DB_LOCK_MAX_RETRIES", CLIENT_ENTER_DB_LOCK_MAX_RETRIES, 1, 10
    )
    base_delay = _env_float(
        "TG_CLIENT_DB_LOCK_BASE_DELAY_SECONDS",
        CLIENT_ENTER_DB_LOCK_BASE_DELAY_SECONDS,
        0.0,
        30.0,
    )
    step_delay = _env_float(
        "TG_CLIENT_DB_LOCK_STEP_DELAY_SECONDS",
        CLIENT_ENTER_DB_LOCK_STEP_DELAY_SECONDS,
        0.0,
        30.0,
    )
    max_wait = _env_float(
        "TG_CLIENT_DB_LOCK_MAX_WAIT_SECONDS",
        CLIENT_ENTER_DB_LOCK_MAX_WAIT_SECONDS,
        0.0,
        30.0,
    )
    total_budget = _env_float(
        "TG_CLIENT_DB_LOCK_TOTAL_BUDGET_SECONDS",
        CLIENT_ENTER_DB_LOCK_TOTAL_BUDGET_SECONDS,
        0.0,
        60.0,
    )
    return max_retries, base_delay, step_delay, max_wait, total_budget


def _resolve_loop(
    loop: Optional[asyncio.AbstractEventLoop] = None,
) -> asyncio.AbstractEventLoop:
    if loop is not None:
        return loop
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        pass
    try:
        return asyncio.get_event_loop_policy().get_event_loop()
    except RuntimeError:
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        return new_loop


class _ClientLocksWeakRegistry(weakref.WeakKeyDictionary):
    """Event-loop-keyed WeakKeyDictionary mapping AbstractEventLoop to dict[str, asyncio.Lock].

    Provides backward compatibility for direct dict operations using client key strings on the
    current running event loop.
    """

    def _get_loop_dict(
        self, loop: Optional[asyncio.AbstractEventLoop] = None
    ) -> dict[str, asyncio.Lock]:
        target_loop = _resolve_loop(loop)
        loop_dict = super().get(target_loop)
        if loop_dict is None:
            loop_dict = {}
            super().__setitem__(target_loop, loop_dict)
        return loop_dict

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, asyncio.AbstractEventLoop):
            return super().__getitem__(key)
        return self._get_loop_dict()[key]

    def __setitem__(self, key: Any, value: Any) -> None:
        if isinstance(key, asyncio.AbstractEventLoop):
            super().__setitem__(key, value)
            return
        self._get_loop_dict()[key] = value

    def __delitem__(self, key: Any) -> None:
        if isinstance(key, asyncio.AbstractEventLoop):
            super().__delitem__(key)
            return
        target_loop = _resolve_loop()
        loop_dict = super().get(target_loop)
        if loop_dict is None or key not in loop_dict:
            raise KeyError(key)
        del loop_dict[key]

    def __contains__(self, key: Any) -> bool:
        if isinstance(key, asyncio.AbstractEventLoop):
            return super().__contains__(key)
        try:
            target_loop = _resolve_loop()
        except Exception:
            return False
        loop_dict = super().get(target_loop)
        if loop_dict is None:
            return False
        return key in loop_dict

    def get(self, key: Any, default: Any = None) -> Any:
        if isinstance(key, asyncio.AbstractEventLoop):
            return super().get(key, default)
        try:
            target_loop = _resolve_loop()
        except Exception:
            return default
        loop_dict = super().get(target_loop)
        if loop_dict is None:
            return default
        return loop_dict.get(key, default)

    def pop(self, key: Any, *args) -> Any:
        if isinstance(key, asyncio.AbstractEventLoop):
            return super().pop(key, *args)
        try:
            target_loop = _resolve_loop()
        except Exception:
            if args:
                return args[0]
            raise KeyError(key)
        loop_dict = super().get(target_loop)
        if loop_dict is None:
            if args:
                return args[0]
            raise KeyError(key)
        return loop_dict.pop(key, *args)


_CLIENT_ASYNC_LOCKS: _ClientLocksWeakRegistry = _ClientLocksWeakRegistry()


def get_client_lock(
    key: str, loop: Optional[asyncio.AbstractEventLoop] = None
) -> asyncio.Lock:
    """Return an asyncio.Lock bound to the given (or active) event loop for key."""
    target_loop = _resolve_loop(loop)
    loop_dict = _CLIENT_ASYNC_LOCKS._get_loop_dict(target_loop)
    lock = loop_dict.get(key)
    if lock is None:
        lock = asyncio.Lock()
        loop_dict[key] = lock
    return lock


def invalidate_cached_client(key: str) -> None:
    """Safely reset cached client instance, refcounts, and locks across event loops.

    Removes any cached Client instance associated with `key` (or prefixed variations
    like memory mode), resets its reference count, and invalidates its lock across
    all registered event loops.
    """
    keys_to_clean = {key}
    for k in list(_CLIENT_INSTANCES.keys()):
        if k == key or k.startswith(f"{key}::") or k.endswith(f"::{key}"):
            keys_to_clean.add(k)
        try:
            p = pathlib.Path(k.split("::")[0])
            if p.stem == key or p.name == key:
                keys_to_clean.add(k)
        except Exception:
            pass

    for loop_dict in list(_CLIENT_ASYNC_LOCKS.values()):
        if isinstance(loop_dict, dict):
            for k in list(loop_dict.keys()):
                if k == key or k.startswith(f"{key}::") or k.endswith(f"::{key}"):
                    keys_to_clean.add(k)
                try:
                    p = pathlib.Path(k.split("::")[0])
                    if p.stem == key or p.name == key:
                        keys_to_clean.add(k)
                except Exception:
                    pass

    for k in keys_to_clean:
        _CLIENT_INSTANCES.pop(k, None)
        _CLIENT_REFS.pop(k, None)
        for loop_dict in list(_CLIENT_ASYNC_LOCKS.values()):
            if isinstance(loop_dict, dict):
                loop_dict.pop(k, None)


def is_account_client_active(
    name: str, workdir: Union[str, pathlib.Path] = None
) -> bool:
    """检查指定账号是否有活跃的 Client 实例在运行中 (_CLIENT_REFS > 0)。"""
    # 直接支持按 account_name 检索（单测 mock 或以名字为键）
    if _CLIENT_REFS.get(name, 0) > 0:
        return True

    expected_base = None
    if workdir is not None:
        try:
            expected_base = str(pathlib.Path(workdir).joinpath(name).resolve())
        except Exception:
            expected_base = None

    for key, count in list(_CLIENT_REFS.items()):
        if count <= 0:
            continue
        if key == name or key.startswith(f"{name}::"):
            return True
        if expected_base and (
            key == expected_base or key.startswith(f"{expected_base}::")
        ):
            return True
        try:
            p = pathlib.Path(key.split("::")[0])
            if p.stem == name or p.name == name:
                return True
        except Exception:
            pass
    return False


def get_client_refcount(key: str) -> int:
    """查询某个客户端缓存键的当前引用计数。

    供不持有 Client 实例的上层（如 backend 签到 runner 收尾）判断连接是否
    仍被他人引用：计数 > 0 说明该连接由 `async with get_client(...)` 持有，
    任何 `stop()` 都会中断正在使用它的协程。
    """
    return _CLIENT_REFS.get(key, 0)


class Client(BaseClient):
    def __init__(self, name: str, *args, **kwargs):
        if _PYROGRAM_IMPORT_ERROR is not None:
            _raise_pyrogram_import_error()
        key = kwargs.pop("key", None)
        self._tg_signpulse_no_updates = kwargs.get("no_updates")
        # in_memory 模式且未显式提供 session_string 时，先从会话目录预加载并校验，
        # 再由父类原生装配 SQLiteStorage(in_memory=True, session_string=...)
        # （kurigram >= 2.2.10 原生能力，见 pyrogram/client.py 存储装配段）。
        # 必须在 super().__init__() 之前注入：父类据 session_string 决定存储类型。
        if kwargs.get("in_memory") and not kwargs.get("session_string"):
            loaded = self._read_validated_session_string_file(
                name, kwargs.get("workdir") or "."
            )
            if loaded:
                kwargs["session_string"] = loaded
        super().__init__(name, *args, **kwargs)
        self.key = key or str(pathlib.Path(self.workdir).joinpath(self.name).resolve())

    @staticmethod
    def _read_validated_session_string_file(
        name: str, workdir: Union[str, pathlib.Path]
    ) -> Union[str, None]:
        """读取并校验 `<workdir>/<name>.session_string` 缓存文件。

        校验逻辑与面板侧保持一致（tg_signer.compat.is_valid_session_string）：
        历史错误导出曾把超长坏串落盘成缓存，直接注入内存存储会在上游解码阶段抛
        binascii.Error / struct.error 使任务无自愈地全失败。坏串按缓存失效处理：
        删除文件、告警、返回 None 让调用方走明确的缺参报错路径。
        """
        path = pathlib.Path(workdir) / f"{name}.session_string"
        if not path.is_file():
            return None
        try:
            content = path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            logger.warning("读取 session_string 缓存失败 %s: %s", path, exc)
            return None
        if not content:
            return None
        encrypted_content = is_encrypted_secret(content)
        if encrypted_content:
            content = decrypt_secret(content) or ""
        if not is_valid_session_string(content):
            logger.warning(
                "session_string 缓存损坏或为不受支持的格式，已删除并按缺失处理: %s",
                path,
            )
            try:
                path.unlink()
            except OSError:
                pass
            return None
        if not encrypted_content:
            # 明文缓存迁移为密文：走原子写，避免中途崩溃留下半截文件。
            # 密钥不可用（SecretKeyError）不吞掉，保持 fail-closed；写入 IO 失败仅告警，
            # 仍返回已校验的明文，避免因缓存迁移失败阻断本次会话加载。
            from tg_signer.atomic_io import write_text_atomic

            encrypted = encrypt_secret(content)
            try:
                write_text_atomic(path, encrypted)
            except OSError as exc:
                logger.warning("迁移 session_string 缓存为密文失败 %s: %s", path, exc)
        logger.info("从本地文件加载 session_string。")
        return content

    async def connect(self, *args, **kwargs):
        # 若同键旧连接正在被替换回收，先等待其关闭会话存储再建立新连接。
        await _await_pending_client_retires(self.key)
        return await super().connect(*args, **kwargs)

    async def __aenter__(self):
        lock = get_client_lock(self.key)
        async with lock:
            await _await_pending_client_retires(self.key)
            _CLIENT_REFS[self.key] += 1
            if _CLIENT_REFS[self.key] == 1:
                # 内存模式没有任何可用 session_string 时，空库 connect() 同样返回 False。
                # 必须与真正的「会话失效」区分：否则上层会把配置缺失误判为账号需重新登录。
                # 消息刻意不含 "Session invalid" 字样，避免被失效判定链路误捕获。
                if self.in_memory and not self.session_string:
                    _CLIENT_REFS[self.key] -= 1
                    if _CLIENT_REFS[self.key] <= 0:
                        _CLIENT_REFS.pop(self.key, None)
                        _CLIENT_INSTANCES.pop(self.key, None)
                    raise ConnectionError(
                        "No session_string available for in-memory mode: expected "
                        f"{self.session_string_file} or an explicit session_string"
                    )
                # Retry loop for database locks (bounded & configurable)
                (
                    max_retries,
                    base_delay,
                    step_delay,
                    max_wait,
                    total_budget,
                ) = _resolve_db_lock_retry_policy()
                total_slept = 0.0
                connected_ok = False
                try:
                    for attempt in range(max_retries):
                        try:
                            if not self.is_connected:
                                is_authorized = await self.connect()
                                if not is_authorized:
                                    raise ConnectionError(
                                        "Session invalid: unauthorized"
                                    )
                                if not interactive_debug.get():
                                    get_runtime_context().telemetry.increment(
                                        RuntimeCounter.TELEGRAM_CONNECTS
                                    )

                            try:
                                self.me = await self.get_me()
                            except Exception as e:
                                if interactive_debug.get() and isinstance(
                                    e, errors.Flood
                                ):
                                    raise
                                # 阻止交互式登录，并把会话失效与瞬态/解析故障区分开：
                                # 后者若标记为 Session invalid，上层会误判为需要重新登录
                                raise session_check_failure(e) from e

                            try:
                                await self.invoke(raw.functions.updates.GetState())
                            except ConnectionError as e:
                                if "already started" not in str(e).lower():
                                    raise e
                            try:
                                if not getattr(self, "is_initialized", False):
                                    await self.initialize()
                            except ConnectionError as e:
                                if "already initialized" not in str(e).lower():
                                    raise e

                            # Enable WAL mode after start (redundant with patch but safe)
                            if hasattr(self, "storage") and hasattr(
                                self.storage, "conn"
                            ):
                                try:
                                    self.storage.conn.execute("PRAGMA journal_mode=WAL")
                                    self.storage.conn.execute(
                                        "PRAGMA busy_timeout=30000"
                                    )
                                except Exception as e:
                                    logger.error("启用 WAL 模式失败: %s", e)

                            # Success! Break loop
                            connected_ok = True
                            break

                        except Exception as e:
                            # If this is a database lock and we have retries left, wait and retry
                            is_locked = "database is locked" in str(e).lower()
                            if is_locked and attempt < max_retries - 1:
                                remaining_budget = total_budget - total_slept
                                if total_budget > 0 and remaining_budget <= 0:
                                    raise e
                                # Cleanup before retry
                                try:
                                    if self.is_connected:
                                        await _safe_close_client(self, timeout=3.0)
                                except Exception:
                                    pass

                                # SQLite 锁等待用有界线性退避 + 随机抖动（连接启动场景，与瞬态网络
                                # 错误的指数退避 compute_backoff 刻意区分，抖动避免并发惊群）
                                jitter = (
                                    random.uniform(0.1, 0.5) if max_wait > 0 else 0.0
                                )
                                raw_wait = base_delay + (attempt * step_delay) + jitter
                                wait_time = min(raw_wait, max_wait)
                                if total_budget > 0:
                                    wait_time = min(wait_time, remaining_budget)
                                wait_time = round(max(0.0, wait_time), 3)
                                logger.warning(
                                    "Database locked when starting client %s, retrying in %ss... (%s/%s)",
                                    self.name,
                                    wait_time,
                                    attempt + 1,
                                    max_retries,
                                )
                                if wait_time > 0:
                                    await asyncio.sleep(wait_time)
                                    total_slept += wait_time
                                continue

                            raise e
                except BaseException as exc:
                    # CancelledError or any other fatal error/exhausted retries: rollback ref count
                    if not connected_ok:
                        _CLIENT_REFS[self.key] -= 1
                        if _CLIENT_REFS[self.key] <= 0:
                            _CLIENT_REFS.pop(self.key, None)
                            _CLIENT_INSTANCES.pop(self.key, None)
                            try:
                                if getattr(self, "is_connected", False):
                                    await _safe_close_client(self, timeout=3.0)
                            except Exception:
                                pass
                    raise exc
            elif self.is_connected and not interactive_debug.get():
                get_runtime_context().telemetry.increment(
                    RuntimeCounter.TELEGRAM_REUSES
                )
            return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        lock = get_client_lock(self.key)
        async with lock:
            _CLIENT_REFS[self.key] -= 1
            if _CLIENT_REFS[self.key] <= 0:
                _CLIENT_REFS[self.key] = 0
                try:
                    await _safe_close_client(self, timeout=5.0)
                except Exception:
                    pass
                finally:
                    # 关闭被取消时，存储可能已关闭，但连接标记仍为 True。
                    _CLIENT_INSTANCES.pop(self.key, None)
                    _CLIENT_REFS.pop(self.key, None)
                # 锁保留在字典中：若在此处弹出，退出与下一次进入将持有不同锁对象，
                # 并发 __aenter__ 会在 stop() 尚未完成时新建锁并 connect()，破坏互斥。
                # 锁按账号 key 常驻，数量有界且开销极小。

    @property
    def session_string_file(self):
        return self.workdir / (self.name + ".session_string")

    async def save_session_string(self):
        """将导出的 session_string 以原子方式写入磁盘并限制 0o600 安全权限。"""
        exported = await self.export_session_string()
        if not exported:
            return
        persist = asyncio.create_task(
            asyncio.to_thread(
                _persist_session_string, self.session_string_file, exported
            )
        )
        try:
            await asyncio.shield(persist)
        except asyncio.CancelledError:
            # 等待在途 rename 完成，再让调用方清理或删除会话缓存。
            await asyncio.gather(persist, return_exceptions=True)
            raise

    def load_session_string(self):
        """从会话目录加载 session_string（带格式校验，坏串按缓存失效处理）。

        与 __init__ 的预加载共用同一判定：仅当文件内容可被上游存储解码时才赋值，
        否则删除坏缓存并保持 session_string 为 None。
        """
        loaded = self._read_validated_session_string_file(self.name, self.workdir)
        if loaded:
            self.session_string = loaded
        return self.session_string

    async def log_out(
        self,
    ):
        await super().log_out()
        self.session_string_file.unlink(missing_ok=True)


def _persist_session_string(target: pathlib.Path, exported: str) -> None:
    write_text_atomic(target, encrypt_secret(exported))


def get_api_config():
    """解析全局 api_id / api_hash（环境变量对 > 内置默认对）。

    fail-closed：只配置了 TG_API_ID 或 TG_API_HASH 其中一项时直接报错，
    绝不把单边环境变量与默认 Hash 拼接，否则 Telegram 会返回
    ``400 API_ID_INVALID``。
    """
    api_id_env = (os.environ.get("TG_API_ID") or "").strip()
    api_hash_env = (os.environ.get("TG_API_HASH") or "").strip()

    if bool(api_id_env) != bool(api_hash_env):
        raise ApiConfigError(
            "API ID 与 API Hash 必须成对配置（TG_API_ID + TG_API_HASH）"
        )

    if api_id_env:
        try:
            api_id = int(api_id_env)
        except (TypeError, ValueError) as exc:
            raise ApiConfigError("TG_API_ID 必须是正整数") from exc
        if api_id <= 0:
            raise ApiConfigError("TG_API_ID 必须是正整数")
        return api_id, api_hash_env

    return 611335, "d524b414d21f4d37f08684c1df41ac9c"


# 账号级凭据解析钩子：由宿主应用（backend）注册，避免引擎反向依赖 backend。
# 注册函数返回 (api_id, api_hash)；返回 None 表示该账号无独立凭据。
_ACCOUNT_CREDENTIAL_RESOLVER = None


class ApiConfigError(ValueError):
    """API 凭据成对校验失败。"""

    code = "API_CREDENTIALS_PAIR_REQUIRED"


def register_account_credential_resolver(resolver) -> None:
    """注册账号级凭据解析器（backend 启动时调用）。"""
    global _ACCOUNT_CREDENTIAL_RESOLVER
    _ACCOUNT_CREDENTIAL_RESOLVER = resolver


def _resolve_account_credential_pair(name: str):
    resolver = _ACCOUNT_CREDENTIAL_RESOLVER
    if resolver is None:
        return None
    resolved = resolver(str(name))
    if not resolved:
        return None
    return resolved


def resolve_account_api_credentials(
    name: str,
    api_id: int = None,
    api_hash: str = None,
):
    """解析账号实际使用的 (api_id, api_hash)。

    统一 ``get_client`` 与 Gateway ``AccountClientSpec`` 的解析口径，避免两处
    各自推断凭据导致指纹不一致；显式传入必须成对，否则 fail-closed。
    """
    if bool(api_id) != bool(api_hash):
        raise ApiConfigError("API ID 与 API Hash 必须成对提供，禁止与全局配置单边拼接")
    if not api_id or not api_hash:
        account_pair = _resolve_account_credential_pair(name)
        if account_pair is not None:
            api_id, api_hash = account_pair
        else:
            api_id, api_hash = get_api_config()
    return api_id, api_hash


def _credential_fingerprint(api_id, api_hash) -> str:
    import hashlib

    digest = hashlib.sha256(f"{int(api_id)}:{api_hash}".encode("utf-8")).hexdigest()
    return digest[:16]


def get_proxy(proxy: str = None):
    raw = proxy or os.environ.get("TG_PROXY")
    if not raw or not isinstance(raw, str):
        return None
    val = raw.strip()
    if not val:
        return None
    has_explicit_scheme = "://" in val
    if not has_explicit_scheme:
        if "@" in val:
            val = f"socks5://{val}"
        else:
            parts = val.split(":")
            if len(parts) == 2:
                val = f"socks5://{parts[0]}:{parts[1]}"
            elif len(parts) == 4:
                val = f"socks5://{parts[2]}:{parts[3]}@{parts[0]}:{parts[1]}"
            else:
                val = f"socks5://{val}"
    try:
        r = parse.urlparse(val)
        port = r.port
    except (ValueError, AttributeError):
        return None
    scheme = (r.scheme or "").lower()
    if scheme not in {"http", "https", "socks4", "socks5"} or not r.hostname:
        return None
    if port is None:
        if has_explicit_scheme and scheme in {"socks4", "socks5"}:
            port = 1080
        else:
            if scheme in {"http", "https"}:
                logger.warning("HTTP/HTTPS 代理必须显式指定端口（不支持省略端口）")
            return None
    if not (1 <= port <= 65535):
        return None
    return {
        "scheme": scheme,
        "hostname": r.hostname,
        "port": port,
        "username": parse.unquote(r.username) if r.username is not None else None,
        "password": parse.unquote(r.password) if r.password is not None else None,
    }


def _consume_task_exception(task: asyncio.Task) -> None:
    """回收已结束 Task 的异常，避免出现 'Task exception was never retrieved' 告警。"""
    if task.cancelled():
        return
    try:
        task.exception()
    except BaseException:
        pass


def _remaining_timeout(deadline: float, cap: Optional[float] = None) -> float:
    """根据统一截止时间戳计算当前剩余超时预算（非负）。"""
    remaining = max(0.0, deadline - time.monotonic())
    if cap is not None:
        return min(remaining, cap)
    return remaining


async def _await_coroutine_bounded(coro: Any, deadline: float) -> bool:
    """在统一 deadline 内等待协程完成；即使协程吞掉 CancelledError 也不会无限阻塞。"""
    remaining = _remaining_timeout(deadline)
    if remaining <= 0:
        if hasattr(coro, "close"):
            try:
                coro.close()
            except Exception:
                pass
        return False
    task = asyncio.create_task(coro)
    task.add_done_callback(_consume_task_exception)
    done, pending = await asyncio.wait({task}, timeout=remaining)
    if task in done:
        if task.cancelled():
            return False
        try:
            return task.exception() is None
        except BaseException:
            return False
    # 超时：发出取消信号并给予极短收尾窗口；若对方吞掉 CancelledError 则立即放弃等待
    task.cancel()
    if pending:
        await asyncio.wait(pending, timeout=0.05)
    return False


async def _cancel_tasks_bounded(tasks: list[Any], deadline: float) -> bool:
    """取消并按统一 deadline 等待一组 asyncio.Task 结束（不会被吞取消的任务卡死）。

    返回这些任务是否已全部结束。
    """
    pending_tasks = [
        task for task in tasks if isinstance(task, asyncio.Task) and not task.done()
    ]
    if not pending_tasks:
        return True
    for task in pending_tasks:
        task.add_done_callback(_consume_task_exception)
        task.cancel()
    # 即使总预算已耗尽，也保留极短收尾片让事件循环把 CancelledError 投递给各 Task
    wait_timeout = max(_remaining_timeout(deadline), 0.05)
    done, _ = await asyncio.wait(pending_tasks, timeout=wait_timeout)
    for task in done:
        _consume_task_exception(task)
    return all(task.done() for task in pending_tasks)


def _has_live_background_resources(client: Any) -> bool:
    """检测客户端是否仍残留未停止的会话、监听看门狗或 dispatcher worker。"""
    if getattr(client, "is_initialized", False):
        return True
    if getattr(client, "session", None) is not None:
        return True
    for attr_name in ("media_sessions", "sessions"):
        mapping = getattr(client, attr_name, None)
        if isinstance(mapping, dict) and mapping:
            return True
    watchdog = getattr(client, "updates_watchdog_task", None)
    if isinstance(watchdog, asyncio.Task) and not watchdog.done():
        return True
    dispatcher = getattr(client, "dispatcher", None)
    if dispatcher is not None:
        worker_tasks = getattr(dispatcher, "handler_worker_tasks", None)
        if isinstance(worker_tasks, list) and any(
            isinstance(t, asyncio.Task) and not t.done() for t in worker_tasks
        ):
            return True
    return False


def _session_needs_cleanup(session: Any) -> bool:
    """判断 session 是否仍处于运行/停止中或残留未结束的后台任务。"""
    if session is None:
        return False
    state = getattr(session, "state", None)
    state_name = getattr(state, "name", None)
    if not isinstance(state_name, str) and isinstance(state, str):
        state_name = state
    if isinstance(state_name, str) and state_name.upper() in {
        "STARTING",
        "STARTED",
        "STOPPING",
    }:
        return True
    for task_attr in ("ping_task", "recv_task", "network_task"):
        task = getattr(session, task_attr, None)
        if isinstance(task, asyncio.Task) and not task.done():
            return True
    pending_tasks = getattr(session, "pending_tasks", None)
    if pending_tasks is not None:
        try:
            if any(
                isinstance(task, asyncio.Task) and not task.done()
                for task in list(pending_tasks)
            ):
                return True
        except (TypeError, RuntimeError):
            pass
    return False


def _collect_client_sessions(client: Any) -> list[Any]:
    """在主关闭路径清空引用前，收集客户端关联的所有 session 对象（按对象去重）。"""
    candidates = [getattr(client, "session", None)]
    for attr_name in ("media_sessions", "sessions"):
        mapping = getattr(client, attr_name, None)
        if isinstance(mapping, dict):
            candidates.extend(list(mapping.values()))
    seen_session_ids: set[int] = set()
    sessions: list[Any] = []
    for session in candidates:
        if session is None or id(session) in seen_session_ids:
            continue
        seen_session_ids.add(id(session))
        sessions.append(session)
    return sessions


async def _force_stop_session(session: Any, deadline: float) -> bool:
    """尽力停止 Pyrogram Session；返回连接与后台任务是否已确认收尾。"""
    if session is None:
        return True
    stopped_cleanly = False
    if hasattr(session, "stop"):
        # 为兜底关闭连接与取消后台任务预留预算，避免 session.stop() 耗尽整个 deadline
        rem = _remaining_timeout(deadline)
        stop_deadline = time.monotonic() + (rem * 0.6 if rem > 0.1 else rem)
        try:
            res = session.stop()
            if asyncio.iscoroutine(res):
                stopped_cleanly = await _await_coroutine_bounded(res, stop_deadline)
            else:
                stopped_cleanly = True
        except Exception:
            pass

    # 即使 stop() 正常返回，也检查并收尾残留资源。Kurigram 的 Session.stop()
    # 在状态为 STOPPING 时会直接返回，此时前一次 stop 可能尚未关闭连接。
    if stopped_cleanly and not _session_needs_cleanup(session):
        return True

    ping_event = getattr(session, "ping_task_event", None)
    if ping_event is not None and hasattr(ping_event, "set"):
        try:
            ping_event.set()
        except Exception:
            pass

    connection_closed = True
    connection = getattr(session, "connection", None)
    if connection is not None and hasattr(connection, "close"):
        try:
            res = connection.close()
            if asyncio.iscoroutine(res):
                conn_budget = max(min(_remaining_timeout(deadline), 0.5), 0.05)
                connection_closed = await _await_coroutine_bounded(
                    res, time.monotonic() + conn_budget
                )
            else:
                connection_closed = True
        except Exception:
            connection_closed = False

    session_tasks = [
        getattr(session, task_attr, None)
        for task_attr in ("ping_task", "recv_task", "network_task")
    ]
    pending_tasks = getattr(session, "pending_tasks", None)
    if pending_tasks is not None:
        try:
            session_tasks.extend(list(pending_tasks))
        except (TypeError, RuntimeError):
            pass
    tasks_stopped = await _cancel_tasks_bounded(session_tasks, deadline)
    return connection_closed and tasks_stopped


async def _force_teardown_client(
    client: Any, timeout: float = 2.5, *, retry_disconnect: bool = True
) -> None:
    """在 client.stop() 超时、失败或被取消后强制清理 Pyrogram 后台任务与会话连接。

    Pyrogram 的 ``Dispatcher.stop()`` 会向 ``updates_queue`` 队尾投递哨兵并等待
    所有积压更新消费完毕；当 ``_safe_close_client`` 中的 ``wait_for(client.stop())``
    超时取消时，``client.is_initialized`` 仍为 ``True``，兜底调用
    ``client.disconnect()`` 会因 ``Can't disconnect an initialized client`` 失败并被
    吞掉，紧接着 ``finally`` 关闭 SQLite 存储，导致 ``NetworkTask`` / ``PingTask`` /
    ``HandlerTasks`` 以僵尸状态常驻事件循环并持续泄漏内存。
    """
    deadline = time.monotonic() + max(0.1, min(timeout, 5.0))

    # 1. 先停主 session，阻止 NetworkTask 继续接收更新并向队列投递新任务
    session = getattr(client, "session", None)
    sessions_stopped = True
    if session is not None:
        sessions_stopped = await _force_stop_session(session, deadline)
        try:
            client.session = None
        except Exception:
            pass

    # 2. 先停止 updates_watchdog_task 与 dispatcher.handler_worker_tasks，
    #    确保不会有仍在运行的 handler 在清理期间再创建新的 media_session
    watchdog_event = getattr(client, "updates_watchdog_event", None)
    if watchdog_event is not None and hasattr(watchdog_event, "set"):
        try:
            watchdog_event.set()
        except Exception:
            pass
    watchdog_task = getattr(client, "updates_watchdog_task", None)
    if isinstance(watchdog_task, asyncio.Task):
        await _cancel_tasks_bounded([watchdog_task], deadline)
        try:
            client.updates_watchdog_task = None
        except Exception:
            pass

    dispatcher = getattr(client, "dispatcher", None)
    if dispatcher is not None:
        worker_tasks = getattr(dispatcher, "handler_worker_tasks", None)
        if isinstance(worker_tasks, list) and worker_tasks:
            await _cancel_tasks_bounded(list(worker_tasks), deadline)
            try:
                worker_tasks.clear()
            except Exception:
                pass

        for attr_name in ("groups", "locks_list"):
            collection = getattr(dispatcher, attr_name, None)
            if hasattr(collection, "clear"):
                try:
                    collection.clear()
                except Exception:
                    pass

        updates_queue = getattr(dispatcher, "updates_queue", None)
        if updates_queue is not None and hasattr(updates_queue, "get_nowait"):
            while True:
                try:
                    updates_queue.get_nowait()
                except Exception:
                    break

    # 3. 停止并清空所有子会话（兼容 media_sessions 与旧版 sessions 映射，按对象去重）
    seen_session_ids: set[int] = set()
    secondary_sessions: list[Any] = []
    session_mappings: list[dict[Any, Any]] = []
    for attr_name in ("media_sessions", "sessions"):
        mapping = getattr(client, attr_name, None)
        if isinstance(mapping, dict) and mapping:
            session_mappings.append(mapping)
            for sub_session in list(mapping.values()):
                if sub_session is None or id(sub_session) in seen_session_ids:
                    continue
                seen_session_ids.add(id(sub_session))
                secondary_sessions.append(sub_session)

    total_secondary = len(secondary_sessions)
    for idx, sub_session in enumerate(secondary_sessions):
        left = total_secondary - idx
        sub_budget = _remaining_timeout(deadline) / left
        if not await _force_stop_session(sub_session, time.monotonic() + sub_budget):
            sessions_stopped = False

    for mapping in session_mappings:
        try:
            mapping.clear()
        except Exception:
            pass

    # 4. 复位初始化状态；若无底层 session（如自定义/替身客户端）且仍连接，再调用 disconnect()
    if getattr(client, "is_initialized", False):
        try:
            client.is_initialized = False
        except Exception:
            pass

    if getattr(client, "is_connected", False):
        disconnected = not hasattr(client, "disconnect")
        if session is not None:
            disconnected = sessions_stopped
        elif retry_disconnect and hasattr(client, "disconnect"):
            try:
                res = client.disconnect()
                if asyncio.iscoroutine(res):
                    disconnected = await _await_coroutine_bounded(res, deadline)
                else:
                    disconnected = True
            except Exception:
                disconnected = False
        if disconnected:
            try:
                client.is_connected = False
            except Exception:
                pass


async def _run_shielded_teardown(
    client: Any, timeout: float, *, retry_disconnect: bool = True
) -> bool:
    """在强制清理期间屏蔽外层取消，防止未停任务就关闭 storage；返回期间是否收到取消。"""
    teardown_task = asyncio.create_task(
        _force_teardown_client(
            client, timeout=timeout, retry_disconnect=retry_disconnect
        )
    )
    teardown_task.add_done_callback(_consume_task_exception)
    cancelled = False
    while not teardown_task.done():
        try:
            await asyncio.shield(teardown_task)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            break
    return cancelled


async def _cleanup_residual_sessions(sessions: list[Any], timeout: float) -> None:
    """收尾主关闭路径返回后仍残留连接或后台任务的 session。"""
    deadline = time.monotonic() + max(0.1, min(timeout, 5.0))
    total = len(sessions)
    for idx, session in enumerate(sessions):
        left = total - idx
        sub_budget = _remaining_timeout(deadline) / left
        await _force_stop_session(session, time.monotonic() + sub_budget)


async def _run_shielded_session_cleanup(sessions: list[Any], timeout: float) -> bool:
    """在屏蔽外层取消的情况下收尾残留 session；返回期间是否收到取消。"""
    cleanup_task = asyncio.create_task(_cleanup_residual_sessions(sessions, timeout))
    cleanup_task.add_done_callback(_consume_task_exception)
    cancelled = False
    while not cleanup_task.done():
        try:
            await asyncio.shield(cleanup_task)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            break
    return cancelled


async def _safe_close_client(
    client, timeout: float = 5.0, *, strict: bool = False
) -> None:
    """安全停止/断开 Pyrogram client，避免未初始化的连接调用 stop() 报错且未释放 SQLite。"""
    if strict:
        if getattr(client, "is_initialized", False):
            await asyncio.wait_for(client.stop(), timeout=timeout)
        else:
            await asyncio.wait_for(client.disconnect(), timeout=timeout)
        from tg_signer.core.gateway.runtime import release_gateway_client

        await release_gateway_client(client)
        return

    fallback_timeout = max(0.5, min(timeout / 2, 2.5))
    primary_used_disconnect = False
    initial_sessions = _collect_client_sessions(client)
    try:
        try:
            if (
                getattr(client, "is_connected", False)
                and getattr(client, "is_initialized", None) is False
                and hasattr(client, "disconnect")
            ):
                primary_used_disconnect = True
                await asyncio.wait_for(client.disconnect(), timeout=timeout)
            elif hasattr(client, "stop"):
                await asyncio.wait_for(client.stop(), timeout=timeout)
            elif hasattr(client, "disconnect") and getattr(
                client, "is_connected", False
            ):
                primary_used_disconnect = True
                await asyncio.wait_for(client.disconnect(), timeout=timeout)
        except asyncio.CancelledError:
            # 外部取消不能绕过清理直接进 finally 关库，先完成有界强制清理再重新抛出
            await _run_shielded_teardown(
                client,
                timeout=fallback_timeout,
                retry_disconnect=not primary_used_disconnect,
            )
            raise
        except ConnectionError:
            # Pyrogram 在未初始化时调用 stop() 会抛出 ConnectionError("Client is already terminated")
            disconnect_failed = False
            try:
                if (
                    not primary_used_disconnect
                    and hasattr(client, "disconnect")
                    and getattr(client, "is_connected", False)
                ):
                    await asyncio.wait_for(
                        client.disconnect(), timeout=fallback_timeout
                    )
            except asyncio.CancelledError:
                await _run_shielded_teardown(
                    client, timeout=fallback_timeout, retry_disconnect=False
                )
                raise
            except Exception:
                disconnect_failed = True
            if disconnect_failed or _has_live_background_resources(client):
                can_retry_disconnect = not primary_used_disconnect and bool(
                    getattr(client, "is_initialized", False)
                )
                if await _run_shielded_teardown(
                    client,
                    timeout=fallback_timeout,
                    retry_disconnect=can_retry_disconnect,
                ):
                    raise asyncio.CancelledError()
        except Exception as e:
            logger.warning("安全关闭客户端失败 (%s): %s", type(e).__name__, e)
            if await _run_shielded_teardown(
                client,
                timeout=fallback_timeout,
                retry_disconnect=not primary_used_disconnect,
            ):
                raise asyncio.CancelledError()

        # 主关闭路径正常返回后，仍可能因 session 处于 STOPPING 被提前返回而遗留连接/任务，
        # 此时 client.session 已被置空，需要基于关闭前捕获的 session 做最后收尾。
        residual_sessions = [
            session for session in initial_sessions if _session_needs_cleanup(session)
        ]
        if residual_sessions and await _run_shielded_session_cleanup(
            residual_sessions, fallback_timeout
        ):
            raise asyncio.CancelledError()
    finally:
        try:
            storage = getattr(client, "storage", None)
            if storage and hasattr(storage, "close"):
                res = storage.close()
                if asyncio.iscoroutine(res):
                    await asyncio.wait_for(res, timeout=2.0)
        except Exception:
            pass
        # 客户端已经关闭：解除 Gateway 借用绑定，避免 Actor 继续指向失效连接。
        # 延迟导入防止 client.py <- gateway.runtime 的模块级循环依赖。
        try:
            from tg_signer.core.gateway.runtime import release_gateway_client

            await release_gateway_client(client)
        except Exception:
            pass


def _schedule_client_retire(client: Any, key: str) -> None:
    """异步关闭被替换的共享客户端，避免已建立的连接与会话存储泄漏。"""
    if not getattr(client, "is_connected", False):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.warning("无运行中的事件循环，无法回收旧 Telegram 客户端: key=%s", key)
        return
    if loop.is_closed():
        logger.warning("事件循环已关闭，无法回收旧 Telegram 客户端: key=%s", key)
        return

    task = loop.create_task(_safe_close_client(client, timeout=5.0))
    pending = _PENDING_CLIENT_RETIRES.setdefault(key, set())
    pending.add(task)

    def _cleanup(completed: asyncio.Task) -> None:
        tasks = _PENDING_CLIENT_RETIRES.get(key)
        if tasks is not None:
            tasks.discard(completed)
            if not tasks:
                _PENDING_CLIENT_RETIRES.pop(key, None)
        if completed.cancelled():
            return
        exc = completed.exception()
        if exc is not None:
            logger.warning("回收旧 Telegram 客户端失败: key=%s, error=%s", key, exc)

    task.add_done_callback(_cleanup)


async def _await_pending_client_retires(key: str) -> None:
    """等待同缓存键旧客户端完成回收，保证新连接不会争用同一会话文件。"""
    tasks = list(_PENDING_CLIENT_RETIRES.get(key, ()))
    if not tasks:
        return
    loop = asyncio.get_running_loop()
    for task in tasks:
        if task.done() or task.get_loop() is not loop:
            continue
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass


def _schedule_deferred_client_close(key: str, name: str) -> Optional[asyncio.Task]:
    """为等锁超时的非 strict close 登记去重后的延迟关闭任务。

    任务等待目标客户端锁释放后检查引用计数：
    - 若已有活跃引用（refs > 0），不打断在途客户端，交由持有者 __aexit__ 归零时收敛；
    - 若无活跃引用（refs <= 0），安全关闭连接并从 _CLIENT_INSTANCES/_CLIENT_REFS 移出。
    """
    existing = _PENDING_DEFERRED_CLOSES.get(key)
    if existing is not None and not existing.done():
        return existing

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.warning("无运行中的事件循环，无法调度客户端延迟关闭: key=%s", key)
        return None
    if loop.is_closed():
        logger.warning("事件循环已关闭，无法调度客户端延迟关闭: key=%s", key)
        return None

    async def _deferred_close() -> None:
        lock = get_client_lock(key)
        async with lock:
            client = _CLIENT_INSTANCES.get(key)
            if client is None:
                _CLIENT_REFS.pop(key, None)
                return
            refs = _CLIENT_REFS.get(key, 0)
            if refs > 0:
                logger.info(
                    "延迟关闭检测到客户端仍有活跃引用，交由持有者退出时收敛: key=%s, refs=%d",
                    key,
                    refs,
                )
                return
            if getattr(client, "is_connected", False):
                try:
                    await _safe_close_client(client, timeout=5.0, strict=False)
                except Exception as exc:
                    logger.warning(
                        "延迟关闭客户端 %s 失败: key=%s, error=%s", name, key, exc
                    )
            if _CLIENT_INSTANCES.get(key) is client:
                _CLIENT_INSTANCES.pop(key, None)
            _CLIENT_REFS.pop(key, None)

    task = loop.create_task(_deferred_close())
    _PENDING_DEFERRED_CLOSES[key] = task

    def _cleanup(completed: asyncio.Task) -> None:
        if _PENDING_DEFERRED_CLOSES.get(key) is completed:
            _PENDING_DEFERRED_CLOSES.pop(key, None)
        if completed.cancelled():
            return
        exc = completed.exception()
        if exc is not None:
            logger.warning("客户端延迟关闭任务异常: key=%s, error=%s", key, exc)

    task.add_done_callback(_cleanup)
    return task


async def drain_pending_client_retires(timeout: float = 5.0) -> int:
    """等待并排空当前事件循环上所有待完成的客户端回收与延迟关闭任务。

    返回已处理的任务数量；超时仅告警并取消剩余任务，不阻断停机流程。
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return 0

    tasks: list[asyncio.Task] = []
    for key, task_set in list(_PENDING_CLIENT_RETIRES.items()):
        for task in list(task_set):
            if task.done():
                task_set.discard(task)
            elif task.get_loop() is loop:
                tasks.append(task)
        if not task_set:
            _PENDING_CLIENT_RETIRES.pop(key, None)

    for key, task in list(_PENDING_DEFERRED_CLOSES.items()):
        if task.done():
            _PENDING_DEFERRED_CLOSES.pop(key, None)
        elif task.get_loop() is loop:
            tasks.append(task)

    if not tasks:
        return 0

    try:
        await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True), timeout=timeout
        )
    except asyncio.TimeoutError:
        remaining = [t for t in tasks if not t.done()]
        logger.warning(
            "等待 %d 个待回收 Telegram 客户端任务超时 (%.1fs)，转为取消清理",
            len(remaining),
            timeout,
        )
        for task in remaining:
            task.cancel()
        await asyncio.gather(*remaining, return_exceptions=True)

    for key in list(_PENDING_CLIENT_RETIRES.keys()):
        task_set = _PENDING_CLIENT_RETIRES.get(key)
        if task_set is not None:
            for t in list(task_set):
                if t.done():
                    task_set.discard(t)
            if not task_set:
                _PENDING_CLIENT_RETIRES.pop(key, None)

    for key, task in list(_PENDING_DEFERRED_CLOSES.items()):
        if task.done():
            _PENDING_DEFERRED_CLOSES.pop(key, None)

    return len(tasks)


@contextlib.asynccontextmanager
async def borrow_cached_client(
    client: Any,
    *,
    connect_timeout: Optional[float] = None,
):
    """受管借用缓存客户端，保证引用计数与连接归属一致。

    - 对纳入 _CLIENT_INSTANCES 缓存的客户端：持客户端锁递增 _CLIENT_REFS，
      未连接时建立连接；退出（成功/失败/取消）时递减 _CLIENT_REFS，仅归零时
      安全关闭并移出缓存，已有其它引用时绝不关闭共享连接。
    - 对未纳入缓存的测试替身：优先走其 __aenter__/__aexit__，否则按需 connect
      并在退出时清理新建连接。
    """
    key = getattr(client, "key", None)
    managed = bool(key) and _CLIENT_INSTANCES.get(key) is client

    if not managed:
        if hasattr(client, "__aenter__") and hasattr(client, "__aexit__"):
            async with client:
                yield client
            return
        was_connected = bool(getattr(client, "is_connected", False))
        if not was_connected:
            if connect_timeout is not None:
                await asyncio.wait_for(client.connect(), timeout=connect_timeout)
            else:
                await client.connect()
        try:
            yield client
        finally:
            if not was_connected and getattr(client, "is_connected", False):
                with contextlib.suppress(Exception):
                    await _safe_close_client(client, timeout=5.0)
        return

    lock = get_client_lock(key)
    acquired_ref = False
    async with lock:
        await _await_pending_client_retires(key)
        _CLIENT_REFS[key] += 1
        acquired_ref = True
        try:
            if not getattr(client, "is_connected", False):
                if connect_timeout is not None:
                    await asyncio.wait_for(client.connect(), timeout=connect_timeout)
                else:
                    await client.connect()
        except BaseException:
            _CLIENT_REFS[key] -= 1
            acquired_ref = False
            if _CLIENT_REFS[key] <= 0:
                _CLIENT_REFS.pop(key, None)
                if _CLIENT_INSTANCES.get(key) is client:
                    _CLIENT_INSTANCES.pop(key, None)
                if getattr(client, "is_connected", False):
                    with contextlib.suppress(Exception):
                        await _safe_close_client(client, timeout=3.0)
            raise

    try:
        yield client
    finally:
        if acquired_ref:

            async def _release_borrowed() -> None:
                async with lock:
                    _CLIENT_REFS[key] -= 1
                    if _CLIENT_REFS[key] <= 0:
                        _CLIENT_REFS[key] = 0
                        try:
                            if getattr(client, "is_connected", False):
                                await _safe_close_client(client, timeout=5.0)
                        except Exception:
                            pass
                        finally:
                            if _CLIENT_INSTANCES.get(key) is client:
                                _CLIENT_INSTANCES.pop(key, None)
                            _CLIENT_REFS.pop(key, None)

            release_task = asyncio.ensure_future(_release_borrowed())
            try:
                await asyncio.shield(release_task)
            except asyncio.CancelledError:
                await asyncio.gather(release_task, return_exceptions=True)
                raise


async def close_cached_clients(retire_timeout: float = 5.0) -> None:
    """关闭已缓存会话及其存储句柄，并排空待回收任务（幂等、并发安全）。"""
    for key, client in list(_CLIENT_INSTANCES.items()):
        try:
            await _safe_close_client(client)
        except Exception as exc:
            logger.warning("关闭缓存 Telegram 客户端失败: key=%s, error=%s", key, exc)
        invalidate_cached_client(key)
    await drain_pending_client_retires(timeout=retire_timeout)


def share_file_client(name: str, workdir: Union[str, pathlib.Path]) -> bool:
    """只有实际存在 SQLite 会话时才共享文件连接。"""
    return (
        os.getenv("SIGN_TASK_FORCE_IN_MEMORY") != "1"
        and os.getenv("SIGN_TASK_SHARE_FILE_CLIENT", "1") != "0"
        and (pathlib.Path(workdir) / f"{name}.session").is_file()
    )


def get_client(
    name: str = "my_account",
    proxy: dict = None,
    workdir: Union[str, pathlib.Path] = ".",
    session_string: str = None,
    in_memory: bool = False,
    api_id: int = None,
    api_hash: str = None,
    device_model: str = None,
    system_version: str = None,
    app_version: str = None,
    lang_code: str = None,
    system_lang_code: str = None,
    **kwargs,
) -> Client:
    if not in_memory and not session_string and share_file_client(name, workdir):
        # 最先进入的探活也必须启动更新分发器，活跃连接无法安全切换模式。
        kwargs["no_updates"] = False
    proxy = proxy or get_proxy()

    # fail-closed：显式只传了 api_id / api_hash 中的一项时，禁止与全局配置拼接
    api_id, api_hash = resolve_account_api_credentials(
        name, api_id=api_id, api_hash=api_hash
    )

    credential_fp = _credential_fingerprint(api_id, api_hash)

    # Use separate cache keys for in-memory vs file-mode clients to prevent
    # database lock conflicts when keyword monitor (file mode) and manual
    # task execution (in-memory mode) run on the same account.
    # 凭据指纹纳入缓存键：账号凭据变更后不会复用旧连接，file 与 ::memory
    # 两种模式各自独立失效。
    base_key = str(pathlib.Path(workdir).joinpath(name).resolve())
    cred_key = f"{base_key}::cred={credential_fp}"
    key = f"{cred_key}::memory" if in_memory else cred_key

    extra_device_kwargs = {}
    if device_model is not None:
        extra_device_kwargs["device_model"] = device_model
    if system_version is not None:
        extra_device_kwargs["system_version"] = system_version
    if app_version is not None:
        extra_device_kwargs["app_version"] = app_version
    if lang_code is not None:
        extra_device_kwargs["lang_code"] = lang_code
    if system_lang_code is not None:
        extra_device_kwargs["system_lang_code"] = system_lang_code

    if key in _CLIENT_INSTANCES:
        existing = _CLIENT_INSTANCES[key]
        requested_no_updates = kwargs.get("no_updates")
        existing_no_updates = getattr(existing, "_tg_signpulse_no_updates", None)
        refs = _CLIENT_REFS.get(key, 0)

        device_changed = any(
            getattr(existing, k, None) != v for k, v in extra_device_kwargs.items()
        )
        updates_mode_changed = (
            requested_no_updates is not None
            and existing_no_updates is not None
            and requested_no_updates != existing_no_updates
        )

        if updates_mode_changed and not device_changed and refs <= 0:
            # 仅 connect 过、尚未 initialize 的客户端还没启动更新分发器，
            # 原地切换开关即可复用既有连接，也避免账号预检/保活遗留的
            # no_updates=True 连接导致后续签到任务收不到机器人回复。
            if getattr(existing, "is_connected", False) and not getattr(
                existing, "is_initialized", False
            ):
                try:
                    existing.no_updates = requested_no_updates
                    existing._tg_signpulse_no_updates = requested_no_updates
                    return existing
                except Exception:
                    logger.debug("原地切换客户端更新模式失败，改为重建", exc_info=True)

        if (updates_mode_changed or device_changed) and refs <= 0:
            _CLIENT_INSTANCES.pop(key, None)
            _schedule_client_retire(existing, key)
        else:
            if updates_mode_changed:
                logger.debug(
                    "客户端更新模式与本次请求不一致，但仍有活跃引用，继续复用: key=%s, requested_no_updates=%s",
                    key,
                    requested_no_updates,
                )
            return existing

    client = Client(
        name,
        api_id=api_id,
        api_hash=api_hash,
        proxy=proxy,
        workdir=workdir,
        session_string=session_string,
        in_memory=in_memory,
        key=key,
        **extra_device_kwargs,
        **kwargs,
    )
    _CLIENT_INSTANCES[key] = client
    return client


async def close_client_by_name(
    name: str,
    workdir: Union[str, pathlib.Path] = ".",
    *,
    strict: bool = False,
    lock_timeout: Optional[float] = None,
):
    """Close cached client instance(s) by name and release resources safely.

    When strict=False and acquiring the client lock times out (e.g. an in-flight
    __aenter__ holds the lock), keep _CLIENT_INSTANCES and _CLIENT_REFS intact
    instead of forcefully closing/popping, and schedule a tracked deferred close
    that converges once the lock is released.
    """
    timeout = (
        CLIENT_CLOSE_LOCK_TIMEOUT_SECONDS
        if lock_timeout is None
        else max(0.0, float(lock_timeout))
    )
    base_key = str(pathlib.Path(workdir).joinpath(name).resolve())
    keys_to_clean = [
        k
        for k in list(_CLIENT_INSTANCES.keys())
        if k == base_key or k.startswith(f"{base_key}::")
    ]
    if not keys_to_clean:
        keys_to_clean = [base_key]

    deferred_keys: set[str] = set()

    for key in keys_to_clean:
        lock = _CLIENT_ASYNC_LOCKS.get(key)
        acquired = False
        if lock is not None:
            try:
                # Try to acquire with timeout to serialize cleanup
                await asyncio.wait_for(lock.acquire(), timeout=timeout)
                acquired = True
            except asyncio.TimeoutError:
                if strict:
                    raise
                logger.warning(
                    "Timeout waiting for lock on client key %s, scheduling deferred close",
                    key,
                )
                deferred_keys.add(key)
                if CLIENT_DEFERRED_CLOSE_ENABLED:
                    _schedule_deferred_client_close(key, name)
                continue
        try:
            client = _CLIENT_INSTANCES.get(key)
            if client and getattr(client, "is_connected", False):
                try:
                    await _safe_close_client(client, timeout=5.0, strict=strict)
                    if strict and getattr(client, "is_connected", False):
                        raise RuntimeError("Client is still connected")
                except Exception as e:
                    if strict:
                        raise
                    logger.warning("停止客户端 %s 失败: %s", name, e)
            _CLIENT_INSTANCES.pop(key, None)
            _CLIENT_REFS.pop(key, None)
        finally:
            if acquired and lock is not None:
                lock.release()

    if not deferred_keys:
        invalidate_cached_client(base_key)
    else:
        for key in keys_to_clean:
            if key not in deferred_keys:
                invalidate_cached_client(key)


def get_task_timezone():
    """任务时区：TZ / APP_TIMEZONE，默认 Asia/Hong_Kong（与 UTC+8 一致）。"""
    tz_name = (
        os.environ.get("TZ") or os.environ.get("APP_TIMEZONE") or "Asia/Hong_Kong"
    ).strip() or "Asia/Hong_Kong"
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(tz_name)
    except Exception:
        return timezone(timedelta(hours=8))


def get_now():
    """当前任务时区时间（默认香港/UTC+8，可被 TZ/APP_TIMEZONE 覆盖）。"""
    return datetime.now(tz=get_task_timezone())


def make_dirs(path: pathlib.Path, exist_ok=True):
    path = pathlib.Path(path)
    if not path.is_dir():
        os.makedirs(path, exist_ok=exist_ok)
    return path
