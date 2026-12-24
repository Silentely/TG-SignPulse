"""图文分离后到等待补丁与诗词填空内置动作（action=11）回归测试。"""

from __future__ import annotations

import asyncio
import io
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from tg_signer.compat import InlineKeyboardMarkup
from tg_signer.config import (
    ACTION_MODEL_MAP,
    ChooseOptionByImageAction,
    FlowStepConfig,
    ReplyByPoetryAction,
    SignChatV3,
    SupportAction,
    action_from_step,
)
from tg_signer.core.flow_normalizer import GraphNormalizer
from tg_signer.core.signer_actions import SignerActionsMixin


def _make_inline_button(text: str, callback_data: str = "cb"):
    return SimpleNamespace(text=text, callback_data=callback_data, url=None)


def _make_message(
    *,
    msg_id: int,
    chat_id: int = 1001,
    sender_id: int = 999,
    text: str = "",
    caption: str = "",
    has_photo: bool = False,
    buttons: list[str] | None = None,
    date: datetime | None = None,
):
    markup = None
    if buttons:
        markup = InlineKeyboardMarkup(
            inline_keyboard=[
                [_make_inline_button(b, f"cb_{i}") for i, b in enumerate(buttons)]
            ]
        )
    return SimpleNamespace(
        id=msg_id,
        chat=SimpleNamespace(id=chat_id),
        from_user=SimpleNamespace(id=sender_id, is_bot=True),
        sender_chat=None,
        text=text or None,
        caption=caption or None,
        photo=SimpleNamespace(file_id=f"file_{msg_id}") if has_photo else None,
        reply_markup=markup,
        date=date or datetime.now(timezone.utc),
        message_thread_id=None,
        reply_to_top_message_id=None,
    )


class _DummySigner(SignerActionsMixin):
    def __init__(self, chat_id: int = 1001):
        self.context = SimpleNamespace(
            chat_messages={chat_id: {}},
            waiting_message=None,
            stop_after_current_action=False,
        )
        self.logs: list[str] = []
        self.app = SimpleNamespace(
            download_media=AsyncMock(
                return_value=io.BytesIO(b"\x89PNG\r\n\x1a\nfakedata")
            ),
        )
        self._ai_tools = SimpleNamespace(
            default_model="gpt-5-nano",
            choose_options_by_image=AsyncMock(return_value=[2]),
            choose_options_by_text=AsyncMock(return_value=[1]),
            calculate_problem=AsyncMock(return_value="床前明月光"),
        )
        self.clicked: list[tuple[int, str]] = []
        self.sent: list[tuple[int, str]] = []

    def log(self, msg: str, level: str = "INFO", **kwargs):
        self.logs.append(f"[{level}] {msg}")

    def _log_received_target_message(self, message, prefix: str = "收到消息"):
        pass

    def _normalize_log_text(self, text: str, max_len: int = 200) -> str:
        return str(text)[:max_len]

    def get_ai_tools(self):
        return self._ai_tools

    async def _execute_ai_action(self, *, ai_call, **kwargs):
        return await ai_call()

    async def _click_inline_button(self, message, target_btn, **kwargs):
        self.clicked.append((message.id, getattr(target_btn, "text", str(target_btn))))
        return True

    async def request_callback_answer(
        self, client, chat_id, message_id, callback_data, **kwargs
    ):
        self.clicked.append((message_id, str(callback_data)))
        return True

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text))
        return SimpleNamespace(id=9999)


@pytest.mark.asyncio
async def test_choose_option_by_image_waits_for_delayed_keyboard_message_and_ignores_noise():
    signer = _DummySigner(chat_id=1001)
    now = datetime.now(timezone.utc)
    photo_msg = _make_message(
        msg_id=10,
        sender_id=999,
        caption="请选择图中水果",
        has_photo=True,
        buttons=None,
        date=now,
    )
    signer.context.chat_messages[1001][10] = photo_msg

    # 后台依次投递：1) 其他用户带按钮的噪音消息（应忽略） 2) 同发送者纯文本噪音（应忽略） 3) 同发送者真正键盘消息
    async def feed_delayed_messages():
        await asyncio.sleep(0.05)
        signer.context.chat_messages[1001][11] = _make_message(
            msg_id=11,
            sender_id=888,  # 其他用户
            buttons=["干扰A", "干扰B"],
            date=now + timedelta(milliseconds=50),
        )
        await asyncio.sleep(0.05)
        signer.context.chat_messages[1001][12] = _make_message(
            msg_id=12,
            sender_id=999,
            text="请稍候...",
            buttons=None,
            date=now + timedelta(milliseconds=100),
        )
        await asyncio.sleep(0.05)
        signer.context.chat_messages[1001][13] = _make_message(
            msg_id=13,
            sender_id=999,
            text="请点击正确答案",
            buttons=["苹果", "香蕉", "橘子"],
            date=now + timedelta(milliseconds=150),
        )

    action = ChooseOptionByImageAction(
        allow_separate_keyboard=True,
        keyboard_wait_seconds=1.5,
    )
    feeder = asyncio.create_task(feed_delayed_messages())
    try:
        ok = await signer._choose_option_by_image(action, photo_msg)
    finally:
        await feeder

    assert ok is True
    assert signer._ai_tools.choose_options_by_image.await_count == 1
    # 确认使用的是真正键盘消息 (id=13) 的按钮而非噪音消息 (id=11)
    call_args = signer._ai_tools.choose_options_by_image.call_args.args
    assert call_args[2] == [(1, "苹果"), (2, "香蕉"), (3, "橘子")]
    # 等待器在完成后必须已清理
    assert not getattr(signer, "_delayed_keyboard_waiters", {})


@pytest.mark.asyncio
async def test_choose_option_by_image_preserves_existing_backward_photo_lookup():
    signer = _DummySigner(chat_id=1001)
    now = datetime.now(timezone.utc)
    photo_msg = _make_message(
        msg_id=20,
        sender_id=999,
        has_photo=True,
        buttons=None,
        date=now,
    )
    btn_msg = _make_message(
        msg_id=21,
        sender_id=999,
        text="选择匹配选项",
        has_photo=False,
        buttons=["猫", "狗"],
        date=now + timedelta(seconds=1),
    )
    signer.context.chat_messages[1001][20] = photo_msg
    signer.context.chat_messages[1001][21] = btn_msg

    action = ChooseOptionByImageAction()
    ok = await signer._choose_option_by_image(action, btn_msg)
    assert ok is True
    assert signer._ai_tools.choose_options_by_image.await_count == 1


@pytest.mark.asyncio
async def test_choose_option_by_image_delayed_keyboard_timeout_cleans_waiter():
    signer = _DummySigner(chat_id=1001)
    photo_msg = _make_message(
        msg_id=30,
        sender_id=999,
        has_photo=True,
        buttons=None,
    )
    signer.context.chat_messages[1001][30] = photo_msg

    action = ChooseOptionByImageAction(
        allow_separate_keyboard=True,
        keyboard_wait_seconds=0.15,
    )
    ok = await signer._choose_option_by_image(action, photo_msg)
    assert ok is False
    # 超时后必须释放 waiter，避免内存/槽位泄漏
    assert not getattr(signer, "_delayed_keyboard_waiters", {})


def test_reply_by_poetry_action_11_registered_in_config_and_pulseflow():
    assert SupportAction.JOIN_CHAT == 10
    assert SupportAction.REPLY_BY_POETRY == 11
    assert SupportAction.REPLY_BY_POETRY.desc
    assert ACTION_MODEL_MAP[SupportAction.REPLY_BY_POETRY] is ReplyByPoetryAction

    # Pydantic v1 parse_obj / dict / ValidationError 验证
    act = ReplyByPoetryAction.parse_obj(
        {"action": 11, "ai_prompt": "补全诗句", "reply_mode": "text"}
    )
    assert act.action == SupportAction.REPLY_BY_POETRY
    assert act.dict()["action"] == SupportAction.REPLY_BY_POETRY
    assert act.dict()["reply_mode"] == "text"

    with pytest.raises(ValidationError):
        ReplyByPoetryAction.parse_obj({"action": 11, "reply_mode": "invalid_mode"})

    # SignChatV3 requires_ai / requires_updates 与 action_from_step
    chat = SignChatV3.parse_obj(
        {
            "chat_id": -1001234567890,
            "actions": [{"action": 11, "ai_prompt": "补全下一句"}],
        }
    )
    assert chat.requires_ai is True
    assert chat.requires_updates is True

    step = FlowStepConfig.parse_obj(
        {
            "step_id": "poetry_1",
            "node_type": "action",
            "action_type": SupportAction.REPLY_BY_POETRY,
            "params": {"ai_prompt": "只回复诗句", "reply_mode": "auto"},
        }
    )
    built = action_from_step(step)
    assert isinstance(built, ReplyByPoetryAction)
    assert built.ai_prompt == "只回复诗句"

    # PulseFlow 归一化
    graph = GraphNormalizer.compile(chat)
    action_nodes = [
        node for node in graph.nodes.values() if node.action_type == "REPLY_BY_POETRY"
    ]
    assert len(action_nodes) == 1


@pytest.mark.asyncio
async def test_reply_by_poetry_executes_text_and_button_modes():
    signer = _DummySigner(chat_id=1001)
    # 1. 纯文本模式
    text_msg = _make_message(msg_id=40, text="请补全下一句：疑是地上霜，____")
    ok_text = await signer._reply_by_poetry(
        ReplyByPoetryAction(reply_mode="text"), text_msg
    )
    assert ok_text is True
    assert signer.sent == [(1001, "床前明月光")]

    # 2. 按钮模式（auto 下检测到 inline keyboard 自动点击）
    btn_msg = _make_message(
        msg_id=41,
        text="请选出正确下句：春眠不觉晓",
        buttons=["处处闻啼鸟", "夜来风雨声"],
    )
    ok_btn = await signer._reply_by_poetry(
        ReplyByPoetryAction(reply_mode="auto"), btn_msg
    )
    assert ok_btn is True
    assert signer.clicked == [(41, "处处闻啼鸟")]


def test_reply_by_poetry_registered_in_linear_debug_session():
    from backend.services.debug_actions import EFFECTS, normalize_actions
    from backend.services.debug_telegram import AI_METHODS

    assert SupportAction.REPLY_BY_POETRY in EFFECTS
    assert AI_METHODS[SupportAction.REPLY_BY_POETRY] == "_reply_by_poetry"

    normalized = normalize_actions(
        [{"action": 11, "ai_prompt": "补全诗句", "reply_mode": "text"}]
    )
    assert len(normalized) == 1
    assert normalized[0]["action"] == 11
    assert normalized[0]["ai_prompt"] == "补全诗句"
    assert normalized[0]["reply_mode"] == "text"
