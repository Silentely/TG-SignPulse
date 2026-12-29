"""Configuration API routes."""

from __future__ import annotations

import logging
from typing import Any, Literal, Optional

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Body,
    Depends,
    HTTPException,
    Query,
    Response,
    status,
)
from pydantic import BaseModel, Field, validator

from backend.core.auth import get_current_user
from backend.models.user import User
from backend.services import config_workflows
from backend.services.config import get_config_service
from tg_signer.ai_protocols import VALID_AI_PROVIDERS

router = APIRouter()

logger = logging.getLogger("backend.config_api")


class ImportTaskRequest(BaseModel):
    config_json: str
    task_name: Optional[str] = None
    account_name: Optional[str] = None


class ImportTaskResponse(BaseModel):
    success: bool
    task_name: str
    message: str


class ImportAllRequest(BaseModel):
    config_json: str
    overwrite: bool = False


class ImportAllResponse(BaseModel):
    signs_imported: int
    signs_skipped: int
    monitors_imported: int
    monitors_skipped: int
    settings_imported: int
    settings_skipped: int = 0
    errors: list[str]
    warnings: list[str] = []
    message: str


@router.get("/export/sign/{task_name}")
def export_sign_task(
    task_name: str,
    account_name: Optional[str] = None,
    current_user: User = Depends(get_current_user),
):
    try:
        config_json = get_config_service().export_sign_task(
            task_name, account_name=account_name
        )
        if config_json is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="TASK_NOT_FOUND",
            )

        return Response(
            content=config_json.encode("utf-8"),
            media_type="application/json; charset=utf-8",
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        logger.error("导出任务失败: %s", e, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="TASK_EXPORT_FAILED",
        )


@router.post("/import/sign", response_model=ImportTaskResponse)
def import_sign_task(
    request: ImportTaskRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
):
    try:
        final_task_name = config_workflows.import_sign_task(
            request.config_json, request.task_name, request.account_name
        )
        background_tasks.add_task(config_workflows.sync_after_sign_import)

        return ImportTaskResponse(
            success=True,
            task_name=final_task_name,
            message=f"Task {final_task_name} imported",
        )
    except config_workflows.ConfigDirectoryNotWritableError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="DATA_DIR_NOT_WRITABLE",
        )
    except ValueError as e:
        # 服务层对非法任务名/账号名抛 ValueError，属于客户端输入错误
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error("导入任务失败: %s", e, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="TASK_IMPORT_FAILED",
        )


@router.get("/export/all")
def export_all_configs(current_user: User = Depends(get_current_user)):
    try:
        config_json = get_config_service().export_all_configs()
        return Response(
            content=config_json.encode("utf-8"),
            media_type="application/json; charset=utf-8",
            headers={
                "Content-Disposition": 'attachment; filename="tg_signer_all_configs.json"'
            },
        )
    except Exception as e:
        logger.error("导出全部配置失败: %s", e, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="CONFIG_EXPORT_FAILED",
        )


@router.post("/import/all", response_model=ImportAllResponse)
async def import_all_configs(
    request: ImportAllRequest, current_user: User = Depends(get_current_user)
):
    try:
        result = await config_workflows.import_all_configs(
            request.config_json, request.overwrite
        )
        return ImportAllResponse(**result)
    except Exception as e:
        logger.error("导入全部配置失败: %s", e, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="CONFIG_IMPORT_FAILED",
        )


@router.delete("/sign/{task_name}")
async def delete_sign_task(
    task_name: str,
    account_name: Optional[str] = None,
    current_user: User = Depends(get_current_user),
):
    try:
        success = await config_workflows.delete_sign_config(task_name, account_name)
        if not success:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="TASK_NOT_FOUND",
            )

        return {"success": True, "message": f"Task {task_name} deleted"}
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        logger.error("删除任务失败: %s", e, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="TASK_DELETE_FAILED",
        )


class ReplyAIConfigRequest(BaseModel):
    enabled: Optional[bool] = None
    provider: Optional[str] = None
    api_key: Optional[str] = None
    base_url: Optional[str] = None
    model: Optional[str] = None
    cloudflare_account_id: Optional[str] = None
    allow_private_endpoints: Optional[bool] = None


class ReplyAIConfigResponse(BaseModel):
    enabled: bool = False
    has_config: bool = False
    endpoint_fingerprint: str = ""
    provider: Optional[str] = "openai"
    base_url: Optional[str] = None
    model: Optional[str] = None
    api_key_masked: Optional[str] = None
    api_key_decrypt_failed: bool = False
    cloudflare_account_id_masked: Optional[str] = None
    allow_private_endpoints: bool = False
    error_code: Optional[str] = None


class EffectiveReplyAIConfigResponse(BaseModel):
    source: Literal["primary", "reply"] = "primary"
    has_config: bool = False
    endpoint_fingerprint: str = ""
    provider: Optional[str] = None
    base_url: Optional[str] = None
    model: Optional[str] = None
    api_key_decrypt_failed: bool = False
    error_code: Optional[str] = None


class AIConfigRequest(BaseModel):
    api_key: Optional[str] = None
    base_url: Optional[str] = None
    model: Optional[str] = None
    # 备用 AI 节点列表（故障转移）：每项含 base_url/api_key/model[/provider]
    fallback_providers: Optional[list[dict[str, Any]]] = None
    provider: Optional[str] = None
    cloudflare_account_id: Optional[str] = None
    allow_private_endpoints: Optional[bool] = None
    reply_ai: Optional[ReplyAIConfigRequest] = None


class AIConfigResponse(BaseModel):
    endpoint_fingerprint: str = ""
    has_config: bool
    primary_source: Literal["env", "file", "none"] = "none"
    base_url: Optional[str] = None
    model: Optional[str] = None
    api_key_masked: Optional[str] = None
    # 磁盘有配置但 APP_SECRET_KEY 不匹配时为 True，前端提示需重填 Key
    api_key_decrypt_failed: bool = False
    # 备用节点仅回传 URL 与模型，绝不回传明文密钥
    fallback_providers: list[dict[str, Any]] = Field(default_factory=list)
    provider: Optional[str] = "openai"
    cloudflare_account_id_masked: Optional[str] = None
    allow_private_endpoints: bool = False
    reply_ai: Optional[ReplyAIConfigResponse] = None
    effective_reply_ai: Optional[EffectiveReplyAIConfigResponse] = None


class AIConfigSaveResponse(BaseModel):
    success: bool
    message: str


class AITestRequest(BaseModel):
    target: Literal["primary", "reply"] = "primary"


class AITestResponse(BaseModel):
    success: bool
    message: str
    model_used: Optional[str] = None
    latency_ms: Optional[int] = None
    error_summary: Optional[str] = None


@router.get("/ai", response_model=AIConfigResponse)
def get_ai_config(current_user: User = Depends(get_current_user)):
    try:
        return AIConfigResponse(**config_workflows.read_redacted_ai_config())
    except Exception as e:
        logger.error("读取 AI 配置失败: %s", e, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="AI_CONFIG_READ_FAILED",
        )


@router.post("/ai", response_model=AIConfigSaveResponse)
def save_ai_config(
    request: AIConfigRequest, current_user: User = Depends(get_current_user)
):
    try:
        if request.provider is not None and request.provider not in VALID_AI_PROVIDERS:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"不支持的 AI 提供商: {request.provider}",
            )
        if (
            request.reply_ai is not None
            and request.reply_ai.provider is not None
            and request.reply_ai.provider not in VALID_AI_PROVIDERS
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"不支持的回复 AI 提供商: {request.reply_ai.provider}",
            )
        if not get_config_service().save_ai_config(
            api_key=request.api_key,
            base_url=request.base_url,
            model=request.model,
            fallback_providers=request.fallback_providers,
            provider=request.provider,
            cloudflare_account_id=request.cloudflare_account_id,
            allow_private_endpoints=request.allow_private_endpoints,
            reply_ai=(
                request.reply_ai.dict(exclude_unset=False)
                if request.reply_ai is not None
                else None
            ),
        ):
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="AI_CONFIG_SAVE_FAILED",
            )
        return AIConfigSaveResponse(success=True, message="AI config saved")
    except HTTPException:
        raise
    except ValueError as e:
        from tg_signer.ai_tools import mask_secret_token

        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=mask_secret_token(str(e)),
        )
    except Exception as e:
        logger.error("保存 AI 配置失败: %s", e, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="AI_CONFIG_SAVE_FAILED",
        )


@router.post("/ai/test", response_model=AITestResponse)
async def test_ai_connection(
    request: Optional[AITestRequest] = Body(default=None),
    current_user: User = Depends(get_current_user),
):
    try:
        target = request.target if isinstance(request, AITestRequest) else "primary"
        result = await get_config_service().test_ai_connection(target=target)
        return AITestResponse(**result)
    except Exception as e:
        logger.error("AI 连接测试失败: %s", e, exc_info=True)
        return AITestResponse(
            success=False, message="AI 连接测试失败，请检查配置后重试"
        )


@router.delete("/ai", response_model=AIConfigSaveResponse)
def delete_ai_config(
    target: Literal["primary", "reply", "all"] = Query(default="primary"),
    current_user: User = Depends(get_current_user),
):
    try:
        resolved_target = target if isinstance(target, str) else "primary"
        if not get_config_service().delete_ai_config(target=resolved_target):
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="AI_CONFIG_DELETE_FAILED",
            )
        return AIConfigSaveResponse(success=True, message="AI config deleted")
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{e}（如需直接清理损坏文件请使用 target=all）",
        )
    except Exception as e:
        logger.error("删除 AI 配置失败: %s", e, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="AI_CONFIG_DELETE_FAILED",
        )


class GlobalSettingsRequest(BaseModel):
    allow_community_plugins: Optional[bool] = None
    sign_interval: Optional[int] = None
    log_retention_days: Optional[int] = None
    data_dir: Optional[str] = None
    global_proxy: Optional[str] = None
    tg_global_concurrency: Optional[int] = None
    device_keepalive_enabled: Optional[bool] = None
    device_keepalive_interval_days: Optional[int] = None
    telegram_bot_notify_enabled: Optional[bool] = None
    telegram_bot_login_notify_enabled: Optional[bool] = None
    telegram_bot_task_failure_enabled: Optional[bool] = None
    telegram_bot_task_success_enabled: Optional[bool] = None
    telegram_bot_quiet_hours_enabled: Optional[bool] = None
    telegram_bot_quiet_hours_start: Optional[str] = None
    telegram_bot_quiet_hours_end: Optional[str] = None
    telegram_bot_token: Optional[str] = None
    telegram_bot_chat_id: Optional[str] = None
    telegram_bot_message_thread_id: Optional[int] = None
    telegram_bot_chatops_enabled: Optional[bool] = None
    telegram_bot_admin_user_ids: Optional[str] = None
    timezone: Optional[str] = None
    sign_task_execution_timeout: Optional[int] = None
    sign_task_reply_timeout: Optional[int] = None
    sign_task_retry_keywords: Optional[str] = None
    sign_task_retry_interval: Optional[int] = None
    sign_task_retry_max_attempts: Optional[int] = None
    sign_task_account_cooldown: Optional[int] = None
    sign_task_flow_retry_attempts: Optional[int] = None
    sign_task_history_max_age_days: Optional[int] = None
    ai_vision_timeout: Optional[int] = None
    ai_vision_retry_attempts: Optional[int] = None
    ai_vision_reasoning_effort: Optional[str] = None
    auto_backup_enabled: Optional[bool] = None
    auto_backup_interval_hours: Optional[int] = None
    auto_backup_keep: Optional[int] = None
    webdav_url: Optional[str] = None
    webdav_username: Optional[str] = None
    webdav_password: Optional[str] = None
    webdav_remote_dir: Optional[str] = None
    webdav_skip_ssl_verify: Optional[bool] = None
    webdav_allow_private: Optional[bool] = None
    backup_target: Optional[str] = None
    require_proxy_for_telegram: Optional[bool] = None
    wecom_webhook_url: Optional[str] = None
    feishu_webhook_url: Optional[str] = None
    dingtalk_webhook_url: Optional[str] = None
    discord_webhook_url: Optional[str] = None
    server_chan_send_key: Optional[str] = None
    bark_url: Optional[str] = None
    custom_url: Optional[str] = None
    apprise_urls: Optional[str] = None
    execution_engine: Optional[Literal["v3", "v4"]] = None

    @validator("apprise_urls")
    def _validate_apprise_urls_limit(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        lines = [line.strip() for line in str(v).splitlines() if line.strip()]
        if len(lines) > 20:
            raise ValueError("Apprise URL 数量不能超过 20 条")
        return v


class GlobalSettingsResponse(BaseModel):
    allow_community_plugins: bool = False
    # 开关取值来源：file=设置文件显式键，env=环境变量，default=默认关闭
    allow_community_plugins_source: Literal["file", "env", "default"] = "default"
    sign_interval: Optional[int] = None
    log_retention_days: int = 7
    data_dir: Optional[str] = None
    # 全局代理可能含 user:pass@host 内嵌凭据，GET 不回传明文，
    # 用 global_proxy_set 表示已落盘；PUT 传空串保持原值、传 null 显式清除
    global_proxy: Optional[str] = None
    global_proxy_set: bool = False
    tg_global_concurrency: Optional[int] = 1
    device_keepalive_enabled: bool = True
    device_keepalive_interval_days: int = 30
    telegram_bot_notify_enabled: bool = False
    telegram_bot_login_notify_enabled: bool = False
    telegram_bot_task_failure_enabled: bool = True
    telegram_bot_task_success_enabled: bool = False
    telegram_bot_quiet_hours_enabled: bool = False
    telegram_bot_quiet_hours_start: Optional[str] = "23:00"
    telegram_bot_quiet_hours_end: Optional[str] = "07:00"
    telegram_bot_token: Optional[str] = None
    telegram_bot_token_set: bool = False
    telegram_bot_chat_id: Optional[str] = None
    telegram_bot_message_thread_id: Optional[int] = None
    telegram_bot_chatops_enabled: bool = False
    telegram_bot_admin_user_ids: Optional[str] = None
    timezone: str = "Asia/Hong_Kong"
    sign_task_execution_timeout: Optional[int] = None
    sign_task_reply_timeout: Optional[int] = None
    sign_task_retry_keywords: Optional[str] = None
    sign_task_retry_interval: Optional[int] = None
    sign_task_retry_max_attempts: Optional[int] = None
    sign_task_account_cooldown: Optional[int] = None
    sign_task_flow_retry_attempts: Optional[int] = None
    sign_task_history_max_age_days: Optional[int] = None
    ai_vision_timeout: Optional[int] = None
    ai_vision_retry_attempts: Optional[int] = None
    ai_vision_reasoning_effort: Optional[str] = None
    auto_backup_enabled: bool = False
    auto_backup_interval_hours: Optional[int] = 24
    auto_backup_keep: Optional[int] = 3
    webdav_url: Optional[str] = None
    webdav_username: Optional[str] = None
    # GET 永不回传明文密码；用 webdav_password_set 表示已落盘
    webdav_password: Optional[str] = None
    webdav_password_set: bool = False
    webdav_remote_dir: Optional[str] = "tg-signpulse-backups"
    webdav_skip_ssl_verify: bool = False
    webdav_allow_private: bool = False
    backup_target: str = "auto"
    require_proxy_for_telegram: bool = False
    wecom_webhook_url: Optional[str] = None
    wecom_webhook_url_set: bool = False
    feishu_webhook_url: Optional[str] = None
    feishu_webhook_url_set: bool = False
    dingtalk_webhook_url: Optional[str] = None
    dingtalk_webhook_url_set: bool = False
    discord_webhook_url: Optional[str] = None
    discord_webhook_url_set: bool = False
    server_chan_send_key: Optional[str] = None
    server_chan_send_key_set: bool = False
    bark_url: Optional[str] = None
    bark_url_set: bool = False
    custom_url: Optional[str] = None
    custom_url_set: bool = False
    apprise_urls: Optional[str] = None
    apprise_urls_set: bool = False
    execution_engine: str = "v4"


@router.get("/settings", response_model=GlobalSettingsResponse)
def get_global_settings(current_user: User = Depends(get_current_user)):
    try:
        return GlobalSettingsResponse(
            **config_workflows.read_redacted_global_settings()
        )
    except Exception as e:
        logger.error("读取全局设置失败: %s", e, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="SETTINGS_READ_FAILED",
        )


@router.post("/settings", response_model=AIConfigSaveResponse)
async def save_global_settings(
    request: GlobalSettingsRequest, current_user: User = Depends(get_current_user)
):
    try:
        # 只更新前端实际发送的字段，避免默认值覆盖已有配置；
        # 数值钳制与字符串归一化统一由服务层 normalize_global_settings 处理
        fields_set = getattr(request, "model_fields_set", None) or getattr(
            request, "__fields_set__", set()
        )
        settings = {
            field_name: getattr(request, field_name) for field_name in fields_set
        }

        if not settings:
            return AIConfigSaveResponse(success=True, message="No settings to update")

        if not config_workflows.save_global_settings(settings):
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="SETTINGS_SAVE_FAILED",
            )
        return AIConfigSaveResponse(success=True, message="Global settings saved")
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error("保存全局设置失败: %s", e, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="SETTINGS_SAVE_FAILED",
        )


class DeviceKeepaliveResponse(BaseModel):
    success: bool
    enabled: bool = True
    checked: int = 0
    kept_alive: int = 0
    skipped: int = 0
    failed: int = 0
    interval_days: Optional[int] = None
    results: list[dict] = Field(default_factory=list)
    # 并发冲突等场景下服务层返回的提示信息
    message: Optional[str] = None


@router.post("/settings/device-keepalive/run", response_model=DeviceKeepaliveResponse)
async def run_device_keepalive(current_user: User = Depends(get_current_user)):
    """立即执行一次设备保活。"""
    try:
        from backend.services.device_keepalive import get_device_keepalive_service

        result = await get_device_keepalive_service().run_due(force=True)
        return DeviceKeepaliveResponse(**result)
    except Exception as e:
        logger.error("设备保活失败: %s", e, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="设备保活失败",
        )


class BotTestRequest(BaseModel):
    message: Optional[str] = None


class BotTestResponse(BaseModel):
    success: bool
    message: str


@router.post("/bot/test", response_model=BotTestResponse)
async def test_bot_notification(
    request: BotTestRequest = BotTestRequest(),
    current_user: User = Depends(get_current_user),
):
    """使用已保存的 Bot 配置发送测试消息。"""
    success, message = await config_workflows.send_bot_test_notification(
        request.message
    )
    return BotTestResponse(success=success, message=message)


class ImportPreviewRequest(BaseModel):
    config_json: str


class ImportPreviewResponse(BaseModel):
    signs_count: int = 0
    monitors_count: int = 0
    settings_keys: list[str] = Field(default_factory=list)
    conflicts: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)


@router.post("/import-preview", response_model=ImportPreviewResponse)
def import_preview(
    request: ImportPreviewRequest,
    current_user: User = Depends(get_current_user),
):
    """预览配置导入，不写盘。"""
    try:
        result = get_config_service().preview_import_all(request.config_json)
        return ImportPreviewResponse(**result)
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"导入预览失败: {e}",
        )


class TelegramConfigRequest(BaseModel):
    api_id: str
    # 留空 / "KEEP" / 掩码值表示保留磁盘上已有的 Hash
    api_hash: Optional[str] = None


class TelegramConfigResponse(BaseModel):
    api_id: str
    # 始终脱敏，绝不下发明文 Hash
    api_hash: str
    has_api_hash: bool = False
    is_custom: bool
    default_api_id: str
    default_api_hash: str


class TelegramConfigSaveResponse(BaseModel):
    success: bool
    message: str


@router.get("/telegram", response_model=TelegramConfigResponse)
def get_telegram_config(current_user: User = Depends(get_current_user)):
    try:
        return TelegramConfigResponse(
            **config_workflows.read_redacted_telegram_config()
        )
    except Exception as e:
        logger.error("读取 Telegram 配置失败: %s", e, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="TG_CONFIG_READ_FAILED",
        )


@router.post("/telegram", response_model=TelegramConfigSaveResponse)
def save_telegram_config(
    request: TelegramConfigRequest, current_user: User = Depends(get_current_user)
):
    from backend.services.telegram.credentials import (
        ApiCredentialsInvalid,
        ApiCredentialsPairRequired,
        ApiCredentialsUnavailable,
    )

    try:
        if not config_workflows.save_telegram_config(request.api_id, request.api_hash):
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="TG_CONFIG_SAVE_FAILED",
            )
        return TelegramConfigSaveResponse(success=True, message="Telegram config saved")
    except ApiCredentialsPairRequired as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="API_CREDENTIALS_PAIR_REQUIRED",
        ) from exc
    except ApiCredentialsInvalid as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="API_ID_INVALID",
        ) from exc
    except ApiCredentialsUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="API_CREDENTIALS_REQUIRED",
        ) from exc
    except HTTPException:
        raise
    except Exception as e:
        logger.error("保存 Telegram 配置失败: %s", e, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="TG_CONFIG_SAVE_FAILED",
        )


@router.delete("/telegram", response_model=TelegramConfigSaveResponse)
def reset_telegram_config(current_user: User = Depends(get_current_user)):
    try:
        get_config_service().reset_telegram_config()
        return TelegramConfigSaveResponse(success=True, message="Telegram config reset")
    except Exception as e:
        logger.error("重置 Telegram 配置失败: %s", e, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="TG_CONFIG_RESET_FAILED",
        )
