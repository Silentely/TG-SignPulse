"""TG-SignPulse 标准化插件与扩展架构。"""

from __future__ import annotations

from tg_signer.plugins.interfaces import (
    ActionPlugin,
    BotPlugin,
    ConditionPlugin,
    DecisionProviderPlugin,
    IntegrationPlugin,
    NotificationPlugin,
    PluginLifecycleHooks,
    TriggerPlugin,
)
from tg_signer.plugins.manager import (
    ExtensionRegistry,
    PluginInvocationResult,
    PluginLifecycleManager,
    RegisteredExtension,
    build_default_subprocess_runner,
    get_default_plugin_lifecycle_manager,
    reset_default_plugin_lifecycle_manager,
)
from tg_signer.plugins.manifest import (
    PluginCompatibilityPolicy,
    PluginHealthStatus,
    PluginKind,
    PluginManifest,
    PluginTrustLevel,
)
from tg_signer.plugins.security import (
    SECURITY_BOUNDARY_STATEMENT,
    IsolationPolicyEnforcer,
    PluginSecurityBoundaryError,
    ScopedPluginContext,
    ScopedPluginStoreFacade,
)

__all__ = [
    "ActionPlugin",
    "BotPlugin",
    "ConditionPlugin",
    "DecisionProviderPlugin",
    "ExtensionRegistry",
    "IntegrationPlugin",
    "IsolationPolicyEnforcer",
    "NotificationPlugin",
    "PluginCompatibilityPolicy",
    "PluginHealthStatus",
    "PluginInvocationResult",
    "PluginKind",
    "PluginLifecycleHooks",
    "PluginLifecycleManager",
    "PluginManifest",
    "PluginSecurityBoundaryError",
    "PluginTrustLevel",
    "RegisteredExtension",
    "SECURITY_BOUNDARY_STATEMENT",
    "ScopedPluginContext",
    "ScopedPluginStoreFacade",
    "TriggerPlugin",
    "build_default_subprocess_runner",
    "get_default_plugin_lifecycle_manager",
    "reset_default_plugin_lifecycle_manager",
]
