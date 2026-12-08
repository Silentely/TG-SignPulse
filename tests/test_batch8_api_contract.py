"""Guard the public schemas that predate the additive runtime read API."""

import ast
import hashlib
import json
from pathlib import Path

import pytest

RUNTIME_DIAGNOSTICS_PATH = "/api/ops/runtime-diagnostics"
BASELINE_OPS_DIGEST = "0de70ff0f101efe52b3550bc7ccd2f333e16e1607e4816218e730905fa5f9d7b"
ADDITIVE_RUNTIME_SCHEMAS = {
    "ExecutionStatus",
    "QueueJobStatus",
    "RuntimeAccount",
    "RuntimeAccounts",
    "RuntimeCheckpoint",
    "RuntimeMigration",
    "RuntimeOperation",
    "RuntimePage_RuntimeCheckpoint_",
    "RuntimePage_RuntimeOperation_",
    "RuntimePage_RuntimeQueueItem_",
    "RuntimePage_RuntimeRun_",
    "RuntimeQueueItem",
    "RuntimeRun",
    "RuntimeRunDetail",
    "RuntimeStorage",
}


def _contract_digest(contract):
    canonical = json.dumps(contract, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


@pytest.mark.parametrize(
    ("section", "baseline_digest"),
    [
        (
            "accounts",
            "666c9e275e2853e7753eeb260b6e81bfa16a909f7422bd51f6e066074ae24cc6",
        ),
        ("ops", "651c48e16d9b94037ff9ab1b96e3ee59497f8d6037a6a8c642c56c38b4a40e32"),
        (
            "sign-tasks",
            "bf54d3646fbdbaa7bd7cff5ca2eae5d511e95e69f55ee08e90dbc7a3b55f8626",
        ),
        ("config", "1325bafa4f69a639e8d372e3c0daa924e4b91bcb35cdc71b2a747d22255af8b5"),
        ("plugins", "e05b3ad0ded5e61f16ffcd157f58ea4531d967a5aea70d503a86c55fc10ffe2e"),
        (
            "components",
            "7c220c0691f26213144e34ce515f71acf1af747b255a8d8d5de725707e225b54",
        ),
    ],
)
def test_batch8_openapi_contract(section, baseline_digest):
    from backend.main import app

    schema = app.openapi()
    if section == "components":
        schemas = schema["components"]["schemas"]
        assert ADDITIVE_RUNTIME_SCHEMAS <= schemas.keys()
        contract = {
            **schema["components"],
            "schemas": {
                name: model
                for name, model in schemas.items()
                if name not in ADDITIVE_RUNTIME_SCHEMAS
            },
        }
    else:
        prefix = f"/api/{section}"
        contract = {
            path: operations
            for path, operations in schema["paths"].items()
            if path == prefix or path.startswith(prefix + "/")
        }
    assert _contract_digest(contract) == baseline_digest


def test_runtime_diagnostics_is_the_only_change_to_ops_contract():
    from backend.main import app

    paths = app.openapi()["paths"]
    existing_ops = {
        path: operations
        for path, operations in paths.items()
        if path.startswith("/api/ops/") and path != RUNTIME_DIAGNOSTICS_PATH
    }
    assert _contract_digest(existing_ops) == BASELINE_OPS_DIGEST

    new_ops = paths[RUNTIME_DIAGNOSTICS_PATH]
    assert set(new_ops) == {"get"}
    assert new_ops["get"]["security"] == [{"OAuth2PasswordBearer": []}]
    assert new_ops["get"]["responses"]["200"]["content"]["application/json"][
        "schema"
    ] == {
        "type": "object",
        "title": "Response Runtime Diagnostics Api Ops Runtime Diagnostics Get",
    }


def test_runtime_read_contract_is_additive_and_authenticated():
    from backend.main import app

    paths = app.openapi()["paths"]
    runtime_paths = {
        path: operations
        for path, operations in paths.items()
        if path.startswith("/api/runtime/")
    }
    assert set(runtime_paths) == {
        "/api/runtime/accounts",
        "/api/runtime/queue",
        "/api/runtime/runs",
        "/api/runtime/runs/{run_id}",
        "/api/runtime/storage",
    }
    for operations in runtime_paths.values():
        assert set(operations) == {"get"}
        assert operations["get"]["security"] == [{"OAuth2PasswordBearer": []}]


def test_sign_task_route_delegates_flow_compilation_and_avatar_download():
    source = Path(__file__).resolve().parents[1] / "backend/api/routes/sign_tasks_v2.py"
    imports = {
        node.module
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8")))
        if isinstance(node, ast.ImportFrom) and node.module
    }
    assert "backend.services.telegram" not in imports
    assert not any(name.startswith("tg_signer.core.flow_") for name in imports)
