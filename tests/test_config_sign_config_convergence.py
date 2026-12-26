import json
import threading

import pytest


def test_import_all_and_named_sign_task_syncs_mirror(isolated_env):
    from backend.infrastructure.persistence import get_persistence_bridge
    from backend.services.config import ConfigService

    cfg_svc = ConfigService()
    bridge = get_persistence_bridge()

    # 1. import_named_sign_task
    single_payload = json.dumps(
        {
            "task_name": "imported_one",
            "task_type": "sign",
            "config": {
                "account_name": "acc1",
                "account_names": ["acc1"],
                "sign_at": "08:30",
                "enabled": True,
                "chats": [{"chat_id": 100, "actions": [{"action": 1, "text": "ok"}]}],
            },
        }
    )
    imported = cfg_svc.import_named_sign_task(single_payload)
    assert imported == "imported_one"

    disk_one = json.loads(
        (cfg_svc.signs_dir / "acc1" / "imported_one" / "config.json").read_text(
            encoding="utf-8"
        )
    )
    assert (
        bridge.shadow_compare_task("acc1", "imported_one", disk_one)["matched"] is True
    )

    # 2. import_all_configs
    bulk_payload = json.dumps(
        {
            "signs": {
                "bulk_task@acc2": {
                    "name": "bulk_task",
                    "account_name": "acc2",
                    "account_names": ["acc2"],
                    "sign_at": "09:45",
                    "enabled": True,
                    "chats": [],
                }
            },
            "monitors": {},
            "settings": {},
        }
    )
    res = cfg_svc.import_all_configs(bulk_payload, overwrite=True)
    assert res["signs_imported"] == 1
    assert res["errors"] == []

    disk_bulk = json.loads(
        (cfg_svc.signs_dir / "acc2" / "bulk_task" / "config.json").read_text(
            encoding="utf-8"
        )
    )
    assert bridge.shadow_compare_task("acc2", "bulk_task", disk_bulk)["matched"] is True


def test_delete_sign_config_writes_tombstone_deletes_mirror_and_blocks_wildcard_resurrection(
    isolated_env, monkeypatch
):
    from backend.infrastructure.persistence import get_persistence_bridge
    from backend.services.config import ConfigService
    from backend.services.sign_tasks import SignTaskService

    cfg_svc = ConfigService()
    sign_svc = SignTaskService()
    bridge = get_persistence_bridge()

    # 创建通配任务并展开到 acc1 / acc2
    sign_svc.create_task(
        task_name="wc_resurrect",
        account_name="acc1",
        account_names=["*"],
        sign_at="08:00",
        chats=[{"chat_id": 101, "actions": [{"action": 1, "text": "hi"}]}],
    )
    monkeypatch.setattr(
        "backend.services.sign_tasks.list_account_names", lambda: ["acc1", "acc2"]
    )
    sign_svc._expand_wildcard_tasks()
    assert (cfg_svc.signs_dir / "acc2" / "wc_resurrect" / "config.json").exists()

    # 通过 ConfigService.delete_sign_config 删除 acc2 副本
    assert cfg_svc.delete_sign_config("wc_resurrect", account_name="acc2") is True
    assert not (cfg_svc.signs_dir / "acc2" / "wc_resurrect").exists()
    assert sign_svc.is_wildcard_removed("acc2", "wc_resurrect") is True
    assert (
        bridge.shadow_compare_task("acc2", "wc_resurrect", {"enabled": True})["reason"]
        == "missing_in_orm"
    )

    # 再次通配刷新：墓碑生效，acc2 不得复活
    sign_svc._expand_wildcard_tasks()
    assert not (cfg_svc.signs_dir / "acc2" / "wc_resurrect").exists()

    # 通过 ConfigService.save_sign_config 重新保存 acc2：清除墓碑并同步镜像
    recreated_cfg = {
        "account_name": "acc2",
        "account_names": ["acc2"],
        "sign_at": "10:00",
        "enabled": True,
        "chats": [],
    }
    assert cfg_svc.save_sign_config("wc_resurrect", recreated_cfg) is True
    assert sign_svc.is_wildcard_removed("acc2", "wc_resurrect") is False
    assert (
        bridge.shadow_compare_task("acc2", "wc_resurrect", recreated_cfg)["matched"]
        is True
    )


def test_delete_sign_config_infers_account_without_explicit_arg(isolated_env):
    from backend.infrastructure.persistence import get_persistence_bridge
    from backend.services.config import ConfigService
    from backend.services.sign_tasks import SignTaskService

    cfg_svc = ConfigService()
    sign_svc = SignTaskService()
    bridge = get_persistence_bridge()

    cfg = {
        "account_name": "solo_acc",
        "account_names": ["solo_acc"],
        "sign_at": "08:00",
        "enabled": True,
    }
    assert cfg_svc.save_sign_config("solo_task", cfg) is True
    assert bridge.shadow_compare_task("solo_acc", "solo_task", cfg)["matched"] is True

    # 不传 account_name，按单匹配推断账号并写墓碑 + 删镜像
    assert cfg_svc.delete_sign_config("solo_task") is True
    assert sign_svc.is_wildcard_removed("solo_acc", "solo_task") is True
    assert (
        bridge.shadow_compare_task("solo_acc", "solo_task", cfg)["reason"]
        == "missing_in_orm"
    )


def test_save_and_delete_preserve_validation_and_return_semantics(isolated_env):
    from backend.services.config import ConfigService

    cfg_svc = ConfigService()

    # 非法名称仍抛 ValueError
    with pytest.raises(ValueError):
        cfg_svc.save_sign_config("../bad", {"account_name": "acc1"})
    with pytest.raises(ValueError):
        cfg_svc.save_sign_config("ok_task", {"account_name": "../bad"})
    with pytest.raises(ValueError):
        cfg_svc.delete_sign_config("../bad")

    # 不存在路径删除返回 False
    assert cfg_svc.delete_sign_config("nonexistent_task") is False
    assert cfg_svc.delete_sign_config("nonexistent_task", account_name="acc1") is False

    # 多账号重名未指定 account_name 抛 ValueError
    assert (
        cfg_svc.save_sign_config("dup", {"account_name": "a1", "enabled": True}) is True
    )
    assert (
        cfg_svc.save_sign_config("dup", {"account_name": "a2", "enabled": True}) is True
    )
    with pytest.raises(ValueError):
        cfg_svc.delete_sign_config("dup")


def test_concurrent_save_and_update_do_not_corrupt_or_drift(isolated_env):
    """并发 ConfigService.save_sign_config 与 SignTaskService.update_task 串行互斥不丢完整性。"""
    from backend.infrastructure.persistence import get_persistence_bridge
    from backend.services.config import ConfigService
    from backend.services.sign_tasks import SignTaskService

    cfg_svc = ConfigService()
    sign_svc = SignTaskService()
    bridge = get_persistence_bridge()

    sign_svc.create_task(
        task_name="concurrent_task",
        account_name="acc1",
        account_names=["acc1"],
        sign_at="08:00",
        chats=[{"chat_id": 200, "actions": [{"action": 1, "text": "init"}]}],
    )

    errors: list[Exception] = []

    def _import_loop():
        try:
            for i in range(8):
                cfg_svc.save_sign_config(
                    "concurrent_task",
                    {
                        "account_name": "acc1",
                        "account_names": ["acc1"],
                        "sign_at": f"08:{i:02d}",
                        "enabled": True,
                        "chats": [
                            {
                                "chat_id": 200,
                                "actions": [{"action": 1, "text": f"imp-{i}"}],
                            }
                        ],
                    },
                )
        except Exception as exc:
            errors.append(exc)

    def _update_loop():
        try:
            for i in range(8):
                sign_svc.update_task(
                    "concurrent_task",
                    account_name="acc1",
                    sign_at=f"09:{i:02d}",
                    enabled=(i % 2 == 0),
                )
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=_import_loop)
    t2 = threading.Thread(target=_update_loop)
    t1.start()
    t2.start()
    t1.join(timeout=15)
    t2.join(timeout=15)

    assert not errors
    disk_cfg = json.loads(
        (cfg_svc.signs_dir / "acc1" / "concurrent_task" / "config.json").read_text(
            encoding="utf-8"
        )
    )
    assert isinstance(disk_cfg, dict)
    # 最终磁盘配置与 ORM 镜像必须一致（说明写锁将磁盘写与镜像同步串行化，无错位漂移）
    assert (
        bridge.shadow_compare_task("acc1", "concurrent_task", disk_cfg)["matched"]
        is True
    )
