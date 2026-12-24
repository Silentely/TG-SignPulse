"""
运维辅助 API：调度预览、备份状态、进程指标。
"""

from __future__ import annotations

import asyncio
import logging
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
)
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from backend.core.auth import get_current_user
from backend.core.config import get_settings
from backend.models.user import User
from backend.services.backup_archive import DEFAULT_BACKUP_PATHS
from backend.services.backup_operations import (
    BackupDownload,
    BackupDownloadTicket,
    BackupExportFailed,
    BackupNotFound,
    BackupRemoteError,
    WebDavListResponse,
    WebDavTestResponse,
    check_backup_webdav,
    claim_backup_download,
    export_backup,
    get_backup_status,
    list_backup_webdav_files,
    open_backup_webdav_stream,
)
from backend.services.backup_restore import (
    RestoreConflict,
    RestoreFailed,
    restore_archive,
)
from backend.services.ops_diagnostics import (
    AIDiagnoseTimeoutError,
    AINotConfiguredError,
    get_runtime_diagnostics,
    get_runtime_status,
    get_scheduled_jobs,
    run_ai_diagnose,
    run_health_audit,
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


BACKUP_ARCHIVE_PATHS = DEFAULT_BACKUP_PATHS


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


@router.get("/scheduled-jobs", response_model=ScheduledJobsResponse)
def list_scheduled_jobs(current_user: User = Depends(get_current_user)):
    """列出 APScheduler 中的待执行任务（下次运行时间），并附带当前实例调度角色与权威性。"""
    return ScheduledJobsResponse(**get_scheduled_jobs())


@router.get("/backup/status", response_model=BackupStatusResponse)
def backup_status(current_user: User = Depends(get_current_user)):
    """返回数据目录备份相关状态，便于面板提示运维。"""
    return BackupStatusResponse(
        **get_backup_status(Path(get_settings().resolve_base_dir()))
    )


@router.get("/backup/download/{token}")
async def download_prepared_backup(token: str):
    """通过一次性短时票据直接流式下载备份归档，避免浏览器整包缓冲进内存。"""
    try:
        entry = claim_backup_download(token)
    except BackupNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return _backup_file_response(entry, single_use=True)


def _backup_file_response(
    entry: BackupDownload, *, single_use: bool = False
) -> FileResponse:
    headers = {
        "Content-Disposition": f'attachment; filename="{entry.filename}"',
        "X-Backup-External-Paths": entry.external_paths,
    }
    if single_use:
        headers["Cache-Control"] = "no-store"
    return FileResponse(
        path=str(entry.archive_path),
        filename=entry.filename,
        media_type=entry.media_type,
        headers=headers,
        background=BackgroundTask(entry.cleanup),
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
    settings = get_settings()
    try:
        result = await export_backup(
            Path(settings.resolve_base_dir()),
            target=target,
            archive_format=format,
            delivery=delivery,
            password=password,
            default_encrypt=bool(getattr(settings, "secret_key", None)),
        )
    except BackupNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except BackupRemoteError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except BackupExportFailed as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    if isinstance(result, BackupDownload):
        return _backup_file_response(result)
    if isinstance(result, BackupDownloadTicket):
        return {
            "success": True,
            "mode": "download",
            "download_ticket": result.token,
            "download_url": f"/api/ops/backup/download/{result.token}",
            "filename": result.filename,
            "size_bytes": result.size_bytes,
            "external_paths": result.external_paths,
        }
    return result


@router.post("/backup/import")
async def import_backup_archive(
    file: UploadFile = File(...),
    password: Optional[str] = Form(None),
    current_user: User = Depends(get_current_user),
):
    """上传归档并恢复数据；在线恢复仅支持默认的单进程服务部署。"""
    from sqlalchemy.orm import object_session

    # Auth may hold a checked-out SQLite handle; release it after archive validation.
    def release_request_storage() -> None:
        auth_session = object_session(current_user)
        if auth_session is not None:
            auth_session.close()

    try:
        extracted_count = await restore_archive(
            data_dir=Path(get_settings().resolve_base_dir()),
            filename=file.filename,
            archive=file.file,
            password=password,
            release_request_storage=release_request_storage,
        )
    except RestoreConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RestoreFailed as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return {
        "success": True,
        "message": "备份归档解密与导入成功",
        "extracted_files": extracted_count,
    }


@router.post("/backup/webdav/test", response_model=WebDavTestResponse)
def test_webdav_backup(current_user: User = Depends(get_current_user)):
    """测试已保存的 WebDAV 配置连通性。"""
    return check_backup_webdav()


@router.get("/backup/webdav/files", response_model=WebDavListResponse)
def list_webdav_backup_files(current_user: User = Depends(get_current_user)):
    """列出已保存 WebDAV 配置下远端目录中的 .tar.gz 备份。"""
    return list_backup_webdav_files()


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
    try:
        filename, media_type, body = open_backup_webdav_stream(name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except BackupRemoteError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return StreamingResponse(
        body,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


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
    return RuntimeStatusResponse(
        **get_runtime_status(
            ready=bool(getattr(request.app.state, "ready", False)),
            start_time=getattr(request.app.state, "start_time", None),
            is_sqlite=get_settings().is_sqlite,
        )
    )


@router.get("/runtime-diagnostics")
async def runtime_diagnostics(
    request: Request,
    current_user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """读取进程内运行时诊断及持久化队列积压。"""
    runtime = getattr(request.app.state, "runtime", None)
    return await asyncio.to_thread(
        get_runtime_diagnostics,
        lifecycle=runtime.lifecycle.health_snapshot() if runtime is not None else None,
        telemetry=runtime.telemetry.snapshot() if runtime is not None else None,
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


class HealthAuditCheckOut(BaseModel):
    id: str
    category: str
    status: str = Field(..., description="ok / warn / error")
    title: str
    detail: str
    action_hint: str = ""


class HealthAuditResponse(BaseModel):
    score: int
    checks: List[HealthAuditCheckOut]


class AIDiagnoseRequest(BaseModel):
    account_name: Optional[str] = Field(None, max_length=128)
    task_name: Optional[str] = Field(None, max_length=128)
    log_excerpt: Optional[str] = Field(None, max_length=50000)
    question: Optional[str] = Field(None, max_length=2000)


class AIDiagnoseResponse(BaseModel):
    root_cause: str
    confidence: str
    suggestions: List[str] = Field(default_factory=list)
    sanitized_context_bytes: int


@router.get("/health-audit", response_model=HealthAuditResponse)
async def health_audit(current_user: User = Depends(get_current_user)):
    """全局只读一键体检。"""
    return HealthAuditResponse(**(await asyncio.to_thread(run_health_audit)))


@router.post("/ai-diagnose", response_model=AIDiagnoseResponse)
async def ai_diagnose(
    payload: AIDiagnoseRequest,
    current_user: User = Depends(get_current_user),
):
    """强脱敏只读 AI 排障：未配 AI 返回 400，上游超时返回 504，绝不改写任何配置。"""
    try:
        result = await run_ai_diagnose(
            account_name=payload.account_name,
            task_name=payload.task_name,
            log_excerpt=payload.log_excerpt,
            question=payload.question,
        )
    except AINotConfiguredError as exc:
        raise HTTPException(status_code=400, detail="AI_NOT_CONFIGURED") from exc
    except (AIDiagnoseTimeoutError, asyncio.TimeoutError, TimeoutError) as exc:
        raise HTTPException(status_code=504, detail="AI_DIAGNOSE_TIMEOUT") from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail="AI_DIAGNOSE_INVALID_CONFIG"
        ) from exc
    except Exception as exc:
        logger.warning("AI 排障调用失败 (%s)", type(exc).__name__)
        raise HTTPException(
            status_code=502, detail="AI_DIAGNOSE_UPSTREAM_FAILED"
        ) from exc
    return AIDiagnoseResponse(**result)
