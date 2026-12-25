import asyncio
import os
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tests.fixtures.plugin_probes import (
    PLUGIN_PROBES_PATH,
    register_plugin_host_probes,
)
from tg_signer.core.plugin_host import PluginProcessHost, kill_process_tree
from tg_signer.core.plugins import PluginContext, PluginRegistry


@pytest.fixture(autouse=True)
def ensure_fixtures_registered(isolated_plugin_registry):
    register_plugin_host_probes()


def test_probe_plugins_resolve_to_lightweight_fixture_module():
    meta = PluginRegistry.get("test_plugin_with_prints")
    assert meta is not None
    assert meta.source_path is not None
    assert os.path.samefile(meta.source_path, PLUGIN_PROBES_PATH)


@pytest.mark.asyncio
async def test_subprocess_host_kills_infinite_loop_and_cleans_process_group():
    mock_app = MagicMock()
    mock_logger = MagicMock()
    ctx = PluginContext(app=mock_app, chat_id=123, logger=mock_logger)

    host = PluginProcessHost(
        plugin_name="test_hang_with_child_process", ctx=ctx, timeout=0.3
    )

    with pytest.raises(TimeoutError) as exc_info:
        await host.execute()

    assert "timed out" in str(exc_info.value).lower()
    assert host.process_terminated_by_kill is True


@pytest.mark.asyncio
async def test_subprocess_host_tolerates_arbitrary_print_output(plugin_host_timeout):
    mock_app = MagicMock()
    mock_logger = MagicMock()
    ctx = PluginContext(app=mock_app, chat_id=123, logger=mock_logger)

    host = PluginProcessHost(
        plugin_name="test_plugin_with_prints", ctx=ctx, timeout=plugin_host_timeout
    )
    res = await host.execute()
    assert res is True
    # 验证非 JSON print 打印被优雅降级捕获，而未破坏协议
    assert any("Hello from stdout banner!" in str(c) for c in mock_logger.mock_calls)


@pytest.mark.asyncio
async def test_subprocess_host_bidirectional_rpc(plugin_host_timeout):
    mock_app = MagicMock()
    mock_app.send_message = AsyncMock(return_value={"id": 999, "text": "mocked"})
    mock_logger = MagicMock()

    class FakeMsg:
        id = 555
        chat_id = 123

        async def click(self, text_or_index, **kwargs):
            return f"clicked_{text_or_index}"

    ctx = PluginContext(
        app=mock_app, chat_id=123, message=FakeMsg(), logger=mock_logger
    )

    host = PluginProcessHost(
        plugin_name="test_plugin_rpc_roundtrip", ctx=ctx, timeout=plugin_host_timeout
    )
    res = await host.execute()

    assert res is True
    assert mock_app.send_message.call_count >= 2


@pytest.mark.asyncio
async def test_subprocess_host_edit_and_delete_message(plugin_host_timeout):
    mock_app = MagicMock()
    mock_app.edit_message_text = AsyncMock(return_value={"id": 888, "text": "new text"})
    mock_app.delete_messages = AsyncMock(return_value=True)
    mock_logger = MagicMock(spec=["log"])

    class FakeMsg:
        id = 888
        chat_id = 123

    ctx = PluginContext(
        app=mock_app, chat_id=123, message=FakeMsg(), logger=mock_logger
    )

    host = PluginProcessHost(
        plugin_name="test_plugin_edit_delete_rpc", ctx=ctx, timeout=plugin_host_timeout
    )
    res = await host.execute()

    assert res is True
    mock_app.edit_message_text.assert_awaited_once()
    mock_app.delete_messages.assert_awaited_once()


@pytest.mark.asyncio
async def test_subprocess_host_captures_worker_exception(plugin_host_timeout):
    mock_app = MagicMock()
    mock_logger = MagicMock()
    ctx = PluginContext(app=mock_app, chat_id=123, logger=mock_logger)

    host = PluginProcessHost(
        plugin_name="test_plugin_worker_exception", ctx=ctx, timeout=plugin_host_timeout
    )

    with pytest.raises(RuntimeError) as exc_info:
        await host.execute()

    assert "Simulated worker error" in str(exc_info.value)


@pytest.mark.asyncio
async def test_kill_process_tree_already_finished():
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "import sys; sys.exit(0)"
    )
    await proc.wait()
    # Should safely return without error
    kill_process_tree(proc)


@pytest.mark.asyncio
async def test_kill_process_tree_running_process():
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import time; time.sleep(60)",
        start_new_session=True if os.name != "nt" else False,
    )
    assert proc.returncode is None
    kill_process_tree(proc)
    await proc.wait()
    assert proc.returncode is not None


def test_kill_process_tree_windows():
    mock_proc = MagicMock()
    mock_proc.returncode = None
    mock_proc.pid = 99999

    with patch("os.name", "nt"), patch("subprocess.run") as mock_run:
        kill_process_tree(mock_proc)
        mock_run.assert_called_once_with(
            ["taskkill", "/F", "/T", "/PID", "99999"],
            stdout=-3,  # subprocess.DEVNULL
            stderr=-3,
            check=False,
        )


def test_kill_process_tree_posix_fallback_on_getpgid_error():
    mock_proc = MagicMock()
    mock_proc.returncode = None
    mock_proc.pid = 88888

    with patch("os.name", "posix"), patch("os.getpgid", side_effect=ProcessLookupError):
        kill_process_tree(mock_proc)
        mock_proc.kill.assert_called_once()


def test_kill_process_tree_posix_same_pgid_fallback():
    mock_proc = MagicMock()
    mock_proc.returncode = None
    mock_proc.pid = 77777

    with (
        patch("os.name", "posix"),
        patch("os.getpgid", return_value=1234),
        patch("os.getpgrp", return_value=1234),
    ):
        kill_process_tree(mock_proc)
        mock_proc.kill.assert_called_once()


@pytest.mark.asyncio
async def test_execute_rejects_unloaded_plugin_before_spawn():
    """运行时门禁：插件未加载时直接报错，不再启动子进程。"""
    from tg_signer.core.plugins import PluginError

    host = PluginProcessHost(plugin_name="not_registered_plugin", ctx=MagicMock())
    with patch("asyncio.create_subprocess_exec") as spawn_mock:
        with pytest.raises(PluginError, match="is not loaded"):
            await host.execute()
        spawn_mock.assert_not_called()


@pytest.mark.asyncio
async def test_execute_rejects_disabled_plugin_before_spawn():
    """运行时门禁：插件被停用后不启动子进程。"""
    from tg_signer.core.plugins import PluginError

    name = "test_plugin_disabled_gate"
    PluginRegistry._plugins.pop(name, None)

    @PluginRegistry.register(name=name, mode="active", context_version=2)
    def disabled_handler(ctx: PluginContext):
        return True

    PluginRegistry.set_disabled(name, disabled=True)
    try:
        host = PluginProcessHost(plugin_name=name, ctx=MagicMock())
        with patch("asyncio.create_subprocess_exec") as spawn_mock:
            with pytest.raises(PluginError, match="is disabled"):
                await host.execute()
            spawn_mock.assert_not_called()
    finally:
        PluginRegistry.set_disabled(name, disabled=False)
        PluginRegistry._plugins.pop(name, None)
