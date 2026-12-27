from __future__ import annotations

import hashlib
import json
import secrets
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import cbor2
import pyotp
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url

from backend.core import database
from backend.core.auth import create_access_token, revoke_user_tokens
from backend.core.config import Settings, get_settings
from backend.core.security import hash_password
from backend.core.totp import (
    build_recovery_records,
    generate_recovery_codes,
    serialize_recovery_records,
)
from backend.models.login_log import LoginLog
from backend.models.passkey import PasskeyCredential
from backend.models.user import User
from backend.services import passkeys
from scripts.reset_user_passkeys import reset_passkeys_for_user

USER_PATH = "/api/user/passkeys"
LOGIN_PATH = "/api/auth/passkey"
ORIGIN = "https://sign.example.test"
RP_ID = "sign.example.test"
PASSWORD = "passkey-test-password"


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def test_app_import_defers_webauthn_until_passkey_request(
    isolated_env, configured_passkeys
):
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys

from fastapi.testclient import TestClient

from backend.main import app

assert not any(name.partition(".")[0] == "webauthn" for name in sys.modules)
response = TestClient(app).post("/api/auth/passkey/options")
assert response.status_code == 200, response.text
assert response.json()["options"]["userVerification"] == "required"
assert "webauthn" in sys.modules
""",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


@pytest.fixture
def configured_passkeys(monkeypatch):
    monkeypatch.setenv("APP_PASSKEY_ENABLED", "1")
    monkeypatch.setenv("APP_PASSKEY_RP_ID", RP_ID)
    monkeypatch.setenv("APP_PASSKEY_ORIGINS", ORIGIN)
    get_settings.cache_clear()
    passkeys.challenges.clear()
    yield
    passkeys.challenges.clear()
    get_settings.cache_clear()


@pytest.fixture
def enabled(client, configured_passkeys):
    return client


@pytest.fixture
def account(db_session):
    user = User(username="passkey-user", password_hash=hash_password(PASSWORD))
    db_session.add(user)
    db_session.commit()
    return user


class Authenticator:
    """软件身份验证器。用真实 COSE 公钥及 ECDSA 断言检验库的集成。"""

    def __init__(self, backup_eligible=False):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.raw_id = secrets.token_bytes(32)
        self.encoded_id = bytes_to_base64url(self.raw_id)
        self.backup_eligible = backup_eligible

    def _payload(
        self,
        ceremony,
        *,
        registration=False,
        rp_id=RP_ID,
        origin=ORIGIN,
        uv=True,
        backed_up=False,
        count=0,
        cross_origin=False,
    ):
        client_data = json.dumps(
            {
                "type": "webauthn.create" if registration else "webauthn.get",
                "challenge": ceremony["options"]["challenge"],
                "origin": origin,
                "crossOrigin": cross_origin,
            }
        ).encode()
        flags = 0x01
        if uv:
            flags |= 0x04
        if self.backup_eligible:
            flags |= 0x08
        if backed_up:
            flags |= 0x10
        if registration:
            flags |= 0x40
        auth_data = (
            hashlib.sha256(rp_id.encode()).digest()
            + bytes([flags])
            + count.to_bytes(4, "big")
        )
        payload = {
            "id": self.encoded_id,
            "rawId": self.encoded_id,
            "type": "public-key",
            "response": {"clientDataJSON": bytes_to_base64url(client_data)},
        }
        return payload, client_data, auth_data

    def registration(self, ceremony, **kwargs):
        payload, _, auth_data = self._payload(ceremony, registration=True, **kwargs)
        numbers = self.key.public_key().public_numbers()
        cose = {
            1: 2,
            3: -7,
            -1: 1,
            -2: numbers.x.to_bytes(32, "big"),
            -3: numbers.y.to_bytes(32, "big"),
        }
        attested_data = b"\0" * 16 + len(self.raw_id).to_bytes(2, "big") + self.raw_id
        attestation = cbor2.dumps(
            {
                "fmt": "none",
                "attStmt": {},
                "authData": auth_data + attested_data + cbor2.dumps(cose),
            }
        )
        payload["response"].update(
            attestationObject=bytes_to_base64url(attestation),
            transports=["usb", "unknown", "internal", "usb", {}],
        )
        return payload

    def assertion(self, ceremony, *, user_handle=None, **kwargs):
        payload, client_data, auth_data = self._payload(ceremony, **kwargs)
        signature = self.key.sign(
            auth_data + hashlib.sha256(client_data).digest(), ec.ECDSA(hashes.SHA256())
        )
        payload["response"].update(
            signature=bytes_to_base64url(signature),
            authenticatorData=bytes_to_base64url(auth_data),
            userHandle=user_handle,
        )
        return payload


def _registration_options(client, headers, **step_up):
    response = client.post(
        f"{USER_PATH}/options", headers=headers, json={"password": PASSWORD, **step_up}
    )
    assert response.status_code == 200, response.text
    return response.json()


def _login_options(client):
    response = client.post(f"{LOGIN_PATH}/options", headers={"Host": "ignored.invalid"})
    assert response.status_code == 200, response.text
    return response.json()


def _finish(client, path, ceremony, credential, **kwargs):
    return client.post(
        path,
        json={"ceremony_id": ceremony["ceremony_id"], "credential": credential},
        **kwargs,
    )


def _register(client, account, authenticator, **kwargs):
    headers = _auth(create_access_token({"sub": account.username}))
    ceremony = _registration_options(client, headers, **kwargs)
    result = _finish(
        client,
        USER_PATH,
        ceremony,
        authenticator.registration(ceremony),
        headers=headers,
    )
    assert result.status_code == 201, result.text
    return headers, ceremony, result.json()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("APP_PASSKEY_RP_ID", ""),
        ("APP_PASSKEY_RP_ID", "intranet"),
        ("APP_PASSKEY_RP_ID", "127.0.0.1"),
        ("APP_PASSKEY_RP_ID", "192.168.1.1"),
        ("APP_PASSKEY_RP_ID", "https://sign.example.test"),
        ("APP_PASSKEY_RP_ID", "sign.example.test:8080"),
        ("APP_PASSKEY_RP_ID", "*.example.test"),
        ("APP_PASSKEY_ORIGINS", ""),
        ("APP_PASSKEY_ORIGINS", "http://sign.example.test"),
        ("APP_PASSKEY_ORIGINS", "https://notsign.example.test"),
        ("APP_PASSKEY_ORIGINS", "https://sign.example.test.evil.test"),
        ("APP_PASSKEY_ORIGINS", "https://*.sign.example.test"),
        ("APP_PASSKEY_ORIGINS", "https://sign.example.test/"),
        ("APP_PASSKEY_ORIGINS", "https://sign.example.test:443"),
        ("APP_PASSKEY_ORIGINS", "https://sign.example.test:65536"),
        ("APP_PASSKEY_ORIGINS", "https://x@sign.example.test"),
        ("APP_PASSKEY_ORIGINS", "https://127.0.0.1"),
        ("APP_PASSKEY_POLICY", "required"),
        ("APP_PASSKEY_TIMEOUT_MS", "nope"),
        ("APP_PASSKEY_CHALLENGE_TTL_SECONDS", "0"),
        ("APP_PASSKEY_MAX_PER_USER", "-1"),
    ],
)
def test_config_rejects_invalid_enabled_values(monkeypatch, key, value):
    monkeypatch.setenv("APP_PASSKEY_ENABLED", "1")
    monkeypatch.setenv("APP_PASSKEY_RP_ID", RP_ID)
    monkeypatch.setenv("APP_PASSKEY_ORIGINS", ORIGIN)
    monkeypatch.setenv(key, value)
    with pytest.raises(ValueError, match=key):
        Settings.from_environment()


@pytest.mark.parametrize(
    ("rp_id", "host"),
    [
        ("co.uk", "sign.example.co.uk"),
        ("com.cn", "sign.example.com.cn"),
        ("github.io", "example.github.io"),
        ("foo.ck", "example.foo.ck"),
        ("uk", "example.uk"),
    ],
)
def test_psl_rejects_public_suffix_as_rp_id(rp_id, host):
    with pytest.raises(ValueError, match="APP_PASSKEY_RP_ID"):
        passkeys.PasskeySettings.from_environment(
            {
                "APP_PASSKEY_ENABLED": "1",
                "APP_PASSKEY_RP_ID": rp_id,
                "APP_PASSKEY_ORIGINS": f"https://{host}",
            }
        )


@pytest.mark.parametrize(
    ("rp_id", "host", "accepted"),
    [
        ("example.co.uk", "sign.example.co.uk", True),
        ("sign.example.co.uk", "sign.example.co.uk", True),
        ("sign.example.co.uk", "other.example.co.uk", False),
        ("example.github.io", "sign.example.github.io", True),
        ("amazonaws.com", "us-east-1.amazonaws.com", False),
        ("amazonaws.com", "tenant.us-east-1.amazonaws.com", False),
        ("www.ck", "sign.www.ck", True),
        ("example.foo.ck", "sign.example.foo.ck", True),
        ("example.test", "sign.example.test", True),
        ("localhost", "sign.localhost", False),
    ],
)
def test_psl_origin_matches_rp_within_registrable_domain(rp_id, host, accepted):
    env = {
        "APP_PASSKEY_ENABLED": "1",
        "APP_PASSKEY_RP_ID": rp_id,
        "APP_PASSKEY_ORIGINS": f"https://{host}",
    }
    if accepted:
        settings = passkeys.PasskeySettings.from_environment(env)
        assert settings.rp_id == rp_id
        assert settings.origins == (f"https://{host}",)
    else:
        with pytest.raises(ValueError, match="APP_PASSKEY_ORIGINS"):
            passkeys.PasskeySettings.from_environment(env)


@pytest.mark.parametrize("label", ["xn--a", "xn--0", "xn--ascii-"])
def test_rejects_invalid_idna_labels_in_rp_and_origin(label):
    host = f"{label}.example.com"
    env = {
        "APP_PASSKEY_ENABLED": "1",
        "APP_PASSKEY_RP_ID": host,
        "APP_PASSKEY_ORIGINS": f"https://{host}",
    }
    with pytest.raises(ValueError, match="APP_PASSKEY_RP_ID"):
        passkeys.PasskeySettings.from_environment(env)

    env["APP_PASSKEY_RP_ID"] = "example.com"
    with pytest.raises(ValueError, match="APP_PASSKEY_ORIGINS"):
        passkeys.PasskeySettings.from_environment(env)


@pytest.mark.parametrize("rp_id", ["example.com", "xn--bcher-kva.example.com"])
def test_accepts_canonical_punycode_in_rp_and_origin(rp_id):
    origin = "https://xn--bcher-kva.example.com"
    settings = passkeys.PasskeySettings.from_environment(
        {
            "APP_PASSKEY_ENABLED": "1",
            "APP_PASSKEY_RP_ID": rp_id,
            "APP_PASSKEY_ORIGINS": origin,
        }
    )
    assert settings.rp_id == rp_id
    assert settings.origins == (origin,)


def test_localhost_and_config_defaults(monkeypatch):
    monkeypatch.setenv("APP_PASSKEY_ENABLED", "1")
    monkeypatch.setenv("APP_PASSKEY_RP_ID", "localhost")
    monkeypatch.setenv("APP_PASSKEY_ORIGINS", "http://localhost, http://localhost:3000")
    settings = Settings.from_environment().passkey
    assert settings.origins == ("http://localhost", "http://localhost:3000")
    assert settings.policy == "optional"
    assert (
        settings.challenge_ttl_seconds,
        settings.timeout_ms,
        settings.max_per_user,
    ) == (120, 60000, 10)
    monkeypatch.setenv("APP_PASSKEY_ORIGINS", "http://127.0.0.1:3000")
    with pytest.raises(ValueError, match="APP_PASSKEY_ORIGINS"):
        Settings.from_environment()


def test_enabled_status_is_public(enabled):
    reply = enabled.get(f"{LOGIN_PATH}/status")
    assert (reply.status_code, reply.json()) == (200, {"enabled": True})


def test_disabled_returns_404_before_auth_and_body_parsing(
    client, account, monkeypatch
):
    monkeypatch.setenv("APP_PASSKEY_ENABLED", "0")
    monkeypatch.setenv("APP_PASSKEY_RP_ID", "github.io")
    monkeypatch.setenv("APP_PASSKEY_ORIGINS", "https://example.github.io")
    monkeypatch.setenv("APP_PASSKEY_TIMEOUT_MS", "invalid")
    get_settings.cache_clear()
    reply = client.get(f"{LOGIN_PATH}/status")
    assert (reply.status_code, reply.json()) == (200, {"enabled": False})

    for method, path in [
        ("POST", f"{LOGIN_PATH}/options"),
        ("POST", f"{LOGIN_PATH}/verify"),
        ("POST", f"{USER_PATH}/options"),
        ("POST", USER_PATH),
        ("GET", USER_PATH),
        ("PATCH", f"{USER_PATH}/1"),
        ("DELETE", f"{USER_PATH}/1"),
    ]:
        reply = client.request(
            method, path, content="{", headers={"Content-Type": "application/json"}
        )
        assert reply.status_code == 404
    login = client.post(
        "/api/auth/login", json={"username": account.username, "password": PASSWORD}
    )
    assert login.status_code == 200
    assert set(login.json()) == {"access_token", "token_type"}


def test_challenge_expiration_binding_and_atomic_consumption(monkeypatch):
    now = 100.0
    monkeypatch.setattr(passkeys.time, "monotonic", lambda: now)
    settings = passkeys.PasskeySettings(rp_id=RP_ID, challenge_ttl_seconds=1)
    store = passkeys.ChallengeStore(capacity=1)
    owner = passkeys.RegistrationOwner(1, 2, False)
    ceremony, _ = store.issue("register", settings, owner)
    with pytest.raises(passkeys.ChallengeCapacityExceeded):
        store.issue("login", settings)
    now += 1
    with pytest.raises(passkeys.InvalidPasskey):
        store.consume(ceremony, "register", settings, owner)

    for purpose, config, wrong_owner in [
        ("login", settings, None),
        ("register", replace(settings, rp_id="other.test"), owner),
        ("register", settings, replace(owner, user_id=3)),
        ("register", settings, replace(owner, token_epoch=3)),
        ("register", settings, replace(owner, totp_enabled=True)),
    ]:
        ceremony, _ = store.issue("register", settings, owner)
        with pytest.raises(passkeys.InvalidPasskey):
            store.consume(ceremony, purpose, config, wrong_owner)
        with pytest.raises(passkeys.InvalidPasskey):
            store.consume(ceremony, "register", settings, owner)

    ceremony, expected = store.issue("login", settings)

    def consume():
        try:
            return store.consume(ceremony, "login", settings)
        except passkeys.InvalidPasskey:
            return None

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(lambda _: consume(), range(8)))
    assert results.count(expected) == 1
    assert results.count(None) == 7
    ceremony, _ = store.issue("register", settings, owner)
    store.clear()
    with pytest.raises(passkeys.InvalidPasskey):
        store.consume(ceremony, "register", settings, owner)


def test_registration_login_and_management(enabled, db_session, account, monkeypatch):
    sent = []
    monkeypatch.setattr(
        "backend.services.push_notifications.send_login_notification",
        lambda settings, **kwargs: sent.append(kwargs),
    )
    device = Authenticator()
    headers, ceremony, record = _register(enabled, account, device)
    public_options = ceremony["options"]
    assert public_options["rp"] == {"name": "TG-SignPulse", "id": RP_ID}
    assert len(base64url_to_bytes(public_options["challenge"])) == 32
    assert public_options["attestation"] == "none"
    assert public_options["authenticatorSelection"] == {
        "residentKey": "required",
        "requireResidentKey": True,
        "userVerification": "required",
    }
    assert public_options["excludeCredentials"] == []
    assert record["transports"] == ["internal", "usb"]
    assert "public_key" not in record and "credential_id" not in record
    next_options = _registration_options(enabled, headers)["options"]
    assert next_options["excludeCredentials"][0]["id"] == device.encoded_id

    listed = enabled.get(USER_PATH, headers=headers).json()
    assert listed == [record]
    path = f"{USER_PATH}/{record['id']}"
    reply = enabled.patch(path, headers=headers, json={"name": " Security key "})
    assert reply.status_code == 200, reply.text
    assert reply.json()["name"] == "Security key"

    # 改名后 handle 保持稳定。签发的令牌应使用数据库当前世代并跳过 TOTP。
    account.username = "renamed-user"
    account.totp_secret = pyotp.random_base32()
    revoke_user_tokens(db_session, account)
    password_login = enabled.post(
        "/api/auth/login", json={"username": account.username, "password": PASSWORD}
    )
    assert password_login.json() == {"requires_totp": True}

    ceremony = _login_options(enabled)
    assert ceremony["options"]["rpId"] == RP_ID
    assert ceremony["options"]["allowCredentials"] == []
    assert ceremony["options"]["userVerification"] == "required"
    assertion = device.assertion(
        ceremony, user_handle=public_options["user"]["id"], count=1
    )
    reply = _finish(enabled, f"{LOGIN_PATH}/verify", ceremony, assertion)
    assert reply.status_code == 200, reply.text
    logged_in = _auth(reply.json()["access_token"])
    assert (
        enabled.get("/api/auth/me", headers=logged_in).json()["username"]
        == account.username
    )
    assert sent and sent[-1]["username"] == account.username
    assert (
        _finish(enabled, f"{LOGIN_PATH}/verify", ceremony, assertion).status_code == 401
    )

    assert (
        enabled.request(
            "DELETE", path, headers=logged_in, json={"password": PASSWORD}
        ).status_code
        == 401
    )
    response = enabled.request(
        "DELETE",
        path,
        headers=logged_in,
        json={"password": PASSWORD, "totp_code": pyotp.TOTP(account.totp_secret).now()},
    )
    assert response.status_code == 204, response.text
    assert enabled.get("/api/auth/me", headers=logged_in).status_code == 401
    assert db_session.get(PasskeyCredential, record["id"]) is None
    details = {entry.detail for entry in db_session.query(LoginLog).all()}
    assert {
        "PASSKEY_REGISTERED",
        "PASSKEY_RENAMED",
        "PASSKEY_LOGIN_SUCCESS",
        "PASSKEY_LOGIN_FAILED",
        "PASSKEY_REVOKED",
    } <= details


@pytest.mark.parametrize(
    "changes",
    [
        {"origin": "https://wrong.sign.example.test"},
        {"rp_id": "wrong.sign.example.test"},
        {"uv": False},
        {"cross_origin": True},
    ],
)
def test_registration_requires_exact_origin_rp_and_uv(enabled, account, changes):
    headers = _auth(create_access_token({"sub": account.username}))
    ceremony = _registration_options(enabled, headers)
    device = Authenticator()
    reply = _finish(
        enabled,
        USER_PATH,
        ceremony,
        device.registration(ceremony, **changes),
        headers=headers,
    )
    assert reply.status_code == 401
    reply = _finish(
        enabled, USER_PATH, ceremony, device.registration(ceremony), headers=headers
    )
    assert reply.status_code == 401


def test_login_rejects_incorrect_binding_or_assertion(enabled, account):
    device = Authenticator()
    _, registration, _ = _register(enabled, account, device)
    for changes in [
        {"origin": "https://wrong.sign.example.test"},
        {"rp_id": "wrong.sign.example.test"},
        {"uv": False},
        {"cross_origin": True},
        {"user_handle": bytes_to_base64url(b"someone-else")},
    ]:
        ceremony = _login_options(enabled)
        reply = _finish(
            enabled,
            f"{LOGIN_PATH}/verify",
            ceremony,
            device.assertion(ceremony, **changes),
        )
        assert (reply.status_code, reply.json()) == (401, {"detail": "PASSKEY_INVALID"})

    ceremony = _login_options(enabled)
    forged = Authenticator()
    assertion = forged.assertion(ceremony)
    assertion.update(id=device.encoded_id, rawId=device.encoded_id)
    reply = _finish(enabled, f"{LOGIN_PATH}/verify", ceremony, assertion)
    assert reply.status_code == 401
    ceremony = _login_options(enabled)
    valid = device.assertion(
        ceremony, user_handle=registration["options"]["user"]["id"]
    )
    assert _finish(enabled, f"{LOGIN_PATH}/verify", ceremony, valid).status_code == 200


def test_registration_limit_duplicate_and_owner(
    enabled, db_session, account, monkeypatch
):
    monkeypatch.setenv("APP_PASSKEY_MAX_PER_USER", "1")
    get_settings.cache_clear()
    other = User(username="another-user", password_hash=account.password_hash)
    db_session.add(other)
    db_session.commit()
    headers = _auth(create_access_token({"sub": account.username}))
    other_headers = _auth(create_access_token({"sub": other.username}))
    device = Authenticator()
    first = _registration_options(enabled, headers)
    second = _registration_options(enabled, headers)
    assert (
        _finish(
            enabled, USER_PATH, first, device.registration(first), headers=other_headers
        ).status_code
        == 401
    )
    assert (
        _finish(
            enabled, USER_PATH, first, device.registration(first), headers=headers
        ).status_code
        == 401
    )
    pending = _registration_options(enabled, headers)
    assert (
        _finish(
            enabled, USER_PATH, second, device.registration(second), headers=headers
        ).status_code
        == 201
    )
    assert (
        _finish(
            enabled,
            USER_PATH,
            pending,
            Authenticator().registration(pending),
            headers=headers,
        ).status_code
        == 409
    )
    assert (
        enabled.post(
            f"{USER_PATH}/options", headers=headers, json={"password": PASSWORD}
        ).status_code
        == 409
    )

    # 另一用户也无法登记已经存在的凭据 ID。
    other_ceremony = _registration_options(enabled, other_headers)
    reply = _finish(
        enabled,
        USER_PATH,
        other_ceremony,
        device.registration(other_ceremony),
        headers=other_headers,
    )
    assert reply.status_code == 401
    credential_id = enabled.get(USER_PATH, headers=headers).json()[0]["id"]
    assert enabled.get(USER_PATH, headers=other_headers).json() == []
    path = f"{USER_PATH}/{credential_id}"
    assert (
        enabled.patch(path, headers=other_headers, json={"name": "Other"}).status_code
        == 404
    )
    assert (
        enabled.request(
            "DELETE", path, headers=other_headers, json={"password": PASSWORD}
        ).status_code
        == 404
    )


@pytest.mark.parametrize("eligible", [False, True])
def test_sign_count_and_backup_flags(enabled, account, db_session, eligible):
    device = Authenticator(backup_eligible=eligible)
    _, _, record = _register(enabled, account, device)
    for count, expected in [
        (0, 200),
        (5, 200),
        (4, 200 if eligible else 401),
        (6, 200),
    ]:
        ceremony = _login_options(enabled)
        assertion = device.assertion(
            ceremony, count=count, backed_up=eligible and count == 4
        )
        reply = _finish(enabled, f"{LOGIN_PATH}/verify", ceremony, assertion)
        assert reply.status_code == expected, reply.text
        db_session.expire_all()
        persisted = db_session.get(PasskeyCredential, record["id"])
        assert persisted.sign_count == (5 if count == 4 else count)
        assert persisted.backup_eligible is eligible
        assert persisted.backup_state == (eligible and count == 4)
        assert persisted.last_used_at is not None


def test_step_up_accepts_a_recovery_code_once(enabled, account, db_session):
    account.totp_secret = pyotp.random_base32()
    codes = generate_recovery_codes()
    account.totp_recovery_codes = serialize_recovery_records(
        build_recovery_records(codes)
    )
    db_session.commit()
    headers = _auth(create_access_token({"sub": account.username}))
    options_path = f"{USER_PATH}/options"
    assert (
        enabled.post(
            options_path, headers=headers, json={"password": "wrong"}
        ).status_code
        == 401
    )
    assert (
        enabled.post(
            options_path, headers=headers, json={"password": PASSWORD}
        ).status_code
        == 401
    )
    device = Authenticator()
    _register(enabled, account, device, totp_code=codes[0])
    assert (
        enabled.post(
            options_path,
            headers=headers,
            json={"password": PASSWORD, "totp_code": codes[0]},
        ).status_code
        == 401
    )


def test_reset_cli_invalidates_registration_across_processes(
    isolated_env, configured_passkeys, monkeypatch
):
    from backend.api.routes import auth as auth_routes
    from backend.api.routes import passkeys as passkey_routes

    # 独立 CLI 与 Web 只共享文件数据库。直接调用 main() 无法验证这一点。
    monkeypatch.setenv(
        "APP_DATABASE_URL", f"sqlite:///{isolated_env / 'shared.sqlite'}"
    )
    monkeypatch.setattr(database, "_engine", None)
    monkeypatch.setattr(database, "_SessionLocal", None)
    engine = database.get_engine()
    try:
        database.Base.metadata.create_all(engine)
        database.run_migrations(engine)
        session_factory = database.get_session_local()
        with session_factory() as db:
            account = User(
                username="passkey-user", password_hash=hash_password(PASSWORD)
            )
            db.add(account)
            db.commit()
            username = account.username
            old_owner = passkeys.RegistrationOwner.from_user(account)
            assert not reset_passkeys_for_user("absent-user", db)

        app = FastAPI()
        app.include_router(auth_routes.router, prefix="/api/auth")
        app.include_router(passkey_routes.router, prefix="/api")
        device = Authenticator()
        with TestClient(app) as client:
            headers, _, _ = _register(client, account, device)
            pending = _registration_options(client, headers)
            intact = _registration_options(client, headers)
            login = _login_options(client)
            subprocess.run(
                [sys.executable, "-m", "scripts.reset_user_passkeys", username],
                check=True,
                capture_output=True,
                timeout=20,
            )

            assert client.get("/api/auth/me", headers=headers).status_code == 401
            # 第二枚旧挑战仍在 Web 内存中，说明独立 CLI 无法清理这块状态。
            remaining = passkeys.challenges.consume(
                intact["ceremony_id"], "register", get_settings().passkey, old_owner
            )
            assert len(remaining) == 32

            renewed_headers = _auth(
                create_access_token(
                    {"sub": username}, token_epoch=old_owner.token_epoch + 1
                )
            )
            listing = client.get(USER_PATH, headers=renewed_headers)
            assert listing.status_code == 200
            assert listing.json() == []
            response = _finish(
                client,
                USER_PATH,
                pending,
                device.registration(pending),
                headers=renewed_headers,
            )
            assert response.status_code == 401
            assert response.json() == {"detail": "PASSKEY_INVALID"}
            assert (
                _finish(
                    client, f"{LOGIN_PATH}/verify", login, device.assertion(login)
                ).status_code
                == 401
            )
    finally:
        engine.dispose()


def test_login_rate_limit(enabled):
    for _ in range(10):
        _login_options(enabled)
    blocked = enabled.post(f"{LOGIN_PATH}/options")
    assert blocked.status_code == 429
    assert blocked.headers["Retry-After"]
    for _ in range(10):
        failed = enabled.post(f"{LOGIN_PATH}/verify", json={"ceremony_id": "unknown"})
        assert failed.status_code == 401
    blocked = enabled.post(f"{LOGIN_PATH}/verify", json={"ceremony_id": "unknown"})
    assert blocked.status_code == 429


@pytest.mark.parametrize("stored_epoch", [0, 1])
def test_revocation_increments_epoch_from_latest_database_value(
    memory_session_local, account, db_session, stored_epoch
):
    account.token_epoch = stored_epoch
    db_session.commit()
    with memory_session_local() as first, memory_session_local() as second:
        first_user = first.get(User, account.id)
        second_user = second.get(User, account.id)
        assert first_user.token_epoch == second_user.token_epoch == stored_epoch
        assert revoke_user_tokens(first, first_user) == 2
        assert revoke_user_tokens(second, second_user) == 3


_DB_EXCEPTION_MARKER = "synthetic-passkey-driver-error"


def _assert_database_error_redacted(
    response, caplog, *sensitive, logger_name="backend.passkeys"
):
    if any(
        value in response.text or value in caplog.text
        for value in (_DB_EXCEPTION_MARKER, *sensitive)
    ):
        pytest.fail("Passkey 数据库异常泄露了原始参数", pytrace=False)
    safe_records = [
        record
        for record in caplog.records
        if record.name == logger_name and "OperationalError" in record.getMessage()
    ]
    assert safe_records and all(record.exc_info is None for record in safe_records)


def test_registration_flush_failure_redacts_credential_and_public_key(
    enabled, account, db_session, caplog
):
    device = Authenticator()
    device.raw_id = b"synthetic-credential-parameter"
    device.encoded_id = bytes_to_base64url(device.raw_id)
    headers = _auth(create_access_token({"sub": account.username}))
    ceremony = _registration_options(enabled, headers)
    credential = device.registration(ceremony)
    captured = {}

    def reject_insert(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO passkey_credentials"):
            values = context.compiled_parameters[0]
            captured.update(
                credential_id=values["credential_id"], public_key=values["public_key"]
            )
            raise OperationalError(
                statement, parameters, RuntimeError(_DB_EXCEPTION_MARKER)
            )

    engine = db_session.get_bind()
    event.listen(engine, "before_cursor_execute", reject_insert)
    try:
        response = _finish(enabled, USER_PATH, ceremony, credential, headers=headers)
    except SQLAlchemyError:
        pytest.fail("注册异常传出了 ASGI 异常处理器", pytrace=False)
    finally:
        event.remove(engine, "before_cursor_execute", reject_insert)

    if captured.get("credential_id") != device.encoded_id or not captured.get(
        "public_key"
    ):
        pytest.fail("注册写入未绑定预期的凭据和公钥参数", pytrace=False)
    _assert_database_error_redacted(
        response,
        caplog,
        captured["credential_id"],
        captured["public_key"],
        ceremony["ceremony_id"],
        ceremony["options"]["challenge"],
    )
    assert response.status_code == 500
    assert response.json() == {"detail": "Internal Server Error"}
    assert db_session.query(PasskeyCredential).count() == 0


@pytest.mark.parametrize(
    "operation", ["lock", "register", "rename", "revoke", "verify"]
)
def test_passkey_database_failure_rolls_back(
    enabled, account, db_session, memory_session_local, monkeypatch, caplog, operation
):
    device = Authenticator()
    headers, _, created = _register(enabled, account, device)
    credential_pk = created["id"]
    credential_url = f"{USER_PATH}/{credential_pk}"
    initial = db_session.get(PasskeyCredential, credential_pk)
    values = (initial.credential_id, initial.public_key)
    initial_name, initial_epoch = initial.name, account.token_epoch
    if operation == "register":
        pending = _registration_options(enabled, headers)
        new_device = Authenticator()
    rollbacks = []
    original_rollback = memory_session_local.class_.rollback

    def track_rollback(session):
        rollbacks.append(True)
        original_rollback(session)

    def fail_before_commit(session):
        # Force pending changes through SQLite before simulating commit failure.
        session.flush()
        raise OperationalError("COMMIT", values, RuntimeError(_DB_EXCEPTION_MARKER))

    def fail_lock(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE users SET token_epoch=users.token_epoch"):
            raise OperationalError(
                statement, values, RuntimeError(_DB_EXCEPTION_MARKER)
            )

    monkeypatch.setattr(memory_session_local.class_, "rollback", track_rollback)
    if operation == "lock":
        target, event_name, fail = (
            db_session.get_bind(),
            "before_cursor_execute",
            fail_lock,
        )
    else:
        target, event_name, fail = (
            memory_session_local,
            "before_commit",
            fail_before_commit,
        )
    event.listen(target, event_name, fail)
    try:
        if operation == "register":
            response = _finish(
                enabled,
                USER_PATH,
                pending,
                new_device.registration(pending),
                headers=headers,
            )
        elif operation in {"lock", "rename"}:
            response = enabled.patch(
                credential_url, headers=headers, json={"name": "rollback candidate"}
            )
        elif operation == "revoke":
            response = enabled.request(
                "DELETE", credential_url, headers=headers, json={"password": PASSWORD}
            )
        else:
            ceremony = _login_options(enabled)
            response = _finish(
                enabled,
                f"{LOGIN_PATH}/verify",
                ceremony,
                device.assertion(ceremony, count=1),
            )
    except SQLAlchemyError:
        pytest.fail("Passkey 数据库异常传出了 ASGI 异常处理器", pytrace=False)
    finally:
        event.remove(target, event_name, fail)

    _assert_database_error_redacted(response, caplog, *values)
    assert response.status_code == 500
    assert response.json() == {"detail": "Internal Server Error"}
    assert len(rollbacks) == 1
    db_session.expire_all()
    assert db_session.query(PasskeyCredential).count() == 1
    persisted = db_session.get(PasskeyCredential, credential_pk)
    assert persisted is not None
    assert persisted.name == initial_name
    assert persisted.sign_count == 0
    assert persisted.last_used_at is None
    assert account.token_epoch == initial_epoch


def test_passkey_login_audit_failure_is_redacted_without_failing_login(
    enabled, account, db_session, caplog
):
    device = Authenticator()
    _register(enabled, account, device)
    ceremony = _login_options(enabled)

    def fail_audit(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO login_logs"):
            raise OperationalError(
                statement, parameters, RuntimeError(_DB_EXCEPTION_MARKER)
            )

    engine = db_session.get_bind()
    event.listen(engine, "before_cursor_execute", fail_audit)
    try:
        response = _finish(
            enabled, f"{LOGIN_PATH}/verify", ceremony, device.assertion(ceremony)
        )
    finally:
        event.remove(engine, "before_cursor_execute", fail_audit)

    _assert_database_error_redacted(response, caplog, logger_name="backend.auth")
    assert response.status_code == 200
    assert response.json().get("access_token")
