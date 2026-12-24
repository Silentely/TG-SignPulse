"""多目标单 Chat 隔离回归测试（覆盖 AIResponseTruncatedError 与 waiter 清理）。"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from types import SimpleNamespace

import pytest

from tg_signer.ai_protocols import AIResponseTruncatedError
from tg_signer.config import SignChatV3
from tg_signer.core.context import chat_scope_key
from tg_signer.core.signer_runner import SignerRunnerMixin


class _FakeRunner(SignerRunnerMixin):
    def __init__(self):
        self.context = SimpleNamespace(
            business_status="not_evaluated",
            operation_receipts=[],
            sign_chats=defaultdict(list),
            chat_messages=defaultdict(dict),
            waiting_message=None,
            stop_reason=None,
            account_unavailable=False,
            last_chat_error=None,
            target_results=[],
            aggregate_status=None,
        )
        self._delayed_keyboard_waiters: dict = {}
        self.logs: list[str] = []
        self.executed_chats: list[int] = []

    def log(self, msg: str, level: str = "INFO", **kwargs):
        self.logs.append(f"[{level}] {msg}")

    async def sign_a_chat(self, chat: SignChatV3):
        self.executed_chats.append(chat.chat_id)
        scope = chat_scope_key(chat.chat_id, chat.message_thread_id)
        self.context.chat_messages[scope][1] = SimpleNamespace(id=1, text="hello")
        self.context.waiting_message = SimpleNamespace(id=1)
        if chat.chat_id == 1001:
            # 模拟第 1 个 Chat 挂着 waiter 且在 AI 步骤中遭遇输出截断异常
            self._delayed_keyboard_waiters[(scope, 1)] = asyncio.Event()
            raise AIResponseTruncatedError("AI 视觉输出在 max_tokens=4096 内被截断")
        self.context.business_status = "confirmed"


@pytest.mark.asyncio
async def test_multi_chat_isolation_on_ai_response_truncated_error():
    runner = _FakeRunner()
    config = SimpleNamespace(
        name="multi_chat_task",
        sign_interval=0,
        chats=[
            SignChatV3(chat_id=1001, actions=[]),
            SignChatV3(chat_id=1002, actions=[]),
            SignChatV3(chat_id=1003, actions=[]),
        ],
    )

    targets = await runner._run_config_chats(config)

    # 3 个目标全部执行，第 1 个失败不阻断第 2、3 个
    assert runner.executed_chats == [1001, 1002, 1003]
    assert len(targets) == 3

    t1, t2, t3 = targets
    assert t1["chat_id"] == "1001"
    assert t1["execution_status"] == "failed"
    assert t1["business_status"] == "failed"
    assert t1["failure_category"] == "ai_response_truncated"

    assert t2["chat_id"] == "1002"
    assert t2["execution_status"] == "completed"
    assert t2["business_status"] == "confirmed"

    assert t3["chat_id"] == "1003"
    assert t3["execution_status"] == "completed"
    assert t3["business_status"] == "confirmed"

    # 第 1 个 Chat 的 chat_messages、waiting_message 与 waiter 均已清理
    assert runner.context.chat_messages[1001] == {}
    assert runner.context.waiting_message is None
    assert runner._delayed_keyboard_waiters == {}

    # 汇总状态为部分成功，且保留最后异常
    assert isinstance(runner.context.last_chat_error, AIResponseTruncatedError)
    assert runner.context.aggregate_status == "partial"
