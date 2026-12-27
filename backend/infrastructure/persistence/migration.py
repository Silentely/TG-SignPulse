from __future__ import annotations

import hashlib
import json
import logging
import shutil
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Optional

from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from backend.core.database import (
    SCHEMA_VERSION,
    Base,
    get_session_local,
    run_migrations,
)
from backend.infrastructure.persistence.uow import UnitOfWork, run_with_sqlite_retry
from tg_signer.atomic_io import path_write_lock, read_json_safe, write_json_atomic

logger = logging.getLogger("backend.persistence.migration")

TaskStorageMode = Literal["json", "orm"]


def task_storage_state_file(signs_dir: Path) -> Path:
    return signs_dir.parent / ".storage_migration_state.json"


def read_task_storage_mode(state_file: Path) -> TaskStorageMode:
    state = read_json_safe(state_file)
    if (
        isinstance(state, dict)
        and state.get("storage_mode") == "orm"
        and state.get("cutover_applied") is True
    ):
        return "orm"
    return "json"


def extract_task_orm_fields(raw_cfg: Dict[str, Any]) -> Dict[str, Any]:
    """从任务 config.json 提取 ORM 索引列，兼容生产格式与历史简化格式。"""
    account_names = raw_cfg.get("account_names")
    has_wildcard_account = (
        isinstance(account_names, list)
        and any(str(a).strip() == "*" for a in account_names)
    ) or str(raw_cfg.get("account_name") or "").strip() == "*"
    is_wildcard = bool(raw_cfg.get("is_wildcard", False)) or has_wildcard_account

    cron_expr = raw_cfg.get("sign_at") or raw_cfg.get("cron")
    if cron_expr is not None:
        cron_expr = str(cron_expr).strip() or None

    random_window = raw_cfg.get("random_window")
    if not random_window:
        range_start = str(raw_cfg.get("range_start") or "").strip()
        range_end = str(raw_cfg.get("range_end") or "").strip()
        if range_start and range_end:
            random_window = f"{range_start}-{range_end}"
        elif raw_cfg.get("random_seconds"):
            random_window = f"{int(raw_cfg['random_seconds'])}s"
    if random_window is not None:
        random_window = str(random_window).strip() or None

    return {
        "is_wildcard": is_wildcard,
        "cron_expr": cron_expr,
        "random_window": random_window,
        "enabled": bool(raw_cfg.get("enabled", True)),
    }


@dataclass(frozen=True)
class InventoryItem:
    account_name: str
    task_name: str
    source_path: Path
    config_json: str
    sha256: str
    is_wildcard: bool
    cron_expr: Optional[str]
    random_window: Optional[str]
    enabled: bool
    read_started_at: datetime


@dataclass
class InventoryReport:
    scanned_count: int = 0
    items: List[InventoryItem] = field(default_factory=list)
    failed_files: List[Dict[str, str]] = field(default_factory=list)


@dataclass
class ValidationReport:
    ok: bool
    expected_count: int
    matched_count: int
    missing: List[str] = field(default_factory=list)
    hash_mismatches: List[str] = field(default_factory=list)
    field_mismatches: List[str] = field(default_factory=list)


class StorageMigrationOrchestrator:
    """可重入九阶段版本化迁移编排器。

    阶段：
    Preflight -> Backup -> Inventory -> Backfill -> Validation
    -> Shadow Read -> Cutover -> Verification -> Rollback Support

    铁律：
    - 绝不删除或修改原始 JSON 文件；
    - 重复执行幂等，不产生重复数据；
    - 写入与账本处于同一事务，失败自动回滚不留混合状态。
    """

    def __init__(
        self,
        signs_dir: Path,
        *,
        session_factory_provider: Optional[Callable[[], sessionmaker]] = None,
        state_file: Optional[Path] = None,
    ) -> None:
        self.signs_dir = Path(signs_dir)
        self._session_factory_provider = session_factory_provider or get_session_local
        self.state_file = (
            Path(state_file)
            if state_file is not None
            else task_storage_state_file(self.signs_dir)
        )

    def _get_session_factory(self) -> sessionmaker:
        return self._session_factory_provider()

    def get_storage_mode(self) -> TaskStorageMode:
        return read_task_storage_mode(self.state_file)

    # ---- Stage 1: Preflight ----
    def preflight(self) -> Dict[str, Any]:
        issues: List[str] = []
        source_exists = self.signs_dir.is_dir()
        if not source_exists:
            issues.append(f"源目录不存在: {self.signs_dir}")

        schema_ver = 0
        db_ok = False
        try:
            session_factory = self._get_session_factory()
            with session_factory() as db:
                bind = db.get_bind()
                Base.metadata.create_all(bind=bind)
                run_migrations(bind)
                rows = db.execute(text("SELECT version FROM schema_version")).fetchall()
                schema_ver = max((int(r[0]) for r in rows), default=0)
                db_ok = True
        except Exception as exc:
            issues.append(f"数据库预检失败: {type(exc).__name__}")

        if db_ok and schema_ver > SCHEMA_VERSION:
            issues.append(
                f"数据库版本 v{schema_ver} 高于当前程序支持版本 v{SCHEMA_VERSION}"
            )

        return {
            "stage": "preflight",
            "ok": len(issues) == 0,
            "source_exists": source_exists,
            "db_ok": db_ok,
            "schema_version": schema_ver,
            "active_storage_mode": self.get_storage_mode(),
            "issues": issues,
        }

    # ---- Stage 2: Backup ----
    def backup(
        self, backup_root: Path, *, run_id: Optional[str] = None
    ) -> Dict[str, Any]:
        batch_id = run_id or f"run_{uuid.uuid4().hex[:12]}"
        dest_dir = Path(backup_root) / f"migration-backup-{batch_id}"
        dest_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

        manifest_files: List[Dict[str, str]] = []
        if self.signs_dir.exists():
            for acc_dir in sorted(self.signs_dir.iterdir()):
                if not acc_dir.is_dir():
                    continue
                for task_dir in sorted(acc_dir.iterdir()):
                    if not task_dir.is_dir():
                        continue
                    cfg_file = task_dir / "config.json"
                    if not cfg_file.exists():
                        continue
                    rel = cfg_file.relative_to(self.signs_dir)
                    target = dest_dir / "signs" / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(cfg_file, target)
                    sha = hashlib.sha256(target.read_bytes()).hexdigest()
                    manifest_files.append({"path": str(rel), "sha256": sha})

        manifest = {
            "run_id": batch_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "source_dir": str(self.signs_dir),
            "file_count": len(manifest_files),
            "files": manifest_files,
        }
        write_json_atomic(dest_dir / "manifest.json", manifest)
        return {
            "stage": "backup",
            "run_id": batch_id,
            "backup_dir": str(dest_dir),
            "file_count": len(manifest_files),
        }

    # ---- Stage 3: Inventory ----
    def inventory(self) -> InventoryReport:
        report = InventoryReport()
        if not self.signs_dir.exists():
            return report

        for acc_dir in sorted(self.signs_dir.iterdir()):
            if not acc_dir.is_dir():
                continue
            for task_dir in sorted(acc_dir.iterdir()):
                if not task_dir.is_dir():
                    continue
                cfg_file = task_dir / "config.json"
                if not cfg_file.exists():
                    continue
                report.scanned_count += 1
                try:
                    read_started_at = datetime.now(timezone.utc)
                    content = cfg_file.read_text(encoding="utf-8")
                    raw_cfg = json.loads(content)
                    if not isinstance(raw_cfg, dict):
                        raise ValueError("config.json 根节点必须是 JSON 对象")
                    sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
                    fields = extract_task_orm_fields(raw_cfg)
                    report.items.append(
                        InventoryItem(
                            account_name=acc_dir.name,
                            task_name=task_dir.name,
                            source_path=cfg_file,
                            config_json=content,
                            sha256=sha,
                            is_wildcard=fields["is_wildcard"],
                            cron_expr=fields["cron_expr"],
                            random_window=fields["random_window"],
                            enabled=fields["enabled"],
                            read_started_at=read_started_at,
                        )
                    )
                except Exception as exc:
                    report.failed_files.append(
                        {"path": str(cfg_file), "error": str(exc)}
                    )
                    logger.error("解析 %s 失败: %s", cfg_file, exc)
        return report

    # ---- Stage 4: Backfill ----
    def backfill(
        self,
        inventory: Optional[InventoryReport] = None,
        *,
        run_id: Optional[str] = None,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        inv = inventory if inventory is not None else self.inventory()
        batch_id = run_id or f"run_{uuid.uuid4().hex[:12]}"
        if dry_run or not inv.items:
            return {
                "stage": "backfill",
                "run_id": batch_id,
                "scanned_count": inv.scanned_count,
                "migrated_count": 0,
                "skipped_count": 0,
                "conflict_count": 0,
                "failed_count": len(inv.failed_files),
                "dry_run": dry_run,
            }

        session_factory = self._get_session_factory()
        now = datetime.now(timezone.utc)

        def _do_backfill() -> Dict[str, int]:
            migrated = 0
            skipped = 0
            conflicts = 0
            with UnitOfWork(session_factory, immediate_write=True) as uow:
                Base.metadata.create_all(bind=uow.session.get_bind())
                for item in inv.items:
                    _, action = uow.tasks.upsert(
                        item.account_name,
                        item.task_name,
                        config_json=item.config_json,
                        is_wildcard=item.is_wildcard,
                        cron_expr=item.cron_expr,
                        random_window=item.random_window,
                        enabled=item.enabled,
                        now=item.read_started_at,
                    )
                    if action == "inserted":
                        uow.migrations.add_item(
                            batch_id,
                            item.account_name,
                            item.task_name,
                            item.sha256,
                        )
                        migrated += 1
                    elif action == "updated":
                        migrated += 1
                    elif action == "unchanged":
                        skipped += 1
                    else:
                        conflicts += 1

                uow.migrations.create_run(
                    batch_id,
                    status="COMPLETED",
                    scanned_count=inv.scanned_count,
                    migrated_count=migrated,
                    created_at=now,
                )
                uow.commit()
            return {
                "migrated_count": migrated,
                "skipped_count": skipped,
                "conflict_count": conflicts,
            }

        counts = run_with_sqlite_retry(_do_backfill)
        return {
            "stage": "backfill",
            "run_id": batch_id,
            "scanned_count": inv.scanned_count,
            "migrated_count": counts["migrated_count"],
            "skipped_count": counts["skipped_count"],
            "conflict_count": counts["conflict_count"],
            "failed_count": len(inv.failed_files),
            "dry_run": False,
        }

    # ---- Stage 5: Validation ----
    def validate(self, inventory: Optional[InventoryReport] = None) -> ValidationReport:
        inv = inventory if inventory is not None else self.inventory()
        session_factory = self._get_session_factory()
        missing: List[str] = []
        hash_mismatches: List[str] = []
        field_mismatches: List[str] = []
        matched = 0

        with UnitOfWork(session_factory) as uow:
            for item in inv.items:
                key_label = f"{item.account_name}/{item.task_name}"
                row = uow.tasks.get_by_key(item.account_name, item.task_name)
                if row is None:
                    missing.append(key_label)
                    continue
                if row.config_json != item.config_json:
                    try:
                        # 双写与回填使用不同的 JSON 排版，比较配置内容。
                        actual = json.loads(row.config_json)
                        expected = json.loads(item.config_json)
                        same_config = json.dumps(actual, sort_keys=True) == json.dumps(
                            expected, sort_keys=True
                        )
                    except (TypeError, ValueError):
                        same_config = False
                    if not same_config:
                        hash_mismatches.append(key_label)
                        continue
                if (
                    bool(row.is_wildcard) != item.is_wildcard
                    or row.cron_expr != item.cron_expr
                    or row.random_window != item.random_window
                    or bool(row.enabled) != item.enabled
                ):
                    field_mismatches.append(key_label)
                    continue
                matched += 1

        ok = (
            len(inv.failed_files) == 0
            and not missing
            and not hash_mismatches
            and not field_mismatches
            and matched == len(inv.items)
        )
        return ValidationReport(
            ok=ok,
            expected_count=len(inv.items),
            matched_count=matched,
            missing=missing,
            hash_mismatches=hash_mismatches,
            field_mismatches=field_mismatches,
        )

    # ---- Stage 6: Shadow Read (zero side effects) ----
    def shadow_read(
        self, inventory: Optional[InventoryReport] = None
    ) -> Dict[str, Any]:
        val = self.validate(inventory)
        return {
            "stage": "shadow_read",
            "ok": val.ok,
            "compared_count": val.expected_count,
            "matched_count": val.matched_count,
            "mismatches": {
                "missing": val.missing,
                "hash_mismatches": val.hash_mismatches,
                "field_mismatches": val.field_mismatches,
            },
        }

    # ---- Stage 7: Cutover ----
    def cutover(
        self,
        run_id: str,
        inventory: Optional[InventoryReport] = None,
        *,
        apply: bool = False,
    ) -> Dict[str, Any]:
        with path_write_lock(self.state_file):
            # 切流校验当前目录，避免使用预览时留下的清单。
            inv = self.inventory() if apply else inventory
            val = self.validate(inv)
            mode = self.get_storage_mode()
            applied = apply and val.ok and self.signs_dir.is_dir()
            if applied:
                # 空目录也需要验证任务表可用。
                with UnitOfWork(self._get_session_factory()) as uow:
                    uow.tasks.count_tasks()
                write_json_atomic(
                    self.state_file,
                    {
                        "storage_mode": "orm",
                        "cutover_applied": True,
                        "active_run_id": run_id,
                        "cutover_at": datetime.now(timezone.utc).isoformat(),
                    },
                )
                mode = "orm"
            return {
                "stage": "cutover",
                "ok": applied,
                "preview_only": not apply,
                "run_id": run_id,
                "storage_mode": mode,
                "reason": (
                    "applied"
                    if applied
                    else "apply_required"
                    if val.ok and not apply
                    else "validation_failed"
                ),
                "validation": val.__dict__,
            }

    def revert(self) -> Dict[str, Any]:
        """立即恢复 JSON 读取，保留镜像、任务文件和迁移账本。"""
        with path_write_lock(self.state_file):
            if self.get_storage_mode() == "orm":
                write_json_atomic(self.state_file, {"storage_mode": "json"})
        return {"stage": "revert", "ok": True, "storage_mode": "json"}

    # ---- Stage 8: Verification ----
    def verify(self, inventory: Optional[InventoryReport] = None) -> Dict[str, Any]:
        val = self.validate(inventory)
        mode = self.get_storage_mode()
        return {
            "stage": "verify",
            "ok": val.ok,
            "storage_mode": mode,
            "matched_count": val.matched_count,
            "expected_count": val.expected_count,
        }

    # ---- Stage 9: Rollback ----
    def rollback(self, run_id: str) -> Dict[str, Any]:
        session_factory = self._get_session_factory()

        def _do_rollback() -> Dict[str, Any]:
            with UnitOfWork(session_factory, immediate_write=True) as uow:
                journal = uow.migrations.get_run(run_id)
                if not journal or journal.status != "COMPLETED":
                    return {
                        "status": "error",
                        "message": "未找到已完成的对应迁移批次",
                    }
                items = uow.migrations.list_items(run_id)
                deleted_count = 0
                preserved_modified = 0
                for it in items:
                    deleted = uow.tasks.delete_by_key(
                        it.account_name, it.task_name, expected_revision=1
                    )
                    if deleted > 0:
                        deleted_count += deleted
                    else:
                        preserved_modified += 1
                uow.migrations.update_run_status(run_id, "ROLLED_BACK")
                uow.commit()
                return {
                    "status": "success",
                    "rolled_back_count": deleted_count,
                    "preserved_modified_count": preserved_modified,
                }

        with path_write_lock(self.state_file):
            if self.get_storage_mode() == "orm":
                return {
                    "status": "error",
                    "message": "请先执行 revert 恢复 JSON 读取，再撤销迁移批次",
                }
            res = run_with_sqlite_retry(_do_rollback)
            if res.get("status") == "success" and self.state_file.exists():
                write_json_atomic(
                    self.state_file,
                    {
                        "storage_mode": "json",
                        "rolled_back_run_id": run_id,
                        "rolled_back_at": datetime.now(timezone.utc).isoformat(),
                    },
                )
            return res
