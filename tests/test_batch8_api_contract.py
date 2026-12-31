"""Guard the public schemas that predate the additive runtime read API."""

import ast
import copy
import hashlib
import json
from pathlib import Path

import pytest

GOLDEN_PATH = Path(__file__).resolve().parent / "baselines" / "openapi_golden.json"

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
ADDITIVE_AI_GROUP_REPLY_PATHS = {
    "/api/sign-tasks/ai-group-reply/confirm",
    "/api/sign-tasks/ai-group-reply/preview",
    "/api/sign-tasks/ai-group-reply/status",
}
ADDITIVE_AI_GROUP_REPLY_SCHEMAS = {
    "AiGroupReplyConfirmRequest",
    "AiGroupReplyConfirmResponse",
    "AiGroupReplyCandidateItem",
    "AiGroupReplyPreviewRequest",
    "AiGroupReplyPreviewResponse",
    "AiGroupReplyStatusResponse",
}
ADDITIVE_REPLY_AI_SCHEMAS = {
    "AITestRequest",
    "EffectiveReplyAIConfigResponse",
    "ReplyAIConfigRequest",
    "ReplyAIConfigResponse",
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
        # /api/config/ai/test 新增可选 AITestRequest body，DELETE /api/config/ai 新增可选 target query。
        ("config", "db81b515fd4f28f339e33e8fd313d3a3caa3ca20bb8015f59ab4a535cf6e2de3"),
        ("plugins", "e05b3ad0ded5e61f16ffcd157f58ea4531d967a5aea70d503a86c55fc10ffe2e"),
        # Phase 1 原生多协议 AI 与 SSRF 守卫仅在既有 3 个 schema 纯新增字段：
        # AIConfigRequest.allow_private_endpoints、AIConfigResponse.allow_private_endpoints、
        # AITestResponse.latency_ms / error_summary；
        # Phase 2 仅在既有 LoginStartResponse 纯新增可选字段 session_reset_notice；
        # Phase 4 仅在既有 GlobalSettingsRequest / GlobalSettingsResponse 纯新增可选字段
        # apprise_urls / apprise_urls_set；
        # 群聊回复仅追加 AIConfigResponse.endpoint_fingerprint；
        # 回复专用 AI 仅追加 AIConfigRequest.reply_ai、AIConfigResponse.primary_source / reply_ai / effective_reply_ai。
        # 上述既有 schema 继续纳入稳定契约摘要。
        (
            "components",
            "1f6a0ead37d89f1800578456b3c021219ba9cc2bf7a47fca1d35848049d70c20",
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
            | ADDITIVE_AI_GROUP_REPLY_SCHEMAS
            | ADDITIVE_REPLY_AI_SCHEMAS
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
            else ADDITIVE_AI_GROUP_REPLY_PATHS
            if section == "sign-tasks"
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


ALL_ADDITIVE_SCHEMAS = (
    ADDITIVE_RUNTIME_SCHEMAS
    | ADDITIVE_CLEANUP_SCHEMAS
    | ADDITIVE_DEBUG_SCHEMAS
    | ADDITIVE_TOTP_RECOVERY_SCHEMAS
    | ADDITIVE_PASSKEY_SCHEMAS
    | ADDITIVE_PHASE2_SCHEMAS
    | ADDITIVE_PHASE3_SCHEMAS
    | ADDITIVE_REPLY_AI_SCHEMAS
)


def _diff_schema_fields(name: str, current: dict, golden: dict) -> list[str]:
    """逐字段比对单个 OpenAPI schema，输出可读差异列表。"""
    diffs: list[str] = []
    cur_props = current.get("properties") or {}
    gld_props = golden.get("properties") or {}

    for field in sorted(set(gld_props) - set(cur_props)):
        diffs.append(f"schema '{name}': removed property '{field}'")
    for field in sorted(set(cur_props) - set(gld_props)):
        diffs.append(f"schema '{name}': added unexpected property '{field}'")
    for field in sorted(set(cur_props) & set(gld_props)):
        if cur_props[field] != gld_props[field]:
            diffs.append(
                f"schema '{name}': property '{field}' changed "
                f"(expected {gld_props[field]!r}, got {cur_props[field]!r})"
            )

    cur_req = sorted(current.get("required") or [])
    gld_req = sorted(golden.get("required") or [])
    if cur_req != gld_req:
        diffs.append(
            f"schema '{name}': required fields changed "
            f"(expected {gld_req!r}, got {cur_req!r})"
        )

    for key in ("type", "enum"):
        if current.get(key) != golden.get(key):
            diffs.append(
                f"schema '{name}': '{key}' changed "
                f"(expected {golden.get(key)!r}, got {current.get(key)!r})"
            )

    if not diffs and current != golden:
        diffs.append(f"schema '{name}': metadata changed relative to golden")
    return diffs


def validate_openapi_against_golden(current: dict, golden: dict) -> list[str]:
    """对比当前 OpenAPI 文档与 golden 快照，返回逐路径/逐字段的可读差异。"""
    diffs: list[str] = []

    cur_paths = current.get("paths") or {}
    gld_paths = golden.get("paths") or {}
    for path in sorted(set(gld_paths) - set(cur_paths)):
        diffs.append(f"path '{path}': removed from OpenAPI")
    for path in sorted(set(cur_paths) - set(gld_paths)):
        diffs.append(
            f"path '{path}': added to OpenAPI (run scripts/update_openapi_golden.py)"
        )
    for path in sorted(set(cur_paths) & set(gld_paths)):
        cur_methods = set(cur_paths[path])
        gld_methods = set(gld_paths[path])
        if cur_methods != gld_methods:
            diffs.append(
                f"path '{path}': methods changed "
                f"(expected {sorted(gld_methods)}, got {sorted(cur_methods)})"
            )
        elif cur_paths[path] != gld_paths[path]:
            diffs.append(f"path '{path}': operation contract changed")

    cur_schemas = (current.get("components") or {}).get("schemas") or {}
    gld_schemas = (golden.get("components") or {}).get("schemas") or {}
    for name in sorted(set(gld_schemas) - set(cur_schemas)):
        diffs.append(f"schema '{name}': removed from components.schemas")
    for name in sorted(set(cur_schemas) - set(gld_schemas)):
        diffs.append(
            f"schema '{name}': added to components.schemas "
            "(run scripts/update_openapi_golden.py)"
        )
    for name in sorted(set(cur_schemas) & set(gld_schemas)):
        diffs.extend(_diff_schema_fields(name, cur_schemas[name], gld_schemas[name]))

    return diffs


def _load_golden() -> dict:
    assert GOLDEN_PATH.exists(), (
        f"Missing OpenAPI golden file: {GOLDEN_PATH}. "
        "Run `.venv/bin/python scripts/update_openapi_golden.py` to generate it."
    )
    return json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))


def test_openapi_matches_golden_snapshot():
    """完整 OpenAPI（含所有 additive 路径与 schema）必须与 golden 逐字段一致。"""
    from backend.main import app

    current = app.openapi()
    golden = _load_golden()
    diffs = validate_openapi_against_golden(current, golden)
    assert not diffs, (
        "OpenAPI contract drifted from tests/baselines/openapi_golden.json:\n"
        + "\n".join(f"  - {line}" for line in diffs[:40])
    )


def test_additive_schemas_are_field_guarded_by_golden():
    """所有 additive schema 必须存在于 golden 且包含实际字段定义。"""
    golden = _load_golden()
    golden_schemas = golden["components"]["schemas"]
    missing = sorted(ALL_ADDITIVE_SCHEMAS - set(golden_schemas))
    assert not missing, f"Additive schemas missing from golden: {missing}"
    for name in sorted(ALL_ADDITIVE_SCHEMAS):
        model = golden_schemas[name]
        assert "properties" in model or "enum" in model, (
            f"Additive schema '{name}' lacks field/enum definition in golden"
        )


def test_additive_schema_field_regression_is_detected():
    """负例校验：删除或篡改 additive schema 字段必须导致契约校验失败。"""
    golden = _load_golden()

    # 负例 1：删除 additive schema 的属性字段
    mutated_delete = copy.deepcopy(golden)
    del mutated_delete["components"]["schemas"]["HealthAuditResponse"]["properties"][
        "score"
    ]
    diffs_delete = validate_openapi_against_golden(mutated_delete, golden)
    assert any(
        "HealthAuditResponse" in d and "removed property 'score'" in d
        for d in diffs_delete
    ), diffs_delete

    # 负例 2：篡改 additive schema 字段类型
    mutated_type = copy.deepcopy(golden)
    mutated_type["components"]["schemas"]["AIDiagnoseResponse"]["properties"][
        "confidence"
    ]["type"] = "integer"
    diffs_type = validate_openapi_against_golden(mutated_type, golden)
    assert any(
        "AIDiagnoseResponse" in d and "property 'confidence' changed" in d
        for d in diffs_type
    ), diffs_type

    # 负例 3：移除 additive schema 的必填约束
    mutated_req = copy.deepcopy(golden)
    mutated_req["components"]["schemas"]["HealthAuditResponse"]["required"] = ["score"]
    diffs_req = validate_openapi_against_golden(mutated_req, golden)
    assert any(
        "HealthAuditResponse" in d and "required fields changed" in d for d in diffs_req
    ), diffs_req
