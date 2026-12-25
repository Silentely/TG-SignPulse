"""SignTaskLogStreamSession 状态机单元测试（无真实 WebSocket/广播器依赖）。"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from backend.services.sign_task_log_stream import (
    SignTaskLogStreamSession,
    stream_sign_task_logs,
)
from backend.services.task_log_broadcaster import StreamKey, TaskLogBroadcaster


class _FakeBroadcaster:
    """可控订阅/退订记录的轻量假广播器。"""

    def __init__(self, queues_by_run_id: dict[str, asyncio.Queue[dict[str, Any]]]):
        self._queues_by_run_id = queues_by_run_id
        self.subscribe_calls: list[tuple[StreamKey, int]] = []
        self.unsubscribe_calls: list[
            tuple[StreamKey, asyncio.Queue[dict[str, Any]]]
        ] = []

    def subscribe(
        self, key: StreamKey, *, after_seq: int = 0
    ) -> asyncio.Queue[dict[str, Any]]:
        self.subscribe_calls.append((key, after_seq))
        return self._queues_by_run_id[key.run_id]

    def unsubscribe(self, key: StreamKey, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self.unsubscribe_calls.append((key, queue))


@pytest.mark.asyncio
async def test_dedup_coalesce_and_requeue_non_log_event():
    """验证 (run_id, seq) 去重、相邻日志合并、text/data 兼容与非日志事件放回。"""
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    queue.put_nowait({"type": "logs", "data": ["l1"], "run_id": "r1", "seq": 1})
    queue.put_nowait({"type": "log", "text": "l2", "run_id": "r1", "seq": 2})
    # 重复 seq 应被合并阶段过滤
    queue.put_nowait({"type": "logs", "data": ["dup"], "run_id": "r1", "seq": 2})
    # 非日志事件应原样放回并在下一轮作为 status 发送
    queue.put_nowait({"type": "status", "phase": "waiting", "run_id": "r1", "seq": 3})

    broadcaster = _FakeBroadcaster({"r1": queue})
    sent: list[dict[str, Any]] = []

    async def send_json(payload: dict[str, Any]) -> None:
        sent.append(payload)
        if payload["type"] == "status":
            queue.put_nowait(
                {
                    "type": "done",
                    "state": "finished",
                    "success": True,
                    "run_id": "r1",
                    "seq": 4,
                }
            )

    await stream_sign_task_logs(
        task_name="daily",
        effective_account="alice",
        send_json=send_json,
        run_id="r1",
        broadcaster=broadcaster,
        get_run_status=lambda acc, task: {"run_id": "r1", "state": "running"},
        is_task_running=lambda task, acc: True,
        get_active_logs=lambda task, acc: [],
    )

    assert len(sent) == 3
    assert sent[0]["type"] == "logs"
    assert sent[0]["data"] == ["l1", "l2"]
    assert sent[0]["seq"] == 2
    assert sent[0]["run_id"] == "r1"
    assert sent[0]["is_running"] is True

    assert sent[1]["type"] == "status"
    assert sent[1]["phase"] == "waiting"

    assert sent[2]["type"] == "done"
    assert sent[2]["is_running"] is False
    assert sent[2]["state"] == "finished"
    assert sent[2]["success"] is True

    assert len(broadcaster.unsubscribe_calls) == 1
    assert broadcaster.unsubscribe_calls[0][0] == StreamKey("alice", "daily", "r1")


@pytest.mark.asyncio
async def test_heartbeat_status_while_running_and_timeout_done_when_idle():
    """验证超时运行中发 status、空闲未满阈值发 status、空闲满阈值发 done 并结束。"""
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    broadcaster = _FakeBroadcaster({"r1": queue})
    sent: list[dict[str, Any]] = []
    running = True
    now = 100.0

    def clock() -> float:
        return now

    async def send_json(payload: dict[str, Any]) -> None:
        nonlocal running, now
        sent.append(payload)
        if len(sent) == 1:
            # 第一次心跳后，任务停止但尚未满阈值 -> 下一次超时仍发 status
            running = False
            now = 100.005
        elif len(sent) == 2:
            # 达到连接后阈值且未运行 -> 下一次超时发 done 并结束
            now = 100.02

    session = SignTaskLogStreamSession(
        task_name="daily",
        effective_account="alice",
        send_json=send_json,
        run_id="r1",
        broadcaster=broadcaster,
        get_run_status=lambda acc, task: {"run_id": "r1", "phase": "running"},
        is_task_running=lambda task, acc: running,
        get_active_logs=lambda task, acc: [],
        heartbeat_timeout=0.01,
        clock=clock,
    )
    await session.run()

    assert [m["type"] for m in sent] == ["status", "status", "done"]
    assert sent[0]["is_running"] is True
    assert sent[1]["is_running"] is False
    assert sent[2]["is_running"] is False
    assert len(broadcaster.unsubscribe_calls) == 1


@pytest.mark.asyncio
async def test_active_logs_fallback_only_with_run_id_and_without_after_seq():
    """验证 active_logs 兜底仅在 after_seq is None、队列为空且 target_run_id 非空时触发。"""
    # Case 1: 有 run_id 且 after_seq=None -> 补发 active_logs
    q1: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    b1 = _FakeBroadcaster({"r1": q1})
    sent1: list[dict[str, Any]] = []

    async def send1(payload: dict[str, Any]) -> None:
        sent1.append(payload)
        if payload["type"] == "logs":
            q1.put_nowait({"type": "done", "run_id": "r1", "seq": 1})

    await stream_sign_task_logs(
        task_name="daily",
        effective_account="alice",
        send_json=send1,
        run_id="r1",
        after_seq=None,
        broadcaster=b1,
        get_run_status=lambda acc, task: {"run_id": "r1", "state": "running"},
        is_task_running=lambda task, acc: True,
        get_active_logs=lambda task, acc: ["fallback line"],
    )
    assert sent1[0]["type"] == "logs"
    assert sent1[0]["data"] == ["fallback line"]
    assert sent1[1]["type"] == "done"

    # Case 2: after_seq 不为 None -> 不补发 active_logs
    q2: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    q2.put_nowait({"type": "done", "run_id": "r1", "seq": 5})
    b2 = _FakeBroadcaster({"r1": q2})
    sent2: list[dict[str, Any]] = []
    active_called = False

    def get_active_should_not_run(task: str, acc: str | None) -> list[str]:
        nonlocal active_called
        active_called = True
        return ["should not appear"]

    await stream_sign_task_logs(
        task_name="daily",
        effective_account="alice",
        send_json=lambda p: _append_async(sent2, p),
        run_id="r1",
        after_seq=3,
        broadcaster=b2,
        get_run_status=lambda acc, task: {"run_id": "r1"},
        is_task_running=lambda task, acc: True,
        get_active_logs=get_active_should_not_run,
    )
    assert not active_called
    assert b2.subscribe_calls[0][1] == 3
    assert [m["type"] for m in sent2] == ["done"]

    # Case 3: 空 run_id -> 不补发 active_logs
    q3: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    q3.put_nowait({"type": "done", "seq": 1})
    b3 = _FakeBroadcaster({"": q3})
    sent3: list[dict[str, Any]] = []
    await stream_sign_task_logs(
        task_name="daily",
        effective_account="alice",
        send_json=lambda p: _append_async(sent3, p),
        run_id=None,
        after_seq=None,
        broadcaster=b3,
        get_run_status=lambda acc, task: {},
        is_task_running=lambda task, acc: True,
        get_active_logs=get_active_should_not_run,
    )
    assert not active_called
    assert [m["type"] for m in sent3] == ["done"]


@pytest.mark.asyncio
async def test_dynamic_run_id_resubscribe_and_after_seq_gap():
    """验证空 run_id 建连后动态发现 run_id 时退订旧 key 并按 delivered_max_seq 重订阅。"""
    broadcaster = TaskLogBroadcaster(max_queue_size=20)
    run_status: dict[str, Any] = {}
    sent: list[dict[str, Any]] = []

    async def send_json(payload: dict[str, Any]) -> None:
        sent.append(payload)
        if payload["type"] == "logs" and payload.get("seq") == 1:
            # 模拟任务随后分配了新 run_id，且广播器中已有 seq=1(重复) 和 seq=2(新)
            run_status["run_id"] = "run_new"
            run_key = StreamKey("alice", "daily", "run_new")
            await broadcaster.publish(
                run_key, {"type": "logs", "data": ["s2"], "run_id": "run_new", "seq": 2}
            )
            await broadcaster.publish_done(
                run_key, {"type": "done", "run_id": "run_new", "seq": 3}
            )

    async def publish_initial() -> None:
        await asyncio.sleep(0.01)
        await broadcaster.publish(
            StreamKey("alice", "daily", "run_new"),
            {"type": "logs", "data": ["s1"], "run_id": "run_new", "seq": 1},
        )

    pub_task = asyncio.create_task(publish_initial())
    try:
        await stream_sign_task_logs(
            task_name="daily",
            effective_account="alice",
            send_json=send_json,
            run_id=None,
            broadcaster=broadcaster,
            get_run_status=lambda acc, task: dict(run_status),
            is_task_running=lambda task, acc: True,
            get_active_logs=lambda task, acc: [],
            heartbeat_timeout=1.0,
        )
    finally:
        await pub_task

    log_msgs = [m for m in sent if m["type"] == "logs"]
    all_lines = [line for m in log_msgs for line in m["data"]]
    assert all_lines == ["s1", "s2"]
    assert sent[-1]["type"] == "done"
    assert not broadcaster.has_subscribers(StreamKey("alice", "daily", ""))
    assert not broadcaster.has_subscribers(StreamKey("alice", "daily", "run_new"))


@pytest.mark.asyncio
async def test_unsubscribe_always_called_on_send_exception():
    """验证 send_json 抛异常（如客户端断开）时仍正确退订并向上传播异常。"""
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    queue.put_nowait({"type": "logs", "data": ["boom"], "run_id": "r1", "seq": 1})
    broadcaster = _FakeBroadcaster({"r1": queue})

    async def failing_send(payload: dict[str, Any]) -> None:
        raise RuntimeError("client disconnected")

    with pytest.raises(RuntimeError, match="client disconnected"):
        await stream_sign_task_logs(
            task_name="daily",
            effective_account="alice",
            send_json=failing_send,
            run_id="r1",
            broadcaster=broadcaster,
            get_run_status=lambda acc, task: {"run_id": "r1"},
            is_task_running=lambda task, acc: True,
            get_active_logs=lambda task, acc: [],
        )

    assert len(broadcaster.unsubscribe_calls) == 1
    assert broadcaster.unsubscribe_calls[0] == (
        StreamKey("alice", "daily", "r1"),
        queue,
    )


@pytest.mark.asyncio
async def test_empty_queue_not_running_after_activity_emits_done():
    """验证收到活动事件且任务停止后，队列为空即主动发 done 并退出。"""
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    queue.put_nowait({"type": "logs", "data": ["only"], "run_id": "r1", "seq": 1})
    broadcaster = _FakeBroadcaster({"r1": queue})
    sent: list[dict[str, Any]] = []
    running = True

    async def send_json(payload: dict[str, Any]) -> None:
        nonlocal running
        sent.append(payload)
        if payload["type"] == "logs":
            running = False

    await stream_sign_task_logs(
        task_name="daily",
        effective_account="alice",
        send_json=send_json,
        run_id="r1",
        broadcaster=broadcaster,
        get_run_status=lambda acc, task: {"run_id": "r1", "state": "finished"},
        is_task_running=lambda task, acc: running,
        get_active_logs=lambda task, acc: [],
    )

    assert [m["type"] for m in sent] == ["logs", "done"]
    assert sent[1]["is_running"] is False


async def _append_async(target: list[dict[str, Any]], payload: dict[str, Any]) -> None:
    target.append(payload)
