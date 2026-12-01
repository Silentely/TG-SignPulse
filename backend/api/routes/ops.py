"""
运维辅助 API：调度预览、备份状态、进程指标。
"""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import shutil
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
    status,
)
from fastapi.responses import FileResponse
from filelock import FileLock, Timeout
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from backend.core.auth import get_current_user
from backend.core.config import get_settings
from backend.models.user import User
from backend.scheduler.instance_lock import has_scheduler_lock
from backend.services.backup_archive import DEFAULT_BACKUP_PATHS
from backend.services.backup_manifest import (
    build_backup_manifest,
    external_backup_paths,
)

logger = logging.getLogger("backend.ops")

router = APIRouter()


@router.get("/runbooks/diagnosis")
def runbook_diagnosis(
    account_name: str, task_name: str, current_user=Depends(get_current_user)
):
    from backend.services.ops_runbooks import get_runbook_diagnosis

    try:
        return get_runbook_diagnosis(account_name, task_name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/runbooks/action")
def runbook_action(payload: dict, current_user=Depends(get_current_user)):
    from backend.services.ops_runbooks import apply_runbook_action

    try:
        return apply_runbook_action(
            str(payload.get("action_id") or ""),
            account_name=str(payload.get("account_name") or ""),
            task_name=str(payload.get("task_name") or ""),
            dry_run=bool(payload.get("dry_run", True)),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class ScheduledJobOut(BaseModel):
    id: str
    name: str = ""
    next_run_time: Optional[str] = None
    trigger: str = ""
    kind: str = Field("other", description="sign / legacy_db / system / other")
    execution_mode: Optional[str] = None
    range_start: Optional[str] = None
    range_end: Optional[str] = None
    task_name: Optional[str] = None
    account_name: Optional[str] = None


class ScheduledJobsResponse(BaseModel):
    jobs: List[ScheduledJobOut]
    total: int
    timezone: str = ""
    scheduler_role: str = Field(
        "primary",
        description="当前响应实例的调度角色：primary / replica",
    )
    scheduler_lock_held: bool = Field(
        True,
        description="当前实例是否持有调度锁",
    )
    scheduler_initialized: bool = Field(
        True,
        description="本进程 APScheduler 是否已初始化",
    )
    authoritative: bool = Field(
        True,
        description="当前列表是否为持有调度锁主节点的权威调度视图",
    )
    visibility_state: str = Field(
        "authoritative",
        description="authoritative / replica_unavailable / uninitialized",
    )


class BackupStatusResponse(BaseModel):
    data_dir: str
    writable: bool
    size_bytes: int = 0
    size_human: str = ""
    entries: List[Dict[str, Any]] = Field(default_factory=list)
    recommended_paths: List[str] = Field(default_factory=list)
    notes: List[str] = Field(default_factory=list)
    restore_hint: str = ""
    webdav_configured: bool = False
    backup_target: str = "auto"
    auto_backup_enabled: bool = False
    local_auto_backups: List[Dict[str, Any]] = Field(default_factory=list)
    external_paths: List[str] = Field(default_factory=list)


# 完整备份包含的路径（不含初始密码文件，降低误传风险）
def _extract_webdav_proxy(cfg: Dict[str, Any]) -> Optional[str]:
    """从配置字典中提取 WebDAV 代理设置（优先 webdav_proxy，回退全局 global_proxy / proxy）。"""
    return (
        str(
            cfg.get("webdav_proxy") or cfg.get("global_proxy") or cfg.get("proxy") or ""
        ).strip()
        or None
    )


BACKUP_ARCHIVE_PATHS = DEFAULT_BACKUP_PATHS

_restore_maintenance = False
_active_restore_requests = 0


def restore_in_progress() -> bool:
    return _restore_maintenance


def _ensure_single_process_restore() -> None:
    """Online restore supports the default single-process server deployment."""
    for variable in ("WEB_CONCURRENCY", "UVICORN_WORKERS"):
        try:
            workers = int(os.getenv(variable, "1"))
        except ValueError:
            workers = 0
        if workers != 1:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Online restore requires a single server process; set WEB_CONCURRENCY and UVICORN_WORKERS to 1 and restart before restoring",
            )


def track_restore_request(delta: int) -> None:
    global _active_restore_requests
    _active_restore_requests += delta


async def _stop_restore_services() -> None:
    """Quiesce every in-process producer before replacing its backing files."""
    import backend.scheduler as jobs
    from backend.core.database import get_engine
    from backend.services.chatops_bot import get_chatops_worker
    from backend.services.keyword_monitor import get_keyword_monitor_service
    from backend.services.semantic.runtime import get_active_semantic_runtime
    from backend.services.sign_tasks import get_sign_task_service
    from tg_signer.core import client as clients
    from tg_signer.core.plugin_host import cleanup_all_worker_processes

    signs = get_sign_task_service()
    signs.begin_shutdown()
    if jobs.scheduler is not None and jobs.scheduler.running:
        jobs.scheduler.pause()
    await get_chatops_worker().stop()
    await get_keyword_monitor_service().stop()
    await signs.drain_background_runs(timeout=15)
    # APScheduler's interval jobs (keepalive, auto backup) also hold data handles.
    pending = set()
    if jobs.scheduler is not None:
        for executor in jobs.scheduler._executors.values():
            pending.update(getattr(executor, "_pending_futures", set()))
    if pending:
        await asyncio.wait_for(
            asyncio.gather(*pending, return_exceptions=True), timeout=30
        )
    semantic = get_active_semantic_runtime()
    if semantic is not None:
        await semantic.close()
    for key, client in list(clients._CLIENT_INSTANCES.items()):
        await clients._safe_close_client(client, timeout=5)
        clients.invalidate_cached_client(key)
        clients._CLIENT_INSTANCES.pop(key, None)
    cleanup_all_worker_processes()
    get_engine().dispose()


async def _start_restore_services() -> None:
    """Reopen storage and check local health before resuming producers."""
    from sqlalchemy import text

    import backend.scheduler as jobs
    from backend.core.database import get_engine
    from backend.services.chatops_bot import get_chatops_worker
    from backend.services.config import get_config_service
    from backend.services.keyword_monitor import get_keyword_monitor_service
    from backend.services.semantic.runtime import get_active_semantic_runtime
    from backend.services.sign_tasks import get_sign_task_service
    from backend.services.telegram import get_telegram_service

    engine = get_engine()
    engine.dispose()
    # A restored archive may contain an older schema. Apply the same metadata
    # creation and lightweight migrations used during normal startup before
    # reopening services that query the database.
    from backend.core.database import Base, run_migrations

    Base.metadata.create_all(bind=engine)
    run_migrations(engine)
    with engine.connect() as connection:
        connection.execute(text("SELECT 1"))
    get_config_service()._global_settings_cache().clear()
    get_sign_task_service().invalidate_tasks_cache()
    get_telegram_service()._accounts_cache = None
    semantic = get_active_semantic_runtime()
    if semantic is not None:
        semantic._generation = -1
        semantic.start_workers()
    await jobs.sync_jobs()
    if has_scheduler_lock():
        await get_keyword_monitor_service().restart_from_tasks()
        get_chatops_worker().start()
    else:
        logger.info(
            "Restore: replica node without scheduler lock; skipping keyword monitor and chatops start"
        )
    get_sign_task_service()._draining = False
    if jobs.scheduler is not None and jobs.scheduler.running:
        jobs.scheduler.resume()


def _can_rename_parent(data_dir: Path) -> bool:
    try:
        if os.path.ismount(str(data_dir)):
            return False
        if not os.access(str(data_dir.parent), os.W_OK):
            return False
        if (
            data_dir.exists()
            and data_dir.stat().st_dev != data_dir.parent.stat().st_dev
        ):
            return False
        return True
    except Exception:
        return False


def _swap_dir_contents(
    src: Path, dst: Path, exclude_names: set[str] | None = None
) -> None:
    """Move all items from src into dst, creating dst if needed."""
    exclude = exclude_names or set()
    dst.mkdir(parents=True, exist_ok=True)
    items = list(src.iterdir())
    for item in items:
        if item.name in exclude:
            continue
        target = dst / item.name
        if target.exists():
            if target.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink()
        shutil.move(str(item), str(target))


async def _activate_staged_restore(data_dir: Path, staging_dir: Path) -> None:
    global _restore_maintenance
    _ensure_single_process_restore()
    use_parent = _can_rename_parent(data_dir)
    parent_dir = data_dir.parent if use_parent else data_dir
    old = parent_dir / f".{data_dir.name}.restore-old-{uuid.uuid4().hex}"
    failed = parent_dir / f".{data_dir.name}.restore-failed-{uuid.uuid4().hex}"
    moved_old = False
    moved_new = False
    healthy = True
    _restore_maintenance = True
    try:
        # The restoring request itself occupies one slot; let existing API work finish.
        deadline = asyncio.get_running_loop().time() + 30
        while _active_restore_requests > 1:
            if asyncio.get_running_loop().time() >= deadline:
                raise RuntimeError(
                    "Timed out waiting for active requests before restore"
                )
            await asyncio.sleep(0.05)
        healthy = False
        await _stop_restore_services()
        if use_parent:
            data_dir.rename(old)
            moved_old = True
            moved_new = True
            staging_dir.rename(data_dir)
        else:
            old.mkdir(parents=True, exist_ok=True)
            exclude = {old.name, failed.name, staging_dir.name, ".restore.lock"}
            moved_old = True
            _swap_dir_contents(data_dir, old, exclude_names=exclude)
            moved_new = True
            _swap_dir_contents(staging_dir, data_dir)
        await _start_restore_services()
        healthy = True
    except BaseException:
        if moved_old:
            # Stop any services that partially reopened against the new directory.
            await _stop_restore_services()
            if use_parent:
                if data_dir.exists():
                    data_dir.rename(failed)
                old.rename(data_dir)
            else:
                exclude = {old.name, failed.name, staging_dir.name, ".restore.lock"}
                if moved_new:
                    _swap_dir_contents(data_dir, failed, exclude_names=exclude)
                if old.exists():
                    _swap_dir_contents(old, data_dir)
                    shutil.rmtree(old, ignore_errors=True)
        if not healthy:
            await _start_restore_services()
            healthy = True
        raise
    else:
        shutil.rmtree(old, ignore_errors=True)
        if not use_parent and staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)
    finally:
        # If rollback itself fails, retain both directories and keep maintenance on.
        if healthy:
            _restore_maintenance = False


BACKUP_STATUS_PATHS = (
    "db.sqlite",
    "sessions",
    ".signer",
    ".global_settings.json",
    ".openai_config.json",
    ".telegram_api.json",
)


class MemoryStatsResponse(BaseModel):
    available: bool
    stats: Dict[str, Any] = Field(default_factory=dict)


class NotificationReconcileRequest(BaseModel):
    channel: str = Field(..., min_length=1, max_length=64)
    confirmed_not_delivered: bool = False
    confirmed_delivered: bool = False


@router.get("/notifications/outbox")
def list_notification_outbox(
    limit: int = Query(100, ge=1, le=1000),
    current_user: User = Depends(get_current_user),
):
    from backend.services.notification_outbox import NotificationOutbox

    return {"records": NotificationOutbox().list_records(limit=limit)}


@router.post("/notifications/outbox/{notification_id}/reconcile")
def reconcile_notification_outbox(
    notification_id: str,
    payload: NotificationReconcileRequest,
    current_user: User = Depends(get_current_user),
):
    from backend.services.notification_outbox import NotificationOutbox

    try:
        NotificationOutbox().reconcile_notification(
            notification_id,
            payload.channel,
            confirmed_not_delivered=payload.confirmed_not_delivered,
            confirmed_delivered=payload.confirmed_delivered,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="NOTIFICATION_NOT_FOUND") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "success": True,
        "notification_id": notification_id,
        "channel": payload.channel,
    }


def _human_size(num: int) -> str:
    if num is None or num < 0:
        return "0 B"
    value = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{num} B"


def _dir_size(path: Path) -> int:
    total = 0
    if not path.exists():
        return 0
    if path.is_file():
        return path.stat().st_size
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:
                continue
    return total


# backup/status 的 total 全量扫盘缓存：os.walk 整目录含全部会话与备份包，
# 每次请求重扫开销大；短 TTL 足以反映备份增减
_DIR_SIZE_CACHE_TTL_SECONDS = 60.0
_dir_size_cache: Dict[str, tuple[float, int]] = {}
_dir_size_lock = threading.Lock()


def _dir_size_cached(path: Path) -> int:
    key = str(path)
    now = time.monotonic()
    with _dir_size_lock:
        cached = _dir_size_cache.get(key)
        if cached is not None and now - cached[0] < _DIR_SIZE_CACHE_TTL_SECONDS:
            return cached[1]
    size = _dir_size(path)
    with _dir_size_lock:
        _dir_size_cache[key] = (now, size)
    return size


@router.get("/scheduled-jobs", response_model=ScheduledJobsResponse)
def list_scheduled_jobs(current_user: User = Depends(get_current_user)):
    """列出 APScheduler 中的待执行任务（下次运行时间），并附带当前实例调度角色与权威性。"""
    from backend.scheduler import scheduler
    from backend.scheduler.instance_lock import has_scheduler_lock

    lock_held = has_scheduler_lock()
    role = "primary" if lock_held else "replica"

    if scheduler is None:
        return ScheduledJobsResponse(
            jobs=[],
            total=0,
            timezone="",
            scheduler_role=role,
            scheduler_lock_held=lock_held,
            scheduler_initialized=False,
            authoritative=False,
            visibility_state="uninitialized",
        )

    tz = str(getattr(scheduler, "timezone", "") or "")
    if not lock_held:
        return ScheduledJobsResponse(
            jobs=[],
            total=0,
            timezone=tz,
            scheduler_role="replica",
            scheduler_lock_held=False,
            scheduler_initialized=True,
            authoritative=False,
            visibility_state="replica_unavailable",
        )

    task_map: Dict[Any, Dict[str, Any]] = {}
    try:
        from backend.services.sign_tasks import get_sign_task_service

        for t in get_sign_task_service().list_tasks():
            acc = str(t.get("account_name") or "")
            nm = str(t.get("name") or "")
            if nm:
                if acc:
                    task_map[(acc, nm)] = t
                    task_map[f"sign-{acc}-{nm}"] = t
    except Exception as exc:
        logger.debug("预拉取签到任务配置失败: %s", exc)

    jobs_out: List[ScheduledJobOut] = []
    for job in scheduler.get_jobs():
        jid = str(job.id or "")
        if jid.startswith("sign-"):
            kind = "sign"
        elif jid.startswith("db-"):
            kind = "legacy_db"
        elif jid.startswith("system-"):
            kind = "system"
        else:
            kind = "other"
        next_run = job.next_run_time
        next_iso = None
        if next_run is not None:
            try:
                if next_run.tzinfo is None:
                    next_iso = next_run.replace(tzinfo=timezone.utc).isoformat()
                else:
                    next_iso = next_run.isoformat()
            except Exception:
                next_iso = str(next_run)

        execution_mode = None
        range_start = None
        range_end = None
        task_name = None
        account_name = None

        if kind == "sign":
            if getattr(job, "args", None) and len(job.args) >= 2:
                account_name = str(job.args[0])
                task_name = str(job.args[1])
            task_info = task_map.get((account_name, task_name)) or task_map.get(jid)
            if task_info:
                execution_mode = task_info.get("execution_mode") or "fixed"
                range_start = task_info.get("range_start")
                range_end = task_info.get("range_end")
                if not task_name:
                    task_name = task_info.get("name")
                if not account_name:
                    account_name = task_info.get("account_name")

        jobs_out.append(
            ScheduledJobOut(
                id=jid,
                name=str(getattr(job, "name", None) or jid),
                next_run_time=next_iso,
                trigger=str(job.trigger) if job.trigger is not None else "",
                kind=kind,
                execution_mode=execution_mode,
                range_start=range_start,
                range_end=range_end,
                task_name=task_name,
                account_name=account_name,
            )
        )

    jobs_out.sort(key=lambda j: j.next_run_time or "9999")
    return ScheduledJobsResponse(
        jobs=jobs_out,
        total=len(jobs_out),
        timezone=tz,
        scheduler_role="primary",
        scheduler_lock_held=True,
        scheduler_initialized=True,
        authoritative=True,
        visibility_state="authoritative",
    )


@router.get("/backup/status", response_model=BackupStatusResponse)
def backup_status(current_user: User = Depends(get_current_user)):
    """返回数据目录备份相关状态，便于面板提示运维。"""
    from backend.services.config import get_config_service
    from backend.utils.storage import is_writable_dir

    settings = get_settings()
    data_dir = Path(settings.resolve_base_dir())
    recommended = [entry.relative_path for entry in build_backup_manifest(data_dir)]
    entries: List[Dict[str, Any]] = []
    total = 0
    for rel in recommended:
        p = data_dir / rel
        size = _dir_size(p) if p.exists() else 0
        total += size
        entries.append(
            {
                "path": rel,
                "exists": p.exists(),
                "size_bytes": size,
                "size_human": _human_size(size),
            }
        )
    try:
        total = max(total, _dir_size_cached(data_dir))
    except Exception as exc:
        logger.debug("计算数据目录大小失败: %s", exc)

    cfg = get_config_service().get_global_settings()
    webdav_configured = bool((cfg.get("webdav_url") or "").strip())
    auto_backup_enabled = bool(cfg.get("auto_backup_enabled"))

    local_auto: List[Dict[str, Any]] = []
    backup_dir = data_dir / "backups"
    if backup_dir.is_dir():
        # glob 到 stat 之间文件可能被并发清理（prune/上传后删副本）：
        # 先带容错收集 (mtime, path)，避免 FileNotFoundError 使整个接口 500
        stat_entries: List[tuple[float, Path]] = []
        for p in [
            f
            for f in backup_dir.glob("auto-*.*")
            if f.name.endswith((".tar.gz", ".spbak"))
        ]:
            try:
                stat_entries.append((p.stat().st_mtime, p))
            except OSError:
                continue
        files = [
            p for _, p in sorted(stat_entries, key=lambda item: item[0], reverse=True)
        ][:5]
        for f in files:
            try:
                st = f.stat()
                local_auto.append(
                    {
                        "name": f.name,
                        "size_bytes": st.st_size,
                        "size_human": _human_size(st.st_size),
                        "mtime": datetime.fromtimestamp(
                            st.st_mtime, tz=timezone.utc
                        ).isoformat(),
                    }
                )
            except OSError:
                continue

    raw_target = str(cfg.get("backup_target") or "auto").strip().lower()
    normalized_target = raw_target if raw_target in {"auto", "webdav"} else "auto"

    return BackupStatusResponse(
        data_dir=str(data_dir),
        writable=is_writable_dir(data_dir),
        size_bytes=total,
        size_human=_human_size(total),
        entries=entries,
        recommended_paths=recommended,
        notes=[
            "完整备份含数据库、会话与 .signer（任务配置与历史），敏感请妥善保管。",
            "JSON 配置导出不含会话；二者用途不同，勿混用。",
            "不含 .admin_bootstrap_password（避免初始密码随备份传播）。",
            "自动备份在 WebDAV 上传成功后会删除本地副本；失败或未配置时保留本地文件。",
            "备份落点支持 WebDAV 远端备份与本地直接导出。",
        ],
        restore_hint=(
            "恢复：停止服务 → 解压 tar.gz 到 APP_DATA_DIR 覆盖对应路径 → 重启。"
            "详见文档运维手册。"
        ),
        webdav_configured=webdav_configured,
        backup_target=normalized_target,
        auto_backup_enabled=auto_backup_enabled,
        local_auto_backups=local_auto,
        external_paths=external_backup_paths(data_dir),
    )


@dataclass
class _PreparedBackupDownload:
    tmp_dir: Path
    archive_path: Path
    filename: str
    media_type: str
    external_paths: str
    expires_at: float


_BACKUP_DOWNLOAD_TTL_SECONDS = 120.0
_MAX_PENDING_BACKUP_DOWNLOADS = 16
_backup_downloads_lock = threading.Lock()
_backup_downloads: Dict[str, _PreparedBackupDownload] = {}


def _prune_expired_backup_downloads(now: Optional[float] = None) -> None:
    cutoff = time.monotonic() if now is None else now
    expired: List[Path] = []
    with _backup_downloads_lock:
        for token, entry in list(_backup_downloads.items()):
            if entry.expires_at <= cutoff:
                _backup_downloads.pop(token, None)
                expired.append(entry.tmp_dir)
    for tmp_dir in expired:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _register_backup_download(
    *,
    tmp_dir: Path,
    archive_path: Path,
    filename: str,
    media_type: str,
    external_paths: str,
    ttl_seconds: float = _BACKUP_DOWNLOAD_TTL_SECONDS,
) -> str:
    _prune_expired_backup_downloads()
    token = secrets.token_urlsafe(32)
    entry = _PreparedBackupDownload(
        tmp_dir=tmp_dir,
        archive_path=archive_path,
        filename=filename,
        media_type=media_type,
        external_paths=external_paths,
        expires_at=time.monotonic() + ttl_seconds,
    )
    evicted: List[Path] = []
    with _backup_downloads_lock:
        while len(_backup_downloads) >= _MAX_PENDING_BACKUP_DOWNLOADS:
            oldest_token = next(iter(_backup_downloads))
            oldest = _backup_downloads.pop(oldest_token)
            evicted.append(oldest.tmp_dir)
        _backup_downloads[token] = entry
    for old_dir in evicted:
        shutil.rmtree(old_dir, ignore_errors=True)

    timer = threading.Timer(ttl_seconds, _prune_expired_backup_downloads)
    timer.daemon = True
    timer.start()
    return token


@router.get("/backup/download/{token}")
async def download_prepared_backup(token: str):
    """通过一次性短时票据直接流式下载备份归档，避免浏览器整包缓冲进内存。"""
    _prune_expired_backup_downloads()
    with _backup_downloads_lock:
        entry = _backup_downloads.pop(token, None)
    if entry is None or entry.expires_at <= time.monotonic():
        if entry is not None:
            shutil.rmtree(entry.tmp_dir, ignore_errors=True)
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="备份下载票据无效或已过期，请重新导出",
        )
    if not entry.archive_path.exists():
        shutil.rmtree(entry.tmp_dir, ignore_errors=True)
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="备份文件已不存在，请重新导出",
        )

    def _cleanup() -> None:
        shutil.rmtree(entry.tmp_dir, ignore_errors=True)

    return FileResponse(
        path=str(entry.archive_path),
        filename=entry.filename,
        media_type=entry.media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{entry.filename}"',
            "Cache-Control": "no-store",
            "X-Backup-External-Paths": entry.external_paths,
        },
        background=BackgroundTask(_cleanup),
    )


@router.post("/backup/export")
async def export_backup_archive(
    target: Optional[str] = Query(None, description="webdav / download"),
    format: Optional[str] = Query(
        None, description="备份格式: spbak (默认加密) 或 tar.gz"
    ),
    delivery: Optional[str] = Query(
        None, description="本地下载交付方式: stream (默认) 或 ticket (一次性流式票据)"
    ),
    password: Optional[str] = Form(
        None, description="可选的用户自定义备份加密密码（不得放入 URL）"
    ),
    current_user: User = Depends(get_current_user),
):
    """
    打包 data 目录关键路径为 tar.gz 并上传到 WebDAV 或下载到本地。

    若指定 target="download" 或 WebDAV 未配置，直接流式下载到浏览器。
    若指定 target="webdav" 或 target 未指定且 WebDAV 已配置，上传至 WebDAV 服务端。
    """
    from backend.services.backup_archive import create_backup_tarball
    from backend.services.config import get_config_service
    from backend.services.webdav_client import upload_file_to_webdav

    settings = get_settings()
    data_dir = Path(settings.resolve_base_dir())
    if not data_dir.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="数据目录不存在",
        )

    cfg = get_config_service().get_global_settings()
    if target is not None:
        req_target = str(target).strip().lower()
        if req_target not in {"auto", "webdav", "download"}:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="无效的备份目标，仅支持 auto、webdav、download",
            )
    else:
        configured = str(cfg.get("backup_target") or "auto").strip().lower()
        req_target = configured if configured in {"auto", "webdav"} else "auto"

    webdav_url = (cfg.get("webdav_url") or "").strip()
    webdav_user = str(cfg.get("webdav_username") or "").strip()
    webdav_password = str(cfg.get("webdav_password") or "")
    webdav_remote = (
        str(cfg.get("webdav_remote_dir") or "tg-signpulse-backups").strip()
        or "tg-signpulse-backups"
    )

    if req_target == "webdav":
        if not webdav_url:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="备份目标为 WebDAV，但 WebDAV 服务地址未配置",
            )
        do_webdav = True
    elif req_target == "download":
        do_webdav = False
    else:  # auto
        do_webdav = bool(webdav_url)

    if do_webdav:
        if not webdav_user:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="WebDAV 用户名未配置，请先保存用户名",
            )
        if not webdav_password.strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="WebDAV 密码未配置，请先填写并保存密码",
            )

    req_format = format.strip().lower() if isinstance(format, str) else ""
    if req_format and req_format not in {"spbak", "tar.gz"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="无效的备份格式，仅支持 spbak 或 tar.gz",
        )

    req_password = password if isinstance(password, str) else None
    secret_key = getattr(settings, "secret_key", None)
    use_spbak = (req_format == "spbak") or (
        not req_format and bool(secret_key or req_password)
    )
    if req_format == "tar.gz":
        use_spbak = False

    ext = "spbak" if use_spbak else "tar.gz"
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    tmp_dir = Path(tempfile.mkdtemp(prefix="tg-signpulse-backup-"))
    archive_path = tmp_dir / f"tg-signpulse-backup-{ts}.{ext}"

    tar_kwargs = {}
    if req_password:
        tar_kwargs["password"] = req_password
    if req_format == "tar.gz":
        tar_kwargs["encrypt"] = False
    elif req_format == "spbak":
        tar_kwargs["encrypt"] = True

    try:
        backup_paths = tuple(
            entry.relative_path for entry in build_backup_manifest(data_dir)
        )
        await asyncio.to_thread(
            create_backup_tarball,
            data_dir,
            archive_path,
            backup_paths,
            **tar_kwargs,
        )
        if not archive_path.exists() or archive_path.stat().st_size == 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="没有可备份的文件",
            )

        if do_webdav:
            try:
                wd_proxy = _extract_webdav_proxy(cfg)
                skip_ssl = bool(cfg.get("webdav_skip_ssl_verify"))
                result = await asyncio.to_thread(
                    upload_file_to_webdav,
                    base_url=webdav_url,
                    username=webdav_user,
                    password=webdav_password,
                    remote_dir=webdav_remote,
                    local_path=archive_path,
                    proxy=wd_proxy,
                    skip_ssl_verify=skip_ssl,
                    allow_private=bool(cfg.get("webdav_allow_private")),
                )
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=str(exc),
                ) from exc
            except Exception as exc:
                logger.exception("WebDAV 上传失败")
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail=f"WebDAV 上传失败: {exc}",
                ) from exc
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            return {
                "success": True,
                "mode": "webdav",
                "message": "备份已上传到 WebDAV",
                "remote_url": result.get("remote_url"),
                "filename": result.get("filename"),
                "size_bytes": result.get("size_bytes"),
                "external_paths": external_backup_paths(data_dir),
            }

        # 回退为本地下载
        media_type = "application/octet-stream" if use_spbak else "application/gzip"
        external_paths_list = external_backup_paths(data_dir)
        external_paths_hdr = ",".join(external_paths_list)

        req_delivery = (
            delivery.strip().lower() if isinstance(delivery, str) else "stream"
        )
        if req_delivery == "ticket":
            token = _register_backup_download(
                tmp_dir=tmp_dir,
                archive_path=archive_path,
                filename=archive_path.name,
                media_type=media_type,
                external_paths=external_paths_hdr,
            )
            return {
                "success": True,
                "mode": "download",
                "download_ticket": token,
                "download_url": f"/api/ops/backup/download/{token}",
                "filename": archive_path.name,
                "size_bytes": archive_path.stat().st_size,
                "external_paths": external_paths_list,
            }

        def _cleanup() -> None:
            shutil.rmtree(tmp_dir, ignore_errors=True)

        return FileResponse(
            path=str(archive_path),
            filename=archive_path.name,
            media_type=media_type,
            headers={
                "Content-Disposition": f'attachment; filename="{archive_path.name}"',
                "X-Backup-External-Paths": external_paths_hdr,
            },
            background=BackgroundTask(_cleanup),
        )
    except HTTPException:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    except ValueError as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except Exception as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        logger.exception("导出备份失败")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"导出备份失败: {exc}",
        ) from exc


@router.post("/backup/import")
async def import_backup_archive(
    file: UploadFile = File(...),
    password: Optional[str] = Form(None),
    current_user: User = Depends(get_current_user),
):
    """上传归档并恢复数据；在线恢复仅支持默认的单进程服务部署。"""
    _ensure_single_process_restore()
    from backend.services.backup_archive import extract_backup_archive
    from backend.services.backup_crypto import (
        MAX_EXTRACT_BYTES,
        BackupDecryptionError,
    )

    settings = get_settings()
    data_dir = Path(settings.resolve_base_dir())
    if not data_dir.exists():
        data_dir.mkdir(parents=True, exist_ok=True)

    filename = (file.filename or "").strip()
    if not (filename.endswith(".spbak") or filename.endswith(".tar.gz")):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="仅支持导入 .spbak 或 .tar.gz 格式的备份归档",
        )

    tmp_dir = Path(tempfile.mkdtemp(prefix="tg-signpulse-restore-"))
    tmp_file = tmp_dir / "upload_archive"
    staging_parent = data_dir.parent if _can_rename_parent(data_dir) else data_dir
    staging_dir = Path(
        tempfile.mkdtemp(
            prefix=f".{data_dir.name}.restore-staging-", dir=staging_parent
        )
    )
    switched = False
    try:
        total_bytes = 0
        with tmp_file.open("wb") as output:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > MAX_EXTRACT_BYTES:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"备份文件大小超出限制 ({MAX_EXTRACT_BYTES} 字节)",
                    )
                output.write(chunk)

        if total_bytes == 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="上传的文件为空",
            )

        extracted_count = await asyncio.to_thread(
            extract_backup_archive,
            tmp_file,
            staging_dir,
            password=password,
        )
        if extracted_count == 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="备份归档未包含任何可恢复的文件，已取消导入以避免清空现有数据",
            )

        from backend.services.backup_manifest import validate_backup_manifest

        await asyncio.to_thread(validate_backup_manifest, tmp_file, staging_dir)

        # Authentication's dependency may still own a checked-out SQLite handle.
        # Release it before disposing pools and renaming its backing directory.
        from sqlalchemy.orm import object_session

        auth_session = object_session(current_user)
        if auth_session is not None:
            auth_session.close()

        lock_path = (
            data_dir.parent / f".{data_dir.name}.restore.lock"
            if os.access(str(data_dir.parent), os.W_OK)
            else data_dir / ".restore.lock"
        )
        restore_lock = FileLock(str(lock_path))
        try:
            restore_lock.acquire(timeout=0)
            try:
                await _activate_staged_restore(data_dir, staging_dir)
                switched = True
            finally:
                restore_lock.release()
        except Timeout as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="已有其他备份恢复操作正在进行，请稍后重试",
            ) from exc
        return {
            "success": True,
            "message": "备份归档解密与导入成功",
            "extracted_files": extracted_count,
        }
    except BackupDecryptionError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"备份解密失败: {exc}",
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except Exception as exc:
        # 记录完整异常供排查，但不把内部细节回传给客户端
        logger.exception("导入备份归档失败")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="备份归档导入失败，请查看服务端日志",
        ) from exc
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        if not switched:
            shutil.rmtree(staging_dir, ignore_errors=True)


class WebDavTestResponse(BaseModel):
    success: bool
    message: str
    status_code: Optional[int] = None


@router.post("/backup/webdav/test", response_model=WebDavTestResponse)
def test_webdav_backup(current_user: User = Depends(get_current_user)):
    """测试已保存的 WebDAV 配置连通性。"""
    from backend.services.config import get_config_service
    from backend.services.webdav_client import check_webdav_connection

    cfg = get_config_service().get_global_settings()
    try:
        wd_proxy = _extract_webdav_proxy(cfg)
        skip_ssl = bool(cfg.get("webdav_skip_ssl_verify"))
        result = check_webdav_connection(
            base_url=str(cfg.get("webdav_url") or ""),
            username=str(cfg.get("webdav_username") or ""),
            password=str(cfg.get("webdav_password") or ""),
            remote_dir=str(cfg.get("webdav_remote_dir") or "tg-signpulse-backups"),
            proxy=wd_proxy,
            skip_ssl_verify=skip_ssl,
            allow_private=bool(cfg.get("webdav_allow_private")),
        )
        return WebDavTestResponse(**result)
    except ValueError as exc:
        return WebDavTestResponse(success=False, message=str(exc))
    except Exception as exc:
        logger.exception("WebDAV 测试失败")
        return WebDavTestResponse(success=False, message=f"测试失败: {exc}")


class WebDavFileEntry(BaseModel):
    name: str
    href: str = ""
    size_bytes: Optional[int] = None
    mtime: Optional[str] = None


class WebDavListResponse(BaseModel):
    success: bool
    files: List[WebDavFileEntry] = Field(default_factory=list)
    message: str = ""
    status_code: Optional[int] = None


@router.get("/backup/webdav/files", response_model=WebDavListResponse)
def list_webdav_backup_files(current_user: User = Depends(get_current_user)):
    """列出已保存 WebDAV 配置下远端目录中的 .tar.gz 备份。"""
    from backend.services.config import get_config_service
    from backend.services.webdav_client import list_webdav_files

    cfg = get_config_service().get_global_settings()
    url = (cfg.get("webdav_url") or "").strip()
    if not url:
        return WebDavListResponse(
            success=False,
            message="未配置 WebDAV URL",
        )
    try:
        wd_proxy = _extract_webdav_proxy(cfg)
        skip_ssl = bool(cfg.get("webdav_skip_ssl_verify"))
        result = list_webdav_files(
            base_url=url,
            username=str(cfg.get("webdav_username") or ""),
            password=str(cfg.get("webdav_password") or ""),
            remote_dir=str(cfg.get("webdav_remote_dir") or "tg-signpulse-backups"),
            name_suffixes=(".tar.gz", ".spbak"),
            limit=20,
            proxy=wd_proxy,
            skip_ssl_verify=skip_ssl,
            allow_private=bool(cfg.get("webdav_allow_private")),
        )
        files = [WebDavFileEntry(**f) for f in (result.get("files") or [])]
        return WebDavListResponse(
            success=bool(result.get("success")),
            files=files,
            message=str(result.get("message") or ""),
            status_code=result.get("status_code"),
        )
    except ValueError as exc:
        return WebDavListResponse(success=False, message=str(exc))
    except Exception as exc:
        logger.exception("WebDAV 列表失败")
        return WebDavListResponse(success=False, message=f"列表失败: {exc}")


@router.get("/backup/webdav/download")
def download_webdav_backup_file(
    name: str,
    current_user: User = Depends(get_current_user),
):
    """
    从已配置 WebDAV 流式下载指定备份包到浏览器。

    仅允许安全的 .tar.gz 文件名；不整包落盘到服务端临时目录。
    不直接解压恢复（恢复请离线覆盖 data/）。
    """
    from fastapi.responses import StreamingResponse

    from backend.services.config import get_config_service
    from backend.services.webdav_client import (
        iter_webdav_file,
        validate_backup_filename,
    )

    try:
        safe_name = validate_backup_filename(name)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    cfg = get_config_service().get_global_settings()
    url = (cfg.get("webdav_url") or "").strip()
    if not url:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="未配置 WebDAV URL",
        )

    try:
        # 先拉取首块以尽早失败；再拼接剩余流
        wd_proxy = _extract_webdav_proxy(cfg)
        skip_ssl = bool(cfg.get("webdav_skip_ssl_verify"))
        stream = iter_webdav_file(
            base_url=url,
            username=str(cfg.get("webdav_username") or ""),
            password=str(cfg.get("webdav_password") or ""),
            remote_dir=str(cfg.get("webdav_remote_dir") or "tg-signpulse-backups"),
            filename=safe_name,
            proxy=wd_proxy,
            skip_ssl_verify=skip_ssl,
            allow_private=bool(cfg.get("webdav_allow_private")),
        )
        first = next(stream)

        def _body():
            yield first
            yield from stream

        media_type = (
            "application/octet-stream"
            if safe_name.endswith(".spbak")
            else "application/gzip"
        )
        return StreamingResponse(
            _body(),
            media_type=media_type,
            headers={
                "Content-Disposition": f'attachment; filename="{safe_name}"',
            },
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except StopIteration:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="WebDAV 下载结果为空",
        ) from None
    except Exception as exc:
        logger.exception("WebDAV 下载失败")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"WebDAV 下载失败: {exc}",
        ) from exc


@router.get("/memory", response_model=MemoryStatsResponse)
def memory_stats(
    request: Request,
    current_user: User = Depends(get_current_user),
):
    """返回内存监控统计（若已启动）。"""
    try:
        monitor = getattr(request.app.state, "memory_monitor", None)
        if monitor is None:
            return MemoryStatsResponse(available=False, stats={})
        return MemoryStatsResponse(available=True, stats=monitor.get_stats())
    except Exception as exc:
        logger.debug("读取内存统计失败: %s", exc)
        return MemoryStatsResponse(available=False, stats={"error": str(exc)})


class RuntimeStatusResponse(BaseModel):
    ready: bool
    scheduler_lock_held: bool = False
    scheduler_role: str = "replica"
    legacy_tasks_writable: bool = False
    legacy_tasks_removed: bool = True
    database_is_sqlite: bool = True
    monitor_shard: str = ""
    monitor_allowlist: str = ""
    uptime_seconds: int = 0
    execution_engine: str = "v4"
    execution_engine_name: str = "PulseFlow (v4)"
    execution_engine_source: str = "default"


@router.get("/runtime-status", response_model=RuntimeStatusResponse)
def runtime_status(
    request: Request,
    current_user: User = Depends(get_current_user),
):
    """面板/运维用运行时摘要（需登录）。"""
    settings = get_settings()
    lock_held = has_scheduler_lock()
    start_time = getattr(request.app.state, "start_time", None)
    uptime_seconds = int(time.time() - start_time) if start_time else 0

    from backend.services.config import get_config_service
    from tg_signer.core.flow_routing import resolve_execution_engine

    global_settings = get_config_service().get_global_settings()
    eng_code, eng_name, eng_src = resolve_execution_engine(
        None, global_engine=global_settings.get("execution_engine")
    )

    return RuntimeStatusResponse(
        ready=bool(getattr(request.app.state, "ready", False)),
        scheduler_lock_held=lock_held,
        scheduler_role="primary" if lock_held else "replica",
        legacy_tasks_writable=False,
        legacy_tasks_removed=True,
        database_is_sqlite=settings.is_sqlite,
        monitor_shard=os.getenv("APP_MONITOR_SHARD", "") or "",
        monitor_allowlist=os.getenv("APP_MONITOR_ACCOUNT_ALLOWLIST", "") or "",
        uptime_seconds=uptime_seconds,
        execution_engine=eng_code,
        execution_engine_name=eng_name,
        execution_engine_source=eng_src,
    )


class VersionInfoResponse(BaseModel):
    version: str
    git_sha: str = ""
    git_branch: str = ""
    build_time: str = ""
    app_name: str = ""
    os_platform: str = ""
    python: str = ""
    update_check_enabled: bool = True


class UpdateCheckInfo(BaseModel):
    enabled: bool
    latest_version: Optional[str] = None
    latest_url: Optional[str] = None
    update_available: bool = False
    checked_at: Optional[str] = None
    error: Optional[str] = None
    source: str = "github_releases"
    cached: bool = False


class VersionCheckResponse(VersionInfoResponse):
    update_check: UpdateCheckInfo


@router.get("/version", response_model=VersionInfoResponse)
def get_version(current_user: User = Depends(get_current_user)):
    """返回本地版本与构建元数据（无外网请求）。"""
    from backend.utils.version_info import get_local_version_info

    return VersionInfoResponse(**get_local_version_info())


@router.post("/version/check", response_model=VersionCheckResponse)
def check_version(
    force: bool = False,
    current_user: User = Depends(get_current_user),
):
    """本地版本 + 可选远程更新检查。

    force=true 时跳过服务端缓存。远程失败 soft-fail，HTTP 仍 200。
    """
    from backend.utils.version_info import (
        check_remote_update,
        get_local_version_info,
    )

    local = get_local_version_info()
    remote = check_remote_update(force=force)
    return VersionCheckResponse(
        **local,
        update_check=UpdateCheckInfo(**remote),
    )


class DailyTrendItem(BaseModel):
    date: str
    total: int
    success: int
    failed: int
    success_rate: float


class TrendsResponse(BaseModel):
    days: int
    total_runs: int
    total_success: int
    total_failed: int
    overall_success_rate: float
    trends: List[DailyTrendItem]
    categories: Dict[str, int]


@router.get("/trends", response_model=TrendsResponse)
def get_trends(
    days: int = 7,
    current_user: User = Depends(get_current_user),
):
    """获取最近 N 天的签到历史趋势与成功率指标。"""
    from backend.services.sign_tasks import SignTaskService

    service = SignTaskService()
    return service.get_history_trends(days=days)
