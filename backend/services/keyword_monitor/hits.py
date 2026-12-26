"""
关键词命中记录：结构化落盘、查询、分组与 CSV 导出。

与 runtime 的文本日志互补：命中事件写入 JSONL，供面板列表/导出使用。
"""

from __future__ import annotations

import asyncio
import contextlib
import csv
import io
import json
import logging
import threading
import uuid
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, TypedDict, Union

from backend.core.config import get_settings
from backend.utils.time import utc_now_iso_z_seconds

logger = logging.getLogger("backend.keyword_monitor.hits")

MAX_RECORDS = 5000
DEFAULT_LIST_LIMIT = 100
MAX_LIST_LIMIT = 500

# 满额后的批量重写阈值：内存/文件允许临时超到 MAX_RECORDS + 该值，
# 攒够一批才整文件重写，避免稳态下每条命中都全量重写 5000 行
_REWRITE_BATCH = 100

# 单写者在短时间内合并多条命中，达到批量阈值时立即写入。
_WRITER_BATCH_WINDOW_SECONDS = 0.02
_WRITER_MAX_BATCH_SIZE = 64

_lock = threading.Lock()
_records: List["HitRecord"] = []
_loaded = False


def _write_lines_append(path: Path, lines: List[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fp:
        fp.writelines(lines)


def _write_records_atomic(path: Path, ordered: List["HitRecord"]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    try:
        with temp.open("w", encoding="utf-8") as fp:
            for item in ordered:
                fp.write(json.dumps(item, ensure_ascii=False) + "\n")
        temp.replace(path)
    finally:
        if temp.exists():
            with contextlib.suppress(OSError):
                temp.unlink()


class _HitBatchWriter:
    """按入队顺序合并追加和整文件重写，磁盘写入期间允许继续入队。"""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._pending: Dict[Path, List[HitRecord]] = defaultdict(list)
        self._rewrites: Dict[Path, List[HitRecord]] = {}
        self._errors: Dict[Path, Exception] = {}
        self._flush_requested = False
        self._thread: Optional[threading.Thread] = None

    def enqueue(
        self, path: Path, record: HitRecord, records: List[HitRecord], *, rewrite: bool
    ) -> None:
        with self._cond:
            if rewrite or path in self._errors:
                self._enqueue_rewrite_locked(path, list(reversed(records)))
            else:
                self._pending[path].append(record)
            self._start_writer_locked()

    def rewrite(self, path: Path, records: List[HitRecord]) -> None:
        with self._cond:
            self._enqueue_rewrite_locked(path, list(reversed(records)))
            self._start_writer_locked()

    def _enqueue_rewrite_locked(self, path: Path, ordered: List[HitRecord]) -> None:
        self._pending.pop(path, None)
        self._errors.pop(path, None)
        self._rewrites[path] = ordered

    def _start_writer_locked(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(
                target=self._run,
                name="keyword-hits-writer",
                daemon=True,
            )
            self._thread.start()
        self._cond.notify_all()

    def flush(self, path: Path, timeout: float = 5.0) -> bool:
        with self._cond:
            self._flush_requested = True
            self._cond.notify_all()
            if not self._cond.wait_for(lambda: self._thread is None, timeout=timeout):
                return False
            self._flush_requested = False
            if path in self._errors:
                raise self._errors[path]
            return True

    def reset(self) -> None:
        with self._cond:
            self._pending.clear()
            self._rewrites.clear()
            self._flush_requested = True
            self._cond.notify_all()
            self._cond.wait_for(lambda: self._thread is None)
            self._flush_requested = False
            self._errors.clear()

    def _run(self) -> None:
        while True:
            with self._cond:
                self._cond.wait_for(
                    lambda: (
                        self._flush_requested
                        or bool(self._rewrites)
                        or any(
                            len(records) >= _WRITER_MAX_BATCH_SIZE
                            for records in self._pending.values()
                        )
                    ),
                    timeout=_WRITER_BATCH_WINDOW_SECONDS,
                )
                pending, self._pending = self._pending, defaultdict(list)
                rewrites, self._rewrites = self._rewrites, {}
            for path in rewrites.keys() | pending.keys():
                try:
                    records = pending.get(path, [])
                    if path in rewrites:
                        _write_records_atomic(path, rewrites[path] + records)
                    else:
                        _write_lines_append(
                            path,
                            [
                                json.dumps(record, ensure_ascii=False) + "\n"
                                for record in records
                            ],
                        )
                except (OSError, TypeError, ValueError) as exc:
                    logger.warning("批量写入关键词命中记录失败: %s", exc)
                    with self._cond:
                        self._errors[path] = exc
                else:
                    if path in rewrites:
                        with self._cond:
                            self._errors.pop(path, None)

            with self._cond:
                if not self._pending and not self._rewrites:
                    self._thread = None
                    self._flush_requested = False
                    self._cond.notify_all()
                    return


_hit_writer = _HitBatchWriter()

# Excel/CSV 公式注入前缀
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


class HitRecord(TypedDict, total=False):
    """单条关键词命中记录（JSONL 落盘结构）。"""

    id: str
    time: str
    account_name: str
    task_name: str
    chat_id: Union[int, str]
    chat_title: str
    keyword: str
    keywords: List[str]
    message_id: Optional[int]
    message_text: str
    sender: str
    url: str
    push_channel: str
    message_thread_id: Optional[int]


class HitListResponse(TypedDict):
    """list_keyword_hits 返回结构。"""

    total: int
    offset: int
    limit: int
    items: List[HitRecord]


class HitGroup(TypedDict):
    """group_keyword_hits 单个分组。"""

    key: Union[str, Tuple[str, str]]
    label: str
    count: int
    items: List[HitRecord]


class HitGroupResponse(TypedDict):
    """group_keyword_hits 返回结构。"""

    group_by: str
    groups: List[HitGroup]


def _hits_path() -> Path:
    return get_settings().resolve_workdir() / "keyword_monitor" / "hits.jsonl"


def _csv_cell(value: Any) -> str:
    """将单元格转为字符串，剔除 NUL，并防止公式注入。"""
    if value is None:
        return ""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    text = str(value).replace("\x00", "")
    if text and text[0] in _CSV_FORMULA_PREFIXES:
        stripped = text.lstrip("+-")
        if stripped.isdigit():
            return text
        return "'" + text
    return text


def _strip_nul(value: Any) -> str:
    """剔除 NUL 字符：Telegram 消息可能含 \x00，直接落盘/导出会污染 JSONL 与 CSV。"""
    return str(value or "").replace("\x00", "").strip()


def _as_optional_int(value: Any) -> Optional[int]:
    if value is None or value is False:
        return None
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _clip(value: Any, limit: int) -> str:
    """字符串字段收敛：转字符串、剔除 NUL、去首尾空白并按上限截断。"""
    return _strip_nul(value)[:limit]


def _normalize_account(value: Any) -> str:
    """账号名归一化：去首尾空白并剥离 .session 后缀，兼容纯账号名与会话文件名两种写法。"""
    return _strip_nul(value).removesuffix(".session")


def _safe_message_text(message_text: Any) -> str:
    """消息文本：剔除 NUL、统一换行、去首尾空白、超长截断补省略号。"""
    text = _strip_nul(message_text).replace("\r\n", "\n")
    if len(text) > 500:
        text = text[:497] + "..."
    return text


def _safe_url(url: Any) -> str:
    """仅保留 http(s) URL，防止 javascript: 等危险协议进入导出/展示。"""
    raw_url = _strip_nul(url)
    if raw_url.lower().startswith(("http://", "https://")):
        return raw_url[:500]
    return ""


def _clean_keywords(keywords: Optional[List[Any]]) -> List[str]:
    """关键词列表：剔除 NUL、去空白截断、剔除空串，上限 20 条。"""
    cleaned = [_clip(k, 200) for k in (keywords or []) if _strip_nul(k)]
    return cleaned[:20]


def _normalize_hit_record(raw: Dict[str, Any]) -> Optional[HitRecord]:
    """
    将 JSONL 行归一为 HitRecord。

    仅要求 id 为非空字符串；其余字段做截断与类型收敛，
    避免历史脏数据在列表/导出时炸类型或注入异常结构。
    """
    rid = _clip(raw.get("id"), 64)
    if not rid:
        return None

    chat_id = raw.get("chat_id")
    if chat_id is not None and not isinstance(chat_id, (int, str)):
        chat_id = str(chat_id)

    record: HitRecord = {
        "id": rid,
        "time": _clip(raw.get("time"), 40),
        "account_name": _clip(raw.get("account_name"), 120),
        "task_name": _clip(raw.get("task_name"), 120),
        "chat_id": chat_id,  # type: ignore[typeddict-item]
        "chat_title": _clip(raw.get("chat_title"), 200),
        "keyword": _clip(raw.get("keyword"), 200),
        "keywords": _clean_keywords(raw.get("keywords")),
        "message_id": _as_optional_int(raw.get("message_id")),
        "message_text": _safe_message_text(raw.get("message_text")),
        "sender": _clip(raw.get("sender"), 120),
        "url": _safe_url(raw.get("url")),
        "push_channel": _clip(raw.get("push_channel"), 40),
        "message_thread_id": _as_optional_int(raw.get("message_thread_id")),
    }
    return record


def _ensure_loaded() -> None:
    global _loaded, _records
    if _loaded:
        return
    with _lock:
        if _loaded:
            return
        path = _hits_path()
        loaded: List[HitRecord] = []
        skipped_bad_lines = 0
        if path.exists():
            try:
                with path.open("r", encoding="utf-8") as fp:
                    for line in fp:
                        text = line.strip()
                        if not text:
                            continue
                        try:
                            item = json.loads(text)
                        except json.JSONDecodeError:
                            # 坏行：记录后跳过，避免静默丢数据无法排查
                            skipped_bad_lines += 1
                            continue
                        if not isinstance(item, dict):
                            skipped_bad_lines += 1
                            continue
                        normalized = _normalize_hit_record(item)
                        if normalized is not None:
                            loaded.append(normalized)
            except OSError as exc:
                logger.warning("加载关键词命中记录失败: %s", exc)
        if skipped_bad_lines:
            logger.warning(
                "加载关键词命中记录时跳过 %d 行坏数据（%s）",
                skipped_bad_lines,
                path,
            )
        # 文件顺序为追加；内存保持新→旧
        loaded.reverse()
        if len(loaded) > MAX_RECORDS:
            loaded = loaded[:MAX_RECORDS]
        _records = loaded
        _loaded = True


def flush_keyword_hits(timeout: float = 5.0) -> bool:
    """等待批写，失败后从内存镜像恢复完整文件。"""
    if not _loaded:
        return True
    path = _hits_path()
    try:
        return _hit_writer.flush(path, timeout=timeout)
    except (OSError, TypeError, ValueError):
        with _lock:
            _hit_writer.rewrite(path, _records)
        return _hit_writer.flush(path, timeout=timeout)


def record_keyword_hit(
    *,
    account_name: str,
    task_name: str,
    chat_id: Optional[Union[int, str]] = None,
    chat_title: str = "",
    keyword: str = "",
    keywords: Optional[List[str]] = None,
    message_id: Optional[int] = None,
    message_text: str = "",
    sender: str = "",
    url: str = "",
    push_channel: str = "",
    message_thread_id: Optional[int] = None,
    defer_flush: bool = False,
) -> HitRecord:
    """追加一条命中记录并落盘。

    defer_flush=True 时仅更新内存并交由单写者后台批量落盘（事件循环热路径零磁盘 I/O）；
    defer_flush=False（默认）时等待本条落盘完成，保持同步调用方既有持久化保证。
    """
    _ensure_loaded()
    record: HitRecord = {
        "id": uuid.uuid4().hex,
        "time": utc_now_iso_z_seconds(),
        "account_name": _clip(account_name, 120),
        "task_name": _clip(task_name, 120),
        "chat_id": chat_id,
        "chat_title": _clip(chat_title, 200),
        "keyword": _clip(keyword, 200),
        "keywords": _clean_keywords(keywords),
        "message_id": message_id,
        "message_text": _safe_message_text(message_text),
        "sender": _clip(sender, 120),
        "url": _safe_url(url),
        "push_channel": _clip(push_channel, 40),
        "message_thread_id": message_thread_id,
    }
    path = _hits_path()
    with _lock:
        _records.insert(0, record)
        rewrite = len(_records) >= MAX_RECORDS + _REWRITE_BATCH
        if rewrite:
            del _records[MAX_RECORDS:]
        _hit_writer.enqueue(path, record, _records, rewrite=rewrite)
    if not defer_flush and not _hit_writer.flush(path):
        raise TimeoutError("关键词命中记录落盘超时")
    return record


async def record_keyword_hit_async(**kwargs: Any) -> HitRecord:
    """异步监听使用内存镜像，首次读盘在线程完成。"""
    if not _loaded:
        await asyncio.to_thread(_ensure_loaded)
    return record_keyword_hit(**kwargs, defer_flush=True)


def list_keyword_hits(
    *,
    account_name: Optional[str] = None,
    task_name: Optional[str] = None,
    limit: int = DEFAULT_LIST_LIMIT,
    offset: int = 0,
    max_limit: int = MAX_LIST_LIMIT,
) -> HitListResponse:
    """
    列出命中记录。

    max_limit 用于导出场景放宽上限（默认列表仍限制 MAX_LIST_LIMIT）。
    """
    _ensure_loaded()
    try:
        ceiling = max(1, min(int(max_limit or MAX_LIST_LIMIT), MAX_RECORDS))
    except (TypeError, ValueError):
        ceiling = MAX_LIST_LIMIT
    try:
        limit = max(1, min(int(limit or DEFAULT_LIST_LIMIT), ceiling))
    except (TypeError, ValueError):
        limit = DEFAULT_LIST_LIMIT
    try:
        offset = max(0, int(offset or 0))
    except (TypeError, ValueError):
        offset = 0
    account = _normalize_account(account_name)
    task = (task_name or "").strip()

    with _lock:
        filtered = [
            item
            for item in _records
            if (not account or _normalize_account(item.get("account_name")) == account)
            and (not task or item.get("task_name") == task)
        ]
        total = len(filtered)
        items = [dict(item) for item in filtered[offset : offset + limit]]

    return {
        "total": total,
        "offset": offset,
        "limit": limit,
        "items": items,
    }


def group_keyword_hits(
    *,
    account_name: Optional[str] = None,
    task_name: Optional[str] = None,
    group_by: str = "task",
    limit_per_group: int = 20,
) -> HitGroupResponse:
    """
    按 task / account / chat 分组命中记录。
    每组保留最近 limit_per_group 条，并统计 count。
    """
    _ensure_loaded()
    normalized_group = (group_by or "task").strip().lower()
    if normalized_group not in {"task", "account", "chat"}:
        normalized_group = "task"
    key_field = {
        "task": "task_name",
        "account": "account_name",
        "chat": "chat_id",
    }[normalized_group]
    try:
        per = max(1, min(int(limit_per_group or 20), 100))
    except (TypeError, ValueError):
        per = 20
    account = _normalize_account(account_name)
    task = (task_name or "").strip()

    # 内存 key：chat 用 (id, title) 元组，避免 title 含分隔符时解析错误
    buckets: Dict[Union[str, Tuple[str, str]], List[HitRecord]] = defaultdict(list)
    counts: Dict[Union[str, Tuple[str, str]], int] = defaultdict(int)

    with _lock:
        for item in _records:
            if account and _normalize_account(item.get("account_name")) != account:
                continue
            if task and item.get("task_name") != task:
                continue
            raw_key = item.get(key_field)
            if key_field == "chat_id":
                bucket_key: Union[str, Tuple[str, str]] = (
                    str(raw_key if raw_key is not None else "-"),
                    str(item.get("chat_title") or raw_key or "-"),
                )
            else:
                bucket_key = str(raw_key or "-")
            counts[bucket_key] += 1
            if len(buckets[bucket_key]) < per:
                buckets[bucket_key].append(dict(item))

        groups = []
        for key, items in buckets.items():
            if isinstance(key, tuple):
                group_key, group_label = key
            else:
                group_key = key
                group_label = key
            groups.append(
                {
                    "key": group_key,
                    "label": group_label,
                    "count": counts[key],
                    "items": items,
                }
            )

    groups.sort(key=lambda g: (-int(g["count"]), str(g["label"])))
    return {"group_by": normalized_group, "groups": groups}


def export_keyword_hits_csv(
    *,
    account_name: Optional[str] = None,
    task_name: Optional[str] = None,
    limit: int = 2000,
) -> str:
    """导出 CSV 文本（UTF-8 BOM 由路由层添加）。"""
    data = list_keyword_hits(
        account_name=account_name,
        task_name=task_name,
        limit=min(
            max(1, int(limit if limit is not None and str(limit).isdigit() else 2000)),
            MAX_RECORDS,
        ),
        offset=0,
        max_limit=MAX_RECORDS,
    )
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "time",
            "account_name",
            "task_name",
            "chat_id",
            "chat_title",
            "keyword",
            "keywords",
            "sender",
            "message_id",
            "message_text",
            "url",
            "push_channel",
            "message_thread_id",
        ]
    )
    for item in data["items"]:
        writer.writerow(
            [
                _csv_cell(item.get("time")),
                _csv_cell(item.get("account_name")),
                _csv_cell(item.get("task_name")),
                _csv_cell(item.get("chat_id")),
                _csv_cell(item.get("chat_title")),
                _csv_cell(item.get("keyword")),
                _csv_cell("|".join(item.get("keywords") or [])),
                _csv_cell(item.get("sender")),
                _csv_cell(item.get("message_id")),
                _csv_cell(item.get("message_text")),
                _csv_cell(item.get("url")),
                _csv_cell(item.get("push_channel")),
                _csv_cell(item.get("message_thread_id")),
            ]
        )
    return buf.getvalue()


def clear_keyword_hits(
    *,
    account_name: Optional[str] = None,
    task_name: Optional[str] = None,
) -> int:
    """清空命中记录（可按账号/任务过滤），返回删除条数。"""
    _ensure_loaded()
    account = _normalize_account(account_name)
    task = (task_name or "").strip()
    path = _hits_path()
    with _lock:
        before = len(_records)
        if not account and not task:
            _records.clear()
        else:
            kept = [
                item
                for item in _records
                if not (
                    (
                        not account
                        or _normalize_account(item.get("account_name")) == account
                    )
                    and (not task or item.get("task_name") == task)
                )
            ]
            _records[:] = kept
        deleted = before - len(_records)
        _hit_writer.rewrite(path, _records)
    if not _hit_writer.flush(path):
        raise TimeoutError("清空关键词命中记录落盘超时")
    return deleted


def reset_hits_for_tests() -> None:
    """测试用：清空内存与文件状态。"""
    global _loaded, _records
    with _lock:
        _hit_writer.reset()
        _records = []
        _loaded = False
