import asyncio
import hashlib
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.services.keyword_monitor.continue_actions import describe_continue_action
from backend.services.sign_task_config_inspect import task_requires_updates
from tg_signer.config import (
    PluginAction,
    SignChatV3,
    SupportAction,
)
from tg_signer.core.plugins import PluginContext, PluginRegistry, PluginTimeoutError
from tg_signer.core.signer_actions import SignerActionsMixin
from tg_signer.core.signer_matchers import SignerMatchersMixin


@pytest.fixture(autouse=True)
def _preserve_plugins_in_memory(monkeypatch):
    monkeypatch.setattr(PluginRegistry, "_configured_plugins_loaded", False)
    saved = dict(PluginRegistry._plugins)
    saved_loaded = set(PluginRegistry._loaded_files)
    try:
        yield
    finally:
        PluginRegistry._plugins.clear()
        PluginRegistry._plugins.update(saved)
        PluginRegistry._loaded_files.clear()
        PluginRegistry._loaded_files.update(saved_loaded)


# Module-level registrations so that worker subprocess can resolve plugins when loading this file
def _register_action_worker_fixtures():
    PluginRegistry._plugins.pop("sync_hang_plugin_auto", None)

    @PluginRegistry.register(
        name="sync_hang_plugin_auto",
        mode="active",
        context_version=2,
    )
    def hang_handler(ctx: PluginContext):
        import time

        while True:
            time.sleep(0.05)

    PluginRegistry._plugins.pop("sync_fail_plugin", None)

    @PluginRegistry.register("sync_fail_plugin", mode="active", context_version=2)
    def sync_fail_handler(ctx: PluginContext):
        return False


_register_action_worker_fixtures()


def test_custom_plugin_enum_and_desc():
    assert SupportAction.CUSTOM_PLUGIN == 99
    assert SupportAction.CUSTOM_PLUGIN.desc == "自定义插件"
    assert SupportAction(99) == SupportAction.CUSTOM_PLUGIN


def test_plugin_action_serialization_and_defaults():
    action = PluginAction(plugin_name="math_solver")
    assert action.action == SupportAction.CUSTOM_PLUGIN
    assert action.plugin_name == "math_solver"
    assert action.mode == "reactive"
    assert action.timeout is None
    assert action.params == {}

    data = (
        action.to_jsonable()
        if hasattr(action, "to_jsonable")
        else (action.model_dump() if hasattr(action, "model_dump") else action.dict())
    )
    assert data["action"] == 99
    assert data["plugin_name"] == "math_solver"
    assert data["mode"] == "reactive"


def test_plugin_action_in_sign_chat_v3():
    chat = SignChatV3(
        chat_id=123456,
        actions=[
            PluginAction(plugin_name="test_active", mode="active"),
        ],
    )
    assert not chat.requires_updates

    reactive_chat = SignChatV3(
        chat_id=123456,
        actions=[
            PluginAction(plugin_name="test_reactive", mode="reactive"),
        ],
    )
    assert reactive_chat.requires_updates


def test_task_requires_updates_with_plugin():
    active_cfg = {"chats": [{"actions": [{"action": 99, "mode": "active"}]}]}
    assert not task_requires_updates(active_cfg)

    reactive_cfg = {"chats": [{"actions": [{"action": 99, "mode": "reactive"}]}]}
    assert task_requires_updates(reactive_cfg)

    default_mode_cfg = {"chats": [{"actions": [{"action": 99}]}]}
    assert task_requires_updates(default_mode_cfg)


def test_describe_action_for_plugin():
    class DummyMatcher(SignerMatchersMixin):
        pass

    matcher = DummyMatcher()
    action = PluginAction(plugin_name="math_solver", mode="reactive")
    assert matcher._describe_action(action) == "自定义插件「math_solver」(reactive)"


def test_describe_continue_action_for_plugin():
    action = {"action": 99, "plugin_name": "math_solver"}
    assert describe_continue_action(action) == "自定义插件: math_solver"


def test_plugin_registry_register_and_get():
    PluginRegistry.clear()

    @PluginRegistry.register("demo_plugin", mode="active", description="演示插件")
    async def demo_handler(ctx: PluginContext):
        return True

    meta = PluginRegistry.get("demo_plugin")
    assert meta is not None
    assert meta.name == "demo_plugin"
    assert meta.mode == "active"
    assert meta.description == "演示插件"
    assert meta.handler is demo_handler
    assert "demo_plugin" in PluginRegistry.list_plugins()


def test_plugin_registry_rejects_duplicate_names():
    PluginRegistry.clear()

    @PluginRegistry.register("duplicate_plugin")
    def first_handler(ctx: PluginContext):
        return True

    with pytest.raises(ValueError, match="插件名称已注册"):

        @PluginRegistry.register("duplicate_plugin")
        def second_handler(ctx: PluginContext):
            return True

    assert PluginRegistry.get("duplicate_plugin").handler is first_handler


@pytest.mark.asyncio
async def test_plugin_context_logging_and_reply_and_click():
    mock_app = MagicMock()
    mock_app.send_message = AsyncMock(return_value=MagicMock(id=999))

    logged_messages = []
    mock_logger = MagicMock()
    mock_logger.log = lambda msg, level="INFO": logged_messages.append((level, msg))

    mock_msg = MagicMock()
    mock_msg.id = 100
    mock_msg.click = AsyncMock()

    ctx = PluginContext(
        app=mock_app,
        chat_id=-1001234567,
        message_thread_id=42,
        message=mock_msg,
        params={"key": "val"},
        logger=mock_logger,
    )

    ctx.log("测试日志输出", level="WARNING")
    assert logged_messages == [("WARNING", "测试日志输出")]

    res = await ctx.reply("回复内容")
    assert res.id == 999
    mock_app.send_message.assert_awaited_once_with(
        -1001234567,
        "回复内容",
        reply_to_message_id=100,
        message_thread_id=42,
    )

    mock_app.send_message.reset_mock()
    await ctx.send_message("主动消息")
    mock_app.send_message.assert_awaited_once_with(
        -1001234567,
        "主动消息",
        message_thread_id=42,
    )

    await ctx.click("确定")
    mock_msg.click.assert_awaited_once_with("确定")


def test_plugin_registry_isolation_on_broken_plugin():
    PluginRegistry.clear()
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        # 1. 目录型插件 (main.py)
        valid_dir = root / "valid_plugin"
        valid_dir.mkdir()
        (valid_dir / "main.py").write_text(
            "from tg_signer.core.plugins import PluginRegistry\n"
            "@PluginRegistry.register('valid_one', mode='reactive', context_version=2)\n"
            "def handler(ctx):\n    return True\n",
            encoding="utf-8",
        )

        # 2. 目录型插件 (__init__.py)
        init_dir = root / "init_plugin"
        init_dir.mkdir()
        (init_dir / "__init__.py").write_text(
            "from tg_signer.core.plugins import PluginRegistry\n"
            "@PluginRegistry.register('init_one', mode='active', context_version=2)\n"
            "def handler(ctx):\n    return True\n",
            encoding="utf-8",
        )

        # 3. 单文件插件 (*.py)
        (root / "single_file.py").write_text(
            "from tg_signer.core.plugins import PluginRegistry\n"
            "@PluginRegistry.register('single_one', mode='active', context_version=2)\n"
            "def handler(ctx):\n    return True\n",
            encoding="utf-8",
        )

        # 4. 损坏插件（语法错误）
        broken_dir = root / "broken_plugin"
        broken_dir.mkdir()
        (broken_dir / "main.py").write_text(
            "def broken_func(:\n    syntax error\n",
            encoding="utf-8",
        )

        # 5. 依赖缺失插件
        missing_dep_dir = root / "missing_dep_plugin"
        missing_dep_dir.mkdir()
        (missing_dep_dir / "main.py").write_text(
            "import non_existent_package_xyz_999\n",
            encoding="utf-8",
        )

        # 加载目录，断言即使存在多个故障插件也不会引发主程序崩溃
        loaded_count = PluginRegistry.load_plugins_from_dir(root)
        assert loaded_count == 3
        assert PluginRegistry.get("valid_one") is not None
        assert PluginRegistry.get("init_one") is not None
        assert PluginRegistry.get("single_one") is not None
        assert PluginRegistry.get("broken_plugin") is None


def test_plugin_registry_load_all_configured_plugins(monkeypatch, tmp_path):
    PluginRegistry.clear()
    monkeypatch.chdir(tmp_path)
    plugins_dir = tmp_path / "custom_plugins"
    plugins_dir.mkdir()
    (plugins_dir / "test_env_plugin.py").write_text(
        "from tg_signer.core.plugins import PluginRegistry\n"
        "@PluginRegistry.register('env_plugin', mode='reactive', context_version=2)\n"
        "def handler(ctx):\n    return True\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PLUGINS_DIR", str(plugins_dir))
    assert PluginRegistry.ensure_configured_plugins_loaded() == 1
    meta = PluginRegistry.get("env_plugin")
    assert meta is not None
    with patch.object(PluginRegistry, "load_all_configured_plugins") as scan:
        assert PluginRegistry.ensure_configured_plugins_loaded() == 1
        scan.assert_not_called()
    assert PluginRegistry.get("env_plugin") is meta
    assert PluginRegistry.reload_all_plugins() == 1
    assert PluginRegistry.get("env_plugin") is not meta
    assert PluginRegistry.get("env_plugin") is not None


def test_configured_plugins_retry_after_directory_error(monkeypatch, tmp_path):
    PluginRegistry.clear()
    (tmp_path / "retry.py").write_text(
        "from tg_signer.core.plugins import PluginRegistry\n"
        "@PluginRegistry.register('retry_plugin', mode='reactive', context_version=2)\n"
        "def handler(ctx):\n    return True\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(PluginRegistry, "get_builtin_directories", lambda: [])
    monkeypatch.setattr(
        PluginRegistry,
        "get_search_directories",
        lambda: [tmp_path, tmp_path / "empty_plugins"],
    )
    (tmp_path / "empty_plugins").mkdir(exist_ok=True)
    original_iterdir = Path.iterdir

    def fail_first_directory(path):
        if path == tmp_path:
            raise PermissionError("temporary failure")
        return original_iterdir(path)

    with patch.object(Path, "iterdir", fail_first_directory):
        assert PluginRegistry.ensure_configured_plugins_loaded() == 0
    assert PluginRegistry.ensure_configured_plugins_loaded() == 1
    assert PluginRegistry.get("retry_plugin") is not None
    with patch.object(Path, "iterdir") as scan:
        assert PluginRegistry.ensure_configured_plugins_loaded() == 1
        scan.assert_not_called()


def test_plugin_registry_idempotency_and_name_sanitization(monkeypatch, tmp_path):
    PluginRegistry.clear()
    monkeypatch.chdir(tmp_path)
    # 插件目录名含连字符与点号 (my-hyphen.plugin)
    plugin_dir = tmp_path / "my-hyphen.plugin"
    plugin_dir.mkdir()
    (plugin_dir / "main.py").write_text(
        "from tg_signer.core.plugins import PluginRegistry\n"
        "@PluginRegistry.register('hyphen_plugin', mode='reactive', context_version=2)\n"
        "def handler(ctx):\n    return True\n",
        encoding="utf-8",
    )
    # 单文件插件名含破折号 (single-dash.py)
    (tmp_path / "single-dash.py").write_text(
        "from tg_signer.core.plugins import PluginRegistry\n"
        "@PluginRegistry.register('dash_plugin', mode='active', context_version=2)\n"
        "def handler(ctx):\n    return True\n",
        encoding="utf-8",
    )

    # 第一次加载
    loaded1 = PluginRegistry.load_plugins_from_dir(tmp_path)
    assert loaded1 == 2
    assert PluginRegistry.get("hyphen_plugin") is not None
    assert PluginRegistry.get("dash_plugin") is not None

    # 第二次加载（幂等性：已加载文件不重复执行，新增计数为 0）
    loaded2 = PluginRegistry.load_plugins_from_dir(tmp_path)
    assert loaded2 == 0

    # load_all_configured_plugins 无论多次调用均返回已注册插件总数
    monkeypatch.setenv("PLUGINS_DIR", str(tmp_path))
    total = PluginRegistry.load_all_configured_plugins()
    assert total == 2


class DummySigner(SignerActionsMixin, SignerMatchersMixin):
    def __init__(self):
        self.app = MagicMock()
        self.app.send_message = AsyncMock()
        self.app.get_chat_history = MagicMock()
        self.log_entries = []
        self.context = MagicMock()
        self.context.chat_messages = {}
        self.context.waiting_message = None
        self.context.last_callback_answer = None

    def log(self, msg, level="INFO"):
        self.log_entries.append((level, msg))

    def _message_matches_chat_thread(self, message, chat):
        return True

    def _message_is_actionable_target(self, message, action=None):
        return True

    def _log_received_target_message(self, message):
        pass

    def _describe_action(self, action):
        return str(action)

    def _current_action_step_label(self):
        return "第 1 步"


@pytest.mark.asyncio
async def test_reply_classifier_is_consumed_by_workflow(plugin_host_timeout):
    from tg_signer.core.flow_adapter import TelegramNodeExecutor
    from tg_signer.core.flow_context import ScopedFlowContext
    from tg_signer.core.flow_models import NodeStatus
    from tg_signer.core.flow_normalizer import GraphNormalizer
    from tg_signer.plugins.manifest import PluginKind, PluginManifest

    PluginRegistry.load_all_configured_plugins()
    meta = PluginRegistry.get("reply_classifier")
    assert (
        meta
        and PluginManifest.from_plugin_meta(meta).kind == PluginKind.DECISION_PROVIDER
    )

    class ClassifierSigner(DummySigner):
        _message_is_actionable_target = (
            SignerMatchersMixin._message_is_actionable_target
        )

    signer = ClassifierSigner()
    action = PluginAction(plugin_name="reply_classifier", timeout=plugin_host_timeout)
    chat = SignChatV3(chat_id=123, actions=[action])
    user_reply = SimpleNamespace(
        id=1, chat_id=123, text="签到成功", from_user=SimpleNamespace(is_bot=False)
    )
    bot_reply = SimpleNamespace(
        id=2,
        chat_id=123,
        text="今天已经签到",
        from_user=SimpleNamespace(id=7, is_bot=True),
    )
    signer.context.chat_messages[123] = {1: user_reply, 2: bot_reply}

    graph = GraphNormalizer.from_chat(chat)
    flow = ScopedFlowContext()
    flow.set_last_output("bot receipt")
    outcome = await TelegramNodeExecutor(signer, chat, graph)(
        graph.nodes["step_0"], flow
    )
    flow.record_step_outcome(outcome)

    assert outcome.status == NodeStatus.SUCCESS
    assert flow.eval_expression(
        "steps.step_0.reply_classification == 'already_handled'"
    )
    assert flow.last_output == "bot receipt"
    assert flow.operation_receipts[-1].state.value == "not_started"
    signer.app.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_reply_classifier_clears_stale_label_when_skipped(plugin_host_timeout):
    from tg_signer.core.flow_adapter import TelegramNodeExecutor
    from tg_signer.core.flow_context import ScopedFlowContext
    from tg_signer.core.flow_models import NodeStatus
    from tg_signer.core.flow_normalizer import GraphNormalizer

    PluginRegistry.load_all_configured_plugins()
    action = PluginAction(
        plugin_name="reply_classifier",
        timeout=plugin_host_timeout,
        skip_if_matched="skip-me",
    )
    chat = SignChatV3(chat_id=123, actions=[action])
    graph = GraphNormalizer.from_chat(chat)
    flow = ScopedFlowContext()
    flow.set_last_output("skip-me")
    flow.vars["reply_classification"] = "success"
    outcome = await TelegramNodeExecutor(DummySigner(), chat, graph)(
        graph.nodes["step_0"], flow
    )
    assert outcome.status == NodeStatus.SKIPPED
    assert "reply_classification" not in flow.vars


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sample", "label"),
    [
        ("签到成功", "success"),
        ("今日已经签到，无需重复操作。", "already_handled"),
        ("请求失败，请稍后重试", "retry"),
        ("请先验证才能签到成功", "unknown"),
    ],
)
async def test_reply_classifier_debug_sample_returns_structured_output(
    sample, label, plugin_host_timeout
):
    from backend.schemas.plugins import PluginTestRequest
    from backend.services.plugins import get_plugin_service

    PluginRegistry.load_all_configured_plugins()
    result = await get_plugin_service().test_run_plugin(
        "reply_classifier", PluginTestRequest(text=sample, timeout=plugin_host_timeout)
    )
    assert result.success, result.error
    assert result.outputs == {"reply_classification": label}
    assert result.outcome == "unknown"
    assert result.sent_messages == []


@pytest.mark.asyncio
async def test_active_plugin_execution_success():
    PluginRegistry.clear()

    @PluginRegistry.register("test_act", mode="active")
    async def act_handler(ctx: PluginContext):
        return True

    signer = DummySigner()
    chat = SignChatV3(
        chat_id=123,
        actions=[
            PluginAction(plugin_name="test_act", mode="active", params={"foo": "bar"})
        ],
    )
    action = chat.actions[0]

    with patch("tg_signer.core.signer_actions.PluginProcessHost") as mock_host:
        mock_host.return_value.execute = AsyncMock(return_value=True)
        result = await signer.wait_for(chat, action, timeout=2.0)
        assert result is True
        mock_host.assert_called_once()
        assert mock_host.call_args.kwargs["plugin_name"] == "test_act"
        assert mock_host.call_args.kwargs["trigger_type"] == "active"
        assert mock_host.call_args.kwargs["ctx"].params == {"foo": "bar"}


@pytest.mark.asyncio
async def test_active_plugin_timeout_circuit_breaker():
    PluginRegistry.clear()

    @PluginRegistry.register("hang_plugin", mode="active")
    async def hang_handler(ctx: PluginContext):
        await asyncio.sleep(5.0)
        return True

    signer = DummySigner()
    chat = SignChatV3(
        chat_id=123,
        actions=[PluginAction(plugin_name="hang_plugin", mode="active", timeout=0.1)],
    )
    action = chat.actions[0]

    with pytest.raises(PluginTimeoutError) as exc_info:
        await signer.wait_for(chat, action, timeout=0.1)
    assert "超时" in str(exc_info.value) or "timed out" in str(exc_info.value).lower()


@pytest.mark.asyncio
async def test_reactive_plugin_matching_and_retry():
    PluginRegistry.clear()

    @PluginRegistry.register("reply_calc", mode="reactive")
    async def calc_handler(ctx: PluginContext):
        if ctx.message and "answer_me" in ctx.message.text:
            await ctx.reply("42")
            return True
        return False

    signer = DummySigner()
    mock_msg_wrong = MagicMock()
    mock_msg_wrong.id = 1
    mock_msg_wrong.text = "irrelevant message"

    mock_msg_right = MagicMock()
    mock_msg_right.id = 2
    mock_msg_right.text = "answer_me please"

    signer.context.chat_messages[123] = {
        1: mock_msg_wrong,
        2: mock_msg_right,
    }

    chat = SignChatV3(
        chat_id=123, actions=[PluginAction(plugin_name="reply_calc", mode="reactive")]
    )
    action = chat.actions[0]

    with patch("tg_signer.core.signer_actions.PluginProcessHost") as mock_host:
        mock_host.return_value.execute = AsyncMock(side_effect=[False, True])
        result = await signer.wait_for(chat, action, timeout=2.0)
        assert result is None  # wait_for 返回 None 代表响应式步骤成功完成
        assert signer.context.chat_messages[123][2] is None
        assert mock_host.call_count == 2


@pytest.mark.asyncio
async def test_plugin_not_found_raises():
    PluginRegistry.clear()
    signer = DummySigner()
    chat = SignChatV3(
        chat_id=123,
        actions=[PluginAction(plugin_name="unregistered_plugin", mode="active")],
    )
    action = chat.actions[0]

    with pytest.raises(RuntimeError) as exc_info:
        await signer.wait_for(chat, action, timeout=1.0)
    assert "not found in PluginRegistry" in str(exc_info.value)
    assert any("未注册或未成功加载" in entry[1] for entry in signer.log_entries)


@pytest.mark.asyncio
async def test_active_plugin_sync_handler_and_failure():
    _register_action_worker_fixtures()

    signer = DummySigner()
    chat = SignChatV3(
        chat_id=123,
        actions=[PluginAction(plugin_name="sync_fail_plugin", mode="active")],
    )
    action = chat.actions[0]

    result = await signer.wait_for(chat, action, timeout=15.0)
    assert result is False
    assert any("返回执行失败" in entry[1] for entry in signer.log_entries)


@pytest.mark.asyncio
async def test_reactive_plugin_history_fallback():
    PluginRegistry.clear()

    @PluginRegistry.register("hist_plugin", mode="reactive")
    async def hist_handler(ctx: PluginContext):
        if ctx.message and "target_hist" in ctx.message.text:
            return True
        return False

    signer = DummySigner()
    mock_msg = MagicMock()
    mock_msg.id = 99
    mock_msg.text = "target_hist here"

    async def fake_history(chat_id, limit=12):
        yield mock_msg

    signer.app.get_chat_history = fake_history

    chat = SignChatV3(
        chat_id=123, actions=[PluginAction(plugin_name="hist_plugin", mode="reactive")]
    )
    action = chat.actions[0]

    with patch("tg_signer.core.signer_actions.PluginProcessHost") as mock_host:
        mock_host.return_value.execute = AsyncMock(return_value=True)
        result = await signer.wait_for(chat, action, timeout=0.1)
        assert result is None
        mock_host.assert_called_once()
        assert mock_host.call_args.kwargs["trigger_type"] == "reactive"


@pytest.mark.asyncio
async def test_math_solver_sample_plugin():
    import importlib.util

    plugin_path = Path("plugins/math_solver/main.py").resolve()
    assert plugin_path.exists(), "plugins/math_solver/main.py 必须存在"

    PluginRegistry.clear()
    spec = importlib.util.spec_from_file_location("math_solver", plugin_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    meta = PluginRegistry.get("math_solver")
    assert meta is not None
    assert meta.mode == "reactive"

    # 测试识别并计算加减乘（符合 Issue #10 中的 2*31 场景）
    mock_app = MagicMock()
    mock_app.send_message = AsyncMock()

    mock_msg = MagicMock()
    mock_msg.id = 77
    mock_msg.text = "请在 30 秒内输入 2*31 的答案"

    mock_logger = MagicMock()
    ctx = PluginContext(
        app=mock_app,
        chat_id=12345,
        message=mock_msg,
        logger=mock_logger,
    )

    handled = await meta.handler(ctx)
    assert handled is True
    assert mock_logger.log.called
    assert "成功匹配计算题" in mock_logger.log.call_args[0][0]
    mock_app.send_message.assert_awaited_once_with(
        12345,
        "62",
        reply_to_message_id=77,
    )

    # 测试加法、减法、符号乘法、除法及除以 0
    eval_fn = mod._evaluate_expression
    assert eval_fn("15 + 27") == 42
    assert eval_fn("100 - 45") == 55
    assert eval_fn("12 × 4") == 48
    assert eval_fn("80 ÷ 4") == 20
    assert eval_fn("80 / 4") == 20
    assert eval_fn("80 / 0") is None
    assert eval_fn("纯文本没有算式") is None
    assert eval_fn("当前时间 2026-09-08 12:00:00 签到成功") is None
    assert eval_fn("签到日期: 2025-12-31") is None
    assert eval_fn("2026-09-08 验证码: 7 * 8") == 56

    # 测试无消息或文本为空或不含算式时的防御处理
    empty_ctx = PluginContext(
        app=mock_app, chat_id=12345, message=None, logger=MagicMock()
    )
    assert await meta.handler(empty_ctx) is False

    no_text_msg = MagicMock()
    no_text_msg.text = None
    no_text_ctx = PluginContext(
        app=mock_app, chat_id=12345, message=no_text_msg, logger=MagicMock()
    )
    assert await meta.handler(no_text_ctx) is False

    non_math_msg = MagicMock()
    non_math_msg.text = "签到成功，欢迎下次光临！"
    non_math_ctx = PluginContext(
        app=mock_app, chat_id=12345, message=non_math_msg, logger=MagicMock()
    )
    assert await meta.handler(non_math_ctx) is False


def test_support_action_compatibility_with_existing_actions():
    """验证所有原有的 1-8 动作及其描述未被篡改"""
    expected = {
        1: ("SEND_TEXT", "发送普通文本"),
        2: ("SEND_DICE", "发送Dice类型的emoji"),
        3: ("CLICK_KEYBOARD_BY_TEXT", "根据文本点击键盘"),
        4: ("CHOOSE_OPTION_BY_IMAGE", "根据图片选择选项"),
        5: ("REPLY_BY_CALCULATION_PROBLEM", "回复计算题"),
        6: ("REPLY_BY_IMAGE_RECOGNITION", "AI image recognition then send text"),
        7: ("CLICK_BUTTON_BY_CALCULATION_PROBLEM", "AI calculation then click button"),
        8: ("KEYWORD_NOTIFY", "关键词监听"),
        99: ("CUSTOM_PLUGIN", "自定义插件"),
    }
    for val, (name, desc) in expected.items():
        act = SupportAction(val)
        assert act.name == name
        assert act.desc == desc


def test_directory_plugin_with_sibling_import(tmp_path):
    """验证目录型插件能够顺利导入同目录下的辅助模块 (sys.path 注入)"""
    PluginRegistry.clear()
    plugin_dir = tmp_path / "multi_file_plugin"
    plugin_dir.mkdir()
    (plugin_dir / "helper.py").write_text("MAGIC_NUM = 7788\n", encoding="utf-8")
    code = (
        "from tg_signer.core.plugins import PluginRegistry\n"
        "import helper\n\n"
        "@PluginRegistry.register('multi_file', mode='active', context_version=2)\n"
        "def run(ctx):\n"
        "    return helper.MAGIC_NUM\n"
    )
    (plugin_dir / "main.py").write_text(code, encoding="utf-8")

    loaded = PluginRegistry.load_plugins_from_dir(tmp_path)
    assert loaded == 1
    meta = PluginRegistry.get("multi_file")
    assert meta is not None
    assert meta.handler(None) == 7788


def test_directory_plugin_with_relative_import(tmp_path):
    """验证目录型插件按包加载时支持相对导入。"""
    PluginRegistry.clear()
    plugin_dir = tmp_path / "relative_plugin"
    plugin_dir.mkdir()
    (plugin_dir / "helper.py").write_text("MAGIC_NUM = 9911\n", encoding="utf-8")
    code = (
        "from .helper import MAGIC_NUM\n"
        "from tg_signer.core.plugins import PluginRegistry\n\n"
        "@PluginRegistry.register('relative_multi_file', mode='active', context_version=2)\n"
        "def run(ctx):\n"
        "    return MAGIC_NUM\n"
    )
    (plugin_dir / "main.py").write_text(code, encoding="utf-8")

    loaded = PluginRegistry.load_plugins_from_dir(tmp_path)
    assert loaded == 1
    meta = PluginRegistry.get("relative_multi_file")
    assert meta is not None
    assert meta.handler(None) == 9911


def test_directory_plugins_with_same_name_keep_isolated_relative_imports(tmp_path):
    """验证同名插件目录的相对依赖不会共享模块命名空间。"""
    PluginRegistry.clear()
    first_root = tmp_path / "first"
    second_root = tmp_path / "second"
    first_root.mkdir()
    second_root.mkdir()

    for root, value, name in (
        (first_root, 1, "same_name_one"),
        (second_root, 2, "same_name_two"),
    ):
        plugin_dir = root / "same_name"
        plugin_dir.mkdir()
        (plugin_dir / "helper.py").write_text(f"VALUE = {value}\n", encoding="utf-8")
        (plugin_dir / "main.py").write_text(
            "from .helper import VALUE\n"
            "from tg_signer.core.plugins import PluginRegistry\n\n"
            f"@PluginRegistry.register({name!r}, mode='active', context_version=2)\n"
            "def run(ctx):\n"
            "    return VALUE\n",
            encoding="utf-8",
        )

    assert PluginRegistry.load_plugins_from_dir(first_root) == 1
    assert PluginRegistry.load_plugins_from_dir(second_root) == 1
    assert PluginRegistry.get("same_name_one").handler(None) == 1
    assert PluginRegistry.get("same_name_two").handler(None) == 2


@pytest.mark.asyncio
async def test_regex_reply_sample_plugin():
    import importlib.util

    plugin_path = Path("plugins/regex_reply/main.py").resolve()
    assert plugin_path.exists(), "plugins/regex_reply/main.py 必须存在"

    PluginRegistry.clear()
    spec = importlib.util.spec_from_file_location("regex_reply", plugin_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    meta = PluginRegistry.get("regex_reply")
    assert meta is not None
    assert meta.mode == "reactive"
    assert len(meta.params_schema) == 3

    # 测试使用捕获组提取验证码
    mock_app = MagicMock()
    mock_app.send_message = AsyncMock()
    mock_msg = MagicMock()
    mock_msg.id = 88
    mock_msg.text = "本次签到验证码为：9527，请在 1 分钟内输入"
    mock_logger = MagicMock()

    ctx = PluginContext(
        app=mock_app,
        chat_id=12345,
        message=mock_msg,
        logger=mock_logger,
        params={"pattern": r"验证码为[：:\s]+(\d+)", "template": "{1}"},
    )

    handled = await meta.handler(ctx)
    assert handled is True
    mock_app.send_message.assert_awaited_once_with(
        12345,
        "9527",
        reply_to_message_id=88,
    )


@pytest.mark.asyncio
async def test_regex_reply_edge_cases_and_boundaries():
    PluginRegistry.load_all_configured_plugins()
    meta = PluginRegistry.get("regex_reply")
    assert meta is not None

    mock_app = MagicMock()
    mock_app.send_message = AsyncMock()
    mock_logger = MagicMock()

    # 1. 边界情况：消息为空或无文本
    ctx_empty = PluginContext(app=mock_app, chat_id=1, message=None, logger=mock_logger)
    assert await meta.handler(ctx_empty) is False

    # 2. 边界情况：无效正则表达式（防崩保护）
    msg = MagicMock()
    msg.text = "hello world"
    ctx_bad_regex = PluginContext(
        app=mock_app,
        chat_id=1,
        message=msg,
        logger=mock_logger,
        params={"pattern": "[invalid("},
    )
    assert await meta.handler(ctx_bad_regex) is False
    assert any("无效的正则表达式" in str(c) for c in mock_logger.mock_calls)

    # 3. 边界情况：无捕获组的正向匹配，{0} 和 {1} 回退为全文匹配
    msg_num = MagicMock()
    msg_num.id = 99
    msg_num.text = "PIN: 1234"
    ctx_no_groups = PluginContext(
        app=mock_app,
        chat_id=1,
        message=msg_num,
        logger=mock_logger,
        params={"pattern": r"\b\d{4}\b", "template": "code: {1}", "reply_to": False},
    )
    assert await meta.handler(ctx_no_groups) is True
    # reply_to 为 False，不应带 reply_to_message_id
    mock_app.send_message.assert_awaited_with(1, "code: 1234")


@pytest.mark.asyncio
async def test_regex_reply_terminates_timed_out_match(monkeypatch):
    PluginRegistry.load_all_configured_plugins()
    meta = PluginRegistry.get("regex_reply")
    assert meta is not None
    mock_app = MagicMock()
    mock_app.send_message = AsyncMock()
    msg = MagicMock()
    msg.text = "hello"
    ctx = PluginContext(
        app=mock_app,
        chat_id=1,
        message=msg,
        logger=MagicMock(),
        params={"pattern": "safe"},
    )

    class HangingProcess:
        returncode = None

        async def communicate(self, _payload):
            await asyncio.sleep(10)
            return b"", b""

        def kill(self):
            self.returncode = -9

        async def wait(self):
            return self.returncode

    async def fake_create_subprocess_exec(*_args, **_kwargs):
        return HangingProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    assert await asyncio.wait_for(meta.handler(ctx), timeout=1.0) is False
    mock_app.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_math_solver_with_reply_prefix_param():
    PluginRegistry.load_all_configured_plugins()
    meta = PluginRegistry.get("math_solver")
    assert meta is not None

    mock_app = MagicMock()
    mock_app.send_message = AsyncMock()
    mock_msg = MagicMock()
    mock_msg.id = 10
    mock_msg.text = "请回答: 15 + 27 = ?"
    mock_logger = MagicMock()

    ctx = PluginContext(
        app=mock_app,
        chat_id=2026,
        message=mock_msg,
        logger=mock_logger,
        params={"reply_prefix": "答案是："},
    )
    assert await meta.handler(ctx) is True
    mock_app.send_message.assert_awaited_once_with(
        2026, "答案是：42", reply_to_message_id=10
    )


@pytest.mark.asyncio
async def test_sync_hang_plugin_gets_hard_killed_in_task_runner(monkeypatch):
    """测试同步死循环插件在任务执行时被强杀，全局任务正常抛出 PluginTimeoutError"""
    monkeypatch.setenv("PLUGIN_ISOLATION_ENGINE", "auto")
    _register_action_worker_fixtures()

    signer = DummySigner()
    chat = SignChatV3(
        chat_id=123,
        actions=[
            PluginAction(
                plugin_name="sync_hang_plugin_auto", mode="active", timeout=0.2
            )
        ],
    )
    with pytest.raises(PluginTimeoutError) as exc_info:
        await signer.wait_for(chat, chat.actions[0])
    assert "timed out" in str(exc_info.value).lower()
    assert "and was killed" in str(exc_info.value).lower()


@pytest.mark.asyncio
async def test_reactive_plugin_fast_circuits_on_empty_message():
    """测试响应式插件在无文本且无caption的消息时快速短路，不调用Handler也不启动Worker"""
    _register_action_worker_fixtures()
    signer = DummySigner()
    action = PluginAction(plugin_name="sync_fail_plugin", mode="reactive")
    chat = SignChatV3(chat_id=123, actions=[action])

    msg = MagicMock()
    msg.text = None
    msg.caption = None

    ok = await signer._dispatch_reactive_plugin_message(
        action, chat, msg, eff_timeout=1.0
    )
    assert ok is False


@pytest.mark.asyncio
async def test_plugin_isolation_engine_in_process_override(monkeypatch):
    """测试废除 PLUGIN_ISOLATION_ENGINE=in_process，始终强制启动子进程沙箱"""
    monkeypatch.setenv("PLUGIN_ISOLATION_ENGINE", "in_process")
    _register_action_worker_fixtures()

    signer = DummySigner()
    chat = SignChatV3(
        chat_id=123,
        actions=[
            PluginAction(plugin_name="sync_fail_plugin", mode="active", timeout=1.0)
        ],
    )
    with patch("tg_signer.core.signer_actions.PluginProcessHost") as mock_host:
        mock_host.return_value.execute = AsyncMock(return_value=False)
        result = await signer.wait_for(chat, chat.actions[0])
        assert result is False
        mock_host.assert_called_once()


@pytest.mark.asyncio
async def test_plugin_storage_client_crud_and_ttl(tmp_path):
    """测试插件持久化 KV 存储 PluginStorageClient 的 CRUD、TTL 过期及命名空间隔离"""
    from tg_signer.core.plugins import PluginStorageBackend, PluginStorageClient

    db_file = tmp_path / "test_storage.db"
    backend = PluginStorageBackend(db_path=db_file)

    client1 = PluginStorageClient(namespace="chat1:pluginA", backend=backend)
    client2 = PluginStorageClient(namespace="chat2:pluginA", backend=backend)

    # 初始读取默认值
    assert await client1.get("counter", default=0) == 0

    # 写入基础数据
    await client1.set("counter", 42)
    await client1.set("user_info", {"name": "Alice", "role": "admin"})

    assert await client1.get("counter") == 42
    assert await client1.get("user_info") == {"name": "Alice", "role": "admin"}

    # 命名空间隔离：client2 读不到 client1 的数据
    assert await client2.get("counter") is None

    # 删除操作
    assert await client1.delete("counter") is True
    assert await client1.get("counter") is None
    assert await client1.delete("counter") is False

    # TTL 过期测试 (设置 0.1s TTL)
    await client1.set("temp_token", "secret123", ttl=0.1)
    assert await client1.get("temp_token") == "secret123"
    await asyncio.sleep(0.15)
    assert await client1.get("temp_token") is None

    # 清空命名空间
    await client1.set("k1", "v1")
    await client1.set("k2", "v2")
    await client2.set("k1", "v2_val")
    cleared = await client1.clear()
    assert cleared == 3
    assert await client1.get("k1") is None
    assert await client2.get("k1") == "v2_val"

    # 测试 PluginContext.storage 的自动命名空间绑定
    ctx = PluginContext(
        app=MagicMock(),
        chat_id=888999,
        plugin_name="my_test_plugin",
    )
    assert ctx.storage.namespace == "888999:my_test_plugin"


@pytest.mark.asyncio
async def test_plugin_context_react():
    """测试 PluginContext.react 表态能力"""
    mock_app = MagicMock()
    mock_app.send_reaction = AsyncMock(return_value=True)

    mock_msg = MagicMock()
    mock_msg.id = 12345

    # 1. 上下文中含有消息，自动使用 message.id
    ctx = PluginContext(app=mock_app, chat_id=999, message=mock_msg)
    res = await ctx.react("👍")
    assert res is True
    mock_app.send_reaction.assert_awaited_once_with(999, message_id=12345, emoji="👍")

    # 2. 显式指定 message_id
    mock_app.send_reaction.reset_mock()
    await ctx.react("❤️", message_id=54321)
    mock_app.send_reaction.assert_awaited_once_with(999, message_id=54321, emoji="❤️")

    # 3. 无消息且无显式 message_id 时抛出 ValueError
    ctx_no_msg = PluginContext(app=mock_app, chat_id=999, message=None)
    with pytest.raises(ValueError) as exc:
        await ctx_no_msg.react("🎉")
    assert "无有效消息" in str(exc.value)


@pytest.mark.asyncio
async def test_disabled_plugin_skipped_in_signer_actions():
    """测试在 PluginRegistry 中停用的插件在执行动作时被跳过"""
    PluginRegistry._plugins.pop("test_toggleable_action_plugin", None)

    @PluginRegistry.register("test_toggleable_action_plugin", mode="active")
    async def active_handler(ctx: PluginContext):
        return True

    signer = DummySigner()
    chat = SignChatV3(
        chat_id=123,
        actions=[
            PluginAction(plugin_name="test_toggleable_action_plugin", mode="active")
        ],
    )

    # 默认启用状态
    assert PluginRegistry.is_enabled("test_toggleable_action_plugin") is True
    with patch("tg_signer.core.signer_actions.PluginProcessHost") as mock_host:
        mock_host.return_value.execute = AsyncMock(return_value=True)
        ok = await signer.wait_for(chat, chat.actions[0])
        assert ok is True
        mock_host.assert_called_once()

    # 标记停用
    PluginRegistry.set_disabled("test_toggleable_action_plugin", True)
    assert PluginRegistry.is_enabled("test_toggleable_action_plugin") is False

    ok_disabled = await signer.wait_for(chat, chat.actions[0])
    assert ok_disabled is False
    assert any("已被停用，跳过执行" in e[1] for e in signer.log_entries)

    # 响应式插件停用测试
    signer.log_entries.clear()
    msg = MagicMock()
    msg.text = "test hello"
    reactive_action = PluginAction(
        plugin_name="test_toggleable_action_plugin", mode="reactive"
    )
    ok_reactive = await signer._dispatch_reactive_plugin_message(
        reactive_action, chat, msg, eff_timeout=1.0
    )
    assert ok_reactive is False
    assert any("已被停用，跳过响应" in e[1] for e in signer.log_entries)

    # 恢复启用
    PluginRegistry.set_disabled("test_toggleable_action_plugin", False)
    assert PluginRegistry.is_enabled("test_toggleable_action_plugin") is True


@pytest.mark.asyncio
async def test_keyword_reactor_plugin():
    PluginRegistry.load_all_configured_plugins()
    meta = PluginRegistry.get("keyword_reactor")
    assert meta is not None
    assert len(meta.params_schema) >= 3

    mock_app = MagicMock()
    mock_app.send_message = AsyncMock()
    mock_app.send_reaction = AsyncMock()
    mock_msg = MagicMock()
    mock_msg.id = 101
    mock_msg.text = "恭喜你签到成功！"
    mock_logger = MagicMock(spec=["log"])

    # 1. 命中 contains 模式
    ctx = PluginContext(
        app=mock_app,
        chat_id=2026,
        message=mock_msg,
        logger=mock_logger,
        params={
            "keyword": "签到成功",
            "emoji": "🎉",
            "match_mode": "contains",
            "reply_text": "收到通知！",
        },
    )
    assert await meta.handler(ctx) is True
    mock_app.send_reaction.assert_awaited_once_with(2026, message_id=101, emoji="🎉")
    mock_app.send_message.assert_awaited_once_with(
        2026, "收到通知！", reply_to_message_id=101
    )

    # 2. 未命中
    mock_msg.text = "无关消息"
    ctx2 = PluginContext(
        app=mock_app,
        chat_id=2026,
        message=mock_msg,
        logger=mock_logger,
        params={"keyword": "签到成功"},
    )
    assert await meta.handler(ctx2) is False


@pytest.mark.asyncio
async def test_daily_checkin_helper_plugin(tmp_path, monkeypatch):
    PluginRegistry.load_all_configured_plugins()
    meta = PluginRegistry.get("daily_checkin_helper")
    assert meta is not None

    db_path = tmp_path / "test_plugin_storage.db"
    monkeypatch.setenv("PLUGIN_STORAGE_PATH", str(db_path))

    mock_app = MagicMock()
    mock_app.send_message = AsyncMock()
    mock_logger = MagicMock()

    mock_msg = MagicMock()
    mock_msg.id = 88
    mock_msg.text = "签到结果"
    mock_msg.click = AsyncMock()
    ctx = PluginContext(
        app=mock_app,
        chat_id=888,
        message=mock_msg,
        logger=mock_logger,
        plugin_name="daily_checkin_helper",
        params={"button_keywords": "签到", "track_stats": True},
    )
    ok = await meta.handler(ctx)
    assert ok is True
    mock_msg.click.assert_awaited_once_with("签到")

    # 验证打卡统计被写入持久化 KV
    count = await ctx.storage.get("checkin_total_count")
    assert count == 1
    last_cmd = await ctx.storage.get("last_checkin_command")
    assert last_cmd is None


@pytest.mark.asyncio
async def test_daily_checkin_helper_no_button_click(tmp_path, monkeypatch):
    """未命中任何按钮时不计入签到统计，且返回 False 交由等待循环继续。"""
    PluginRegistry.load_all_configured_plugins()
    meta = PluginRegistry.get("daily_checkin_helper")
    assert meta is not None

    monkeypatch.setenv("PLUGIN_STORAGE_PATH", str(tmp_path / "storage.db"))

    mock_msg = MagicMock()
    mock_msg.id = 90
    mock_msg.text = "今日已签到，明天再来"
    mock_msg.click = AsyncMock(side_effect=Exception("按钮不存在"))
    ctx = PluginContext(
        app=MagicMock(),
        chat_id=889,
        message=mock_msg,
        logger=MagicMock(),
        plugin_name="daily_checkin_helper",
        params={"button_keywords": "签到", "track_stats": True},
    )
    assert await meta.handler(ctx) is False
    assert await ctx.storage.get("checkin_total_count") is None


@pytest.mark.asyncio
async def test_plugin_storage_increment_returns_none_on_error(tmp_path):
    from tg_signer.core.plugins import PluginStorageBackend

    backend = PluginStorageBackend(db_path=tmp_path / "storage.db")
    with patch.object(backend, "_get_conn", side_effect=RuntimeError("db down")):
        assert backend.increment("ns", "counter") is None
    # 存储恢复后可正常递增，且不把失败当作 0 起始值
    assert backend.increment("ns", "counter") == 1


def test_plugin_storage_increment_preserves_live_ttl(tmp_path):
    from tg_signer.core.plugins import PluginStorageBackend

    backend = PluginStorageBackend(db_path=tmp_path / "storage.db")
    backend.set("ns", "ttl_counter", 5, ttl=60)
    assert backend.increment("ns", "ttl_counter") == 6
    with backend._get_conn() as conn:
        row = conn.execute(
            "SELECT value, expires_at FROM plugin_kv WHERE namespace = ? AND key = ?",
            ("ns", "ttl_counter"),
        ).fetchone()
    assert row[0] == "6"
    assert row[1] is not None and row[1] > 0  # 有效 TTL 被保留而非清零


@pytest.mark.asyncio
async def test_plugin_storage_increment_is_atomic(tmp_path, monkeypatch):
    monkeypatch.setenv("PLUGIN_STORAGE_PATH", str(tmp_path / "storage.db"))
    ctx = PluginContext(app=MagicMock(), chat_id=777, plugin_name="counter")
    await asyncio.gather(*(ctx.storage.increment("total") for _ in range(20)))
    assert await ctx.storage.get("total") == 20


@pytest.mark.asyncio
async def test_keyword_reactor_with_caption_and_regex():
    PluginRegistry.load_all_configured_plugins()
    meta = PluginRegistry.get("keyword_reactor")
    assert meta is not None

    mock_app = MagicMock()
    mock_app.send_reaction = AsyncMock()
    mock_msg = MagicMock()
    mock_msg.id = 102
    mock_msg.text = None
    mock_msg.caption = "图片说明：任务打卡完成！"
    mock_logger = MagicMock(spec=["log"])

    # 1. Test caption matching with regex
    ctx = PluginContext(
        app=mock_app,
        chat_id=2026,
        message=mock_msg,
        logger=mock_logger,
        params={
            "keyword": r"打卡[完成成功]+",
            "emoji": "🔥",
            "match_mode": "regex",
        },
    )
    assert await meta.handler(ctx) is True
    mock_app.send_reaction.assert_awaited_once_with(2026, message_id=102, emoji="🔥")

    # 2. Test invalid regex handled gracefully
    ctx_invalid = PluginContext(
        app=mock_app,
        chat_id=2026,
        message=mock_msg,
        logger=mock_logger,
        params={
            "keyword": r"[unclosed_regex",
            "emoji": "🔥",
            "match_mode": "regex",
        },
    )
    assert await meta.handler(ctx_invalid) is False

    # 3. Test oversized keyword rejected
    ctx_oversized = PluginContext(
        app=mock_app,
        chat_id=2026,
        message=mock_msg,
        logger=mock_logger,
        params={
            "keyword": "a" * 600,
            "emoji": "🔥",
        },
    )
    assert await meta.handler(ctx_oversized) is False


@pytest.mark.asyncio
async def test_regex_reply_with_caption():
    PluginRegistry.load_all_configured_plugins()
    meta = PluginRegistry.get("regex_reply")
    assert meta is not None

    mock_app = MagicMock()
    mock_app.send_message = AsyncMock()
    mock_msg = MagicMock()
    mock_msg.id = 555
    mock_msg.text = None
    mock_msg.caption = "验证码：ABC888，请在5分钟内输入"
    mock_logger = MagicMock(spec=["log"])

    ctx = PluginContext(
        app=mock_app,
        chat_id=2026,
        message=mock_msg,
        logger=mock_logger,
        params={
            "pattern": r"验证码[：:\s]+([a-zA-Z0-9]+)",
            "template": "code is {1}",
            "reply_to": True,
        },
    )
    assert await meta.handler(ctx) is True
    mock_app.send_message.assert_awaited_once_with(
        2026, "code is ABC888", reply_to_message_id=555
    )


@pytest.mark.asyncio
async def test_active_plugin_auto_mode_from_registry():
    """测试当动作中 mode 缺省为 reactive 时，若插件本身注册为 active，则自动以 active 模式调度执行"""
    PluginRegistry._plugins.pop("auto_active_sample", None)

    called = False

    @PluginRegistry.register("auto_active_sample", mode="active")
    async def sample_handler(ctx: PluginContext):
        nonlocal called
        called = True
        return True

    signer = DummySigner()
    # 动作未显式指定 mode（即默认为 reactive）
    action = PluginAction(plugin_name="auto_active_sample")
    chat = SignChatV3(chat_id=888, actions=[action])

    with patch("tg_signer.core.signer_actions.PluginProcessHost") as mock_host:
        mock_host.return_value.execute = AsyncMock(return_value=True)
        ok = await signer.wait_for(chat, action)
        assert ok is True
        mock_host.assert_called_once()
        assert mock_host.call_args.kwargs["trigger_type"] == "active"


def _get_stock_kw_key(target_kw: str) -> str:
    kw_slug = "".join(c if c.isalnum() else "_" for c in target_kw.lower())
    kw_hash = hashlib.sha256(target_kw.lower().encode("utf-8")).hexdigest()[:8]
    return f"{kw_slug}_{kw_hash}"


@pytest.mark.asyncio
async def test_stock_sniper_sold_out(tmp_path, monkeypatch):
    """当商品包含 Sold out 时，记录状态为 sold_out 并返回 True，不触发告警与点击"""
    PluginRegistry.load_all_configured_plugins()
    meta = PluginRegistry.get("stock_sniper")
    assert meta is not None

    db_path = tmp_path / "test_stock_sniper.db"
    monkeypatch.setenv("PLUGIN_STORAGE_PATH", str(db_path))

    mock_btn = MagicMock()
    mock_btn.text = "31B Token · Rp 55.000 / $3.09 · Sold out"

    mock_msg = MagicMock()
    mock_msg.id = 101
    mock_msg.buttons = [[mock_btn]]
    mock_msg.click = AsyncMock()

    ctx = PluginContext(
        app=MagicMock(),
        chat_id=999,
        message=mock_msg,
        logger=MagicMock(),
        plugin_name="stock_sniper",
        params={
            "target_keyword": "31B Token",
            "sold_out_tag": "Sold out",
            "auto_checkout": False,
        },
    )

    ok = await meta.handler(ctx)
    assert ok is True
    # 状态持久化为 sold_out
    assert await ctx.storage.get("state:31b_token_8972a27e") == "sold_out"
    assert await ctx.storage.get("alerted:31b_token_8972a27e") is None
    # 未开启自动下单且售罄，不触发点击
    mock_msg.click.assert_not_called()


@pytest.mark.asyncio
async def test_stock_sniper_restocked_and_retry_on_failure(tmp_path, monkeypatch):
    """当检测到商品补货时，记录 in_stock 状态；点击失败时保留重试资格，成功后才标记完成"""
    PluginRegistry.load_all_configured_plugins()
    meta = PluginRegistry.get("stock_sniper")
    assert meta is not None

    db_path = tmp_path / "test_stock_sniper_restock.db"
    monkeypatch.setenv("PLUGIN_STORAGE_PATH", str(db_path))

    mock_btn = MagicMock()
    mock_btn.text = "31B Token · Rp 55.000 / $3.09 · Buy"

    mock_msg = MagicMock()
    mock_msg.id = 102
    mock_msg.buttons = [[mock_btn]]
    mock_msg.click = AsyncMock(side_effect=RuntimeError("网络闪断点击失败"))

    ctx = PluginContext(
        app=MagicMock(),
        chat_id=999,
        message=mock_msg,
        logger=MagicMock(),
        plugin_name="stock_sniper",
        params={
            "target_keyword": "31B Token",
            "sold_out_tag": "Sold out",
            "auto_checkout": True,
        },
    )

    # 预设此前为 sold_out
    await ctx.storage.set("state:31b_token_8972a27e", "sold_out")

    # 第 1 轮：点击失败
    ok = await meta.handler(ctx)
    assert ok is True
    assert await ctx.storage.get("state:31b_token_8972a27e") == "in_stock"
    assert await ctx.storage.get("alerted:31b_token_8972a27e") is True
    # 因为点击失败，checkout_done 未被写入 True
    assert await ctx.storage.get("checkout_done:31b_token_8972a27e") is None

    # 第 2 轮（网络恢复，点击成功）
    mock_msg.click = AsyncMock()
    ok2 = await meta.handler(ctx)
    assert ok2 is True
    mock_msg.click.assert_awaited_once_with("31B Token · Rp 55.000 / $3.09 · Buy")
    assert await ctx.storage.get("checkout_done:31b_token_8972a27e") is True

    # 第 3 轮（持续有货）：此前已完成购买，静默跳过点击
    mock_msg.click.reset_mock()
    ok3 = await meta.handler(ctx)
    assert ok3 is True
    mock_msg.click.assert_not_called()

    # 第 4 轮：商品又卖光了变回 sold out，清理 alerted 与 checkout_done
    mock_btn.text = "31B Token · Rp 55.000 / $3.09 · Sold out"
    ok4 = await meta.handler(ctx)
    assert ok4 is True
    assert await ctx.storage.get("state:31b_token_8972a27e") == "sold_out"
    assert await ctx.storage.get("alerted:31b_token_8972a27e") is None
    assert await ctx.storage.get("checkout_done:31b_token_8972a27e") is None


@pytest.mark.asyncio
async def test_stock_sniper_key_isolation(tmp_path, monkeypatch):
    """验证同一对话内监控不同商品关键词时，存储 key 具有 sha256 防碰撞隔离"""
    PluginRegistry.load_all_configured_plugins()
    meta = PluginRegistry.get("stock_sniper")
    assert meta is not None

    monkeypatch.setenv("PLUGIN_STORAGE_PATH", str(tmp_path / "iso.db"))

    # 商品 1: a-b
    mock_msg1 = MagicMock(buttons=[[MagicMock(text="a-b · Sold out")]])
    ctx1 = PluginContext(
        app=MagicMock(),
        chat_id=111,
        message=mock_msg1,
        logger=MagicMock(),
        plugin_name="stock_sniper",
        params={"target_keyword": "a-b", "sold_out_tag": "Sold out"},
    )
    assert await meta.handler(ctx1) is True

    # 商品 2: a_b (有货)
    mock_msg2 = MagicMock(buttons=[[MagicMock(text="a_b · Buy")]])
    ctx2 = PluginContext(
        app=MagicMock(),
        chat_id=111,
        message=mock_msg2,
        logger=MagicMock(),
        plugin_name="stock_sniper",
        params={"target_keyword": "a_b", "sold_out_tag": "Sold out"},
    )
    assert await meta.handler(ctx2) is True

    # 验证两者状态独立存储，未互相覆盖
    k1 = _get_stock_kw_key("a-b")
    k2 = _get_stock_kw_key("a_b")
    assert k1 != k2
    assert await ctx1.storage.get(f"state:{k1}") == "sold_out"
    assert await ctx2.storage.get(f"state:{k2}") == "in_stock"


@pytest.mark.asyncio
async def test_stock_sniper_sandbox_execution(tmp_path, monkeypatch):
    """验证通过 PluginProcessHost 子进程沙箱加载与执行 stock_sniper 插件"""
    from tg_signer.core.plugin_host import PluginProcessHost

    PluginRegistry.load_all_configured_plugins()
    meta = PluginRegistry.get("stock_sniper")
    assert meta is not None

    monkeypatch.setenv("PLUGIN_STORAGE_PATH", str(tmp_path / "sandbox.db"))

    mock_btn = MagicMock()
    mock_btn.text = "31B Token · Rp 55.000 / $3.09 · Sold out"
    mock_btn.callback_data = "buy_31b"

    mock_msg = MagicMock()
    mock_msg.id = 200
    mock_msg.text = "商品目录"
    mock_msg.chat = MagicMock(id=888, title="Satu Digital", type="supergroup")
    mock_msg.from_user = MagicMock(
        id=999, username="satudigital_bot", first_name="Bot", last_name=None
    )
    mock_msg.reply_markup = MagicMock(inline_keyboard=[[mock_btn]])
    mock_msg.reply_to_message = None
    mock_msg.reply_to_message_id = None
    mock_msg.caption = None
    mock_msg.date = None
    mock_msg.buttons = None

    ctx = PluginContext(
        app=MagicMock(),
        chat_id=888,
        message=mock_msg,
        logger=MagicMock(),
        plugin_name="stock_sniper",
        params={"target_keyword": "31B Token", "sold_out_tag": "Sold out"},
    )

    host = PluginProcessHost(plugin_name="stock_sniper", ctx=ctx, timeout=10.0)
    res = await host.execute()
    assert res is True


@pytest.mark.asyncio
async def test_stock_sniper_web_debug_text_fallback(tmp_path, monkeypatch):
    """验证当消息无内联按钮（例如 Web 控制台调试弹窗输入纯文本）时，自动回退将文本逐行转为模拟按钮"""
    PluginRegistry.load_all_configured_plugins()
    meta = PluginRegistry.get("stock_sniper")
    assert meta is not None

    monkeypatch.setenv("PLUGIN_STORAGE_PATH", str(tmp_path / "debug_fb.db"))

    # 模拟 Web 调试弹窗发起的纯文本消息（无 buttons 属性）
    mock_msg = MagicMock()
    mock_msg.id = 300
    mock_msg.text = "31B Token · Rp 55.000 / $3.09 · Sold out"
    mock_msg.buttons = None
    mock_msg.reply_markup = None
    mock_msg.click = AsyncMock()

    ctx = PluginContext(
        app=MagicMock(),
        chat_id=888,
        message=mock_msg,
        logger=MagicMock(),
        plugin_name="stock_sniper",
        params={"target_keyword": "31B Token", "sold_out_tag": "Sold out"},
    )

    # 应该被成功识别并判定为 sold_out
    res = await meta.handler(ctx)
    assert res is True


@pytest.mark.asyncio
async def test_dispatch_reactive_plugin_message_raises_typed_exceptions():
    """Verify reactive plugin exceptions (FloodWait, PermissionDenied) are not swallowed into False."""
    from tg_signer.core.plugins import (
        PluginFloodWaitError,
        PluginMeta,
        PluginPermissionDeniedError,
    )

    PluginRegistry._plugins["reactive_mock_test"] = PluginMeta(
        name="reactive_mock_test",
        handler=lambda ctx: True,
        mode="reactive",
        description="",
        version="1.0.0",
        updated_at="2026-10-31",
        author="tester",
        source_path="",
        params_schema=[],
        context_version=2,
    )
    signer = DummySigner()
    action = PluginAction(plugin_name="reactive_mock_test", mode="reactive")
    chat = SignChatV3(chat_id=123, actions=[action])
    msg = MagicMock()
    msg.text = "test message"

    # 1. Plugin raises FloodWait: must NOT be swallowed into return False
    with patch("tg_signer.core.signer_actions.PluginProcessHost") as mock_host_cls:
        mock_host_cls.return_value.execute = AsyncMock(
            side_effect=PluginFloodWaitError(30)
        )
        with pytest.raises(PluginFloodWaitError) as exc_info:
            await signer._dispatch_reactive_plugin_message(
                action, chat, msg, eff_timeout=5.0
            )
        assert exc_info.value.seconds == 30

    # 2. Plugin raises PermissionDenied: must NOT be swallowed into return False
    with patch("tg_signer.core.signer_actions.PluginProcessHost") as mock_host_cls:
        mock_host_cls.return_value.execute = AsyncMock(
            side_effect=PluginPermissionDeniedError("no write")
        )
        with pytest.raises(PluginPermissionDeniedError):
            await signer._dispatch_reactive_plugin_message(
                action, chat, msg, eff_timeout=5.0
            )

    # 3. Plugin actively returns False (unhandled message): must return False cleanly
    with patch("tg_signer.core.signer_actions.PluginProcessHost") as mock_host_cls:
        mock_host_cls.return_value.execute = AsyncMock(return_value=False)
        res = await signer._dispatch_reactive_plugin_message(
            action, chat, msg, eff_timeout=5.0
        )
        assert res is False

    # 4. Plugin actively returns True (handled message): must return True
    with patch("tg_signer.core.signer_actions.PluginProcessHost") as mock_host_cls:
        mock_host_cls.return_value.execute = AsyncMock(return_value=True)
        res = await signer._dispatch_reactive_plugin_message(
            action, chat, msg, eff_timeout=5.0
        )
        assert res is True


@pytest.mark.asyncio
async def test_account_unavailable_raises_typed_error_and_does_not_trip_breaker():
    """Verify ACCOUNT_UNAVAILABLE raises PluginAccountUnavailableError, sets stop_reason, and does not trip breaker."""
    from tg_signer.core.plugin_runtime import (
        PluginErrorTier,
        PluginResult,
        TestMockAdapter,
        set_plugin_runtime,
    )
    from tg_signer.core.plugins import (
        PluginAccountUnavailableError,
        PluginMeta,
    )

    PluginRegistry._plugins["account_unavail_plugin"] = PluginMeta(
        name="account_unavail_plugin",
        handler=lambda ctx: True,
        mode="active",
        description="",
        version="1.0.0",
        updated_at="2026-10-31",
        author="tester",
        source_path="",
        params_schema=[],
        context_version=2,
    )

    signer = DummySigner()
    action = PluginAction(plugin_name="account_unavail_plugin", mode="active")
    chat = SignChatV3(chat_id=123, actions=[action])

    mock_runtime = TestMockAdapter()
    mock_runtime.mock_results["account_unavail_plugin"] = PluginResult(
        success=False,
        error="RPCError: 400 YOU_BLOCKED_USER",
        error_tier=PluginErrorTier.ACCOUNT_UNAVAILABLE,
        should_break=False,
    )
    set_plugin_runtime(mock_runtime)
    try:
        # 1. Active execution: wait_for should raise PluginAccountUnavailableError
        with pytest.raises(PluginAccountUnavailableError) as exc_info:
            await signer.wait_for(chat, action, timeout=1.0)
        assert "YOU_BLOCKED_USER" in str(exc_info.value)
        assert exc_info.value.account_unavailable is True
        assert exc_info.value.non_retryable is True
        assert signer.context.account_unavailable is True
        assert "account_unavailable" in signer.context.stop_reason

        # 2. Reactive execution: _dispatch_reactive_plugin_message should raise PluginAccountUnavailableError
        signer.context.account_unavailable = False
        signer.context.stop_reason = None
        msg = MagicMock()
        with pytest.raises(PluginAccountUnavailableError) as exc_info:
            await signer._dispatch_reactive_plugin_message(
                action, chat, msg, eff_timeout=1.0
            )
        assert "YOU_BLOCKED_USER" in str(exc_info.value)
        assert exc_info.value.account_unavailable is True
        assert signer.context.account_unavailable is True
        assert "account_unavailable" in signer.context.stop_reason
    finally:
        set_plugin_runtime(None)
