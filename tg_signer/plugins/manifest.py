"""标准化插件清单（PluginManifest）、能力声明、兼容性策略与健康状态。

无缝兼容现有 tg_signer.core.plugins.PluginMeta 与 plugin.json，不要求改造既有插件。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from tg_signer.core.plugins import (
    PluginMeta,
    PluginRegistry,
    normalize_permissions_list,
    validate_plugin_compatibility,
)


class PluginKind(str, Enum):
    """统一的 7 类标准化扩展类型。"""

    ACTION = "action"
    TRIGGER = "trigger"
    CONDITION = "condition"
    DECISION_PROVIDER = "decision_provider"
    NOTIFICATION = "notification"
    INTEGRATION = "integration"
    BOT = "bot"


class PluginTrustLevel(str, Enum):
    """插件信任边界分级。"""

    BUILTIN_TRUSTED = "builtin_trusted"
    LOCAL_TRUSTED = "local_trusted"
    UNTRUSTED_COMMUNITY = "untrusted_community"


HealthState = Literal["healthy", "degraded", "unhealthy", "disabled"]


@dataclass(frozen=True)
class PluginCompatibilityPolicy:
    """插件 API 与主程序版本兼容性策略。"""

    plugin_api_version: str | None = "2.0"
    min_app_version: str | None = None
    max_app_version: str | None = None
    legacy_context_compatible: bool = True

    def check(self) -> tuple[bool, str]:
        try:
            validate_plugin_compatibility(
                plugin_api=self.plugin_api_version,
                min_app_version=self.min_app_version,
            )
            return True, ""
        except Exception as exc:
            return False, str(exc)


@dataclass
class PluginHealthStatus:
    """插件实时健康状态与失败统计。"""

    state: HealthState = "healthy"
    consecutive_failures: int = 0
    total_invocations: int = 0
    total_failures: int = 0
    last_error: str | None = None
    last_check_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    def record_success(self) -> None:
        self.total_invocations += 1
        self.consecutive_failures = 0
        self.last_error = None
        if self.state != "disabled":
            self.state = "healthy"
        self.last_check_at = datetime.now(timezone.utc).isoformat()

    def record_failure(self, error: str, *, unhealthy_threshold: int = 3) -> None:
        self.total_invocations += 1
        self.total_failures += 1
        self.consecutive_failures += 1
        self.last_error = error
        if self.state != "disabled":
            self.state = (
                "unhealthy"
                if self.consecutive_failures >= max(1, unhealthy_threshold)
                else "degraded"
            )
        self.last_check_at = datetime.now(timezone.utc).isoformat()

    def mark_disabled(self) -> None:
        self.state = "disabled"
        self.last_check_at = datetime.now(timezone.utc).isoformat()

    def mark_enabled(self) -> None:
        if self.state == "disabled":
            self.state = "healthy" if self.consecutive_failures == 0 else "degraded"
        self.last_check_at = datetime.now(timezone.utc).isoformat()

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "consecutive_failures": self.consecutive_failures,
            "total_invocations": self.total_invocations,
            "total_failures": self.total_failures,
            "last_error": self.last_error,
            "last_check_at": self.last_check_at,
        }


@dataclass(frozen=True)
class PluginManifest:
    """标准化插件 Manifest。"""

    name: str
    version: str = "1.0.0"
    kind: PluginKind = PluginKind.ACTION
    api_version: str = "2.0"
    description: str = ""
    author: str = ""
    capabilities: tuple[str, ...] = ()
    config_schema: tuple[dict[str, Any], ...] = ()
    permissions: tuple[str, ...] = ()
    timeout_seconds: float = 30.0
    trust_level: PluginTrustLevel = PluginTrustLevel.LOCAL_TRUSTED
    isolation_mode: Literal["subprocess", "in_process"] = "subprocess"
    compatibility: PluginCompatibilityPolicy = field(
        default_factory=PluginCompatibilityPolicy
    )
    lifecycle_hooks: tuple[str, ...] = ()
    source_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "kind": self.kind.value,
            "api_version": self.api_version,
            "description": self.description,
            "author": self.author,
            "capabilities": list(self.capabilities),
            "config_schema": [dict(item) for item in self.config_schema],
            "permissions": list(self.permissions),
            "timeout_seconds": self.timeout_seconds,
            "trust_level": self.trust_level.value,
            "isolation_mode": self.isolation_mode,
            "compatibility": {
                "plugin_api_version": self.compatibility.plugin_api_version,
                "min_app_version": self.compatibility.min_app_version,
                "max_app_version": self.compatibility.max_app_version,
                "legacy_context_compatible": self.compatibility.legacy_context_compatible,
            },
            "lifecycle_hooks": list(self.lifecycle_hooks),
            "source_path": self.source_path,
        }

    @classmethod
    def from_plugin_meta(
        cls,
        meta: PluginMeta,
        *,
        kind: PluginKind | None = None,
        trust_level: PluginTrustLevel | None = None,
        timeout_seconds: float = 30.0,
    ) -> PluginManifest:
        """从现有 PluginMeta 构造标准 Manifest，保持现有插件 100% 向后兼容。"""
        resolved_kind = kind or (
            PluginKind.DECISION_PROVIDER
            if meta.output_contract == "reply_classification"
            else PluginKind.ACTION
        )
        resolved_trust = trust_level
        if resolved_trust is None:
            if meta.builtin:
                resolved_trust = PluginTrustLevel.BUILTIN_TRUSTED
            elif PluginRegistry.is_community_plugin_source(meta.source_path):
                resolved_trust = PluginTrustLevel.UNTRUSTED_COMMUNITY
            else:
                resolved_trust = PluginTrustLevel.LOCAL_TRUSTED
        norm_perms = tuple(normalize_permissions_list(meta.permissions or ()))
        api_ver = str(
            meta.plugin_api or ("2.0" if meta.context_version >= 2 else "1.0")
        )
        return cls(
            name=meta.name,
            version=meta.version or "1.0.0",
            kind=resolved_kind,
            api_version=api_ver,
            description=meta.description or "",
            author=meta.author or "",
            capabilities=(resolved_kind.value,),
            config_schema=tuple(meta.params_schema or ()),
            permissions=norm_perms,
            timeout_seconds=max(1.0, float(timeout_seconds)),
            trust_level=resolved_trust,
            isolation_mode=meta.isolation_mode,
            compatibility=PluginCompatibilityPolicy(
                plugin_api_version=meta.plugin_api,
                min_app_version=meta.min_app_version,
                legacy_context_compatible=True,
            ),
            source_path=meta.source_path,
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PluginManifest:
        name = str(data.get("name") or "").strip()
        if not name:
            raise ValueError("PluginManifest 缺少必需字段 'name'")
        raw_kind = str(data.get("kind") or PluginKind.ACTION.value).strip().lower()
        try:
            kind = PluginKind(raw_kind)
        except ValueError as exc:
            raise ValueError(f"不支持的插件类型 kind='{raw_kind}'") from exc

        raw_trust = (
            str(data.get("trust_level") or PluginTrustLevel.UNTRUSTED_COMMUNITY.value)
            .strip()
            .lower()
        )
        try:
            trust = PluginTrustLevel(raw_trust)
        except ValueError as exc:
            raise ValueError(f"不支持的信任级别 trust_level='{raw_trust}'") from exc

        raw_iso = str(data.get("isolation_mode") or "subprocess").strip().lower()
        iso: Literal["subprocess", "in_process"] = (
            "in_process" if raw_iso == "in_process" else "subprocess"
        )
        api_ver = str(data.get("api_version") or data.get("plugin_api") or "2.0")
        compat_raw = data.get("compatibility") or {}
        compat = PluginCompatibilityPolicy(
            plugin_api_version=str(compat_raw.get("plugin_api_version") or api_ver),
            min_app_version=compat_raw.get("min_app_version")
            or data.get("min_app_version"),
            max_app_version=compat_raw.get("max_app_version"),
            legacy_context_compatible=bool(
                compat_raw.get("legacy_context_compatible", True)
            ),
        )
        return cls(
            name=name,
            version=str(data.get("version") or "1.0.0"),
            kind=kind,
            api_version=api_ver,
            description=str(data.get("description") or ""),
            author=str(data.get("author") or ""),
            capabilities=tuple(str(c) for c in (data.get("capabilities") or ())),
            config_schema=tuple(
                dict(item)
                for item in (data.get("config_schema") or ())
                if isinstance(item, dict)
            ),
            permissions=tuple(
                normalize_permissions_list(data.get("permissions") or ())
            ),
            timeout_seconds=max(1.0, float(data.get("timeout_seconds") or 30.0)),
            trust_level=trust,
            isolation_mode=iso,
            compatibility=compat,
            lifecycle_hooks=tuple(str(h) for h in (data.get("lifecycle_hooks") or ())),
            source_path=data.get("source_path"),
        )
