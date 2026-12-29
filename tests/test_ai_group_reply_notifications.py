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
