"""任务启停（PATCH /toggle-enabled）回归测试。

历史缺陷：``toggle_task_enabled`` 先以 ``invalidate_tasks_cache(account_name=...)``
调用了一个不接受该参数的方法，配置已翻转但请求固定抛 ``TypeError`` → 路由返回 500；
随后调度更新又 import 了不存在的 ``sign_task_crud_helpers``，被宽泛 except 吞掉，
启停状态与调度器长期不一致。
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import AsyncMock

import pytest


@pytest.fixture
def service(isolated_env, monkeypatch):
    """构造绑定临时目录的真实 SignTaskService（不复用其他用例的单例）。"""
    monkeypatch.setenv("SIGN_TASK_FORCE_IN_MEMORY", "1")
    from backend.core import config as config_module
    from backend.services import sign_tasks as sign_tasks_module
    from backend.services.sign_tasks import get_sign_task_service

    config_module.get_settings.cache_clear()
    monkeypatch.setattr(sign_tasks_module, "_sign_task_service", None)
    monkeypatch.setattr(sign_tasks_module, "list_account_names", lambda: ["acc1"])
    svc = get_sign_task_service()
    svc.create_task(
        task_name="t1",
        account_name="acc1",
        account_names=["acc1"],
        sign_at="08:00",
        chats=[],
    )
    svc.invalidate_tasks_cache()
    return svc


def _config_path(service):
    return service.signs_dir / "acc1" / "t1" / "config.json"


def test_invalidate_tasks_cache_accepts_optional_account_name(service):
    """缓存失效方法兼容 account_name 关键字（服务层多处按此调用）。"""
    service._tasks_cache = [{"name": "stale"}]
    service._tasks_list_ttl.set("all", [{"name": "stale"}])
    service.invalidate_tasks_cache(account_name="acc1")
    assert service._tasks_cache is None
    assert service._tasks_list_ttl.get("all") is None


def test_toggle_task_enabled_flips_config_and_schedules(service, monkeypatch):
    """翻转状态：配置落盘翻转、返回最新任务、调度按 enabled=False 撤销。"""
    calls: list[tuple] = []
    monkeypatch.setattr(
        "backend.scheduler.add_or_update_sign_task_job",
        lambda *a, **kw: calls.append(("add_or_update", a, kw)),
    )
    monkeypatch.setattr(
        "backend.scheduler.remove_sign_task_job",
        lambda *a, **kw: calls.append(("remove", a, kw)),
    )

    out = service.toggle_task_enabled(account_name="acc1", task_name="t1")

    assert out["enabled"] is False
    stored = json.loads(_config_path(service).read_text(encoding="utf-8"))
    assert stored["enabled"] is False
    # 调度必须被同步到新状态（add_or_update 会在 enabled=False 时撤销 job）
    assert [c[0] for c in calls] == ["add_or_update"]
    assert calls[0][2]["enabled"] is False

    # 再翻回来同样不报错
    out2 = service.toggle_task_enabled(account_name="acc1", task_name="t1")
    assert out2["enabled"] is True
    assert (
        json.loads(_config_path(service).read_text(encoding="utf-8"))["enabled"] is True
    )


def test_toggle_endpoint_returns_success(service, monkeypatch):
    """路由层：PATCH /toggle-enabled 不再因服务层 TypeError 返回 500。"""
    from fastapi import BackgroundTasks

    from backend.api.routes import sign_tasks_v2

    monkeypatch.setattr(sign_tasks_v2, "get_sign_task_service", lambda: service)
    monkeypatch.setattr(
        sign_tasks_v2, "_safe_background_sync", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        "backend.scheduler.add_or_update_sign_task_job", lambda *a, **kw: None
    )
    monkeypatch.setattr("backend.scheduler.remove_sign_task_job", lambda *a, **kw: None)

    result = sign_tasks_v2.toggle_sign_task_enabled(
        task_name="t1",
        background_tasks=BackgroundTasks(),
        account_name="acc1",
    )
    assert result["enabled"] is False


@pytest.mark.parametrize("account_hint", ["acc2", "", "*"])
@pytest.mark.parametrize("wildcard", [False, True])
def test_toggle_endpoint_updates_only_shared_copies(
    service, monkeypatch, memory_session_local, account_hint, wildcard
):
    from fastapi import BackgroundTasks

    from backend.api.routes import sign_tasks_v2
    from backend.infrastructure.persistence import UnitOfWork

    monkeypatch.setattr(
        "backend.services.sign_tasks.list_account_names", lambda: ["acc1", "acc2"]
    )
    monkeypatch.setattr(sign_tasks_v2, "get_sign_task_service", lambda: service)
    calls = []
    monkeypatch.setattr(
        "backend.scheduler.add_or_update_sign_task_job",
        lambda account, name, cron, **kwargs: calls.append(
            (account, kwargs["enabled"])
        ),
    )
    service.create_task(
        task_name="shared",
        account_name="acc1",
        account_names=["*"] if wildcard else ["acc1", "acc2"],
        sign_at="08:00",
        chats=[],
    )
    if not wildcard:
        service.create_task(
            task_name="shared", account_name="z-independent", sign_at="09:00", chats=[]
        )
    # Each copy can have its own runtime state. The toggle must only edit enabled.
    paths = [
        service.signs_dir / acc / "shared" / "config.json" for acc in ("acc1", "acc2")
    ]
    original = []
    for index, path in enumerate(paths):
        cfg = json.loads(path.read_text(encoding="utf-8"))
        cfg["account_local_test_value"] = index
        path.write_text(json.dumps(cfg), encoding="utf-8")
        original.append(cfg)
    calls.clear()

    output = sign_tasks_v2.toggle_sign_task_enabled(
        "shared", BackgroundTasks(), account_name=account_hint
    )

    assert output["enabled"] is False
    assert output["account_name"] == (
        account_hint if account_hint == "acc2" else "acc1"
    )
    for path, config in zip(paths, original, strict=True):
        assert json.loads(path.read_text(encoding="utf-8")) == {
            **config,
            "enabled": False,
        }
    if not wildcard:
        assert (
            service.get_task("shared", account_name="z-independent")["enabled"] is True
        )
    assert sorted(calls) == [("acc1", False), ("acc2", False)]
    with UnitOfWork(memory_session_local) as uow:
        assert not uow.tasks.get_by_key("acc1", "shared").enabled
        assert not uow.tasks.get_by_key("acc2", "shared").enabled


def test_toggle_group_undoes_partial_json_write(service, monkeypatch):
    from backend.services import sign_task_crud

    service.create_task(
        task_name="shared",
        account_name="acc1",
        account_names=["acc1", "acc2"],
        sign_at="08:00",
        chats=[],
    )
    paths = [
        service.signs_dir / acc / "shared" / "config.json" for acc in ("acc1", "acc2")
    ]
    before = [path.read_bytes() for path in paths]
    write = sign_task_crud.write_json_atomic

    def fail_second(path, config):
        if path == paths[1]:
            raise OSError("disk error")
        write(path, config)

    monkeypatch.setattr(sign_task_crud, "write_json_atomic", fail_second)
    with pytest.raises(OSError, match="disk error"):
        service.toggle_task_enabled(account_name="acc1", task_name="shared")
    assert [path.read_bytes() for path in paths] == before


def test_concurrent_toggles_from_different_accounts_flip_the_group_twice(service):
    service.create_task(
        task_name="shared",
        account_name="acc1",
        account_names=["acc1", "acc2"],
        sign_at="08:00",
        chats=[],
    )
    started = Barrier(2)

    def toggle(account):
        started.wait(timeout=5)
        return service.toggle_task_enabled(account_name=account, task_name="shared")

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(toggle, ("acc1", "acc2")))

    assert sorted(result["enabled"] for result in responses) == [False, True]
    for account in ("acc1", "acc2"):
        assert service.get_task("shared", account_name=account)["enabled"] is True


def test_toggle_with_account_whitespace_updates_every_copy(service):
    from fastapi import BackgroundTasks

    from backend.api.routes import sign_tasks_v2

    service.create_task(
        task_name="shared",
        account_name="acc1",
        account_names=["acc1", "  acc 2  "],
        sign_at="08:00",
        chats=[],
    )
    assert service is sign_tasks_v2.get_sign_task_service()

    sign_tasks_v2.toggle_sign_task_enabled(
        "shared", BackgroundTasks(), account_name="  acc 2  "
    )

    assert _stored_enabled(service, "shared", "acc1", "acc 2") == {
        "acc1": False,
        "acc 2": False,
    }


def _stored_enabled(service, task_name, *accounts):
    return {
        account: json.loads(
            (service.signs_dir / account / task_name / "config.json").read_text(
                encoding="utf-8"
            )
        )["enabled"]
        for account in accounts
    }


def test_toggle_during_wildcard_expansion_uses_current_state(service, monkeypatch):
    from backend.services import sign_tasks
    from backend.services.task_config_io import update_task_config

    service.create_task(
        task_name="shared",
        account_name="acc1",
        account_names=["*"],
        sign_at="08:00",
        chats=[],
    )
    pre_expansion_cache = service.list_tasks()
    monkeypatch.setattr(sign_tasks, "list_account_names", lambda: ["acc1", "acc2"])
    source = service.signs_dir / "acc1" / "shared" / "config.json"
    read_config = sign_tasks.read_json_safe
    toggled = False

    def interleave_toggle(path, default=None):
        nonlocal toggled
        snapshot = read_config(path, default=default)
        if path == source and not toggled:
            toggled = True
            # Deliver the disable after the expansion has read the source, but
            # before it creates the copy for the newly registered account.
            service.toggle_task_enabled(account_name="acc1", task_name="shared")
        return snapshot

    monkeypatch.setattr(sign_tasks, "read_json_safe", interleave_toggle)
    service._expand_wildcard_tasks()

    assert toggled
    assert _stored_enabled(service, "shared", "acc1", "acc2") == {
        "acc1": False,
        "acc2": False,
    }

    service.toggle_task_enabled(account_name="acc1", task_name="shared")
    # 模拟旧版操作只禁用展开出来的一份，再从另一份发起启停。
    update_task_config(
        service.signs_dir / "acc2" / "shared" / "config.json",
        lambda current: {**current, "enabled": False},
        validate=lambda _: None,
    )
    service.toggle_task_enabled(account_name="acc1", task_name="shared")
    assert _stored_enabled(service, "shared", "acc1", "acc2") == {
        "acc1": False,
        "acc2": False,
    }

    # 列表缓存仍只有扩展前的 acc1 时，启停也必须识别磁盘上的两份副本。
    service._tasks_list_ttl.set("all", pre_expansion_cache)
    service.toggle_task_enabled(account_name="acc2", task_name="shared")
    assert _stored_enabled(service, "shared", "acc1", "acc2") == {
        "acc1": True,
        "acc2": True,
    }


def test_legacy_wildcard_copies_are_separate_from_a_same_name_standalone_task(
    service, monkeypatch
):
    service.create_task(
        task_name="shared",
        account_name="acc1",
        account_names=["*"],
        sign_at="08:00",
        chats=[],
    )
    monkeypatch.setattr(
        "backend.services.sign_tasks.list_account_names", lambda: ["acc1", "acc2"]
    )
    service._expand_wildcard_tasks()
    service.create_task(
        task_name="shared", account_name="standalone", sign_at="09:00", chats=[]
    )

    service.toggle_task_enabled(account_name="standalone", task_name="shared")
    for account in ("acc1", "acc2"):
        assert service.get_task("shared", account_name=account)["enabled"] is True
    service.toggle_task_enabled(account_name="acc1", task_name="shared")
    for account in ("acc1", "acc2", "standalone"):
        assert service.get_task("shared", account_name=account)["enabled"] is False


def test_clone_endpoint_preserves_notify_and_metric_fields(service, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.api.routes import sign_tasks_v2
    from backend.core.auth import get_current_user

    monkeypatch.setattr(sign_tasks_v2, "get_sign_task_service", lambda: service)
    app = FastAPI()
    app.include_router(sign_tasks_v2.router, prefix="/sign-tasks")
    app.dependency_overrides[get_current_user] = lambda: {"username": "admin"}
    source = service.create_task(
        task_name="source",
        account_name="acc1",
        sign_at="08:00",
        chats=[],
        notify_channel_ids=["wecom", "feishu"],
        template_id="template-a",
        metric_rules=[{"key": "points", "pattern": r"(\d+)"}],
    )
    with TestClient(app) as client:
        response = client.post(
            "/sign-tasks/source/clone",
            json={"new_name": "copy", "account_name": "acc1"},
        )
        assert response.status_code == 201, response.text
        out = response.json()
        assert out["name"] == "copy"
        stored = service.get_task("copy", account_name="acc1")
        for key in ("notify_channel_ids", "template_id", "metric_rules"):
            assert out[key] == stored[key] == source[key]
