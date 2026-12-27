"""
关键词监听重启去重测试。

服务重启/重连后 Telegram 会补投停机期间的旧消息，
按 (账号, 会话) 已处理水位跳过，避免重复命中、推送与命中记录。
"""

import asyncio
import dataclasses
import json
import os
import threading
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from backend.services.keyword_monitor import (
    KeywordMonitorRule,
    KeywordMonitorService,
)
from backend.services.keyword_monitor import (
    runtime as runtime_mod,
)


class _FakeSettings:
    def __init__(self, workdir: Path):
        self._workdir = workdir

    def resolve_workdir(self) -> Path:
        return self._workdir


class _FakeConfig:
    def get_global_settings(self) -> dict:
        return {}

    def get_telegram_config(self) -> dict:
        return {}


def _make_message(*, text: str, id: int, chat_id: int):
    message = MagicMock()
    message.text = text
    message.caption = None
    message.id = id
    message.chat.id = chat_id
    message.chat.title = "Group"
    message.chat.username = None
    message.chat.type = "supergroup"
    message.from_user = None
    message.link = None
    return message


def _make_rule(chat_id: int = 1001) -> KeywordMonitorRule:
    return KeywordMonitorRule(
        account_name="acc",
        task_name="listen_a",
        chat_id=chat_id,
        chat_name="Group",
        message_thread_id=None,
        sender_filter=None,
        action={"keywords": ["code"], "push_channel": "telegram"},
    )


def test_is_seen_message_marks_and_skips():
    service = KeywordMonitorService()
    # 模拟从历史记录加载的基准水位 (baseline=8)
    service._seen_baseline["acc:1001"] = 8
    service._seen["acc:1001"] = 8

    # 历史消息（<= 8）跳过
    assert service._is_seen_message("acc", 1001, 8) is True
    assert service._is_seen_message("acc", 1001, 7) is True

    # 新消息首次到达接收，重复到达跳过
    assert service._is_seen_message("acc", 1001, 10) is False
    assert service._is_seen_message("acc", 1001, 10) is True

    # 乱序到达的新消息（9 > 8 baseline 且未在 window 中）允许正常接收
    assert service._is_seen_message("acc", 1001, 9) is False
    assert service._is_seen_message("acc", 1001, 9) is True

    assert service._is_seen_message("acc", 1001, 11) is False
    assert service._is_seen_message("acc", 1001, 11) is True

    # 不同账号 / 会话水位互相独立
    assert service._is_seen_message("acc", 1002, 10) is False
    assert service._is_seen_message("other", 1001, 10) is False

    # 无消息 ID 不参与去重，也不推进水位
    assert service._is_seen_message("acc", 1001, None) is False


def test_seen_state_persist_roundtrip(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(runtime_mod, "settings", _FakeSettings(tmp_path))
    service = KeywordMonitorService()
    service._is_seen_message("acc", 1001, 42)
    service._maybe_persist_seen_state(force=True)

    path = tmp_path / "keyword_monitor" / "seen.json"
    assert path.exists()

    # 新实例（模拟重启）加载水位后跳过旧消息
    service2 = KeywordMonitorService()
    service2._load_seen_state()
    assert service2._is_seen_message("acc", 1001, 42) is True
    assert service2._is_seen_message("acc", 1001, 43) is False


def test_seen_state_corrupt_or_dirty_file(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(runtime_mod, "settings", _FakeSettings(tmp_path))
    path = tmp_path / "keyword_monitor" / "seen.json"
    path.parent.mkdir(parents=True, exist_ok=True)

    # 损坏 JSON 不抛异常，从空水位开始
    path.write_text("{not-json", encoding="utf-8")
    service = KeywordMonitorService()
    service._load_seen_state()
    assert service._is_seen_message("acc", 1001, 5) is False

    # 非 int / 非正整数条目被过滤，合法条目生效
    path.write_text(
        json.dumps({"acc:1001": "oops", "acc:1002": 7, "acc:1003": -1}),
        encoding="utf-8",
    )
    service._load_seen_state()
    assert service._is_seen_message("acc", 1002, 7) is True
    assert service._is_seen_message("acc", 1001, 999) is False
    assert service._is_seen_message("acc", 1003, 100) is False


@pytest.mark.asyncio
async def test_stop_persists_seen_state(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(runtime_mod, "settings", _FakeSettings(tmp_path))
    service = KeywordMonitorService()
    service._is_seen_message("acc", 1001, 42)
    await service.stop()
    path = tmp_path / "keyword_monitor" / "seen.json"
    assert path.exists()
    assert json.loads(path.read_text(encoding="utf-8")) == {"acc:1001": 42}


@pytest.mark.asyncio
async def test_on_message_skips_duplicate_after_restart(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(runtime_mod, "settings", _FakeSettings(tmp_path))
    monkeypatch.setattr(
        "backend.services.config.get_config_service", lambda: _FakeConfig()
    )
    hit_recorder = MagicMock()
    monkeypatch.setattr(
        "backend.services.keyword_monitor.hits.record_keyword_hit", hit_recorder
    )
    push = AsyncMock()
    monkeypatch.setattr(runtime_mod, "send_keyword_push", push)

    service = KeywordMonitorService()
    service._rules = [_make_rule()]
    client = MagicMock()

    message = _make_message(text="hello code", id=101, chat_id=1001)
    await service._on_message("acc", client, message)
    assert push.call_count == 1
    assert hit_recorder.call_count == 1

    # 模拟重启：水位已落盘，新实例加载后跳过同一条补投消息
    service2 = KeywordMonitorService()
    service2._rules = service._rules
    service2._load_seen_state()
    await service2._on_message("acc", client, message)
    assert push.call_count == 1
    assert hit_recorder.call_count == 1

    # 停机期间的新消息（更高 ID）正常处理
    message2 = _make_message(text="hello code again", id=102, chat_id=1001)
    await service2._on_message("acc", client, message2)
    assert push.call_count == 2
    assert hit_recorder.call_count == 2


@pytest.mark.asyncio
async def test_on_message_skips_without_side_effects(tmp_path: Path, monkeypatch):
    """已见消息在规则判定前短路，不产生日志与命中副作用。"""
    monkeypatch.setattr(runtime_mod, "settings", _FakeSettings(tmp_path))
    monkeypatch.setattr(
        "backend.services.config.get_config_service", lambda: _FakeConfig()
    )
    hit_recorder = MagicMock()
    monkeypatch.setattr(
        "backend.services.keyword_monitor.hits.record_keyword_hit", hit_recorder
    )
    push = AsyncMock()
    monkeypatch.setattr(runtime_mod, "send_keyword_push", push)

    service = KeywordMonitorService()
    service._rules = [_make_rule()]
    client = MagicMock()

    message = _make_message(text="hello code", id=101, chat_id=1001)
    await service._on_message("acc", client, message)
    assert push.call_count == 1
    # 直接再次投递同一条消息（无重启、同实例）：水位同样拦截
    await service._on_message("acc", client, message)
    assert push.call_count == 1
    assert hit_recorder.call_count == 1
    # 无文本消息不推进水位，不产生副作用
    no_text = _make_message(text="", id=200, chat_id=1001)
    await service._on_message("acc", client, no_text)
    assert push.call_count == 1


@pytest.mark.asyncio
async def test_sync_cleans_up_client_on_aenter_failure(tmp_path: Path, monkeypatch):
    """当 client.__aenter__ 抛出异常时，必须调用 close_client_by_name 清理残留客户端实例。"""
    fake_settings = _FakeSettings(tmp_path)
    fake_settings.resolve_session_dir = lambda: tmp_path / "sessions"
    monkeypatch.setattr(runtime_mod, "settings", fake_settings)
    monkeypatch.setattr(
        "backend.services.config.get_config_service", lambda: _FakeConfig()
    )

    closed_accounts = []

    async def _fake_close(name, workdir=None):
        closed_accounts.append(name)

    monkeypatch.setattr("tg_signer.core.close_client_by_name", _fake_close)

    mock_client = MagicMock()
    mock_client.__aenter__ = AsyncMock(side_effect=RuntimeError("connection dropped"))
    mock_client.add_handler = MagicMock(return_value=("handler_obj", 0))
    mock_client.remove_handler = MagicMock()

    service = KeywordMonitorService()
    monkeypatch.setattr(service, "_load_rules", lambda: [_make_rule()])
    monkeypatch.setattr(
        "tg_signer.core.get_client", lambda *args, **kwargs: mock_client
    )

    await service.restart_from_tasks()
    assert "acc" in closed_accounts
    assert mock_client.remove_handler.call_count == 2
    assert mock_client not in service._gateway_specs
    mock_client.remove_handler.assert_called_with("handler_obj", 0)


@pytest.mark.asyncio
async def test_shared_listener_starts_only_for_account_that_can_access_target(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    settings = _FakeSettings(tmp_path)
    settings.resolve_session_dir = lambda: tmp_path / "sessions"
    monkeypatch.setattr(runtime_mod, "settings", settings)
    monkeypatch.setattr(runtime_mod, "get_session_mode", lambda: "file")
    monkeypatch.setattr(
        runtime_mod, "load_account_session_string", lambda *a, **kw: None
    )
    monkeypatch.setattr("backend.services.config.get_config_service", _FakeConfig)
    chat = {
        "chat_id": -123,
        "name": "Shared group",
        "resolved_target": {},
        "actions": [{"action": 8, "keywords": ["code"]}],
    }
    tasks = [
        {
            "account_name": account,
            "account_names": ["a", "b"],
            "name": "shared",
            "chats": [chat],
        }
        for account in ("a", "b")
    ]
    monkeypatch.setattr(
        "backend.services.sign_tasks.get_sign_task_service",
        lambda: SimpleNamespace(list_tasks=lambda **kwargs: tasks),
    )
    clients = {account: MagicMock() for account in ("a", "b")}
    for account, client in clients.items():
        client.get_chat = AsyncMock(
            return_value=SimpleNamespace(id=-123, is_banned=account == "b")
        )
        client.get_dialogs = AsyncMock(return_value=[])
        client.add_handler.return_value = ("handler", 0)
    monkeypatch.setattr("tg_signer.core.get_client", lambda name, **kw: clients[name])

    service = KeywordMonitorService()
    await service.restart_from_tasks()
    try:
        assert service.get_task_history_entry("shared", "a")["success"] is True
        assert service.get_task_history_entry("shared", "b")["success"] is False
        assert "无法确认当前账号可访问" in "\n".join(
            service.get_task_logs("shared", "b")
        )
        assert [rule.account_name for rule in service._rules] == ["a"]
        assert service._rules[0].chat_id == -123
        clients["a"].get_chat.assert_awaited_once_with(-123)
        clients["b"].__aexit__.assert_awaited_once()
    finally:
        await service.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("same_chat_rule", [False, True])
async def test_message_during_target_validation_can_be_delivered_after_start(
    tmp_path, monkeypatch, same_chat_rule
):
    from types import SimpleNamespace

    settings = _FakeSettings(tmp_path)
    settings.resolve_session_dir = lambda: tmp_path / "sessions"
    monkeypatch.setattr(runtime_mod, "settings", settings)
    monkeypatch.setattr(runtime_mod, "get_session_mode", lambda: "file")
    monkeypatch.setattr(
        runtime_mod, "load_account_session_string", lambda *a, **kw: None
    )
    monkeypatch.setattr("backend.services.config.get_config_service", _FakeConfig)
    rule = dataclasses.replace(_make_rule(), resolved_target={})
    service = KeywordMonitorService()
    rules = [rule]
    if same_chat_rule:
        rules.append(dataclasses.replace(_make_rule(), task_name="legacy"))
    monkeypatch.setattr(service, "_load_rules", lambda: rules)
    push = AsyncMock()
    monkeypatch.setattr(runtime_mod, "send_keyword_push", push)
    monkeypatch.setattr(
        "backend.services.keyword_monitor.hits.record_keyword_hit", MagicMock()
    )
    client = MagicMock()
    client.add_handler.side_effect = lambda handler: (handler, 0)
    monkeypatch.setattr("tg_signer.core.get_client", lambda *args, **kwargs: client)
    message = _make_message(text="hello code", id=101, chat_id=rule.chat_id)

    async def get_chat(chat_id):
        handler = client.add_handler.call_args_list[0].args[0]
        await handler.callback(client, message)
        push.assert_not_awaited()
        return SimpleNamespace(id=chat_id)

    client.get_chat = AsyncMock(side_effect=get_chat)
    await service.restart_from_tasks()
    try:
        assert service.get_task_history_entry(rule.task_name, rule.account_name)[
            "success"
        ]
        await service._on_message(rule.account_name, client, message)
        await service._on_message(rule.account_name, client, message)
        assert push.await_count == len(rules)
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_push_failure_rule_log_is_sanitized(tmp_path: Path, monkeypatch):
    """推送失败写入规则日志（API 可见）前必须脱敏自建 Bark 的路径密钥。"""
    monkeypatch.setattr(runtime_mod, "settings", _FakeSettings(tmp_path))
    monkeypatch.setattr(
        "backend.services.config.get_config_service", lambda: _FakeConfig()
    )
    monkeypatch.setattr(
        "backend.services.keyword_monitor.hits.record_keyword_hit", MagicMock()
    )

    bark_key = "BARKDEVICEKEY123"
    bark_url = f"https://bark.myserver.com/{bark_key}"
    rule = dataclasses.replace(
        _make_rule(),
        action={
            "keywords": ["code"],
            "push_channel": "bark",
            "bark_url": bark_url,
        },
    )

    async def _failing_push(*args, **kwargs):
        request = httpx.Request("POST", bark_url)
        httpx.Response(404, request=request).raise_for_status()

    monkeypatch.setattr(runtime_mod, "send_keyword_push", _failing_push)

    service = KeywordMonitorService()
    service._rules = [rule]

    await service._on_message(
        "acc", MagicMock(), _make_message(text="hello code", id=101, chat_id=1001)
    )

    logs = service.get_task_logs("listen_a", "acc")
    assert any("关键词命中通知推送失败" in line for line in logs)
    assert all(bark_key not in line for line in logs)


async def _run_keyword_io_probe(tmp_path, monkeypatch, *, write_delay=0.0):
    from backend.services.keyword_monitor import hits, rule_state

    monkeypatch.setattr(runtime_mod, "settings", _FakeSettings(tmp_path))
    monkeypatch.setattr(hits, "get_settings", lambda: _FakeSettings(tmp_path))
    monkeypatch.setattr(
        "backend.services.config.get_config_service", lambda: _FakeConfig()
    )
    monkeypatch.setattr(runtime_mod, "send_keyword_push", AsyncMock())
    monkeypatch.setattr(runtime_mod, "_SEEN_PERSIST_INTERVAL", 0)
    hits.reset_hits_for_tests()
    loop_thread = threading.get_ident()
    writes = []

    def instrument(module, name, kind):
        original = getattr(module, name)

        def write(*args):
            writes.append((kind, threading.get_ident()))
            if write_delay:
                time.sleep(write_delay)
            return original(*args)

        monkeypatch.setattr(module, name, write)

    instrument(hits, "_write_lines_append", "hits")
    instrument(rule_state, "write_json_atomic", "rules")
    instrument(runtime_mod, "write_json_atomic", "seen")

    service = KeywordMonitorService()
    service._rules = [_make_rule()]
    client = MagicMock()
    loop_lag = []
    interval = 0.002

    async def measure():
        while True:
            started = time.perf_counter()
            await asyncio.sleep(interval)
            loop_lag.append(time.perf_counter() - started - interval)

    ticker = asyncio.create_task(measure())
    try:
        await asyncio.gather(
            *(
                service._on_message(
                    "acc", client, _make_message(text="hello code", id=i, chat_id=1001)
                )
                for i in range(1, 33)
            )
        )
        await service.stop()
        assert {kind for kind, _ in writes} == {"hits", "rules", "seen"}
        assert all(thread != loop_thread for _, thread in writes)
        assert sum(kind == "hits" for kind, _ in writes) < 32
        assert sum(kind == "rules" for kind, _ in writes) < 32
        assert json.loads((tmp_path / "keyword_monitor" / "seen.json").read_text()) == {
            "acc:1001": 32,
        }
        hits.reset_hits_for_tests()
        assert hits.list_keyword_hits()["total"] == 32
        return loop_lag
    finally:
        ticker.cancel()
        await asyncio.gather(ticker, return_exceptions=True)
        hits.reset_hits_for_tests()


@pytest.mark.asyncio
async def test_keyword_listener_batches_writes_off_loop(tmp_path, monkeypatch):
    await _run_keyword_io_probe(tmp_path, monkeypatch)


@pytest.mark.asyncio
@pytest.mark.perf
@pytest.mark.skipif(
    os.getenv("SCALE_BENCH_FULL") != "1",
    reason="关键词监听事件循环延迟探针由 SCALE_BENCH_FULL=1 启用",
)
async def test_keyword_listener_loop_lag_under_slow_writes(tmp_path, monkeypatch):
    samples = await _run_keyword_io_probe(tmp_path, monkeypatch, write_delay=0.10)
    assert len(samples) >= 20
    p95 = sorted(samples)[int(0.95 * (len(samples) - 1))]
    assert p95 < 0.05


def setup_file_monitor(tmp_path, monkeypatch, shared):
    from tg_signer.core import client as pool
    from tg_signer.core.gateway import runtime as gateway

    monkeypatch.delenv("SIGN_TASK_FORCE_IN_MEMORY", raising=False)
    monkeypatch.setenv("SIGN_TASK_SHARE_FILE_CLIENT", str(int(shared)))
    (tmp_path / "acc.session").touch()
    settings = _FakeSettings(tmp_path)
    settings.resolve_session_dir = lambda: tmp_path
    monkeypatch.setattr(runtime_mod, "settings", settings)
    monkeypatch.setattr(runtime_mod, "get_session_mode", lambda: "file")
    monkeypatch.setattr(
        runtime_mod, "load_account_session_string", lambda *a, **kw: "backup"
    )
    monkeypatch.setattr(
        "backend.services.config.get_config_service", lambda: _FakeConfig()
    )
    monkeypatch.setattr(
        "backend.services.telegram.credentials.resolve_telegram_credentials",
        lambda **kw: MagicMock(as_tuple=lambda: (12345, "hash")),
    )
    monkeypatch.setattr(
        "backend.services.telegram.credentials.ensure_session_credentials_match",
        lambda *a, **kw: None,
    )
    monkeypatch.setattr(
        pool, "resolve_account_api_credentials", lambda *a, **kw: (12345, "hash")
    )
    monkeypatch.setattr(gateway, "is_gateway_enabled", lambda: True)
    monkeypatch.setattr(pool.Client, "get_me", AsyncMock())
    monkeypatch.setattr(pool.Client, "invoke", AsyncMock())
    monkeypatch.setattr(pool.Client, "initialize", AsyncMock())

    async def connect(client):
        client.storage = MagicMock()
        client.is_connected = True
        return True

    async def close(client, **kwargs):
        await gateway.release_gateway_client(client)
        client.is_connected = False

    monkeypatch.setattr(pool.Client, "connect", connect)
    monkeypatch.setattr(pool, "_safe_close_client", close)
    handlers = []

    def attach(client, handler, group=0):
        handlers.append((handler, group))
        return handler, group

    monkeypatch.setattr(pool.Client, "add_handler", attach)
    monkeypatch.setattr(
        pool.Client, "remove_handler", lambda client, h, g: handlers.remove((h, g))
    )
    service = KeywordMonitorService()
    service._dispatcher_adapter = None
    monkeypatch.setattr(service, "_load_rules", lambda: [_make_rule()])
    monkeypatch.setattr(
        service, "_validate_account_targets", AsyncMock(return_value=set())
    )
    monkeypatch.setattr(service, "_append_rule_log", MagicMock())
    monkeypatch.setattr(service, "_on_message", AsyncMock())
    opts = {"workdir": tmp_path, "api_id": 12345, "api_hash": "hash"}
    runtime = gateway.get_gateway_runtime()
    return service, handlers, opts, runtime


@pytest.mark.asyncio
@pytest.mark.parametrize("shared", [True, False])
async def test_file_mode_monitor_and_signer_lifetime(tmp_path, monkeypatch, shared):
    from tg_signer.compat import MessageHandler
    from tg_signer.core import client as pool
    from tg_signer.core.gateway import runtime as gateway
    from tg_signer.core.signer_runner import SIGN_REPLY_HANDLER_GROUP

    service, handlers, opts, runtime = setup_file_monitor(tmp_path, monkeypatch, shared)
    async with pool.get_client(
        "acc", **opts, session_string=None if shared else "backup", no_updates=shared
    ) as probe:
        assert not probe.no_updates
        if shared:
            # 模拟旧连接已启动且禁用了更新，监听不可静默挂载或关闭探活引用。
            with monkeypatch.context() as conflict:
                conflict.setattr(probe, "_tg_signpulse_no_updates", True)
                conflict.setattr(probe, "no_updates", True)
                await service.restart_from_tasks()
                assert not service._handler_refs
                assert not handlers
                assert probe.is_connected and pool._CLIENT_REFS[probe.key] == 1
        await service.restart_from_tasks()
        monitor = service._handler_refs[0][1]
        assert monitor is probe
        assert monitor.session_string == (None if shared else "backup")
        spec = service._gateway_specs[monitor]
        first = await runtime.ensure_binding(monitor, spec)
        session = None if shared else "backup"
        async with pool.get_client(
            "acc", **opts, in_memory=not shared, session_string=session, no_updates=True
        ) as signer:
            sign_spec = gateway.build_account_client_spec(
                "acc",
                **opts,
                in_memory=not shared,
                session_string=session,
                no_updates=False,
            )
            assert (signer is monitor) is shared
            assert len(
                [key for key in pool._CLIENT_INSTANCES if key.startswith(str(tmp_path))]
            ) == (1 if shared else 2)
            assert pool._CLIENT_REFS[monitor.key] == (3 if shared else 2)
            assert (
                spec.config_fingerprint() == sign_spec.config_fingerprint()
            ) is shared
            for _ in range(3):
                binding = await runtime.ensure_binding(signer, sign_spec)
                assert (binding.actor is first.actor) is shared
                assert await runtime.ensure_binding(monitor, spec) is first
            if shared:
                from types import SimpleNamespace

                from tests.test_signer_actions import DummySigner
                from tg_signer.compat import InlineKeyboardMarkup
                from tg_signer.config import ClickKeyboardByTextAction, SignChatV3
                from tg_signer.core.signer_runner import SignerRunnerMixin

                class Receiver(DummySigner, SignerRunnerMixin):
                    pass

                receiver = Receiver()
                receiver.app = signer
                action = ClickKeyboardByTextAction(
                    text="返回主菜单", continue_on_error=True
                )
                next_action = ClickKeyboardByTextAction(text="签到")
                chat = SignChatV3(chat_id=1001, actions=[action, next_action])
                receiver.context.sign_chats = {1001: [chat]}
                reply = AsyncMock(wraps=receiver.on_message)
                ref = signer.add_handler(
                    MessageHandler(reply), group=SIGN_REPLY_HANDLER_GROUP
                )
                msg = _make_message(text="code", id=9, chat_id=1001)
                msg.message_thread_id = msg.reply_to_top_message_id = None
                msg.outgoing = False
                msg.reply_markup = InlineKeyboardMarkup(
                    [[SimpleNamespace(text="签到", callback_data=b"sign")]]
                )
                for group in sorted({g for _, g in handlers}):
                    handler = next(
                        h
                        for h, g in handlers
                        if group == g and isinstance(h, MessageHandler)
                    )
                    await handler.callback(signer, msg)
                reply.assert_awaited_once_with(signer, msg)
                service._on_message.assert_awaited_once_with("acc", monitor, msg)
                assert await receiver.wait_for(
                    chat, action, timeout=0.2, next_action=next_action
                )
                signer.remove_handler(*ref)
            await service.stop()
            assert not handlers
            assert signer.is_connected
        assert probe.is_connected
    assert probe.key not in pool._CLIENT_REFS
    assert probe.key not in pool._CLIENT_INSTANCES
    assert signer.key not in pool._CLIENT_INSTANCES
    await gateway.shutdown_gateway_runtime()


@pytest.mark.asyncio
async def test_validation_window_send_uses_account_write_lock(tmp_path, monkeypatch):
    import asyncio

    from backend.services.keyword_monitor.continue_actions import (
        execute_continue_action,
    )
    from backend.utils.account_locks import get_account_lock
    from tg_signer.compat import errors, raw
    from tg_signer.core import client as pool
    from tg_signer.core.gateway.rate_limit import FloodWaitActiveError
    from tg_signer.core.kurigram_compat import managed_rpc_active, patched_invoke

    service, handlers, _, runtime = setup_file_monitor(tmp_path, monkeypatch, True)
    binding = AsyncMock(return_value=None)
    monkeypatch.setattr(runtime, "ensure_binding", binding)
    limiter = runtime.rate_limiter
    sleep = AsyncMock()
    monkeypatch.setattr(limiter, "_sleep", sleep)
    ready = asyncio.Event()
    clients = []
    sdk = AsyncMock(side_effect=errors.FloodWait(3600))

    async def send(client, chat_id, text, **kwargs):
        assert managed_rpc_active()
        assert limiter.write_lock("acc").locked()
        await patched_invoke(
            client,
            raw.functions.messages.SendMessage(
                peer=raw.types.InputPeerSelf(), message=text, random_id=1
            ),
            invoke_fn=sdk,
            retries=10,
            sleep_threshold=10,
        )

    attach = pool.Client.add_handler

    def attach_with_spec(client, handler, group=0):
        assert service._gateway_specs[client].account_name == "acc"
        return attach(client, handler, group)

    monkeypatch.setattr(pool.Client, "add_handler", attach_with_spec)
    monkeypatch.setattr(pool.Client, "send_message", send)
    rule = _make_rule()
    monkeypatch.setattr(service, "_load_rules", lambda: [rule])

    async def validate(client, rules):
        clients.append(client)
        # 校验期已经持有调度锁，未绑定的写入仍须等待 Gateway 的账号写锁。
        assert get_account_lock("acc").locked()
        ready.set()
        for _ in range(2):
            with pytest.raises(FloodWaitActiveError):
                await execute_continue_action(
                    service, client, rule.chat_id, None, {"action": 1, "text": "hello"}
                )
        return {rule.task_name}

    monkeypatch.setattr(service, "_validate_account_targets", validate)
    async with limiter.write_lock("acc"):
        start = asyncio.create_task(service.restart_from_tasks())
        await asyncio.wait_for(ready.wait(), 2)
        sdk.assert_not_called()
        assert not start.done()
    await asyncio.wait_for(start, 2)

    sdk.assert_awaited_once()
    assert sdk.await_args.kwargs == {
        "retries": 1,
        "sleep_threshold": 0,
        "retry_delay": 0,
    }
    assert 0 < limiter.remaining_cooldown("acc") <= 3600
    assert not limiter.write_lock("acc").locked()
    sleep.assert_not_awaited()
    assert not handlers
    assert clients[0] not in service._gateway_specs
    assert not clients[0].is_connected
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_same_account_continue_sequences_do_not_interleave(tmp_path, monkeypatch):
    import asyncio

    from backend.services.keyword_monitor import continue_actions
    from backend.utils.account_locks import get_account_lock
    from tg_signer.core import client as pool
    from tg_signer.core.gateway.runtime import build_account_client_spec
    from tg_signer.core.kurigram_compat import managed_rpc_active

    service, _, opts, runtime = setup_file_monitor(tmp_path, monkeypatch, True)
    first_step_done = asyncio.Event()
    resume_first = asyncio.Event()
    sequence_lock = get_account_lock("acc")
    write_lock = runtime.rate_limiter.write_lock("acc")
    sent = []

    async def send(client, chat_id, text, **kwargs):
        assert sequence_lock.locked()
        assert write_lock.locked()
        assert managed_rpc_active()
        sent.append(text)

    execute_step = continue_actions.execute_continue_action

    async def pause_between_steps(
        service, client, chat_id, thread_id, action, **kwargs
    ):
        result = await execute_step(
            service, client, chat_id, thread_id, action, **kwargs
        )
        if action["text"] == "A1":
            assert not write_lock.locked()
            first_step_done.set()
            await resume_first.wait()
        return result

    monkeypatch.setattr(pool.Client, "get_chat", AsyncMock())
    monkeypatch.setattr(pool.Client, "send_message", send)
    monkeypatch.setattr(
        continue_actions, "execute_continue_action", pause_between_steps
    )
    message = _make_message(text="code", id=101, chat_id=1001)

    async def execute_rule(client, name):
        rule = dataclasses.replace(_make_rule(), task_name=name)
        rule.action["continue_actions"] = [
            {"action": 1, "text": f"{name}{step}", "delay": 0} for step in (1, 2)
        ]
        await service._execute_continue_actions(
            account_name="acc", client=client, rule=rule, message=message, variables={}
        )

    async with pool.get_client("acc", **opts) as client:
        service._gateway_specs[client] = build_account_client_spec("acc", **opts)
        first = asyncio.create_task(execute_rule(client, "A"))
        tasks = [first]
        try:
            await asyncio.wait_for(first_step_done.wait(), 2)
            second = asyncio.create_task(execute_rule(client, "B"))
            tasks.append(second)
            await asyncio.sleep(0)
            assert sent == ["A1"]
            assert not second.done()
        finally:
            resume_first.set()
            await asyncio.wait_for(asyncio.gather(*tasks), 3)

    assert sent == ["A1", "A2", "B1", "B2"]
    assert not sequence_lock.locked()
    await runtime.shutdown()
