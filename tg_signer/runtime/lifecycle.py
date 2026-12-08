from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, Optional

from tg_signer.runtime.diagnostics import RuntimeDiagnostics
from tg_signer.runtime.errors import ErrorClassifier
from tg_signer.runtime.execution import RunManager
from tg_signer.runtime.resources import ResourceManager
from tg_signer.runtime.settings import RuntimeSettingsProvider
from tg_signer.runtime.supervisor import TaskSupervisor


class LifecycleState(str, Enum):
    CREATED = "created"
    STARTING = "starting"
    RUNNING = "running"
    DEGRADED = "degraded"
    STANDBY = "standby"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED = "failed"


@dataclass
class ComponentHealth:
    name: str
    status: str
    detail: str = ""
    updated_at: float = field(default_factory=time.time)


class RuntimeLifecycle:
    """Coordinates runtime startup/shutdown state and component health reporting."""

    def __init__(
        self,
        *,
        supervisor: TaskSupervisor,
        resources: ResourceManager,
        run_manager: RunManager,
    ) -> None:
        self._supervisor = supervisor
        self._resources = resources
        self._run_manager = run_manager
        self._state = LifecycleState.CREATED
        self._components: Dict[str, ComponentHealth] = {}
        self._started_at: Optional[float] = None

    @property
    def state(self) -> LifecycleState:
        return self._state

    def mark_starting(self) -> None:
        self._state = LifecycleState.STARTING
        self._started_at = time.time()

    def mark_running(self) -> None:
        self._state = LifecycleState.RUNNING

    def mark_degraded(self) -> None:
        self._state = LifecycleState.DEGRADED

    def mark_standby(self) -> None:
        self._state = LifecycleState.STANDBY

    def mark_failed(self) -> None:
        self._state = LifecycleState.FAILED

    def set_component_health(self, name: str, status: str, *, detail: str = "") -> None:
        self._components[name] = ComponentHealth(
            name=name, status=status, detail=detail
        )

    def health_snapshot(self) -> Dict[str, Any]:
        return {
            "state": self._state.value,
            "started_at": self._started_at,
            "components": {
                name: {
                    "status": comp.status,
                    "detail": comp.detail,
                    "updated_at": comp.updated_at,
                }
                for name, comp in self._components.items()
            },
            "supervised_tasks": self._supervisor.active_count(),
            "active_runs": len(self._run_manager.active_runs()),
            "registered_resources": self._resources.registered_names(),
        }

    async def shutdown(self, *, task_timeout: float = 10.0) -> Dict[str, Any]:
        self._state = LifecycleState.STOPPING
        supervisor_result = await self._supervisor.shutdown(timeout=task_timeout)
        resource_results = await self._resources.close_all()
        self._state = LifecycleState.STOPPED
        return {
            "supervisor": supervisor_result,
            "resources": resource_results,
        }


class RuntimeContext:
    """Unified container for Automation Runtime Foundation components."""

    def __init__(
        self,
        *,
        settings: Optional[RuntimeSettingsProvider] = None,
        error_classifier: Optional[ErrorClassifier] = None,
        supervisor: Optional[TaskSupervisor] = None,
        resources: Optional[ResourceManager] = None,
        run_manager: Optional[RunManager] = None,
    ) -> None:
        self.telemetry = RuntimeDiagnostics()
        self.settings = settings or RuntimeSettingsProvider()
        self.error_classifier = error_classifier or ErrorClassifier()
        self.supervisor = supervisor or TaskSupervisor(name="runtime")
        self.resources = resources or ResourceManager()
        self.run_manager = run_manager or RunManager()
        self.lifecycle = RuntimeLifecycle(
            supervisor=self.supervisor,
            resources=self.resources,
            run_manager=self.run_manager,
        )

    def diagnostics(self) -> Dict[str, Any]:
        return {
            "lifecycle": self.lifecycle.health_snapshot(),
            "runs": self.run_manager.snapshot(),
            "tasks": self.supervisor.snapshot(),
        }


_GLOBAL_RUNTIME_CONTEXT: Optional[RuntimeContext] = None


def get_runtime_context() -> RuntimeContext:
    global _GLOBAL_RUNTIME_CONTEXT
    if _GLOBAL_RUNTIME_CONTEXT is None:
        _GLOBAL_RUNTIME_CONTEXT = RuntimeContext()
    return _GLOBAL_RUNTIME_CONTEXT


def reset_runtime_context() -> RuntimeContext:
    global _GLOBAL_RUNTIME_CONTEXT
    _GLOBAL_RUNTIME_CONTEXT = RuntimeContext()
    return _GLOBAL_RUNTIME_CONTEXT
