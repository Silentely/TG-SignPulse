"""Guard the public schemas captured from the Batch 8 baseline (13ee9970)."""

import ast
import hashlib
import json
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    ("section", "baseline_digest"),
    [
        (
            "accounts",
            "666c9e275e2853e7753eeb260b6e81bfa16a909f7422bd51f6e066074ae24cc6",
        ),
        ("ops", "0de70ff0f101efe52b3550bc7ccd2f333e16e1607e4816218e730905fa5f9d7b"),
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
        contract = schema["components"]
    else:
        prefix = f"/api/{section}"
        contract = {
            path: operations
            for path, operations in schema["paths"].items()
            if path == prefix or path.startswith(prefix + "/")
        }
    canonical = json.dumps(contract, sort_keys=True, separators=(",", ":"))
    assert hashlib.sha256(canonical.encode()).hexdigest() == baseline_digest


def test_sign_task_route_delegates_flow_compilation_and_avatar_download():
    source = Path(__file__).resolve().parents[1] / "backend/api/routes/sign_tasks_v2.py"
    imports = {
        node.module
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8")))
        if isinstance(node, ast.ImportFrom) and node.module
    }
    assert "backend.services.telegram" not in imports
    assert not any(name.startswith("tg_signer.core.flow_") for name in imports)
