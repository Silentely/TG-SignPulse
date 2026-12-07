"""标准化插件扩展注册表（ExtensionRegistry）与受控生命周期管理器（PluginLifecycleManager）。

特性：
- 双向桥接既有 tg_signer.core.plugins.PluginRegistry（保留现有插件 100% 兼容）；
- 默认 subprocess_runner 桥接既有 tg_signer.core.plugin_host.PluginProcessHost，不可信社区插件默认开箱可用；
- 插件存储经 ScopedPluginStoreFacade 严格按插件名限定 namespace，生命周期状态对插件只读；
- 统一管理 7 类标准化扩展（Action / Trigger / Condition / DecisionProvider / Notification / Integration / Bot）；
- 支持插件独立启停与配置/状态持久化（复用 PluginStore SQLite WAL）、超时/取消/异常隔离与资源清理。
"""

from __future__ import annotations

import asyncio
import inspect
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from tg_signer.core import plugin_host as _plugin_host_mod
from tg_signer.core.plugin_storage import PluginStore
from tg_signer.core.plugins import (
    PluginContext,
    PluginExecutionIdentity,
    PluginRegistry,
)
from tg_signer.plugins.manifest import (
    PluginHealthStatus,
    PluginKind,
    PluginManifest,
    PluginTrustLevel,
)
from tg_signer.plugins.security import (
    RESERVED_LIFECYCLE_CONFIG_NAMESPACE,
    RESERVED_LIFECYCLE_STATE_NAMESPACE,
    SECURITY_BOUNDARY_STATEMENT,
    IsolationPolicyEnforcer,
    PluginSecurityBoundaryError,
    ScopedPluginContext,
    ScopedPluginStoreFacade,
)

STATE_NAMESPACE = RESERVED_LIFECYCLE_STATE_NAMESPACE
CONFIG_NAMESPACE = RESERVED_LIFECYCLE_CONFIG_NAMESPACE


@dataclass
class PluginInvocationResult:
    """标准化插件调用结果（异常被结构化捕获，永不拖垮核心运行时）。"""

    plugin_name: str
    kind: PluginKind
    success: bool
    value: Any = None
    error: str | None = None
    error_code: str | None = None
    timed_out: bool = False
    elapsed_ms: float = 0.0
    logs: list[str] = field(default_factory=list)


@dataclass
class RegisteredExtension:
    manifest: PluginManifest
    handler: Any
    enabled: bool = True
    health: PluginHealthStatus = field(default_factory=PluginHealthStatus)
    config: dict[str, Any] = field(default_factory=dict)


SubprocessRunnerCallable = Callable[
    [PluginManifest, ScopedPluginContext, dict[str, Any]], Awaitable[Any]
]


def build_default_subprocess_runner() -> SubprocessRunnerCallable:
    """构建默认子进程运行器，直接桥接既有 tg_signer.core.plugin_host.PluginProcessHost。"""

    async def _run_via_plugin_host(
        manifest: PluginManifest,
        ctx: ScopedPluginContext,
        params: dict[str, Any],
    ) -> Any:
        host_cls = _plugin_host_mod.PluginProcessHost
        raw_ctx = params.get("_plugin_context")
        trigger_type = str(params.get("_trigger_type") or "plugin_manager")
        if raw_ctx is None:
            public_params = {
                k: v for k, v in params.items() if not str(k).startswith("_")
            }
            raw_ctx = PluginContext(
                app=None,
                chat_id=0,
                message=None,
                params=public_params,
                plugin_name=manifest.name,
                identity=PluginExecutionIdentity(
                    account_id=ctx.account_id or "",
                    chat_id=0,
                ),
            )
        host = host_cls(
            plugin_name=manifest.name,
            ctx=raw_ctx,
            timeout=manifest.timeout_seconds,
            trigger_type=trigger_type,
        )
        return await host.execute()

    return _run_via_plugin_host


class ExtensionRegistry:
    """统一管理标准扩展插件，并与既有 PluginRegistry 双向同步。"""

    def __init__(self) -> None:
        self._extensions: dict[str, RegisteredExtension] = {}

    def register(
        self,
        manifest: PluginManifest,
        handler: Any,
        *,
        enabled: bool = True,
        config: dict[str, Any] | None = None,
    ) -> RegisteredExtension:
        ok, err = manifest.compatibility.check()
        if not ok:
            raise ValueError(f"插件 '{manifest.name}' 兼容性检查失败: {err}")

        health = PluginHealthStatus()
        if not enabled:
            health.mark_disabled()

        entry = RegisteredExtension(
            manifest=manifest,
            handler=handler,
            enabled=enabled,
            health=health,
            config=dict(config or {}),
        )
        self._extensions[manifest.name] = entry
        return entry

    def unregister(self, name: str) -> bool:
        return self._extensions.pop(name, None) is not None

    def get(self, name: str) -> RegisteredExtension | None:
        return self._extensions.get(name)

    def list_all(
        self,
        *,
        kind: PluginKind | None = None,
        capability: str | None = None,
        enabled_only: bool = False,
    ) -> list[RegisteredExtension]:
        items = list(self._extensions.values())
        if kind is not None:
            items = [e for e in items if e.manifest.kind == kind]
        if capability is not None:
            items = [e for e in items if capability in e.manifest.capabilities]
        if enabled_only:
            items = [e for e in items if e.enabled]
        items.sort(key=lambda e: e.manifest.name)
        return items

    def sync_plugin_from_legacy(self, name: str) -> RegisteredExtension | None:
        """按名称将既有 PluginRegistry 中的单个插件同步至本注册表。"""
        meta = PluginRegistry.get(name)
        if meta is None:
            return None
        existing = self._extensions.get(name)
        manifest = PluginManifest.from_plugin_meta(meta)
        enabled = PluginRegistry.is_enabled(name)
        if existing is not None:
            existing.manifest = manifest
            existing.handler = meta.handler
            existing.enabled = enabled
            if enabled:
                existing.health.mark_enabled()
            else:
                existing.health.mark_disabled()
            return existing
        return self.register(manifest, meta.handler, enabled=enabled)

    def sync_from_legacy_registry(self) -> int:
        """从现有 tg_signer.core.plugins.PluginRegistry 全量同步导入已注册的兼容插件。"""
        imported = 0
        for name in list(PluginRegistry.list_plugins().keys()):
            if name in self._extensions:
                continue
            if self.sync_plugin_from_legacy(name) is not None:
                imported += 1
        return imported


class PluginLifecycleManager:
    """插件启停、配置持久化、健康检查与隔离调用统一管理器。"""

    def __init__(
        self,
        registry: ExtensionRegistry | None = None,
        *,
        store: PluginStore | None = None,
        subprocess_runner: SubprocessRunnerCallable | None = None,
    ) -> None:
        self.registry = registry or ExtensionRegistry()
        self.store = store or PluginStore()
        self._subprocess_runner: SubprocessRunnerCallable = (
            subprocess_runner
            if subprocess_runner is not None
            else build_default_subprocess_runner()
        )

    def persist_state(self, name: str, enabled: bool) -> None:
        self.store.set(STATE_NAMESPACE, name, {"enabled": bool(enabled)})

    def load_persisted_enabled(self, name: str, default: bool = True) -> bool:
        raw = self.store.get(STATE_NAMESPACE, name)
        if isinstance(raw, dict) and "enabled" in raw:
            return bool(raw["enabled"])
        return default

    def save_plugin_config(self, name: str, config: dict[str, Any]) -> None:
        entry = self.registry.get(name)
        if entry is None:
            raise KeyError(f"插件 '{name}' 未注册")
        entry.config = dict(config)
        self.store.set(CONFIG_NAMESPACE, name, entry.config)

    def load_plugin_config(self, name: str) -> dict[str, Any]:
        raw = self.store.get(CONFIG_NAMESPACE, name)
        if isinstance(raw, dict):
            entry = self.registry.get(name)
            if entry is not None:
                entry.config = dict(raw)
            return dict(raw)
        entry = self.registry.get(name)
        return dict(entry.config) if entry is not None else {}

    def sync_legacy_enabled_state(self, name: str, *, enabled: bool) -> None:
        """供既有 PluginRegistry.set_disabled 同步启停状态到新管理器。"""
        entry = self.registry.get(name) or self.registry.sync_plugin_from_legacy(name)
        if entry is not None:
            entry.enabled = bool(enabled)
            if enabled:
                entry.health.mark_enabled()
            else:
                entry.health.mark_disabled()

    def validate_legacy_execution(
        self, name: str, *, actual_execution_mode: str | None = None
    ) -> str | None:
        """供既有运行时在执行前同步 Manifest 并校验不可信来源隔离策略。

        - 若调用方已明确按 subprocess 执行（如 SubprocessPluginAdapter），不因元数据推断误拦；
        - 仅对明确判定为 UNTRUSTED_COMMUNITY 且试图以 in_process 运行的插件强制拒绝；
        - BUILTIN_TRUSTED / LOCAL_TRUSTED 保持既有执行语义默认放行。
        """
        entry = self.registry.sync_plugin_from_legacy(name) or self.registry.get(name)
        if entry is None:
            return None
        if actual_execution_mode == "subprocess":
            return "subprocess"
        if entry.manifest.trust_level == PluginTrustLevel.UNTRUSTED_COMMUNITY:
            return IsolationPolicyEnforcer.validate_execution_mode(entry.manifest)
        return entry.manifest.isolation_mode

    def record_legacy_execution_outcome(
        self, name: str, *, success: bool, error: str | None = None
    ) -> None:
        """同步记录既有运行时执行结果到统一插件健康状态。"""
        entry = self.registry.get(name) or self.registry.sync_plugin_from_legacy(name)
        if entry is None:
            return
        if success:
            entry.health.record_success()
        else:
            entry.health.record_failure(error or "plugin execution failed")

    async def _run_hook(
        self, handler: Any, hook_name: str, ctx: ScopedPluginContext | None = None
    ) -> None:
        hook = getattr(handler, hook_name, None)
        if not callable(hook):
            return
        sig = inspect.signature(hook)
        res = hook(ctx) if len(sig.parameters) >= 1 else hook()
        if inspect.isawaitable(res):
            await res

    async def enable(self, name: str) -> bool:
        entry = self.registry.get(name) or self.registry.sync_plugin_from_legacy(name)
        if entry is None:
            return False
        entry.enabled = True
        entry.health.mark_enabled()
        self.persist_state(name, True)
        if PluginRegistry.get(name) is not None:
            PluginRegistry.set_disabled(name, disabled=False)
        ctx = ScopedPluginContext.create(
            plugin_name=name,
            account_id=None,
            permissions=entry.manifest.permissions,
            config=entry.config,
        )
        try:
            await self._run_hook(entry.handler, "on_enable", ctx)
        except Exception as exc:
            entry.health.record_failure(f"on_enable failed: {exc}")
        return True

    async def disable(self, name: str) -> bool:
        entry = self.registry.get(name) or self.registry.sync_plugin_from_legacy(name)
        if entry is None:
            return False
        entry.enabled = False
        entry.health.mark_disabled()
        self.persist_state(name, False)
        if PluginRegistry.get(name) is not None:
            PluginRegistry.set_disabled(name, disabled=True)
        ctx = ScopedPluginContext.create(
            plugin_name=name,
            account_id=None,
            permissions=entry.manifest.permissions,
            config=entry.config,
        )
        try:
            await self._run_hook(entry.handler, "on_disable", ctx)
        except Exception as exc:
            entry.health.record_failure(f"on_disable failed: {exc}")
        return True

    async def check_health(self, name: str) -> PluginHealthStatus | None:
        entry = self.registry.get(name)
        if entry is None:
            return None
        if not entry.enabled:
            entry.health.mark_disabled()
            return entry.health
        hook = getattr(entry.handler, "health_check", None)
        if callable(hook):
            try:
                res = hook()
                if inspect.isawaitable(res):
                    res = await asyncio.wait_for(res, timeout=5.0)
                if res:
                    entry.health.record_success()
                else:
                    entry.health.record_failure("health_check returned False")
            except Exception as exc:
                entry.health.record_failure(f"health_check error: {exc}")
        return entry.health

    def diagnostics_snapshot(self) -> dict[str, Any]:
        plugins = []
        for entry in self.registry.list_all():
            plugins.append(
                {
                    "manifest": entry.manifest.to_dict(),
                    "enabled": entry.enabled,
                    "health": entry.health.to_dict(),
                }
            )
        return {
            "security_boundary": SECURITY_BOUNDARY_STATEMENT,
            "total_plugins": len(plugins),
            "enabled_plugins": sum(1 for p in plugins if p["enabled"]),
            "plugins": plugins,
        }

    async def _dispatch_in_process(
        self,
        entry: RegisteredExtension,
        ctx: ScopedPluginContext,
        params: dict[str, Any],
    ) -> Any:
        handler = entry.handler
        kind = entry.manifest.kind

        if kind == PluginKind.ACTION and hasattr(handler, "execute"):
            res = handler.execute(ctx, params)
        elif kind == PluginKind.TRIGGER and hasattr(handler, "poll_triggers"):
            res = handler.poll_triggers(ctx)
        elif kind == PluginKind.CONDITION and hasattr(handler, "evaluate_condition"):
            res = handler.evaluate_condition(ctx, params)
        elif kind == PluginKind.DECISION_PROVIDER and hasattr(handler, "decide"):
            res = handler.decide(ctx, params)
        elif kind == PluginKind.NOTIFICATION and hasattr(handler, "send_notification"):
            res = handler.send_notification(
                ctx,
                str(params.get("title", "")),
                str(params.get("content", "")),
                dict(params.get("metadata") or {}),
            )
        elif kind == PluginKind.INTEGRATION and hasattr(handler, "handle_event"):
            res = handler.handle_event(
                ctx,
                str(params.get("event_type", "")),
                dict(params.get("payload") or {}),
            )
        elif kind == PluginKind.BOT and hasattr(handler, "handle_command"):
            res = handler.handle_command(
                ctx,
                str(params.get("command", "")),
                list(params.get("args") or []),
            )
        elif callable(handler):
            sig = inspect.signature(handler)
            res = handler(ctx, params) if len(sig.parameters) >= 2 else handler(ctx)
        else:
            raise TypeError(f"插件 '{entry.manifest.name}' 缺少可执行入口")

        if inspect.isawaitable(res):
            return await res
        return res

    async def invoke(
        self,
        name: str,
        *,
        account_id: str | None = None,
        params: dict[str, Any] | None = None,
        timeout_seconds: float | None = None,
        cleanup_callback: Callable[[], Any] | None = None,
    ) -> PluginInvocationResult:
        """受控调用插件：隔离策略校验、命名空间受控存储、超时、取消传播与资源清理。"""
        entry = self.registry.get(name) or self.registry.sync_plugin_from_legacy(name)
        if entry is None:
            return PluginInvocationResult(
                plugin_name=name,
                kind=PluginKind.ACTION,
                success=False,
                error=f"插件 '{name}' 未注册",
                error_code="PLUGIN_NOT_FOUND",
            )

        if not entry.enabled:
            return PluginInvocationResult(
                plugin_name=name,
                kind=entry.manifest.kind,
                success=False,
                error=f"插件 '{name}' 已禁用",
                error_code="PLUGIN_DISABLED",
            )

        started = time.monotonic()
        scoped_storage = (
            ScopedPluginStoreFacade(self.store, plugin_name=name)
            if "storage" in entry.manifest.permissions
            else None
        )
        ctx = ScopedPluginContext.create(
            plugin_name=name,
            account_id=account_id,
            permissions=entry.manifest.permissions,
            config=entry.config,
            storage=scoped_storage,
        )
        call_params = dict(params or {})
        effective_timeout = (
            min(entry.manifest.timeout_seconds, timeout_seconds)
            if timeout_seconds is not None
            else entry.manifest.timeout_seconds
        )

        try:
            mode = IsolationPolicyEnforcer.validate_execution_mode(entry.manifest)
            if mode == "subprocess":
                value = await asyncio.wait_for(
                    self._subprocess_runner(entry.manifest, ctx, call_params),
                    timeout=effective_timeout,
                )
            else:
                value = await asyncio.wait_for(
                    self._dispatch_in_process(entry, ctx, call_params),
                    timeout=effective_timeout,
                )

            elapsed_ms = (time.monotonic() - started) * 1000.0
            entry.health.record_success()
            return PluginInvocationResult(
                plugin_name=name,
                kind=entry.manifest.kind,
                success=True,
                value=value,
                elapsed_ms=elapsed_ms,
                logs=ctx.logs,
            )
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            elapsed_ms = (time.monotonic() - started) * 1000.0
            msg = f"插件 '{name}' 执行超时（>{effective_timeout:.1f}s）"
            entry.health.record_failure(msg)
            return PluginInvocationResult(
                plugin_name=name,
                kind=entry.manifest.kind,
                success=False,
                error=msg,
                error_code="PLUGIN_TIMEOUT",
                timed_out=True,
                elapsed_ms=elapsed_ms,
                logs=ctx.logs,
            )
        except PluginSecurityBoundaryError as exc:
            elapsed_ms = (time.monotonic() - started) * 1000.0
            entry.health.record_failure(str(exc))
            return PluginInvocationResult(
                plugin_name=name,
                kind=entry.manifest.kind,
                success=False,
                error=str(exc),
                error_code=exc.code,
                elapsed_ms=elapsed_ms,
                logs=ctx.logs,
            )
        except Exception as exc:
            # 插件异常被完全隔离，绝不导致核心运行时崩溃
            elapsed_ms = (time.monotonic() - started) * 1000.0
            entry.health.record_failure(f"{type(exc).__name__}: {exc}")
            return PluginInvocationResult(
                plugin_name=name,
                kind=entry.manifest.kind,
                success=False,
                error=f"{type(exc).__name__}: {exc}",
                error_code="PLUGIN_RUNTIME_ERROR",
                elapsed_ms=elapsed_ms,
                logs=ctx.logs,
            )
        finally:
            if cleanup_callback is not None:
                try:
                    cleanup_res = cleanup_callback()
                    if inspect.isawaitable(cleanup_res):
                        await cleanup_res
                except Exception:
                    pass


_DEFAULT_MANAGER_LOCK = threading.RLock()
_DEFAULT_MANAGER: PluginLifecycleManager | None = None


def get_default_plugin_lifecycle_manager() -> PluginLifecycleManager:
    """获取进程级共享的默认 PluginLifecycleManager（与既有 PluginRegistry / PluginProcessHost 双向接入）。"""
    global _DEFAULT_MANAGER
    with _DEFAULT_MANAGER_LOCK:
        if _DEFAULT_MANAGER is None:
            _DEFAULT_MANAGER = PluginLifecycleManager()
        return _DEFAULT_MANAGER


def reset_default_plugin_lifecycle_manager(
    manager: PluginLifecycleManager | None = None,
) -> None:
    """重置默认管理器（供测试注入隔离实例或恢复默认状态）。"""
    global _DEFAULT_MANAGER
    with _DEFAULT_MANAGER_LOCK:
        _DEFAULT_MANAGER = manager
