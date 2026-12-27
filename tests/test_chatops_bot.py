import asyncio
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from backend.services.chatops_bot import TelegramChatOpsWorker


async def _noop_sleep(_seconds):
    return None


@pytest.mark.asyncio
async def test_chatops_help_command():
    worker = TelegramChatOpsWorker()
    with patch(
        "backend.services.chatops_bot.send_telegram_bot_message", new_callable=AsyncMock
    ) as mock_send:
        await worker.handle_command("dummy_token", "12345", "/help", {})
        mock_send.assert_called_once()
        text = mock_send.call_args[1]["text"]
        assert "/status" in text
        assert "/run" in text


@pytest.mark.asyncio
async def test_chatops_status_command():
    worker = TelegramChatOpsWorker()
    with (
        patch(
            "backend.services.chatops_bot.send_telegram_bot_message",
            new_callable=AsyncMock,
        ) as mock_send,
        patch("backend.services.sign_tasks.get_sign_task_service") as mock_svc,
        patch("backend.services.telegram.get_telegram_service") as mock_acc_svc,
    ):
        mock_svc.return_value.alist_tasks = AsyncMock(return_value=[{"name": "task1"}])
        mock_svc.return_value.list_active_runs.return_value = []
        mock_acc_svc.return_value.list_accounts.return_value = ["acc1"]

        await worker.handle_command("dummy_token", "12345", "/status", {})
        mock_send.assert_called_once()
        text = mock_send.call_args[1]["text"]
        assert "系统运行状态" in text
        assert "总账号数" in text


@pytest.mark.asyncio
async def test_chatops_run_command():
    worker = TelegramChatOpsWorker()
    with (
        patch(
            "backend.services.chatops_bot.send_telegram_bot_message",
            new_callable=AsyncMock,
        ) as mock_send,
        patch("backend.services.sign_tasks.get_sign_task_service") as mock_svc,
    ):
        mock_svc.return_value.alist_tasks = AsyncMock(
            return_value=[{"name": "my_sign", "account_name": "acc1"}]
        )
        mock_svc.return_value.run_task_with_logs = AsyncMock()

        # 无参数提示
        await worker.handle_command("dummy_token", "12345", "/run", {})
        assert "请指定任务名称" in mock_send.call_args[1]["text"]

        # 正常触发
        await worker.handle_command("dummy_token", "12345", "/run my_sign", {})
        assert "已触发任务执行" in mock_send.call_args[1]["text"]


class TestChatOpsSenderBinding:
    """_poll_loop 鉴权：chat_id 与发送者 user_id 必须同时满足才放行。"""

    @staticmethod
    def _update(chat_id, text, from_id=None):
        msg = {"chat": {"id": chat_id}, "text": text}
        if from_id is not None:
            msg["from"] = {"id": from_id}
        return {"update_id": 1, "message": msg}

    @staticmethod
    def _settings(**overrides):
        base = {
            "telegram_bot_token": "tok",
            "telegram_bot_chat_id": "555",
            "telegram_bot_chatops_enabled": True,
            "telegram_bot_admin_user_ids": "111, 222",
        }
        base.update(overrides)
        return base

    def _run_one_poll(self, updates, settings, monkeypatch, handler=None):
        """跑一轮轮询：第一次 getUpdates 后即把 _running 置 False 结束循环。"""
        import asyncio

        worker = TelegramChatOpsWorker()
        handled = []

        async def _fake_handle(*args, **kwargs):
            handled.append(args)

        worker.handle_command = handler or _fake_handle

        class _Resp:
            status_code = 200

            def json(self):
                return {"result": updates}

        class _Client:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return None

            async def aclose(self):
                return None

            async def get(self, url, params=None):
                # 成功路径没有 sleep，只能在这里作为迭代边界收敛循环
                worker._running = False
                return _Resp()

        monkeypatch.setattr(
            "backend.services.chatops_bot.httpx.AsyncClient", _Client, raising=False
        )

        # 轮询成功路径没有 sleep，失败/禁用路径才有；两侧都要能收敛循环，
        # 否则 _running 永为 True 会无限空转
        async def _bounded_sleep(_seconds):
            worker._running = False

        monkeypatch.setattr(
            "backend.services.chatops_bot.asyncio.sleep",
            _bounded_sleep,
            raising=False,
        )

        class _Cfg:
            def get_global_settings(self):
                return settings

            def get_global_proxy(self):
                return None

        monkeypatch.setattr(
            "backend.services.config.get_config_service",
            lambda: _Cfg(),
            raising=False,
        )

        original = worker._running
        worker._running = True
        try:
            asyncio.get_event_loop().run_until_complete(worker._poll_loop())
        finally:
            worker._running = original
        return handled

    def test_whitelisted_sender_is_accepted(self, monkeypatch):
        handled = self._run_one_poll(
            [self._update("555", "/status", from_id=222)], self._settings(), monkeypatch
        )
        assert len(handled) == 1

    def test_non_whitelisted_sender_is_dropped(self, monkeypatch):
        handled = self._run_one_poll(
            [self._update("555", "/run my_sign", from_id=999)],
            self._settings(),
            monkeypatch,
        )
        assert handled == []

    def test_missing_sender_id_is_dropped(self, monkeypatch):
        handled = self._run_one_poll(
            [self._update("555", "/status")], self._settings(), monkeypatch
        )
        assert handled == []

    def test_mismatched_chat_id_is_still_dropped(self, monkeypatch):
        handled = self._run_one_poll(
            [self._update("777", "/status", from_id=222)],
            self._settings(),
            monkeypatch,
        )
        assert handled == []

    def test_disabled_chatops_drops_everything(self, monkeypatch):
        handled = self._run_one_poll(
            [self._update("555", "/status", from_id=111)],
            self._settings(telegram_bot_chatops_enabled=False),
            monkeypatch,
        )
        assert handled == []

    def test_command_failure_log_is_sanitized(self, monkeypatch, caplog):
        """命令处理抛出的推送异常含 Bot Token URL，落日志前必须脱敏。"""
        token = "123456789:AAHsecretTOKENvalue"

        async def _failing_handle(*args, **kwargs):
            request = httpx.Request(
                "POST", f"https://api.telegram.org/bot{token}/sendMessage"
            )
            httpx.Response(400, request=request).raise_for_status()

        with caplog.at_level("WARNING", logger="backend.chatops_bot"):
            self._run_one_poll(
                [self._update("555", "/status", from_id=222)],
                self._settings(),
                monkeypatch,
                handler=_failing_handle,
            )

        assert any("处理 ChatOps 命令" in r.message for r in caplog.records)
        assert token not in caplog.text
        assert "bot[REDACTED]" in caplog.text

    def test_empty_admin_whitelist_drops_everything(self, monkeypatch):
        handled = self._run_one_poll(
            [self._update("555", "/status", from_id=111)],
            self._settings(telegram_bot_admin_user_ids=""),
            monkeypatch,
        )
        assert handled == []

    def test_whitelist_accepts_semicolon_and_whitespace_separators(self, monkeypatch):
        handled = self._run_one_poll(
            [self._update("555", "/status", from_id=333)],
            self._settings(telegram_bot_admin_user_ids="111; 333\t444"),
            monkeypatch,
        )
        assert len(handled) == 1


class TestChatOpsHtmlEscaping:
    @pytest.mark.asyncio
    async def test_run_unknown_task_escapes_markup(self):
        from unittest.mock import AsyncMock, patch

        worker = TelegramChatOpsWorker()
        with (
            patch(
                "backend.services.chatops_bot.send_telegram_bot_message",
                new_callable=AsyncMock,
            ) as mock_send,
            patch("backend.services.sign_tasks.get_sign_task_service") as mock_svc,
        ):
            mock_svc.return_value.alist_tasks = AsyncMock(return_value=[])
            await worker.handle_command("tok", "555", "/run <b>pwned</b>", {})
            text = mock_send.call_args[1]["text"]
            assert "&lt;b&gt;pwned&lt;/b&gt;" in text
            assert "<b>pwned</b>" not in text

    @pytest.mark.asyncio
    async def test_run_success_escapes_task_and_account_markup(self):
        from unittest.mock import AsyncMock, patch

        worker = TelegramChatOpsWorker()
        with (
            patch(
                "backend.services.chatops_bot.send_telegram_bot_message",
                new_callable=AsyncMock,
            ) as mock_send,
            patch("backend.services.sign_tasks.get_sign_task_service") as mock_svc,
        ):
            mock_svc.return_value.alist_tasks = AsyncMock(
                return_value=[{"name": "task<&", "account_name": "acc>"}]
            )
            mock_svc.return_value.run_task_with_logs = AsyncMock()
            await worker.handle_command("tok", "555", "/run task<&", {})
            text = mock_send.call_args[1]["text"]
            assert "&lt;&amp;" in text
            assert "acc&gt;" in text
            assert "<code>task<&</code>" not in text


@pytest.mark.asyncio
async def test_chatops_ping_command():
    worker = TelegramChatOpsWorker()
    with patch(
        "backend.services.chatops_bot.send_telegram_bot_message", new_callable=AsyncMock
    ) as mock_send:
        await worker.handle_command("dummy_token", "12345", "/ping", {})
        mock_send.assert_called_once()
        text = mock_send.call_args[1]["text"]
        assert "Pong!" in text


@pytest.mark.asyncio
async def test_chatops_unknown_command_fallback():
    worker = TelegramChatOpsWorker()
    with patch(
        "backend.services.chatops_bot.send_telegram_bot_message", new_callable=AsyncMock
    ) as mock_send:
        await worker.handle_command("dummy_token", "12345", "/unknown_action", {})
        mock_send.assert_called_once()
        text = mock_send.call_args[1]["text"]
        assert "未知指令" in text
        assert "/help" in text


@pytest.mark.asyncio
async def test_chatops_run_retains_strong_background_task_ref_and_cleans_up():
    worker = TelegramChatOpsWorker()
    with (
        patch(
            "backend.services.chatops_bot.send_telegram_bot_message",
            new_callable=AsyncMock,
        ),
        patch("backend.services.sign_tasks.get_sign_task_service") as mock_svc,
    ):
        finish_event = asyncio.Event()

        async def _fake_run(*args, **kwargs):
            await finish_event.wait()

        mock_svc.return_value.alist_tasks = AsyncMock(
            return_value=[{"name": "long_task", "account_name": "acc1"}]
        )
        mock_svc.return_value.run_task_with_logs = _fake_run

        await worker.handle_command("dummy_token", "12345", "/run long_task", {})
        # 验证后台任务被集合强引用
        assert len(worker._background_tasks) == 1
        task = next(iter(worker._background_tasks))
        assert not task.done()

        # 释放任务完成
        finish_event.set()
        await asyncio.sleep(0.01)
        # 验证任务完成回调自动从集合中移除
        assert len(worker._background_tasks) == 0


@pytest.mark.asyncio
async def test_chatops_stop_cancels_background_tasks():
    worker = TelegramChatOpsWorker()
    with (
        patch(
            "backend.services.chatops_bot.send_telegram_bot_message",
            new_callable=AsyncMock,
        ),
        patch("backend.services.sign_tasks.get_sign_task_service") as mock_svc,
    ):
        mock_svc.return_value.alist_tasks = AsyncMock(
            return_value=[{"name": "infinite_task", "account_name": "acc1"}]
        )
        mock_svc.return_value.run_task_with_logs = AsyncMock(
            side_effect=lambda *a: asyncio.sleep(100)
        )

        await worker.handle_command("dummy_token", "12345", "/run infinite_task", {})
        assert len(worker._background_tasks) == 1

        # 异步停止 Worker
        await worker.stop(timeout=1.0)
        assert len(worker._background_tasks) == 0


def test_extract_telegram_retry_after():
    from backend.services.chatops_bot import _extract_telegram_retry_after

    class _Resp:
        def __init__(self, data=None, headers=None):
            self._data = data or {}
            self.headers = headers or {}

        def json(self):
            return self._data

    # JSON parameters.retry_after
    resp1 = _Resp(
        data={"ok": False, "error_code": 429, "parameters": {"retry_after": 15}}
    )
    assert _extract_telegram_retry_after(resp1) == 15.0

    # Header Retry-After
    resp2 = _Resp(data=None, headers={"Retry-After": "25"})
    assert _extract_telegram_retry_after(resp2) == 25.0

    # 上限保护 (max 300)
    resp3 = _Resp(data={"parameters": {"retry_after": 9999}})
    assert _extract_telegram_retry_after(resp3) == 300.0

    # 无效响应
    resp4 = _Resp(data={"error": "other"})
    assert _extract_telegram_retry_after(resp4) is None
