from __future__ import annotations

import hashlib
import logging
import secrets
import time
from contextlib import contextmanager
from dataclasses import dataclass
from threading import Lock
from typing import Literal

from sqlalchemy import delete, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from backend.core.passkey_config import PasskeySettings
from backend.models.passkey import PasskeyCredential
from backend.models.user import User
from backend.utils.time import utc_now_naive

logger = logging.getLogger("backend.passkeys")


class InvalidPasskey(Exception):
    pass


class ChallengeCapacityExceeded(Exception):
    pass


class PasskeyDatabaseError(Exception):
    pass


@contextmanager
def protect_database(db: Session):
    """回滚失败的 Passkey 数据库操作，过滤异常中的语句、参数及堆栈。"""
    try:
        yield
    except SQLAlchemyError as exc:
        logger.error("Passkey 数据库操作失败: %s", type(exc).__name__)
        try:
            db.rollback()
        except SQLAlchemyError as rollback_exc:
            logger.error("Passkey 数据库回滚失败: %s", type(rollback_exc).__name__)
        raise PasskeyDatabaseError from None


@dataclass(frozen=True)
class RegistrationOwner:
    user_id: int
    token_epoch: int
    totp_enabled: bool

    @classmethod
    def from_user(cls, user: User) -> RegistrationOwner:
        return cls(user.id, user.token_epoch, bool(user.totp_secret))


@dataclass(frozen=True)
class _Challenge:
    challenge: bytes
    purpose: str
    rp_id: str
    owner: RegistrationOwner | None
    expires_at: float


Purpose = Literal["register", "login"]


class ChallengeStore:
    def __init__(self, capacity: int = 4096):
        self._entries: dict[str, _Challenge] = {}
        self._lock = Lock()
        self._capacity = capacity

    def issue(
        self,
        purpose: Purpose,
        settings: PasskeySettings,
        owner: RegistrationOwner | None = None,
    ) -> tuple[str, bytes]:
        with self._lock:
            now = time.monotonic()
            for key in [
                key for key, entry in self._entries.items() if entry.expires_at <= now
            ]:
                del self._entries[key]
            if len(self._entries) >= self._capacity:
                raise ChallengeCapacityExceeded
            ceremony_id = secrets.token_urlsafe(32)
            challenge = secrets.token_bytes(32)
            self._entries[ceremony_id] = _Challenge(
                challenge,
                purpose,
                settings.rp_id,
                owner,
                now + settings.challenge_ttl_seconds,
            )
        return ceremony_id, challenge

    def consume(
        self,
        ceremony_id: str,
        purpose: Purpose,
        settings: PasskeySettings,
        owner: RegistrationOwner | None = None,
    ) -> bytes:
        # 先移除再校验，错误的用途、归属或已过期的响应也只能尝试一次。
        with self._lock:
            entry = self._entries.pop(ceremony_id, None)
        if (
            entry is None
            or entry.expires_at <= time.monotonic()
            or entry.purpose != purpose
            or entry.rp_id != settings.rp_id
            or entry.owner != owner
        ):
            raise InvalidPasskey
        return entry.challenge

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def discard_user(self, user_id: int) -> None:
        with self._lock:
            for key in [
                key
                for key, entry in self._entries.items()
                if entry.owner is not None and entry.owner.user_id == user_id
            ]:
                del self._entries[key]


challenges = ChallengeStore()


def user_handle(user: User) -> bytes:
    # 与用户名解耦，账号改名后浏览器中的可发现凭据仍然有效。
    return hashlib.sha256(f"{user.id}:{user.created_at.isoformat()}".encode()).digest()


def user_credentials(user_id: int):
    return select(PasskeyCredential).where(PasskeyCredential.user_id == user_id)


def lock_user(db: Session, user_id: int, epoch: int | None = None) -> User:
    # PostgreSQL 对用户行加写锁，SQLite 在读取凭据前取得写锁。
    # 注册上限、撤销、计数器更新和 CLI 重置使用同一把锁。
    stmt = update(User).where(User.id == user_id).values(token_epoch=User.token_epoch)
    if epoch is not None:
        stmt = stmt.where(User.token_epoch == epoch)
    result = db.execute(stmt.execution_options(synchronize_session=False))
    if result.rowcount != 1:
        raise InvalidPasskey
    return db.get(User, user_id, populate_existing=True)


def verify_registration(
    payload: object, challenge: bytes, settings: PasskeySettings
) -> PasskeyCredential:
    if not isinstance(payload, dict):
        raise InvalidPasskey
    from webauthn import verify_registration_response
    from webauthn.helpers import (
        bytes_to_base64url,
        parse_client_data_json,
        parse_registration_credential_json,
    )
    from webauthn.helpers.exceptions import WebAuthnException
    from webauthn.helpers.structs import AuthenticatorTransport, CredentialDeviceType

    try:
        credential = parse_registration_credential_json(payload)
        if parse_client_data_json(credential.response.client_data_json).cross_origin:
            raise InvalidPasskey
        verified = verify_registration_response(
            credential=credential,
            expected_challenge=challenge,
            expected_rp_id=settings.rp_id,
            expected_origin=list(settings.origins),
            require_user_verification=True,
        )
        if (
            len(verified.credential_id) > 1023
            or verified.credential_id != credential.raw_id
        ):
            raise InvalidPasskey
    except (WebAuthnException, ValueError, TypeError, OverflowError) as exc:
        raise InvalidPasskey from exc

    transports = payload["response"].get("transports")
    valid_transports = {transport.value for transport in AuthenticatorTransport}
    return PasskeyCredential(
        credential_id=bytes_to_base64url(verified.credential_id),
        public_key=bytes_to_base64url(verified.credential_public_key),
        sign_count=verified.sign_count,
        aaguid=verified.aaguid,
        transports=(
            sorted(
                {
                    item
                    for item in transports
                    if isinstance(item, str) and item in valid_transports
                }
            )
            if isinstance(transports, list)
            else []
        ),
        backup_eligible=verified.credential_device_type
        == CredentialDeviceType.MULTI_DEVICE,
        backup_state=verified.credential_backed_up,
    )


def verify_login(
    db: Session, payload: object, challenge: bytes, settings: PasskeySettings
) -> User:
    if not isinstance(payload, dict):
        raise InvalidPasskey
    from webauthn import verify_authentication_response
    from webauthn.helpers import (
        base64url_to_bytes,
        bytes_to_base64url,
        parse_authentication_credential_json,
        parse_client_data_json,
    )
    from webauthn.helpers.exceptions import WebAuthnException
    from webauthn.helpers.structs import CredentialDeviceType

    invalid_webauthn = (WebAuthnException, ValueError, TypeError, OverflowError)
    try:
        assertion = parse_authentication_credential_json(payload)
        if not 0 < len(assertion.raw_id) <= 1023:
            raise InvalidPasskey
        if parse_client_data_json(assertion.response.client_data_json).cross_origin:
            raise InvalidPasskey
    except invalid_webauthn as exc:
        raise InvalidPasskey from exc

    credential_id = bytes_to_base64url(assertion.raw_id)
    record = db.scalar(
        select(PasskeyCredential).where(
            PasskeyCredential.credential_id == credential_id
        )
    )
    if record is None:
        raise InvalidPasskey
    user = db.get(User, record.user_id)
    handle = assertion.response.user_handle
    if user is None or (handle is not None and handle != user_handle(user)):
        raise InvalidPasskey

    try:
        verified = verify_authentication_response(
            credential=assertion,
            expected_challenge=challenge,
            expected_rp_id=settings.rp_id,
            expected_origin=list(settings.origins),
            credential_public_key=base64url_to_bytes(record.public_key),
            # 验签后按持久化的 BE 和最新计数器决定如何处理非递增。
            credential_current_sign_count=0,
            require_user_verification=True,
        )
    except invalid_webauthn as exc:
        raise InvalidPasskey from exc

    user = lock_user(db, user.id, user.token_epoch)
    # 验签期间可能发生撤销或另外一次认证。锁内读取最新状态。
    record = db.get(PasskeyCredential, record.id, populate_existing=True)
    if record is None or record.user_id != user.id:
        raise InvalidPasskey
    eligible = verified.credential_device_type == CredentialDeviceType.MULTI_DEVICE
    if eligible != record.backup_eligible:
        raise InvalidPasskey

    new_count = verified.new_sign_count
    if record.sign_count and new_count <= record.sign_count:
        logger.warning(
            "Passkey 签名计数未递增 credential_pk=%s backup_eligible=%s",
            record.id,
            record.backup_eligible,
        )
        if not record.backup_eligible:
            raise InvalidPasskey

    record.sign_count = max(record.sign_count, new_count)
    record.backup_state = verified.credential_backed_up
    record.last_used_at = utc_now_naive()
    return user


def delete_user_passkeys(db: Session, user_id: int) -> None:
    db.execute(delete(PasskeyCredential).where(PasskeyCredential.user_id == user_id))
