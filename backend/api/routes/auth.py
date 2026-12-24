from __future__ import annotations

import logging
import os
import re
from datetime import timedelta

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from backend.core import auth as auth_core
from backend.core.auth import (
    authenticate_user,
    create_access_token,
    get_user_by_username,
    revoke_user_tokens,
    verify_totp,
)
from backend.core.config import get_settings
from backend.core.database import get_db
from backend.core.rate_limit import (
    compose_rate_limit_key,
    get_client_identifier,
    get_rate_limiter,
)
from backend.core.security import rehash_user_password_if_needed, verify_password
from backend.core.totp import (
    TotpSecretError,
    consume_recovery_code,
    decrypt_totp_secret,
    migrate_legacy_totp_secret,
)
from backend.models.login_log import LoginLog
from backend.models.user import User
from backend.schemas.auth import (
    LoginRequest,
    PasskeyStatusResponse,
    TokenResponse,
    TOTPRequiredResponse,
    UserOut,
)

router = APIRouter()
logger = logging.getLogger("backend.auth")
rate_limiter = get_rate_limiter()

LOGIN_RATE_LIMIT_DETAIL = "Too many login attempts. Please try again later."
RESET_TOTP_RATE_LIMIT_DETAIL = "Too many TOTP reset attempts. Please try again later."


def _resolve_request_ip(request: Request) -> str:
    return get_client_identifier(request)[:64]


def _append_login_log(
    db: Session,
    *,
    username: str,
    request: Request,
    success: bool,
    detail: str,
) -> None:
    try:
        db.add(
            LoginLog(
                username=(username or "").strip() or "unknown",
                ip_address=_resolve_request_ip(request) or None,
                user_agent=(request.headers.get("user-agent", "") or "").strip()[:255]
                or None,
                detail=(detail or "").strip()[:255] or None,
                success=success,
            )
        )
        db.commit()
    except SQLAlchemyError as exc:
        logger.warning("登录日志持久化失败: %s", type(exc).__name__)
        db.rollback()
    except Exception as exc:
        db.rollback()
        logger.warning("登录日志持久化失败: %s", exc)


def _queue_login_notification(
    background_tasks: BackgroundTasks, request: Request, username: str
) -> None:
    try:
        from backend.services.config import get_config_service
        from backend.services.push_notifications import send_login_notification

        ip_address = _resolve_request_ip(request)
        settings = get_config_service().get_global_settings()
        background_tasks.add_task(
            send_login_notification,
            settings,
            username=username,
            ip_address=ip_address,
        )
    except Exception as exc:
        logger.warning("登录通知入队失败: %s", exc)


_TOTP_DIGITS_RE = re.compile(r"\d{6}")


def _verify_login_second_factor(db: Session, user: User, code: str) -> bool:
    """校验登录二步验证：支持 6 位 TOTP 或一次性恢复码。"""
    try:
        secret = decrypt_totp_secret(user.totp_secret)
    except TotpSecretError:
        logger.warning("TOTP 密钥解密失败，按验证失败处理 user_id=%s", user.id)
        return False
    if not secret:
        return False

    totp_candidate = code.strip().replace(" ", "")
    if _TOTP_DIGITS_RE.fullmatch(totp_candidate):
        if not verify_totp(secret, totp_candidate):
            return False
        # 旧版明文密钥仅在成功校验后迁移，失败不影响本次登录
        migrate_legacy_totp_secret(db, user, secret)
        return True

    if consume_recovery_code(db, user.id, code):
        migrate_legacy_totp_secret(db, user, secret)
        return True
    return False


class ResetTOTPRequest(BaseModel):
    """重置 TOTP 请求（通过密码验证）"""

    username: str
    password: str


class ResetTOTPResponse(BaseModel):
    """重置 TOTP 响应"""

    success: bool
    message: str


def check_login_rate_limit(payload: LoginRequest, request: Request) -> str:
    """登录前置限流拦截门禁：在解析数据库会话依赖之前执行，避免暴力撞库/洪水耗尽 DB 连接池。"""
    if getattr(request.state, "rate_limit_checked_auth.login", False):
        return getattr(request.state, "rate_limit_key_auth.login")
    login_key = compose_rate_limit_key(request, payload.username)
    try:
        rate_limiter.hit(
            scope="auth.login",
            key=login_key,
            max_attempts=5,
            window_seconds=300,
            block_seconds=900,
            detail=LOGIN_RATE_LIMIT_DETAIL,
        )
    except HTTPException as exc:
        if exc.status_code == status.HTTP_429_TOO_MANY_REQUESTS:
            logger.warning(
                "登录限流触发拦截: username=%s client_ip=%s detail=%s",
                payload.username,
                getattr(request.client, "host", "unknown"),
                exc.detail,
            )
        raise
    return login_key


@router.post("/login", response_model=TokenResponse | TOTPRequiredResponse)
def login(
    payload: LoginRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    login_key: str = Depends(check_login_rate_limit),
    db: Session = Depends(get_db),
):
    user = authenticate_user(db, payload.username, payload.password)
    if not user:
        _append_login_log(
            db,
            username=payload.username,
            request=request,
            success=False,
            detail="INVALID_USERNAME_OR_PASSWORD",
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password",
        )
    token_epoch = int(user.token_epoch or 1)
    if user.totp_secret:
        totp_code = (payload.totp_code or "").strip()
        if not totp_code:
            # 用户提交了正确密码，但前端尚未收集两步验证码（第一步挑战流程）
            # 不记为登录失败日志，也不应消除此前错误验证码的防爆破计数
            rate_limiter.discard_latest_attempt("auth.login", login_key)
            return TOTPRequiredResponse()
        if not _verify_login_second_factor(db, user, totp_code):
            _append_login_log(
                db,
                username=user.username,
                request=request,
                success=False,
                detail="TOTP_REQUIRED_OR_INVALID",
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="TOTP_INVALID",
            )
    rate_limiter.reset("auth.login", login_key)
    access_token = create_access_token(
        data={"sub": user.username},
        expires_delta=timedelta(hours=get_settings().access_token_expire_hours),
        token_epoch=token_epoch,
    )
    _queue_login_notification(background_tasks, request, user.username)
    _append_login_log(
        db,
        username=user.username,
        request=request,
        success=True,
        detail="LOGIN_SUCCESS",
    )
    return TokenResponse(access_token=access_token)


@router.get("/passkey/status", response_model=PasskeyStatusResponse)
def get_passkey_status() -> PasskeyStatusResponse:
    return PasskeyStatusResponse(enabled=get_settings().passkey.enabled)


@router.get("/me", response_model=UserOut)
def me(current_user: User = Depends(auth_core.get_current_user)):
    return current_user


def check_reset_totp_rate_limit(
    request: ResetTOTPRequest, http_request: Request
) -> str:
    """重置 TOTP 前置限流拦截门禁：在解析数据库会话依赖之前执行。"""
    if getattr(http_request.state, "rate_limit_checked_auth.reset_totp", False):
        return getattr(http_request.state, "rate_limit_key_auth.reset_totp")
    reset_key = compose_rate_limit_key(http_request, request.username)
    rate_limiter.hit(
        scope="auth.reset_totp",
        key=reset_key,
        max_attempts=5,
        window_seconds=600,
        block_seconds=1800,
        detail=RESET_TOTP_RATE_LIMIT_DETAIL,
    )
    return reset_key


@router.post("/reset-totp", response_model=ResetTOTPResponse)
def reset_totp(
    request: ResetTOTPRequest,
    http_request: Request,
    reset_key: str = Depends(check_reset_totp_rate_limit),
    db: Session = Depends(get_db),
):
    """
    强制重置 TOTP（用于解决用户启用了 TOTP 但无法登录的问题）。
    需要提供正确的用户名和密码。出于安全考虑，若已启用 TOTP，默认需环境配置 ALLOW_PASSWORD_ONLY_TOTP_RESET=true 授权。
    """

    user = get_user_by_username(db, request.username)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="用户名或密码错误"
        )

    if not verify_password(request.password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="用户名或密码错误"
        )
    rehash_user_password_if_needed(db, user, request.password)

    allow_reset = os.getenv("ALLOW_PASSWORD_ONLY_TOTP_RESET", "").lower() in (
        "1",
        "true",
        "yes",
    )
    if user.totp_secret and not allow_reset:
        logger.warning(
            "安全拦截：用户 %s 尝试仅通过密码重置两步验证，但系统未配置 ALLOW_PASSWORD_ONLY_TOTP_RESET=true",
            user.username,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "出于安全考虑，已禁止仅凭密码重置两步验证。"
                "若您遗失两步验证器，请使用命令行工具或在环境中设置 ALLOW_PASSWORD_ONLY_TOTP_RESET=true 进行应急重置。"
            ),
        )

    had_totp_enabled = bool(user.totp_secret)
    user.totp_secret = None
    user.totp_recovery_codes = None
    revoke_user_tokens(db, user)
    db.commit()
    try:
        from backend.api.routes.user import clear_pending_totp_secret

        clear_pending_totp_secret(user.id)
    except Exception as exc:
        # 清理会话内 TOTP 待验证状态失败不影响重置结果，但留痕便于排查
        logger.debug("清理 TOTP 待验证状态失败 user=%s: %s", user.id, exc)
    rate_limiter.reset("auth.reset_totp", reset_key)

    if not had_totp_enabled:
        return ResetTOTPResponse(
            success=True,
            message="该用户未启用两步验证，待确认设置已清理",
        )

    return ResetTOTPResponse(success=True, message="两步验证已重置，现在可以正常登录")
