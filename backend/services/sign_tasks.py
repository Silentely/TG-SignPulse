"""
签到任务服务层
提供签到任务的 CRUD 操作和执行功能
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import threading
import time
import uuid
import weakref
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, MutableMapping, Optional

from sqlalchemy.exc import OperationalError

from backend.core.config import get_settings
from backend.core.database import get_session_local
from backend.infrastructure.persistence import get_persistence_bridge
from backend.infrastructure.persistence.migration import (
    TaskStorageMode,
    read_task_storage_mode,
    task_storage_state_file,
)
from backend.models.wildcard_tombstone import WildcardTombstoneModel
from backend.services.persistence_diagnostics import get_persistence_diagnostics
from backend.services.sign_task_backend import BackendUserSigner
from backend.services.sign_task_config_build import normalize_stored_task_fields
from backend.services.sign_task_config_inspect import (
    task_has_keyword_monitor,
    task_requires_updates,
)
from backend.services.sign_task_context import (
    ACTIVE_LOG_CLEANUP_DELAY_SECONDS,
    _task_retry_count_var,  # noqa: F401
)
from backend.services.sign_task_crud import SignTaskCrudMixin
from backend.services.sign_task_failure import (
    FailureCategory,
    message_indicates_strong_failure,
)
from backend.services.sign_task_history_query_service import (
    SignTaskHistoryQueryService,
)
from backend.services.sign_task_history_store import SignTaskHistoryStore
from backend.services.sign_task_message import (
    format_target_message_summary,
    message_matches_thread,
)
from backend.services.sign_task_run_status import (
    PHASE_STARTING,
    RUN_STATE_CANCELLED,
    RUN_STATE_FINISHED,
    RUN_STATE_RUNNING,
    RUN_STATE_TIMEOUT,
    build_run_status,
    build_runner_failure_result,
    idle_running_placeholder,
    is_terminal_run_state,
    is_timeout_error_message,
    make_task_key,
    resolve_stored_run_status,
    resolve_terminal_failure_category,
    summarize_active_run,
)
from backend.services.sign_task_text import repair_mojibake
from backend.services.task_list_cache import TaskListCache
from backend.utils.atomic_io import (
    path_write_lock,
    read_json_safe,
    write_json_atomic,
)
from backend.utils.cache import TTLCache
from backend.utils.names import validate_storage_name
from backend.utils.storage import move_storage_path
from backend.utils.tg_session import (
    is_string_session_mode,
    list_account_names,
    resolve_effective_proxy,
)
from backend.utils.time import utc_now_iso
from tg_signer.async_utils import create_logged_task, schedule_deferred_cleanup
from tg_signer.config import SignConfigV3
from tg_signer.utils import read_positive_int_env

settings = get_settings()

_service_logger = logging.getLogger("backend.sign_tasks")

TASK_CONFIG_SCAN_ATTEMPTS = 3
FileStamp = tuple[int, int, int, int, int]
OrmTaskRows = dict[tuple[str, str], tuple[str, datetime]]


def _record_orm_read_fallback(reason: str) -> None:
    count = get_persistence_diagnostics().record_task_orm_read_fallback()
    _service_logger.warning(
        "任务配置 ORM 读取降级至 JSON (%s，累计 %d 次)", reason, count
    )


def _file_stamp(path: Path) -> FileStamp | None:
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


@dataclass(frozen=True)
class TaskConfigScan:
    tasks: list[dict[str, Any]]
    epoch: int
    stamps: dict[Path, FileStamp | None]
    failures: list[dict[str, str]] = field(default_factory=list)

    def matches_disk(self) -> bool:
        try:
            return all(
                _file_stamp(path) == stamp for path, stamp in self.stamps.items()
            )
        except OSError as exc:
            _service_logger.debug("校验任务配置版本失败: %s", exc)
            return False


# 延迟清理间隔（秒）：任务结束一段时间后回收内存中的运行痕迹
# 运行状态：执行结束后 600 秒（10 分钟）无新状态即回收
RUN_STATUS_CLEANUP_DELAY_SECONDS = 600
# 活跃运行列表返回上限：超出截断并告警，防止异常堆积撑大响应
MAX_ACTIVE_RUNS = 100

__all__ = [
    "SignTaskService",
    "get_sign_task_service",
]


def _ensure_wildcard_tombstone_table(db: Any) -> None:
    try:
        WildcardTombstoneModel.__table__.create(bind=db.get_bind(), checkfirst=True)
    except Exception as e:
        _service_logger.debug("Failed to auto-create wildcard_tombstones table: %s", e)


class SignTaskService(SignTaskCrudMixin):
    """签到任务服务类（历史委托至 SignTaskHistoryStore，CRUD 见 SignTaskCrudMixin）"""

    def __init__(self):
        from backend.core.config import get_settings

        settings = get_settings()
        self.workdir = settings.resolve_workdir()
        self.signs_dir = self.workdir / "signs"
        self.run_history_dir = self.workdir / "history"
        self.signs_dir.mkdir(parents=True, exist_ok=True)
        self.run_history_dir.mkdir(parents=True, exist_ok=True)
        _service_logger.info(
            "SignTaskService initialized, signs_dir=%s", self.signs_dir
        )
        self._active_logs: Dict[
            tuple[str, str], List[str]
        ] = {}  # (account, task) -> logs
        self._active_logs_by_run: Dict[
            tuple[str, str, str], List[str]
        ] = {}  # (account, task, run_id) -> logs
        self._active_tasks: Dict[
            tuple[str, str], bool
        ] = {}  # (account, task) -> running
        self._cleanup_tasks: Dict[tuple[str, str], asyncio.Task] = {}
        self._run_statuses: Dict[tuple[str, str], Dict[str, Any]] = {}
        self._run_status_cleanup_tasks: Dict[tuple[str, str], asyncio.Task] = {}
        self._background_run_tasks: Dict[tuple[str, str], asyncio.Task] = {}
        self._draining = False
        self._tasks_cache = None  # 兼容旧引用：list 或 None
        self._task_config_epoch = 0
        self._sync_failures: list[dict[str, str]] = []
        self._scheduler_sync_failures: list[dict[str, str]] = []
        # 通配任务删除记录：已持久化至数据库 wildcard_tombstones 表 (WildcardTombstoneModel)，
        # 彻底替换原有的易失内存字典，确保服务重启后不复活。
        # _wildcard_removed_cache 作为进程内镜像：当数据库短暂不可用时，回退到该镜像而非
        # 直接失败开放返回空集，避免已删除副本被 _expand_wildcard_tasks 重新铺开而"复活"。
        self._wildcard_removed_cache: Dict[tuple[str, str], bool] = {}
        self._cache_refresh_deferred = 0  # >0 时挂起写后全量缓存刷新（批量写优化）
        self._cache_refresh_dirty = False  # defer 期间确有写后刷新被抑制时置 True
        self._cache_refresh_lock = (
            threading.Lock()
        )  # 保护计数器与脏位，兼容线程池路由并发
        # TTL 列表缓存（与 _tasks_cache 同步），避免长时间持有过期扫描结果
        list_ttl = float(os.getenv("SIGN_TASK_LIST_CACHE_TTL", "30") or "30")
        effective_ttl = max(list_ttl, 1.0)
        self._tasks_list_ttl = TTLCache(maxsize=2, ttl=effective_ttl)
        self._task_list_cache = TaskListCache(ttl=effective_ttl)
        self._task_list_ttl_ref = self._tasks_list_ttl
        self._account_locks: MutableMapping[str, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )  # 账号锁（弱引用管理）
        self._account_last_run_end: Dict[str, float] = {}  # 账号最后一次结束时间
        # 冷却/历史天数通过 property 读 runtime_settings（面板可覆盖 env）
        self._history_max_entries = read_positive_int_env(
            "SIGN_TASK_HISTORY_MAX_ENTRIES", 100, 10
        )
        self._history_max_flow_lines = read_positive_int_env(
            "SIGN_TASK_HISTORY_MAX_FLOW_LINES", 5000, 20
        )
        self._history_max_line_chars = read_positive_int_env(
            "SIGN_TASK_HISTORY_MAX_LINE_CHARS", 2000, 80
        )
        self._max_account_last_run_entries = 100  # Bound account tracking
        self._history_store: Optional[SignTaskHistoryStore] = None
        self.history_store = SignTaskHistoryStore(
            self.run_history_dir,
            self.signs_dir,
            max_entries_per_file=self._history_max_entries,
            max_flow_lines=self._history_max_flow_lines,
            max_line_chars=self._history_max_line_chars,
        )
        self._history_query_service = self._build_history_query_service()
        self._cleanup_old_logs()

    def _build_history_query_service(self) -> SignTaskHistoryQueryService:
        return SignTaskHistoryQueryService(
            get_history_store=lambda: self.history_store,
            list_tasks=lambda *args, **kwargs: self.list_tasks(*args, **kwargs),
            get_task=lambda *args, **kwargs: self.get_task(*args, **kwargs),
            normalize_account_names=lambda account_names=None, account_name=None: (
                getattr(
                    self,
                    "_normalize_account_names",
                    SignTaskService._normalize_account_names,
                )(account_names, account_name)
            ),
            repair_mojibake=lambda text: getattr(
                self, "_repair_mojibake", SignTaskService._repair_mojibake
            )(text),
            get_max_flow_lines=lambda: getattr(self, "_history_max_flow_lines", 5000),
            get_max_line_chars=lambda: getattr(self, "_history_max_line_chars", 2000),
        )

    def _history_query(self) -> SignTaskHistoryQueryService:
        query_service = getattr(self, "_history_query_service", None)
        if query_service is not None:
            return query_service
        return SignTaskService._build_history_query_service(self)

    @property
    def history_store(self) -> Optional[SignTaskHistoryStore]:
        store = getattr(self, "_history_store", None)
        curr_history_dir = getattr(self, "run_history_dir", None)
        if not isinstance(curr_history_dir, Path):
            return store
        signs_dir = getattr(self, "signs_dir", None)
        signs_dir_path = signs_dir if isinstance(signs_dir, Path) else None
        if store is None or store.history_dir != curr_history_dir:
            max_entries = getattr(self, "_history_max_entries", 50)
            max_flow_lines = getattr(self, "_history_max_flow_lines", 200)
            max_line_chars = getattr(self, "_history_max_line_chars", 500)
            store = SignTaskHistoryStore(
                curr_history_dir,
                signs_dir_path,
                max_entries_per_file=max_entries,
                max_flow_lines=max_flow_lines,
                max_line_chars=max_line_chars,
            )
            self._history_store = store
        return store

    @history_store.setter
    def history_store(self, store: SignTaskHistoryStore) -> None:
        self._history_store = store
        if store is not None and getattr(store, "history_dir", None) is not None:
            self.run_history_dir = store.history_dir

    def reset_account_run_coordination(self, account_name: str) -> None:
        """Discard the deleted account's cooldown and run lock."""
        self._account_last_run_end.pop(account_name, None)
        self._account_locks.pop(account_name, None)

    def get_account_last_run_end(self, account_name: str) -> Optional[float]:
        """获取账号最近一次任务结束时间戳（用于账号冷却计算）。"""
        return self._account_last_run_end.get(account_name)

    def set_account_last_run_end(
        self, account_name: str, timestamp: Optional[float] = None
    ) -> float:
        """记录账号最近一次任务结束时间戳并返回记录值。"""
        ts = time.time() if timestamp is None else float(timestamp)
        self._account_last_run_end[account_name] = ts
        return ts

    @property
    def _account_cooldown_seconds(self) -> int:
        from backend.services.runtime_settings import get_account_cooldown

        return get_account_cooldown()

    @property
    def _history_max_age_days(self) -> int:
        from backend.services.runtime_settings import get_history_max_age_days

        return get_history_max_age_days()

    def _prune_stale_entries(self) -> None:
        """Remove stale entries from internal tracking dicts to prevent memory growth."""
        # Prune _active_tasks entries that are False (task completed)
        stale_keys = [k for k, v in self._active_tasks.items() if not v]
        for key in stale_keys:
            self._active_tasks.pop(key, None)

        # Prune _active_logs for tasks that are no longer running and have no cleanup pending
        for key in list(self._active_logs.keys()):
            if (
                not self._active_tasks.get(key, False)
                and key not in self._cleanup_tasks
            ):
                self._active_logs.pop(key, None)

        # Prune _active_logs_by_run for inactive runs without pending cleanup
        if hasattr(self, "_active_logs_by_run"):
            for run_key in list(self._active_logs_by_run.keys()):
                task_k = (run_key[0], run_key[1])
                if (
                    not self._active_tasks.get(task_k, False)
                    and task_k not in self._cleanup_tasks
                ):
                    self._active_logs_by_run.pop(run_key, None)

        # Prune completed background run tasks
        done_keys = [k for k, t in self._background_run_tasks.items() if t.done()]
        for key in done_keys:
            self._background_run_tasks.pop(key, None)

        # Prune completed cleanup tasks
        done_cleanup = [k for k, t in self._cleanup_tasks.items() if t.done()]
        for key in done_cleanup:
            self._cleanup_tasks.pop(key, None)

        done_status_cleanup = [
            k for k, t in self._run_status_cleanup_tasks.items() if t.done()
        ]
        for key in done_status_cleanup:
            self._run_status_cleanup_tasks.pop(key, None)

        # 终态 run status：若已无 active/background，尽快释放（保留 cleanup 定时器负责延迟删除时跳过）
        from backend.services.sign_task_run_status import is_terminal_run_state

        for key, status in list(self._run_statuses.items()):
            if key in self._run_status_cleanup_tasks:
                continue
            if self._active_tasks.get(key, False):
                continue
            if key in self._background_run_tasks:
                continue
            if is_terminal_run_state(str((status or {}).get("state") or "")):
                # 终态已落盘历史后可保留一小段供前端轮询；此处仅在无 cleanup 挂接时清理孤儿
                finished_at = str((status or {}).get("finished_at") or "")
                if not finished_at:
                    self._run_statuses.pop(key, None)

        # Bound _account_last_run_end to prevent unbounded growth
        if len(self._account_last_run_end) > self._max_account_last_run_entries:
            # Keep only the most recent entries
            sorted_entries = sorted(
                self._account_last_run_end.items(), key=lambda x: x[1], reverse=True
            )
            self._account_last_run_end = dict(
                sorted_entries[: self._max_account_last_run_entries]
            )

    @staticmethod
    def _task_requires_updates(task_config: Optional[Dict[str, Any]]) -> bool:
        return task_requires_updates(task_config)

    @staticmethod
    def _task_has_keyword_monitor(task_config: Optional[Dict[str, Any]]) -> bool:
        return task_has_keyword_monitor(task_config)

    @staticmethod
    def _message_matches_thread(message: Any, chat_config: Dict[str, Any]) -> bool:
        return message_matches_thread(message, chat_config)

    @staticmethod
    def _format_target_message_summary(message: Any) -> str:
        return format_target_message_summary(message)

    @classmethod
    def _message_indicates_strong_failure(cls, text: str) -> bool:
        return message_indicates_strong_failure(text)

    def _get_task_list_cache(self) -> TaskListCache:
        """懒初始化并返回 TaskListCache（兼容 __new__ 构造的测试对象与外部替换 _tasks_list_ttl）。"""
        ttl_obj = getattr(self, "_tasks_list_ttl", None)
        cache = getattr(self, "_task_list_cache", None)
        ttl_seconds = getattr(ttl_obj, "_ttl", 30.0) if ttl_obj is not None else 30.0
        if cache is None:
            cache = TaskListCache(ttl=ttl_seconds)
            self._task_list_cache = cache
            self._task_list_ttl_ref = ttl_obj
        elif ttl_obj is not None and ttl_obj is not getattr(
            self, "_task_list_ttl_ref", None
        ):
            cache.set_ttl(ttl_seconds)
            cache.invalidate()
            self._task_list_ttl_ref = ttl_obj
        return cache

    def _get_task_config_epoch(self) -> int:
        return int(getattr(self, "_task_config_epoch", 0))

    def get_task_storage_mode(self) -> TaskStorageMode:
        return read_task_storage_mode(task_storage_state_file(self.signs_dir))

    def _check_task_storage_state_locked(self) -> None:
        signs_dir = getattr(self, "signs_dir", None)
        if signs_dir is None:
            return
        try:
            stamp = _file_stamp(task_storage_state_file(signs_dir))
        except OSError:
            stamp = None
        if stamp != getattr(self, "_task_storage_state_stamp", None):
            self._task_storage_state_stamp = stamp
            self._invalidate_tasks_cache_locked()

    def get_task_list_version(self) -> Optional[tuple[int, int]]:
        """返回当前未过期任务列表快照的版本令牌 `(epoch, version)`；miss 或过期返回 None。"""
        with self._cache_refresh_lock:
            self._check_task_storage_state_locked()
            cache = self._get_task_list_cache()
            ttl_obj = getattr(self, "_tasks_list_ttl", None)
            if ttl_obj is not None and ttl_obj.get("all") is None:
                if cache.get_fresh() is not None:
                    cache.invalidate()
                return None
            return cache.get_version_token()

    def get_task_list_cache_stats(self) -> Dict[str, Any]:
        """返回任务列表缓存内部诊断指标（命中/未命中/扫描/single-flight 等待等）。"""
        return self._get_task_list_cache().stats()

    def invalidate_tasks_cache(self, account_name: Optional[str] = None) -> None:
        """主动失效任务列表缓存（配置导入/批量变更后调用）。

        ``account_name`` 仅为兼容旧调用签名保留：任务列表缓存按整体（键 ``all``）
        存放，无法按账号局部失效，因此无论是否传入都整体失效，保证读到最新配置。
        """
        with self._cache_refresh_lock:
            self._invalidate_tasks_cache_locked()

    def _invalidate_tasks_cache_locked(self) -> None:
        self._task_config_epoch = getattr(self, "_task_config_epoch", 0) + 1
        self._tasks_cache = None
        ttl_obj = getattr(self, "_tasks_list_ttl", None)
        if ttl_obj is not None:
            try:
                ttl_obj.clear()
            except Exception as exc:
                _service_logger.debug("清除任务列表 TTL 缓存失败: %s", exc)
        self._get_task_list_cache().invalidate()

    def _sync_tasks_list_ttl(self) -> None:
        """将当前 _tasks_cache 写回 TTL 槽，避免只清 list 却残留 TTL 旧值。"""
        with self._cache_refresh_lock:
            ttl_obj = getattr(self, "_tasks_list_ttl", None)
            cache = self._get_task_list_cache()
            try:
                if self._tasks_cache is None:
                    if ttl_obj is not None:
                        ttl_obj.clear()
                    cache.invalidate()
                else:
                    if ttl_obj is not None:
                        ttl_obj.set("all", self._tasks_cache)
                    if cache.get_fresh() is None:
                        cache.publish(self._tasks_cache, self._get_task_config_epoch())
            except Exception as exc:
                _service_logger.debug("同步任务列表 TTL 失败: %s", exc)

    def _refresh_tasks_cache_after_write(
        self,
        *,
        updated_tasks: Optional[Iterable[Dict[str, Any]]] = None,
        removed_keys: Optional[Iterable[tuple[str, str]]] = None,
    ) -> None:
        """CRUD 写盘后收敛缓存刷新：

        - defer 期间：失效缓存并标记脏位，由 defer_cache_refresh 退出时合并刷新一次；
        - 非 defer 且热缓存有效且提供了增量条目/删除键：原地增量更新快照，避免全量扫盘；
        - 其余场景：仅失效快照，由下一次读取执行 single-flight 扫描，不再强制立即全量扫盘。
        """
        with self._cache_refresh_lock:
            if getattr(self, "_cache_refresh_deferred", 0):
                self._invalidate_tasks_cache_locked()
                # defer 期间仅标记脏位，由 defer_cache_refresh 退出时统一补刷
                self._cache_refresh_dirty = True
                return

            has_incremental = updated_tasks is not None or removed_keys is not None
            if has_incremental:
                cache = self._get_task_list_cache()
                ttl_obj = getattr(self, "_tasks_list_ttl", None)
                ttl_valid = ttl_obj is None or ttl_obj.get("all") is not None
                if ttl_valid and cache.get_fresh() is not None:
                    self._task_config_epoch = getattr(self, "_task_config_epoch", 0) + 1
                    snap = None
                    if updated_tasks is not None:
                        snap = cache.upsert_tasks(
                            updated_tasks, epoch=self._task_config_epoch
                        )
                    if removed_keys is not None:
                        snap = cache.remove_tasks(
                            removed_keys, epoch=self._task_config_epoch
                        )
                    if snap is not None:
                        self._tasks_cache = snap.tasks
                        if ttl_obj is not None:
                            try:
                                ttl_obj.set("all", snap.tasks)
                            except Exception as exc:
                                _service_logger.debug(
                                    "增量同步任务列表 TTL 失败: %s", exc
                                )
                        return

            self._invalidate_tasks_cache_locked()

    @contextmanager
    def defer_cache_refresh(self):
        """批量写期间挂起每次写后的全量缓存刷新，退出时统一补刷一次。

        - 计数与脏位经锁保护：批量路由跑在事件循环，单任务路由跑在线程池，
          两者并发进入时自增/自减不会被拆开；
        - 仅当上下文中确有写后刷新被抑制（脏位）才补刷，纯 RUN 批量不做无谓 IO；
        - 补刷失败降级为 warning：写已落盘，不应让请求失败或遮蔽体内异常。
        """
        with self._cache_refresh_lock:
            self._cache_refresh_deferred = (
                getattr(self, "_cache_refresh_deferred", 0) + 1
            )
        try:
            yield
        finally:
            should_flush = False
            with self._cache_refresh_lock:
                self._cache_refresh_deferred -= 1
                if self._cache_refresh_deferred == 0 and getattr(
                    self, "_cache_refresh_dirty", False
                ):
                    self._cache_refresh_dirty = False
                    should_flush = True
            if should_flush:
                try:
                    self.list_tasks(force_refresh=True, aggregate=False)
                except Exception as exc:
                    _service_logger.warning(
                        "批量写退出时补刷任务缓存失败，交由下次访问惰性刷新: %s",
                        exc,
                    )

    async def _fetch_last_target_message_from_chat_history(
        self,
        signer: BackendUserSigner,
        task_config: Optional[Dict[str, Any]],
    ) -> str:
        if signer is None or not isinstance(task_config, dict):
            return ""

        from backend.services.sign_task_config_inspect import chat_has_group_reply

        chats = task_config.get("chats")
        if not isinstance(chats, list) or not chats:
            return ""
        private_ids = {
            str(chat.get("chat_id"))
            for chat in chats
            if isinstance(chat, dict) and chat_has_group_reply(chat)
        }
        chats = [
            chat
            for chat in chats
            if isinstance(chat, dict) and str(chat.get("chat_id")) not in private_ids
        ]
        if not chats:
            return ""

        history_limit = read_positive_int_env(
            "SIGN_TASK_LAST_TARGET_HISTORY_LIMIT",
            8,
            1,
        )
        best_text = ""
        best_timestamp = None
        fallback_text = ""
        fallback_timestamp = None

        # Skip if client was already terminated/disconnected after task finished
        try:
            app = signer.app
            if app is None:
                return ""
            # Check if client is still usable (not terminated)
            if not getattr(app, "is_connected", False) and not getattr(
                app, "is_initialized", False
            ):
                # Client already torn down - don't try to re-enter
                return ""
        except Exception:
            return ""

        try:
            async with signer.app:
                for chat in chats:
                    chat_id = chat.get("chat_id")
                    if chat_id in (None, ""):
                        continue

                    try:
                        # 历史按时间降序返回；逐条评估候选，跨 chat 聚合取最新非自己消息
                        async for message in signer.app.get_chat_history(
                            chat_id,
                            limit=history_limit,
                        ):
                            if not self._message_matches_thread(message, chat):
                                continue

                            candidate = self._format_target_message_summary(message)
                            if not candidate:
                                continue

                            message_time = getattr(message, "date", None)
                            from_user = getattr(message, "from_user", None)
                            is_self = bool(getattr(from_user, "is_self", False))

                            if not is_self:
                                if best_timestamp is None or (
                                    message_time is not None
                                    and message_time > best_timestamp
                                ):
                                    best_text = candidate
                                    best_timestamp = message_time
                            elif fallback_timestamp is None or (
                                message_time is not None
                                and message_time > fallback_timestamp
                            ):
                                fallback_text = candidate
                                fallback_timestamp = message_time
                    except Exception as exc:
                        _service_logger.debug("解析目标消息候选失败，跳过: %s", exc)
                        continue
        except Exception:
            # Silently ignore errors like "Client is already terminated"
            pass

        return best_text or fallback_text

    def _cleanup_old_logs(self):
        """清理超过保留天数的历史文件（SIGN_TASK_HISTORY_MAX_AGE_DAYS）。"""
        try:
            days = (
                self._history_max_age_days()
                if callable(getattr(self, "_history_max_age_days", None))
                else int(getattr(self, "_history_max_age_days", 30))
            )
        except Exception:
            days = 30
        return self.history_store.cleanup_expired(max_age_days=days)

    def _safe_history_key(self, name: str) -> str:
        return SignTaskHistoryStore.safe_history_key(name)

    def _history_file_path(self, task_name: str, account_name: str = "") -> Path:
        return self.history_store.get_history_file_path(account_name, task_name)

    @staticmethod
    def _move_storage_path(source: Path, target: Path) -> None:
        # 实现上提至 backend.utils.storage，与账号目录改名共用同一份语义
        move_storage_path(source, target)

    def _known_account_names(self) -> List[str]:
        names = set()
        try:
            names.update(name for name in list_account_names() if name)
        except Exception as exc:
            _service_logger.debug("从数据库读取账号名失败: %s", exc)

        try:
            session_dir = settings.resolve_session_dir()
            # 只扫当前会话模式对应的后缀：string→file 模式切换后残留的
            # .session_string 会让该账号名出现在推断候选集，但 list_accounts
            # 在 file 模式下看不到它，产生「幽灵账号」被任务推断绑定
            if is_string_session_mode():
                patterns: tuple[str, ...] = ("*.session_string",)
            else:
                patterns = ("*.session",)
            for pattern in patterns:
                for path in session_dir.glob(pattern):
                    if path.stem:
                        names.add(path.stem)
        except Exception as exc:
            _service_logger.debug("扫描会话目录获取账号名失败: %s", exc)

        return sorted(names)

    def _infer_account_name(
        self, config: Dict[str, Any], task_dir: Optional[Path] = None
    ) -> str:
        account_name = config.get("account_name")
        if isinstance(account_name, str) and account_name.strip():
            return account_name.strip()

        if task_dir is not None and task_dir.parent != self.signs_dir:
            return task_dir.parent.name

        known_accounts = self._known_account_names()
        if "my_account" in known_accounts:
            return "my_account"
        if len(known_accounts) == 1:
            return known_accounts[0]
        return ""

    def _resolve_task_dir(
        self, task_name: str, account_name: Optional[str] = None
    ) -> Optional[Path]:
        task_name = validate_storage_name(task_name, field_name="task_name")
        if account_name:
            account_name = validate_storage_name(
                account_name, field_name="account_name"
            )
            account_task_dir = self.signs_dir / account_name / task_name
            if (account_task_dir / "config.json").exists():
                return account_task_dir

            legacy_task_dir = self.signs_dir / task_name
            config_file = legacy_task_dir / "config.json"
            if not config_file.exists():
                return None
            config = read_json_safe(config_file, default=None)
            if not isinstance(config, dict):
                return None
            if self._infer_account_name(config, legacy_task_dir) == account_name:
                return legacy_task_dir
            return None

        legacy_task_dir = self.signs_dir / task_name
        if (legacy_task_dir / "config.json").exists():
            return legacy_task_dir

        try:
            for acc_dir in self.signs_dir.iterdir():
                nested_task_dir = acc_dir / task_name
                if acc_dir.is_dir() and (nested_task_dir / "config.json").exists():
                    return nested_task_dir
        except Exception:
            return None
        return None

    @staticmethod
    def _normalize_account_names(
        account_names: Optional[Iterable[str]] = None,
        account_name: Optional[str] = None,
    ) -> List[str]:
        ordered: List[str] = []

        def _append(value: Optional[str]) -> None:
            if not isinstance(value, str):
                return
            # Preserve wildcard marker
            if value.strip() == "*":
                if "*" not in ordered:
                    ordered.append("*")
                return
            cleaned = validate_storage_name(value, field_name="account_name")
            if cleaned and cleaned not in ordered:
                ordered.append(cleaned)

        if account_names:
            for item in account_names:
                _append(item)
        _append(account_name)
        return ordered

    def _expand_account_names(self, account_names: List[str]) -> List[str]:
        """Expand wildcard '*' to all currently registered accounts."""
        if "*" in account_names:
            all_accounts = list_account_names()
            return all_accounts if all_accounts else account_names
        return account_names

    def _expand_wildcard_tasks(self) -> None:
        """
        For tasks with account_names: ["*"], create task directories
        for any accounts that don't have them yet.

        已被显式删除的 (account, task) 组合不再重建，否则删除会被通配扩展撤销。
        """
        from backend.services.task_config_io import (
            deletion_intent_path,
            locked_task_paths,
            task_group_write_lock,
        )

        if not self.signs_dir.exists():
            return
        # 若存在未收敛的删除意图，通配展开前先重放收敛，防止已删账号被兄弟 "*" 复活
        if self._has_pending_deletion_intents():
            try:
                self.replay_pending_task_deletions()
            except Exception as exc:
                _service_logger.warning("通配展开前重放待删除任务意图失败: %s", exc)
        all_accounts = list_account_names()
        if not all_accounts:
            return

        # Scan all existing task configs looking for wildcard
        wildcard_sources: list[tuple[str, Path]] = []
        for account_dir in self.signs_dir.iterdir():
            if not account_dir.is_dir() or account_dir.name.startswith("."):
                continue
            for task_dir in account_dir.iterdir():
                if not task_dir.is_dir():
                    continue
                config_file = task_dir / "config.json"
                if not config_file.exists():
                    continue
                config = read_json_safe(config_file, default=None)
                if not isinstance(config, dict):
                    _service_logger.debug("读取通配任务配置失败，跳过: %s", config_file)
                    continue
                stored_names = config.get("account_names", [])
                if isinstance(stored_names, list) and "*" in stored_names:
                    wildcard_sources.append((task_dir.name, config_file))

        for task_name, source_path in wildcard_sources:
            with task_group_write_lock(self.signs_dir, task_name):
                if deletion_intent_path(self.signs_dir, task_name).exists():
                    continue
                for acc in all_accounts:
                    config_path = self.signs_dir / acc / task_name / "config.json"
                    if config_path.exists():
                        continue
                    with locked_task_paths((source_path, config_path)):
                        if config_path.exists() or self.is_wildcard_removed(
                            acc, task_name
                        ):
                            continue
                        # The discovery scan only located the source. An edit may
                        # have disabled it, removed the wildcard or deleted it.
                        source = read_json_safe(source_path)
                        names = (
                            source.get("account_names")
                            if isinstance(source, dict)
                            else None
                        )
                        if not isinstance(names, list) or "*" not in names:
                            break
                        expanded_config = {**source, "account_name": acc}
                        try:
                            write_json_atomic(config_path, expanded_config)
                        except Exception as exc:
                            _service_logger.warning(
                                "为账号 %s 写入通配任务配置失败: %s (%s)",
                                acc,
                                config_path.parent,
                                exc,
                            )
                        else:
                            from backend.infrastructure.persistence import (
                                get_persistence_bridge,
                            )

                            get_persistence_bridge().sync_task_config(
                                acc, task_name, expanded_config, source_path=config_path
                            )

        self._refresh_tasks_cache_after_write()

    @property
    def _wildcard_removed(self) -> Dict[tuple[str, str], bool]:
        """向后兼容属性：经 UnitOfWork + WildcardTombstoneRepository 返回墓碑映射。"""
        from backend.infrastructure.persistence import UnitOfWork

        try:
            for attempt in range(2):
                try:
                    with UnitOfWork(get_session_local()) as uow:
                        keys = uow.tombstones.list_all_keys()
                        self._wildcard_removed_cache = dict.fromkeys(keys, True)
                        return self._wildcard_removed_cache
                except OperationalError:
                    if attempt == 0:
                        with get_session_local()() as db:
                            _ensure_wildcard_tombstone_table(db)
                        continue
                    raise
        except Exception as exc:
            _service_logger.warning("读取通配任务墓碑失败，回退到进程内镜像: %s", exc)
        return dict(self._wildcard_removed_cache)

    def is_wildcard_removed(self, account_name: str, task_name: str) -> bool:
        """检查某账号的通配任务副本是否已被墓碑标记删除。"""
        if not account_name or not task_name:
            return False
        from backend.infrastructure.persistence import UnitOfWork

        try:
            for attempt in range(2):
                try:
                    with UnitOfWork(get_session_local()) as uow:
                        removed = uow.tombstones.is_removed(account_name, task_name)
                        self._wildcard_removed_cache[(account_name, task_name)] = (
                            removed
                        )
                        return removed
                except OperationalError:
                    if attempt == 0:
                        with get_session_local()() as db:
                            _ensure_wildcard_tombstone_table(db)
                        continue
                    raise
        except Exception as exc:
            _service_logger.warning(
                "查询通配任务墓碑失败 (%s, %s)，回退到进程内镜像: %s",
                account_name,
                task_name,
                exc,
            )
            return self._wildcard_removed_cache.get((account_name, task_name), False)

    def record_wildcard_removed(
        self,
        account_name: str,
        task_name: str,
        *,
        parent_task_id: str = "",
        parent_revision: int = 1,
        raise_on_error: bool = False,
    ) -> None:
        """记录某账号的通配任务副本已被显式删除，经 UnitOfWork 持久化墓碑。"""
        if not account_name or not task_name:
            return
        from backend.infrastructure.persistence import UnitOfWork

        try:
            for attempt in range(2):
                try:
                    with UnitOfWork(get_session_local(), immediate_write=True) as uow:
                        uow.tombstones.record_removed(
                            account_name,
                            task_name,
                            parent_task_id=parent_task_id,
                            parent_revision=parent_revision,
                        )
                        uow.commit()
                        break
                except OperationalError:
                    if attempt == 0:
                        with get_session_local()() as db:
                            _ensure_wildcard_tombstone_table(db)
                        continue
                    raise
        except Exception as exc:
            if raise_on_error:
                raise
            _service_logger.error(
                "写入通配任务墓碑失败 (%s, %s): %s",
                account_name,
                task_name,
                type(exc).__name__,
            )
            # 写库失败也要更新进程内镜像，保证本进程内不再对该副本重扩展
            self._wildcard_removed_cache[(account_name, task_name)] = True
        else:
            self._wildcard_removed_cache[(account_name, task_name)] = True

    def clear_wildcard_removed(self, account_name: str, task_name: str) -> None:
        """通配任务被重新创建/更新时经 UnitOfWork 清除删除记录（墓碑）。"""
        if not task_name:
            return
        # 无论写库是否成功，先同步进程内镜像
        if account_name and account_name != "*":
            self._wildcard_removed_cache.pop((account_name, task_name), None)
        else:
            self._wildcard_removed_cache = {
                k: v
                for k, v in self._wildcard_removed_cache.items()
                if k[1] != task_name
            }
        from backend.infrastructure.persistence import UnitOfWork

        try:
            for attempt in range(2):
                try:
                    with UnitOfWork(get_session_local(), immediate_write=True) as uow:
                        uow.tombstones.clear_removed(account_name, task_name)
                        uow.commit()
                        break
                except OperationalError:
                    if attempt == 0:
                        with get_session_local()() as db:
                            _ensure_wildcard_tombstone_table(db)
                        continue
                    raise
        except Exception as exc:
            _service_logger.error(
                "清除通配任务墓碑失败 (%s, %s): %s",
                account_name,
                task_name,
                exc,
                exc_info=True,
            )

    def _resolve_account_names_from_config(
        self,
        config: Dict[str, Any],
        task_dir: Optional[Path] = None,
        resolved_account_name: Optional[str] = None,
    ) -> List[str]:
        names = self._normalize_account_names(config.get("account_names"))
        if names:
            return names
        fallback = resolved_account_name or self._infer_account_name(config, task_dir)
        return self._normalize_account_names(account_name=fallback)

    def _aggregate_tasks(self, tasks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        from backend.services.sign_task_group import aggregate_tasks

        return aggregate_tasks(
            tasks,
            normalize_account_names=lambda names, primary=None: (
                self._normalize_account_names(names, primary)
            ),
        )

    def _find_related_task_infos(
        self,
        task_name: str,
        account_name: Optional[str] = None,
        *,
        include_wildcard_remnants: bool = True,
        force_refresh: bool = False,
    ) -> List[Dict[str, Any]]:
        from backend.services.sign_task_group import filter_related_task_infos

        # 启停需要从磁盘重新发现成员，查询与批量循环继续复用列表缓存。
        raw_tasks = self.list_tasks(force_refresh=force_refresh, aggregate=False)
        return filter_related_task_infos(
            raw_tasks,
            task_name,
            account_name,
            normalize_account_names=lambda names, primary=None: (
                self._normalize_account_names(names, primary)
            ),
            include_wildcard_remnants=include_wildcard_remnants,
        )

    def _iter_task_dirs(
        self, task_name: str, account_names: Iterable[str]
    ) -> List[tuple[str, Path]]:
        dirs: List[tuple[str, Path]] = []
        for name in self._normalize_account_names(account_names):
            task_dir = self._resolve_task_dir(task_name, name)
            if task_dir is not None:
                dirs.append((name, task_dir))
        return dirs

    @staticmethod
    def _repair_mojibake(text: str) -> str:
        return repair_mojibake(text)

    # =========================================================================
    # 历史记录管理（委托至 SignTaskHistoryStore，由 Service 层协调元数据更新与缓存）
    # =========================================================================

    def persist_run_info(
        self,
        task_name: str,
        success: bool,
        message: str = "",
        account_name: str = "",
        flow_logs: Optional[List[str]] = None,
        workflow_path: Optional[List[str]] = None,
        run_id: Optional[str] = None,
        **result_details: Any,
    ) -> Dict[str, Any]:
        """仅执行磁盘与数据库持久化（线程安全，可整体卸载到线程池），返回历史条目。"""
        entry_payload = {
            "success": success,
            "message": message,
            "flow_logs": flow_logs,
            "workflow_path": workflow_path,
            **result_details,
        }
        if run_id is not None and str(run_id).strip():
            entry_payload["run_id"] = str(run_id).strip()
        run_entry = self.history_store.record_run(
            account=account_name,
            task=task_name,
            entry=entry_payload,
            publish_event=True,
        )
        self._persist_task_last_run_metadata(task_name, account_name, run_entry)
        return run_entry

    def apply_run_info_cache(
        self,
        task_name: str,
        account_name: str = "",
        last_run: Optional[Dict[str, Any]] = None,
    ) -> None:
        """在事件循环线程加锁更新内存任务列表缓存与 TTL。"""
        with self._cache_refresh_lock:
            cached_tasks = self._tasks_cache
            if cached_tasks is not None:
                for task in cached_tasks:
                    if not isinstance(task, dict):
                        continue
                    if (
                        task.get("name") != task_name
                        or task.get("account_name") != account_name
                    ):
                        continue
                    if last_run:
                        task["last_run"] = last_run
                    else:
                        task.pop("last_run", None)
                    break
            try:
                if self._tasks_cache is None:
                    self._tasks_list_ttl.clear()
                else:
                    self._tasks_list_ttl.set("all", self._tasks_cache)
            except Exception as exc:
                _service_logger.debug("同步任务列表 TTL 失败: %s", exc)

    def _save_run_info(
        self,
        task_name: str,
        success: bool,
        message: str = "",
        account_name: str = "",
        flow_logs: Optional[List[str]] = None,
        workflow_path: Optional[List[str]] = None,
        run_id: Optional[str] = None,
        **result_details: Any,
    ) -> Dict[str, Any]:
        """保存任务执行历史并同步任务配置与内存缓存。"""
        run_entry = self.persist_run_info(
            task_name,
            success,
            message,
            account_name,
            flow_logs=flow_logs,
            workflow_path=workflow_path,
            run_id=run_id,
            **result_details,
        )
        self.apply_run_info_cache(task_name, account_name, run_entry)
        return run_entry

    def _persist_task_last_run_metadata(
        self,
        task_name: str,
        account_name: str = "",
        last_run: Optional[Dict[str, Any]] = None,
    ) -> None:
        try:
            task_dir = self._resolve_task_dir(task_name, account_name or None)
        except Exception:
            task_dir = None

        if task_dir is not None:
            config_file = task_dir / "config.json"
            if config_file.exists():
                written_config: Optional[Dict[str, Any]] = None
                try:
                    with path_write_lock(config_file):
                        config = read_json_safe(config_file, default=None)
                        if isinstance(config, dict):
                            if last_run:
                                config["last_run"] = last_run
                            else:
                                config.pop("last_run", None)
                            write_json_atomic(config_file, config)
                            written_config = config
                except Exception as exc:
                    from backend.services.sign_task_history_diagnostics import (
                        record_last_run_write_failure,
                    )

                    record_last_run_write_failure()
                    _service_logger.warning(
                        "回写任务元数据 last_run 失败: %s (%s)", config_file, exc
                    )
                if written_config is not None:
                    effective_account = (
                        account_name
                        or str(written_config.get("account_name") or "")
                        or (
                            task_dir.parent.name
                            if task_dir.parent != self.signs_dir
                            else ""
                        )
                    )
                    if effective_account:
                        from backend.infrastructure.persistence import (
                            get_persistence_bridge,
                        )

                        get_persistence_bridge().sync_task_config(
                            effective_account,
                            task_name,
                            written_config,
                            source_path=config_file,
                        )

    def _set_task_last_run_metadata(
        self,
        task_name: str,
        account_name: str = "",
        last_run: Optional[Dict[str, Any]] = None,
    ) -> None:
        self._persist_task_last_run_metadata(task_name, account_name, last_run)
        with self._cache_refresh_lock:
            cached_tasks = self._tasks_cache
            if cached_tasks is not None:
                for task in cached_tasks:
                    if not isinstance(task, dict):
                        continue
                    if (
                        task.get("name") != task_name
                        or task.get("account_name") != account_name
                    ):
                        continue
                    if last_run:
                        task["last_run"] = last_run
                    else:
                        task.pop("last_run", None)
                    break

    def _clear_task_last_run_metadata(
        self, task_name: str, account_name: str = ""
    ) -> None:
        try:
            task_dir = self._resolve_task_dir(task_name, account_name or None)
        except Exception:
            task_dir = None

        if task_dir is None:
            return

        config_file = task_dir / "config.json"
        if not config_file.exists():
            return

        updated_config: Optional[Dict[str, Any]] = None
        try:
            from backend.services.sign_task_history_io import clear_last_run_metadata

            with path_write_lock(config_file):
                if clear_last_run_metadata(config_file):
                    updated_config = read_json_safe(config_file, default=None)
        except Exception as exc:
            _service_logger.debug("清理 last_run 元数据失败: %s (%s)", config_file, exc)
            return

        if isinstance(updated_config, dict):
            effective_account = (
                account_name
                or str(updated_config.get("account_name") or "")
                or (task_dir.parent.name if task_dir.parent != self.signs_dir else "")
            )
            if effective_account:
                from backend.infrastructure.persistence import (
                    get_persistence_bridge,
                )

                get_persistence_bridge().sync_task_config(
                    effective_account,
                    task_name,
                    updated_config,
                    source_path=config_file,
                )

    def _get_last_run_info(
        self, task_dir: Path, account_name: str = ""
    ) -> Optional[Dict[str, Any]]:
        history_file = self.history_store.resolve_history_file(
            account_name, task_dir.name
        )
        if history_file is None:
            return None
        try:
            data = read_json_safe(history_file, default=None)
            if isinstance(data, list) and len(data) > 0:
                return data[0]
            elif isinstance(data, dict):
                return data
            return None
        except Exception:
            return None

    def get_history(
        self,
        account: Optional[str] = None,
        task: Optional[str] = None,
        limit: int = 50,
        date_filter: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        return SignTaskService._history_query(self).get_history(
            account=account, task=task, limit=limit, date_filter=date_filter
        )

    def get_history_page(
        self,
        account: Optional[str] = None,
        task: Optional[str] = None,
        limit: int = 50,
        date_filter: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        return SignTaskService._history_query(self).get_history_page(
            account=account, task=task, limit=limit, date_filter=date_filter
        )

    def get_task_history(
        self,
        task_name: str,
        account_name: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        return SignTaskService._history_query(self).get_task_history(
            task_name=task_name, account_name=account_name, limit=limit
        )

    def get_recent_history_logs(self, limit: int = 50) -> List[Dict[str, Any]]:
        return SignTaskService._history_query(self).get_recent_history_logs(limit=limit)

    def get_filtered_history_logs(
        self,
        account_name: Optional[str] = None,
        date: Optional[str] = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        return SignTaskService._history_query(self).get_filtered_history_logs(
            account_name=account_name, date=date, limit=limit
        )

    def get_account_history_logs(
        self, account_name: str, limit: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        return SignTaskService._history_query(self).get_account_history_logs(
            account_name=account_name, limit=limit
        )

    def get_history_entry(
        self, account: str, task: str, created_at: str
    ) -> Optional[Dict[str, Any]]:
        return SignTaskService._history_query(self).get_history_entry(
            account=account, task=task, created_at=created_at
        )

    def get_history_detail(
        self, account: str, task: str, created_at: str
    ) -> Optional[Dict[str, Any]]:
        return SignTaskService._history_query(self).get_history_detail(
            account=account, task=task, created_at=created_at
        )

    def get_history_log_detail(
        self, account_name: str, task_name: str, created_at: str
    ) -> Optional[Dict[str, Any]]:
        return SignTaskService._history_query(self).get_history_log_detail(
            account_name=account_name, task_name=task_name, created_at=created_at
        )

    def delete_history_entry(self, account: str, task: str, created_at: str) -> bool:
        deleted = self.history_store.delete_history_entry(
            account=account, task=task, created_at=created_at
        )
        if deleted:
            latest = self.history_store.query_history(
                account=account, task=task, limit=1
            )
            latest_entry = latest[0] if latest else None
            self._set_task_last_run_metadata(task, account, latest_entry)
        return deleted

    def delete_history_item(self, account: str, task: str, created_at: str) -> bool:
        return self.delete_history_entry(
            account=account, task=task, created_at=created_at
        )

    def delete_history_log(
        self, account_name: str, task_name: str, created_at: str
    ) -> bool:
        return self.delete_history_entry(
            account=account_name, task=task_name, created_at=created_at
        )

    def clear_history(
        self, account: Optional[str] = None, task: Optional[str] = None
    ) -> Dict[str, int]:
        res = self.history_store.clear_history(account=account, task=task)
        if account and task:
            self._clear_task_last_run_metadata(task, account)
            if self._tasks_cache is not None:
                for t in self._tasks_cache:
                    if (
                        isinstance(t, dict)
                        and t.get("name") == task
                        and t.get("account_name") == account
                    ):
                        t.pop("last_run", None)
                        break
        elif account and not task:
            for t in self.list_tasks(account_name=account):
                t_name = str(t.get("name") or "")
                if t_name:
                    self._clear_task_last_run_metadata(t_name, account)
            if self._tasks_cache is not None:
                for t in self._tasks_cache:
                    if isinstance(t, dict) and t.get("account_name") == account:
                        t.pop("last_run", None)
        elif task and not account:
            for t in self.list_tasks(aggregate=False):
                if t.get("name") == task:
                    acc = str(t.get("account_name") or "")
                    self._clear_task_last_run_metadata(task, acc)
            if self._tasks_cache is not None:
                for t in self._tasks_cache:
                    if isinstance(t, dict) and t.get("name") == task:
                        t.pop("last_run", None)
        else:
            for t in self.list_tasks(force_refresh=True, aggregate=False):
                t_name = str(t.get("name") or "")
                acc = str(t.get("account_name") or "")
                if t_name:
                    self._clear_task_last_run_metadata(t_name, acc)
            if self._tasks_cache is not None:
                for t in self._tasks_cache:
                    if isinstance(t, dict):
                        t.pop("last_run", None)
        return res

    def clear_all_history_logs(self) -> Dict[str, int]:
        return self.clear_history()

    def clear_account_history(self, account_name: str) -> Dict[str, int]:
        return self.clear_history(account=account_name)

    def clear_account_history_logs(self, account_name: str) -> Dict[str, int]:
        return self.clear_history(account=account_name)

    def clear_task_history(
        self, task_name: str, account_name: Optional[str] = None
    ) -> Dict[str, int]:
        return self.clear_history(account=account_name, task=task_name)

    def get_history_trends(self, days: int = 7) -> Dict[str, Any]:
        return SignTaskService._history_query(self).get_history_trends(days=days)

    def _normalize_flow_logs(
        self, flow_logs: Optional[List[str]]
    ) -> tuple[List[str], bool, int]:
        return SignTaskService._history_query(self).normalize_flow_logs(flow_logs)

    def _load_history_entries(
        self, task_name: str, account_name: str = ""
    ) -> List[Dict[str, Any]]:
        return SignTaskService._history_query(self).load_history_entries(
            task_name, account_name=account_name
        )

    def _resolve_existing_history_file(
        self, task_name: str, account_name: str = ""
    ) -> Optional[Path]:
        return SignTaskService._history_query(self).resolve_existing_history_file(
            task_name, account_name=account_name
        )

    def _legacy_history_candidates(
        self, task_name: str, account_name: str
    ) -> List[Path]:
        return SignTaskService._history_query(self).legacy_history_candidates(
            task_name, account_name
        )

    @staticmethod
    def _load_history_payload_from_file(history_file: Path) -> List[Any]:
        return SignTaskHistoryQueryService.load_history_payload_from_file(history_file)

    @staticmethod
    def _count_history_entries(data: Any) -> int:
        return SignTaskHistoryQueryService.count_history_entries(data)

    def _append_scheduler_log(self, filename: str, message: str) -> None:
        try:
            logs_dir = settings.resolve_logs_dir()
            logs_dir.mkdir(parents=True, exist_ok=True)
            log_path = logs_dir / filename
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(f"{message}\n")
        except OSError as e:
            _service_logger.warning("Failed to write scheduler log %s: %s", filename, e)

    def _get_effective_proxy(self, account_name: str) -> Optional[str]:
        try:
            from backend.services.config import get_config_service

            global_proxy = get_config_service().get_global_proxy()
        except Exception as exc:
            # 读取全局配置失败时降级为无全局代理，但需留下日志便于排查
            _service_logger.warning(
                "读取全局代理配置失败，降级为无全局代理 (account=%s): %s",
                account_name,
                exc,
            )
            global_proxy = None
        return resolve_effective_proxy(account_name, global_proxy=global_proxy)

    def get_task_calendar_entries(
        self, task_name: str, account_name: str
    ) -> list[dict[str, Any]]:
        return SignTaskService._history_query(self).get_task_calendar_entries(
            task_name, account_name
        )

    def get_task_history_logs(
        self, task_name: str, account_name: Optional[str] = None, limit: int = 20
    ) -> List[Dict[str, Any]]:
        return SignTaskService._history_query(self).get_task_history_logs(
            task_name=task_name, account_name=account_name, limit=limit
        )

    def _describe_config_failure(self, task_dir: Path) -> str:
        import json

        config_file = task_dir / "config.json"
        try:
            raw = json.loads(config_file.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return "config.json root must be a JSON object"
        except Exception as exc:
            return f"{type(exc).__name__}: {exc}"
        return "invalid task configuration"

    def get_sync_failures(self) -> list[dict[str, str]]:
        """返回最近一次任务扫描与调度同步采集到的结构化损坏任务列表。"""
        with self._cache_refresh_lock:
            scan_failures = list(getattr(self, "_sync_failures", []) or [])
            sched_failures = list(getattr(self, "_scheduler_sync_failures", []) or [])
        merged: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for item in (*scan_failures, *sched_failures):
            key = (
                str(item.get("account_name") or ""),
                str(item.get("task_name") or ""),
            )
            if key in seen:
                continue
            seen.add(key)
            merged.append(dict(item))
        return merged

    def set_scheduler_sync_failures(self, failures: list[dict[str, str]]) -> None:
        """更新调度器层单任务注册/触发器解析失败列表。"""
        with self._cache_refresh_lock:
            self._scheduler_sync_failures = [dict(item) for item in (failures or [])]

    def scan_task_configs(self) -> TaskConfigScan | None:
        """读取任务定义及源文件版本，交由调用方在使用前校验并发布。"""
        with self._cache_refresh_lock:
            epoch = self._task_config_epoch
        tasks = []
        failures: list[dict[str, str]] = []
        stamps: dict[Path, FileStamp | None] = {}

        def remember(path: Path) -> bool:
            stamp = _file_stamp(path)
            stamps[path] = stamp
            return stamp is not None

        try:
            remember(task_storage_state_file(self.signs_dir))
        except OSError:
            pass  # 状态文件不可读时按 JSON 扫描。
        use_orm = self.get_task_storage_mode() == "orm"
        orm_rows = None
        if use_orm:
            try:
                orm_rows = get_persistence_bridge().read_task_config_rows()
            except Exception as exc:
                _record_orm_read_fallback(type(exc).__name__)
        try:
            remember(self.signs_dir)
            for account_path in self.signs_dir.iterdir():
                if not account_path.is_dir():
                    continue
                if remember(account_path / "config.json"):
                    task_dirs = ((account_path, ""),)
                else:
                    remember(account_path)
                    task_dirs = tuple(
                        (task_dir, account_path.name)
                        for task_dir in account_path.iterdir()
                        if task_dir.is_dir() and remember(task_dir / "config.json")
                    )
                for task_dir, inferred_account in task_dirs:
                    task_info = self._load_task_config(
                        task_dir, use_orm=orm_rows is not None, orm_rows=orm_rows
                    )
                    if task_info:
                        tasks.append(task_info)
                    else:
                        failures.append(
                            {
                                "task_name": task_dir.name,
                                "account_name": inferred_account,
                                "error": self._describe_config_failure(task_dir),
                                "detected_at": utc_now_iso(),
                            }
                        )
        except OSError as exc:
            _service_logger.debug("扫描任务目录失败: %s", exc)
            return None
        tasks.sort(key=lambda item: (item["account_name"], item["name"]))
        failures.sort(key=lambda item: (item["account_name"], item["task_name"]))
        return TaskConfigScan(tasks, epoch, stamps, failures)

    def accept_task_config_scan(self, scan: TaskConfigScan) -> bool:
        """校验发布时的代数及磁盘版本，防止老扫描回填缓存。"""
        with self._cache_refresh_lock:
            if scan.epoch != self._task_config_epoch:
                return False
            if not scan.matches_disk():
                self._invalidate_tasks_cache_locked()
                return False
            self._tasks_cache = scan.tasks
            self._sync_failures = list(scan.failures)
            ttl_obj = getattr(self, "_tasks_list_ttl", None)
            if ttl_obj is not None:
                ttl_obj.set("all", scan.tasks)
            self._get_task_list_cache().publish(scan.tasks, scan.epoch)
            return True

    def scan_one_task_config(
        self, task_name: str, account_name: str
    ) -> TaskConfigScan | None:
        """读取补跑候选，仅保留配置版本供执行入口复验。"""
        epoch = self._get_task_config_epoch()
        state_file = task_storage_state_file(self.signs_dir)
        stamps = {}
        try:
            stamps[state_file] = _file_stamp(state_file)
        except OSError:
            pass
        task_dir = self._resolve_task_dir(task_name, account_name)
        if task_dir is None:
            return None
        path = task_dir / "config.json"
        stamps[path] = _file_stamp(path)
        nested_path = self.signs_dir / account_name / task_name / "config.json"
        if nested_path != path:
            # 旧目录的配置只在没有新布局的账号副本时生效。
            stamps[nested_path] = None
        task = self._load_task_config(task_dir)
        return TaskConfigScan([task], epoch, stamps) if task else None

    def _scan_and_accept_task_configs(self) -> Optional[List[Dict[str, Any]]]:
        """执行最多 TASK_CONFIG_SCAN_ATTEMPTS 次扫描并在版本匹配时发布快照。"""
        for _ in range(TASK_CONFIG_SCAN_ATTEMPTS):
            scan = self.scan_task_configs()
            if scan is not None and self.accept_task_config_scan(scan):
                return scan.tasks
        return None

    def _prepare_task_list_cache(self, force_refresh: bool) -> TaskListCache:
        with self._cache_refresh_lock:
            self._check_task_storage_state_locked()
            cache = self._get_task_list_cache()
            if not force_refresh:
                ttl_obj = getattr(self, "_tasks_list_ttl", None)
                if ttl_obj is not None and ttl_obj.get("all") is None:
                    if cache.get_fresh() is not None:
                        cache.invalidate()
            return cache

    def _filter_and_attach_tasks(
        self,
        tasks: List[Dict[str, Any]],
        *,
        account_name: Optional[str] = None,
        aggregate: bool = False,
        tag: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        if account_name:
            tasks = [
                task
                for task in tasks
                if str(task.get("account_name") or "") == account_name
            ]

        if aggregate:
            tasks = self._aggregate_tasks(tasks)

        if tag and tag.strip():
            t = tag.strip().lower()
            tasks = [
                task
                for task in tasks
                if any(str(item).lower() == t for item in (task.get("tags") or []))
            ]
        return self._attach_active_runs(tasks)

    def list_tasks(
        self,
        account_name: Optional[str] = None,
        force_refresh: bool = False,
        aggregate: bool = False,
        tag: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Return sign tasks, optionally grouped by shared task set."""
        cache = self._prepare_task_list_cache(force_refresh)
        tasks = cache.get_or_load(
            self._scan_and_accept_task_configs,
            force_refresh=force_refresh,
            current_epoch_fn=self._get_task_config_epoch,
        )
        return self._filter_and_attach_tasks(
            tasks, account_name=account_name, aggregate=aggregate, tag=tag
        )

    async def alist_tasks(
        self,
        account_name: Optional[str] = None,
        force_refresh: bool = False,
        aggregate: bool = False,
        tag: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """异步返回任务列表：热命中直接返回，未命中/过期/强制刷新 off-loop single-flight 扫描。"""
        cache = self._prepare_task_list_cache(force_refresh)
        tasks = await cache.aget_or_load(
            self._scan_and_accept_task_configs,
            force_refresh=force_refresh,
            current_epoch_fn=self._get_task_config_epoch,
        )
        return self._filter_and_attach_tasks(
            tasks, account_name=account_name, aggregate=aggregate, tag=tag
        )

    def _attach_active_runs(self, tasks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """为任务列表挂载轻量 active_run 摘要。"""
        result: List[Dict[str, Any]] = []
        for task in tasks:
            item = dict(task)
            item["active_run"] = self._resolve_active_run_for_task(item)
            result.append(item)
        return result

    def _resolve_active_run_for_task(
        self, task: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        task_name = str(task.get("name") or "")
        if not task_name:
            return None
        candidates: List[str] = []
        for name in task.get("account_names") or []:
            if name and name != "*":
                candidates.append(str(name))
        primary = str(task.get("account_name") or "")
        if primary and primary != "*" and primary not in candidates:
            candidates.insert(0, primary)

        best: Optional[Dict[str, Any]] = None
        best_started = ""
        for acc in candidates:
            status = self._run_statuses.get(self._task_key(acc, task_name))
            summary = summarize_active_run(status)
            if not summary:
                continue
            started = str(summary.get("started_at") or "")
            if best is None or started > best_started:
                best = summary
                best_started = started
        return best

    def list_active_runs(self) -> List[Dict[str, Any]]:
        """返回内存中 state=running 的 run 摘要列表。"""
        runs: List[Dict[str, Any]] = []
        # 读侧快照：本方法可能在线程池（sync 路由）执行，与事件循环内
        # _set_run_status 的插入并发，直接迭代 values() 会抛
        # RuntimeError: dictionary changed size during iteration
        for status in list(self._run_statuses.values()):
            summary = summarize_active_run(status)
            if summary:
                runs.append(summary)
        runs.sort(key=lambda r: str(r.get("started_at") or ""), reverse=True)
        if len(runs) > MAX_ACTIVE_RUNS:
            _service_logger.warning("活跃运行列表被截断: %s", len(runs))
            runs = runs[:MAX_ACTIVE_RUNS]
        return runs

    def _load_orm_task_config(
        self, task_dir: Path, rows: OrmTaskRows | None
    ) -> dict[str, Any] | None:
        key = (task_dir.parent.name, task_dir.name)
        try:
            if rows is None:
                rows = get_persistence_bridge().read_task_config_rows(key)
            raw, observed_at = rows[key]
            legacy_file = self.signs_dir / task_dir.name / "config.json"
            if legacy_file.is_file():
                legacy_config = read_json_safe(legacy_file)
                if (
                    isinstance(legacy_config, dict)
                    and self._infer_account_name(legacy_config, legacy_file.parent)
                    == key[0]
                ):
                    _record_orm_read_fallback("新旧目录存在同账号同名任务")
                    return None
            stamp = _file_stamp(task_dir / "config.json")
            if stamp is None:
                return None
            if observed_at.tzinfo is None:  # SQLite 省略 UTC 时区。
                observed_at = observed_at.replace(tzinfo=timezone.utc)
            if max(stamp[3:]) > int(observed_at.timestamp() * 1_000_000_000):
                _record_orm_read_fallback("JSON 文件比镜像新")
                return None
            config = json.loads(raw)
            if not isinstance(config, dict) or SignConfigV3.load(config) is None:
                _record_orm_read_fallback("镜像配置无效")
                return None
            return config
        except Exception as exc:
            _record_orm_read_fallback(type(exc).__name__)
            return None

    def _load_task_config(
        self,
        task_dir: Path,
        *,
        return_raw: bool = False,
        use_orm: bool | None = None,
        orm_rows: OrmTaskRows | None = None,
    ) -> dict[str, Any] | None | tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """读取任务配置，归一化视图可与原始配置一同返回。"""
        config_file = task_dir / "config.json"
        if not config_file.exists():
            return (None, None) if return_raw else None

        if use_orm is None:
            use_orm = self.get_task_storage_mode() == "orm"
        # 旧版无账号目录沿用 JSON 所有权推断，避免与同名账号副本串用镜像。
        if use_orm and task_dir.parent != self.signs_dir:
            config = self._load_orm_task_config(task_dir, orm_rows)
            if config is not None:
                try:
                    normalized = self._normalize_task_config(task_dir, config)
                    return (normalized, config) if return_raw else normalized
                except Exception as exc:
                    _record_orm_read_fallback(type(exc).__name__)

        config = read_json_safe(config_file, default=None)
        if isinstance(config, dict):
            try:
                normalized = self._normalize_task_config(task_dir, config)
                return (normalized, config) if return_raw else normalized
            except Exception as exc:
                _service_logger.warning(
                    "读取任务配置失败，按不存在处理: %s (%s)", config_file, exc
                )
        return (None, None) if return_raw else None

    def _normalize_task_config(
        self, task_dir: Path, config: dict[str, Any]
    ) -> dict[str, Any]:
        account_name = self._infer_account_name(config, task_dir)
        account_names = self._resolve_account_names_from_config(
            config, task_dir=task_dir, resolved_account_name=account_name
        )
        last_run = config.get("last_run") or self._get_last_run_info(
            task_dir, account_name=account_name
        )
        return {
            "name": task_dir.name,
            "account_name": account_name,
            "account_names": self._normalize_account_names(account_names, account_name),
            "last_run": last_run,
            "last_run_account_name": str(
                (last_run or {}).get("account_name") or account_name
            ),
            **normalize_stored_task_fields(config),
        }

    def get_task(
        self,
        task_name: str,
        account_name: Optional[str] = None,
        aggregate: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Get one task, optionally as an aggregated shared-task view."""
        if aggregate and not account_name:
            related = self._find_related_task_infos(task_name)
            if not related:
                return None
            grouped = self._aggregate_tasks(related)
            task = grouped[0] if grouped else None
        else:
            task_dir = self._resolve_task_dir(task_name, account_name)
            if task_dir is None:
                return None
            task = self._load_task_config(task_dir)
        if not task:
            return None
        out = dict(task)
        out["active_run"] = self._resolve_active_run_for_task(out)
        return out

    # CRUD: create/clone/update/rename/delete 见 SignTaskCrudMixin

    async def get_account_chats(
        self, account_name: str, force_refresh: bool = False
    ) -> List[Dict[str, Any]]:
        """获取账号的 Chat 列表（带缓存）。"""
        from backend.services.sign_task_chats import get_account_chats_cached

        return await get_account_chats_cached(
            account_name,
            signs_dir=self.signs_dir,
            force_refresh=force_refresh,
            refresh_fn=self.refresh_account_chats,
            validate_name=validate_storage_name,
        )

    def search_account_chats(
        self,
        account_name: str,
        query: str,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """通过缓存搜索账号的 Chat 列表（不触发全量 get_dialogs）。"""
        from backend.services.sign_task_chats import search_account_chats_cached

        return search_account_chats_cached(
            account_name,
            query,
            signs_dir=self.signs_dir,
            limit=limit,
            offset=offset,
            validate_name=validate_storage_name,
        )

    @staticmethod
    def _is_invalid_session_error(err: Exception) -> bool:
        from backend.services.sign_task_chats import is_invalid_session_error

        return is_invalid_session_error(err)

    async def refresh_account_chats(self, account_name: str) -> List[Dict[str, Any]]:
        """连接 Telegram 并刷新 Chat 列表。"""
        from backend.services.sign_task_chats import (
            refresh_account_chats as refresh_account_chats_impl,
        )

        return await refresh_account_chats_impl(
            account_name,
            signs_dir=self.signs_dir,
            get_effective_proxy=self._get_effective_proxy,
            account_locks=self._account_locks,
            validate_name=validate_storage_name,
        )

    def _task_key(self, account_name: str, task_name: str) -> tuple[str, str]:
        return make_task_key(account_name, task_name)

    def _find_task_keys(self, task_name: str) -> List[tuple[str, str]]:
        # 快照后过滤：线程池读取与事件循环写入并发时避免迭代期间字典尺寸变化
        return [key for key in list(self._active_logs.keys()) if key[1] == task_name]

    def find_active_log_account(self, task_name: str) -> str | None:
        """Return the account for a log subscription without an explicit account."""
        keys = self._find_task_keys(task_name)
        return keys[0][0] if keys else None

    # 运行中实时日志行数上限：与 TaskLogHandler 共用，防止长时间任务
    # 把 _active_logs 撑到无界（内存与 get_active_logs 全量拷贝都受控）
    MAX_ACTIVE_LOG_LINES = 2000

    def init_active_logs(self, task_key: tuple[str, str]) -> List[str]:
        """初始化指定任务的运行期实时日志缓冲区并返回该列表引用。"""
        buf: List[str] = []
        self._active_logs[task_key] = buf
        return buf

    def get_active_log_buffer(self, task_key: tuple[str, str]) -> List[str]:
        """返回指定任务的实时日志缓冲列表引用（供 TaskLogHandler 绑定）。"""
        return self._active_logs.setdefault(task_key, [])

    def get_active_log_lines(self, task_key: tuple[str, str]) -> List[str]:
        """返回指定任务当前实时日志行的浅拷贝快照。"""
        return list(self._active_logs.get(task_key, []))

    def _clear_broadcaster_runs(self, run_keys: List[tuple[str, str, str]]) -> None:
        """清理指定 run_keys 对应的 TaskLogBroadcaster 历史缓冲（PERF-4）。"""
        if not run_keys:
            return
        try:
            from backend.services.task_log_broadcaster import (
                StreamKey,
                get_task_log_broadcaster,
            )

            broadcaster = get_task_log_broadcaster()
            for acc, task, rid in run_keys:
                broadcaster.clear_stream(
                    StreamKey(account_name=acc, task_name=task, run_id=rid)
                )
        except Exception as exc:
            _service_logger.debug("清理日志广播器历史失败: %s", exc)

    def _clear_active_logs_by_run_for(self, task_key: tuple[str, str]) -> None:
        cleared_runs: List[tuple[str, str, str]] = []
        if hasattr(self, "_active_logs_by_run"):
            for run_key in [
                rk
                for rk in list(self._active_logs_by_run.keys())
                if (rk[0], rk[1]) == task_key
            ]:
                self._active_logs_by_run.pop(run_key, None)
                cleared_runs.append(run_key)
        status = (
            self._run_statuses.get(task_key) if hasattr(self, "_run_statuses") else None
        )
        if isinstance(status, dict) and status.get("run_id"):
            rk = (task_key[0], task_key[1], str(status.get("run_id") or ""))
            if rk not in cleared_runs:
                cleared_runs.append(rk)
        self._clear_broadcaster_runs(cleared_runs)

    def clear_active_logs(self, task_key: Optional[tuple[str, str]] = None) -> None:
        """清理运行期实时日志（指定 task_key 或全部）。"""
        if task_key is None:
            self._active_logs.clear()
            if hasattr(self, "_active_logs_by_run"):
                all_runs = list(self._active_logs_by_run.keys())
                self._active_logs_by_run.clear()
                self._clear_broadcaster_runs(all_runs)
            return
        self._active_logs.pop(task_key, None)
        self._clear_active_logs_by_run_for(task_key)

    def schedule_active_log_cleanup(
        self,
        task_key: tuple[str, str],
        *,
        delay_seconds: float = ACTIVE_LOG_CLEANUP_DELAY_SECONDS,
        description: Optional[str] = None,
    ) -> None:
        """调度运行期实时日志的延迟清理（无新日志后自动回收，并同步清理广播器历史）。"""
        desc = description or f"active log cleanup {task_key[0]}/{task_key[1]}"
        schedule_deferred_cleanup(
            task_key=task_key,
            delay_seconds=delay_seconds,
            registry=self._cleanup_tasks,
            active=self._active_tasks,
            target=self._active_logs,
            logger=_service_logger,
            description=desc,
            on_cleanup=lambda: self._clear_active_logs_by_run_for(task_key),
        )

    def append_active_log(
        self,
        task_key: tuple[str, str],
        line: str,
        run_id: Optional[str] = None,
    ) -> None:
        """向运行中日志追加一行，超上限时从头部批量裁剪（与历史截断策略一致）。
        同时作为唯一事件发布入口，向 TaskLogBroadcaster 发布实时日志事件。
        """
        eff_run_id = (
            run_id
            or (
                self._run_statuses.get(task_key, {}).get("run_id")
                if hasattr(self, "_run_statuses")
                else None
            )
            or ""
        )
        if not hasattr(self, "_active_logs_by_run"):
            self._active_logs_by_run = {}
        run_key = (task_key[0], task_key[1], eff_run_id)
        run_logs = self._active_logs_by_run.setdefault(run_key, [])
        run_logs.append(line)
        overflow = len(run_logs) - self.MAX_ACTIVE_LOG_LINES
        if overflow > 0:
            del run_logs[:overflow]

        self._active_logs[task_key] = run_logs

        try:
            account_name = (
                task_key[0]
                if isinstance(task_key, (tuple, list)) and len(task_key) > 0
                else ""
            )
            task_name = (
                task_key[1]
                if isinstance(task_key, (tuple, list)) and len(task_key) > 1
                else str(task_key)
            )
            eff_run_id = (
                run_id
                or (
                    self._run_statuses.get(task_key, {}).get("run_id")
                    if hasattr(self, "_run_statuses")
                    else None
                )
                or ""
            )
            from backend.services.task_log_broadcaster import (
                StreamKey,
                get_task_log_broadcaster,
            )

            key = StreamKey(
                account_name=account_name,
                task_name=task_name,
                run_id=eff_run_id,
            )
            get_task_log_broadcaster().publish_nowait(
                key,
                {
                    "type": "logs",
                    "data": [line],
                    "text": line,
                    "account_name": account_name,
                    "task_name": task_name,
                    "run_id": eff_run_id,
                },
            )
        except Exception as exc:
            _service_logger.debug("广播实时日志失败: %s", exc)

    def _append_active_log(
        self,
        task_key: tuple[str, str],
        line: str,
        run_id: Optional[str] = None,
    ) -> None:
        """兼容旧内部调用：委托至公开 append_active_log。"""
        self.append_active_log(task_key, line, run_id=run_id)

    def get_active_logs(
        self, task_name: str, account_name: Optional[str] = None
    ) -> List[str]:
        """获取正在运行任务的日志"""
        monitor_logs: List[str] = []
        try:
            from backend.services.keyword_monitor import get_keyword_monitor_service

            monitor_logs = get_keyword_monitor_service().get_task_logs(
                task_name,
                account_name,
            )
        except Exception as exc:
            _service_logger.debug(
                "读取关键词监听日志失败 task=%s account=%s: %s",
                task_name,
                account_name,
                exc,
            )
            monitor_logs = []

        if account_name:
            logs = list(
                self._active_logs.get(self._task_key(account_name, task_name), [])
            )
            return self._merge_active_and_monitor_logs(logs, monitor_logs)
        # 兼容旧接口：返回第一个同名任务的日志
        for key in self._find_task_keys(task_name):
            logs = list(self._active_logs.get(key, []))
            return self._merge_active_and_monitor_logs(logs, monitor_logs)
        return list(monitor_logs)

    def get_active_logs_since(
        self,
        task_name: str,
        account_name: Optional[str],
        prev_total: int,
    ) -> tuple[List[str], int]:
        """增量日志：总数未变时 O(1) 返回空，避免 WS 每 tick 全量拷贝。

        返回 (增量日志, 当前总数)；头部裁剪导致总数回退时全量重推，
        由调用方用返回的总数更新已推送位置。
        """
        monitor_logs: List[str] = []
        try:
            from backend.services.keyword_monitor import get_keyword_monitor_service

            monitor_logs = get_keyword_monitor_service().get_task_logs(
                task_name,
                account_name,
            )
        except Exception:
            monitor_logs = []

        # active 引用取长（不拷贝 2000 行），仅在确有变化时才合并拷贝
        active = None
        if account_name:
            active = self._active_logs.get(self._task_key(account_name, task_name))
        else:
            for key in self._find_task_keys(task_name):
                active = self._active_logs.get(key)
                break
        active_len = len(active) if active else 0
        monitor_len = len(monitor_logs)
        total = active_len + monitor_len + (1 if active_len and monitor_len else 0)
        if total == prev_total:
            return [], total

        merged = self._merge_active_and_monitor_logs(list(active or []), monitor_logs)
        if total < prev_total:
            # 头部裁剪或任务重启导致索引失效：全量重推
            return merged, total
        return merged[prev_total:], total

    @staticmethod
    def _merge_active_and_monitor_logs(
        active_logs: List[str], monitor_logs: List[str]
    ) -> List[str]:
        """合并任务实时日志与关键词后台监听日志。"""
        if not monitor_logs:
            return list(active_logs)
        merged = list(active_logs)
        if merged:
            merged.append("---- 关键词后台监听日志 ----")
        merged.extend(monitor_logs)
        return merged

    def _set_run_status(
        self,
        account_name: str,
        task_name: str,
        *,
        run_id: str,
        state: str,
        success: Optional[bool] = None,
        error: str = "",
        output: str = "",
        started_at: Optional[str] = None,
        finished_at: Optional[str] = None,
        phase: Optional[str] = None,
        phase_detail: str = "",
        wait_seconds: Optional[float] = None,
        failure_category: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
        retry_count_effective: Optional[int] = None,
        persistence_error: Optional[Dict[str, Any]] = None,
        notification_error: Optional[Dict[str, Any]] = None,
        workflow_path: Optional[List[str]] = None,
        preserve_started_at: bool = True,
    ) -> Dict[str, Any]:
        task_key = self._task_key(account_name, task_name)
        prev = self._run_statuses.get(task_key) or {}
        # 同 run 内默认保留 started_at / 已写入的 timeout/retry，避免 phase 刷新丢字段
        if preserve_started_at and not started_at and prev.get("run_id") == run_id:
            started_at = prev.get("started_at")
        if timeout_seconds is None and prev.get("run_id") == run_id:
            timeout_seconds = prev.get("timeout_seconds")
        if retry_count_effective is None and prev.get("run_id") == run_id:
            retry_count_effective = prev.get("retry_count_effective")
        # 收尾异常在 phase 刷新时保留，避免中途刷新被清空
        if persistence_error is None and prev.get("run_id") == run_id:
            persistence_error = prev.get("persistence_error")
        if notification_error is None and prev.get("run_id") == run_id:
            notification_error = prev.get("notification_error")
        if workflow_path is None and prev.get("run_id") == run_id:
            workflow_path = prev.get("workflow_path")
        status = build_run_status(
            run_id=run_id,
            state=state,
            success=success,
            error=error,
            output=output,
            started_at=started_at,
            finished_at=finished_at,
            default_started_at=utc_now_iso(),
            phase=phase,
            phase_detail=phase_detail,
            wait_seconds=wait_seconds,
            account_name=account_name,
            task_name=task_name,
            failure_category=failure_category,
            timeout_seconds=timeout_seconds,
            retry_count_effective=retry_count_effective,
            persistence_error=persistence_error,
            notification_error=notification_error,
            workflow_path=workflow_path,
        )
        if state == RUN_STATE_RUNNING and is_terminal_run_state(prev.get("state", "")):
            # 新运行接管同一个任务键，撤销上一轮终态的延迟清理。
            cleanup = self._run_status_cleanup_tasks.pop(task_key, None)
            if cleanup is not None:
                cleanup.cancel()
        self._run_statuses[task_key] = status
        if is_terminal_run_state(state):
            try:
                from backend.services.task_log_broadcaster import (
                    StreamKey,
                    get_task_log_broadcaster,
                )

                key = StreamKey(
                    account_name=account_name,
                    task_name=task_name,
                    run_id=run_id or "",
                )
                get_task_log_broadcaster().publish_done_nowait(
                    key,
                    {
                        "type": "done",
                        "is_running": False,
                        "state": state,
                        "success": success,
                        "error": error,
                        "failure_category": failure_category,
                    },
                )
            except Exception as exc:
                _service_logger.debug("广播终端状态失败: %s", exc)
        return dict(status)

    def _update_run_phase(
        self,
        account_name: str,
        task_name: str,
        *,
        run_id: Optional[str],
        phase: str,
        phase_detail: str = "",
        wait_seconds: Optional[float] = None,
        timeout_seconds: Optional[float] = None,
        retry_count_effective: Optional[int] = None,
    ) -> None:
        """仅在有 run_id 时推进 phase（保持 state=running）。"""
        if not run_id:
            return
        self._set_run_status(
            account_name,
            task_name,
            run_id=run_id,
            state=RUN_STATE_RUNNING,
            phase=phase,
            phase_detail=phase_detail,
            wait_seconds=wait_seconds,
            timeout_seconds=timeout_seconds,
            retry_count_effective=retry_count_effective,
        )

    def _schedule_run_status_cleanup(self, account_name: str, task_name: str) -> None:
        task_key = self._task_key(account_name, task_name)
        schedule_deferred_cleanup(
            task_key=task_key,
            delay_seconds=RUN_STATUS_CLEANUP_DELAY_SECONDS,
            registry=self._run_status_cleanup_tasks,
            active=self._active_tasks,
            target=self._run_statuses,
            logger=_service_logger,
            description=f"run status cleanup {account_name}/{task_name}",
        )

    def _finish_run_status(
        self,
        account_name: str,
        task_name: str,
        run_id: str,
        result: Dict[str, Any],
        *,
        cancelled: bool = False,
    ) -> None:
        current = self._run_statuses.get(self._task_key(account_name, task_name))
        if (
            not current
            or current.get("run_id") != run_id
            or current.get("state") != RUN_STATE_RUNNING
        ):
            return

        success = bool(result.get("success"))
        error = str(result.get("error") or "")
        output = str(result.get("output") or "")
        if cancelled:
            state = RUN_STATE_CANCELLED
        elif result.get("timed_out") or is_timeout_error_message(error):
            state = RUN_STATE_TIMEOUT
        else:
            state = RUN_STATE_FINISHED
        self._set_run_status(
            account_name,
            task_name,
            run_id=run_id,
            state=state,
            success=success,
            error=error,
            output=output,
            finished_at=utc_now_iso(),
            failure_category=resolve_terminal_failure_category(
                state=state,
                success=success,
                result_category=result.get("failure_category"),
                error=error,
                output=output,
            ),
            persistence_error=result.get("persistence_error"),
            notification_error=result.get("notification_error"),
            workflow_path=result.get("workflow_path"),
        )
        self._schedule_run_status_cleanup(account_name, task_name)

    def _register_background_run(
        self, task_key: tuple[str, str], task: Optional[asyncio.Task]
    ) -> None:
        """登记可取消的执行句柄，供 cancel_task_run 协作式取消。

        调度器与 ChatOps 触发的执行此前未登记，取消接口只能回
        「无可取消的后台句柄」；统一在此登记后两种入口行为一致。
        """
        if task is None:
            return
        self._background_run_tasks[task_key] = task
        from tg_signer.runtime import ExecutionContext, get_runtime_context

        account_name, task_name = task_key
        get_runtime_context().run_manager.register(
            ExecutionContext(account_name=account_name, task_name=task_name),
            task,
        )

    @property
    def is_draining(self) -> bool:
        """当前服务是否处于停机排空阶段（拒绝接纳新任务）。"""
        return bool(getattr(self, "_draining", False))

    def begin_shutdown(self) -> None:
        """阻止新的签到任务进入，供应用停机阶段先静默任务生产者。"""
        self._draining = True

    def resume_admission(self) -> None:
        """允许恢复后的运行时重新接收签到任务。"""
        self._draining = False

    def _unregister_background_run(
        self, task_key: tuple[str, str], task: Optional[asyncio.Task]
    ) -> None:
        """摘除执行句柄；仅当登记项仍是本次 task 时移除。

        身份比较避免误删同一 key 上后续运行刚登记的句柄。
        """
        if task is not None and self._background_run_tasks.get(task_key) is task:
            self._background_run_tasks.pop(task_key, None)
        if task is not None:
            from tg_signer.runtime import get_runtime_context

            get_runtime_context().run_manager.unregister_by_key(
                task_key, expected_task=task
            )

    async def drain_background_runs(self, timeout: float = 15.0) -> None:
        """平滑停机：等待进行中的签到任务完成，或在超时后协作式取消。"""
        tasks = [t for t in self._background_run_tasks.values() if not t.done()]
        if not tasks:
            return
        _service_logger.info(
            "平滑停机：正在等待 %d 个进行中的签到任务完成 (至多 %.1f 秒)...",
            len(tasks),
            timeout,
        )
        try:
            await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True),
                timeout=timeout,
            )
            _service_logger.info("平滑停机：所有进行中的签到任务已平滑完成")
        except asyncio.TimeoutError:
            pending = [t for t in tasks if not t.done()]
            _service_logger.warning(
                "平滑停机超时 (%.1f 秒)，取消剩余 %d 个签到任务", timeout, len(pending)
            )
            for t in pending:
                t.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.gather(*pending, return_exceptions=True)

    async def start_task_run(
        self,
        account_name: str,
        task_name: str,
        visited_chain: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        if self.is_draining:
            raise RuntimeError("签到任务服务正在停机，暂不接受新任务")
        account_name = validate_storage_name(account_name, field_name="account_name")
        task_name = validate_storage_name(task_name, field_name="task_name")

        task_key = self._task_key(account_name, task_name)
        existing_status = self._run_statuses.get(task_key)
        background = self._background_run_tasks.get(task_key)
        if self._active_tasks.get(task_key) or (background and not background.done()):
            if existing_status:
                return dict(existing_status)
            return idle_running_placeholder(started_at=utc_now_iso())

        task = self.get_task(task_name, account_name=account_name)
        if not task:
            raise ValueError(f"Task {task_name} does not exist or cannot be loaded")

        run_id = uuid.uuid4().hex
        started_at = utc_now_iso()
        status = self._set_run_status(
            account_name,
            task_name,
            run_id=run_id,
            state=RUN_STATE_RUNNING,
            success=None,
            error="",
            output="",
            started_at=started_at,
            finished_at=None,
            phase=PHASE_STARTING,
            phase_detail="任务已启动",
            preserve_started_at=False,
        )

        async def runner() -> None:
            # 公共执行入口负责正常收尾；这里兜底处理进入执行前的异常。
            try:
                await self.run_task_with_logs(
                    account_name, task_name, run_id=run_id, visited_chain=visited_chain
                )
            except asyncio.CancelledError:
                self._finish_run_status(
                    account_name,
                    task_name,
                    run_id,
                    build_runner_failure_result(cancelled=True),
                    cancelled=True,
                )
            except Exception as exc:
                self._finish_run_status(
                    account_name,
                    task_name,
                    run_id,
                    build_runner_failure_result(error=str(exc) or ""),
                )
            finally:
                self._unregister_background_run(task_key, asyncio.current_task())

        background_task = create_logged_task(
            runner(),
            logger=_service_logger,
            description=f"sign task run {account_name}/{task_name}",
        )
        self._register_background_run(task_key, background_task)
        return status

    def cancel_task_run(
        self,
        account_name: str,
        task_name: str,
        run_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """取消后台进行中的任务运行（协作式 cancel asyncio.Task）。"""
        from backend.services.sign_task_run_status import (
            build_cancel_run_response,
            is_run_id_mismatch,
        )

        account_name = validate_storage_name(account_name, field_name="account_name")
        task_name = validate_storage_name(task_name, field_name="task_name")
        task_key = self._task_key(account_name, task_name)

        status = self._run_statuses.get(task_key)
        if is_run_id_mismatch(status, run_id):
            return build_cancel_run_response(
                ok=False,
                cancelled=False,
                error="run_id 与当前运行不匹配",
                status=status,
                requested_run_id=run_id,
            )

        bg = self._background_run_tasks.get(task_key)
        if not bg or bg.done():
            if self._active_tasks.get(task_key):
                # 同步 run 路径可能无 background task；仅标记无法取消
                return build_cancel_run_response(
                    ok=False,
                    cancelled=False,
                    error="任务正在执行但无可取消的后台句柄（可能为同步调用）",
                    status=status,
                )
            return build_cancel_run_response(
                ok=False,
                cancelled=False,
                error="当前没有进行中的运行",
                status=status,
            )

        bg.cancel()
        self._append_active_log(task_key, "用户请求取消任务…")
        # 显式规范状态转换: CANCEL_REQUESTED
        self._update_run_phase(
            account_name,
            task_name,
            run_id=run_id or (status.get("run_id") if status else None),
            phase="CANCEL_REQUESTED",
            phase_detail="正在取消任务执行",
        )
        return build_cancel_run_response(
            ok=True,
            cancelled=True,
            error="",
            status=self._run_statuses.get(task_key),
        )

    def get_task_run_status(
        self, account_name: str, task_name: str, run_id: Optional[str] = None
    ) -> Dict[str, Any]:
        account_name = validate_storage_name(account_name, field_name="account_name")
        task_name = validate_storage_name(task_name, field_name="task_name")

        task_key = self._task_key(account_name, task_name)
        return resolve_stored_run_status(
            self._run_statuses.get(task_key),
            requested_run_id=run_id,
        )

    def is_task_running(
        self,
        task_name: str,
        account_name: Optional[str] = None,
        run_id: Optional[str] = None,
    ) -> bool:
        """检查任务是否正在运行。

        若指定了 run_id 且当前运行态的 run_id 匹配，说明是本次执行自身（如 start_task_run 提前置态），
        不视为外部冲突。
        """
        if account_name:
            task_key = self._task_key(account_name, task_name)
            if self._active_tasks.get(task_key, False):
                return True
            status = self._run_statuses.get(task_key) or {}
            if status.get("state") == "running":
                if run_id and status.get("run_id") == run_id:
                    return False
                return True
            return False
        if any(
            key[1] == task_name
            for key, running in self._active_tasks.items()
            if running
        ):
            return True
        for key in list(self._run_statuses.keys()):
            if key[1] == task_name:
                st = self._run_statuses.get(key) or {}
                if st.get("state") == "running":
                    if run_id and st.get("run_id") == run_id:
                        continue
                    return True
        return False

    async def run_task_with_logs(
        self,
        account_name: str,
        task_name: str,
        run_id: Optional[str] = None,
        visited_chain: Optional[List[str]] = None,
        *,
        force: bool = True,
    ) -> Dict[str, Any]:
        """运行任务并实时捕获日志 (In-Process)。实现见 sign_task_runner。

        force=True 为手动触发（默认）；定时/重试等非手动路径传 force=False，
        由执行器跳过当天已成功的账号。
        """
        from backend.services.sign_task_runner import execute_sign_task
        from tg_signer.runtime import get_runtime_context
        from tg_signer.runtime.diagnostics import (
            RunOutcome,
            RunTrace,
            log_runtime_event,
            run_trace,
        )

        # 登记当前协程为可取消句柄：调度器/ChatOps 直接调用本方法（不经 start_task_run），
        # 不登记则 cancel_task_run 找不到句柄。HTTP 路径下 current_task 即 start_task_run
        # 创建的 runner() 任务，重复登记同一对象无副作用。
        if self.is_draining:
            raise RuntimeError("签到任务服务正在停机，暂不接受新任务")
        account_name = validate_storage_name(account_name, field_name="account_name")
        task_name = validate_storage_name(task_name, field_name="task_name")
        task_key = self._task_key(account_name, task_name)
        current_task = asyncio.current_task()
        background = self._background_run_tasks.get(task_key)
        if (
            background is not None
            and background is not current_task
            and not background.done()
        ) or self.is_task_running(task_name, account_name, run_id=run_id):
            return build_runner_failure_result(error="任务已经在运行中")

        if not run_id and not force:
            run_id = uuid.uuid4().hex
        status = self._run_statuses.get(task_key) or {}
        if run_id and (
            status.get("run_id") != run_id or status.get("state") != RUN_STATE_RUNNING
        ):
            self._set_run_status(
                account_name,
                task_name,
                run_id=run_id,
                state=RUN_STATE_RUNNING,
                phase=PHASE_STARTING,
                phase_detail="任务已启动",
                preserve_started_at=False,
            )
        self._register_background_run(task_key, current_task)
        telemetry = get_runtime_context().telemetry
        token = run_trace.set(RunTrace.for_task(run_id, account_name, task_name))
        outcome = RunOutcome.FAILED
        failure_code = FailureCategory.UNKNOWN
        result: Optional[Dict[str, Any]] = None
        try:
            import inspect

            sig = inspect.signature(execute_sign_task)
            params = sig.parameters
            kwargs: Dict[str, Any] = {"run_id": run_id}
            if "visited_chain" in params:
                kwargs["visited_chain"] = visited_chain
            # 兼容测试替身里的旧签名：只有目标函数接受 force 时才透传
            if "force" in params or any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
            ):
                kwargs["force"] = force
            result = await execute_sign_task(self, account_name, task_name, **kwargs)
            if result.get("skipped"):
                outcome = RunOutcome.SKIPPED
            elif result.get("success"):
                outcome = RunOutcome.SUCCEEDED
            else:
                try:
                    failure_code = FailureCategory(result.get("failure_category"))
                except ValueError:
                    pass
            return result
        except asyncio.CancelledError:
            outcome = RunOutcome.CANCELLED
            result = build_runner_failure_result(cancelled=True)
            raise
        except Exception as exc:
            result = build_runner_failure_result(error=str(exc) or "")
            raise
        finally:
            try:
                if run_id and result is not None:
                    self._finish_run_status(
                        account_name,
                        task_name,
                        run_id,
                        result,
                        cancelled=outcome == RunOutcome.CANCELLED,
                    )
                telemetry.record_run(outcome, failure_code)
                log_runtime_event(
                    "run_finished",
                    outcome.value,
                    failure_code=(
                        failure_code.value if outcome == RunOutcome.FAILED else None
                    ),
                )
            finally:
                run_trace.reset(token)
                self._unregister_background_run(task_key, current_task)


# 创建全局实例
_sign_task_service: Optional[SignTaskService] = None


def get_sign_task_service() -> SignTaskService:
    global _sign_task_service
    if _sign_task_service is None:
        _sign_task_service = SignTaskService()
    return _sign_task_service
