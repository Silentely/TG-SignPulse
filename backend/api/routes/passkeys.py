from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Request,
    Response,
)
from fastapi.routing import APIRoute
from pydantic import BaseModel, StrictStr
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.api.routes.auth import (
    _append_login_log,
    _queue_login_notification,
    _verify_login_second_factor,
)
from backend.core.auth import create_access_token, get_current_user, revoke_user_tokens
from backend.core.config import get_settings
from backend.core.database import get_db
from backend.core.passkey_config import PasskeySettings
from backend.core.rate_limit import compose_rate_limit_key, get_rate_limiter
from backend.core.security import rehash_user_password_if_needed, verify_password
from backend.models.passkey import PasskeyCredential
from backend.models.user import User
from backend.schemas.auth import TokenResponse
from backend.services import passkeys
from backend.services.passkeys import InvalidPasskey, RegistrationOwner


class _PasskeyRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            if not get_settings().passkey.enabled:
                raise HTTPException(404, "Not Found")
            return await handler(request)

        return handle


router = APIRouter(route_class=_PasskeyRoute)
rate_limiter = get_rate_limiter()


class StepUp(BaseModel):
    password: StrictStr
    totp_code: StrictStr | None = None


class CeremonyResponse(BaseModel):
    ceremony_id: StrictStr
    credential: object = None


class RegistrationResponse(CeremonyResponse):
    name: object = None


class RenamePasskey(BaseModel):
    name: StrictStr


class PasskeyOptions(BaseModel):
    ceremony_id: str
    options: dict


class PasskeyOut(BaseModel):
    id: int
    name: str
    aaguid: str
    transports: list[str]
    backup_eligible: bool
    backup_state: bool
    created_at: datetime
    last_used_at: datetime | None

    @classmethod
    def from_record(cls, record: PasskeyCredential) -> PasskeyOut:
        return cls(
            id=record.id,
            name=record.name,
            aaguid=record.aaguid,
            transports=record.transports,
            backup_eligible=record.backup_eligible,
            backup_state=record.backup_state,
            created_at=record.created_at,
            last_used_at=record.last_used_at,
        )


def _invalid() -> HTTPException:
    return HTTPException(401, "PASSKEY_INVALID")


def _passkey_db(db: Session = Depends(get_db)):
    try:
        with passkeys.protect_database(db):
            yield db
    except passkeys.PasskeyDatabaseError:
        raise HTTPException(500, "Internal Server Error") from None


def _rate_limit(request: Request, scope: str, user: User | None = None) -> str:
    key = compose_rate_limit_key(request, str(user.id) if user is not None else "")
    rate_limiter.hit(
        scope=scope,
        key=key,
        max_attempts=10 if user is None else 5,
        window_seconds=300 if user is None else 600,
        block_seconds=900,
        detail="Too many Passkey attempts. Please try again later.",
    )
    return key


def _limit_login_verify(request: Request) -> str:
    return _rate_limit(request, "passkey.login.verify")


def _step_up(db: Session, user: User, payload: StepUp) -> RegistrationOwner:
    owner = RegistrationOwner.from_user(user)
    if not verify_password(payload.password, user.password_hash):
        raise _invalid()
    rehash_user_password_if_needed(db, user, payload.password)
    if owner.totp_enabled and not (
        payload.totp_code and _verify_login_second_factor(db, user, payload.totp_code)
    ):
        raise _invalid()
    return owner


def _issue(
    purpose: passkeys.Purpose,
    settings: PasskeySettings,
    owner: RegistrationOwner | None = None,
) -> tuple[str, bytes]:
    try:
        return passkeys.challenges.issue(purpose, settings, owner)
    except passkeys.ChallengeCapacityExceeded:
        raise HTTPException(503, "Passkey challenge capacity exceeded") from None


def _check_capacity(count: int, settings: PasskeySettings) -> None:
    if count >= settings.max_per_user:
        raise HTTPException(409, "PASSKEY_LIMIT_REACHED")


def _name(value: object) -> str:
    name = value.strip() if isinstance(value, str) else ""
    if not 1 <= len(name) <= 100 or not name.isprintable():
        raise HTTPException(422, "PASSKEY_NAME_INVALID")
    return name


def _owned_credential(db: Session, user: User, credential_pk: int) -> PasskeyCredential:
    record = db.scalar(
        passkeys.user_credentials(user.id).where(PasskeyCredential.id == credential_pk)
    )
    if record is None:
        raise HTTPException(404, "Not Found")
    return record


@router.post("/user/passkeys/options", response_model=PasskeyOptions)
def registration_options(
    payload: StepUp,
    request: Request,
    db: Session = Depends(_passkey_db),
    user: User = Depends(get_current_user),
):
    _rate_limit(request, "passkey.register.options", user)
    settings = get_settings().passkey
    records = db.scalars(passkeys.user_credentials(user.id)).all()
    _check_capacity(len(records), settings)
    owner = _step_up(db, user, payload)
    ceremony_id, challenge = _issue("register", settings, owner)
    from webauthn import generate_registration_options
    from webauthn.helpers import base64url_to_bytes, options_to_json_dict
    from webauthn.helpers.structs import (
        AttestationConveyancePreference,
        AuthenticatorSelectionCriteria,
        PublicKeyCredentialDescriptor,
        ResidentKeyRequirement,
        UserVerificationRequirement,
    )

    options = generate_registration_options(
        rp_id=settings.rp_id,
        rp_name=settings.rp_name,
        user_id=passkeys.user_handle(user),
        user_name=user.username,
        challenge=challenge,
        timeout=settings.timeout_ms,
        attestation=AttestationConveyancePreference.NONE,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,
            require_resident_key=True,
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
        exclude_credentials=[
            PublicKeyCredentialDescriptor(id=base64url_to_bytes(record.credential_id))
            for record in records
        ],
    )
    return PasskeyOptions(
        ceremony_id=ceremony_id, options=options_to_json_dict(options)
    )


@router.post("/user/passkeys", response_model=PasskeyOut, status_code=201)
def register(
    payload: RegistrationResponse,
    request: Request,
    db: Session = Depends(_passkey_db),
    user: User = Depends(get_current_user),
):
    key = _rate_limit(request, "passkey.register.finish", user)
    settings = get_settings().passkey
    owner = RegistrationOwner.from_user(user)
    try:
        challenge = passkeys.challenges.consume(
            payload.ceremony_id, "register", settings, owner
        )
        record = passkeys.verify_registration(payload.credential, challenge, settings)
        user = passkeys.lock_user(db, user.id, owner.token_epoch)
        username = user.username
        if RegistrationOwner.from_user(user) != owner:
            raise InvalidPasskey
    except InvalidPasskey:
        raise _invalid() from None

    record.user_id = user.id
    record.name = "Passkey" if payload.name is None else _name(payload.name)
    count = db.scalar(
        select(func.count()).select_from(passkeys.user_credentials(user.id).subquery())
    )
    _check_capacity(count, settings)
    db.add(record)
    try:
        db.flush()
        result = PasskeyOut.from_record(record)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise _invalid() from None

    _append_login_log(
        db,
        username=username,
        request=request,
        success=True,
        detail="PASSKEY_REGISTERED",
    )
    rate_limiter.reset("passkey.register.options", key)
    rate_limiter.reset("passkey.register.finish", key)
    return result


@router.get("/user/passkeys", response_model=list[PasskeyOut])
def list_passkeys(
    db: Session = Depends(_passkey_db), user: User = Depends(get_current_user)
):
    records = db.scalars(
        passkeys.user_credentials(user.id).order_by(PasskeyCredential.id)
    )
    return [PasskeyOut.from_record(record) for record in records]


@router.patch("/user/passkeys/{credential_pk}", response_model=PasskeyOut)
def rename(
    credential_pk: int,
    payload: RenamePasskey,
    request: Request,
    db: Session = Depends(_passkey_db),
    user: User = Depends(get_current_user),
):
    try:
        user = passkeys.lock_user(db, user.id, user.token_epoch)
    except InvalidPasskey:
        raise _invalid() from None
    record = _owned_credential(db, user, credential_pk)
    record.name = _name(payload.name)
    result = PasskeyOut.from_record(record)
    username = user.username
    db.commit()
    _append_login_log(
        db, username=username, request=request, success=True, detail="PASSKEY_RENAMED"
    )
    return result


@router.delete("/user/passkeys/{credential_pk}", status_code=204)
def revoke(
    credential_pk: int,
    payload: StepUp,
    request: Request,
    db: Session = Depends(_passkey_db),
    user: User = Depends(get_current_user),
):
    key = _rate_limit(request, "passkey.revoke", user)
    owner = _step_up(db, user, payload)
    try:
        user = passkeys.lock_user(db, owner.user_id, owner.token_epoch)
        if RegistrationOwner.from_user(user) != owner:
            raise InvalidPasskey
    except InvalidPasskey:
        raise _invalid() from None

    username = user.username
    db.delete(_owned_credential(db, user, credential_pk))
    revoke_user_tokens(db, user)
    passkeys.challenges.discard_user(owner.user_id)
    _append_login_log(
        db, username=username, request=request, success=True, detail="PASSKEY_REVOKED"
    )
    rate_limiter.reset("passkey.revoke", key)
    return Response(status_code=204)


@router.post("/auth/passkey/options", response_model=PasskeyOptions)
def authentication_options(request: Request):
    _rate_limit(request, "passkey.login.options")
    settings = get_settings().passkey
    ceremony_id, challenge = _issue("login", settings)
    from webauthn import generate_authentication_options
    from webauthn.helpers import options_to_json_dict
    from webauthn.helpers.structs import UserVerificationRequirement

    options = generate_authentication_options(
        rp_id=settings.rp_id,
        challenge=challenge,
        timeout=settings.timeout_ms,
        allow_credentials=[],
        user_verification=UserVerificationRequirement.REQUIRED,
    )
    return PasskeyOptions(
        ceremony_id=ceremony_id, options=options_to_json_dict(options)
    )


@router.post("/auth/passkey/verify", response_model=TokenResponse)
def login(
    payload: CeremonyResponse,
    request: Request,
    background_tasks: BackgroundTasks,
    key: str = Depends(_limit_login_verify),
    db: Session = Depends(_passkey_db),
):
    settings = get_settings()
    try:
        challenge = passkeys.challenges.consume(
            payload.ceremony_id, "login", settings.passkey
        )
        user = passkeys.verify_login(
            db, payload.credential, challenge, settings.passkey
        )
        username, epoch = user.username, int(user.token_epoch or 1)
        db.commit()
    except InvalidPasskey:
        db.rollback()
        _append_login_log(
            db,
            username="unknown",
            request=request,
            success=False,
            detail="PASSKEY_LOGIN_FAILED",
        )
        raise _invalid() from None

    token = create_access_token(
        data={"sub": username},
        token_epoch=epoch,
        expires_delta=timedelta(hours=settings.access_token_expire_hours),
    )
    _queue_login_notification(background_tasks, request, username)
    _append_login_log(
        db,
        username=username,
        request=request,
        success=True,
        detail="PASSKEY_LOGIN_SUCCESS",
    )
    rate_limiter.reset("passkey.login.options", key)
    rate_limiter.reset("passkey.login.verify", key)
    return TokenResponse(access_token=token)
