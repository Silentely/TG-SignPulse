from __future__ import annotations

import argparse
import logging
from pathlib import Path
from typing import Any, Dict

from sqlalchemy import create_engine, select
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from backend.core.config import get_settings
from backend.core.database import get_session_local
from backend.infrastructure.persistence.migration import (
    StorageMigrationOrchestrator,
    extract_task_orm_fields,
)
from backend.models.sign_task import SignTaskModel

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
        get_settings().resolve_workdir() / "signs",
        session_factory_provider=lambda: get_session_local(),
    )
    return orchestrator.rollback(run_id)


def reconcile(
    signs_dir: Path, stage: str, *, run_id: str = "", apply: bool = False
) -> Dict[str, Any]:
    """避免常规 SQLite 初始化创建数据库或修改日志模式。"""
    if not signs_dir.is_dir():
        raise FileNotFoundError(f"源目录不存在: {signs_dir}")
    settings = get_settings()
    if settings.is_sqlite:
        path = Path(make_url(settings.database_url).database).resolve()
        engine = create_engine(f"sqlite:///{path.as_uri()}?mode=ro&uri=true")
        factory = sessionmaker(bind=engine)
    else:
        engine = None
        factory = get_session_local()
    try:
        # 空清单也要确认目标表可读。
        with factory() as session:
            session.execute(select(SignTaskModel).limit(0))
        orch = StorageMigrationOrchestrator(
            signs_dir, session_factory_provider=lambda: factory
        )
        if stage == "verify":
            return orch.verify()
        if stage == "cutover":
            return orch.cutover(run_id, apply=apply)
        return orch.shadow_read()
    finally:
        if engine is not None:
            engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="TG-SignPulse JSON to ORM Migration Tool"
    )
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument(
        "--preflight", action="store_true", help="检查源目录并准备目标数据库结构"
    )
    actions.add_argument(
        "--backup", type=Path, metavar="DIR", help="备份源任务 JSON 和校验清单到 DIR"
    )
    actions.add_argument(
        "--verify", action="store_true", help="只读核对 JSON 与 ORM 内容"
    )
    actions.add_argument("--shadow-read", action="store_true", help="只读列出任务差异")
    actions.add_argument(
        "--dry-run", action="store_true", help="只读预检，不写入数据库"
    )
    actions.add_argument("--execute", action="store_true", help="正式执行数据迁移")
    actions.add_argument("--rollback", type=str, help="指定 run_id 撤销指定批次迁移")
    actions.add_argument("--cutover", metavar="RUN_ID", help="预览任务配置读取切流")
    actions.add_argument("--revert", action="store_true", help="恢复任务配置 JSON 读取")
    parser.add_argument(
        "--apply", action="store_true", help="正式切流，与 --cutover 合用"
    )
    args = parser.parse_args()
    if args.apply and not args.cutover:
        parser.error("--apply 只能与 --cutover 合用")

    if args.rollback:
        res = rollback_migration(run_id=args.rollback)
        print(f"回滚结果: {res}")
        return 0 if res["status"] == "success" else 1
    else:
        settings = get_settings()
        signs_path = settings.resolve_workdir() / "signs"
        if args.preflight:
            report = StorageMigrationOrchestrator(signs_path).preflight()
            print(report)
            return 0 if report["ok"] else 1
        if args.backup is not None:
            if not signs_path.is_dir():
                parser.error("备份失败，源任务目录不存在或不可用")
            try:
                print(StorageMigrationOrchestrator(signs_path).backup(args.backup))
            except OSError as exc:
                parser.error(f"备份失败，请检查源目录及备份目录 ({type(exc).__name__})")
            return 0
        if args.revert:
            print(StorageMigrationOrchestrator(signs_path).revert())
            return 0
        if args.verify or args.shadow_read or args.cutover:
            stage = (
                "cutover"
                if args.cutover
                else "verify"
                if args.verify
                else "shadow_read"
            )
            try:
                if args.cutover:
                    report = reconcile(
                        signs_path, stage, run_id=args.cutover, apply=args.apply
                    )
                else:
                    report = reconcile(signs_path, stage)
            except (OSError, SQLAlchemyError) as exc:
                operation = "任务配置切流" if args.cutover else "只读对账"
                parser.error(
                    f"{operation}失败，请检查数据目录及数据库 ({type(exc).__name__})"
                )
            print(report)
            if args.cutover and not args.apply:
                return 0 if report["validation"]["ok"] else 1
            return 0 if report["ok"] else 1
        print(f"正在定位源任务存储目录: {signs_path}")
        res = run_migration(signs_dir=signs_path, dry_run=not args.execute)
        print(f"迁移执行完毕: {res}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
