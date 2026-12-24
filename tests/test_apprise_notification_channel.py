"""Apprise 统一外部通知渠道测试。

覆盖：
1. 全局设置保存/加密落盘/GET 脱敏/空串保留/null 清除/超 20 条 422 校验/导出脱敏
2. SSRF 防护（拒绝 file://、内网/loopback/metadata）、条数上限、有界并发、单条隔离与错误脱敏
3. dispatch_matrix_notification 与任务 notify_channel_ids=["apprise"] 路由打通
4. 未安装 apprise 时的优雅降级（APPRISE_NOT_INSTALLED，不抛 ImportError，不阻断其他渠道）
"""

from __future__ import annotations

import asyncio
import json
import socket
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest

from backend.core.auth import create_access_token
from backend.services import config as config_mod
from backend.services import push_notifications as push_mod
from backend.services import sign_task_notify
from backend.services.notification_channels import NOTIFY_CHANNELS


def _auth_headers() -> dict[str, str]:
    token = create_access_token(
        {"sub": "admin"},
        expires_delta=timedelta(hours=1),
    )
    return {"Authorization": f"Bearer {token}"}


def test_apprise_global_settings_roundtrip_encrypts_urls_and_masks_response(
    client, db_session
):
    from backend.services.config import get_config_service

    urls_text = (
        "https://hooks.example.com/notify?token=supersecret123\n"
        "ntfy://ntfy.example.org/mytopic"
    )
    resp = client.post(
        "/api/config/settings",
        json={"apprise_urls": urls_text},
        headers=_auth_headers(),
    )
    assert resp.status_code == 200, resp.text

    # 1. GET 接口不回传明文，只返回 apprise_urls_set=True
    got = client.get("/api/config/settings", headers=_auth_headers()).json()
    assert got.get("apprise_urls") is None
    assert got.get("apprise_urls_set") is True

    # 2. 磁盘密文落盘（fernet: 前缀），绝不含明文 token
    cfg_svc = get_config_service()
    raw_disk = json.loads(
        cfg_svc._get_global_settings_file().read_text(encoding="utf-8")
    )
    disk_val = raw_disk.get("apprise_urls")
    assert isinstance(disk_val, str) and disk_val.startswith("fernet:")
    assert "supersecret123" not in disk_val

    # 3. 内存读取自动解密为明文
    loaded = cfg_svc.get_global_settings()
    assert loaded.get("apprise_urls") == urls_text

    # 4. 传空字符串保留已有值
    resp_keep = client.post(
        "/api/config/settings",
        json={"timezone": "UTC", "apprise_urls": ""},
        headers=_auth_headers(),
    )
    assert resp_keep.status_code == 200
    assert cfg_svc.get_global_settings().get("apprise_urls") == urls_text

    # 5. 全量配置导出脱敏，不泄露明文 URL
    exported = cfg_svc.export_all_configs()
    assert "supersecret123" not in exported
    assert "ntfy.example.org" not in exported

    # 6. 超过 20 条 URL 返回 HTTP 422
    too_many = "\n".join(f"https://hooks.example.com/p/{i}" for i in range(21))
    resp_422 = client.post(
        "/api/config/settings",
        json={"apprise_urls": too_many},
        headers=_auth_headers(),
    )
    assert resp_422.status_code == 422

    # 7. 传 null 显式清除
    resp_clear = client.post(
        "/api/config/settings",
        json={"apprise_urls": None},
        headers=_auth_headers(),
    )
    assert resp_clear.status_code == 200
    got_after = client.get("/api/config/settings", headers=_auth_headers()).json()
    assert got_after.get("apprise_urls") is None
    assert got_after.get("apprise_urls_set") is False


@pytest.mark.asyncio
async def test_apprise_blocks_file_and_private_urls_enforces_limit_and_isolates_failures(
    monkeypatch,
):

    active_count = 0
    max_observed = 0
    delivered_urls: list[str] = []

    async def deliver(url, title, body, timeout):
        nonlocal active_count, max_observed
        active_count += 1
        max_observed = max(max_observed, active_count)
        try:
            await asyncio.sleep(0)
            if "fail.example.com" in url:
                raise RuntimeError(f"upstream failed for {url} with token=test-token")
            if "slow.example.com" in url:
                raise TimeoutError
            if "127.0.0.1" in url or "169.254.169.254" in url or "10.0.0.5" in url:
                return False
            delivered_urls.append(url)
            return True
        finally:
            active_count -= 1

    monkeypatch.setattr(push_mod.importlib.util, "find_spec", lambda name: object())
    monkeypatch.setattr(push_mod, "_deliver_apprise", deliver)

    urls_text = "\n".join(
        [
            "file:///etc/passwd",
            "json://127.0.0.1/hook",
            "https://169.254.169.254/latest/meta-data",
            "gotify://10.0.0.5/secret",
            "https://hooks.example.com/ok1?token=abc",
            "json://fail.example.com/secretpath?key=xyz",
            "https://slow.example.com/timeout",
            "https://hooks.example.com/ok2",
        ]
    )

    result = await push_mod.send_apprise_notification(
        urls_text,
        title="Test Title",
        body="Test Body",
        timeout=0.08,
        max_urls=20,
        max_concurrency=2,
    )

    # 非法协议在启动前跳过，内网目标在实际连接时拒绝。
    assert result["skipped"] == 1
    assert result["sent"] == 2
    assert result["failed"] == 5
    assert len(delivered_urls) == 2
    assert max_observed <= 2
    # 报错信息严格脱敏，不得泄露 token/key/敏感路径
    joined_errors = "\n".join(result["errors"])
    assert "topsecret999" not in joined_errors
    assert "test-token" not in joined_errors
    assert "secretpath" not in joined_errors
    assert "xyz" not in joined_errors

    # 超过 max_urls 时截断并计入 skipped
    many_urls = "\n".join(f"https://hooks.example.com/n/{i}" for i in range(5))
    res_limited = await push_mod.send_apprise_notification(
        many_urls,
        title="Limit",
        body="Body",
        timeout=1.0,
        max_urls=3,
        max_concurrency=2,
    )
    assert res_limited["sent"] == 3
    assert res_limited["skipped"] == 2


@pytest.mark.asyncio
async def test_dispatch_matrix_notification_routes_to_apprise_channel(monkeypatch):
    assert "apprise" in NOTIFY_CHANNELS
    assert NOTIFY_CHANNELS["apprise"].settings_key == "apprise_urls"

    settings = {
        "telegram_bot_notify_enabled": True,
        "telegram_bot_task_failure_enabled": True,
        "telegram_bot_task_success_enabled": True,
        "apprise_urls": "https://hooks.example.com/apprise",
    }

    class _FakeCfg:
        def get_global_settings(self):
            return dict(settings)

    monkeypatch.setattr(config_mod, "get_config_service", lambda: _FakeCfg())
    monkeypatch.setattr(push_mod, "is_in_quiet_hours", lambda cfg: False)

    mock_apprise = AsyncMock(
        return_value={"sent": 1, "failed": 0, "skipped": 0, "errors": []}
    )
    monkeypatch.setattr(push_mod, "send_apprise_notification", mock_apprise)

    await push_mod.dispatch_matrix_notification(
        settings,
        title="签到完成",
        fields=[("账号", "acc1"), ("任务", "daily")],
        footer="OK",
        channel_ids=["apprise"],
    )
    mock_apprise.assert_awaited_once()
    call_args = mock_apprise.await_args.args
    assert call_args[0] == "https://hooks.example.com/apprise"
    assert call_args[1] == "签到完成"

    # 通过任务级通知接口走通 notify_channel_ids=["apprise"]
    mock_apprise.reset_mock()
    await sign_task_notify.send_success_notification(
        account_name="acc1",
        task_name="daily",
        message="done",
        channel_ids=["apprise"],
    )
    mock_apprise.assert_awaited_once()


@pytest.mark.asyncio
async def test_apprise_graceful_fallback_when_package_missing(monkeypatch, caplog):
    monkeypatch.setattr(push_mod.importlib.util, "find_spec", lambda name: None)

    # 直接调用 send_apprise_notification 优雅返回 APPRISE_NOT_INSTALLED
    res = await push_mod.send_apprise_notification(
        "https://hooks.example.com/a\nhttps://hooks.example.com/b",
        title="t",
        body="b",
    )
    assert res["sent"] == 0
    assert res["failed"] == 0
    assert res["skipped"] == 2
    assert "APPRISE_NOT_INSTALLED" in res["errors"]

    # 分发层遇到 APPRISE_NOT_INSTALLED 记录警告并继续执行其他渠道
    mock_wecom = AsyncMock()
    monkeypatch.setattr(push_mod, "send_wecom_message", mock_wecom)
    monkeypatch.setattr(push_mod, "is_in_quiet_hours", lambda cfg: False)

    settings = {
        "apprise_urls": "https://hooks.example.com/a",
        "wecom_webhook_url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc",
    }
    with caplog.at_level("WARNING", logger="backend.push_notifications"):
        await push_mod.dispatch_matrix_notification(
            settings,
            title="t",
            fields=[("账号", "acc1")],
            channel_ids=["apprise", "wecom"],
        )

    mock_wecom.assert_awaited_once()
    assert any("APPRISE_NOT_INSTALLED" in rec.message for rec in caplog.records)


def test_apprise_socket_connect_pins_resolved_address(monkeypatch):
    from backend.services.apprise_worker import PublicSocket

    connections = []
    monkeypatch.setattr(
        socket.socket, "connect", lambda self, address: connections.append(address)
    )

    def resolve(host, port, family, socktype, proto):
        addresses = {
            "public.example": ["93.184.216.34"],
            "private.example": ["127.0.0.1"],
            "mixed.example": ["93.184.216.34", "127.0.0.1"],
        }
        return [(family, socktype, proto, "", (ip, port)) for ip in addresses[host]]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    with PublicSocket() as connection:
        connection.connect(("public.example", 443))
        with pytest.raises(OSError, match="public IP"):
            connection.connect(("private.example", 443))
        with pytest.raises(OSError, match="public IP"):
            connection.connect(("mixed.example", 443))
    assert connections == [("93.184.216.34", 443)]


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["127.0.0.1", "localhost", "127.1"])
async def test_apprise_worker_blocks_local_destination(monkeypatch, target):
    pytest.importorskip("apprise")

    async def unexpected_request(reader, writer):
        connected.set()
        writer.close()
        await writer.wait_closed()

    connected = asyncio.Event()
    server = await asyncio.start_server(unexpected_request, "127.0.0.1", 0)
    async with server:
        port = server.sockets[0].getsockname()[1]
        monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{port}")
        result = await push_mod.send_apprise_notification(
            f"json://{target}:{port}/notify", "title", "body"
        )
    assert result["failed"] == 1
    assert not connected.is_set()
