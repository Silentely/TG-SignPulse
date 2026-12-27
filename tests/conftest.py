"""
增强版 conftest.py

提供全测试套件共享的 fixtures，包括：
- 环境隔离（临时目录、环境变量）
- 数据库测试（内存 SQLite、会话管理）
- FastAPI 测试客户端
- Telegram 客户端 Mock
- AI 服务 Mock
- 测试数据工厂集成
"""

from __future__ import annotations

import asyncio
import importlib
import os
import sys
import time
from collections import deque
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Dict

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tests.fixtures.accounts import (
    make_account_data,
    make_account_dict_list,
)
from tests.fixtures.messages import (
    make_inline_keyboard_message,
    make_photo_message,
    make_sign_success_message,
    make_text_message,
)
from tests.fixtures.tasks import (
    SIGN_CONFIG_V3_BASIC,
    SIGN_CONFIG_V3_MULTI_ACTION,
    SIGN_CONFIG_V3_WITH_AI,
    make_task_data,
    make_task_data_list,
)
from tests.mocks.ai_service import MockAITools, MockOpenAIClient
from tests.mocks.database import MockDBSession
from tests.mocks.telegram import (
    MockChat,
    MockDialog,
    MockMessage,
    MockTelegramClient,
)
from tests.utils.helpers import (
    create_temp_config_file,
)


@pytest.fixture(autouse=True)
def _ensure_event_loop():
    """确保测试前后都有可用的事件循环。

    IsolatedAsyncioTestCase 会在 teardown 时关闭循环，导致后续同步测试中
    Pyrogram BaseClient.__init__ 获取不到循环而失败。故放在 import 之后、
    其余 fixture 之前注册，确保它是首个 autouse fixture。
    """
    yield
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)


@pytest.fixture(autouse=True)
def _reset_global_test_state():
    """保证每个测试前后全局单例和配置缓存彻底重置，避免多进程/多测试之间全局代理等状态污染。"""
    from backend.core import config as config_module
    from backend.core.rate_limit import get_rate_limiter
    from backend.services import config as service_config_module
    from backend.utils.proxy import clear_proxy_probe_cache
    from backend.utils.tg_session import _account_store_cache

    def _reset() -> None:
        # FastAPI app 是进程级单例；用例遗留的认证覆盖会让后续未登录
        # 请求绕过真实依赖（如 /auth/me 返回假用户并触发响应校验 500）。
        # 仅清理已导入的 app，避免为不使用 API 的测试提前启动模块。
        main_module = sys.modules.get("backend.main")
        if main_module is not None:
            main_module.app.dependency_overrides.clear()
        config_module.get_settings.cache_clear()
        service_config_module._config_service = None
        clear_proxy_probe_cache()
        _account_store_cache.clear()
        # 限流器是进程级单例，用例间共享登录失败计数会导致后续用例被 429 误伤
        get_rate_limiter().reset_all()

    _reset()
    yield
    _reset()


def _snapshot_plugin_registry(registry_cls: Any) -> dict[str, Any]:
    return {
        "plugins": dict(registry_cls._plugins),
        "loaded_files": set(registry_cls._loaded_files),
        "disabled_plugins": set(registry_cls._disabled_plugins),
        "gate_off_enabled_plugins": set(registry_cls._gate_off_enabled_plugins),
        "load_errors": dict(registry_cls._load_errors),
        "metrics": dict(registry_cls._metrics),
        "execution_history": {
            name: deque(records, maxlen=30)
            for name, records in registry_cls._execution_history.items()
        },
        "plugin_modules": {
            name: mod
            for name, mod in sys.modules.items()
            if name.startswith("tg_signer_plugin_")
        },
    }


def _restore_plugin_registry(registry_cls: Any, snapshot: dict[str, Any]) -> None:
    registry_cls._plugins.clear()
    registry_cls._plugins.update(snapshot["plugins"])
    registry_cls._loaded_files.clear()
    registry_cls._loaded_files.update(snapshot["loaded_files"])
    registry_cls._disabled_plugins.clear()
    registry_cls._disabled_plugins.update(snapshot["disabled_plugins"])
    registry_cls._gate_off_enabled_plugins.clear()
    registry_cls._gate_off_enabled_plugins.update(snapshot["gate_off_enabled_plugins"])
    registry_cls._load_errors.clear()
    registry_cls._load_errors.update(snapshot["load_errors"])
    registry_cls._metrics.clear()
    registry_cls._metrics.update(snapshot["metrics"])
    registry_cls._execution_history.clear()
    registry_cls._execution_history.update(snapshot["execution_history"])
    for module_name in list(sys.modules):
        if (
            module_name.startswith("tg_signer_plugin_")
            and module_name not in snapshot["plugin_modules"]
        ):
            sys.modules.pop(module_name, None)
    for module_name, mod in snapshot["plugin_modules"].items():
        sys.modules[module_name] = mod


@pytest.fixture(autouse=True)
def _preserve_plugin_registry_snapshot() -> Iterator[None]:
    """每个测试自动快照并恢复全局 PluginRegistry，防止跨文件顺序敏感竞态。"""
    plugins_mod = sys.modules.get("tg_signer.core.plugins")
    snapshot = (
        _snapshot_plugin_registry(plugins_mod.PluginRegistry)
        if plugins_mod is not None
        else None
    )
    yield
    plugins_mod = sys.modules.get("tg_signer.core.plugins")
    if plugins_mod is not None:
        if snapshot is not None:
            _restore_plugin_registry(plugins_mod.PluginRegistry, snapshot)
        else:
            plugins_mod.PluginRegistry.clear()


@pytest.fixture
def isolated_plugin_registry() -> Iterator[Any]:
    """提供一个清空但测试后自动恢复原快照的 PluginRegistry。"""
    from tg_signer.core.plugins import PluginRegistry

    snapshot = _snapshot_plugin_registry(PluginRegistry)
    PluginRegistry.clear()
    try:
        yield PluginRegistry
    finally:
        _restore_plugin_registry(PluginRegistry, snapshot)


@pytest.fixture
def plugin_host_timeout() -> float:
    """插件子进程测试统一超时预算（默认 30s，可通过 PLUGIN_TEST_TIMEOUT 调整）。"""
    raw = os.environ.get("PLUGIN_TEST_TIMEOUT", "30").strip()
    try:
        value = float(raw)
        return value if value > 0 else 30.0
    except ValueError:
        return 30.0


class _ModuleProxy:
    def __init__(self, target: Any, **overrides: Any):
        self._target = target
        self._overrides = overrides

    def __getattr__(self, name: str) -> Any:
        if name in self._overrides:
            return self._overrides[name]
        return getattr(self._target, name)


class FakeFlowClock:
    """面向 PulseFlowEngine 的虚拟时钟，消除等待/超时测试对墙钟的依赖。"""

    def __init__(self, start: float = 1000.0, *, yield_ticks: int = 4):
        self.now = float(start)
        self._yield_ticks = max(1, int(yield_ticks))
        self._real_sleep = asyncio.sleep

    def perf_counter(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += max(0.0, float(seconds))

    async def sleep(self, delay: float) -> None:
        self.advance(delay)
        await self._real_sleep(0)

    async def wait_for(self, awaitable: Any, timeout: float | None = None) -> Any:
        # 仅对 WaitEventNode 的 Queue.get 等待执行虚拟时钟超时推进；
        # 外层 _execute_node / recover 协程直接执行，避免嵌套 wait_for 误杀内部协程。
        if getattr(awaitable, "__qualname__", "") != "Queue.get":
            return await awaitable

        task = asyncio.ensure_future(awaitable)
        try:
            for _ in range(self._yield_ticks):
                if task.done():
                    return task.result()
                await self._real_sleep(0)
            if task.done():
                return task.result()
            if timeout is None:
                return await task
            self.advance(timeout)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            raise asyncio.TimeoutError()
        except BaseException:
            if not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            raise


@pytest.fixture
def fake_flow_clock(monkeypatch: pytest.MonkeyPatch) -> FakeFlowClock:
    """将虚拟时钟注入 PulseFlowEngine，使其超时与重试等待完全确定性且无墙钟延迟。"""
    from tg_signer.core import flow_engine

    clock = FakeFlowClock()
    monkeypatch.setattr(
        flow_engine,
        "time",
        _ModuleProxy(time, perf_counter=clock.perf_counter),
    )
    monkeypatch.setattr(
        flow_engine,
        "asyncio",
        _ModuleProxy(asyncio, wait_for=clock.wait_for, sleep=clock.sleep),
    )
    return clock


# ============================================================================
# 环境隔离 Fixtures
# ============================================================================


@pytest.fixture
def temp_data_dir(tmp_path: Path) -> Path:
    """创建临时数据目录"""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    return data_dir


@pytest.fixture
def isolated_env(
    monkeypatch: pytest.MonkeyPatch, temp_data_dir: Path
) -> Iterator[Path]:
    """
    隔离的环境变量

    设置所有必要的环境变量指向临时目录，确保测试不读写真实配置。
    """
    from backend.core import config as config_module
    from backend.services import config as service_config_module
    from backend.services.execution_queue_runtime import reset_execution_queue_runtime

    config_module.get_settings.cache_clear()
    service_config_module._config_service = None
    reset_execution_queue_runtime()
    monkeypatch.setenv("APP_DATA_DIR", str(temp_data_dir))
    monkeypatch.setenv("APP_DB_PATH", str(temp_data_dir / "test.sqlite"))
    monkeypatch.setenv("APP_SECRET_KEY", "test-secret-key-0123456789abcdef")
    monkeypatch.setenv("TG_API_ID", "12345")
    monkeypatch.setenv("TG_API_HASH", "test-api-hash")
    # TestClient lifespan 会启动队列 Worker 与启动对账线程；内存测试库上后台并发
    # 访问同一 StaticPool 连接会干扰鉴权/写入用例。相关路径由专门单测显式开启验证。
    monkeypatch.setenv("APP_EXECUTION_QUEUE_ENABLED", "false")
    monkeypatch.setenv("APP_TASK_MIRROR_STARTUP_RECONCILE", "false")
    monkeypatch.setenv("APP_TASK_DELETION_STARTUP_REPLAY", "false")
    try:
        yield temp_data_dir
    finally:
        reset_execution_queue_runtime()
        config_module.get_settings.cache_clear()
        service_config_module._config_service = None


@pytest.fixture(autouse=True)
def no_external_telegram(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    全局自动 fixture：阻止测试意外连接真实 Telegram API

    设置环境变量强制使用内存模式和超短超时。
    """
    monkeypatch.setenv("SIGN_TASK_FORCE_IN_MEMORY", "1")
    monkeypatch.setenv("SIGN_TASK_EXECUTION_TIMEOUT", "5")
    monkeypatch.setenv("AI_REQUEST_TIMEOUT", "5")
    # 测试中拉长内存检查间隔、默认关闭启动镜像对账，避免干扰 lifespan 与内存库用例
    monkeypatch.setenv("MEMORY_CHECK_INTERVAL_S", "3600")
    monkeypatch.setenv("MEMORY_THRESHOLD_MB", "8192")
    monkeypatch.setenv("APP_TASK_MIRROR_STARTUP_RECONCILE", "false")
    monkeypatch.setenv("APP_TASK_DELETION_STARTUP_REPLAY", "false")
    os.environ.setdefault("OPENAI_API_KEY", "test-openai-key")
    os.environ.setdefault("APP_SECRET_KEY", "test-secret-key-0123456789abcdef")


# ============================================================================
# 数据库 Fixtures
# ============================================================================


@pytest.fixture
def memory_session_local(isolated_env: Path):
    """
    内存 SQLite 数据库会话工厂

    创建内存数据库，初始化所有表结构，测试结束后自动清理。
    用于后端服务层和 API 层的集成测试。
    """
    from backend.core import config as config_module
    from backend.core import database as database_module

    config_module.get_settings.cache_clear()
    database_module._engine = None
    database_module._SessionLocal = None

    from sqlalchemy.pool import StaticPool

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False, "timeout": 30},
        poolclass=StaticPool,
    )
    database_module.Base.metadata.create_all(bind=engine)
    testing_session_local = sessionmaker(
        bind=engine,
        autoflush=False,
        autocommit=False,
    )
    database_module._engine = engine
    database_module._SessionLocal = testing_session_local
    try:
        yield testing_session_local
    finally:
        database_module.Base.metadata.drop_all(bind=engine)
        engine.dispose()
        database_module._engine = None
        database_module._SessionLocal = None
        config_module.get_settings.cache_clear()


@pytest.fixture
def db_session(memory_session_local):
    """
    单个数据库会话实例

    自动在测试结束后关闭，适用于需要直接操作数据库的测试。
    """
    session = memory_session_local()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def mock_db_session() -> MockDBSession:
    """
    模拟数据库会话（不依赖真实数据库）

    适用于纯单元测试，不需要真实的数据库交互。
    """
    return MockDBSession()


# ============================================================================
# FastAPI 测试客户端 Fixtures
# ============================================================================


@pytest.fixture
def client(isolated_env: Path, memory_session_local) -> Iterator[TestClient]:
    """
    FastAPI 测试客户端

    使用内存数据库覆盖后端依赖注入，适用于 API 端点测试。
    """
    from backend.core import database as database_module

    main = importlib.import_module("backend.main")

    def override_get_db():
        db = memory_session_local()
        try:
            yield db
        finally:
            db.close()

    main.app.dependency_overrides[database_module.get_db] = override_get_db
    try:
        with TestClient(main.app) as test_client:
            yield test_client
    finally:
        main.app.dependency_overrides.clear()


# ============================================================================
# Telegram Mock Fixtures
# ============================================================================


@pytest.fixture
def mock_telegram_client() -> MockTelegramClient:
    """
    模拟 Telegram 客户端

    预配置默认对话和消息历史，适用于签到和监控相关测试。
    """
    client = MockTelegramClient()
    client.configure_dialogs(
        [
            MockDialog(MockChat(chat_id=-1001234567890, title="测试签到群")),
            MockDialog(MockChat(chat_id=-1009876543210, title="测试群2")),
        ]
    )
    return client


@pytest.fixture
def mock_message() -> MockMessage:
    """基础文本消息 fixture"""
    return make_text_message()


@pytest.fixture
def mock_sign_success_message() -> MockMessage:
    """签到成功消息 fixture"""
    return make_sign_success_message()


@pytest.fixture
def mock_inline_keyboard_message() -> MockMessage:
    """带 InlineKeyboard 的消息 fixture"""
    return make_inline_keyboard_message()


@pytest.fixture
def mock_photo_message() -> MockMessage:
    """图片消息 fixture"""
    return make_photo_message()


# ============================================================================
# AI 服务 Mock Fixtures
# ============================================================================


@pytest.fixture
def mock_ai_tools() -> MockAITools:
    """
    模拟 AI 工具实例

    默认配置返回成功结果，可在测试中通过 configure_* 方法调整。
    """
    return MockAITools()


@pytest.fixture
def mock_openai_client() -> MockOpenAIClient:
    """模拟 OpenAI 客户端"""
    return MockOpenAIClient()


# ============================================================================
# 测试数据 Fixtures
# ============================================================================


@pytest.fixture
def sample_account_data() -> Dict[str, Any]:
    """示例账号数据字典"""
    return make_account_data()


@pytest.fixture
def sample_account_list() -> list:
    """示例账号列表"""
    return make_account_dict_list(3)


@pytest.fixture
def sample_task_data() -> Dict[str, Any]:
    """示例任务数据字典"""
    return make_task_data()


@pytest.fixture
def sample_task_list() -> list:
    """示例任务列表"""
    return make_task_data_list(3)


@pytest.fixture
def sample_sign_config_v3() -> Dict[str, Any]:
    """示例 SignConfigV3 字典"""
    return SIGN_CONFIG_V3_BASIC.copy()


@pytest.fixture
def sample_sign_config_multi_action() -> Dict[str, Any]:
    """多动作 SignConfigV3 字典"""
    return SIGN_CONFIG_V3_MULTI_ACTION.copy()


@pytest.fixture
def sample_sign_config_with_ai() -> Dict[str, Any]:
    """带 AI 动作的 SignConfigV3 字典"""
    return SIGN_CONFIG_V3_WITH_AI.copy()


# ============================================================================
# 临时配置文件 Fixtures
# ============================================================================


@pytest.fixture
def temp_sign_config_file(
    tmp_path: Path, sample_sign_config_v3: Dict[str, Any]
) -> Path:
    """创建临时签到配置文件"""
    config_dir = tmp_path / "signs" / "test_account" / "test_task"
    config_dir.mkdir(parents=True, exist_ok=True)
    return create_temp_config_file(sample_sign_config_v3, config_dir, "config.json")


@pytest.fixture
def temp_openai_config_file(tmp_path: Path) -> Path:
    """创建临时 OpenAI 配置文件"""
    config = {
        "api_key": "test-openai-key",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o",
    }
    return create_temp_config_file(config, tmp_path, ".openai_config.json")
