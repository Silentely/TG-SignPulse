"""Phase 3 Task 6: 任务模板递归白名单脱敏导出与严格校验导入测试。"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from backend.core.auth import get_current_user
from backend.main import app
from backend.services.sign_task_templates import TaskTemplateStore


def _override_user():
    user = MagicMock()
    user.id = 1
    user.username = "admin"
    return user


def test_export_template_recursively_strips_nested_bark_url_custom_url_and_private_fields(
    tmp_path: Path,
):
    """导出模板必须递归剔除嵌套动作中的 bark_url、custom_url、continue_chat_id 及所有账号私有字段。"""
    store = TaskTemplateStore(tmp_path)
    tpl = store.create_template(
        name="daily_checkin",
        description="每日签到模板",
        fields={
            "sign_at": "0 8 * * *",
            "execution_mode": "fixed",
            "random_seconds": 60,
            "chats": [
                {
                    "chat_id": -1001234567890,
                    "name": "CheckinBot",
                    "actions": [
                        {
                            "action": 1,
                            "text": "/checkin",
                            "bark_url": "https://api.day.app/SecretBarkKey/hi",
                            "custom_url": "https://hooks.example.com/secret-token",
                            "continue_chat_id": 987654321,
                            "nested": {
                                "bark_url": "https://api.day.app/DeepSecret/",
                                "custom_url": "https://evil.example/deep",
                                "continue_chat_id": 111222333,
                                "safe_flag": True,
                            },
                        }
                    ],
                }
            ],
        },
    )

    app.dependency_overrides[get_current_user] = _override_user
    try:
        client = TestClient(app)
        with patch("backend.api.routes.task_templates._get_store", return_value=store):
            resp = client.get(f"/api/task-templates/{tpl['id']}/export")
        assert resp.status_code == 200
        data = resp.json()
        assert data["schema_version"] == 1
        assert data["kind"] == "tg-signpulse-task-template"
        assert data["name"] == "daily_checkin"
        assert data["fields"]["sign_at"] == "0 8 * * *"

        serialized = str(data)
        assert "bark_url" not in serialized
        assert "SecretBarkKey" not in serialized
        assert "custom_url" not in serialized
        assert "secret-token" not in serialized
        assert "continue_chat_id" not in serialized
        assert "-1001234567890" not in serialized
        assert "987654321" not in serialized
        assert "111222333" not in serialized
        assert data["fields"]["chats"][0]["actions"][0]["text"] == "/checkin"
    finally:
        app.dependency_overrides.pop(get_current_user, None)


def test_import_template_validates_schema_rejects_redos_and_unknown_fields_with_422(
    tmp_path: Path,
):
    """导入模板应拒绝 ReDoS 正则、未知字段、过大载荷与非法 schema（返回 422），合法载荷返回 201。"""
    store = TaskTemplateStore(tmp_path)
    app.dependency_overrides[get_current_user] = _override_user
    try:
        client = TestClient(app)
        with patch("backend.api.routes.task_templates._get_store", return_value=store):
            # 1) 未知顶层字段 -> 422
            resp_unknown_top = client.post(
                "/api/task-templates/import",
                json={
                    "schema_version": 1,
                    "kind": "tg-signpulse-task-template",
                    "name": "bad_top",
                    "description": "",
                    "fields": {"sign_at": "0 8 * * *"},
                    "evil_extra": "drop table",
                },
            )
            assert resp_unknown_top.status_code == 422

            # 2) fields 中含未知危险字段 -> 422
            resp_unknown_field = client.post(
                "/api/task-templates/import",
                json={
                    "schema_version": 1,
                    "kind": "tg-signpulse-task-template",
                    "name": "bad_field",
                    "description": "",
                    "fields": {
                        "sign_at": "0 8 * * *",
                        "__proto__": {"polluted": True},
                    },
                },
            )
            assert resp_unknown_field.status_code == 422

            # 3) 含灾难性回溯 ReDoS 正则 -> 422
            resp_redos = client.post(
                "/api/task-templates/import",
                json={
                    "schema_version": 1,
                    "kind": "tg-signpulse-task-template",
                    "name": "redos_tpl",
                    "description": "",
                    "fields": {
                        "sign_at": "0 8 * * *",
                        "chats": [
                            {
                                "name": "Bot",
                                "actions": [
                                    {
                                        "action": 3,
                                        "regex": "(a+)+$",
                                    }
                                ],
                            }
                        ],
                    },
                },
            )
            assert resp_redos.status_code == 422

            # 4) 超大载荷 -> 422
            resp_huge = client.post(
                "/api/task-templates/import",
                json={
                    "schema_version": 1,
                    "kind": "tg-signpulse-task-template",
                    "name": "huge_tpl",
                    "description": "x" * 70000,
                    "fields": {"sign_at": "0 8 * * *"},
                },
            )
            assert resp_huge.status_code == 422

            # 5) 合法模板导入 -> 201
            resp_ok = client.post(
                "/api/task-templates/import",
                json={
                    "schema_version": 1,
                    "kind": "tg-signpulse-task-template",
                    "name": "imported_ok",
                    "description": "安全导入",
                    "fields": {
                        "sign_at": "0 8 * * *",
                        "execution_mode": "fixed",
                        "chats": [
                            {
                                "name": "CheckinBot",
                                "actions": [{"action": 1, "text": "/sign"}],
                            }
                        ],
                    },
                },
            )
            assert resp_ok.status_code == 201
            created = resp_ok.json()
            assert created["name"] == "imported_ok"
            assert created["fields"]["sign_at"] == "0 8 * * *"
    finally:
        app.dependency_overrides.pop(get_current_user, None)
