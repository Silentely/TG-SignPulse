"""标准化插件扩展协议（7 类统一接口 + 生命周期钩子）。"""

from __future__ import annotations

from typing import Any, Awaitable, Protocol, runtime_checkable


@runtime_checkable
class PluginLifecycleHooks(Protocol):
    """插件标准生命周期钩子（均为可选实现）。"""

    async def on_load(self, ctx: Any) -> None: ...
    async def on_enable(self, ctx: Any) -> None: ...
    async def on_disable(self, ctx: Any) -> None: ...
    async def on_unload(self, ctx: Any) -> None: ...
    async def health_check(self) -> bool: ...


@runtime_checkable
class ActionPlugin(Protocol):
    """动作扩展插件（如自定义签到步骤）。"""

    async def execute(self, ctx: Any, params: dict[str, Any]) -> Any: ...


@runtime_checkable
class TriggerPlugin(Protocol):
    """触发器扩展插件（产出任务触发事件）。"""

    async def poll_triggers(self, ctx: Any) -> list[dict[str, Any]]: ...


@runtime_checkable
class ConditionPlugin(Protocol):
    """条件求值扩展插件（用于工作流分支判断）。"""

    async def evaluate_condition(self, ctx: Any, state: dict[str, Any]) -> bool: ...


@runtime_checkable
class DecisionProviderPlugin(Protocol):
    """决策提供者扩展插件（可接入自定义评分或分类器）。"""

    async def decide(self, ctx: Any, request: dict[str, Any]) -> dict[str, Any]: ...


@runtime_checkable
class NotificationPlugin(Protocol):
    """通知渠道扩展插件。"""

    async def send_notification(
        self, ctx: Any, title: str, content: str, metadata: dict[str, Any]
    ) -> bool: ...


@runtime_checkable
class IntegrationPlugin(Protocol):
    """外部系统集成插件（Webhook / 第三方同步等）。"""

    async def handle_event(
        self, ctx: Any, event_type: str, payload: dict[str, Any]
    ) -> Any: ...


@runtime_checkable
class BotPlugin(Protocol):
    """ChatOps / Bot 命令扩展插件。"""

    async def handle_command(self, ctx: Any, command: str, args: list[str]) -> str: ...


PluginHandlerCallable = Awaitable[Any] | Any
