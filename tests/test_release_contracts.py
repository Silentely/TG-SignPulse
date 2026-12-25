"""发布兼容性契约测试：锁定旧配置版本（SignConfigV1/V2/V3、面板 _version: 4）与备份清单兼容边界。"""

from __future__ import annotations

import json

import pytest

from backend.services.sign_task_config_build import (
    build_sign_task_config,
    normalize_stored_task_fields,
)
from tg_signer.config import (
    ClickKeyboardByTextAction,
    SendDiceAction,
    SendTextAction,
    SignConfigV1,
    SignConfigV2,
    SignConfigV3,
)


def test_sign_config_v1_migrates_to_v3():
    """SignConfigV1 配置可通过 V1 -> V2 -> V3 链式加载并保留核心调度与消息字段。"""
    v1_data = {
        "chat_id": -1001234567890,
        "sign_text": "每日签到",
        "sign_at": "06:30:00",
        "random_seconds": 45,
    }
    v1 = SignConfigV1.valid(v1_data)
    assert v1 is not None

    loaded_v2 = SignConfigV2.load(v1_data)
    assert loaded_v2 is not None
    v2, migrated_v2 = loaded_v2
    assert migrated_v2 is True
    assert isinstance(v2, SignConfigV2)

    v3 = SignConfigV2.to_current(v2)
    assert isinstance(v3, SignConfigV3)
    assert v3._version == 3
    assert v3.random_seconds == 45
    assert len(v3.chats) == 1
    assert v3.chats[0].chat_id == -1001234567890
    assert isinstance(v3.chats[0].actions[0], SendTextAction)
    assert v3.chats[0].actions[0].text == "每日签到"


def test_sign_config_v2_migrates_to_v3_variants():
    """SignConfigV2 的文本/骰子/按钮配置均能无损迁移到 SignConfigV3。"""
    v2_data = {
        "version": 2,
        "chats": [
            {
                "chat_id": -100111,
                "sign_text": "签到",
                "text_of_btn_to_click": "领取",
            },
            {
                "chat_id": -100222,
                "sign_text": "🎲",
                "as_dice": True,
            },
        ],
        "sign_at": "0 7 * * *",
        "random_seconds": 60,
        "sign_interval": 3,
    }
    assert SignConfigV2.valid(v2_data) is not None
    loaded = SignConfigV3.load(v2_data)
    assert loaded is not None
    v3, was_migrated = loaded
    assert was_migrated is True
    assert isinstance(v3, SignConfigV3)
    assert v3.sign_at == "0 7 * * *"
    assert v3.random_seconds == 60
    assert v3.sign_interval == 3
    assert isinstance(v3.chats[0].actions[0], SendTextAction)
    assert isinstance(v3.chats[0].actions[1], ClickKeyboardByTextAction)
    assert v3.chats[0].actions[1].text == "领取"
    assert isinstance(v3.chats[1].actions[0], SendDiceAction)
    assert v3.chats[1].actions[0].dice == "🎲"


def test_sign_config_v3_native_load_and_roundtrip():
    """SignConfigV3 原生配置加载不触发迁移，且 JSON 往返稳定。"""
    v3_data = {
        "_version": 3,
        "chats": [
            {
                "chat_id": -100333,
                "actions": [{"action": 1, "text": "/checkin"}],
            }
        ],
        "sign_at": "0 8 * * *",
        "random_seconds": 15,
        "sign_interval": 2,
    }
    loaded = SignConfigV3.load(v3_data)
    assert loaded is not None
    v3, was_migrated = loaded
    assert was_migrated is False
    assert v3._version == 3
    dumped = v3.to_jsonable()
    reloaded = SignConfigV3.load(dumped)
    assert reloaded is not None
    assert reloaded[1] is False
    assert reloaded[0].sign_at == "0 8 * * *"


def test_panel_v4_config_contract_and_legacy_version_normalization(tmp_path):
    """面板 _version: 4 任务配置与缺少 _version / _version: 3 的旧面板配置均保持可加载。"""
    v4_cfg = build_sign_task_config(
        account_name="acc_main",
        account_names=["acc_main"],
        sign_at="09:00",
        chats=[{"chat_id": -100444, "actions": [{"action": 1, "text": "签到"}]}],
    )
    assert v4_cfg["_version"] == 4

    v4_path = tmp_path / "panel_v4.json"
    v4_path.write_text(json.dumps(v4_cfg, ensure_ascii=False), encoding="utf-8")
    parsed_v4 = normalize_stored_task_fields(json.loads(v4_path.read_text("utf-8")))
    assert parsed_v4["enabled"] is True
    assert parsed_v4["retry_count"] == 3
    assert isinstance(parsed_v4["revision"], str) and len(parsed_v4["revision"]) == 64

    legacy_panel = {
        "_version": 3,
        "account_name": "acc_legacy",
        "sign_at": "0 6 * * *",
        "chats": [{"chat_id": -100555, "actions": [{"action": 1, "text": "hi"}]}],
    }
    parsed_legacy = normalize_stored_task_fields(legacy_panel)
    assert parsed_legacy["enabled"] is True
    assert parsed_legacy["retry_count"] == 3
    assert (
        isinstance(parsed_legacy["revision"], str)
        and len(parsed_legacy["revision"]) == 64
    )

    loaded_v3 = SignConfigV3.load(v4_cfg)
    assert loaded_v3 is not None
    assert loaded_v3[0].chats[0].chat_id == -100444


def test_backup_manifest_accepts_current_and_rejects_incompatible_version(tmp_path):
    """备份清单契约：拒绝不兼容的未来版本，保留合法版本与旧版无清单备份校验。"""
    import sqlite3

    from backend.services.backup_manifest import (
        MANIFEST_VERSION,
        file_hash,
        validate_backup_manifest,
    )

    (tmp_path / "backup-manifest.json").write_text(
        json.dumps({"version": 999, "files": []}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="version"):
        validate_backup_manifest(tmp_path / "unused.tar", tmp_path)

    db_path = tmp_path / "db.sqlite"
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
        conn.commit()
    (tmp_path / "backup-manifest.json").write_text(
        json.dumps(
            {
                "version": MANIFEST_VERSION,
                "files": [
                    {
                        "path": "db.sqlite",
                        "kind": "sqlite",
                        "sha256": file_hash(db_path),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    manifest = validate_backup_manifest(tmp_path / "unused.tar", tmp_path)
    assert manifest["version"] == MANIFEST_VERSION
