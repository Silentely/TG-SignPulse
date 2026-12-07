"""Unified Leader/Worker scheduler coordination boundary (Phase 5b).

Wraps the existing single-instance file lock (``backend/scheduler/instance_lock.py``)
behind a clean ``SchedulerCoordinator`` protocol, while reserving a clear
extension boundary for future PostgreSQL advisory-lock multi-worker mode without
implementing distributed consensus in Phase 5.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from backend.scheduler import instance_lock


class SchedulerRole(str, Enum):
    LEADER = "leader"
    STANDBY = "standby"
    DISABLED = "disabled"


@dataclass(frozen=True)
class CoordinatorHealth:
    backend: str
    role: SchedulerRole
    lock_held: bool
    pid: int


class SchedulerCoordinator(Protocol):
    """Unified coordination contract for scheduler leader election."""

    def acquire_leadership(self) -> bool: ...

    def release_leadership(self) -> None: ...

    def is_leader(self) -> bool: ...

    def health(self) -> CoordinatorHealth: ...


class LocalFileSchedulerCoordinator:
    """Default single-instance coordinator backed by ``instance_lock.py`` file lock."""

    backend_name = "local_file_lock"

    def acquire_leadership(self) -> bool:
        return bool(instance_lock.try_acquire_scheduler_lock())

    def release_leadership(self) -> None:
        instance_lock.release_scheduler_lock()

    def is_leader(self) -> bool:
        return bool(instance_lock.has_scheduler_lock())

    def health(self) -> CoordinatorHealth:
        held = self.is_leader()
        lock_disabled = os.getenv("APP_SCHEDULER_LOCK", "1").strip() in {
            "0",
            "false",
            "False",
            "no",
        }
        if lock_disabled and held:
            role = SchedulerRole.DISABLED
        elif held:
            role = SchedulerRole.LEADER
        else:
            role = SchedulerRole.STANDBY
        return CoordinatorHealth(
            backend=self.backend_name,
            role=role,
            lock_held=held,
            pid=os.getpid(),
        )


class PostgresAdvisoryCoordinatorBoundary:
    """Reserved extension boundary for future PostgreSQL multi-worker deployments.

    Intentionally not implemented in Phase 5 (single-instance SQLite remains default).
    """

    backend_name = "postgres_advisory_lock"

    def acquire_leadership(self) -> bool:
        raise NotImplementedError(
            "PostgreSQL multi-worker advisory lock coordinator is reserved for a future phase"
        )

    def release_leadership(self) -> None:
        raise NotImplementedError(
            "PostgreSQL multi-worker advisory lock coordinator is reserved for a future phase"
        )

    def is_leader(self) -> bool:
        return False

    def health(self) -> CoordinatorHealth:
        return CoordinatorHealth(
            backend=self.backend_name,
            role=SchedulerRole.STANDBY,
            lock_held=False,
            pid=os.getpid(),
        )
