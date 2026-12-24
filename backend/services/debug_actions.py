"""编辑器动作及其线性工作流表示的调试入口。"""

from __future__ import annotations

import json
import math
import re

from backend.schemas.debug_session import MAX_DEBUG_ACTIONS
from tg_signer.config import ACTION_MODEL_MAP, SignChatV3, SupportAction
from tg_signer.core.flow_models import ActionNode, ExecutionGraph, WaitEventNode
from tg_signer.flow_delay import MAX_DEBUG_DELAY_SECONDS, normalize_delay_seconds
from tg_signer.semantic.action_policy import resolve_action_semantic_policy
from tg_signer.utils import is_unsafe_keyword_regex

EFFECTS = {
    SupportAction.SEND_TEXT: ["send_message"],
    SupportAction.SEND_DICE: ["send_message"],
    SupportAction.CLICK_KEYBOARD_BY_TEXT: ["click_button", "send_message"],
    SupportAction.CHOOSE_OPTION_BY_IMAGE: ["call_ai", "click_button", "send_message"],
    SupportAction.REPLY_BY_CALCULATION_PROBLEM: ["call_ai", "send_message"],
    SupportAction.REPLY_BY_IMAGE_RECOGNITION: ["call_ai", "send_message"],
    SupportAction.CLICK_BUTTON_BY_CALCULATION_PROBLEM: [
        "call_ai",
        "click_button",
        "send_message",
    ],
    SupportAction.JOIN_CHAT: ["join_chat"],
    SupportAction.REPLY_BY_POETRY: ["call_ai", "click_button", "send_message"],
}

MAX_REPLY_SECONDS = 3600
DELAY_ACTION = "DELAY"
SOURCE_BUTTON_FIELDS = frozenset(
    {"source_message_id", "source_message_revision", "source_button_index"}
)


def action_kind(value) -> SupportAction:
    if isinstance(value, str) and not value.isdecimal():
        try:
            return SupportAction[value.upper()]
        except KeyError:
            raise ValueError("调试动作类型无效") from None
    if not isinstance(value, bool):
        try:
            return (
                SupportAction(int(value))
                if isinstance(value, str)
                else SupportAction(value)
            )
        except ValueError:
            pass
    raise ValueError("调试动作类型无效")


def normalize_actions(actions: list[dict]) -> list[dict]:
    if (
        len(actions) > MAX_DEBUG_ACTIONS
        or len(json.dumps(actions, ensure_ascii=False, allow_nan=False)) > 128_000
    ):
        raise ValueError("调试动作数量或内容超限")
    normalized = []
    for index, raw in enumerate(actions):
        try:
            if raw.get("action") == DELAY_ACTION:
                if raw.keys() != {"action", "delay_seconds"}:
                    raise ValueError("延时卡片只支持 delay_seconds")
                normalized.append(
                    {
                        "action": DELAY_ACTION,
                        "delay_seconds": normalize_delay_seconds(
                            raw["delay_seconds"], limits=(0, MAX_DEBUG_DELAY_SECONDS)
                        ),
                    }
                )
                continue
            kind = action_kind(raw.get("action"))
            if kind not in EFFECTS:
                raise ValueError("该动作无法在线性调试会话中执行")
            model = ACTION_MODEL_MAP[kind]
            extras = (
                raw.keys()
                - model.__fields__.keys()
                - {"timeout", "timeout_seconds"}
                - SOURCE_BUTTON_FIELDS
            )
            if extras:
                raise ValueError("包含不支持的动作字段")
            action = model(**{**raw, "action": kind})
            if not 0 < action.reply_timeout_seconds <= MAX_REPLY_SECONDS:
                raise ValueError("回复等待时长必须在 0 到 3600 秒之间")
            if action.skip_if_matched and is_unsafe_keyword_regex(
                action.skip_if_matched
            ):
                raise ValueError("跳过条件包含不安全的正则表达式")
            if action.delay:
                delays = action.delay.split("-")
                if len(delays) > 2 or not all(0 <= float(v) <= 300 for v in delays):
                    raise ValueError("动作延迟必须在 0 到 300 秒之间")
            data = action.dict(exclude_unset=True)
            data["action"] = kind.value
            source_fields = raw.keys() & SOURCE_BUTTON_FIELDS
            if source_fields:
                source = raw.get("source_message_id")
                if (
                    kind != SupportAction.CLICK_KEYBOARD_BY_TEXT
                    or action.match_mode != "exact"
                    or type(source) is not int
                    or not 0 < source <= 2**53 - 1
                ):
                    raise ValueError("只有精确点击动作可指定有效的来源消息 ID")
                # 旧会话只存了消息 ID。保留草稿，但执行时要求重新选取。
                if source_fields != {"source_message_id"}:
                    revision = raw.get("source_message_revision")
                    button_index = raw.get("source_button_index")
                    if (
                        not isinstance(revision, str)
                        or re.fullmatch(r"[0-9a-f]{64}", revision) is None
                        or type(button_index) is not int
                        or not 0 <= button_index <= 2**53 - 1
                    ):
                        raise ValueError("点选按钮须同时指定有效的消息版本和按钮位置")
                data.update({field: raw[field] for field in source_fields})
            timeout = raw.get("timeout", raw.get("timeout_seconds"))
            if timeout is not None:
                timeout = float(timeout)
                if not math.isfinite(timeout) or not 0 < timeout <= 300:
                    raise ValueError("动作超时必须在 0 到 300 秒之间")
                data["timeout"] = timeout
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"动作 {index + 1} 的配置无效：{exc}") from None
        normalized.append(data)
    return normalized


def copied_actions(chat: dict) -> list[dict]:
    """接受普通动作和编辑器产生的一对一 Action/WaitEvent 序列。"""
    if (
        chat.get("flow_graph")
        or chat.get("message_thread_id") is not None
        or chat.get("delete_after") is not None
    ):
        raise ValueError("该目标使用图流程、话题或延时删消息，首版线性调试不支持复制")
    steps = chat.get("steps") or []
    if not steps:
        return normalize_actions(chat.get("actions") or [])
    if not isinstance(steps, list) or not all(isinstance(step, dict) for step in steps):
        raise ValueError("步骤配置无效")
    ids = [step.get("step_id") for step in steps]
    if (
        any(not value for value in ids)
        or len(set(ids)) != len(ids)
        or chat.get("initial_step_id") not in (None, ids[0])
    ):
        raise ValueError("调试仅支持从首张卡片开始的线性流程")
    actions = []
    for index, step in enumerate(steps):
        next_id = ids[index + 1] if index + 1 < len(ids) else "COMPLETE"
        configured_next = step.get("next_step_id")
        if (
            configured_next not in (None, next_id)
            and not (next_id == "COMPLETE" and configured_next == "_TERMINAL_COMPLETE")
        ) or any(
            step.get(key)
            for key in (
                "run_if",
                "skip_if",
                "loop_policy",
                "retry_policy",
                "terminal_branch_target",
            )
        ):
            raise ValueError("调试仅支持线性流程")
        failure = step.get("on_failure_step_id")
        if failure not in (None, next_id, "FAIL", "_TERMINAL_FAIL"):
            raise ValueError("调试仅支持线性流程")
        kind = str(step.get("node_type") or "action").lower()
        if kind == "action":
            terminal = step.get("terminal_policy") or "ignore"
            if terminal not in ("ignore", "stop_flow"):
                raise ValueError("调试不支持条件分支")
            action = {
                **(step.get("config") or {}),
                **(step.get("params") or {}),
                "action": step.get("action_type") or step.get("action"),
                "continue_on_error": failure == next_id,
                "stop_flow_on_terminal": terminal == "stop_flow",
            }
            if step.get("timeout_seconds") is not None:
                action["timeout"] = step["timeout_seconds"]
            actions.append(action)
        elif kind == "delay" and failure in (None, "FAIL", "_TERMINAL_FAIL"):
            actions.append(
                {
                    "action": DELAY_ACTION,
                    "delay_seconds": step.get("delay_seconds", step.get("seconds", 1)),
                }
            )
        elif (
            kind == "wait_event"
            and index
            and actions
            and str(steps[index - 1].get("node_type") or "action").lower() == "action"
            and step.get("action_node_id") in (None, ids[index - 1])
            and step.get("event_type", "NEW_MESSAGE") in ("ANY", "NEW_MESSAGE")
            and failure in (None, "FAIL", "_TERMINAL_FAIL")
        ):
            action = actions[-1]
            action["wait_for_reply"] = True
            action["reply_success_patterns"] = (
                step.get("success_patterns") or step.get("filter_patterns") or []
            )
            for source, target in (
                ("failure_patterns", "reply_failure_patterns"),
                ("timeout_seconds", "reply_timeout_seconds"),
                ("retry_keywords", "reply_retry_keywords"),
                ("retry_interval", "reply_retry_interval"),
                ("max_retries", "reply_retry_max_attempts"),
                ("semantic_result", "semantic_result"),
            ):
                if step.get(source) is not None:
                    action[target] = step[source]
        else:
            raise ValueError("调试仅支持线性动作及其配套的回复等待")
    return normalize_actions(actions)


def compile_card(
    chat_id: int, action: dict, index: int
) -> tuple[SignChatV3, ActionNode, WaitEventNode | None]:
    model = ACTION_MODEL_MAP[action_kind(action["action"])](**action)
    chat = SignChatV3(chat_id=chat_id, action_interval=0, actions=[model])
    graph = ExecutionGraph.compile(chat)
    node = graph.nodes["step_0"]
    node.id = f"step_{index}"
    if "timeout" in action:
        node.timeout_seconds = action["timeout"]
    wait = graph.nodes.get("step_0_wait")
    if wait is not None:
        wait.timeout_seconds = (
            model.reply_timeout_seconds
            if "reply_timeout_seconds" in action
            else wait.timeout_seconds
        )
    return chat, node, wait


def matches_patterns(text: str, patterns: list[str]) -> bool:
    return any(re.search(pattern, text) for pattern in patterns if pattern)


def export_actions(chat_id: int, actions: list[dict]) -> dict:
    # 导出保留已验证的位置与标签。消息身份只在本次调试有效。
    actions = [
        {
            **{
                key: value
                for key, value in action.items()
                if key not in SOURCE_BUTTON_FIELDS
            },
            **(
                {"button_index": action["source_button_index"]}
                if SOURCE_BUTTON_FIELDS <= action.keys()
                else {}
            ),
        }
        for action in actions
    ]
    if not any(
        action["action"] == DELAY_ACTION or "timeout" in action for action in actions
    ):
        return {"actions": actions}
    steps = []
    for index, action in enumerate(actions):
        step_id = f"step_{index}"
        next_id = f"step_{index + 1}" if index + 1 < len(actions) else "COMPLETE"
        step = {"step_id": step_id, "next_step_id": next_id}
        if action["action"] == DELAY_ACTION:
            steps.append(
                {**step, "node_type": "delay", "delay_seconds": action["delay_seconds"]}
            )
            continue
        _, node, wait = compile_card(chat_id, action, index)
        action_next = f"{step_id}_wait" if wait else next_id
        steps.append(
            {
                **step,
                "node_type": "action",
                "action_type": node.action_type,
                "next_step_id": action_next,
                "on_failure_step_id": action_next
                if action.get("continue_on_error")
                else "FAIL",
                "params": {
                    k: v for k, v in action.items() if k not in ("action", "timeout")
                },
                "terminal_policy": node.terminal_policy.value,
                "timeout_seconds": node.timeout_seconds,
                "timeout_exact": True,
            }
        )
        if wait is not None:
            steps.append(
                {
                    "step_id": action_next,
                    "node_type": "wait_event",
                    "event_type": wait.event_type,
                    "next_step_id": next_id,
                    "on_failure_step_id": "FAIL",
                    "action_node_id": step_id,
                    "timeout_seconds": wait.timeout_seconds,
                    "success_patterns": wait.success_patterns,
                    "failure_patterns": wait.failure_patterns,
                    "retry_keywords": wait.retry_keywords,
                    "retry_interval": wait.retry_interval,
                    "max_retries": wait.max_retries,
                    "semantic_result": wait.semantic_result,
                }
            )
    return {"steps": steps}


def side_effects(action: dict, *, observing: bool = False) -> list[str]:
    if action["action"] == DELAY_ACTION:
        return []
    kind = action_kind(action["action"])
    effects = [] if observing else EFFECTS[kind]
    button_assist = (
        not observing
        and kind == SupportAction.CLICK_KEYBOARD_BY_TEXT
        and action.get("match_mode") != "exact"
        and resolve_action_semantic_policy(action.get("semantic_button"))["mode"]
        == "assist"
    )
    reply_assist = (
        action.get("wait_for_reply")
        and resolve_action_semantic_policy(action.get("semantic_result"))["mode"]
        == "assist"
    )
    return (
        [*effects, "call_ai"]
        if (button_assist or reply_assist) and "call_ai" not in effects
        else effects
    )
