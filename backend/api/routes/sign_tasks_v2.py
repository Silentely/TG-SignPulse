"""
Clean sign-task routes with shared multi-account task support.
"""

from __future__ import annotations

import asyncio  # noqa: F401  # 保留模块级符号以兼容既有路由测试对 asyncio 的 patch
import logging
from datetime import date, datetime
from typing import Any, Dict, List, Literal, Optional

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Query,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field, validator

from backend.core.auth import get_current_user
from backend.scheduler import sign_task_calendar_timezone
from backend.schemas.sign_task import ActiveRunSummary, SignTaskOut
from backend.services.sign_task_calendar import (
    DayStatus,
    RunStatus,
    build_sign_task_calendar,
)
from backend.services.sign_task_chat_avatar import get_cached_chat_avatar
from backend.services.sign_task_chats import validate_chat_id
from backend.services.sign_task_crud import TaskAlreadyExists
from backend.services.sign_task_flow_preview import compile_flow_preview
from backend.services.sign_task_group import lookup_task_target
from backend.services.sign_task_target import (
    TargetResolutionError,
    resolve_sign_task_target,
)
from backend.services.sign_tasks import get_sign_task_service
from backend.services.stream_tickets import (
    PURPOSE_TASK_RUN_WS,
    get_stream_ticket_store,
)
from backend.services.task_config_io import TaskConfigConflict
from backend.utils.names import validate_storage_name
from backend.utils.time import utc_now
from tg_signer.config import ResolvedTaskTarget, WorkflowConfigError

router = APIRouter()

_sync_logger = logging.getLogger("backend.sign_tasks_api")


async def _safe_background_sync() -> None:
    """后台执行调度同步和监控重启，捕获异常避免静默丢失。"""
    from backend.services.sync_helpers import sync_jobs_and_restart_monitors

    await sync_jobs_and_restart_monitors(context="任务变更")


def _model_dump(model: BaseModel, **kwargs) -> Dict[str, Any]:
    from backend.core.pydantic_compat import model_dump

    return model_dump(model, **kwargs)


def _resolve_effective_account(account_name: Optional[str]) -> Optional[str]:
    """空字符串/通配符归一化为 None（聚合模式），供任务查询/日志/历史等路由使用。"""
    return account_name if (account_name and account_name != "*") else None


class ChatConfig(BaseModel):
    chat_id: int = Field(..., description="Chat ID")
    resolved_target: Optional[ResolvedTaskTarget] = None
    name: str = Field("", description="Chat name")
    actions: Optional[List[Dict[str, Any]]] = Field(None, description="Actions")
    steps: Optional[List[Dict[str, Any]]] = Field(None, description="Workflow steps")
    flow_graph: Optional[Dict[str, Any]] = Field(None, description="Flow graph IR")
    initial_step_id: Optional[str] = Field(None, description="Initial step ID")
    delete_after: Optional[int] = Field(None, description="Delete delay seconds")
    action_interval: int = Field(1, description="Action interval seconds")
    message_thread_id: Optional[int] = Field(None, description="Thread ID")
    source_account: Optional[str] = Field(
        None, description="Account used to look up this chat (for avatar)"
    )
    execution_engine: Optional[Literal["v3", "v4"]] = Field(
        None, description="Execution engine override for this chat"
    )

    class Config:
        extra = "allow"

    @validator("chat_id", pre=True, allow_reuse=True)
    def validate_chat_id_value(cls, v: Any) -> int:
        return validate_chat_id(v)


class FlowValidationIssue(BaseModel):
    level: str  # "error" | "warning"
    node_id: Optional[str] = None
    message: str


class PreviewFlowResponse(BaseModel):
    valid: bool
    node_count: int = 0
    entry_node_id: Optional[str] = None
    mermaid: str = ""
    errors: List[FlowValidationIssue] = []
    warnings: List[FlowValidationIssue] = []


class SignTaskCreate(BaseModel):
    name: str = Field(..., description="Task name")
    account_name: str = Field("", description="Primary account name for compatibility")
    account_names: List[str] = Field(
        default_factory=list, description="Associated accounts"
    )
    sign_at: str = Field(..., description="Schedule cron")
    chats: List[ChatConfig] = Field(..., description="Chat configs")
    random_seconds: int = Field(0, description="Random delay seconds")
    jitter_seconds: Optional[int] = Field(
        0, ge=0, le=3600, description="Jitter random delay seconds, max 3600"
    )
    sign_interval: Optional[int] = Field(None, description="Action interval seconds")
    execution_mode: Optional[str] = Field("fixed", description="fixed/range")
    range_start: Optional[str] = Field(None, description="Range start")
    range_end: Optional[str] = Field(None, description="Range end")
    notify_on_failure: bool = Field(True, description="Failure notification switch")
    notify_on_success: bool = Field(True, description="Success notification switch")
    notify_channel_ids: List[str] = Field(
        default_factory=list,
        description="External notification channel ids (wecom/feishu/dingtalk/discord)",
    )
    retry_count: Optional[int] = Field(
        None, ge=0, le=99, description="Retry count per task, default 3"
    )
    tags: List[str] = Field(default_factory=list, description="Task tags")
    adaptive_schedule_enabled: bool = Field(
        False, description="Adaptive cooldown reschedule switch"
    )
    adaptive_schedule_patterns: List[str] = Field(
        default_factory=list, description="Custom regex patterns for adaptive cooldown"
    )
    adaptive_schedule_padding_seconds: int = Field(
        30, ge=0, le=86400, description="Padding seconds after cooldown"
    )
    next_task_on_success: Optional[str] = Field(
        None, description="Next task name to trigger on success within same account"
    )
    next_task_delay_seconds: Optional[float] = Field(
        2.0,
        ge=0.01,
        le=3600,
        description="Delay in seconds before triggering next task",
    )
    execution_engine: Optional[Literal["v3", "v4"]] = Field(
        None, description="Execution engine override for this task"
    )
    template_id: Optional[str] = Field(None, description="Referenced task template id")
    metric_rules: List[Dict[str, Any]] = Field(
        default_factory=list, description="Numeric extraction rules"
    )

    @validator("name", allow_reuse=True)
    def name_must_be_valid_filename(cls, v: str) -> str:
        text = str(v or "").strip()
        if not text:
            raise ValueError("任务名称不能为空")
        if "/" in text or "\\" in text or any(ord(c) == 0 for c in text):
            raise ValueError("任务名称不能包含非法路径字符")
        return text


class SignTaskUpdate(BaseModel):
    revision: Optional[str] = None
    field_mask: Optional[List[str]] = None
    account_names: Optional[List[str]] = Field(None, description="Associated accounts")
    sign_at: Optional[str] = Field(None, description="Schedule cron")
    chats: Optional[List[ChatConfig]] = Field(None, description="Chat configs")
    random_seconds: Optional[int] = Field(None, description="Random delay seconds")
    jitter_seconds: Optional[int] = Field(
        None, ge=0, le=3600, description="Jitter random delay seconds, max 3600"
    )
    sign_interval: Optional[int] = Field(None, description="Action interval seconds")
    execution_mode: Optional[str] = Field(None, description="fixed/range")
    range_start: Optional[str] = Field(None, description="Range start")
    range_end: Optional[str] = Field(None, description="Range end")
    notify_on_failure: Optional[bool] = Field(
        None, description="Failure notification switch"
    )
    notify_on_success: Optional[bool] = Field(
        None, description="Success notification switch"
    )
    notify_channel_ids: Optional[List[str]] = Field(
        None, description="External notification channel ids"
    )
    retry_count: Optional[int] = Field(
        None, ge=0, le=99, description="Retry count per task"
    )
    tags: Optional[List[str]] = Field(None, description="Task tags")
    adaptive_schedule_enabled: Optional[bool] = Field(
        None, description="Adaptive cooldown reschedule switch"
    )
    adaptive_schedule_patterns: Optional[List[str]] = Field(
        None, description="Custom regex patterns for adaptive cooldown"
    )
    adaptive_schedule_padding_seconds: Optional[int] = Field(
        None, ge=0, le=86400, description="Padding seconds after cooldown"
    )
    next_task_on_success: Optional[str] = Field(
        None, description="Next task name to trigger on success within same account"
    )
    next_task_delay_seconds: Optional[float] = Field(
        None,
        ge=0.01,
        le=3600,
        description="Delay in seconds before triggering next task",
    )
    execution_engine: Optional[Literal["v3", "v4"]] = Field(
        None, description="Execution engine override for this task"
    )
    template_id: Optional[str] = Field(
        None, description="Referenced task template id; empty string unbinds"
    )
    metric_rules: Optional[List[Dict[str, Any]]] = Field(
        None, description="Numeric extraction rules"
    )


class ActiveRunsResponse(BaseModel):
    runs: List[ActiveRunSummary] = Field(default_factory=list)


class NotifyChannelOut(BaseModel):
    id: str
    label: str
    configured: bool
    settings_key: str


class ChatOut(BaseModel):
    id: int
    title: Optional[str] = None
    username: Optional[str] = None
    type: str
    first_name: Optional[str] = None


class ResolveTaskTargetRequest(BaseModel):
    account_name: str = Field(..., min_length=1, max_length=128)
    target: str = Field(..., min_length=1, max_length=512)


class ResolvedTaskTargetOut(ChatOut):
    start_command: Optional[str] = None


class ResolveTaskTargetError(BaseModel):
    code: Literal[
        "ACCOUNT_SESSION_INVALID",
        "TARGET_INVALID",
        "TARGET_INVITE_LINK",
        "TARGET_INACCESSIBLE",
        "TARGET_TEMPORARY_ERROR",
    ]
    detail: str


class ChatSearchResponse(BaseModel):
    items: List[ChatOut]
    total: int
    limit: int
    offset: int


class RunTaskResultBase(BaseModel):
    """任务运行结果公共字段：启动/状态两类响应共用，避免字段漂移。"""

    run_id: str
    state: str
    success: Optional[bool] = None
    error: str = ""
    output: str = ""
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    phase: Optional[str] = None
    phase_detail: str = ""
    wait_seconds: Optional[float] = None
    account_name: str = ""
    task_name: str = ""
    failure_category: Optional[str] = None
    timeout_seconds: Optional[float] = None
    retry_count_effective: Optional[int] = None
    persistence_error: Optional[Dict[str, Any]] = None
    notification_error: Optional[Dict[str, Any]] = None
    workflow_path: Optional[List[str]] = None


class RunTaskStartResult(RunTaskResultBase):
    pass


class RunTaskStatusResult(RunTaskResultBase):
    pass


class CancelRunResult(BaseModel):
    ok: bool
    cancelled: bool = False
    error: str = ""
    status: Optional[RunTaskStatusResult] = None


class TaskHistoryItem(BaseModel):
    time: str
    success: bool
    message: str = ""
    flow_logs: List[str] = Field(default_factory=list)
    flow_truncated: bool = False
    flow_line_count: int = 0
    account_name: str = ""
    last_target_message: str = ""
    failure_category: Optional[str] = None
    workflow_path: Optional[List[str]] = None


@router.get("", response_model=List[SignTaskOut])
def list_sign_tasks(
    account_name: Optional[str] = None,
    aggregate: bool = Query(False),
    force_refresh: bool = Query(False),
    tag: Optional[str] = Query(None, description="Optional tag filter"),
    current_user=Depends(get_current_user),
):
    return get_sign_task_service().list_tasks(
        account_name=account_name,
        aggregate=aggregate,
        force_refresh=force_refresh,
        tag=tag,
    )


class PreviewScheduleRequest(BaseModel):
    expression: str


class PreviewScheduleResponse(BaseModel):
    next_fire_time: datetime | None = Field(..., nullable=True)
    timezone: str


def _parse_schedule_trigger(expression: str):
    from backend.scheduler import create_cron_trigger

    try:
        return create_cron_trigger(expression)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="INVALID_SCHEDULE"
        ) from exc


@router.post("/preview-schedule", response_model=PreviewScheduleResponse)
def preview_schedule(
    payload: PreviewScheduleRequest,
    current_user=Depends(get_current_user),
):
    trigger = _parse_schedule_trigger(payload.expression)
    now = datetime.now(trigger.timezone)
    return PreviewScheduleResponse(
        next_fire_time=trigger.get_next_fire_time(None, now),
        timezone=str(trigger.timezone),
    )


@router.post("/preview-flow", response_model=PreviewFlowResponse)
def preview_flow(
    chat: ChatConfig,
    current_user=Depends(get_current_user),
):
    chat_data = _model_dump(chat)
    try:
        preview = compile_flow_preview(chat_data)
        return PreviewFlowResponse(
            valid=True,
            node_count=preview.node_count,
            entry_node_id=preview.entry_node_id,
            mermaid=preview.mermaid,
            errors=[],
            warnings=[
                FlowValidationIssue(level="warning", message=warning)
                for warning in preview.warnings
            ],
        )
    except Exception as exc:
        err_msg = str(exc)
        issue = FlowValidationIssue(level="error", message=err_msg)
        resp = PreviewFlowResponse(
            valid=False,
            node_count=0,
            mermaid="",
            errors=[issue],
            warnings=[],
        )
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content=_model_dump(resp),
        )


@router.get("/runs/active", response_model=ActiveRunsResponse)
def list_active_sign_task_runs(
    current_user=Depends(get_current_user),
):
    """当前内存中进行中的签到运行（供 Dashboard / 列表短轮询）。"""
    runs = get_sign_task_service().list_active_runs()
    return ActiveRunsResponse(runs=runs)


@router.get("/notify-channels", response_model=List[NotifyChannelOut])
def get_notify_channels(
    current_user=Depends(get_current_user),
):
    """返回支持的外部通知渠道列表及其 Webhook 配置状态。"""
    from backend.services.config import get_config_service
    from backend.services.notification_channels import list_available_channels

    settings = get_config_service().get_global_settings()
    return list_available_channels(settings)


@router.post("", response_model=SignTaskOut, status_code=status.HTTP_201_CREATED)
def create_sign_task(
    payload: SignTaskCreate,
    background_tasks: BackgroundTasks,
    current_user=Depends(get_current_user),
):
    try:
        if (payload.execution_mode or "fixed") == "fixed":
            _parse_schedule_trigger(payload.sign_at)
        chats_dict = [_model_dump(chat) for chat in payload.chats]
        task = get_sign_task_service().create_task(
            task_name=payload.name,
            account_name=payload.account_name,
            account_names=payload.account_names,
            sign_at=payload.sign_at,
            chats=chats_dict,
            random_seconds=payload.random_seconds,
            jitter_seconds=payload.jitter_seconds or 0,
            sign_interval=payload.sign_interval,
            execution_mode=payload.execution_mode or "fixed",
            range_start=payload.range_start or "",
            range_end=payload.range_end or "",
            notify_on_failure=payload.notify_on_failure,
            notify_on_success=payload.notify_on_success,
            notify_channel_ids=payload.notify_channel_ids,
            retry_count=payload.retry_count,
            tags=payload.tags,
            adaptive_schedule_enabled=payload.adaptive_schedule_enabled,
            adaptive_schedule_patterns=payload.adaptive_schedule_patterns,
            adaptive_schedule_padding_seconds=payload.adaptive_schedule_padding_seconds,
            next_task_on_success=payload.next_task_on_success,
            next_task_delay_seconds=payload.next_task_delay_seconds,
            execution_engine=payload.execution_engine,
            template_id=payload.template_id or "",
            metric_rules=payload.metric_rules,
        )

        # 调度同步和监控重启放到后台执行，避免阻塞 HTTP 响应
        background_tasks.add_task(_safe_background_sync)
        return task
    except HTTPException:
        raise
    except TaskAlreadyExists as e:
        raise HTTPException(status_code=409, detail="TASK_ALREADY_EXISTS") from e
    except WorkflowConfigError as e:
        # 工作流配置非法（服务层 _validate_chats_workflow 校验）：按契约返回 400
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(e),
        ) from e
    except Exception as e:
        _sync_logger.error("创建任务失败: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="TASK_CREATE_FAILED")


@router.get("/{task_name}", response_model=SignTaskOut)
def get_sign_task(
    task_name: str,
    account_name: Optional[str] = None,
    aggregate: bool = Query(False),
    current_user=Depends(get_current_user),
):
    try:
        task = get_sign_task_service().get_task(
            task_name,
            account_name=account_name,
            aggregate=aggregate,
        )
        if not task:
            raise HTTPException(status_code=404, detail="TASK_NOT_FOUND")
        return task
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(e),
        ) from e


@router.put("/{task_name}", response_model=SignTaskOut)
def update_sign_task(
    task_name: str,
    payload: SignTaskUpdate,
    background_tasks: BackgroundTasks,
    account_name: Optional[str] = None,
    current_user=Depends(get_current_user),
):
    try:
        service = get_sign_task_service()
        existing, resolved_account = lookup_task_target(
            service.get_task, task_name, account_name
        )
        if not existing:
            raise HTTPException(status_code=404, detail="TASK_NOT_FOUND")

        mask = payload.field_mask
        if (
            payload.sign_at is not None
            and payload.sign_at != existing.get("sign_at")
            and (mask is None or "sign_at" in mask)
        ):
            mode = (
                payload.execution_mode
                if mask is None or "execution_mode" in mask
                else None
            )
            if (mode or existing.get("execution_mode") or "fixed") == "fixed":
                _parse_schedule_trigger(payload.sign_at)

        chats_dict = (
            [
                _model_dump(chat, exclude_unset=payload.field_mask is not None)
                for chat in payload.chats
            ]
            if payload.chats is not None
            else None
        )
        task = service.update_task(
            task_name=task_name,
            account_name=resolved_account or None,
            account_names=payload.account_names,
            sign_at=payload.sign_at,
            chats=chats_dict,
            field_mask=payload.field_mask,
            revision=payload.revision,
            random_seconds=payload.random_seconds,
            jitter_seconds=payload.jitter_seconds,
            sign_interval=payload.sign_interval,
            execution_mode=payload.execution_mode,
            range_start=payload.range_start,
            range_end=payload.range_end,
            notify_on_failure=payload.notify_on_failure,
            notify_on_success=payload.notify_on_success,
            notify_channel_ids=payload.notify_channel_ids,
            retry_count=payload.retry_count,
            tags=payload.tags,
            adaptive_schedule_enabled=payload.adaptive_schedule_enabled,
            adaptive_schedule_patterns=payload.adaptive_schedule_patterns,
            adaptive_schedule_padding_seconds=payload.adaptive_schedule_padding_seconds,
            next_task_on_success=payload.next_task_on_success,
            next_task_delay_seconds=payload.next_task_delay_seconds,
            execution_engine=payload.execution_engine,
            template_id=payload.template_id,
            metric_rules=payload.metric_rules,
        )

        # 调度同步和监控重启放到后台执行，避免阻塞 HTTP 响应
        background_tasks.add_task(_safe_background_sync)
        return task
    except HTTPException:
        raise
    except WorkflowConfigError as e:
        # 工作流配置非法（服务层 _validate_chats_workflow 校验）：按契约返回 400
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    except TaskConfigConflict as e:
        raise HTTPException(status_code=409, detail="TASK_CONFIG_CHANGED") from e
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(e),
        ) from e
    except Exception as e:
        _sync_logger.error("更新任务失败: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="TASK_UPDATE_FAILED")


@router.delete("/{task_name}", status_code=status.HTTP_200_OK)
def delete_sign_task(
    task_name: str,
    background_tasks: BackgroundTasks,
    account_name: Optional[str] = None,
    current_user=Depends(get_current_user),
):
    try:
        success = get_sign_task_service().delete_task(
            task_name, account_name=account_name
        )
        if not success:
            raise HTTPException(status_code=404, detail="TASK_NOT_FOUND")

        # 调度同步和监控重启放到后台执行，避免阻塞 HTTP 响应
        background_tasks.add_task(_safe_background_sync)
        return {"ok": True}
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(e),
        ) from e


@router.patch("/{task_name}/toggle-enabled", response_model=SignTaskOut)
def toggle_sign_task_enabled(
    task_name: str,
    background_tasks: BackgroundTasks,
    account_name: Optional[str] = None,
    current_user=Depends(get_current_user),
):
    """切换任务的启用/暂停状态"""
    try:
        service = get_sign_task_service()
        existing, resolved_account = lookup_task_target(
            service.get_task, task_name, account_name
        )
        if not existing:
            raise HTTPException(status_code=404, detail="TASK_NOT_FOUND")

        task = service.toggle_task_enabled(
            account_name=resolved_account,
            task_name=task_name,
        )

        # 调度同步和监控重启放到后台执行，避免阻塞 HTTP 响应
        background_tasks.add_task(_safe_background_sync)
        return task
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(e),
        ) from e
    except Exception as e:
        _sync_logger.error("切换任务状态失败: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="TASK_TOGGLE_FAILED")


class CloneTaskRequest(BaseModel):
    new_name: str = Field(..., description="Cloned task name")
    account_name: Optional[str] = Field(None, description="Source account hint")


@router.post(
    "/{task_name}/clone",
    response_model=SignTaskOut,
    status_code=status.HTTP_201_CREATED,
)
def clone_sign_task(
    task_name: str,
    payload: CloneTaskRequest,
    current_user=Depends(get_current_user),
):
    try:
        task = get_sign_task_service().clone_task(
            task_name=task_name,
            new_name=payload.new_name,
            account_name=payload.account_name,
        )
        return task
    except ValueError as e:
        # 业务校验错误与 create/update/toggle/run 等端点统一为 422；
        # detail 保留中文业务文案（不码化），排障价值不变
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e)
        )
    except Exception as e:
        _sync_logger.error("克隆任务失败: %s", e, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="TASK_CLONE_FAILED",
        )


@router.post("/{task_name}/run/start", response_model=RunTaskStartResult)
async def start_sign_task_run(
    task_name: str,
    account_name: Optional[str] = None,
    current_user=Depends(get_current_user),
):
    try:
        # 统一账号解析（含通配符展开与 404/400 语义），与 run/status/cancel 一致
        resolved_account = _resolve_task_account(task_name, account_name)
        return await get_sign_task_service().start_task_run(resolved_account, task_name)
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(e),
        ) from e


def _resolve_task_account(task_name: str, account_name: Optional[str]) -> str:
    """解析执行账号；无法确定时抛 HTTPException。"""
    task, resolved_account = lookup_task_target(
        get_sign_task_service().get_task, task_name, account_name
    )
    if not task:
        raise HTTPException(status_code=404, detail="TASK_NOT_FOUND")
    if not resolved_account:
        raise HTTPException(status_code=400, detail="TASK_ACCOUNT_UNRESOLVED")
    return resolved_account


@router.get("/{task_name}/run/status", response_model=RunTaskStatusResult)
def get_sign_task_run_status(
    task_name: str,
    account_name: Optional[str] = None,
    run_id: Optional[str] = None,
    current_user=Depends(get_current_user),
):
    try:
        resolved_account = _resolve_task_account(task_name, account_name)
        return get_sign_task_service().get_task_run_status(
            resolved_account,
            task_name,
            run_id=run_id,
        )
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(e),
        ) from e


@router.post("/{task_name}/run/cancel", response_model=CancelRunResult)
def cancel_sign_task_run(
    task_name: str,
    account_name: Optional[str] = None,
    run_id: Optional[str] = None,
    current_user=Depends(get_current_user),
):
    """取消进行中的签到运行。"""
    try:
        resolved_account = _resolve_task_account(task_name, account_name)
        result = get_sign_task_service().cancel_task_run(
            resolved_account,
            task_name,
            run_id=run_id,
        )
        # status 可能为纯 dict；校验失败时降级为 None，避免 500
        status_raw = result.get("status")
        status_model = None
        if isinstance(status_raw, dict) and status_raw.get("state") is not None:
            try:
                status_model = RunTaskStatusResult(**status_raw)
            except Exception:
                status_model = None
        return CancelRunResult(
            ok=bool(result.get("ok")),
            cancelled=bool(result.get("cancelled")),
            error=str(result.get("error") or ""),
            status=status_model,
        )
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(e),
        ) from e


@router.get("/{task_name}/logs", response_model=List[str])
def get_sign_task_logs(
    task_name: str,
    account_name: str | None = None,
    current_user=Depends(get_current_user),
):
    effective_account = _resolve_effective_account(account_name)
    return get_sign_task_service().get_active_logs(
        task_name, account_name=effective_account
    )


@router.get("/{task_name}/history", response_model=List[TaskHistoryItem])
def get_sign_task_history(
    task_name: str,
    account_name: Optional[str] = None,
    limit: int = Query(20, ge=1, le=200),
    current_user=Depends(get_current_user),
):
    try:
        # Treat empty string and wildcard as None (aggregate mode)
        effective_account = _resolve_effective_account(account_name)
        task = get_sign_task_service().get_task(
            task_name,
            account_name=effective_account,
            aggregate=effective_account is None,
        )
        if not task:
            raise HTTPException(status_code=404, detail="TASK_NOT_FOUND")

        return get_sign_task_service().get_task_history_logs(
            task_name=task_name,
            account_name=effective_account,
            limit=limit,
        )
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(e),
        ) from e


class SignTaskCalendarRun(BaseModel):
    time: str
    local_time: str
    status: RunStatus


class SignTaskCalendarDay(BaseModel):
    date: date
    status: DayStatus
    runs: list[SignTaskCalendarRun]


class SignTaskCalendar(BaseModel):
    month: date
    timezone: str
    days: list[SignTaskCalendarDay]


@router.get("/{task_name}/history/calendar", response_model=SignTaskCalendar)
def get_sign_task_calendar(
    task_name: str,
    account_name: str = Query(..., min_length=1),
    month: date | None = None,
    current_user=Depends(get_current_user),
):
    try:
        task_name = validate_storage_name(task_name, field_name="task_name")
        account_name = validate_storage_name(account_name, field_name="account_name")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if account_name == "*":
        raise HTTPException(status_code=422, detail="ACCOUNT_REQUIRED")
    service = get_sign_task_service()
    task = service.get_task(task_name, account_name=account_name)
    if not task:
        raise HTTPException(status_code=404, detail="TASK_NOT_FOUND")

    tz = sign_task_calendar_timezone()
    try:
        entries = service.get_task_calendar_entries(task_name, account_name)
        return build_sign_task_calendar(
            entries, month=month or utc_now().astimezone(tz).date(), tz=tz
        )
    except (OSError, ValueError, OverflowError) as exc:
        _sync_logger.warning("读取签到日历失败: %s", exc)
        raise HTTPException(
            status_code=500, detail="TASK_CALENDAR_LOAD_FAILED"
        ) from exc


@router.post(
    "/resolve-target",
    response_model=ResolvedTaskTargetOut,
    responses={
        400: {
            "model": ResolveTaskTargetError,
            "description": "Invalid target or invite link",
        },
        403: {
            "model": ResolveTaskTargetError,
            "description": "Target inaccessible to this account",
        },
        409: {
            "model": ResolveTaskTargetError,
            "description": "Telegram account login required",
        },
        503: {
            "model": ResolveTaskTargetError,
            "description": "Temporary target lookup failure",
        },
    },
)
async def resolve_target(
    data: ResolveTaskTargetRequest, current_user=Depends(get_current_user)
):
    try:
        return await resolve_sign_task_target(data.account_name, data.target)
    except TargetResolutionError as exc:
        code = str(exc)
        status_code = {
            "ACCOUNT_SESSION_INVALID": 409,
            "TARGET_INVALID": 400,
            "TARGET_INVITE_LINK": 400,
            "TARGET_INACCESSIBLE": 403,
            "TARGET_TEMPORARY_ERROR": 503,
        }[code]
        return JSONResponse(
            status_code=status_code, content={"code": code, "detail": code}
        )


@router.get("/chats/{account_name}", response_model=List[ChatOut])
async def get_account_chats(
    account_name: str,
    force_refresh: bool = False,
    current_user=Depends(get_current_user),
):
    try:
        return await get_sign_task_service().get_account_chats(
            account_name,
            force_refresh=force_refresh,
        )
    except ValueError as e:
        detail = str(e)
        if (
            "登录已失效" in detail
            or "session_string" in detail
            or "Session 文件不存在" in detail
        ):
            return JSONResponse(
                status_code=status.HTTP_409_CONFLICT,
                content={"detail": detail, "code": "ACCOUNT_SESSION_INVALID"},
            )
        raise HTTPException(status_code=404, detail=detail)
    except Exception as e:
        _sync_logger.error("获取对话列表失败: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="CHATS_LOAD_FAILED")


@router.get("/chats/{account_name}/search", response_model=ChatSearchResponse)
def search_account_chats(
    account_name: str,
    q: str = "",
    limit: int = 50,
    offset: int = 0,
    current_user=Depends(get_current_user),
):
    try:
        return get_sign_task_service().search_account_chats(
            account_name,
            q,
            limit=limit,
            offset=offset,
        )
    except Exception as e:
        _sync_logger.error("搜索对话列表失败: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="CHATS_SEARCH_FAILED")


@router.get("/chats/{account_name}/avatar/{chat_id}")
async def get_chat_avatar(
    account_name: str,
    chat_id: int,
    current_user=Depends(get_current_user),
):
    """获取 Chat 对象的头像（带本地缓存）

    Cache strategy: avatar is keyed by chat_id only since the same chat
    has the same avatar regardless of which account fetches it.
    If the requested account can't find the chat, fall back to trying
    other available accounts.
    """
    try:
        chat_id = validate_chat_id(chat_id)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(e),
        )
    avatar = await get_cached_chat_avatar(account_name, chat_id)
    if avatar is None:
        raise HTTPException(status_code=404, detail="No avatar available")
    return Response(content=avatar, media_type="image/jpeg")


@router.websocket("/ws/{task_name}")
async def sign_task_logs_ws(
    websocket: WebSocket,
    task_name: str,
    account_name: str | None = Query(None),
    run_id: str | None = Query(None),
    after_seq: int | None = Query(None),
    ticket: str = Query(
        ..., description="一次性流接入票据，由 POST /api/events/ticket 签发"
    ),
):
    # 浏览器 WebSocket 同样无法设置 Authorization，改为一次性票据接入：
    # 票据绑定用途与 task_name，兑换后立即作废，URL 重放会直接握手失败
    principal = get_stream_ticket_store().consume(
        ticket, PURPOSE_TASK_RUN_WS, task_name
    )
    if principal is None:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    await websocket.accept()

    # Resolve empty/wildcard account_name to None for broader matching
    effective_account = _resolve_effective_account(account_name)
    if not effective_account:
        effective_account = get_sign_task_service().find_active_log_account(task_name)

    from backend.services.sign_task_log_stream import stream_sign_task_logs
    from backend.services.task_log_broadcaster import StreamSubscriberCapacityError

    closed_with_code = False
    try:
        await stream_sign_task_logs(
            task_name=task_name,
            effective_account=effective_account,
            send_json=websocket.send_json,
            run_id=run_id,
            after_seq=after_seq,
        )
    except StreamSubscriberCapacityError as exc:
        _sync_logger.warning("任务日志 WebSocket 订阅超限，拒绝连接: %s", exc)
        closed_with_code = True
        try:
            await websocket.close(
                code=status.WS_1008_POLICY_VIOLATION,
                reason="Stream subscriber capacity exceeded",
            )
        except Exception:
            pass
    except WebSocketDisconnect:
        pass
    except Exception:
        # 读取/发送循环异常不应静默断连，记录便于排障
        _sync_logger.debug("任务日志 WebSocket 流异常中断", exc_info=True)
    finally:
        if not closed_with_code:
            try:
                await websocket.close()
            except Exception:
                pass
