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
ADDITIVE_DEBUG_SCHEMAS = {
    "DebugButton",
    "DebugCreate",
    "DebugEdit",
    "DebugExecute",
    "DebugExport",
    "DebugMessage",
    "DebugNextStep",
    "DebugResolve",
    "DebugSessionOut",
    "DebugStepResult",
    "DebugVersion",
}
# 恢复码特性新增两个 schema；EnableTOTPResponse/TOTPStatusResponse 仅新增字段，
# 二者继续纳入稳定契约摘要，baseline 已随该 additive 字段更新。
ADDITIVE_TOTP_RECOVERY_SCHEMAS = {
    "RegenerateRecoveryCodesRequest",
    "RegenerateRecoveryCodesResponse",
}

ADDITIVE_PASSKEY_SCHEMAS = {
    "CeremonyResponse",
    "PasskeyOptions",
    "PasskeyOut",
    "PasskeyStatusResponse",
    "RegistrationResponse",
    "RenamePasskey",
    "StepUp",
}


ADDITIVE_CLEANUP_PATHS = {
    "/api/accounts/{account_name}/cleanup/targets",
    "/api/accounts/cleanup/execute",
    "/api/accounts/cleanup/receipts/{request_id}",
}
ADDITIVE_CLEANUP_SCHEMAS = {
    "CleanupExecuteRequest",
    "CleanupItem",
    "CleanupReceiptResponse",
    "CleanupResult",
    "CleanupTarget",
    "CleanupTargetsResponse",
}
# Phase 2 新增账号会话手动重置与文件夹未缓存对话解析端点（纯新增路径与 schema）；
# 既有 LoginStartResponse 纯新增可选字段 session_reset_notice，继续纳入稳定 components 摘要。
ADDITIVE_PHASE2_PATHS = {
    "/api/accounts/{account_name}/session/reset",
    "/api/accounts/{account_name}/folders/{folder_id}/chats",
}
ADDITIVE_PHASE2_SCHEMAS = {
    "AccountSessionResetResponse",
    "FolderChatItem",
}
# Phase 3 新增全局体检、脱敏只读 AI 排障与任务模板分享导出端点（纯新增路径与 schema）
ADDITIVE_PHASE3_OPS_PATHS = {
    "/api/ops/health-audit",
    "/api/ops/ai-diagnose",
}
ADDITIVE_PHASE3_SCHEMAS = {
    "AIDiagnoseRequest",
    "AIDiagnoseResponse",
    "HealthAuditCheckOut",
    "HealthAuditResponse",
    "TemplateExportOut",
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
            "3eb963e72e0946726c4e372a9d049aec2a480e50faa1fd57213305821bff4536",
        ),
        ("config", "1325bafa4f69a639e8d372e3c0daa924e4b91bcb35cdc71b2a747d22255af8b5"),
        ("plugins", "e05b3ad0ded5e61f16ffcd157f58ea4531d967a5aea70d503a86c55fc10ffe2e"),
        # Phase 1 原生多协议 AI 与 SSRF 守卫仅在既有 3 个 schema 纯新增字段：
        # AIConfigRequest.allow_private_endpoints、AIConfigResponse.allow_private_endpoints、
        # AITestResponse.latency_ms / error_summary；
        # Phase 2 仅在既有 LoginStartResponse 纯新增可选字段 session_reset_notice；
        # Phase 4 仅在既有 GlobalSettingsRequest / GlobalSettingsResponse 纯新增可选字段
        # apprise_urls / apprise_urls_set；
        # 上述既有 schema 继续纳入稳定契约摘要。
        (
            "components",
            "3e2ada9d4f851ac2e71883e009927f9eeadd375c3c222ced67894697be73371b",
        ),
    ],
)
def test_batch8_openapi_contract(section, baseline_digest):
    from backend.main import app

    schema = app.openapi()
    if section == "components":
        schemas = schema["components"]["schemas"]
        additive_schemas = (
            ADDITIVE_RUNTIME_SCHEMAS
            | ADDITIVE_CLEANUP_SCHEMAS
            | ADDITIVE_DEBUG_SCHEMAS
            | ADDITIVE_TOTP_RECOVERY_SCHEMAS
            | ADDITIVE_PASSKEY_SCHEMAS
            | ADDITIVE_PHASE2_SCHEMAS
            | ADDITIVE_PHASE3_SCHEMAS
        )
        assert additive_schemas <= schemas.keys()
        contract = {
            **schema["components"],
            "schemas": {
                name: model
                for name, model in schemas.items()
                if name not in additive_schemas
            },
        }
    else:
        prefix = f"/api/{section}"
        additive_paths = (
            (ADDITIVE_CLEANUP_PATHS | ADDITIVE_PHASE2_PATHS)
            if section == "accounts"
            else ADDITIVE_PHASE3_OPS_PATHS
            if section == "ops"
            else set()
        )
        if additive_paths:
            assert additive_paths <= schema["paths"].keys()
        contract = {
            path: operations
            for path, operations in schema["paths"].items()
            if (path == prefix or path.startswith(prefix + "/"))
            and path not in additive_paths
        }
    assert _contract_digest(contract) == baseline_digest


def test_runtime_diagnostics_is_the_only_change_to_ops_contract():
    from backend.main import app

    paths = app.openapi()["paths"]
    allowed_additive_ops = {RUNTIME_DIAGNOSTICS_PATH} | ADDITIVE_PHASE3_OPS_PATHS
    existing_ops = {
        path: operations
        for path, operations in paths.items()
        if path.startswith("/api/ops/") and path not in allowed_additive_ops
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


def test_debug_contract_is_additive_and_authenticated():
    from backend.main import app

    schema = app.openapi()
    models = schema["components"]["schemas"]
    for model, field, field_type in [
        ("DebugMessage", "revision", "string"),
        ("DebugButton", "index", "integer"),
    ]:
        assert models[model]["properties"][field]["type"] == field_type
        assert field not in models[model].get("required", [])
    base = "/api/debug-sessions"
    methods = {
        "": ("post", "201", "DebugSessionOut"),
        "/{session_id}": ("get", "200", "DebugSessionOut"),
        "/{session_id}/actions": ("put", "200", "DebugSessionOut"),
        "/{session_id}/step": ("post", "200", "DebugSessionOut"),
        "/{session_id}/resolve": ("post", "200", "DebugSessionOut"),
        "/{session_id}/cancel": ("post", "200", "DebugSessionOut"),
        "/{session_id}/export": ("get", "200", "DebugExport"),
    }
    paths = {
        key: value for key, value in schema["paths"].items() if key.startswith(base)
    }
    assert set(paths) == {base + suffix for suffix in methods}
    for suffix, (method, status_code, model) in methods.items():
        assert set(paths[base + suffix]) == {method}
        operation = paths[base + suffix][method]
        assert operation["security"] == [{"OAuth2PasswordBearer": []}]
        assert operation["responses"][status_code]["content"]["application/json"][
            "schema"
        ] == {
            "$ref": f"#/components/schemas/{model}",
        }
