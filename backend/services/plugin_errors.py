"""Domain exceptions for plugin management service (framework-agnostic)."""

from __future__ import annotations

from typing import Any


class PluginError(Exception):
    """Base domain exception for plugin operations."""

    default_status_code: int = 500

    def __init__(
        self,
        detail: Any,
        *,
        status_code: int | None = None,
    ) -> None:
        self.status_code: int = (
            self.default_status_code if status_code is None else int(status_code)
        )
        self.detail: Any = detail
        super().__init__(str(detail))


class PluginValidationError(PluginError):
    """Invalid input, malformed archive, unsafe URL, or syntax/config error (400)."""

    default_status_code = 400


class PluginForbiddenError(PluginError):
    """Operation disallowed (e.g. modifying/deleting builtin plugin or illegal path) (403)."""

    default_status_code = 403


class PluginNotFoundError(PluginError):
    """Requested plugin, source file, or market entry does not exist (404)."""

    default_status_code = 404


class PluginConflictError(PluginError):
    """Resource conflict, version incompatibility, or confirmation required (409)."""

    default_status_code = 409


class PluginPayloadTooLargeError(PluginError):
    """Uploaded plugin file or archive exceeds size limit (413)."""

    default_status_code = 413


class PluginSecurityBlockedError(PluginError):
    """Plugin source blocked by hard security gate (422)."""

    default_status_code = 422


class PluginInternalError(PluginError):
    """Unexpected I/O, load, or internal plugin operation failure (500)."""

    default_status_code = 500


def plugin_error_for_status(status_code: int, detail: Any) -> PluginError:
    """Instantiate the most specific PluginError subclass for an HTTP-like status code."""
    mapping: dict[int, type[PluginError]] = {
        400: PluginValidationError,
        403: PluginForbiddenError,
        404: PluginNotFoundError,
        409: PluginConflictError,
        413: PluginPayloadTooLargeError,
        422: PluginSecurityBlockedError,
        500: PluginInternalError,
    }
    exc_cls = mapping.get(int(status_code))
    if exc_cls is not None:
        return exc_cls(detail)
    return PluginError(detail, status_code=int(status_code))


__all__ = [
    "PluginConflictError",
    "PluginError",
    "PluginForbiddenError",
    "PluginInternalError",
    "PluginNotFoundError",
    "PluginPayloadTooLargeError",
    "PluginSecurityBlockedError",
    "PluginValidationError",
    "plugin_error_for_status",
]
