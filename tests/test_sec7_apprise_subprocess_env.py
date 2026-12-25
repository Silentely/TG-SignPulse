"""SEC-7 Apprise 通知子进程环境净化回归测试。"""

from __future__ import annotations

import asyncio
import json

import pytest

from backend.services import push_notifications as push_mod


@pytest.mark.asyncio
async def test_deliver_apprise_passes_sanitized_env_without_secrets(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("APP_SECRET_KEY", "super-secret-app-key")
    monkeypatch.setenv("TG_API_HASH", "deadbeef1234567890abcdef12345678")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-secret-12345")
    monkeypatch.setenv("CUSTOM_API_KEY", "custom-api-key-67890")
    monkeypatch.setenv("ADMIN_PASSWORD", "admin-pass-999")
    monkeypatch.setenv("HOME", "/tmp/apprise-test-home")

    captured: dict = {}

    class _FakeProcess:
        returncode = 0

        async def communicate(self, payload: bytes):
            captured["stdin_payload"] = json.loads(payload.decode("utf-8"))
            return b"", b""

        def kill(self):
            pass

        async def wait(self):
            return 0

    async def _fake_exec(*args, **kwargs):
        captured["args"] = args
        captured["env"] = kwargs.get("env")
        return _FakeProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    ok = await push_mod._deliver_apprise(
        "jsons://hooks.example.com/notify",
        "Alert Title",
        "Alert Body",
        timeout=5.0,
    )
    assert ok is True
    assert captured["stdin_payload"] == [
        "jsons://hooks.example.com/notify",
        "Alert Title",
        "Alert Body",
    ]
    env = captured["env"]
    assert isinstance(env, dict), "_deliver_apprise must pass explicit sanitized env"
    for forbidden in (
        "APP_SECRET_KEY",
        "TG_API_HASH",
        "OPENAI_API_KEY",
        "CUSTOM_API_KEY",
        "ADMIN_PASSWORD",
    ):
        assert forbidden not in env, (
            f"forbidden env var leaked to apprise worker: {forbidden}"
        )
    assert "PATH" in env
    assert env.get("HOME") == "/tmp/apprise-test-home"
