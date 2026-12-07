"""插件安全边界、受控上下文与受信任/不可信隔离策略强制器。

安全边界如实声明（重要）：
- Python 主进程内的接口封装（ScopedPluginContext）仅用于「受信任内置/本地插件」的最小权限约束，
  **不能**被视为针对恶意不可信代码的安全沙箱（同进程 Python 代码理论上可通过模块/内存反射绕过）。
- 对于「不可信社区插件（UNTRUSTED_COMMUNITY）」，本模块强制要求通过独立子进程（subprocess，
  搭配环境变量密钥剥离与进程树强杀）执行；如需更强 OS 级防逃逸能力（seccomp/只读根文件系统/
  无网络命名空间/独立容器），须在部署层或由主人拍板后叠加系统级沙箱。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, FrozenSet

from tg_signer.core.plugins import PluginPermissionDeniedError, normalize_permissions
from tg_signer.plugins.manifest import PluginManifest, PluginTrustLevel

# 安全边界事实声明常量（可供诊断接口与文档直接引用）
SECURITY_BOUNDARY_STATEMENT: str = (
    "in_process context restriction is NOT a security sandbox; "
    "untrusted_community plugins MUST execute in isolated subprocess workers "
    "with sanitized environment variables and least-privilege account scoping."
)


class PluginSecurityBoundaryError(PluginPermissionDeniedError):
    """插件越权访问或违反隔离策略。"""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class IsolationPolicyEnforcer:
    """强制校验插件信任级别与隔离模式是否匹配。"""

    @staticmethod
    def validate_execution_mode(manifest: PluginManifest) -> str:
        """返回最终允许的执行模式；不可信社区插件严禁 in_process 运行。"""
        if manifest.trust_level == PluginTrustLevel.UNTRUSTED_COMMUNITY:
            if manifest.isolation_mode != "subprocess":
                raise PluginSecurityBoundaryError(
                    "UNTRUSTED_IN_PROCESS_FORBIDDEN",
                    f"不可信社区插件 '{manifest.name}' 禁止以 in_process 模式运行，必须使用 subprocess 隔离",
                )
            return "subprocess"
        return manifest.isolation_mode


@dataclass
class ScopedPluginContext:
    """受控插件执行上下文：按账号与权限最小化隔离，严禁访问无关账号凭据。"""

    plugin_name: str
    account_id: str | None
    granted_permissions: FrozenSet[str]
    config: dict[str, Any] = field(default_factory=dict)
    _account_bindings: dict[str, Any] = field(default_factory=dict, repr=False)
    _storage: Any = field(default=None, repr=False)
    _logs: list[str] = field(default_factory=list)

    @classmethod
    def create(
        cls,
        *,
        plugin_name: str,
        account_id: str | None,
        permissions: list[str] | tuple[str, ...] | set[str],
        config: dict[str, Any] | None = None,
        storage: Any = None,
    ) -> ScopedPluginContext:
        return cls(
            plugin_name=plugin_name,
            account_id=account_id,
            granted_permissions=frozenset(normalize_permissions(permissions)),
            config=dict(config or {}),
            _storage=storage,
        )

    def require_permission(self, permission: str) -> None:
        canon = next(iter(normalize_permissions([permission])), permission)
        if canon not in self.granted_permissions:
            raise PluginSecurityBoundaryError(
                "PERMISSION_NOT_GRANTED",
                f"插件 '{self.plugin_name}' 未获得权限 '{canon}'",
            )

    def assert_account_scope(self, target_account_id: str) -> None:
        """强制禁止插件访问非当前绑定账号的会话或凭据。"""
        if not self.account_id:
            raise PluginSecurityBoundaryError(
                "ACCOUNT_CONTEXT_MISSING",
                f"插件 '{self.plugin_name}' 当前未绑定任何账号上下文，禁止访问账号 '{target_account_id}'",
            )
        if target_account_id != self.account_id:
            raise PluginSecurityBoundaryError(
                "CROSS_ACCOUNT_ACCESS_DENIED",
                f"插件 '{self.plugin_name}' 仅绑定账号 '{self.account_id}'，禁止跨账号访问 '{target_account_id}'",
            )

    def get_secret(self, *_args: Any, **_kwargs: Any) -> Any:
        """显式阻断插件直接读取全局凭据或无关账号密钥。"""
        raise PluginSecurityBoundaryError(
            "CREDENTIAL_ACCESS_FORBIDDEN",
            f"插件 '{self.plugin_name}' 不允许直接读取系统或账号敏感凭据",
        )

    def log(self, message: str) -> None:
        self._logs.append(str(message))

    @property
    def logs(self) -> list[str]:
        return list(self._logs)

    @property
    def storage(self) -> Any:
        self.require_permission("storage")
        return self._storage
