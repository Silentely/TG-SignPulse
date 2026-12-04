"""任务启停（PATCH /toggle-enabled）回归测试。

历史缺陷：``toggle_task_enabled`` 先以 ``invalidate_tasks_cache(account_name=...)``
调用了一个不接受该参数的方法，配置已翻转但请求固定抛 ``TypeError`` → 路由返回 500；
随后调度更新又 import 了不存在的 ``sign_task_crud_helpers``，被宽泛 except 吞掉，
启停状态与调度器长期不一致。
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest


@pytest.fixture
def service(tmp_path, monkeypatch):
    """构造绑定临时目录的真实 SignTaskService（不复用其他用例的单例）。"""
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path / "data"))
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
