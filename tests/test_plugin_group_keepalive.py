"""Community plugin `group_keepalive` 回归测试。

覆盖：
1. plugin.json 严格通过 community_plugins/schema.json 校验、AST 安全审计与 main.py 真实加载
2. 多行文案随机抽取、素材宏渲染与 0-20s 撤回延迟上限钳制
3. 撤回权限不足（MessageDeleteForbidden 等）仅记警告不失败，不触发重复刷屏
4. min_interval_minutes 冷却期通过 ctx.storage 持久化防刷屏
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tg_signer.core.plugins import (
    PluginContext,
    PluginRegistry,
    audit_plugin_source,
)
from tg_signer.core.template import get_data_dict_resolver, set_data_dict_resolver

jsonschema = pytest.importorskip("jsonschema")

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_DIR = REPO_ROOT / "community_plugins" / "group_keepalive"
SCHEMA_PATH = REPO_ROOT / "community_plugins" / "schema.json"


class _MemoryStorage:
    def __init__(self):
        self._data: dict[str, object] = {}

    async def get(self, key: str, default=None):
        return self._data.get(key, default)

    async def set(self, key: str, value):
        self._data[key] = value


class _CaptureLogger:
    def __init__(self):
        self.entries: list[tuple[str, str]] = []

    def log(self, msg: str, level: str = "INFO"):
        self.entries.append((level.upper(), msg))


@pytest.fixture(autouse=True)
def _clean_registry():
    PluginRegistry.clear()
    yield
    PluginRegistry.clear()


def test_group_keepalive_manifest_validates_against_community_schema_and_loads_main_py():
    manifest_path = PLUGIN_DIR / "plugin.json"
    main_path = PLUGIN_DIR / "main.py"
    readme_path = PLUGIN_DIR / "README.md"

    assert manifest_path.is_file(), f"Missing {manifest_path}"
    assert main_path.is_file(), f"Missing {main_path}"
    assert readme_path.is_file(), f"Missing {readme_path}"

    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    jsonschema.validate(instance=manifest, schema=schema)

    assert manifest["id"] == "group_keepalive"
    assert manifest["mode"] == "active"
    assert manifest["context_version"] == 2
    assert manifest["plugin_api"] == "2.0"
    assert manifest["permissions"] == ["message_write", "storage"]

    # params_schema 不得使用 array，且包含约定参数
    param_map = {item["name"]: item for item in manifest.get("params_schema", [])}
    assert set(param_map.keys()) >= {
        "messages_text",
        "delete_after_seconds",
        "min_interval_minutes",
    }
    for item in manifest["params_schema"]:
        assert item["type"] != "array"

    # 通过 AST 安全审计
    source = main_path.read_text(encoding="utf-8")
    audit_errors = audit_plugin_source(source)
    assert not audit_errors, f"AST audit errors: {audit_errors}"

    # 真实插件加载器发现并注册 main.py
    loaded = PluginRegistry.load_plugins_from_dir(PLUGIN_DIR)
    assert loaded >= 1
    meta = PluginRegistry.get("group_keepalive")
    assert meta is not None
    assert meta.context_version == 2
    assert meta.mode == "active"
    assert meta.permissions == ["message_write", "storage"]


@pytest.mark.asyncio
async def test_group_keepalive_sends_random_line_and_auto_deletes_within_timeout_budget(
    monkeypatch,
):
    PluginRegistry.load_plugins_from_dir(PLUGIN_DIR)
    meta = PluginRegistry.get("group_keepalive")
    assert meta is not None

    prev_resolver = get_data_dict_resolver()
    set_data_dict_resolver(
        lambda name, mode="random": "早安词条" if name == "greet" else None
    )
    try:
        sleep_calls: list[float] = []

        async def _fake_sleep(sec: float):
            sleep_calls.append(sec)

        monkeypatch.setattr(asyncio, "sleep", _fake_sleep)

        app = SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(id=7788)),
            delete_messages=AsyncMock(return_value=True),
        )
        storage = _MemoryStorage()
        logger = _CaptureLogger()
        ctx = PluginContext(
            app=app,
            chat_id=-1001234567890,
            params={
                "messages_text": "\n  你好 {dict:greet}  \n\n  打卡 {dict:greet}  \n",
                "delete_after_seconds": 99,  # 超过 20 秒上限，应被钳制为 20
                "min_interval_minutes": 60,
            },
            logger=logger,
            plugin_name="group_keepalive",
            context_version=2,
        )
        ctx.storage = storage

        ok = await meta.handler(ctx)
        assert ok is True
        app.send_message.assert_awaited_once()
        sent_text = app.send_message.await_args.args[1]
        assert sent_text in {"你好 早安词条", "打卡 早安词条"}
        assert sleep_calls == [20]
        app.delete_messages.assert_awaited_once_with(-1001234567890, message_ids=[7788])

        # delete_after_seconds=0 时不撤回
        sleep_calls.clear()
        app.send_message.reset_mock()
        app.delete_messages.reset_mock()
        ctx_no_del = PluginContext(
            app=app,
            chat_id=-1001234567890,
            params={
                "messages_text": "冒泡一下",
                "delete_after_seconds": 0,
                "min_interval_minutes": 0,
            },
            logger=logger,
            plugin_name="group_keepalive",
            context_version=2,
        )
        ctx_no_del.storage = _MemoryStorage()
        assert await meta.handler(ctx_no_del) is True
        assert sleep_calls == []
        app.delete_messages.assert_not_awaited()
    finally:
        set_data_dict_resolver(prev_resolver)


@pytest.mark.asyncio
async def test_group_keepalive_tolerates_delete_forbidden_without_failing_task(
    monkeypatch,
):
    PluginRegistry.load_plugins_from_dir(PLUGIN_DIR)
    meta = PluginRegistry.get("group_keepalive")
    assert meta is not None

    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    app = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(id=9901)),
        delete_messages=AsyncMock(
            side_effect=PermissionError("MESSAGE_DELETE_FORBIDDEN")
        ),
    )
    storage = _MemoryStorage()
    logger = _CaptureLogger()
    ctx = PluginContext(
        app=app,
        chat_id=-100999,
        params={
            "messages_text": "日常保号",
            "delete_after_seconds": 5,
            "min_interval_minutes": 60,
        },
        logger=logger,
        plugin_name="group_keepalive",
        context_version=2,
    )
    ctx.storage = storage

    # 撤回被拒仅记录警告并返回 True，不导致任务失败重试刷屏
    ok = await meta.handler(ctx)
    assert ok is True
    app.send_message.assert_awaited_once()
    app.delete_messages.assert_awaited_once()
    assert any(level == "WARNING" for level, _ in logger.entries)
    assert await storage.get("keepalive:last_sent_at") is not None


@pytest.mark.asyncio
async def test_group_keepalive_enforces_min_interval_cooldown_via_storage(monkeypatch):
    PluginRegistry.load_plugins_from_dir(PLUGIN_DIR)
    meta = PluginRegistry.get("group_keepalive")
    assert meta is not None

    import time as time_mod

    current_ts = [1_700_000_000.0]
    monkeypatch.setattr(time_mod, "time", lambda: current_ts[0])

    app = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(id=101)),
        delete_messages=AsyncMock(return_value=True),
    )
    storage = _MemoryStorage()
    logger = _CaptureLogger()

    def _make_ctx():
        c = PluginContext(
            app=app,
            chat_id=-100888,
            params={
                "messages_text": "保号发言",
                "delete_after_seconds": 0,
                "min_interval_minutes": 60,
            },
            logger=logger,
            plugin_name="group_keepalive",
            context_version=2,
        )
        c.storage = storage
        return c

    # 第 1 次：正常发言
    assert await meta.handler(_make_ctx()) is True
    assert app.send_message.await_count == 1

    # 30 分钟后再次触发：仍在 60 分钟冷却期内，直接跳过不发言
    current_ts[0] += 30 * 60
    assert await meta.handler(_make_ctx()) is True
    assert app.send_message.await_count == 1

    # 再过 31 分钟（累计 61 分钟）：超过冷却期，允许发言
    current_ts[0] += 31 * 60
    assert await meta.handler(_make_ctx()) is True
    assert app.send_message.await_count == 2
