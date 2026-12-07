from __future__ import annotations

import os
from typing import Any, Callable, Dict, Mapping, Optional


class RuntimeSettingsProvider:
    """Layered runtime settings lookup decoupled from storage and web frameworks.

    Precedence:
    1. Explicit runtime overrides (`set_override`)
    2. Registered dynamic loader callback (e.g. backend global settings)
    3. Process environment variables (optional `env_key`)
    4. Caller-provided default
    """

    def __init__(
        self,
        *,
        loader: Optional[Callable[[], Mapping[str, Any]]] = None,
        defaults: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self._loader = loader
        self._defaults: Dict[str, Any] = dict(defaults or {})
        self._overrides: Dict[str, Any] = {}

    def set_loader(self, loader: Optional[Callable[[], Mapping[str, Any]]]) -> None:
        self._loader = loader

    def set_override(self, key: str, value: Any) -> None:
        self._overrides[key] = value

    def clear_override(self, key: str) -> None:
        self._overrides.pop(key, None)

    def clear_overrides(self) -> None:
        self._overrides.clear()

    def get(
        self,
        key: str,
        default: Any = None,
        *,
        env_key: Optional[str] = None,
    ) -> Any:
        if key in self._overrides:
            return self._overrides[key]
        if self._loader is not None:
            loaded = self._loader()
            if loaded is not None and key in loaded and loaded[key] is not None:
                return loaded[key]
        if env_key:
            env_val = os.environ.get(env_key)
            if env_val is not None and env_val != "":
                return env_val
        if key in self._defaults:
            return self._defaults[key]
        return default

    def get_int(
        self,
        key: str,
        default: int,
        *,
        env_key: Optional[str] = None,
        minimum: Optional[int] = None,
    ) -> int:
        raw = self.get(key, default, env_key=env_key)
        try:
            val = int(raw)
        except (TypeError, ValueError):
            val = default
        if minimum is not None and val < minimum:
            return minimum
        return val

    def get_float(
        self,
        key: str,
        default: float,
        *,
        env_key: Optional[str] = None,
        minimum: Optional[float] = None,
    ) -> float:
        raw = self.get(key, default, env_key=env_key)
        try:
            val = float(raw)
        except (TypeError, ValueError):
            val = default
        if minimum is not None and val < minimum:
            return minimum
        return val

    def get_bool(
        self,
        key: str,
        default: bool = False,
        *,
        env_key: Optional[str] = None,
    ) -> bool:
        raw = self.get(key, default, env_key=env_key)
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, (int, float)):
            return bool(raw)
        if isinstance(raw, str):
            norm = raw.strip().lower()
            if norm in {"1", "true", "yes", "on"}:
                return True
            if norm in {"0", "false", "no", "off"}:
                return False
        return default

    def snapshot(self) -> Dict[str, Any]:
        merged = dict(self._defaults)
        if self._loader is not None:
            loaded = self._loader()
            if loaded:
                merged.update(loaded)
        merged.update(self._overrides)
        return merged
