import asyncio
from datetime import datetime, timedelta, timezone
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from backend.services import ai_group_reply_reminders as reminders
from tg_signer.core.ai_group_reply import edit_group_reply_state, read_group_reply_state

ACCOUNT = "tester"
CHAT_ID = -100123
START = datetime(2026, 1, 1, tzinfo=timezone.utc)
SETTINGS = {"wecom_webhook_url": "https://example.test/wecom"}


def _task(chat_options=None, **options):
    return {
        "account_name": ACCOUNT,
        "name": "周例签到",
        "chats": [
            {
                "chat_id": CHAT_ID,
                **(
                    {"actions": [{"action": 12, "remind_after_days": 25}]}
                    if chat_options is None
                    else chat_options
                ),
            }
        ],
        "notify_channel_ids": ["wecom"],
        **options,
    }


def _set_last_success(workdir, time, *, chat_id=CHAT_ID):
    with edit_group_reply_state(workdir, ACCOUNT, chat_id) as state:
        state["last_success_at"] = time.isoformat()
        state["last_success_message_id"] = 10


@pytest.mark.asyncio
async def test_reminder_at_threshold_once_per_successful_send(tmp_path, monkeypatch):
    notify = AsyncMock(return_value=True)
    monkeypatch.setattr(reminders, "dispatch_matrix_notification", notify)
    task = _task()
    due = START + timedelta(days=25)
    _set_last_success(tmp_path, START)

    await reminders.check_ai_group_reply_reminders(
        tmp_path, [task], SETTINGS, now=due - timedelta(seconds=1)
    )
    notify.assert_not_awaited()
    await reminders.check_ai_group_reply_reminders(tmp_path, [task], SETTINGS, now=due)
    await reminders.check_ai_group_reply_reminders(
        tmp_path, [task], SETTINGS, now=due + timedelta(days=1)
    )
    notify.assert_awaited_once_with(
        SETTINGS,
        title="⏰ 群聊活跃提醒",
        fields=[
            ("账号", ACCOUNT),
            ("任务", "周例签到"),
            ("群", str(CHAT_ID)),
            ("上次成功发言 (UTC)", START.isoformat()),
            ("提示", "距上次成功发言已满 25 天，请手动参与群聊。"),
        ],
        channel_ids=["wecom"],
    )
    assert read_group_reply_state(tmp_path, ACCOUNT, CHAT_ID)["reminders"] == {
        task["name"]: {
            "last_success_at": START.isoformat(),
            "reminded_at": due.isoformat(),
        }
    }

    new_success = due + timedelta(days=3)
    _set_last_success(tmp_path, new_success)
    await reminders.check_ai_group_reply_reminders(
        tmp_path, [task], SETTINGS, now=new_success + timedelta(days=24)
    )
    assert notify.await_count == 1
    await reminders.check_ai_group_reply_reminders(
        tmp_path, [task], SETTINGS, now=new_success + timedelta(days=25)
    )
    assert notify.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "chat_options",
    [
        {
            "steps": [
                {"step_id": "a", "action_type": 12, "config": {"remind_after_days": 5}}
            ],
            "initial_step_id": "a",
        },
        {
            "steps": [
                {
                    "step_id": "a",
                    "node_type": "action",
                    "action_type": 12,
                    "params": {"remind_after_days": 5},
                }
            ]
        },
        {
            "flow_graph": {
                "entry_node_id": "parallel",
                "nodes": {
                    "parallel": {
                        "node_type": "parallel",
                        "branches": [
                            {
                                "entry_node_id": "branch",
                                "nodes": {
                                    "branch": {
                                        "action_type": "AI_GROUP_REPLY",
                                        "params": {"remind_after_days": 5},
                                    }
                                },
                            }
                        ],
                    }
                },
            }
        },
    ],
)
async def test_reminders_use_config_from_workflows_and_nested_graphs(
    tmp_path, monkeypatch, chat_options
):
    notify = AsyncMock(return_value=True)
    monkeypatch.setattr(reminders, "dispatch_matrix_notification", notify)
    _set_last_success(tmp_path, START)

    await reminders.check_ai_group_reply_reminders(
        tmp_path,
        [_task(chat_options, notify_channel_ids=[])],
        SETTINGS,
        now=START + timedelta(days=5),
    )
    notify.assert_awaited_once()
    assert notify.await_args.kwargs["channel_ids"] is None


@pytest.mark.asyncio
async def test_reminders_skip_disabled_unconfigured_and_never_sent_groups(
    tmp_path, monkeypatch
):
    notify = AsyncMock(return_value=True)
    monkeypatch.setattr(reminders, "dispatch_matrix_notification", notify)
    due = START + timedelta(days=30)
    await reminders.check_ai_group_reply_reminders(
        tmp_path, [_task()], SETTINGS, now=due
    )
    _set_last_success(tmp_path, START)
    await reminders.check_ai_group_reply_reminders(
        tmp_path,
        [
            _task(enabled=False),
            _task({"actions": [{"action": 12}]}),
            _task({"actions": [{"action": 1, "remind_after_days": 25}]}),
            _task(notify_channel_ids=["discord"]),
        ],
        SETTINGS,
        now=due,
    )
    await reminders.check_ai_group_reply_reminders(
        tmp_path,
        [_task()],
        {**SETTINGS, "telegram_bot_quiet_hours_enabled": True},
        now=due,
    )
    notify.assert_not_awaited()
    assert not read_group_reply_state(tmp_path, ACCOUNT, CHAT_ID)["reminders"]


@pytest.mark.asyncio
async def test_dispatch_failure_does_not_stop_later_reminders(
    tmp_path, monkeypatch, caplog
):
    notify = AsyncMock(side_effect=[OSError("private data"), True])
    monkeypatch.setattr(reminders, "dispatch_matrix_notification", notify)
    _set_last_success(tmp_path, START)

    await reminders.check_ai_group_reply_reminders(
        tmp_path,
        [_task(name="task1"), _task(name="task2")],
        SETTINGS,
        now=START + timedelta(days=25),
    )
    assert notify.await_count == 2
    assert list(read_group_reply_state(tmp_path, ACCOUNT, CHAT_ID)["reminders"]) == [
        "task2"
    ]
    assert "群聊活跃提醒检查失败 (OSError)" in caplog.text
    assert "private data" not in caplog.text


@pytest.mark.asyncio
async def test_success_during_notification_does_not_stamp_new_cycle(
    tmp_path, monkeypatch
):
    due = START + timedelta(days=25)
    _set_last_success(tmp_path, START)

    async def notify(*args, **kwargs):
        _set_last_success(tmp_path, due)
        return True

    monkeypatch.setattr(reminders, "dispatch_matrix_notification", notify)
    await reminders.check_ai_group_reply_reminders(
        tmp_path, [_task()], SETTINGS, now=due
    )

    state = read_group_reply_state(tmp_path, ACCOUNT, CHAT_ID)
    assert state["last_success_at"] == due.isoformat()
    assert not state["reminders"]


@pytest.mark.asyncio
async def test_maintenance_runs_reminders_after_cleanup_failure(
    tmp_path, monkeypatch, caplog
):
    from backend.scheduler import _job_maintenance

    def fail_cleanup():
        raise OSError("cleanup failed")

    tasks = [_task()]
    service = SimpleNamespace(
        workdir=tmp_path,
        _cleanup_old_logs=fail_cleanup,
        alist_tasks=AsyncMock(return_value=tasks),
    )
    check = AsyncMock(side_effect=OSError("reminder failed"))
    monkeypatch.setattr(
        "backend.services.sign_tasks.get_sign_task_service", lambda: service
    )
    monkeypatch.setattr(
        "backend.services.config.get_config_service",
        lambda: SimpleNamespace(get_global_settings=lambda: SETTINGS),
    )
    monkeypatch.setattr(
        "backend.services.durable_execution.prune_durable_run_history", lambda: 0
    )
    monkeypatch.setattr(reminders, "check_ai_group_reply_reminders", check)

    await _job_maintenance()

    check.assert_awaited_once_with(tmp_path, tasks, SETTINGS)
    assert "cleanup failed" in caplog.text
    assert "群聊活跃提醒检查失败 (OSError)" in caplog.text


@pytest.mark.asyncio
async def test_maintenance_defers_check_until_quiet_hours_end(monkeypatch):
    from backend import scheduler

    settings = {
        **SETTINGS,
        "timezone": "Asia/Shanghai",
        "telegram_bot_quiet_hours_enabled": True,
        "telegram_bot_quiet_hours_end": "07:30",
    }
    schedule = Mock()
    monkeypatch.setattr(scheduler, "scheduler", schedule)
    monkeypatch.setattr(
        "backend.utils.time.utc_now", lambda: START - timedelta(hours=4)
    )
    monkeypatch.setattr(
        "backend.services.config.get_config_service",
        lambda: SimpleNamespace(get_global_settings=lambda: settings),
    )
    await scheduler._job_group_reply_reminders()

    schedule.add_job.assert_called_once()
    args, kwargs = schedule.add_job.call_args
    assert args == (scheduler._job_group_reply_reminders,)
    assert kwargs["trigger"].run_date == START - timedelta(minutes=30)
    assert kwargs["replace_existing"]


@pytest.mark.asyncio
async def test_all_webhooks_down_is_retried_on_next_maintenance(tmp_path, monkeypatch):
    from backend.services import push_notifications

    send = AsyncMock(side_effect=[OSError("offline"), None])
    monkeypatch.setattr(push_notifications, "send_wecom_message", send)
    _set_last_success(tmp_path, START)
    for attempt in range(3):
        await reminders.check_ai_group_reply_reminders(
            tmp_path, [_task()], SETTINGS, now=START + timedelta(days=25 + attempt)
        )
        state = read_group_reply_state(tmp_path, ACCOUNT, CHAT_ID)
        assert bool(state["reminders"]) == (attempt > 0)
    assert send.await_count == 2


@pytest.mark.asyncio
async def test_concurrent_checks_reserve_cycle_before_notification(
    tmp_path, monkeypatch
):
    both_read = Barrier(2)
    due = START + timedelta(days=25)
    _set_last_success(tmp_path, START)

    def read_before_reservation(*args):
        state = read_group_reply_state(*args)
        both_read.wait(timeout=5)
        return state

    async def deliver(*args, **kwargs):
        state = read_group_reply_state(tmp_path, ACCOUNT, CHAT_ID)
        assert state["reminders"][_task()["name"]] == {
            "last_success_at": START.isoformat(),
            "reminded_at": due.isoformat(),
        }
        await asyncio.sleep(0)
        return True

    notify = AsyncMock(side_effect=deliver)
    monkeypatch.setattr(reminders, "read_group_reply_state", read_before_reservation)
    monkeypatch.setattr(reminders, "dispatch_matrix_notification", notify)
    await asyncio.wait_for(
        asyncio.gather(
            reminders.check_ai_group_reply_reminders(
                tmp_path, [_task()], SETTINGS, now=due
            ),
            reminders.check_ai_group_reply_reminders(
                tmp_path, [_task()], SETTINGS, now=due
            ),
        ),
        timeout=10,
    )
    notify.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_delivery_releases_reservation_for_retry(tmp_path, monkeypatch):
    notify = AsyncMock(side_effect=[False, True])
    monkeypatch.setattr(reminders, "dispatch_matrix_notification", notify)
    _set_last_success(tmp_path, START)
    due = START + timedelta(days=25)

    await reminders.check_ai_group_reply_reminders(
        tmp_path, [_task()], SETTINGS, now=due
    )
    assert read_group_reply_state(tmp_path, ACCOUNT, CHAT_ID)["reminders"] == {}
    await reminders.check_ai_group_reply_reminders(
        tmp_path, [_task()], SETTINGS, now=due
    )
    await reminders.check_ai_group_reply_reminders(
        tmp_path, [_task()], SETTINGS, now=due
    )
    assert notify.await_count == 2
    assert read_group_reply_state(tmp_path, ACCOUNT, CHAT_ID)["reminders"] == {
        _task()["name"]: {
            "last_success_at": START.isoformat(),
            "reminded_at": due.isoformat(),
        }
    }


@pytest.mark.asyncio
async def test_failed_delivery_does_not_release_new_cycle_reservation(
    tmp_path, monkeypatch
):
    due = START + timedelta(days=25)
    _set_last_success(tmp_path, START)
    newer = {
        "last_success_at": due.isoformat(),
        "reminded_at": (due + timedelta(days=25)).isoformat(),
    }

    async def deliver(*args, **kwargs):
        _set_last_success(tmp_path, due)
        with edit_group_reply_state(tmp_path, ACCOUNT, CHAT_ID) as state:
            state["reminders"][_task()["name"]] = newer
        return False

    monkeypatch.setattr(reminders, "dispatch_matrix_notification", deliver)
    await reminders.check_ai_group_reply_reminders(
        tmp_path, [_task()], SETTINGS, now=due
    )
    assert read_group_reply_state(tmp_path, ACCOUNT, CHAT_ID)["reminders"] == {
        _task()["name"]: newer
    }
