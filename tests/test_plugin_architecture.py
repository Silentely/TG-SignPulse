from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from tg_signer.core.plugin_storage import PluginStore
from tg_signer.core.plugins import PluginMeta, PluginRegistry
from tg_signer.plugins import (
    SECURITY_BOUNDARY_STATEMENT,
    ExtensionRegistry,
    IsolationPolicyEnforcer,
    PluginCompatibilityPolicy,
    PluginKind,
    PluginLifecycleManager,
    PluginManifest,
    PluginSecurityBoundaryError,
    PluginTrustLevel,
    ScopedPluginContext,
)


def _make_store(tmp_path: Path) -> PluginStore:
    return PluginStore(db_path=tmp_path / "plugin_arch_test.db")


def test_manifest_from_dict_and_from_legacy_plugin_meta():
    manifest = PluginManifest.from_dict(
        {
            "name": "custom_notifier",
            "version": "1.2.0",
            "kind": "notification",
            "api_version": "2.0",
            "capabilities": ["notification", "markdown"],
            "permissions": ["network", "telegram_read"],
            "trust_level": "local_trusted",
            "isolation_mode": "in_process",
            "timeout_seconds": 12.0,
        }
    )
    assert manifest.kind == PluginKind.NOTIFICATION
    assert manifest.trust_level == PluginTrustLevel.LOCAL_TRUSTED
    assert "message_read" in manifest.permissions
    d = manifest.to_dict()
    assert d["name"] == "custom_notifier"
    assert d["kind"] == "notification"

    with pytest.raises(ValueError):
        PluginManifest.from_dict({"name": ""})
    with pytest.raises(ValueError):
        PluginManifest.from_dict({"name": "x", "kind": "invalid_kind"})
    with pytest.raises(ValueError):
        PluginManifest.from_dict({"name": "x", "trust_level": "invalid_trust"})

    # 兼容既有 PluginMeta 转换
    legacy_meta = PluginMeta(
        name="legacy_math",
        handler=lambda ctx: True,
        builtin=True,
        version="1.0.0",
        permissions=["telegram_send"],
        isolation_mode="subprocess",
        context_version=2,
    )
    converted = PluginManifest.from_plugin_meta(legacy_meta)
    assert converted.name == "legacy_math"
    assert converted.trust_level == PluginTrustLevel.BUILTIN_TRUSTED
    assert "message_write" in converted.permissions


@pytest.mark.asyncio
async def test_all_seven_extension_kinds_dispatch_and_discovery(tmp_path: Path):
    reg = ExtensionRegistry()
    mgr = PluginLifecycleManager(reg, store=_make_store(tmp_path))

    class _ActionExt:
        async def execute(
            self, ctx: ScopedPluginContext, params: dict[str, Any]
        ) -> str:
            ctx.log("action executed")
            return f"act:{params.get('v')}"

    class _TriggerExt:
        async def poll_triggers(self, ctx: ScopedPluginContext) -> list[dict[str, Any]]:
            return [{"task": "t1"}]

    class _ConditionExt:
        async def evaluate_condition(
            self, ctx: ScopedPluginContext, state: dict[str, Any]
        ) -> bool:
            return bool(state.get("ok"))

    class _DecisionExt:
        async def decide(
            self, ctx: ScopedPluginContext, request: dict[str, Any]
        ) -> dict[str, Any]:
            return {"selected": "yes", "confidence": 0.99}

    class _NotifyExt:
        async def send_notification(
            self,
            ctx: ScopedPluginContext,
            title: str,
            content: str,
            metadata: dict[str, Any],
        ) -> bool:
            return bool(title and content)

    class _IntegrationExt:
        async def handle_event(
            self, ctx: ScopedPluginContext, event_type: str, payload: dict[str, Any]
        ) -> str:
            return f"evt:{event_type}"

    class _BotExt:
        async def handle_command(
            self, ctx: ScopedPluginContext, command: str, args: list[str]
        ) -> str:
            return f"cmd:{command}:{','.join(args)}"

    specs = [
        ("ext_action", PluginKind.ACTION, _ActionExt(), {"v": 42}, "act:42"),
        ("ext_trigger", PluginKind.TRIGGER, _TriggerExt(), {}, [{"task": "t1"}]),
        ("ext_cond", PluginKind.CONDITION, _ConditionExt(), {"ok": True}, True),
        (
            "ext_decision",
            PluginKind.DECISION_PROVIDER,
            _DecisionExt(),
            {},
            {"selected": "yes", "confidence": 0.99},
        ),
        (
            "ext_notify",
            PluginKind.NOTIFICATION,
            _NotifyExt(),
            {"title": "hi", "content": "ok"},
            True,
        ),
        (
            "ext_integ",
            PluginKind.INTEGRATION,
            _IntegrationExt(),
            {"event_type": "RunCompleted", "payload": {}},
            "evt:RunCompleted",
        ),
        (
            "ext_bot",
            PluginKind.BOT,
            _BotExt(),
            {"command": "/ping", "args": ["1", "2"]},
            "cmd:/ping:1,2",
        ),
    ]

    for name, kind, handler, params, expected in specs:
        reg.register(
            PluginManifest(
                name=name,
                kind=kind,
                capabilities=(kind.value,),
                trust_level=PluginTrustLevel.BUILTIN_TRUSTED,
                isolation_mode="in_process",
            ),
            handler,
        )
        res = await mgr.invoke(name, account_id="acc1", params=params)
        assert res.success is True
        assert res.value == expected

    assert len(reg.list_all(kind=PluginKind.NOTIFICATION)) == 1
    assert len(reg.list_all(capability="bot")) == 1
    assert reg.unregister("ext_bot") is True
    assert reg.unregister("ext_bot") is False


@pytest.mark.asyncio
async def test_untrusted_community_plugin_forces_subprocess_isolation(tmp_path: Path):
    reg = ExtensionRegistry()
    # 不可信社区插件声明 in_process 必须被隔离策略强硬拒绝
    bad_manifest = PluginManifest(
        name="community_bad",
        kind=PluginKind.ACTION,
        trust_level=PluginTrustLevel.UNTRUSTED_COMMUNITY,
        isolation_mode="in_process",
    )
    with pytest.raises(PluginSecurityBoundaryError) as exc:
        IsolationPolicyEnforcer.validate_execution_mode(bad_manifest)
    assert exc.value.code == "UNTRUSTED_IN_PROCESS_FORBIDDEN"

    reg.register(bad_manifest, lambda ctx: "should_not_run")
    mgr = PluginLifecycleManager(reg, store=_make_store(tmp_path))
    res = await mgr.invoke("community_bad")
    assert res.success is False
    assert res.error_code == "UNTRUSTED_IN_PROCESS_FORBIDDEN"

    # 正确配置 subprocess 且提供 subprocess_runner 时可受控执行
    good_manifest = PluginManifest(
        name="community_good",
        kind=PluginKind.ACTION,
        trust_level=PluginTrustLevel.UNTRUSTED_COMMUNITY,
        isolation_mode="subprocess",
    )
    reg.register(good_manifest, lambda ctx: None)

    # 未配置 subprocess_runner 时拒绝回退到主进程执行
    res_no_runner = await mgr.invoke("community_good")
    assert res_no_runner.success is False
    assert res_no_runner.error_code == "SUBPROCESS_RUNNER_REQUIRED"

    async def _mock_subprocess_runner(
        manifest: PluginManifest, ctx: ScopedPluginContext, params: dict[str, Any]
    ) -> str:
        return f"isolated:{manifest.name}:{ctx.account_id}"

    mgr_with_runner = PluginLifecycleManager(
        reg, store=_make_store(tmp_path), subprocess_runner=_mock_subprocess_runner
    )
    res_ok = await mgr_with_runner.invoke("community_good", account_id="acc_isolated")
    assert res_ok.success is True
    assert res_ok.value == "isolated:community_good:acc_isolated"


@pytest.mark.asyncio
async def test_scoped_context_blocks_cross_account_and_credential_access():
    ctx = ScopedPluginContext.create(
        plugin_name="p1",
        account_id="acc_a",
        permissions=["message_read"],
    )
    ctx.require_permission("telegram_read")  # 兼容别名归一化为 message_read
    ctx.assert_account_scope("acc_a")

    with pytest.raises(PluginSecurityBoundaryError) as exc_perm:
        ctx.require_permission("network")
    assert exc_perm.value.code == "PERMISSION_NOT_GRANTED"

    with pytest.raises(PluginSecurityBoundaryError) as exc_acc:
        ctx.assert_account_scope("acc_b")
    assert exc_acc.value.code == "CROSS_ACCOUNT_ACCESS_DENIED"

    with pytest.raises(PluginSecurityBoundaryError) as exc_sec:
        ctx.get_secret("api_hash")
    assert exc_sec.value.code == "CREDENTIAL_ACCESS_FORBIDDEN"

    with pytest.raises(PluginSecurityBoundaryError):
        _ = ctx.storage


@pytest.mark.asyncio
async def test_lifecycle_enable_disable_persistence_health_timeout_crash_cleanup(
    tmp_path: Path,
):
    store = _make_store(tmp_path)
    reg = ExtensionRegistry()
    mgr = PluginLifecycleManager(reg, store=store)
    events: list[str] = []

    class _StatefulPlugin:
        def __init__(self) -> None:
            self.healthy = True

        async def on_enable(self, ctx: ScopedPluginContext) -> None:
            events.append("enabled")

        async def on_disable(self, ctx: ScopedPluginContext) -> None:
            events.append("disabled")

        async def health_check(self) -> bool:
            return self.healthy

        async def execute(
            self, ctx: ScopedPluginContext, params: dict[str, Any]
        ) -> Any:
            mode = params.get("mode")
            if mode == "crash":
                raise RuntimeError("boom inside plugin")
            if mode == "slow":
                await asyncio.sleep(1.0)
            return "ok"

    plugin = _StatefulPlugin()
    reg.register(
        PluginManifest(
            name="stateful",
            kind=PluginKind.ACTION,
            trust_level=PluginTrustLevel.BUILTIN_TRUSTED,
            isolation_mode="in_process",
            timeout_seconds=0.1,
        ),
        plugin,
    )

    # 配置持久化
    mgr.save_plugin_config("stateful", {"retry": 2})
    assert mgr.load_plugin_config("stateful") == {"retry": 2}

    # 独立停用与持久化
    assert await mgr.disable("stateful") is True
    assert mgr.load_persisted_enabled("stateful") is False
    disabled_res = await mgr.invoke("stateful")
    assert not disabled_res.success
    assert disabled_res.error_code == "PLUGIN_DISABLED"

    # 独立启用
    assert await mgr.enable("stateful") is True
    assert mgr.load_persisted_enabled("stateful") is True
    assert events == ["disabled", "enabled"]

    # 插件异常隔离（不崩核心运行时）+ finally 清理回调执行
    cleaned = False

    def _cleanup() -> None:
        nonlocal cleaned
        cleaned = True

    crash_res = await mgr.invoke(
        "stateful", params={"mode": "crash"}, cleanup_callback=_cleanup
    )
    assert crash_res.success is False
    assert crash_res.error_code == "PLUGIN_RUNTIME_ERROR"
    assert cleaned is True

    # 超时控制
    timeout_res = await mgr.invoke("stateful", params={"mode": "slow"})
    assert timeout_res.success is False
    assert timeout_res.timed_out is True
    assert timeout_res.error_code == "PLUGIN_TIMEOUT"

    # 健康检查
    plugin.healthy = False
    health = await mgr.check_health("stateful")
    assert health is not None
    assert (
        health.state == "unhealthy"
    )  # 连续失败 >= 3（crash + timeout + health_check）

    # 诊断快照包含安全边界声明
    diag = mgr.diagnostics_snapshot()
    assert diag["security_boundary"] == SECURITY_BOUNDARY_STATEMENT
    assert diag["total_plugins"] == 1

    # 未注册插件返回结构化错误
    missing = await mgr.invoke("no_such_plugin")
    assert missing.error_code == "PLUGIN_NOT_FOUND"


@pytest.mark.asyncio
async def test_cancellation_propagates_and_legacy_registry_sync(tmp_path: Path):
    reg = ExtensionRegistry()
    mgr = PluginLifecycleManager(reg, store=_make_store(tmp_path))

    async def _cancellable(ctx: ScopedPluginContext) -> None:
        await asyncio.sleep(5.0)

    reg.register(
        PluginManifest(
            name="cancel_me",
            kind=PluginKind.ACTION,
            trust_level=PluginTrustLevel.BUILTIN_TRUSTED,
            isolation_mode="in_process",
            timeout_seconds=10.0,
        ),
        _cancellable,
    )

    cleaned = False

    async def _async_cleanup() -> None:
        nonlocal cleaned
        cleaned = True

    task = asyncio.create_task(mgr.invoke("cancel_me", cleanup_callback=_async_cleanup))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cleaned is True

    # 验证与既有 PluginRegistry 的兼容桥接
    PluginRegistry.register(
        "legacy_bridge_probe",
        description="bridge probe",
    )(lambda ctx: "legacy_ok")
    try:
        imported = reg.sync_from_legacy_registry()
        assert imported >= 1
        assert reg.get("legacy_bridge_probe") is not None
    finally:
        PluginRegistry.unregister("legacy_bridge_probe")

    # 兼容策略校验失败拦截
    bad_compat = PluginManifest(
        name="future_plugin",
        compatibility=PluginCompatibilityPolicy(
            plugin_api_version="99.0", min_app_version="99.0.0"
        ),
    )
    with pytest.raises(ValueError):
        reg.register(bad_compat, lambda ctx: None)
