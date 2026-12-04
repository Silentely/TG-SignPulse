"""任务读取/更新必须保留全部持久化字段。

历史缺陷：``normalize_stored_task_fields`` 白名单漏掉 ``notify_channel_ids``
与 ``metric_rules``，导致：

1. ``get_task`` / ``list_tasks`` 返回的 SignTaskOut 里这两个字段恒为默认空值；
2. 执行路径 ``_load_task_config`` 拿不到它们 → 任务级通知渠道与自定义数值抽取
   规则在运行期完全不生效；
3. ``update_task`` 以读取结果作为合并基线，任何一次编辑都会把这两个字段
   用默认值覆盖写回，造成静默数据丢失。
"""

from __future__ import annotations

import json

import pytest

RULE = {"key": "points", "pattern": r"(\d+)\s*积分", "rank": 2, "unit": "分"}
# 落盘/归一化后的形态：source 缺省补 "reply"
STORED_RULE = {**RULE, "source": "reply"}


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("SIGN_TASK_FORCE_IN_MEMORY", "1")
    from backend.core import config as config_module
    from backend.services import sign_tasks as sign_tasks_module
    from backend.services.sign_tasks import get_sign_task_service

    config_module.get_settings.cache_clear()
    monkeypatch.setattr(sign_tasks_module, "_sign_task_service", None)
    monkeypatch.setattr(sign_tasks_module, "list_account_names", lambda: ["acc1"])
    svc = get_sign_task_service()
    monkeypatch.setattr(
        "backend.scheduler.add_or_update_sign_task_job", lambda *a, **kw: None
    )
    monkeypatch.setattr("backend.scheduler.remove_sign_task_job", lambda *a, **kw: None)
    svc.create_task(
        task_name="t1",
        account_name="acc1",
        account_names=["acc1"],
        sign_at="08:00",
        chats=[],
        notify_channel_ids=["wecom"],
        metric_rules=[RULE],
    )
    svc.invalidate_tasks_cache()
    return svc


def _config_path(service):
    return service.signs_dir / "acc1" / "t1" / "config.json"


def test_get_task_and_list_keep_channel_ids_and_metric_rules(service):
    task = service.get_task("t1", account_name="acc1")
    assert task["notify_channel_ids"] == ["wecom"]
    assert task["metric_rules"] == [STORED_RULE]

    listed = service.list_tasks()
    assert len(listed) == 1
    assert listed[0]["notify_channel_ids"] == ["wecom"]
    assert listed[0]["metric_rules"] == [STORED_RULE]


def test_runner_config_keeps_channel_ids_and_metric_rules(service):
    """执行路径（_load_task_config）必须看到这两个字段，否则运行期功能失效。"""
    task_dir = service.signs_dir / "acc1" / "t1"
    norm, raw = service._load_task_config(task_dir, return_raw=True)
    assert norm["notify_channel_ids"] == ["wecom"]
    assert norm["metric_rules"] == [STORED_RULE]
    assert raw["notify_channel_ids"] == ["wecom"]


def test_update_task_preserves_untouched_fields(service):
    """编辑其他字段不会把通知渠道与数值规则清空。"""
    service.update_task("t1", account_name="acc1", sign_at="09:00")

    stored = json.loads(_config_path(service).read_text(encoding="utf-8"))
    assert stored["sign_at"] == "09:00"
    assert stored["notify_channel_ids"] == ["wecom"]
    assert stored["metric_rules"] == [STORED_RULE]


def test_batch_style_partial_update_preserves_fields(service):
    """批量启停等只传 enabled 的局部更新同样不能抹掉这两个字段。"""
    service.update_task("t1", account_name="acc1", enabled=False)

    stored = json.loads(_config_path(service).read_text(encoding="utf-8"))
    assert stored["enabled"] is False
    assert stored["notify_channel_ids"] == ["wecom"]
    assert stored["metric_rules"] == [STORED_RULE]
