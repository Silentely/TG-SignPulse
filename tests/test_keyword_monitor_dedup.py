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
