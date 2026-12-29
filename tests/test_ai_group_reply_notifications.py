from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from backend.services import config, push_notifications
from backend.services.sign_task_backend import BackendUserSigner


@pytest.mark.asyncio
async def test_unsent_notification_uses_task_channels(monkeypatch):
    runner = SimpleNamespace(
        raw_task_config={"notify_channel_ids": ["discord"]},
        _account="account",
        task_name="daily",
        log=Mock(),
    )
    dispatch = AsyncMock(return_value=True)
    monkeypatch.setattr(
        config, "get_config_service", lambda: Mock(get_global_settings=lambda: {})
    )
    monkeypatch.setattr(push_notifications, "dispatch_matrix_notification", dispatch)
    await BackendUserSigner._notify_group_reply_unsent(
        runner, -123, "已跳过：没有可回复的消息"
    )
    fields = dict(dispatch.await_args.kwargs["fields"])
    assert fields["原因"] == "已跳过：没有可回复的消息"
    assert fields["群"] == "-123"
    assert dispatch.await_args.kwargs["channel_ids"] == ["discord"]


@pytest.mark.asyncio
@pytest.mark.parametrize("success", [True, False])
async def test_pending_reply_suppresses_duplicate_generic_notification(
    monkeypatch, success
):
    from backend.services import sign_task_notify
    from backend.services.sign_task_runner import _runner_send_notifications

    generic = AsyncMock()
    monkeypatch.setattr(sign_task_notify, "send_failure_notification", generic)
    monkeypatch.setattr(sign_task_notify, "send_success_notification", generic)
    await _runner_send_notifications(
        {
            "account_name": "account",
            "task_name": "daily",
            "success": success,
            "signer": SimpleNamespace(
                context=SimpleNamespace(group_reply_pending_notification=True)
            ),
        }
    )
    generic.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("resolved_during_quiet_hours", [False, True])
async def test_quiet_notification_is_retried_after_quiet_hours(
    tmp_path, monkeypatch, resolved_during_quiet_hours
):
    from backend.services import group_reply_notifications as notifications
    from tg_signer.core.ai_group_reply import (
        edit_group_reply_state,
        queue_pending_reply_notification,
        read_group_reply_state,
    )

    workdir, account, chat = tmp_path, "account", -123
    with edit_group_reply_state(workdir, account, chat) as state:
        state["handled"]["5"] = {"status": "pending", "at": "2026-12-27T23:00:00+00:00"}
    reason = "Telegram 发送结果不明"
    notice = {
        "account": account,
        "task": "daily",
        "reason": reason,
        "channels": ["discord"],
    }
    dispatch = AsyncMock(side_effect=[False, True])
    quiet = True
    monkeypatch.setattr(notifications, "is_in_quiet_hours", lambda _: quiet)
    monkeypatch.setattr(notifications, "dispatch_matrix_notification", dispatch)
    monkeypatch.setattr(
        notifications,
        "get_config_service",
        lambda: Mock(get_global_settings=lambda: {}),
    )

    queue_pending_reply_notification(workdir, account, chat, None, notice)
    await notifications.flush_group_reply_notifications(workdir)
    dispatch.assert_not_awaited()

    if resolved_during_quiet_hours:
        with edit_group_reply_state(workdir, account, chat) as state:
            state["handled"]["5"] = {
                "status": "replied",
                "at": "2026-12-27T23:00:04+00:00",
            }

    quiet = False
    await notifications.flush_group_reply_notifications(workdir)
    assert (
        len(read_group_reply_state(workdir, account, chat)["reply_notifications"]) == 1
    )
    await notifications.flush_group_reply_notifications(workdir)
    assert dict(dispatch.await_args.kwargs["fields"])["原因"] == reason
    state = read_group_reply_state(workdir, account, chat)
    assert not state["reply_notifications"]
    if not resolved_during_quiet_hours:
        assert state["handled"]["5"]["notification_sent"]

    queue_pending_reply_notification(workdir, account, chat, None, notice)
    await notifications.flush_group_reply_notifications(workdir)
    assert dispatch.await_count == 2
