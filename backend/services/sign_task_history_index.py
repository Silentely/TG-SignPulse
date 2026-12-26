"""
签到历史轻量索引

维护 `history/_recent_index.jsonl`：每次 run 落盘时追加一行摘要，
供 Dashboard SSE / 最近日志接口 O(尾部读取) 使用，避免全任务扫盘。

索引行字段（JSON object, 一行一条）:
  time, account_name, task_name, success, message, failure_category
不存 flow_logs，详情仍走原 history 文件。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from backend.utils.atomic_io import path_write_lock, write_text_atomic

logger = logging.getLogger("backend.sign_task_history_index")

INDEX_FILENAME = "_recent_index.jsonl"
DEFAULT_MAX_LINES = 2000

# 进程内最近条目缓存，供 SSE 高频读取；写路径同步更新
_memory_lock = threading.Lock()
_memory_recent: List[Dict[str, Any]] = []
_memory_max = 200
_memory_dir: Optional[str] = None

# 带账号/日期过滤的索引读取结果短 TTL 缓存：
# /logs/tasks?account_name=X 高频请求每次整读索引文件（≤2000 行），
# 写路径（append/clear）会清空本缓存，短窗口内命中避免重复读盘
_FILTERED_CACHE_TTL = 2.0
_filtered_lock = threading.Lock()
_filtered_cache: Dict[tuple, tuple[float, List[Dict[str, Any]]]] = {}


def index_file_path(run_history_dir: Path) -> Path:
    return Path(run_history_dir) / INDEX_FILENAME


def build_index_entry(
    *,
    time: str,
    account_name: str,
    task_name: str,
    success: bool,
    message: str = "",
    failure_category: str = "",
    workflow_path: Optional[List[str]] = None,
    metrics: Optional[Dict[str, Any]] = None,
    run_id: Optional[str] = None,
) -> Dict[str, Any]:
    """构造索引摘要行（无 flow_logs）。"""
    res = {
        "time": str(time or ""),
        "created_at": str(time or ""),
        "account_name": str(account_name or ""),
        "task_name": str(task_name or ""),
        "success": bool(success),
        "message": str(message or "")[:500],
        "failure_category": str(failure_category or ""),
    }
    normalized_run_id = str(run_id or "").strip()
    if normalized_run_id:
        res["run_id"] = normalized_run_id
    if workflow_path is not None:
        res["workflow_path"] = list(workflow_path)
    if metrics:
        res["metrics"] = metrics
    return res


def entry_from_history_item(
    item: Dict[str, Any],
    *,
    task_name: str,
    account_name: str,
) -> Dict[str, Any]:
    ts = str(item.get("time") or item.get("created_at") or "")
    acc = str(item.get("account_name") or account_name or "")
    return build_index_entry(
        time=ts,
        account_name=acc,
        task_name=str(task_name or item.get("task_name") or ""),
        success=bool(item.get("success", False)),
        message=str(item.get("message") or ""),
        failure_category=str(item.get("failure_category") or ""),
        workflow_path=item.get("workflow_path"),
        metrics=item.get("metrics") if isinstance(item.get("metrics"), dict) else None,
        run_id=item.get("run_id"),
    )


def _entry_key(entry: Dict[str, Any]) -> str:
    run_id = str(entry.get("run_id") or "").strip()
    if run_id:
        return f"run:{run_id}"
    return (
        f"{entry.get('account_name')}|{entry.get('task_name')}|"
        f"{entry.get('time') or entry.get('created_at')}|{entry.get('success')}"
    )


def _sync_memory(
    run_history_dir: Path, entries_newest_first: List[Dict[str, Any]]
) -> None:
    global _memory_recent, _memory_dir
    with _memory_lock:
        _memory_dir = str(run_history_dir.resolve())
        _memory_recent = list(entries_newest_first[:_memory_max])


def _prepend_memory(run_history_dir: Path, entry: Dict[str, Any]) -> None:
    global _memory_recent, _memory_dir
    with _memory_lock:
        dir_key = str(run_history_dir.resolve())
        if _memory_dir != dir_key:
            _memory_dir = dir_key
            _memory_recent = []
        # 去重：同 key 已存在则先移除
        key = _entry_key(entry)
        _memory_recent = [e for e in _memory_recent if _entry_key(e) != key]
        _memory_recent.insert(0, entry)
        if len(_memory_recent) > _memory_max:
            _memory_recent = _memory_recent[:_memory_max]


def get_memory_recent(
    run_history_dir: Path,
    *,
    limit: Optional[int] = 50,
) -> Optional[List[Dict[str, Any]]]:
    """若内存缓存与目录匹配且非空，返回副本；否则 None（调用方应读盘）。

    内存镜像可能只有局部快照（例如首次查询用 limit=5 从索引填充），
    因此只有请求条数能由现有条目完全满足时才命中；否则返回 None
    让调用方读盘，避免把缓存条数当成全部历史。
    """
    with _memory_lock:
        if _memory_dir != str(run_history_dir.resolve()):
            return None
        if not _memory_recent:
            return None
        if limit is None:
            return list(_memory_recent)
        wanted = max(1, int(limit))
        if wanted > len(_memory_recent):
            return None
        return list(_memory_recent[:wanted])


def clear_memory_cache() -> None:
    global _memory_recent, _memory_dir
    with _memory_lock:
        _memory_recent = []
        _memory_dir = None
    _clear_filtered_cache()


def _get_filtered_cache(
    key: tuple,
) -> Optional[List[Dict[str, Any]]]:
    """按 (目录, 账号, 日期前缀, limit) 命中短 TTL 缓存；过期返回 None。"""
    with _filtered_lock:
        hit = _filtered_cache.get(key)
        if hit is None:
            return None
        ts, entries = hit
        if time.monotonic() - ts >= _FILTERED_CACHE_TTL:
            _filtered_cache.pop(key, None)
            return None
        return entries


def _set_filtered_cache(key: tuple, entries: List[Dict[str, Any]]) -> None:
    with _filtered_lock:
        if len(_filtered_cache) >= 64:
            # 防缓存无界增长：容量上限时整体清空（低频兜底）
            _filtered_cache.clear()
        _filtered_cache[key] = (time.monotonic(), entries)


def _clear_filtered_cache() -> None:
    with _filtered_lock:
        _filtered_cache.clear()


def _index_contains_run_id_unlocked(path: Path, run_id: str) -> bool:
    """检查索引文件中是否已存在相同 run_id（调用方已持有路径锁）。"""
    if not run_id or not path.exists():
        return False
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            text = line.strip()
            if not text or run_id not in text:
                continue
            try:
                obj = json.loads(text)
            except (json.JSONDecodeError, TypeError, ValueError):
                continue
            if isinstance(obj, dict) and str(obj.get("run_id") or "").strip() == run_id:
                return True
    return False


def append_index_entry(
    run_history_dir: Path,
    entry: Dict[str, Any],
    *,
    max_lines: int = DEFAULT_MAX_LINES,
    publish_event: bool = True,
) -> bool:
    """追加一条索引；超出 max_lines 时截断尾部旧行。

    追加与随后的截断必须持有同一把索引路径锁：截断是「读全文 → 原子替换」，
    若另一个线程在两者之间追加一行，该行会写进被替换掉的旧 inode 而永久丢失。
    若条目带有 run_id 且索引中已存在相同 run_id，则幂等跳过追加并返回 True。
    写入发生 OSError 时记录 warning 并返回 False。
    """
    run_history_dir = Path(run_history_dir)
    run_history_dir.mkdir(parents=True, exist_ok=True)
    path = index_file_path(run_history_dir)
    run_id = str(entry.get("run_id") or "").strip()
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    try:
        with path_write_lock(path):
            if run_id and _index_contains_run_id_unlocked(path, run_id):
                return True
            with open(path, "a", encoding="utf-8") as f:
                f.write(line)
            _maybe_trim_index_file(path, max_lines=max_lines)
    except OSError as exc:
        logger.warning("写入历史索引失败 path=%s: %s", path, exc)
        return False

    _prepend_memory(run_history_dir, entry)
    _clear_filtered_cache()  # 新条目落地后过滤缓存失效
    # 实时推送：有 SSE 订阅者时即时通知（无订阅则为空操作）
    if publish_event:
        try:
            from backend.services.sign_history_events import publish_sign_history

            publish_sign_history(entry)
        except Exception as exc:
            logger.debug("发布历史事件失败: %s", exc)
    return True


def _maybe_trim_index_file(path: Path, *, max_lines: int) -> None:
    """文件行数粗略超过阈值时，只保留最后 max_lines 行（调用方持路径锁）。"""
    try:
        # 快速路径：文件不大时直接读
        size = path.stat().st_size
        # 粗估：每行 ~200 字节，超过 3 倍阈值再截断
        if size < max(max_lines, 1) * 200 * 3:
            return
        with path_write_lock(path):
            with open(path, "r", encoding="utf-8") as f:
                lines = f.readlines()
            if len(lines) <= max_lines:
                return
            kept = lines[-max_lines:]
            write_text_atomic(path, "".join(kept))
    except OSError as exc:
        logger.debug("截断历史索引失败: %s", exc)


def read_index_entries(
    run_history_dir: Path,
    *,
    limit: Optional[int] = 50,
    account_name: Optional[str] = None,
    date_prefix: str = "",
) -> List[Dict[str, Any]]:
    """
    从索引读取最近条目（文件为 append 顺序，新在尾）。

    返回 newest-first 列表。
    """
    limit_val = max(1, int(limit)) if limit is not None else None
    acc_filter = str(account_name or "").strip()
    prefix = str(date_prefix or "").strip()[:10]
    path = index_file_path(run_history_dir)

    # 带过滤的读取走短 TTL 缓存：无过滤路径已有 _memory_recent 内存缓存
    if acc_filter or prefix:
        cached = _get_filtered_cache((str(run_history_dir), acc_filter, prefix, limit))
        if cached is not None:
            return cached

    if not path.exists():
        return []

    # 读全文件再过滤：索引有行数上限，可接受
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw_lines = f.readlines()
    except OSError as exc:
        logger.warning("读取历史索引失败 path=%s: %s", path, exc)
        return []

    collected: List[Dict[str, Any]] = []
    for line in reversed(raw_lines):
        text = line.strip()
        if not text:
            continue
        try:
            obj = json.loads(text)
        except (json.JSONDecodeError, TypeError, ValueError):
            continue
        if not isinstance(obj, dict):
            continue
        if acc_filter and str(obj.get("account_name") or "") != acc_filter:
            continue
        ts = str(obj.get("time") or obj.get("created_at") or "")
        if prefix and not ts.startswith(prefix):
            continue
        # 规范化字段；workflow_path/metrics 由写入侧按需保留，这里必须透传，
        # 否则从索引读取的最近日志会丢掉流程轨迹与数值指标。
        entry = build_index_entry(
            time=ts,
            account_name=str(obj.get("account_name") or ""),
            task_name=str(obj.get("task_name") or ""),
            success=bool(obj.get("success", False)),
            message=str(obj.get("message") or ""),
            failure_category=str(obj.get("failure_category") or ""),
            workflow_path=obj.get("workflow_path"),
            metrics=obj.get("metrics")
            if isinstance(obj.get("metrics"), dict)
            else None,
            run_id=obj.get("run_id"),
        )
        collected.append(entry)
        if limit_val is not None and len(collected) >= limit_val:
            break
    if acc_filter or prefix:
        _set_filtered_cache(
            (str(run_history_dir), acc_filter, prefix, limit), collected
        )
    return collected


def remove_index_entries_matching(
    run_history_dir: Path,
    *,
    account_name: str = "",
    task_name: str = "",
    created_at: str = "",
) -> int:
    """
    从索引文件删除匹配行。返回删除条数。

    任一过滤条件为空则不作为匹配条件（须至少一项非空）。
    """
    path = index_file_path(run_history_dir)
    if not path.exists():
        return 0
    acc = str(account_name or "").strip()
    task = str(task_name or "").strip()
    ts = str(created_at or "").strip()
    if not acc and not task and not ts:
        return 0

    # 读-改-写全程持索引路径锁，否则期间新追加（本次 run 完成）的行会被
    # 替换动作写丢。
    with path_write_lock(path):
        if not path.exists():
            return 0
        try:
            with open(path, "r", encoding="utf-8") as f:
                lines = f.readlines()
        except OSError:
            return 0

        kept: List[str] = []
        removed = 0
        for line in lines:
            text = line.strip()
            if not text:
                continue
            try:
                obj = json.loads(text)
            except (json.JSONDecodeError, TypeError, ValueError):
                kept.append(line if line.endswith("\n") else line + "\n")
                continue
            if not isinstance(obj, dict):
                kept.append(line if line.endswith("\n") else line + "\n")
                continue
            match = True
            if acc and str(obj.get("account_name") or "") != acc:
                match = False
            if task and str(obj.get("task_name") or "") != task:
                match = False
            if ts:
                entry_ts = str(obj.get("time") or obj.get("created_at") or "")
                if entry_ts != ts:
                    match = False
            if match:
                removed += 1
                continue
            kept.append(json.dumps(obj, ensure_ascii=False) + "\n")

        if removed == 0:
            return 0
        try:
            if kept:
                write_text_atomic(path, "".join(kept))
            else:
                path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("重写历史索引失败: %s", exc)
            return 0

    clear_memory_cache()
    return removed


def clear_index(run_history_dir: Path) -> None:
    path = index_file_path(run_history_dir)
    try:
        with path_write_lock(path):
            path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("删除历史索引失败: %s", exc)
    clear_memory_cache()


def _read_history_payload_unlocked(path: Path) -> List[Any]:
    """读取历史文件但不获取该路径的写锁。

    仅用于索引重建：重建全程持有索引路径锁，若再去获取历史文件锁，会与
    ``record_run``（先持历史文件锁、后取索引锁）形成反向加锁而死锁。
    历史文件本身以原子替换写入，无锁读取仍能拿到完整快照。
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return []
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        return [data]
    return []


def rebuild_index_from_history_files(
    run_history_dir: Path,
    *,
    max_lines: int = DEFAULT_MAX_LINES,
    load_file_entries: Optional[Any] = None,
) -> int:
    """
    从全部 `*.json` 历史文件重建索引（跳过索引自身）。

    load_file_entries: 可选 (path) -> list[dict]，便于测试注入。
    返回写入条数。
    """
    run_history_dir = Path(run_history_dir)
    if not run_history_dir.exists():
        clear_index(run_history_dir)
        return 0

    path = index_file_path(run_history_dir)
    # 重建同样要串行化：否则重建期间完成并追加的索引行会被整体替换写丢。
    with path_write_lock(path):
        entries: List[Dict[str, Any]] = []
        seen_run_ids: set[str] = set()
        for history_file in run_history_dir.glob("*.json"):
            if history_file.name.startswith("_"):
                continue
            # 文件名 acc__task.json 或 legacy task.json
            stem = history_file.stem
            if "__" in stem:
                acc_part, task_part = stem.split("__", 1)
            else:
                acc_part, task_part = "", stem

            if load_file_entries is not None:
                raw = load_file_entries(history_file)
            else:
                raw = _read_history_payload_unlocked(history_file)

            for item in raw:
                if not isinstance(item, dict):
                    continue
                acc = str(item.get("account_name") or acc_part or "")
                task = str(item.get("task_name") or task_part or "")
                idx_entry = entry_from_history_item(
                    item, task_name=task, account_name=acc
                )
                entry_run_id = str(idx_entry.get("run_id") or "").strip()
                if entry_run_id:
                    if entry_run_id in seen_run_ids:
                        continue
                    seen_run_ids.add(entry_run_id)
                entries.append(idx_entry)

        # 按 time 升序写入，使文件尾部为最新
        entries.sort(key=lambda e: str(e.get("time") or ""))
        if len(entries) > max_lines:
            entries = entries[-max_lines:]

        try:
            content = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries)
            write_text_atomic(path, content)
        except OSError as exc:
            logger.warning("重建历史索引失败: %s", exc)
            return 0

    # 内存：newest first
    newest_first = list(reversed(entries))
    _sync_memory(run_history_dir, newest_first)
    return len(entries)


def ensure_index(
    run_history_dir: Path,
    *,
    max_lines: int = DEFAULT_MAX_LINES,
) -> Path:
    """索引不存在时从历史文件重建。"""
    path = index_file_path(run_history_dir)
    if path.exists():
        return path
    rebuild_index_from_history_files(run_history_dir, max_lines=max_lines)
    return path


def list_recent_from_index(
    run_history_dir: Path,
    *,
    limit: Optional[int] = 50,
    account_name: Optional[str] = None,
    date_prefix: str = "",
    prefer_memory: bool = True,
) -> List[Dict[str, Any]]:
    """
    对外主入口：优先内存 → 索引文件 → 必要时重建后再读。
    """
    run_history_dir = Path(run_history_dir)
    limit_val = max(1, int(limit)) if limit is not None else None

    if prefer_memory and not account_name and not date_prefix:
        mem = get_memory_recent(run_history_dir, limit=limit_val)
        if mem is not None:
            return mem

    ensure_index(run_history_dir)
    items = read_index_entries(
        run_history_dir,
        limit=limit_val,
        account_name=account_name,
        date_prefix=date_prefix,
    )
    if items:
        if not account_name and not date_prefix:
            _sync_memory(run_history_dir, items)
        return items
    return []
