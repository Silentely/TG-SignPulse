from __future__ import annotations

import argparse
import logging
from pathlib import Path
from typing import Any, Dict

from backend.core.config import get_settings
from backend.core.database import get_session_local
from backend.infrastructure.persistence.migration import (
    StorageMigrationOrchestrator,
    extract_task_orm_fields,
)

logger = logging.getLogger("tools.migrate_json_to_orm")

__all__ = [
    "extract_task_orm_fields",
    "rollback_migration",
    "run_migration",
]


def run_migration(signs_dir: Path, dry_run: bool = True) -> Dict[str, Any]:
    """向后兼容入口：委托给 StorageMigrationOrchestrator 执行扫描与回填。

    保持 dry_run=True 时完全不初始化或触碰数据库。
    """
    orchestrator = StorageMigrationOrchestrator(
        Path(signs_dir),
        session_factory_provider=lambda: get_session_local(),
    )
    inv = orchestrator.inventory()
    summary = orchestrator.backfill(inv, dry_run=dry_run)
    return {
        "run_id": summary["run_id"],
        "scanned_count": summary["scanned_count"],
        "migrated_count": summary["migrated_count"],
        "failed_count": summary["failed_count"],
        "dry_run": summary["dry_run"],
    }


def rollback_migration(run_id: str) -> Dict[str, Any]:
    """向后兼容入口：按批次 run_id 精确回滚未被修改过的导入记录。"""
    orchestrator = StorageMigrationOrchestrator(
        Path("."),
        session_factory_provider=lambda: get_session_local(),
    )
    return orchestrator.rollback(run_id)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="TG-SignPulse JSON to ORM Migration Tool"
    )
    parser.add_argument("--dry-run", action="store_true", help="只读预检，不写入数据库")
    parser.add_argument("--execute", action="store_true", help="正式执行数据迁移")
    parser.add_argument("--rollback", type=str, help="指定 run_id 撤销指定批次迁移")
    args = parser.parse_args()

    if args.rollback:
        res = rollback_migration(run_id=args.rollback)
        print(f"回滚结果: {res}")
    else:
        settings = get_settings()
        signs_path = settings.resolve_workdir() / "signs"
        print(f"正在定位源任务存储目录: {signs_path}")
        res = run_migration(signs_dir=signs_path, dry_run=not args.execute)
        print(f"迁移执行完毕: {res}")
