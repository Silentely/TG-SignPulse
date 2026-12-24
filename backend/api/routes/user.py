from __future__ import annotations

import io
import logging
import time
from dataclasses import dataclass
from typing import List, Optional

import pyotp
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import update
from sqlalchemy.orm import Session

from backend.core.auth import (
    create_access_token,
    get_current_user,
    get_user_by_username,
    revoke_user_tokens,
    verify_totp,
)
from backend.core.database import get_db
from backend.core.rate_limit import get_client_identifier, get_rate_limiter
from backend.core.security import (
    hash_password,
    rehash_user_password_if_needed,
    verify_password,
)
from backend.core.totp import (
    TotpSecretError,
    build_recovery_records,
    decrypt_totp_secret,
    encrypt_totp_secret,
    generate_recovery_codes,
    recovery_codes_remaining,
    serialize_recovery_records,
)
from backend.models.user import User
from backend.services.users import cleanup_bootstrap_password_file

try:
    import qrcode
except Exception:  # pragma: no cover - optional dependency fallback
    qrcode = None

router = APIRouter()
logger = logging.getLogger("backend.user")
rate_limiter = get_rate_limiter()

_FALLBACK_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc`\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)
_PENDING_TOTP_TTL_SECONDS = 10 * 60


@dataclass
class PendingTOTPSecret:
    secret: str
    created_at: float


_pending_totp_secrets: dict[int, PendingTOTPSecret] = {}


def _cleanup_expired_pending_totp_secrets(now: Optional[float] = None) -> None:
    current = time.monotonic() if now is None else now
    expired_user_ids = [
        user_id
        for user_id, entry in _pending_totp_secrets.items()
        if current - entry.created_at >= _PENDING_TOTP_TTL_SECONDS
    ]
    for user_id in expired_user_ids:
        _pending_totp_secrets.pop(user_id, None)


def _set_pending_totp_secret(user_id: int, secret: str) -> None:
    _cleanup_expired_pending_totp_secrets()
    _pending_totp_secrets[user_id] = PendingTOTPSecret(
        secret=secret,
        created_at=time.monotonic(),
    )


def get_pending_totp_secret(user_id: int) -> Optional[str]:
    _cleanup_expired_pending_totp_secrets()
    entry = _pending_totp_secrets.get(user_id)
    if entry is None:
        return None
    return entry.secret


def clear_pending_totp_secret(user_id: int) -> None:
    _pending_totp_secrets.pop(user_id, None)


class ChangePasswordRequest(BaseModel):
    old_password: str
    new_password: str


class ChangePasswordResponse(BaseModel):
    success: bool
    message: str


class ChangeUsernameRequest(BaseModel):
    new_username: str
    password: str


class ChangeUsernameResponse(BaseModel):
    success: bool
    message: str
    access_token: Optional[str] = None


class TOTPStatusResponse(BaseModel):
    enabled: bool
    secret: Optional[str] = None
    recovery_codes_remaining: int = 0


class EnableTOTPRequest(BaseModel):
    totp_code: str


class EnableTOTPResponse(BaseModel):
    success: bool
    message: str
    recovery_codes: List[str] = Field(default_factory=list)


class DisableTOTPRequest(BaseModel):
    totp_code: str


class DisableTOTPResponse(BaseModel):
    success: bool
    message: str


class RegenerateRecoveryCodesRequest(BaseModel):
    password: str


class RegenerateRecoveryCodesResponse(BaseModel):
    success: bool
    message: str
    recovery_codes: List[str] = Field(default_factory=list)
    recovery_codes_remaining: int = 0


@router.put("/password", response_model=ChangePasswordResponse)
def change_password(
    request: ChangePasswordRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not verify_password(request.old_password, current_user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="旧密码错误",
        )

    if not request.new_password or len(request.new_password) < 6:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="新密码长度不能少于 6 位",
        )

    current_user.password_hash = hash_password(request.new_password)
    # 修改密码后立即自增 token_epoch，吊销此前的所有 JWT 令牌
    revoke_user_tokens(db, current_user)
    cleanup_bootstrap_password_file()

    return ChangePasswordResponse(
        success=True,
        message="密码修改成功，其他已登录会话已失效，请重新登录",
    )


@router.put("/username", response_model=ChangeUsernameResponse)
def change_username(
    request: ChangeUsernameRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    new_username = request.new_username.strip()
    if not new_username:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="用户名不能为空",
        )

    if len(new_username) < 3 or len(new_username) > 32:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="用户名长度必须在 3 到 32 个字符之间",
        )

    if not verify_password(request.password, current_user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="密码错误",
        )
    rehash_user_password_if_needed(db, current_user, request.password)

    if new_username == current_user.username:
        return ChangeUsernameResponse(success=True, message="用户名未变更")

    existing = get_user_by_username(db, new_username)
    if existing and existing.id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="用户名已被使用",
        )

    current_user.username = new_username
    db.commit()

    access_token = create_access_token(
        data={"sub": current_user.username},
        token_epoch=int(current_user.token_epoch or 1),
    )

    return ChangeUsernameResponse(
        success=True,
        message="用户名修改成功",
        access_token=access_token,
    )


@router.post("/logout", response_model=ChangePasswordResponse)
def logout(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """主动登出：自增令牌世代号，使当前会话及其他已签发令牌全部失效。"""
    revoke_user_tokens(db, current_user)
    return ChangePasswordResponse(success=True, message="已登出，令牌已吊销")


@router.get("/totp/status", response_model=TOTPStatusResponse)
def get_totp_status(current_user: User = Depends(get_current_user)):
    return TOTPStatusResponse(
        enabled=bool(current_user.totp_secret),
        secret=None,
        recovery_codes_remaining=recovery_codes_remaining(
            current_user.totp_recovery_codes
        ),
    )


@router.post("/totp/setup", response_model=TOTPStatusResponse)
def setup_totp(response: Response, current_user: User = Depends(get_current_user)):
    if current_user.totp_secret:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="2FA 已启用，如需重新设置请先禁用",
        )

    secret = pyotp.random_base32()
    _set_pending_totp_secret(current_user.id, secret)
    response.headers["Cache-Control"] = "no-store"
    return TOTPStatusResponse(enabled=False, secret=secret)


@router.get("/totp/qrcode")
def get_totp_qrcode(
    current_user: User = Depends(get_current_user),
):

    secret = (
        None if current_user.totp_secret else get_pending_totp_secret(current_user.id)
    )
    if not secret:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="请先调用 /totp/setup 设置 2FA",
        )

    totp = pyotp.TOTP(secret)
    uri = totp.provisioning_uri(name=current_user.username, issuer_name="tg-signer")

    if qrcode is None:
        img_io = io.BytesIO(_FALLBACK_PNG)
    else:
        qr = qrcode.QRCode(version=1, box_size=10, border=5)
        qr.add_data(uri)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        img_io = io.BytesIO()
        img.save(img_io, "PNG")
        img_io.seek(0)

    return StreamingResponse(
        img_io, media_type="image/png", headers={"Cache-Control": "no-store"}
    )


@router.post("/totp/enable", response_model=EnableTOTPResponse)
def enable_totp(
    request: EnableTOTPRequest,
    response: Response,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    pending_secret = get_pending_totp_secret(current_user.id)
    if not pending_secret:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="2FA 设置已过期，请重新执行 setup",
        )

    if not verify_totp(pending_secret, request.totp_code):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="验证码错误",
        )

    user_id = current_user.id
    recovery_codes = generate_recovery_codes()
    try:
        encrypted_secret = encrypt_totp_secret(pending_secret)
        recovery_records = build_recovery_records(recovery_codes)
    except Exception:
        logger.warning("启用两步验证时生成加密配置失败 user_id=%s", user_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="无法保存两步验证配置，请检查 APP_SECRET_KEY 配置",
        )

    try:
        result = db.execute(
            update(User)
            .where(User.id == user_id, User.totp_secret.is_(None))
            .values(
                totp_secret=encrypted_secret,
                totp_recovery_codes=serialize_recovery_records(recovery_records),
            )
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="2FA 已启用，如需重新设置请先禁用",
            )
        db.commit()
    except HTTPException:
        raise
    except Exception:
        db.rollback()
        logger.warning("启用两步验证时保存失败 user_id=%s", user_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="两步验证配置保存失败，请稍后重试",
        )
    clear_pending_totp_secret(user_id)
    response.headers["Cache-Control"] = "no-store"

    return EnableTOTPResponse(
        success=True,
        message="两步验证已启用",
        recovery_codes=recovery_codes,
    )


@router.post("/totp/cancel", response_model=DisableTOTPResponse)
def cancel_totp_setup(current_user: User = Depends(get_current_user)):
    clear_pending_totp_secret(current_user.id)
    return DisableTOTPResponse(success=True, message="2FA 设置已取消")


@router.post("/totp/disable", response_model=DisableTOTPResponse)
def disable_totp(
    request: DisableTOTPRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not current_user.totp_secret:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="2FA 未启用",
        )

    try:
        current_secret = decrypt_totp_secret(current_user.totp_secret)
    except TotpSecretError:
        current_secret = None
    if not current_secret or not verify_totp(current_secret, request.totp_code):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="验证码错误",
        )

    user_id = current_user.id
    current_user.totp_secret = None
    current_user.totp_recovery_codes = None
    revoke_user_tokens(db, current_user)
    db.commit()
    clear_pending_totp_secret(user_id)

    return DisableTOTPResponse(success=True, message="两步验证已禁用")


@router.post("/totp/reset", response_model=DisableTOTPResponse)
def reset_totp(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if current_user.totp_secret:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="已启用两步验证的用户无法直接重置，请调用 /totp/disable 进行验证关闭",
        )
    current_user.totp_secret = None
    current_user.totp_recovery_codes = None
    revoke_user_tokens(db, current_user)
    db.commit()
    clear_pending_totp_secret(current_user.id)
    return DisableTOTPResponse(success=True, message="两步验证已重置")


@router.post(
    "/totp/recovery-codes/regenerate",
    response_model=RegenerateRecoveryCodesResponse,
)
def regenerate_recovery_codes(
    request: RegenerateRecoveryCodesRequest,
    http_request: Request,
    response: Response,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """校验当前密码后重新生成一次性恢复码，旧恢复码立即失效。"""
    user_id = current_user.id
    rate_key = f"{get_client_identifier(http_request)}|{user_id}"
    rate_limiter.hit(
        scope="user.totp_recovery.regenerate",
        key=rate_key,
        max_attempts=5,
        window_seconds=600,
        block_seconds=900,
        detail="Too many recovery code regeneration attempts. Please try again later.",
    )

    if not current_user.totp_secret:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="2FA 未启用",
        )
    if not verify_password(request.password or "", current_user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="密码错误",
        )
    rehash_user_password_if_needed(db, current_user, request.password or "")

    recovery_codes = generate_recovery_codes()
    try:
        recovery_records = build_recovery_records(recovery_codes)
    except Exception:
        logger.warning("重新生成恢复码失败 user_id=%s", user_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="恢复码生成失败，请稍后重试",
        )

    try:
        result = db.execute(
            update(User)
            .where(
                User.id == user_id,
                User.totp_secret == current_user.totp_secret,
                User.token_epoch == current_user.token_epoch,
            )
            .values(totp_recovery_codes=serialize_recovery_records(recovery_records))
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="两步验证配置已变更，请刷新后重试",
            )
        db.commit()
    except HTTPException:
        raise
    except Exception:
        db.rollback()
        logger.warning("保存重新生成的恢复码失败 user_id=%s", user_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="恢复码保存失败，请稍后重试",
        )
    rate_limiter.reset("user.totp_recovery.regenerate", rate_key)
    response.headers["Cache-Control"] = "no-store"
    return RegenerateRecoveryCodesResponse(
        success=True,
        message="恢复码已重新生成，旧恢复码已失效",
        recovery_codes=recovery_codes,
        recovery_codes_remaining=len(recovery_codes),
    )
