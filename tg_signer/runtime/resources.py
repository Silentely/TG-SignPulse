from __future__ import annotations

import asyncio
import inspect
import logging
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger("tg_signer.runtime.resources")


@dataclass
class _RegisteredResource:
    name: str
    closer: Callable[[], Any]
    timeout: float


class ResourceManager:
    """Tracks runtime resources and closes them in LIFO order with error isolation."""

    def __init__(self, *, default_timeout: float = 10.0) -> None:
        self._default_timeout = default_timeout
        self._resources: List[_RegisteredResource] = []

    def register(
        self,
        name: str,
        closer: Callable[[], Any],
        *,
        timeout: Optional[float] = None,
    ) -> None:
        """Register or replace a named resource closer."""
        self.unregister(name)
        self._resources.append(
            _RegisteredResource(
                name=name,
                closer=closer,
                timeout=timeout if timeout is not None else self._default_timeout,
            )
        )

    def unregister(self, name: str) -> bool:
        before = len(self._resources)
        self._resources = [r for r in self._resources if r.name != name]
        return len(self._resources) != before

    def registered_names(self) -> List[str]:
        return [r.name for r in self._resources]

    async def close_all(self) -> Dict[str, str]:
        """Close all registered resources in reverse (LIFO) registration order.

        Returns a mapping of resource name -> 'ok' or error summary.
        Never raises so one failing closer cannot block remaining cleanups.
        """
        results: Dict[str, str] = {}
        items = list(reversed(self._resources))
        self._resources.clear()

        for item in items:
            try:
                outcome = item.closer()
                if inspect.isawaitable(outcome):
                    await asyncio.wait_for(outcome, timeout=item.timeout)
                results[item.name] = "ok"
            except asyncio.TimeoutError:
                msg = f"timeout after {item.timeout:.1f}s"
                logger.warning("Closing resource '%s' %s", item.name, msg)
                results[item.name] = msg
            except Exception as exc:
                logger.exception("Closing resource '%s' failed", item.name)
                results[item.name] = f"error: {exc}"
        return results
