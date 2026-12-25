"""WebSocket 任务实时日志流状态机服务。

承载实时日志订阅、去重、相邻日志合并、15s 心跳与动态 run_id 切换逻辑，
不依赖 Web 框架（FastAPI/Starlette），通过发送回调与依赖注入实现单测友好。
"""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable

from backend.services.task_log_broadcaster import (
    StreamKey,
    get_task_log_broadcaster,
)

SendJsonFn = Callable[[dict[str, Any]], Awaitable[None]]
GetRunStatusFn = Callable[[str, str], dict[str, Any]]
IsTaskRunningFn = Callable[[str, str | None], bool]
GetActiveLogsFn = Callable[[str, str | None], list[str]]
ClockFn = Callable[[], float]


def _default_get_run_status(account_name: str, task_name: str) -> dict[str, Any]:
    from backend.services.sign_tasks import get_sign_task_service

    return get_sign_task_service().get_task_run_status(account_name, task_name)


def _default_is_task_running(task_name: str, account_name: str | None) -> bool:
    from backend.services.sign_tasks import get_sign_task_service

    return get_sign_task_service().is_task_running(
        task_name,
        account_name=account_name,
    )


def _default_get_active_logs(task_name: str, account_name: str | None) -> list[str]:
    from backend.services.sign_tasks import get_sign_task_service

    return get_sign_task_service().get_active_logs(
        task_name,
        account_name=account_name,
    )


def _extract_event_lines(event: dict[str, Any]) -> list[Any]:
    return list(
        event.get("data")
        or ([event.get("text")] if event.get("text") is not None else [])
    )


def build_status_payload(
    run_status: dict[str, Any], is_running: bool
) -> dict[str, Any]:
    return {
        "run_id": run_status.get("run_id") or "",
        "phase": run_status.get("phase"),
        "phase_detail": run_status.get("phase_detail") or "",
        "failure_category": run_status.get("failure_category"),
        "state": run_status.get("state"),
        "wait_seconds": run_status.get("wait_seconds"),
        "is_running": is_running,
    }


class SignTaskLogStreamSession:
    """单个任务日志流订阅会话的状态机。"""

    def __init__(
        self,
        *,
        task_name: str,
        effective_account: str | None,
        send_json: SendJsonFn,
        run_id: str | None = None,
        after_seq: int | None = None,
        broadcaster: Any | None = None,
        get_run_status: GetRunStatusFn | None = None,
        is_task_running: IsTaskRunningFn | None = None,
        get_active_logs: GetActiveLogsFn | None = None,
        heartbeat_timeout: float = 15.0,
        clock: ClockFn | None = None,
    ) -> None:
        self._task_name = task_name
        self._effective_account = effective_account
        self._send_json = send_json
        self._run_id = run_id
        self._after_seq = after_seq
        self._broadcaster = broadcaster
        self._get_run_status = get_run_status or _default_get_run_status
        self._is_task_running = is_task_running or _default_is_task_running
        self._get_active_logs = get_active_logs or _default_get_active_logs
        self._heartbeat_timeout = float(heartbeat_timeout)
        self._clock = clock

    def _now(self) -> float:
        if self._clock is not None:
            return self._clock()
        return asyncio.get_running_loop().time()

    def _get_current_run_status(self) -> dict[str, Any]:
        try:
            if self._effective_account:
                return self._get_run_status(
                    self._effective_account,
                    self._task_name,
                )
        except Exception:
            pass
        return {}

    async def run(self) -> None:
        initial_status = self._get_current_run_status()
        target_run_id = self._run_id or initial_status.get("run_id") or ""
        stream_key = StreamKey(
            account_name=self._effective_account or "",
            task_name=self._task_name,
            run_id=target_run_id,
        )

        broadcaster = (
            self._broadcaster
            if self._broadcaster is not None
            else get_task_log_broadcaster()
        )
        queue = broadcaster.subscribe(
            stream_key,
            after_seq=0 if self._after_seq is None else self._after_seq,
        )
        delivered_max_seq: int = 0 if self._after_seq is None else self._after_seq
        delivered_event_ids: set[tuple[str, int]] = set()

        def _is_duplicate_and_track(evt: dict[str, Any]) -> bool:
            nonlocal delivered_max_seq
            evt_seq = evt.get("seq")
            if evt_seq is None:
                return False
            evt_run = str(evt.get("run_id") or stream_key.run_id or "")
            dedup_key = (evt_run, int(evt_seq))
            if dedup_key in delivered_event_ids:
                return True
            delivered_event_ids.add(dedup_key)
            if len(delivered_event_ids) > 10000:
                delivered_event_ids.clear()
                delivered_event_ids.add(dedup_key)
            if int(evt_seq) > delivered_max_seq:
                delivered_max_seq = int(evt_seq)
            return False

        try:
            # 兜底：广播器历史为空（如被 max_streams 淘汰）时补发内存中的实时日志。
            # 仅在已确定 run_id 时补发，避免把“上一次运行”的遗留 active_logs 当作
            # 本次运行的日志推给订阅空 run_id 的新连接。
            if self._after_seq is None and queue.empty() and target_run_id:
                init_logs = self._get_active_logs(
                    self._task_name,
                    self._effective_account,
                )
                if init_logs:
                    is_running = self._is_task_running(
                        self._task_name,
                        self._effective_account,
                    )
                    status_payload = build_status_payload(initial_status, is_running)
                    await self._send_json(
                        {
                            "type": "logs",
                            "data": init_logs,
                            **status_payload,
                        }
                    )

            connected_at = self._now()
            seen_activity = bool(not queue.empty())

            while True:
                # 动态适应在连接时 run_id 尚未确定的情况（任务稍后启动）
                if not stream_key.run_id:
                    curr_status = self._get_current_run_status()
                    new_run_id = curr_status.get("run_id")
                    if new_run_id:
                        broadcaster.unsubscribe(stream_key, queue)
                        stream_key = StreamKey(
                            account_name=stream_key.account_name,
                            task_name=self._task_name,
                            run_id=new_run_id,
                        )
                        queue = broadcaster.subscribe(
                            stream_key,
                            after_seq=delivered_max_seq,
                        )

                is_running = self._is_task_running(
                    self._task_name,
                    self._effective_account,
                )
                if queue.empty() and not is_running and seen_activity:
                    run_status = self._get_current_run_status()
                    status_payload = build_status_payload(run_status, False)
                    await self._send_json(
                        {
                            "type": "done",
                            **status_payload,
                        }
                    )
                    break

                try:
                    # 15s 心跳等待事件
                    event = await asyncio.wait_for(
                        queue.get(), timeout=self._heartbeat_timeout
                    )
                except asyncio.TimeoutError:
                    is_running = self._is_task_running(
                        self._task_name,
                        self._effective_account,
                    )
                    run_status = self._get_current_run_status()
                    status_payload = build_status_payload(run_status, is_running)
                    if not is_running and (
                        seen_activity
                        or (self._now() - connected_at >= self._heartbeat_timeout)
                    ):
                        await self._send_json(
                            {
                                "type": "done",
                                **status_payload,
                            }
                        )
                        break
                    await self._send_json(
                        {
                            "type": "status",
                            **status_payload,
                        }
                    )
                    continue

                seen_activity = True
                if _is_duplicate_and_track(event):
                    continue
                event_type = event.get("type", "logs")

                if event_type == "done":
                    run_status = self._get_current_run_status()
                    status_payload = build_status_payload(run_status, False)
                    merged = {**status_payload, **event}
                    merged["type"] = "done"
                    merged["is_running"] = False
                    await self._send_json(merged)
                    break
                elif event_type in ("logs", "log"):
                    lines = _extract_event_lines(event)
                    last_seq = event.get("seq")
                    while not queue.empty():
                        # 不依赖 asyncio.Queue 私有属性：取出队首判定类型，
                        # 日志事件消费合并，非日志事件原样放回交由主循环处理
                        try:
                            next_evt = queue.get_nowait()
                        except asyncio.QueueEmpty:
                            break
                        if next_evt.get("type", "logs") not in ("logs", "log"):
                            try:
                                queue.put_nowait(next_evt)
                            except asyncio.QueueFull:
                                pass
                            break
                        if _is_duplicate_and_track(next_evt):
                            continue
                        lines.extend(_extract_event_lines(next_evt))
                        last_seq = next_evt.get("seq")

                    if not lines:
                        continue

                    is_running = self._is_task_running(
                        self._task_name,
                        self._effective_account,
                    )
                    run_status = self._get_current_run_status()
                    status_payload = build_status_payload(run_status, is_running)
                    payload_to_send: dict[str, Any] = {
                        "type": "logs",
                        "data": lines,
                        "run_id": event.get("run_id")
                        or stream_key.run_id
                        or run_status.get("run_id")
                        or "",
                        **status_payload,
                    }
                    if last_seq is not None:
                        payload_to_send["seq"] = last_seq
                    await self._send_json(payload_to_send)
                elif event_type == "status":
                    is_running = self._is_task_running(
                        self._task_name,
                        self._effective_account,
                    )
                    run_status = self._get_current_run_status()
                    status_payload = build_status_payload(run_status, is_running)
                    await self._send_json(
                        {
                            "type": "status",
                            **status_payload,
                            **event,
                        }
                    )
        finally:
            broadcaster.unsubscribe(stream_key, queue)


async def stream_sign_task_logs(
    *,
    task_name: str,
    effective_account: str | None,
    send_json: SendJsonFn,
    run_id: str | None = None,
    after_seq: int | None = None,
    broadcaster: Any | None = None,
    get_run_status: GetRunStatusFn | None = None,
    is_task_running: IsTaskRunningFn | None = None,
    get_active_logs: GetActiveLogsFn | None = None,
    heartbeat_timeout: float = 15.0,
    clock: ClockFn | None = None,
) -> None:
    """运行一次任务实时日志流会话。"""
    session = SignTaskLogStreamSession(
        task_name=task_name,
        effective_account=effective_account,
        send_json=send_json,
        run_id=run_id,
        after_seq=after_seq,
        broadcaster=broadcaster,
        get_run_status=get_run_status,
        is_task_running=is_task_running,
        get_active_logs=get_active_logs,
        heartbeat_timeout=heartbeat_timeout,
        clock=clock,
    )
    await session.run()
