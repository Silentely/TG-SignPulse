"""AI 群聊回复的预览、草稿确认和最近成功发送状态。"""

import asyncio
import secrets
from dataclasses import asdict, dataclass, field
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field, StrictInt, validator

from backend.core.auth import get_current_user
from backend.core.config import get_settings
from backend.models.user import User
from backend.services.sign_task_chats import validate_chat_id
from backend.services.sign_task_runner import _runner_resolve_credentials
from backend.services.sign_tasks import get_sign_task_service
from backend.services.telegram import get_telegram_service
from backend.utils.account_locks import (
    AccountLockTimeout,
    acquire_account_lock_with_timeout,
)
from backend.utils.cache import TTLCache
from backend.utils.names import validate_storage_name
from backend.utils.tg_session import get_account_storage_id
from tg_signer.ai_tools import AITools, OpenAIConfigManager
from tg_signer.compat import ParseMode, errors
from tg_signer.context_vars import interactive_debug
from tg_signer.core import get_client
from tg_signer.core.ai_group_reply import (
    Candidate,
    confirmation_matches,
    read_group_reply_state,
    run_ai_group_reply,
    send_group_reply_draft,
)
from tg_signer.core.gateway.rate_limit import FloodWaitActiveError
from tg_signer.core.gateway.runtime import get_gateway_runtime
from tg_signer.utils import read_positive_float_env

router = APIRouter(dependencies=[Depends(get_current_user)])


class AiGroupReplyTarget(BaseModel):
    account_name: str
    chat_id: int

    @validator("account_name")
    def validate_account_name(cls, value: str) -> str:
        return validate_storage_name(value, field_name="account_name")

    @validator("chat_id", pre=True)
    def validate_target_chat_id(cls, value) -> int:
        if isinstance(value, float):
            raise ValueError("chat_id 必须为整数")
        return validate_chat_id(value)


class AiGroupReplyPreviewRequest(AiGroupReplyTarget):
    reply_requirement: str | None = Field(None, max_length=500, repr=False)
    remind_after_days: int | None = Field(25, ge=1, le=365)
    # 话题目标与执行保持一致：预览阶段也透传 thread_id，命中不支持的话题时返回 skipped。
    message_thread_id: StrictInt | None = None
    confirmed_provider: str | None = None
    confirmed_model: str | None = None
    confirmed_endpoint_fingerprint: str | None = None
    confirmed_chat_id: StrictInt | None = None

    @validator("remind_after_days", pre=True)
    def validate_reminder_interval(cls, value) -> int | None:
        if value is not None and type(value) is not int:
            raise ValueError("remind_after_days 必须为整数")
        return value

    @validator("message_thread_id", pre=True)
    def validate_message_thread_id(cls, value) -> int | None:
        if value is None:
            return None
        if isinstance(value, bool) or isinstance(value, float):
            raise ValueError("message_thread_id 必须为整数")
        try:
            value = int(value)
        except (TypeError, ValueError):
            raise ValueError("message_thread_id 必须为整数") from None
        if value <= 0:
            raise ValueError("message_thread_id 必须为正整数")
        return value


class AiGroupReplyCandidateItem(BaseModel):
    index: int
    message_id: int
    text: str = Field(..., repr=False)
    prompt_text: str = Field(..., repr=False)
    speaker: str | None = None
    reply_to_index: int | None = None


class AiGroupReplyPreviewResponse(BaseModel):
    status: Literal["ready", "skipped", "failed"]
    reason: str
    quote_message_id: int | None = None
    quote_text: str | None = Field(None, repr=False)
    reply_text: str | None = Field(None, repr=False)
    candidates_count: int = 0
    temperature: float | None = None
    candidates: list[AiGroupReplyCandidateItem] = Field(
        default_factory=list, repr=False
    )
    draft_token: str | None = Field(None, repr=False)


class AiGroupReplyConfirmRequest(AiGroupReplyTarget):
    draft_token: str = Field(..., min_length=43, max_length=43, repr=False)


class AiGroupReplyConfirmResponse(BaseModel):
    status: Literal["sent", "skipped", "failed"]
    reason: str


class AiGroupReplyStatusResponse(BaseModel):
    account_name: str
    chat_id: int
    last_success_at: str | None = None
    last_success_message_id: int | None = None
    handled_count: int


@dataclass(frozen=True)
class _GroupReplyDraft:
    storage_account_id: str
    confirmed_provider: str | None
    confirmed_model: str | None
    endpoint_fingerprint: str | None
    remind_after_days: int | None
    candidate: Candidate = field(repr=False)
    reply: str = field(repr=False)


_drafts = TTLCache[_GroupReplyDraft](maxsize=256, ttl=300.0)


def _draft_key(user: User, target: AiGroupReplyTarget, token: str) -> str:
    return (
        f"{user.id}|{user.token_epoch}|{target.account_name}|{target.chat_id}|{token}"
    )


async def _group_reply_client(account: str, settings):
    state = {
        "svc": get_sign_task_service(),
        "account_name": account,
        "settings": settings,
    }
    await _runner_resolve_credentials(state)
    return get_client(
        account,
        proxy=state["proxy_dict"],
        workdir=state["session_dir"],
        session_string=state["session_string"],
        in_memory=state["use_in_memory"],
        api_id=state["api_id"],
        api_hash=state["api_hash"],
        no_updates=True,
    )


async def _preview_with_account(
    payload: AiGroupReplyPreviewRequest, settings, config
) -> AiGroupReplyPreviewResponse:
    account = payload.account_name
    async with await _group_reply_client(account, settings) as client:
        result = await run_ai_group_reply(
            client,
            payload.chat_id,
            ai_tools=AITools(config),
            requirement=payload.reply_requirement,
            thread_id=payload.message_thread_id,
            account_name=account,
        )
    return AiGroupReplyPreviewResponse(**asdict(result))


@router.post("/preview", response_model=AiGroupReplyPreviewResponse)
async def preview_ai_group_reply(
    payload: AiGroupReplyPreviewRequest,
    response: Response,
    user: User = Depends(get_current_user),
):
    response.headers["Cache-Control"] = "no-store"
    settings = get_settings()
    account = payload.account_name
    rate_limiter = get_gateway_runtime().rate_limiter
    try:
        async with acquire_account_lock_with_timeout(account, timeout=10.0):
            if not get_telegram_service().account_exists(account):
                raise HTTPException(404, "Telegram 账号不存在")
            resolved = OpenAIConfigManager(
                settings.resolve_workdir()
            ).resolve_reply_config()
            config = resolved.config
            if not config:
                if resolved.error_code == "AI_KEY_DECRYPT_FAILED":
                    reason = (
                        "回复专用 AI 密钥解密失败，请前往设置重新保存"
                        if resolved.enabled
                        else "AI 密钥解密失败，请前往设置重新保存"
                    )
                elif resolved.error_code == "AI_CONFIG_CORRUPTED":
                    reason = "AI 配置文件已损坏，请检查配置"
                elif resolved.enabled:
                    reason = "回复专用 AI 配置无效或未完成，请前往设置检查"
                else:
                    reason = "未配置 AI 服务"
                return AiGroupReplyPreviewResponse(status="failed", reason=reason)
            if not confirmation_matches(
                config,
                payload.chat_id,
                confirmed_provider=payload.confirmed_provider,
                confirmed_model=payload.confirmed_model,
                confirmed_endpoint_fingerprint=payload.confirmed_endpoint_fingerprint,
                confirmed_chat_id=payload.confirmed_chat_id,
            ):
                raise HTTPException(400, "AI_GROUP_REPLY_CONFIRMATION_REQUIRED")

            rate_limiter.ensure_not_cooling_down(account)
            token = interactive_debug.set(True)
            try:
                preview = await asyncio.wait_for(
                    _preview_with_account(payload, settings, config),
                    timeout=read_positive_float_env(
                        "SIGN_TASK_AI_ACTION_TIMEOUT", 60.0, 10.0
                    ),
                )
                if (
                    preview.status == "ready"
                    and preview.quote_message_id is not None
                    and preview.quote_text
                    and preview.reply_text
                ):
                    draft_token = secrets.token_urlsafe(32)
                    _drafts.set(
                        _draft_key(user, payload, draft_token),
                        _GroupReplyDraft(
                            storage_account_id=get_account_storage_id(account),
                            confirmed_provider=payload.confirmed_provider,
                            confirmed_model=payload.confirmed_model,
                            endpoint_fingerprint=payload.confirmed_endpoint_fingerprint,
                            remind_after_days=payload.remind_after_days,
                            candidate=Candidate(
                                preview.quote_message_id, preview.quote_text
                            ),
                            reply=preview.reply_text,
                        ),
                    )
                    preview.draft_token = draft_token
                return preview
            finally:
                interactive_debug.reset(token)
    except HTTPException:
        raise
    except AccountLockTimeout:
        reason = "Telegram 账号正在使用，请稍后重试"
    except FloodWaitActiveError:
        reason = "Telegram 账号正在冷却，请稍后重试"
    except errors.FloodWait as exc:
        rate_limiter.record_flood_wait(account, max(1, int(exc.value or 1)))
        reason = "Telegram 账号正在冷却，请稍后重试"
    except asyncio.TimeoutError:
        reason = "AI 群聊回复预览超时"
    except Exception:
        reason = "无法读取群历史或初始化 AI 服务"
    return AiGroupReplyPreviewResponse(status="failed", reason=reason)


async def _send_draft_with_account(payload, draft, settings, rate_limiter):
    account = payload.account_name
    async with await _group_reply_client(account, settings) as client:

        async def send(message_id: int, text: str):
            async def submit():
                return await client.send_message(
                    payload.chat_id,
                    text,
                    reply_to_message_id=message_id,
                    parse_mode=ParseMode.DISABLED,
                )

            return await rate_limiter.execute_unbound(
                account, submit, allow_retry=False, max_attempts=1
            )

        return await send_group_reply_draft(
            client,
            payload.chat_id,
            draft.candidate,
            draft.reply,
            workdir=settings.resolve_workdir(),
            account_name=account,
            storage_account_id=draft.storage_account_id,
            remind_after_days=draft.remind_after_days,
            send=send,
        )


@router.post("/confirm", response_model=AiGroupReplyConfirmResponse)
async def confirm_ai_group_reply(
    payload: AiGroupReplyConfirmRequest,
    response: Response,
    user: User = Depends(get_current_user),
):
    response.headers["Cache-Control"] = "no-store"
    settings = get_settings()
    account = payload.account_name
    key = _draft_key(user, payload, payload.draft_token)
    rate_limiter = get_gateway_runtime().rate_limiter
    try:
        async with acquire_account_lock_with_timeout(account, timeout=10.0):
            draft = _drafts.get(key)
            if (
                draft is None
                or not get_telegram_service().account_exists(account)
                or get_account_storage_id(account) != draft.storage_account_id
            ):
                raise HTTPException(409, "AI_GROUP_REPLY_DRAFT_UNAVAILABLE")
            config = (
                OpenAIConfigManager(settings.resolve_workdir())
                .resolve_reply_config()
                .config
            )
            if not confirmation_matches(
                config,
                payload.chat_id,
                confirmed_provider=draft.confirmed_provider,
                confirmed_model=draft.confirmed_model,
                confirmed_chat_id=payload.chat_id,
                confirmed_endpoint_fingerprint=draft.endpoint_fingerprint,
            ):
                raise HTTPException(400, "AI_GROUP_REPLY_CONFIRMATION_REQUIRED")
            rate_limiter.ensure_not_cooling_down(account)
            if _drafts.pop(key) is None:
                raise HTTPException(409, "AI_GROUP_REPLY_DRAFT_UNAVAILABLE")
            result = await asyncio.wait_for(
                _send_draft_with_account(payload, draft, settings, rate_limiter),
                timeout=30.0,
            )
            return AiGroupReplyConfirmResponse(
                status=result.status, reason=result.reason
            )
    except HTTPException:
        raise
    except AccountLockTimeout:
        reason = "Telegram 账号正在使用，请稍后重试"
    except FloodWaitActiveError:
        reason = "Telegram 账号正在冷却，请稍后重试"
    except errors.FloodWait as exc:
        rate_limiter.record_flood_wait(account, max(1, int(exc.value or 1)))
        reason = "Telegram 账号正在冷却，请稍后重试"
    except asyncio.TimeoutError:
        reason = "确认发送超时，请核对群聊与回复状态"
    except Exception:
        reason = "无法确认发送，请核对群聊与回复状态"
    return AiGroupReplyConfirmResponse(status="failed", reason=reason)


@router.get("/status", response_model=AiGroupReplyStatusResponse)
def get_ai_group_reply_status(account_name: str, chat_id: int):
    try:
        account_name = validate_storage_name(account_name, field_name="account_name")
        chat_id = validate_chat_id(chat_id)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    try:
        state = read_group_reply_state(
            get_settings().resolve_workdir(),
            get_account_storage_id(account_name),
            chat_id,
        )
    except (ValueError, OSError):
        raise HTTPException(500, "无法读取群聊回复状态") from None
    return AiGroupReplyStatusResponse(
        account_name=account_name,
        chat_id=chat_id,
        last_success_at=state.get("last_success_at"),
        last_success_message_id=state.get("last_success_message_id"),
        handled_count=len(state.get("handled", {})),
    )
