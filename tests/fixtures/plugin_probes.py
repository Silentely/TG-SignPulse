"""供插件子进程测试使用的轻量级探针插件集合。

注意：
- 本模块严禁依赖 pytest 或重型测试工具，避免子进程通过
  ``import_single_plugin_source`` 加载时重复导入整个测试模块。
- 所有探针插件在模块导入时自动注册，同时提供显式注册 helper 供宿主侧测试在
  隔离注册表快照中按需注册。
"""

from __future__ import annotations

from pathlib import Path

from tg_signer.core.plugins import (
    PluginConnectionResetError,
    PluginContext,
    PluginFloodWaitError,
    PluginMessageNotFoundError,
    PluginNotSupportedError,
    PluginRegistry,
    PluginTimeoutError,
)

PLUGIN_PROBES_PATH = Path(__file__).resolve()


def _hang_handler(ctx: PluginContext):
    import subprocess
    import sys
    import time

    subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(100)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )
    while True:
        time.sleep(0.05)


def _print_handler(ctx: PluginContext):
    print("Hello from stdout banner!")
    ctx.log("formal log")
    return True


async def _edit_delete_handler(ctx: PluginContext):
    edited = await ctx.edit_message("new text", message_id=888)
    deleted = await ctx.delete_message(message_id=888)
    return bool(edited) and bool(deleted)


async def _rpc_handler(ctx: PluginContext):
    ctx.log("starting rpc")
    rep = await ctx.reply("hello reply")
    sent = await ctx.send_message("hello send")
    clicked = await ctx.click("confirm_button")
    if rep and sent and clicked == "clicked_confirm_button":
        return True
    return False


def _err_handler(ctx: PluginContext):
    raise ValueError("Simulated worker error")


async def _handle_send_chat_action(ctx: PluginContext) -> bool:
    return await ctx.send_chat_action("typing")


async def _handle_permission_denied(ctx: PluginContext) -> bool:
    return await ctx.send_chat_action("typing")


async def _handle_read_chat_history(ctx: PluginContext) -> bool:
    return await ctx.read_chat_history(max_id=0)


async def _handle_flood_wait(ctx: PluginContext) -> bool:
    raise PluginFloodWaitError(42)


async def _handle_not_supported(ctx: PluginContext) -> bool:
    raise PluginNotSupportedError("Action not supported on channel")


async def _handle_message_not_found(ctx: PluginContext) -> bool:
    raise PluginMessageNotFoundError("Target message 999 deleted")


async def _handle_timeout_err(ctx: PluginContext) -> bool:
    raise PluginTimeoutError("Operation timed out after 15s")


async def _handle_request_web_view(ctx: PluginContext) -> bool:
    res = await ctx.request_web_view(bot_peer="test_bot", from_bot_menu=True)
    return bool(res and res.get("query_id") == 12345)


async def _handle_disconnected_err(ctx: PluginContext) -> bool:
    raise PluginConnectionResetError("Worker IPC pipe terminated")


def _register_probe(name: str, fn, **kwargs) -> None:
    PluginRegistry._plugins.pop(name, None)
    PluginRegistry.register(name=name, **kwargs)(fn)


def register_plugin_host_probes() -> None:
    """注册 test_plugin_host.py 使用的子进程探针插件。"""
    _register_probe(
        "test_hang_with_child_process",
        _hang_handler,
        mode="active",
        context_version=2,
    )
    _register_probe(
        "test_plugin_with_prints",
        _print_handler,
        mode="active",
        context_version=2,
    )
    _register_probe(
        "test_plugin_edit_delete_rpc",
        _edit_delete_handler,
        mode="active",
        context_version=2,
        permissions=["message_write"],
    )
    _register_probe(
        "test_plugin_rpc_roundtrip",
        _rpc_handler,
        mode="active",
        context_version=2,
        permissions=["message_write", "buttons"],
    )
    _register_probe(
        "test_plugin_worker_exception",
        _err_handler,
        mode="active",
        context_version=2,
    )


def register_real_ipc_probes() -> None:
    """注册 test_community_plugins_real_ipc.py 使用的子进程探针插件。"""
    _register_probe(
        "real_ipc_send_chat_action",
        _handle_send_chat_action,
        mode="active",
        context_version=2,
        plugin_api="2.0",
        permissions=["message_write"],
    )
    _register_probe(
        "real_ipc_permission_denied",
        _handle_permission_denied,
        mode="active",
        context_version=2,
        plugin_api="2.0",
        permissions=[],
    )
    _register_probe(
        "real_ipc_read_chat_history",
        _handle_read_chat_history,
        mode="active",
        context_version=2,
        plugin_api="2.0",
        permissions=["message_read"],
    )
    _register_probe(
        "real_ipc_flood_wait",
        _handle_flood_wait,
        mode="active",
        context_version=2,
        plugin_api="2.0",
    )
    _register_probe(
        "real_ipc_not_supported",
        _handle_not_supported,
        mode="active",
        context_version=2,
        plugin_api="2.0",
    )
    _register_probe(
        "real_ipc_message_not_found",
        _handle_message_not_found,
        mode="active",
        context_version=2,
        plugin_api="2.0",
    )
    _register_probe(
        "real_ipc_timeout_err",
        _handle_timeout_err,
        mode="active",
        context_version=2,
        plugin_api="2.0",
    )
    _register_probe(
        "real_ipc_request_web_view",
        _handle_request_web_view,
        mode="active",
        context_version=2,
        plugin_api="2.0",
        permissions=["web_app"],
    )
    _register_probe(
        "real_ipc_disconnected_err",
        _handle_disconnected_err,
        mode="active",
        context_version=2,
        plugin_api="2.0",
    )


def register_all_plugin_probes() -> None:
    register_plugin_host_probes()
    register_real_ipc_probes()


# 模块被 worker 子进程以 source_path 加载时自动完成注册
register_all_plugin_probes()
