"""TOTP 密钥加密落盘与一次性恢复码测试。"""

from __future__ import annotations

import logging
import re
import threading
from typing import Optional

import pyotp
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from backend.core import auth as auth_core
from backend.core.auth import create_access_token
from backend.core.database import Base
from backend.core.rate_limit import get_rate_limiter
from backend.core.security import hash_password
from backend.core.totp import (
    RECOVERY_CODE_ALPHABET,
    TotpSecretError,
    build_recovery_records,
    consume_recovery_code,
    decrypt_totp_secret,
    generate_recovery_codes,
    migrate_legacy_totp_secret,
    parse_recovery_code,
    parse_recovery_records,
    recovery_codes_remaining,
    serialize_recovery_records,
    verify_recovery_code,
)
from backend.models.user import User

RECOVERY_CODE_RE = re.compile(
    rf"^[{RECOVERY_CODE_ALPHABET}]{{4}}-[{RECOVERY_CODE_ALPHABET}]{{4}}$"
)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _clear_totp_replay() -> None:
    with auth_core._totp_lock:
        auth_core._used_totp_codes.clear()


@pytest.fixture(autouse=True)
def _reset_totp_state():
    from backend.api.routes import user as user_routes

    user_routes._pending_totp_secrets.clear()
    get_rate_limiter().reset_all()
    _clear_totp_replay()
    yield
    user_routes._pending_totp_secrets.clear()
    get_rate_limiter().reset_all()
    _clear_totp_replay()


def _create_user(
    db_session: Session,
    username: str = "totp_user",
    password: str = "totp-test-password-123",
    *,
    totp_secret: Optional[str] = None,
    recovery_codes: Optional[str] = None,
) -> User:
    user = User(
        username=username,
        password_hash=hash_password(password),
        totp_secret=totp_secret,
        totp_recovery_codes=recovery_codes,
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


def _token_for(username: str) -> str:
    return create_access_token(data={"sub": username})


def _enable_totp(client: TestClient, token: str) -> tuple[str, list[str]]:
    setup = client.post("/api/user/totp/setup", headers=_auth(token))
    assert setup.status_code == 200
    assert setup.headers["cache-control"] == "no-store"
    secret = setup.json()["secret"]
    _clear_totp_replay()
    enabled = client.post(
        "/api/user/totp/enable",
        json={"totp_code": pyotp.TOTP(secret).now()},
        headers=_auth(token),
    )
    assert enabled.status_code == 200, enabled.text
    return secret, enabled.json()["recovery_codes"]


def _login(
    client: TestClient,
    username: str,
    code: Optional[str] = None,
    password: str = "totp-test-password-123",
):
    payload = {"username": username, "password": password}
    if code is not None:
        payload["totp_code"] = code
    return client.post("/api/auth/login", json=payload)


def test_enable_totp_encrypts_secret_and_returns_recovery_codes_once(
    client: TestClient, db_session: Session
):
    user = _create_user(db_session)
    token = _token_for(user.username)

    setup = client.post("/api/user/totp/setup", headers=_auth(token))
    assert setup.status_code == 200
    setup_body = setup.json()
    secret = setup_body["secret"]
    assert setup_body["recovery_codes_remaining"] == 0
    assert "recovery_codes" not in setup_body

    code = pyotp.TOTP(secret).now()
    enable = client.post(
        "/api/user/totp/enable",
        json={"totp_code": code},
        headers=_auth(token),
    )
    assert enable.status_code == 200
    assert enable.headers["cache-control"] == "no-store"
    enable_body = enable.json()
    assert enable_body["success"] is True
    codes = enable_body["recovery_codes"]
    assert len(codes) == 8
    assert len(set(codes)) == 8
    assert all(RECOVERY_CODE_RE.match(item) for item in codes)

    db_session.expire_all()
    stored = db_session.get(User, user.id)
    assert stored is not None
    assert stored.totp_secret is not None
    assert stored.totp_secret.startswith("fernet:")
    assert stored.totp_secret != secret
    assert secret not in stored.totp_secret
    assert decrypt_totp_secret(stored.totp_secret) == secret

    stored_codes = stored.totp_recovery_codes
    assert stored_codes
    for code_item in codes:
        assert code_item not in stored_codes
        assert code_item.replace("-", "") not in stored_codes
    records = parse_recovery_records(stored_codes)
    assert len(records) == 8
    assert all(len(record["hash"]) == 64 for record in records)
    assert all(record["salt"] for record in records)

    status_resp = client.get("/api/user/totp/status", headers=_auth(token))
    assert status_resp.status_code == 200
    status_body = status_resp.json()
    assert status_body == {
        "enabled": True,
        "secret": None,
        "recovery_codes_remaining": 8,
    }

    # 加密落盘后 TOTP 登录仍可用
    _clear_totp_replay()
    login_resp = _login(client, user.username, pyotp.TOTP(secret).now())
    assert login_resp.status_code == 200
    assert login_resp.json().get("access_token")


def test_enable_totp_failure_does_not_persist_or_clear_pending(
    client: TestClient, db_session: Session, monkeypatch
):
    user = _create_user(db_session)
    token = _token_for(user.username)
    setup = client.post("/api/user/totp/setup", headers=_auth(token))
    secret = setup.json()["secret"]

    def _boom(_secret: str) -> str:
        raise TotpSecretError("boom")

    monkeypatch.setattr("backend.api.routes.user.encrypt_totp_secret", _boom)
    enable = client.post(
        "/api/user/totp/enable",
        json={"totp_code": pyotp.TOTP(secret).now()},
        headers=_auth(token),
    )
    assert enable.status_code == 500
    assert secret not in enable.text

    db_session.expire_all()
    stored = db_session.get(User, user.id)
    assert stored is not None
    assert stored.totp_secret is None
    assert stored.totp_recovery_codes is None

    # 待验证密钥仍在内存中，修复依赖后可直接重试启用
    monkeypatch.undo()
    _clear_totp_replay()
    retry = client.post(
        "/api/user/totp/enable",
        json={"totp_code": pyotp.TOTP(secret).now()},
        headers=_auth(token),
    )
    assert retry.status_code == 200
    assert len(retry.json()["recovery_codes"]) == 8


def test_legacy_plaintext_secret_migrates_only_after_successful_verification(
    client: TestClient, db_session: Session
):
    secret = pyotp.random_base32()
    user = _create_user(db_session, totp_secret=secret)
    code = pyotp.TOTP(secret).now()

    failed = _login(client, user.username, "000000")
    assert failed.status_code == 401
    assert failed.json()["detail"] == "TOTP_INVALID"

    db_session.expire_all()
    stored = db_session.get(User, user.id)
    assert stored is not None
    assert stored.totp_secret == secret  # 失败校验不迁移

    ok = _login(client, user.username, code)
    assert ok.status_code == 200
    assert ok.json().get("access_token")

    db_session.expire_all()
    migrated = db_session.get(User, user.id)
    assert migrated is not None
    assert migrated.totp_secret is not None
    assert migrated.totp_secret.startswith("fernet:")
    assert migrated.totp_secret != secret
    assert decrypt_totp_secret(migrated.totp_secret) == secret


def test_legacy_migration_failure_does_not_lock_out_login(
    client: TestClient, db_session: Session, monkeypatch, caplog
):
    secret = pyotp.random_base32()
    user = _create_user(db_session, totp_secret=secret)

    def _boom(_secret: str) -> str:
        raise TotpSecretError("encryption unavailable")

    monkeypatch.setattr("backend.core.totp.encrypt_totp_secret", _boom)
    with caplog.at_level(logging.WARNING, logger="backend.totp"):
        resp = _login(client, user.username, pyotp.TOTP(secret).now())
    assert resp.status_code == 200
    assert resp.json().get("access_token")
    assert secret not in caplog.text

    db_session.expire_all()
    stored = db_session.get(User, user.id)
    assert stored is not None
    assert stored.totp_secret == secret  # 迁移失败保留原明文，不锁死用户


def test_corrupted_ciphertext_fails_closed_without_crashing(
    client: TestClient, db_session: Session, caplog
):
    user = _create_user(db_session, totp_secret="fernet:not-a-valid-token")
    token = _token_for(user.username)

    status_resp = client.get("/api/user/totp/status", headers=_auth(token))
    assert status_resp.status_code == 200
    assert status_resp.json()["enabled"] is True
    assert status_resp.json()["recovery_codes_remaining"] == 0

    with caplog.at_level(logging.WARNING, logger="backend.auth"):
        resp = _login(client, user.username, "123456")
    assert resp.status_code == 401
    assert resp.json()["detail"] == "TOTP_INVALID"
    assert "not-a-valid-token" not in caplog.text


def test_recovery_code_login_is_single_use_and_normalized(
    client: TestClient, db_session: Session
):
    user = _create_user(db_session)
    token = _token_for(user.username)
    _, codes = _enable_totp(client, token)

    # 小写且去掉连字符也能识别
    normalized_first = codes[0].replace("-", "").lower()
    first = _login(client, user.username, normalized_first)
    assert first.status_code == 200
    assert first.json().get("access_token")

    status_after_first = client.get("/api/user/totp/status", headers=_auth(token))
    assert status_after_first.json()["recovery_codes_remaining"] == 7

    # 同一恢复码二次登录失败
    reused = _login(client, user.username, codes[0])
    assert reused.status_code == 401
    assert reused.json()["detail"] == "TOTP_INVALID"

    status_after_reuse = client.get("/api/user/totp/status", headers=_auth(token))
    assert status_after_reuse.json()["recovery_codes_remaining"] == 7

    # 带空格的恢复码同样归一化
    spaced = f" {codes[1][:4].lower()} {codes[1][5:].lower()} "
    second = _login(client, user.username, spaced)
    assert second.status_code == 200
    status_after_second = client.get("/api/user/totp/status", headers=_auth(token))
    assert status_after_second.json()["recovery_codes_remaining"] == 6

    # 库内不出现任何明文恢复码
    db_session.expire_all()
    stored = db_session.get(User, user.id)
    assert stored is not None
    assert stored.totp_recovery_codes
    for code_item in codes:
        assert code_item not in stored.totp_recovery_codes
        assert code_item.replace("-", "") not in stored.totp_recovery_codes


def test_recovery_code_failures_still_count_toward_login_rate_limit(
    client: TestClient, db_session: Session
):
    user = _create_user(db_session)
    token = _token_for(user.username)
    _, codes = _enable_totp(client, token)
    get_rate_limiter().reset_all()

    for _ in range(5):
        failed = _login(client, user.username, "ZZZZ-ZZZZ")
        assert failed.status_code == 401
    blocked = _login(client, user.username, codes[0])
    assert blocked.status_code == 429
    assert blocked.headers.get("Retry-After") is not None


def test_status_and_disable_clear_recovery_codes(
    client: TestClient, db_session: Session
):
    user = _create_user(db_session)
    token = _token_for(user.username)
    secret, codes = _enable_totp(client, token)
    assert codes

    # 消费一枚后关闭：禁用需当前 TOTP 验证码
    assert _login(client, user.username, codes[0]).status_code == 200
    _clear_totp_replay()
    disable = client.post(
        "/api/user/totp/disable",
        json={"totp_code": pyotp.TOTP(secret).now()},
        headers=_auth(token),
    )
    assert disable.status_code == 200
    assert "recovery_codes" not in disable.json()

    # 禁用后令牌已吊销，重新使用密码登录获取新令牌
    relogin = _login(client, user.username)
    assert relogin.status_code == 200
    token = relogin.json()["access_token"]
    status_resp = client.get("/api/user/totp/status", headers=_auth(token))
    assert status_resp.status_code == 200
    assert status_resp.json() == {
        "enabled": False,
        "secret": None,
        "recovery_codes_remaining": 0,
    }

    db_session.expire_all()
    stored = db_session.get(User, user.id)
    assert stored is not None
    assert stored.totp_secret is None
    assert stored.totp_recovery_codes is None


def test_regenerate_recovery_codes_requires_password_and_replaces_old_codes(
    client: TestClient, db_session: Session
):
    user = _create_user(db_session)
    token = _token_for(user.username)
    _, old_codes = _enable_totp(client, token)

    wrong = client.post(
        "/api/user/totp/recovery-codes/regenerate",
        json={"password": "wrong-password"},
        headers=_auth(token),
    )
    assert wrong.status_code == 400
    assert wrong.json()["detail"] == "密码错误"

    # 错误密码请求不应使旧恢复码失效
    assert _login(client, user.username, old_codes[0]).status_code == 200

    regenerated = client.post(
        "/api/user/totp/recovery-codes/regenerate",
        json={"password": "totp-test-password-123"},
        headers=_auth(token),
    )
    assert regenerated.status_code == 200
    assert regenerated.headers["cache-control"] == "no-store"
    body = regenerated.json()
    new_codes = body["recovery_codes"]
    assert body["success"] is True
    assert body["recovery_codes_remaining"] == 8
    assert len(new_codes) == 8
    assert len(set(new_codes)) == 8
    assert set(new_codes).isdisjoint(set(old_codes))

    status_resp = client.get("/api/user/totp/status", headers=_auth(token))
    assert status_resp.json()["recovery_codes_remaining"] == 8

    # 旧码立即失效，新码可登录
    assert _login(client, user.username, old_codes[1]).status_code == 401
    assert _login(client, user.username, new_codes[0]).status_code == 200
    after_use = client.get("/api/user/totp/status", headers=_auth(token))
    assert after_use.json()["recovery_codes_remaining"] == 7

    db_session.expire_all()
    stored = db_session.get(User, user.id)
    assert stored is not None
    assert stored.totp_recovery_codes
    for code_item in new_codes:
        assert code_item not in stored.totp_recovery_codes


def test_qrcode_only_available_during_setup(client: TestClient, db_session: Session):
    user = _create_user(db_session)
    headers = _auth(_token_for(user.username))
    path = "/api/user/totp/qrcode"
    assert client.get(path, headers=headers).status_code == 400

    setup = client.post("/api/user/totp/setup", headers=headers)
    assert setup.status_code == 200
    qr = client.get(path, headers=headers)
    assert qr.status_code == 200
    assert qr.headers["cache-control"] == "no-store"
    assert qr.headers["content-type"] == "image/png"

    result = client.post(
        "/api/user/totp/enable",
        json={"totp_code": pyotp.TOTP(setup.json()["secret"]).now()},
        headers=headers,
    )
    assert result.status_code == 200
    assert client.get(path, headers=headers).status_code == 400


def test_legacy_migration_does_not_restore_reset_secret(db_session: Session):
    from sqlalchemy import update

    secret = pyotp.random_base32()
    user = _create_user(db_session, totp_secret=secret)
    user_id = user.id
    db_session.execute(
        update(User)
        .where(User.id == user_id)
        .values(totp_secret=None)
        .execution_options(synchronize_session=False)
    )
    assert user.totp_secret == secret
    # 模拟已读取旧密钥的请求在重置完成后才执行迁移。
    db_session.commit()
    assert migrate_legacy_totp_secret(db_session, user, secret) is False
    assert db_session.get(User, user_id).totp_secret is None


def test_regenerate_recovery_codes_rate_limited(
    client: TestClient, db_session: Session
):
    user = _create_user(db_session)
    token = _token_for(user.username)
    _enable_totp(client, token)
    get_rate_limiter().reset_all()

    for _ in range(5):
        resp = client.post(
            "/api/user/totp/recovery-codes/regenerate",
            json={"password": "wrong-password"},
            headers=_auth(token),
        )
        assert resp.status_code == 400
    blocked = client.post(
        "/api/user/totp/recovery-codes/regenerate",
        json={"password": "wrong-password"},
        headers=_auth(token),
    )
    assert blocked.status_code == 429
    assert blocked.headers.get("Retry-After") is not None

    get_rate_limiter().reset_all()
    ok = client.post(
        "/api/user/totp/recovery-codes/regenerate",
        json={"password": "totp-test-password-123"},
        headers=_auth(token),
    )
    assert ok.status_code == 200
    assert len(ok.json()["recovery_codes"]) == 8


def test_regenerate_recovery_codes_requires_totp_enabled(
    client: TestClient, db_session: Session
):
    user = _create_user(db_session)
    token = _token_for(user.username)
    resp = client.post(
        "/api/user/totp/recovery-codes/regenerate",
        json={"password": "totp-test-password-123"},
        headers=_auth(token),
    )
    assert resp.status_code == 400
    assert resp.json()["detail"] == "2FA 未启用"


def test_reset_paths_clear_recovery_codes(
    client: TestClient, db_session: Session, monkeypatch
):
    # 1. /api/user/totp/reset（未启用状态下的残留清理）
    user = _create_user(
        db_session,
        username="reset_user",
        recovery_codes=serialize_recovery_records(
            build_recovery_records(generate_recovery_codes())
        ),
    )
    token = _token_for(user.username)
    resp = client.post("/api/user/totp/reset", headers=_auth(token))
    assert resp.status_code == 200
    db_session.expire_all()
    refreshed = db_session.get(User, user.id)
    assert refreshed is not None
    assert refreshed.totp_recovery_codes is None

    # 2. /api/auth/reset-totp（显式授权仅密码重置）
    secret = pyotp.random_base32()
    codes_json = serialize_recovery_records(
        build_recovery_records(generate_recovery_codes())
    )
    user2 = _create_user(
        db_session,
        username="reset_pwd_user",
        totp_secret=secret,
        recovery_codes=codes_json,
    )
    monkeypatch.setenv("ALLOW_PASSWORD_ONLY_TOTP_RESET", "true")
    reset_resp = client.post(
        "/api/auth/reset-totp",
        json={"username": user2.username, "password": "totp-test-password-123"},
    )
    assert reset_resp.status_code == 200
    db_session.expire_all()
    refreshed2 = db_session.get(User, user2.id)
    assert refreshed2 is not None
    assert refreshed2.totp_secret is None
    assert refreshed2.totp_recovery_codes is None

    # 3. 离线 CLI 重置脚本
    from scripts.reset_user_totp import reset_totp_for_user

    user3 = _create_user(
        db_session,
        username="reset_cli_user",
        totp_secret=secret,
        recovery_codes=codes_json,
    )
    assert reset_totp_for_user(user3.username, db=db_session) is True
    db_session.expire_all()
    refreshed3 = db_session.get(User, user3.id)
    assert refreshed3 is not None
    assert refreshed3.totp_secret is None
    assert refreshed3.totp_recovery_codes is None


def test_status_tolerates_malformed_recovery_storage(
    client: TestClient, db_session: Session
):
    secret = pyotp.random_base32()
    user = _create_user(
        db_session,
        username="broken_codes_user",
        totp_secret=secret,
        recovery_codes="{not-valid-json",
    )
    token = _token_for(user.username)
    status_resp = client.get("/api/user/totp/status", headers=_auth(token))
    assert status_resp.status_code == 200
    assert status_resp.json()["recovery_codes_remaining"] == 0
    assert _login(client, user.username, "ABCD-EFGH").status_code == 401


def test_recovery_code_generation_and_normalization_helpers():
    codes = generate_recovery_codes()
    assert len(codes) == 8
    assert len(set(codes)) == 8
    assert all(RECOVERY_CODE_RE.match(code) for code in codes)
    assert all(not any(ch in code for ch in "IO01") for code in codes)

    assert parse_recovery_code(" abcd-efgh ") == "ABCDEFGH"
    assert parse_recovery_code("abcdefgh") == "ABCDEFGH"
    assert parse_recovery_code("ABCD-EFGI") is None  # I 不在字符集
    assert parse_recovery_code("1234-5678") is None  # 0/1 不在字符集
    assert parse_recovery_code("123456") is None
    assert parse_recovery_code(None) is None

    records = build_recovery_records(codes)
    stored = serialize_recovery_records(records)
    assert recovery_codes_remaining(stored) == 8
    for code in codes:
        assert code not in stored
        assert code.replace("-", "") not in stored
    assert recovery_codes_remaining("broken") == 0
    assert parse_recovery_records('{"bad": true}') == []
    assert verify_recovery_code(codes[0], stored) is True
    assert verify_recovery_code(codes[0].lower().replace("-", ""), stored) is True
    assert verify_recovery_code("ZZZZ-ZZZZ", stored) is False


def test_consume_recovery_code_decrements_to_zero(db_session: Session):
    user = _create_user(db_session, username="consume_all")
    codes = generate_recovery_codes()
    user.totp_recovery_codes = serialize_recovery_records(build_recovery_records(codes))
    db_session.commit()
    user_id = user.id

    for index, code in enumerate(codes):
        assert consume_recovery_code(db_session, user_id, code) is True
        db_session.expire_all()
        refreshed = db_session.get(User, user_id)
        assert refreshed is not None
        assert recovery_codes_remaining(refreshed.totp_recovery_codes) == 7 - index

    assert consume_recovery_code(db_session, user_id, codes[0]) is False


def test_consume_recovery_code_is_atomic_under_concurrency(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'concurrent.db'}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    codes = generate_recovery_codes()
    with SessionLocal() as session:
        user = User(
            username="concurrent_user",
            password_hash=hash_password("totp-test-password-123"),
            totp_secret="legacy-secret",
            totp_recovery_codes=serialize_recovery_records(
                build_recovery_records(codes)
            ),
        )
        session.add(user)
        session.commit()
        user_id = user.id

    barrier = threading.Barrier(2)
    results: list[bool] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            with SessionLocal() as session:
                barrier.wait(timeout=5)
                results.append(consume_recovery_code(session, user_id, codes[0]))
        except BaseException as exc:  # pragma: no cover - 失败时输出线程异常
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert not errors
    assert sorted(results) == [False, True]

    with SessionLocal() as session:
        refreshed = session.get(User, user_id)
        assert refreshed is not None
        assert recovery_codes_remaining(refreshed.totp_recovery_codes) == 7
    engine.dispose()
