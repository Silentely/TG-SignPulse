"""Tests for Batch B2: PluginService FastAPI decoupling, domain error mapping, and schema re-exports."""

from __future__ import annotations

import ast
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend.api.routes import plugins as plugins_route
from backend.core.auth import get_current_user
from backend.schemas import plugins as plugin_schemas
from backend.services import plugin_errors
from backend.services import plugins as plugin_service_mod
from backend.services.plugin_errors import (
    PluginConflictError,
    PluginError,
    PluginForbiddenError,
    PluginInternalError,
    PluginNotFoundError,
    PluginPayloadTooLargeError,
    PluginSecurityBlockedError,
    PluginValidationError,
    plugin_error_for_status,
)
from backend.services.plugins import PluginService, get_plugin_service

REPO_ROOT = Path(__file__).resolve().parent.parent


def _collect_imported_roots(file_path: Path) -> set[str]:
    tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                roots.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".", 1)[0])
    return roots


@pytest.mark.parametrize(
    "rel_path",
    [
        "backend/services/plugins.py",
        "backend/services/plugin_errors.py",
        "backend/schemas/plugins.py",
    ],
)
def test_service_and_schema_modules_do_not_import_fastapi(rel_path: str):
    file_path = REPO_ROOT / rel_path
    imported_roots = _collect_imported_roots(file_path)
    assert "fastapi" not in imported_roots
    assert "starlette" not in imported_roots
    assert "fastapi" not in file_path.read_text(encoding="utf-8")


def test_schema_reexports_are_identical_to_schema_module():
    assert len(plugin_schemas.__all__) >= 30
    for name in plugin_schemas.__all__:
        schema_cls = getattr(plugin_schemas, name)
        reexported = getattr(plugin_service_mod, name, None)
        assert reexported is schema_cls, (
            f"backend.services.plugins.{name} must re-export backend.schemas.plugins.{name}"
        )


def test_legacy_helpers_remain_importable_from_service_module():
    for helper_name in (
        "_sanitize_traceback",
        "_plugin_test_namespace",
        "_inspect_plugin_dependencies",
        "_get_custom_plugins_dir",
        "MARKET_SOURCE_PRESETS",
        "PluginService",
        "get_plugin_service",
        "initialize_plugins_registry",
        "reload_plugins_registry",
    ):
        assert hasattr(plugin_service_mod, helper_name), (
            f"Expected {helper_name} to remain importable from backend.services.plugins"
        )


@pytest.mark.parametrize(
    ("exc_cls", "expected_status", "detail"),
    [
        (PluginValidationError, 400, "无效的插件标识符"),
        (PluginForbiddenError, 403, "官方内置插件禁止删除"),
        (PluginNotFoundError, 404, "插件未找到"),
        (
            PluginConflictError,
            409,
            {"code": "PLUGIN_INCOMPATIBLE", "plugin_id": "demo_plug"},
        ),
        (PluginPayloadTooLargeError, 413, "插件文件大小超过 2MB 限制"),
        (
            PluginSecurityBlockedError,
            422,
            {"code": "PLUGIN_SECURITY_BLOCKED", "message": "blocked", "warnings": []},
        ),
        (PluginInternalError, 500, "写入插件目录失败: disk full"),
    ],
)
def test_domain_error_classes_and_http_route_mapping(
    exc_cls: type[PluginError], expected_status: int, detail: object
):
    err = exc_cls(detail)
    assert isinstance(err, PluginError)
    assert err.status_code == expected_status
    assert err.detail == detail

    from_factory = plugin_error_for_status(expected_status, detail)
    assert type(from_factory) is exc_cls
    assert from_factory.status_code == expected_status
    assert from_factory.detail == detail

    # Verify FastAPI route mapping via TestClient (_PluginRoute + @_map_plugin_errors)
    mini_app = FastAPI()
    mini_app.include_router(plugins_route.router, prefix="/api/plugins")

    class _DummyUser:
        id = 1
        username = "admin"
        is_admin = True

    fake_service = PluginService()
    fake_service.get_plugin_source = AsyncMock(side_effect=err)  # type: ignore[method-assign]
    mini_app.dependency_overrides[get_current_user] = lambda: _DummyUser()
    mini_app.dependency_overrides[get_plugin_service] = lambda: fake_service

    client = TestClient(mini_app)
    resp = client.get("/api/plugins/demo_plug/source")
    assert resp.status_code == expected_status
    assert resp.json() == {"detail": detail}


def test_plugin_route_class_maps_unwrapped_endpoint_errors():
    """Even a newly added route without the decorator is covered by _PluginRoute."""
    mini_app = FastAPI()
    test_router = plugins_route.APIRouter(route_class=plugins_route._PluginRoute)

    @test_router.get("/boom")
    async def boom():
        raise PluginConflictError(
            {"code": "PLUGIN_ALREADY_EXISTS", "plugin_id": "sample"}
        )

    mini_app.include_router(test_router)
    client = TestClient(mini_app)
    resp = client.get("/boom")
    assert resp.status_code == 409
    assert resp.json() == {
        "detail": {"code": "PLUGIN_ALREADY_EXISTS", "plugin_id": "sample"}
    }


@pytest.mark.asyncio
async def test_direct_route_invocation_maps_domain_error_to_http_exception():
    fake_service = PluginService()
    detail = {"code": "PLUGIN_INCOMPATIBLE", "plugin_id": "demo_plug"}
    fake_service.install_market_plugin = AsyncMock(  # type: ignore[method-assign]
        side_effect=PluginConflictError(detail)
    )

    with pytest.raises(HTTPException) as exc_info:
        await plugins_route.install_market_plugin(
            "demo_plug", _user=object(), service=fake_service
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == detail


@pytest.mark.asyncio
async def test_plugin_service_raises_domain_errors_directly():
    svc = PluginService()
    with pytest.raises(PluginNotFoundError) as not_found_exc:
        await svc.get_plugin_source("__nonexistent_plugin_for_decoupling_test__")
    assert not_found_exc.value.status_code == 404
    assert not isinstance(not_found_exc.value, HTTPException)

    with pytest.raises(PluginPayloadTooLargeError) as too_large_exc:
        await svc.upload_plugin(b"x" * (2 * 1024 * 1024 + 1), "oversized.py")
    assert too_large_exc.value.status_code == 413
    assert not isinstance(too_large_exc.value, HTTPException)


def test_plugin_errors_all_exports_present():
    for name in plugin_errors.__all__:
        assert hasattr(plugin_errors, name)
