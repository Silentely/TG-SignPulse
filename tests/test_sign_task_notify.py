"""sign_task_notify 通知与账号预检测试：配置门控、静默时段、失效标记与预检判定全分支。"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from backend.services import config as config_mod
from backend.services import push_notifications as push_mod
from backend.services import sign_task_notify
from backend.services import telegram as telegram_mod
from backend.services.push_notifications import _bot_config


class _FakeConfigService:
    def __init__(self, settings: dict):
        self._settings = settings

    def get_global_settings(self) -> dict:
        return dict(self._settings)


@pytest.fixture()
def notify_env(monkeypatch):
    """替换配置服务与推送发送层为可观察替身，返回环境句柄。"""

    settings = {
        "telegram_bot_notify_enabled": True,
        "telegram_bot_task_failure_enabled": True,
        "telegram_bot_token": "tok",
        "telegram_bot_chat_id": "chat",
        "telegram_bot_message_thread_id": "42",
    }
    sent: list[dict] = []
    successes: list[dict] = []

    monkeypatch.setattr(
        config_mod, "get_config_service", lambda: _FakeConfigService(settings)
    )

    async def _fake_send(**kwargs):
        sent.append(kwargs)

    async def _fake_success(cfg, *, account_name, task_name, message=""):
        successes.append(
            {
                "cfg": cfg,
                "account_name": account_name,
                "task_name": task_name,
                "message": message,
            }
        )

    monkeypatch.setattr(push_mod, "send_telegram_bot_message", _fake_send)
    monkeypatch.setattr(push_mod, "is_in_quiet_hours", lambda cfg: False)
    monkeypatch.setattr(push_mod, "send_task_success_notification", _fake_success)
    return SimpleNamespace(settings=settings, sent=sent, successes=successes)


class TestBotConfig:
    """Bot 凭据统一读取：token/chat_id 去空白、话题 ID 非法输入回落 None。"""

    @pytest.mark.parametrize(
        ("value", "expected"),
        [("42", 42), (7, 7), (None, None), ("", None), ("abc", None), ({}, None)],
    )
    def test_thread_id_parse(self, value, expected):
        _, _, thread_id = _bot_config({"telegram_bot_message_thread_id": value})
        assert thread_id == expected

    def test_token_chat_id_stripped(self):
        token, chat_id, _ = _bot_config(
            {
                "telegram_bot_token": "  tok  ",
                "telegram_bot_chat_id": " 123 ",
            }
        )
        assert token == "tok"
        assert chat_id == "123"

    def test_missing_keys_fallback_empty(self):
        token, chat_id, thread_id = _bot_config({})
        assert token == "" and chat_id == "" and thread_id is None


class TestSendFailureNotification:
    @pytest.mark.asyncio()
    async def test_notify_disabled_skips(self, notify_env):
        notify_env.settings["telegram_bot_notify_enabled"] = False
        await sign_task_notify.send_failure_notification(
            account_name="a", task_name="t", message="boom"
        )
        assert notify_env.sent == []

    @pytest.mark.asyncio()
    async def test_failure_flag_disabled_skips(self, notify_env):
        notify_env.settings["telegram_bot_task_failure_enabled"] = False
        await sign_task_notify.send_failure_notification(
            account_name="a", task_name="t", message="boom"
        )
        assert notify_env.sent == []

    @pytest.mark.asyncio()
    async def test_quiet_hours_skips(self, notify_env, monkeypatch):
        monkeypatch.setattr(push_mod, "is_in_quiet_hours", lambda cfg: True)
        await sign_task_notify.send_failure_notification(
            account_name="a", task_name="t", message="boom"
        )
        assert notify_env.sent == []

    @pytest.mark.asyncio()
    async def test_missing_token_skips(self, notify_env):
        notify_env.settings["telegram_bot_token"] = "  "
        await sign_task_notify.send_failure_notification(
            account_name="a", task_name="t", message="boom"
        )
        assert notify_env.sent == []

    @pytest.mark.asyncio()
    async def test_happy_path_builds_text_and_thread(self, notify_env):
        await sign_task_notify.send_failure_notification(
            account_name="acc1",
            task_name="daily",
            message="网络超时",
            last_target_message="bot 回复内容",
            flow_logs=[f"log-{i}" for i in range(25)],
        )
        assert len(notify_env.sent) == 1
        msg = notify_env.sent[0]
        assert msg["bot_token"] == "tok"
        assert msg["chat_id"] == "chat"
        assert msg["message_thread_id"] == 42
        text = msg["text"]
        assert "acc1" in text and "daily" in text and "网络超时" in text
        assert "bot 回复内容" in text
        # 日志只保留最后 20 行
        assert "log-24" in text and "log-5" in text and "log-4" not in text
        # 超出 20 行时提示截断，避免用户误以为日志不完整
        assert "仅保留最近 20 条流程日志" in text

    @pytest.mark.asyncio()
    async def test_failure_category_label_included(self, notify_env):
        """失败分类以可读中文标签进入通知，时间标注 UTC。"""
        await sign_task_notify.send_failure_notification(
            account_name="acc1",
            task_name="daily",
            message="flood wait 60s",
            failure_category="flood_wait",
        )
        assert len(notify_env.sent) == 1
        text = notify_env.sent[0]["text"]
        assert "失败分类" in text
        assert "频率限制" in text
        assert "时间 (UTC)" in text

    @pytest.mark.asyncio()
    async def test_same_message_and_target_not_duplicated(self, notify_env):
        """错误与目标消息同源时只展示一处，避免两行内容完全重复。"""
        await sign_task_notify.send_failure_notification(
            account_name="a",
            task_name="t",
            message="timeout",
            last_target_message="timeout",
        )
        text = notify_env.sent[0]["text"]
        assert "目标消息" not in text

    @pytest.mark.asyncio()
    async def test_distinct_target_message_kept(self, notify_env):
        """目标消息与错误不同源时仍正常展示目标消息字段。"""
        await sign_task_notify.send_failure_notification(
            account_name="a",
            task_name="t",
            message="timeout",
            last_target_message="bot 回复内容",
        )
        text = notify_env.sent[0]["text"]
        assert "目标消息" in text and "bot 回复内容" in text

    @pytest.mark.asyncio()
    async def test_empty_message_shows_fallback_hint(self, notify_env):
        """空错误不再显示含糊的「未知错误」，指引用户查看流程日志。"""
        await sign_task_notify.send_failure_notification(
            account_name="a", task_name="t", message=""
        )
        text = notify_env.sent[0]["text"]
        assert "未捕获到错误明细" in text

    @pytest.mark.asyncio()
    async def test_failure_category_advice_included(self, notify_env):
        """已知失败分类附带可操作建议，用户收到通知后知道下一步。"""
        await sign_task_notify.send_failure_notification(
            account_name="acc1",
            task_name="daily",
            message="auth key unregistered",
            failure_category="session_invalid",
        )
        text = notify_env.sent[0]["text"]
        assert "建议: " in text
        assert "重新登录" in text

    @pytest.mark.asyncio()
    async def test_no_advice_for_unknown_category(self, notify_env):
        """未知分类不附建议，也不崩溃。"""
        await sign_task_notify.send_failure_notification(
            account_name="a",
            task_name="t",
            message="x",
            failure_category="some_custom_cat",
        )
        text = notify_env.sent[0]["text"]
        assert "建议: " not in text

    @pytest.mark.asyncio()
    async def test_english_error_mapped_to_chinese(self, notify_env):
        """FloodWait 等英文异常文本映射为中文摘要，避免直接透出。"""
        await sign_task_notify.send_failure_notification(
            account_name="a",
            task_name="t",
            message="A wait of 60 seconds is required (caused by FloodWait)",
        )
        text = notify_env.sent[0]["text"]
        assert "Telegram 频率限制" in text
        assert "FloodWait" not in text

    @pytest.mark.asyncio()
    async def test_unknown_error_text_passthrough(self, notify_env):
        """无命中模式的错误文本原样展示，不误改。"""
        await sign_task_notify.send_failure_notification(
            account_name="a",
            task_name="t",
            message="bot 回复疑似失败: 参数异常",
        )
        text = notify_env.sent[0]["text"]
        assert "参数异常" in text

    @pytest.mark.asyncio()
    async def test_unknown_category_passthrough(self, notify_env):
        """未知分类原样透传，不崩溃。"""
        await sign_task_notify.send_failure_notification(
            account_name="a",
            task_name="t",
            message="x",
            failure_category="some_custom_cat",
        )
        text = notify_env.sent[0]["text"]
        assert "some_custom_cat" in text

    @pytest.mark.asyncio()
    async def test_send_error_is_swallowed_with_warning(
        self, notify_env, monkeypatch, caplog
    ):
        async def _boom(**kwargs):
            raise RuntimeError("telegram api down")

        monkeypatch.setattr(push_mod, "send_telegram_bot_message", _boom)
        with caplog.at_level(logging.WARNING, logger="backend.sign_task_notify"):
            await sign_task_notify.send_failure_notification(
                account_name="a", task_name="t", message="boom"
            )
        assert "Telegram 失败通知发送失败" in caplog.text

    @pytest.mark.asyncio()
    async def test_unmatched_bot_reply_notification_diagnostics(self, notify_env):
        """当机器人已回复但未匹配成功规则时，通知分类为关键词未匹配，提取目标消息并给出针对性建议。"""
        logs = [
            "账户「dahao」- 任务「sheerid」: 步骤 [step_0] 执行完成（成功）",
            "账户「dahao」- 任务「sheerid」: 步骤 [step_0_wait] 开始执行：等待机器人回复",
            "账户「dahao」- 任务「sheerid」: 收到机器人回复（但未匹配成功规则）：🎉 出席率 成功！",
            "账户「dahao」- 任务「sheerid」: 等待机器人回复确认超时（30 秒）。期间收到机器人回复（共 1 条，但未匹配设定的成功规则，当前设定规则: ['签到成功']）：\n「🎉 出席率 成功！」",
        ]
        await sign_task_notify.send_failure_notification(
            account_name="dahao",
            task_name="sheerid",
            message="任务执行出错: RuntimeError: 会话执行失败: PulseFlow 执行失败（工作流节点执行失败）: 所有会话均执行失败（详细请看运行日志）",
            flow_logs=logs,
            failure_category="timeout",
        )
        assert len(notify_env.sent) == 1
        text = notify_env.sent[0]["text"]
        assert "失败分类" in text and "关键词未匹配" in text
        assert "所有会话均执行失败" not in text
        assert "期间收到机器人回复" in text and "🎉 出席率 成功！" in text
        assert "目标消息" in text
        assert "建议: 机器人已回复但未匹配成功关键词" in text
        assert "【确认成功关键词】" in text

    @pytest.mark.asyncio()
    async def test_waiting_timeout_zero_replies_notification_diagnostics(
        self, notify_env
    ):
        """当等待机器人回复超时且未收到任何回复时，发送精简版疑似离线通知，不带冗余日志与堆栈。"""
        logs = [
            "账户「dahao」- 任务「bot_task」: 步骤 [step_0] 开始执行：Action-step_0",
            "账户「dahao」- 任务「bot_task」: 已发送文本消息到 8300459562: /checkin",
            "账户「dahao」- 任务「bot_task」: 等待机器人回复确认，超时 30 秒",
            "账户「dahao」- 任务「bot_task」: 等待机器人回复确认超时（30 秒）。等待期间未收到机器人的任何回复消息。",
            "任务执行出错: 等待机器人回复确认超时（30 秒）。等待期间未收到机器人的任何回复消息。",
            "      await self.normal_run(",
            '    File "/app/tg_signer/core/signer_runner.py", line 1077, in normal_run',
        ]
        await sign_task_notify.send_failure_notification(
            account_name="dahao",
            task_name="bot_task",
            message="PulseFlow 执行失败（工作流节点执行失败）: 等待机器人回复确认超时（30 秒）。等待期间未收到机器人的任何回复消息。",
            last_target_message="/checkin",  # 模拟上游被误传的发送命令
            flow_logs=logs,
            failure_category="timeout",
        )
        assert len(notify_env.sent) == 1
        text = notify_env.sent[0]["text"]
        assert "机器人疑似离线" in text
        assert "失败分类" in text and "等待回复超时" in text
        assert "遇到机器人未在规定时间（30 秒）返回消息，疑似离线或未响应" in text
        assert (
            "建议: 请确认目标机器人是否正常在线，或适当提高【回复等待超时】时间" in text
        )
        # 绝不包含误报的目标消息与冗长日志
        assert "目标消息" not in text
        assert "最近日志" not in text
        assert "/app/tg_signer" not in text


class TestSendSuccessNotification:
    @pytest.mark.asyncio()
    async def test_delegates_with_settings(self, notify_env):
        await sign_task_notify.send_success_notification(
            account_name="acc1", task_name="daily", message="签到 +5"
        )
        assert notify_env.successes == [
            {
                "cfg": notify_env.settings,
                "account_name": "acc1",
                "task_name": "daily",
                "message": "签到 +5",
            }
        ]

    @pytest.mark.asyncio()
    async def test_error_is_swallowed_with_warning(
        self, notify_env, monkeypatch, caplog
    ):
        async def _boom(cfg, *, account_name, task_name, message=""):
            raise RuntimeError("send failed")

        monkeypatch.setattr(push_mod, "send_task_success_notification", _boom)
        with caplog.at_level(logging.WARNING, logger="backend.sign_task_notify"):
            await sign_task_notify.send_success_notification(
                account_name="a", task_name="t"
            )
        assert "Telegram 成功通知发送失败" in caplog.text


class TestSendAccountInvalidNotification:
    @pytest.mark.asyncio()
    async def test_notify_disabled_skips(self, notify_env):
        notify_env.settings["telegram_bot_notify_enabled"] = False
        await sign_task_notify.send_account_invalid_notification(
            account_name="a", task_name="t", message="失效"
        )
        assert notify_env.sent == []

    @pytest.mark.asyncio()
    async def test_missing_chat_id_skips(self, notify_env):
        notify_env.settings["telegram_bot_chat_id"] = ""
        await sign_task_notify.send_account_invalid_notification(
            account_name="a", task_name="t", message="失效"
        )
        assert notify_env.sent == []

    @pytest.mark.asyncio()
    async def test_happy_path_text(self, notify_env):
        del notify_env.settings["telegram_bot_message_thread_id"]
        await sign_task_notify.send_account_invalid_notification(
            account_name="acc1", task_name="daily", message="session 失效"
        )
        assert len(notify_env.sent) == 1
        msg = notify_env.sent[0]
        assert msg["message_thread_id"] is None
        text = msg["text"]
        assert "账号登录失效" in text
        assert "acc1" in text and "daily" in text and "session 失效" in text
        assert "时间 (UTC)" in text

    @pytest.mark.asyncio()
    async def test_send_error_is_swallowed_with_warning(
        self, notify_env, monkeypatch, caplog
    ):
        async def _boom(**kwargs):
            raise RuntimeError("telegram api down")

        monkeypatch.setattr(push_mod, "send_telegram_bot_message", _boom)
        with caplog.at_level(logging.WARNING, logger="backend.sign_task_notify"):
            await sign_task_notify.send_account_invalid_notification(
                account_name="a", task_name="t", message="失效"
            )
        assert "Telegram 账号失效通知发送失败" in caplog.text


@pytest.fixture()
def mark_env(monkeypatch):
    """替换账号状态存取与失效推送为替身，供 mark/check 行为断言。"""

    state = {"stored": {}}
    set_calls: list[dict] = []
    notified: list[dict] = []

    monkeypatch.setattr(
        sign_task_notify, "get_account_status", lambda name: dict(state["stored"])
    )
    monkeypatch.setattr(
        sign_task_notify,
        "set_account_status",
        lambda name, **kwargs: set_calls.append({"name": name, **kwargs}),
    )

    async def _fake_notify(**kwargs):
        notified.append(kwargs)

    monkeypatch.setattr(
        sign_task_notify, "send_account_invalid_notification", _fake_notify
    )
    monkeypatch.setattr(sign_task_notify, "utc_now_iso", lambda: "2026-07-31T00:00:00Z")
    return SimpleNamespace(state=state, set_calls=set_calls, notified=notified)


class TestMarkAccountInvalid:
    @pytest.mark.asyncio()
    async def test_first_invalid_marks_and_notifies(self, mark_env):
        result = await sign_task_notify.mark_account_invalid(
            account_name="acc1", task_name="daily", message="session 失效"
        )
        assert result is True
        assert len(mark_env.set_calls) == 1
        call = mark_env.set_calls[0]
        assert call["status"] == "invalid"
        assert call["code"] == "ACCOUNT_SESSION_INVALID"
        assert call["needs_relogin"] is True
        assert call["invalid_notified_at"] == "2026-07-31T00:00:00Z"
        assert len(mark_env.notified) == 1

    @pytest.mark.asyncio()
    async def test_already_notified_keeps_timestamp_and_silences(self, mark_env):
        mark_env.state["stored"] = {"invalid_notified_at": "2026-01-01T00:00:00Z"}
        result = await sign_task_notify.mark_account_invalid(
            account_name="acc1", task_name="daily", message="session 失效"
        )
        assert result is False
        assert mark_env.set_calls[0]["invalid_notified_at"] == "2026-01-01T00:00:00Z"
        assert mark_env.notified == []

    @pytest.mark.asyncio()
    async def test_notify_disabled_still_returns_first_flag(self, mark_env):
        result = await sign_task_notify.mark_account_invalid(
            account_name="acc1",
            task_name="daily",
            message="session 失效",
            notify_on_failure=False,
        )
        assert result is True
        assert len(mark_env.set_calls) == 1
        assert mark_env.notified == []


class _FakeTelegramService:
    def __init__(self, result: dict | None = None, error: Exception | None = None):
        self.result = result or {"ok": True}
        self.error = error
        self.calls: list[tuple] = []

    async def check_account_status(self, account, timeout_seconds, no_updates):
        self.calls.append((account, timeout_seconds, no_updates))
        if self.error is not None:
            raise self.error
        return self.result


@pytest.fixture()
def check_env(mark_env, monkeypatch):
    """在 mark_env 基础上接管 mark_account_invalid，并注入 telegram 服务替身。"""

    marked: list[dict] = []

    async def _fake_mark(**kwargs):
        marked.append(kwargs)
        return True

    monkeypatch.setattr(sign_task_notify, "mark_account_invalid", _fake_mark)

    env = SimpleNamespace(**vars(mark_env), marked=marked, service=None)

    def _set_service(svc):
        # 同步更新 env.service，保证测试断言的总是当前注入的实例
        monkeypatch.setattr(telegram_mod, "get_telegram_service", lambda: svc)
        env.service = svc

    env.set_service = _set_service
    _set_service(_FakeTelegramService())
    return env


class TestCheckAccountBeforeTask:
    @pytest.mark.asyncio()
    async def test_stored_invalid_short_circuits(self, check_env):
        check_env.state["stored"] = {
            "status": "invalid",
            "needs_relogin": True,
            "message": "session 过期",
        }
        result = await sign_task_notify.check_account_before_task(
            account_name="acc1", task_name="daily", no_updates=True
        )
        assert result == "session 过期"
        assert len(check_env.marked) == 1

    @pytest.mark.asyncio()
    async def test_stored_invalid_uses_fallback_message(self, check_env):
        check_env.state["stored"] = {"status": "invalid", "needs_relogin": True}
        result = await sign_task_notify.check_account_before_task(
            account_name="acc1", task_name="daily", no_updates=False
        )
        assert "acc1" in result and "重新登录" in result

    @pytest.mark.asyncio()
    async def test_legacy_credential_mismatch_rechecks_and_self_heals(self, check_env):
        """旧版本因全局凭据漂移写入的伪失效状态应实时复检后恢复。"""
        check_env.state["stored"] = {
            "status": "invalid",
            "needs_relogin": True,
            "code": "ACCOUNT_SESSION_INVALID",
            "message": (
                "账号 acc1 的 Session 使用 API ID 611335 创建，"
                "与当前配置的 API ID 18114140 不一致，请重新登录该账号"
            ),
        }
        check_env.set_service(_FakeTelegramService({"ok": True}))

        result = await sign_task_notify.check_account_before_task(
            account_name="acc1", task_name="daily", no_updates=True
        )

        assert result is None
        assert check_env.service.calls == [("acc1", 10.0, True)]
        assert check_env.marked == []

    @pytest.mark.asyncio()
    async def test_explicit_credential_mismatch_short_circuits(self, check_env):
        """新版本明确标记的账号级凭据不匹配无需反复联网复检。"""
        check_env.state["stored"] = {
            "status": "invalid",
            "needs_relogin": True,
            "code": "API_CREDENTIALS_MISMATCH",
            "message": "账号 acc1 的 Session 使用 API ID 111 创建，请重新登录该账号",
        }

        result = await sign_task_notify.check_account_before_task(
            account_name="acc1", task_name="daily", no_updates=True
        )

        assert result
        assert check_env.service.calls == []
        assert check_env.marked[0]["code"] == "API_CREDENTIALS_MISMATCH"

    @pytest.mark.asyncio()
    async def test_live_credential_mismatch_preserves_code(self, check_env):
        check_env.set_service(
            _FakeTelegramService(
                {
                    "ok": False,
                    "status": "blocked",
                    "needs_relogin": True,
                    "code": "API_CREDENTIALS_MISMATCH",
                    "message": "凭据已变更，请重新登录",
                }
            )
        )

        message = await sign_task_notify.check_account_before_task(
            account_name="acc1", task_name="daily", no_updates=False
        )

        assert message == "凭据已变更，请重新登录"
        assert check_env.marked[0]["code"] == "API_CREDENTIALS_MISMATCH"

    @pytest.mark.asyncio()
    async def test_service_error_fails_open(self, check_env, caplog):
        check_env.set_service(_FakeTelegramService(error=RuntimeError("network")))
        with caplog.at_level(logging.WARNING, logger="backend.sign_task_notify"):
            result = await sign_task_notify.check_account_before_task(
                account_name="acc1", task_name="daily", no_updates=True
            )
        assert result is None
        # 前置账号状态检查失败应记录中文诊断日志
        assert "前置账号状态检查失败" in caplog.text

    @pytest.mark.asyncio()
    async def test_ok_result_passes_and_params_forwarded(self, check_env):
        check_env.set_service(_FakeTelegramService({"ok": True}))
        result = await sign_task_notify.check_account_before_task(
            account_name="acc1", task_name="daily", no_updates=True
        )
        assert result is None
        assert check_env.service.calls == [("acc1", 10.0, True)]

    @pytest.mark.asyncio()
    @pytest.mark.parametrize(
        "result",
        [
            {"ok": False, "needs_relogin": True, "message": "需重新登录"},
            {"ok": False, "status": "invalid", "message": "失效"},
            {"ok": False, "status": "not_found", "message": "不存在"},
            {"ok": False, "code": "ACCOUNT_SESSION_INVALID", "message": "失效"},
        ],
    )
    async def test_fatal_results_mark_invalid(self, check_env, result):
        check_env.set_service(_FakeTelegramService(result))
        message = await sign_task_notify.check_account_before_task(
            account_name="acc1", task_name="daily", no_updates=False
        )
        assert message == result["message"]
        assert len(check_env.marked) == 1

    @pytest.mark.asyncio()
    async def test_fatal_empty_message_falls_back(self, check_env):
        check_env.set_service(
            _FakeTelegramService({"ok": False, "needs_relogin": True})
        )
        message = await sign_task_notify.check_account_before_task(
            account_name="acc1", task_name="daily", no_updates=False
        )
        assert "acc1" in message and "重新登录" in message

    @pytest.mark.asyncio()
    async def test_benign_failure_passes(self, check_env):
        check_env.set_service(
            _FakeTelegramService({"ok": False, "status": "busy", "code": "RATE"})
        )
        result = await sign_task_notify.check_account_before_task(
            account_name="acc1", task_name="daily", no_updates=False
        )
        assert result is None
        assert check_env.marked == []


@pytest.mark.asyncio
async def test_shared_http_client_reused_within_same_loop():
    """同事件循环内复用同一客户端：连接池才不会每条通知重建一次。"""
    from backend.services.push_notifications import (
        _get_shared_http_client,
        close_shared_http_client,
    )

    try:
        first = _get_shared_http_client()
        assert _get_shared_http_client() is first
    finally:
        await close_shared_http_client()


@pytest.mark.asyncio
async def test_shared_http_client_rebuilt_after_loop_switch():
    """事件循环切换后必须重建客户端：跨 loop 关闭 transport 是未定义行为。"""
    import asyncio
    import threading

    from backend.services.push_notifications import (
        _get_shared_http_client,
        close_shared_http_client,
    )

    holder = {}

    def _run_in_fresh_loop():
        async def _run():
            return _get_shared_http_client()

        holder["client"] = asyncio.run(_run())

    try:
        main_loop_client = _get_shared_http_client()
        worker = threading.Thread(target=_run_in_fresh_loop)
        worker.start()
        worker.join()

        assert holder["client"] is not main_loop_client
        # 回到原 loop 后缓存项已归属其它 loop，同样必须重建而不是复用
        assert _get_shared_http_client() is not main_loop_client
    finally:
        await close_shared_http_client()


@pytest.mark.asyncio
async def test_shared_telegram_client_rebuilt_on_proxy_change():
    """代理配置变化后重建专用客户端，避免请求仍走旧代理。"""
    from backend.services.push_notifications import (
        _get_shared_telegram_client,
        close_shared_http_client,
    )

    try:
        plain = _get_shared_telegram_client(None)
        assert _get_shared_telegram_client(None) is plain

        proxied = _get_shared_telegram_client("http://127.0.0.1:1080")
        assert proxied is not plain
        assert _get_shared_telegram_client("http://127.0.0.1:1080") is proxied
    finally:
        await close_shared_http_client()


@pytest.mark.asyncio
async def test_close_shared_http_client_resets_cache():
    """关闭后清空缓存，下次取用必须是全新实例（不得复用已关闭客户端）。"""
    from backend.services.push_notifications import (
        _get_shared_http_client,
        close_shared_http_client,
    )

    first = _get_shared_http_client()
    await close_shared_http_client()
    assert first.is_closed is True

    second = _get_shared_http_client()
    assert second is not first
    assert second.is_closed is False
    await close_shared_http_client()


class TestCleanFlowLogsForNotification:
    def test_clean_traceback_and_code_lines(self):
        logs = [
            "账户「dahao」- 任务「t1」: 步骤 [step_0] 开始执行：Action-step_0",
            "账户「dahao」- 任务「t1」: 已发送文本消息到 123456: /checkin",
            "Traceback (most recent call last):",
            '  File "/app/tg_signer/core/signer_runner.py", line 1077, in normal_run',
            "    await sign_once()",
            '  File "/app/tg_signer/core/signer_runner.py", line 1027, in sign_once',
            '    raise RuntimeError(f"{last_chat_err}")',
            "RuntimeError: Some technical error",
            "账户「dahao」- 任务「t1」: 步骤 [step_0] 执行失败",
        ]
        cleaned, truncated = sign_task_notify.clean_flow_logs_for_notification(logs)
        text = "\n".join(cleaned)
        assert "步骤 [step_0] 开始执行" in text
        assert "步骤 [step_0] 执行失败" in text
        assert "normal_run" not in text
        assert "Traceback" not in text
        assert "/app/tg_signer" not in text


class TestTargetMessageExcludesSendActions:
    def test_sent_command_not_treated_as_target_reply(self):
        from backend.utils.task_logs import extract_last_target_message

        logs = [
            "账户「dahao」- 任务「bot_task」: 步骤 [step_0] 开始执行：Action-step_0",
            "账户「dahao」- 任务「bot_task」: 已发送文本消息到 8300459562: /checkin",
            "账户「dahao」- 任务「bot_task」: 等待机器人回复确认，超时 30 秒",
            "账户「dahao」- 任务「bot_task」: 等待期间未收到机器人的任何回复消息",
        ]
        result = extract_last_target_message(logs)
        assert result == ""


class TestBotReplyInFailureNotification:
    """失败通知回显机器人最新回复，不再把明确回复误判为离线。"""

    @pytest.mark.asyncio()
    async def test_retry_exhausted_shows_latest_bot_reply(self, notify_env):
        logs = [
            "账户「dahao」- 任务「gemini」: 步骤 [step_0] 执行完成（成功）",
            "账户「dahao」- 任务「gemini」: [2026-12-17 08:00:00 UTC] 收到机器人回复命中重试关键词「再试」：当前签到人数较多，请 10 秒后再试。等待 10.0 秒后重试签到指令（第 1/3 次重试，剩余 2 次）",
            "账户「dahao」- 任务「gemini」: [2026-12-17 08:00:20 UTC] 步骤 [step_0_wait] 执行失败: 关键词要求重试，已重试 3 次，最后一次返回：当前签到人数较多，请 10 秒后再试。",
        ]
        await sign_task_notify.send_failure_notification(
            account_name="dahao",
            task_name="gemini",
            message="关键词要求重试，已重试 3 次，最后一次返回：当前签到人数较多，请 10 秒后再试。",
            flow_logs=logs,
            failure_category="retry_exhausted",
        )
        text = notify_env.sent[0]["text"]
        assert "机器人疑似离线" not in text
        assert "关键词重试耗尽" in text
        assert "机器人最新回复" in text
        assert "当前签到人数较多，请 10 秒后再试" in text

    @pytest.mark.asyncio()
    async def test_timeout_with_bot_reply_not_marked_offline(self, notify_env):
        logs = [
            "账户「dahao」- 任务「gemini」: 已发送文本消息到 123456: /sign",
            "账户「dahao」- 任务「gemini」: 收到机器人回复（但未匹配成功规则）：当前签到人数较多，请 10 秒后再试。",
            "账户「dahao」- 任务「gemini」: 等待机器人回复确认超时（30 秒）。期间收到机器人回复（共 1 条，但未匹配设定的成功规则，当前设定规则: ['签到成功']）：\n「当前签到人数较多，请 10 秒后再试。」",
        ]
        await sign_task_notify.send_failure_notification(
            account_name="dahao",
            task_name="gemini",
            message="PulseFlow 执行失败（工作流节点执行失败）: 等待机器人回复确认超时（30 秒）。期间收到机器人回复（共 1 条，但未匹配设定的成功规则，当前设定规则: ['签到成功']）：\n「当前签到人数较多，请 10 秒后再试。」",
            flow_logs=logs,
            failure_category="timeout",
        )
        text = notify_env.sent[0]["text"]
        assert "机器人疑似离线" not in text
        assert "关键词未匹配" in text
        assert "当前签到人数较多，请 10 秒后再试" in text

    @pytest.mark.asyncio()
    async def test_sent_command_not_shown_as_bot_reply(self, notify_env):
        logs = [
            "账户「dahao」- 任务「gemini」: 已发送文本消息到 123456: /sign",
            "账户「dahao」- 任务「gemini」: 等待机器人回复确认超时（30 秒）。等待期间未收到机器人的任何回复消息。",
        ]
        await sign_task_notify.send_failure_notification(
            account_name="dahao",
            task_name="gemini",
            message="等待机器人回复确认超时（30 秒）。等待期间未收到机器人的任何回复消息。",
            last_target_message="/sign",
            flow_logs=logs,
            failure_category="timeout",
        )
        text = notify_env.sent[0]["text"]
        assert "机器人疑似离线" in text
        assert "机器人最新回复" not in text
        assert "/sign" not in text

    def test_extract_bot_reply_prefers_log_reply_and_skips_sent_command(self):
        from backend.services.sign_task_notify import extract_bot_reply

        logs = [
            "账户「dahao」- 任务「t」: 已发送文本消息到 123: /sign",
            "账户「dahao」- 任务「t」: 收到机器人回复：当前签到人数较多，请 10 秒后再试。",
        ]
        assert (
            extract_bot_reply(last_target_message="/sign", flow_logs=logs)
            == "当前签到人数较多，请 10 秒后再试。"
        )
        assert extract_bot_reply(last_target_message="/sign", flow_logs=[logs[0]]) == ""
