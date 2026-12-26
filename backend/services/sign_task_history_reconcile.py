"""签到历史按 run_id 只读对账与重建服务（PERS-7）。

对比三处存储：
1. detail JSON（主权威）
2. 轻量索引 `_recent_index.jsonl`
3. ORM 镜像 `SignTaskHistoryModel`

默认 `apply=False` 为严格只读 dry-run，不写任何文件或数据库；
`apply=True` 时幂等补齐缺失 ORM 镜像并重建/修正轻量索引。
"""

from __future__ import annotations

import json
import logging
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from sqlalchemy.exc import SQLAlchemyError

from backend.core.database import Base, get_session_local
from backend.infrastructure.persistence.bridge import _parse_iso_datetime
from backend.infrastructure.persistence.uow import UnitOfWork
from backend.models.sign_task import SignTaskHistoryModel
from backend.services.sign_task_history_index import (
    index_file_path,
    rebuild_index_from_history_files,
)
from backend.services.sign_task_history_io import (
    load_history_payload_from_file,
    unsafe_history_key,
)

logger = logging.getLogger("backend.services.sign_task_history_reconcile")


def _sample_unique(items: List[str], limit: int) -> List[str]:
    seen: set[str] = set()
    out: List[str] = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        out.append(item)
        if len(out) >= limit:
            break
    return out


def _scan_index_entries_readonly(
    index_path: Path,
    *,
    acc_filter: str,
    task_filter: str,
    run_id_filter: str,
) -> Tuple[int, Counter[str]]:
    """严格只读扫描索引文件，不触发任何写入或重建。"""
    if not index_path.exists():
        return 0, Counter()

    total = 0
    run_id_counts: Counter[str] = Counter()
    try:
        with open(index_path, "r", encoding="utf-8") as f:
            for line in f:
                text = line.strip()
                if not text:
                    continue
                try:
                    obj = json.loads(text)
                except (json.JSONDecodeError, TypeError, ValueError):
                    continue
                if not isinstance(obj, dict):
                    continue
                acc = str(obj.get("account_name") or "")
                task = str(obj.get("task_name") or "")
                rid = str(obj.get("run_id") or "").strip()
                if acc_filter and acc != acc_filter:
                    continue
                if task_filter and task != task_filter:
                    continue
                if run_id_filter and rid != run_id_filter:
                    continue
                total += 1
                if rid:
                    run_id_counts[rid] += 1
    except OSError as exc:
        logger.warning("只读扫描历史索引失败 path=%s: %s", index_path, exc)
    return total, run_id_counts


def reconcile_history(
    history_dir: Path | str,
    *,
    account_name: Optional[str] = None,
    task_name: Optional[str] = None,
    run_id: Optional[str] = None,
    apply: bool = False,
    session_factory: Optional[Callable[[], Any]] = None,
    max_samples: int = 20,
) -> Dict[str, Any]:
    """按 run_id 对账 detail JSON、轻量索引与 ORM 镜像，可选 apply 补齐/重建。"""
    history_path = Path(history_dir)
    acc_filter = str(account_name or "").strip()
    task_filter = str(task_name or "").strip()
    run_id_filter = str(run_id or "").strip()
    sample_limit = max(1, int(max_samples))

    # 1. 扫描 detail JSON（只读）
    files_scanned = 0
    total_detail_entries = 0
    entries_with_run_id = 0
    missing_run_id_count = 0
    detail_duplicate_run_ids: List[str] = []
    detail_by_run_id: Dict[str, Tuple[str, str, Dict[str, Any]]] = {}

    if history_path.exists():
        for hf in sorted(history_path.glob("*.json")):
            if hf.name.startswith("_"):
                continue
            files_scanned += 1
            stem = hf.stem
            if "__" in stem:
                acc_part, task_part = stem.split("__", 1)
                default_acc = unsafe_history_key(acc_part)
                default_task = unsafe_history_key(task_part)
            else:
                default_acc = ""
                default_task = unsafe_history_key(stem)

            raw = load_history_payload_from_file(hf)
            for item in raw:
                if not isinstance(item, dict):
                    continue
                item_acc = str(item.get("account_name") or default_acc or "")
                item_task = str(item.get("task_name") or default_task or "")
                item_run_id = str(item.get("run_id") or "").strip()

                if acc_filter and item_acc != acc_filter:
                    continue
                if task_filter and item_task != task_filter:
                    continue
                if run_id_filter and item_run_id != run_id_filter:
                    continue

                total_detail_entries += 1
                if item_run_id:
                    entries_with_run_id += 1
                    if item_run_id in detail_by_run_id:
                        detail_duplicate_run_ids.append(item_run_id)
                    else:
                        detail_by_run_id[item_run_id] = (item_acc, item_task, item)
                else:
                    missing_run_id_count += 1

    # 2. 扫描轻量索引（只读）
    idx_path = index_file_path(history_path)
    index_exists = idx_path.exists()
    index_total_entries, index_run_id_counts = _scan_index_entries_readonly(
        idx_path,
        acc_filter=acc_filter,
        task_filter=task_filter,
        run_id_filter=run_id_filter,
    )
    index_missing_run_ids = sorted(
        rid for rid in detail_by_run_id if rid not in index_run_id_counts
    )
    index_duplicate_run_ids = sorted(
        rid for rid, count in index_run_id_counts.items() if count > 1
    )
    index_orphan_run_ids = sorted(
        rid for rid in index_run_id_counts if rid not in detail_by_run_id
    )

    index_rebuilt = False
    index_rebuilt_entries = 0
    needs_index_rebuild = bool(
        index_missing_run_ids
        or index_duplicate_run_ids
        or index_orphan_run_ids
        or (not index_exists and total_detail_entries > 0)
    )
    if apply and history_path.exists() and needs_index_rebuild:
        index_rebuilt_entries = rebuild_index_from_history_files(history_path)
        index_rebuilt = True

    # 3. 对账 ORM 镜像（dry-run 严格只读）
    orm_available = False
    orm_total_rows = 0
    orm_by_run_id: Dict[str, Tuple[str, str, str]] = {}
    factory = session_factory or get_session_local()

    try:
        with UnitOfWork(factory) as uow:
            query = uow.session.query(SignTaskHistoryModel)
            if acc_filter:
                query = query.filter(SignTaskHistoryModel.account_name == acc_filter)
            if task_filter:
                query = query.filter(SignTaskHistoryModel.task_name == task_filter)
            if run_id_filter:
                query = query.filter(SignTaskHistoryModel.run_id == run_id_filter)
            rows = query.all()
            orm_available = True
            orm_total_rows = len(rows)
            for row in rows:
                orm_by_run_id[str(row.run_id)] = (
                    str(row.account_name or ""),
                    str(row.task_name or ""),
                    str(row.status or ""),
                )
    except SQLAlchemyError as exc:
        logger.warning("只读查询 ORM 历史镜像失败 (%s)", type(exc).__name__)
        orm_available = False

    orm_missing_run_ids: List[str] = []
    orm_mismatch_run_ids: List[str] = []
    orm_orphan_run_ids: List[str] = []

    if orm_available:
        for rid in sorted(detail_by_run_id):
            item_acc, item_task, item = detail_by_run_id[rid]
            expected_status = (
                "success" if bool(item.get("success", False)) else "failed"
            )
            orm_entry = orm_by_run_id.get(rid)
            if orm_entry is None:
                orm_missing_run_ids.append(rid)
            else:
                orm_acc, orm_task, orm_status = orm_entry
                if (
                    orm_acc != item_acc
                    or orm_task != item_task
                    or orm_status != expected_status
                ):
                    orm_mismatch_run_ids.append(rid)

        orm_orphan_run_ids = sorted(
            rid for rid in orm_by_run_id if rid not in detail_by_run_id
        )
    elif detail_by_run_id:
        orm_missing_run_ids = sorted(detail_by_run_id)

    orm_backfilled_count = 0
    if apply and orm_missing_run_ids:
        if not orm_available:
            try:
                session = factory()
                try:
                    bind = session.get_bind()
                    if bind is not None:
                        Base.metadata.create_all(
                            bind=bind,
                            tables=[SignTaskHistoryModel.__table__],
                            checkfirst=True,
                        )
                        orm_available = True
                finally:
                    session.close()
            except SQLAlchemyError as exc:
                logger.warning("初始化 ORM 历史表失败 (%s)", type(exc).__name__)

        if orm_available:
            with UnitOfWork(factory, immediate_write=True) as uow:
                for rid in orm_missing_run_ids:
                    item_acc, item_task, item = detail_by_run_id[rid]
                    if not item_acc or not item_task:
                        continue
                    if uow.histories.get_by_run_id(rid) is not None:
                        continue
                    flow_logs = item.get("flow_logs")
                    logs_json = (
                        json.dumps(flow_logs, ensure_ascii=False)
                        if flow_logs is not None
                        else None
                    )
                    ts = _parse_iso_datetime(item.get("created_at") or item.get("time"))
                    uow.histories.record(
                        rid,
                        item_acc,
                        item_task,
                        status="success"
                        if bool(item.get("success", False))
                        else "failed",
                        message=str(item.get("message") or ""),
                        flow_logs_json=logs_json,
                        executed_at=ts,
                    )
                    orm_backfilled_count += 1
                uow.commit()

    return {
        "apply": bool(apply),
        "history_dir": str(history_path),
        "filters": {
            "account_name": acc_filter or None,
            "task_name": task_filter or None,
            "run_id": run_id_filter or None,
        },
        "detail": {
            "files_scanned": files_scanned,
            "total_entries": total_detail_entries,
            "entries_with_run_id": entries_with_run_id,
            "missing_run_id_count": missing_run_id_count,
            "duplicate_run_id_count": len(detail_duplicate_run_ids),
            "duplicate_run_ids_sample": _sample_unique(
                detail_duplicate_run_ids, sample_limit
            ),
        },
        "index": {
            "exists": index_exists,
            "total_entries": index_total_entries,
            "missing_count": len(index_missing_run_ids),
            "missing_run_ids_sample": index_missing_run_ids[:sample_limit],
            "duplicate_count": len(index_duplicate_run_ids),
            "duplicate_run_ids_sample": index_duplicate_run_ids[:sample_limit],
            "orphan_count": len(index_orphan_run_ids),
            "orphan_run_ids_sample": index_orphan_run_ids[:sample_limit],
            "rebuilt": index_rebuilt,
            "rebuilt_entries": index_rebuilt_entries,
        },
        "orm": {
            "available": orm_available,
            "total_rows": orm_total_rows,
            "missing_count": len(orm_missing_run_ids),
            "missing_run_ids_sample": orm_missing_run_ids[:sample_limit],
            "mismatch_count": len(orm_mismatch_run_ids),
            "mismatch_run_ids_sample": orm_mismatch_run_ids[:sample_limit],
            "orphan_count": len(orm_orphan_run_ids),
            "orphan_run_ids_sample": orm_orphan_run_ids[:sample_limit],
            "backfilled_count": orm_backfilled_count,
        },
    }
