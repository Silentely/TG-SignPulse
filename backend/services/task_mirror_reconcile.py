"""任务配置 JSON 主存储与 ORM 镜像对账服务。

默认严格只读（apply=False）：
- 直接只读扫描 signs_dir 下的 config.json，绝不触发通配展开或写盘；
- 经由 PersistenceBridge.shadow_compare_task 比对索引列与 config_json 哈希；
- 检测 missing_in_orm / mismatched / orphan_in_orm 并记录安全聚合诊断计数；
- 仅当 apply=True 时，对 missing/mismatched 调用 sync_task_config 修复（orphan 保守只报告不删）。
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import sessionmaker

from backend.core.config import get_settings
from backend.core.database import get_session_local
from backend.infrastructure.persistence.bridge import (
    PersistenceBridge,
    get_persistence_bridge,
)
from backend.infrastructure.persistence.uow import UnitOfWork
from backend.services.persistence_diagnostics import record_reconcile_result
from backend.utils.atomic_io import read_json_safe

logger = logging.getLogger("backend.persistence.reconcile")


def _scan_disk_task_configs(
    signs_dir: Path,
) -> Tuple[List[Tuple[str, str, Dict[str, Any], Path]], int, int]:
    """严格只读扫描 signs_dir 下全部 config.json，不触发通配扩展与缓存刷新。

    Returns:
        (entries, unreadable_count, skipped_unscoped_count)
    """
    entries: List[Tuple[str, str, Dict[str, Any], Path]] = []
    unreadable = 0
    skipped_unscoped = 0

    if not signs_dir.is_dir():
        return entries, unreadable, skipped_unscoped

    seen: set[Tuple[str, str]] = set()
    try:
        top_dirs = sorted(
            (p for p in signs_dir.iterdir() if p.is_dir()),
            key=lambda p: p.name,
        )
    except OSError as exc:
        logger.warning("对账扫描 signs_dir 失败 (%s): %s", signs_dir, exc)
        return entries, unreadable, skipped_unscoped

    for first_dir in top_dirs:
        if first_dir.name.startswith("."):
            continue
        legacy_cfg = first_dir / "config.json"
        if legacy_cfg.is_file():
            raw = read_json_safe(legacy_cfg, default=None)
            if not isinstance(raw, dict):
                unreadable += 1
                continue
            account_name = str(raw.get("account_name") or "").strip()
            if not account_name:
                skipped_unscoped += 1
                continue
            key = (account_name, first_dir.name)
            if key not in seen:
                seen.add(key)
                entries.append((account_name, first_dir.name, raw, legacy_cfg))
            continue

        try:
            task_dirs = sorted(
                (p for p in first_dir.iterdir() if p.is_dir()),
                key=lambda p: p.name,
            )
        except OSError:
            continue
        for task_dir in task_dirs:
            cfg_file = task_dir / "config.json"
            if not cfg_file.is_file():
                continue
            raw = read_json_safe(cfg_file, default=None)
            if not isinstance(raw, dict):
                unreadable += 1
                continue
            account_name = first_dir.name
            task_name = task_dir.name
            key = (account_name, task_name)
            if key not in seen:
                seen.add(key)
                entries.append((account_name, task_name, raw, cfg_file))

    entries.sort(key=lambda item: (item[0], item[1]))
    return entries, unreadable, skipped_unscoped


def reconcile_task_mirror(
    *,
    apply: bool = False,
    session_factory: Optional[sessionmaker] = None,
    signs_dir: Optional[Path] = None,
    max_samples: int = 20,
) -> Dict[str, Any]:
    """对账磁盘 config.json 与 ORM SignTaskModel 镜像。"""
    started = time.perf_counter()
    sample_limit = max(0, int(max_samples))
    resolved_signs_dir = (
        Path(signs_dir)
        if signs_dir is not None
        else Path(get_settings().resolve_workdir()) / "signs"
    )
    bridge = (
        PersistenceBridge(session_factory_provider=lambda: session_factory)
        if session_factory is not None
        else get_persistence_bridge()
    )
    factory_fn = (
        (lambda: session_factory) if session_factory is not None else get_session_local
    )

    disk_entries, unreadable, skipped_unscoped = _scan_disk_task_configs(
        resolved_signs_dir
    )
    disk_keys = {(acc, task) for acc, task, _, _ in disk_entries}

    checked = 0
    matched = 0
    missing_in_orm = 0
    mismatched = 0
    orphan_in_orm = 0
    repaired = 0
    orm_unavailable = False

    missing_samples: List[Dict[str, Any]] = []
    mismatched_samples: List[Dict[str, Any]] = []
    orphan_samples: List[Dict[str, Any]] = []

    for account_name, task_name, raw_config, config_file in disk_entries:
        cmp_result = bridge.shadow_compare_task(account_name, task_name, raw_config)
        if cmp_result.get("reason") == "orm_unavailable":
            orm_unavailable = True
            break

        checked += 1
        if cmp_result.get("matched"):
            matched += 1
            continue

        if cmp_result.get("reason") == "missing_in_orm":
            missing_in_orm += 1
            if len(missing_samples) < sample_limit:
                missing_samples.append(
                    {"account_name": account_name, "task_name": task_name}
                )
            if apply and bridge.sync_task_config(
                account_name, task_name, raw_config, source_path=config_file
            ):
                repaired += 1
        else:
            mismatched += 1
            diff_keys = sorted((cmp_result.get("diffs") or {}).keys())
            if len(mismatched_samples) < sample_limit:
                mismatched_samples.append(
                    {
                        "account_name": account_name,
                        "task_name": task_name,
                        "diff_keys": diff_keys,
                    }
                )
            if apply and bridge.sync_task_config(
                account_name, task_name, raw_config, source_path=config_file
            ):
                repaired += 1

    if not orm_unavailable:
        try:
            with UnitOfWork(factory_fn()) as uow:
                orm_rows = uow.tasks.list_tasks(limit=0)
                for row in orm_rows:
                    key = (row.account_name, row.task_name)
                    if key not in disk_keys:
                        orphan_in_orm += 1
                        if len(orphan_samples) < sample_limit:
                            orphan_samples.append(
                                {
                                    "account_name": row.account_name,
                                    "task_name": row.task_name,
                                }
                            )
        except Exception as exc:
            orm_unavailable = True
            logger.warning(
                "对账读取 ORM 任务列表失败 (%s)",
                type(exc).__name__,
            )

    duration_ms = round((time.perf_counter() - started) * 1000.0, 3)
    record_reconcile_result(
        apply=apply,
        checked=checked,
        matched=matched,
        missing=missing_in_orm,
        mismatched=mismatched,
        orphans=orphan_in_orm,
        repaired=repaired,
        duration_ms=duration_ms,
        orm_unavailable=orm_unavailable,
    )

    if orm_unavailable:
        logger.warning(
            "任务镜像对账跳过：ORM 表不可用 (apply=%s, duration_ms=%.1f)",
            apply,
            duration_ms,
        )
    elif missing_in_orm or mismatched or orphan_in_orm:
        logger.warning(
            "任务镜像对账发现漂移: checked=%d matched=%d missing=%d mismatched=%d orphan=%d repaired=%d apply=%s duration_ms=%.1f",
            checked,
            matched,
            missing_in_orm,
            mismatched,
            orphan_in_orm,
            repaired,
            apply,
            duration_ms,
        )
    else:
        logger.info(
            "任务镜像对账一致: checked=%d matched=%d apply=%s duration_ms=%.1f",
            checked,
            matched,
            apply,
            duration_ms,
        )

    return {
        "apply": bool(apply),
        "orm_unavailable": orm_unavailable,
        "checked": checked,
        "matched": matched,
        "missing_in_orm": missing_in_orm,
        "mismatched": mismatched,
        "orphan_in_orm": orphan_in_orm,
        "repaired": repaired,
        "unreadable": unreadable,
        "skipped_unscoped": skipped_unscoped,
        "duration_ms": duration_ms,
        "samples": {
            "missing_in_orm": missing_samples,
            "mismatched": mismatched_samples,
            "orphan_in_orm": orphan_samples,
        },
    }
