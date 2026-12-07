"""标准化插件扩展注册表（ExtensionRegistry）与受控生命周期管理器（PluginLifecycleManager）。

特性：
- 桥接既有 tg_signer.core.plugins.PluginRegistry（保留现有插件 100% 兼容）；
- 统一管理 7 类标准化扩展（Action / Trigger / Condition / DecisionProvider / Notification / Integration / Bot）；
- 支持插件独立启停与配置/状态持久化（复用 PluginStore SQLite WAL）；
- 受控调用：超时控制、取消传播、异常隔离（插件崩溃绝不影响核心运行时）与资源清理；
- 强制校验受信任/不可信隔离边界。
"""

from __future__ import annotations

import asyncio
import inspect
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from tg_signer.core.plugin_storage import PluginStore
from tg_signer.core.plugins import PluginRegistry
from tg_signer.plugins.manifest import (
    PluginHealthStatus,
    PluginKind,
    PluginManifest,
)
from tg_signer.plugins.security import (
    SECURITY_BOUNDARY_STATEMENT,
    IsolationPolicyEnforcer,
    PluginSecurityBoundaryError,
    ScopedPluginContext,
)

STATE_NAMESPACE = "_plugin_lifecycle_state"
CONFIG_NAMESPACE = "_plugin_lifecycle_config"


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


class ExtensionRegistry:
    """统一管理标准扩展插件，并可同步桥接既有 PluginRegistry 中的传统动作插件。"""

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

    def sync_from_legacy_registry(self) -> int:
        """从现有 tg_signer.core.plugins.PluginRegistry 同步导入已注册的兼容插件。"""
        imported = 0
        for meta in PluginRegistry.list_plugins().values():
            if meta.name in self._extensions:
                continue
            manifest = PluginManifest.from_plugin_meta(meta)
            self.register(manifest, meta.handler, enabled=bool(meta.enabled))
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
        self._subprocess_runner = subprocess_runner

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
        entry = self.registry.get(name)
        if entry is None:
            return False
        entry.enabled = True
        entry.health.mark_enabled()
        self.persist_state(name, True)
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
        entry = self.registry.get(name)
        if entry is None:
            return False
        entry.enabled = False
        entry.health.mark_disabled()
        self.persist_state(name, False)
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
        """受控调用插件：隔离策略校验、超时、取消传播、异常隔离与资源清理。"""
        entry = self.registry.get(name)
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
        ctx = ScopedPluginContext.create(
            plugin_name=name,
            account_id=account_id,
            permissions=entry.manifest.permissions,
            config=entry.config,
            storage=self.store if "storage" in entry.manifest.permissions else None,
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
                if self._subprocess_runner is None:
                    raise PluginSecurityBoundaryError(
                        "SUBPROCESS_RUNNER_REQUIRED",
                        f"插件 '{name}' 要求 subprocess 隔离执行，但未配置 subprocess_runner",
                    )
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
