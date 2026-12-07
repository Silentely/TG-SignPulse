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

    # 正确配置 subprocess 时默认桥接既有 PluginProcessHost（不再报 SUBPROCESS_RUNNER_REQUIRED）
    good_manifest = PluginManifest(
        name="community_good",
        kind=PluginKind.ACTION,
        trust_level=PluginTrustLevel.UNTRUSTED_COMMUNITY,
        isolation_mode="subprocess",
    )
    reg.register(good_manifest, lambda ctx: None)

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


@pytest.mark.asyncio
async def test_scoped_plugin_store_prevents_cross_namespace_and_lifecycle_tampering(
    tmp_path: Path,
):
    store = _make_store(tmp_path)
    reg = ExtensionRegistry()
    mgr = PluginLifecycleManager(reg, store=store)

    async def _writer_plugin(ctx: ScopedPluginContext) -> dict[str, Any]:
        assert ctx.storage is not None
        ctx.storage.set("counter", 7)
        lifecycle_ro = ctx.storage.get_lifecycle_state()
        return {"val": ctx.storage.get("counter"), "lifecycle": lifecycle_ro}

    async def _other_plugin(ctx: ScopedPluginContext) -> dict[str, Any]:
        assert ctx.storage is not None
        # 不能读到 writer_plugin 的数据
        other_val = ctx.storage.get("counter")
        # 禁止访问保留生命周期键名或带冒号的跨命名空间键
        blocked = False
        try:
            ctx.storage.set("_plugin_lifecycle_state", {"enabled": False})
        except PluginSecurityBoundaryError:
            blocked = True
        return {"other_val": other_val, "blocked": blocked}

    for pname, fn in [("plugin_a", _writer_plugin), ("plugin_b", _other_plugin)]:
        reg.register(
            PluginManifest(
                name=pname,
                kind=PluginKind.ACTION,
                permissions=("storage",),
                trust_level=PluginTrustLevel.BUILTIN_TRUSTED,
                isolation_mode="in_process",
            ),
            fn,
        )

    await mgr.enable("plugin_a")
    res_a = await mgr.invoke("plugin_a")
    assert res_a.success is True
    assert res_a.value == {"val": 7, "lifecycle": {"enabled": True}}

    res_b = await mgr.invoke("plugin_b")
    assert res_b.success is True
    assert res_b.value == {"other_val": None, "blocked": True}
    # 宿主持久化状态未被篡改
    assert mgr.load_persisted_enabled("plugin_a") is True


@pytest.mark.asyncio
async def test_default_subprocess_runner_bridges_plugin_process_host_and_legacy_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from tg_signer.core import plugin_host as ph_mod
    from tg_signer.core.plugin_runtime import SubprocessPluginAdapter
    from tg_signer.plugins import (
        get_default_plugin_lifecycle_manager,
        reset_default_plugin_lifecycle_manager,
    )

    host_calls: list[str] = []

    class _FakeHost:
        def __init__(
            self, plugin_name: str, ctx: Any, timeout: float, trigger_type: str
        ):
            self.plugin_name = plugin_name
            host_calls.append(f"{plugin_name}:{trigger_type}")

        async def execute(self) -> str:
            return f"host_ok:{self.plugin_name}"

    monkeypatch.setattr(ph_mod, "PluginProcessHost", _FakeHost)

    # 1. 不传 subprocess_runner 时，默认桥接既有 PluginProcessHost，社区插件开箱可用
    reg = ExtensionRegistry()
    reg.register(
        PluginManifest(
            name="comm_default_host",
            kind=PluginKind.ACTION,
            trust_level=PluginTrustLevel.UNTRUSTED_COMMUNITY,
            isolation_mode="subprocess",
        ),
        lambda ctx: None,
    )
    mgr = PluginLifecycleManager(reg, store=_make_store(tmp_path))
    res = await mgr.invoke("comm_default_host", account_id="acc1")
    assert res.success is True
    assert res.value == "host_ok:comm_default_host"
    assert host_calls == ["comm_default_host:plugin_manager"]

    # 2. 既有 PluginRegistry.set_disabled 与 SubprocessPluginAdapter.execute 真实经过默认管理器
    iso_mgr = PluginLifecycleManager(ExtensionRegistry(), store=_make_store(tmp_path))
    reset_default_plugin_lifecycle_manager(iso_mgr)
    PluginRegistry.register("legacy_wired_probe", description="wired")(lambda ctx: "ok")
    try:
        PluginRegistry.set_disabled("legacy_wired_probe", disabled=True)
        entry = get_default_plugin_lifecycle_manager().registry.get(
            "legacy_wired_probe"
        )
        assert entry is not None and entry.enabled is False

        PluginRegistry.set_disabled("legacy_wired_probe", disabled=False)
        assert entry.enabled is True

        adapter = SubprocessPluginAdapter()
        run_res = await adapter.execute("legacy_wired_probe", {}, context=None)
        assert run_res.success is True
        assert run_res.return_value == "host_ok:legacy_wired_probe"
        # 健康指标已被 SubprocessPluginAdapter 自动同步记录到统一管理器
        assert entry.health.total_invocations == 1
        assert entry.health.state == "healthy"
    finally:
        PluginRegistry.unregister("legacy_wired_probe")
        reset_default_plugin_lifecycle_manager(None)


@pytest.mark.asyncio
async def test_non_builtin_local_in_process_plugin_allowed_while_market_community_in_process_blocked(
    tmp_path: Path,
):
    from tg_signer.core.plugins import MARKET_PLUGIN_MARKER

    # ① 非内置、in_process 的本地插件应按来源判定为 LOCAL_TRUSTED 并允许执行
    local_file = tmp_path / "local_custom_plugin.py"
    local_file.write_text("# local plugin\n", encoding="utf-8")
    local_meta = PluginMeta(
        name="local_in_process_action",
        handler=lambda ctx: "local_ok",
        builtin=False,
        source_path=str(local_file),
        isolation_mode="in_process",
    )
    local_manifest = PluginManifest.from_plugin_meta(local_meta)
    assert local_manifest.trust_level == PluginTrustLevel.LOCAL_TRUSTED

    reg = ExtensionRegistry()
    reg.register(local_manifest, local_meta.handler)
    mgr = PluginLifecycleManager(reg, store=_make_store(tmp_path))
    local_res = await mgr.invoke("local_in_process_action", account_id="acc1")
    assert local_res.success is True
    assert local_res.value == "local_ok"

    # ② 明确标记为市场/社区来源（含 .market_plugin.json）的 in_process 插件必须被拒绝
    market_dir = tmp_path / "market_plugin_pkg"
    market_dir.mkdir()
    (market_dir / MARKET_PLUGIN_MARKER).write_text(
        '{"source": "market"}', encoding="utf-8"
    )
    market_entry = market_dir / "main.py"
    market_entry.write_text("# market plugin\n", encoding="utf-8")
    market_meta = PluginMeta(
        name="market_in_process_blocked",
        handler=lambda ctx: "should_not_run",
        builtin=False,
        source_path=str(market_entry),
        isolation_mode="in_process",
    )
    market_manifest = PluginManifest.from_plugin_meta(market_meta)
    assert market_manifest.trust_level == PluginTrustLevel.UNTRUSTED_COMMUNITY

    reg.register(market_manifest, market_meta.handler)
    blocked_res = await mgr.invoke("market_in_process_blocked", account_id="acc1")
    assert blocked_res.success is False
    assert blocked_res.error_code == "UNTRUSTED_IN_PROCESS_FORBIDDEN"
