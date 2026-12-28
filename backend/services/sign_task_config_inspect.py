"""
签到任务配置探测

校验流程正则，判断动作是否依赖 update 或包含关键词监听。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from backend.utils.keyword_patterns import validate_action_regex_safety
from tg_signer.utils import is_unsafe_keyword_regex

# 依赖消息回包/按钮/AI 的动作类型（与 SignAction 编号对齐）
_RESPONSE_ACTION_IDS = frozenset({3, 4, 5, 6, 7, 8})
_KEYWORD_MONITOR_ACTION_ID = 8


def _iter_graph_items(graph_dict: Any, visited: Optional[set] = None):
    """递归遍历执行图节点，使用 visited 防止环形引用导致的 RecursionError。"""
    if not isinstance(graph_dict, dict):
        return
    if visited is None:
        visited = set()
    graph_id = id(graph_dict)
    if graph_id in visited:
        return
    visited.add(graph_id)

    nodes = graph_dict.get("nodes")
    if isinstance(nodes, dict):
        node_iterable = nodes.values()
    elif isinstance(nodes, (list, tuple)):
        node_iterable = nodes
    else:
        node_iterable = []

    for node in node_iterable:
        if not isinstance(node, dict):
            continue
        yield node
        subflow = node.get("subflow_graph")
        if isinstance(subflow, dict):
            yield from _iter_graph_items(subflow, visited)
        branches = node.get("branches")
        if isinstance(branches, (list, tuple)):
            for b in branches:
                if isinstance(b, dict):
                    yield from _iter_graph_items(b, visited)


def _iter_chat_actions(task_config: Optional[Dict[str, Any]]):
    """遍历 actions、workflow steps 与 flow_graph 的统一动作/节点描述。"""
    if not isinstance(task_config, dict):
        return
    chats = task_config.get("chats")
    if not isinstance(chats, (list, tuple)):
        return
    visited: set = set()
    for chat in chats:
        if not isinstance(chat, dict):
            continue
        yield from iter_chat_actions(chat, visited)


def iter_chat_actions(chat: Dict[str, Any], visited: Optional[set] = None):
    """遍历单个目标聊天的动作、步骤和执行图节点。"""
    if visited is None:
        visited = set()
    actions = chat.get("actions")
    if isinstance(actions, (list, tuple)):
        for action in actions:
            if isinstance(action, dict) or hasattr(action, "action"):
                yield action

    steps = chat.get("steps")
    if isinstance(steps, (list, tuple)):
        for step in steps:
            if not isinstance(step, dict):
                continue
            config = step.get("config")
            config = config if isinstance(config, dict) else {}
            yield {
                "action": step.get("action_type"),
                "mode": config.get("mode"),
                "node_type": step.get("node_type"),
                "config": config,
                "params": step.get("params"),
            }
            yield from _iter_graph_items(step.get("subflow_graph"), visited)
            branches = step.get("branches")
            if isinstance(branches, (list, tuple)):
                for branch in branches:
                    yield from _iter_graph_items(branch, visited)

    yield from _iter_graph_items(chat.get("flow_graph"), visited)


def iter_group_reply_actions(chat: Dict[str, Any]):
    """遍历目标聊天的 AI 群聊回复动作。"""
    from tg_signer.config import SupportAction

    kind = SupportAction.AI_GROUP_REPLY
    for item in iter_chat_actions(chat):
        value = (
            item.get("action_type") or item.get("action")
            if isinstance(item, dict)
            else getattr(item, "action", None)
        )
        if value == kind or str(value).strip().upper() in (kind.name, str(kind.value)):
            yield item


def chat_has_group_reply(chat: Dict[str, Any]) -> bool:
    """群聊回复群的历史不能用作签到回执。"""
    return next(iter_group_reply_actions(chat), None) is not None


def task_requires_updates(task_config: Optional[Dict[str, Any]]) -> bool:
    """
    任务是否依赖 update handlers。

    无法解析配置（非 dict 或 chats 非 list）时保守返回 True，避免漏挂监听。
    """
    if not isinstance(task_config, dict):
        return True
    if not isinstance(task_config.get("chats"), list):
        return True
    for item in _iter_chat_actions(task_config):
        node_type = (
            str(
                (
                    item.get("node_type")
                    if isinstance(item, dict)
                    else getattr(item, "node_type", None)
                )
                or (
                    item.get("type")
                    if isinstance(item, dict)
                    else getattr(item, "type", None)
                )
                or ""
            )
            .strip()
            .lower()
        )
        if node_type == "wait_event":
            return True

        if (
            isinstance(item, dict)
            and bool(item.get("wait_for_reply") or item.get("wait_reply"))
        ) or bool(getattr(item, "wait_for_reply", False)):
            return True

        raw_act = (
            item.get("action")
            if isinstance(item, dict) and "action" in item
            else (
                item.get("action_type")
                if isinstance(item, dict)
                else getattr(item, "action", None)
            )
        )
        if raw_act is None and hasattr(item, "action_type"):
            raw_act = getattr(item, "action_type", None)

        try:
            if isinstance(raw_act, str):
                from tg_signer.config import SupportAction

                try:
                    action_id = int(SupportAction[raw_act].value)
                except KeyError:
                    action_id = int(raw_act)
            else:
                action_id = int(raw_act)
        except (TypeError, ValueError):
            continue
        if action_id in _RESPONSE_ACTION_IDS:
            return True
        if action_id == 99:
            mode = (
                item.get("mode")
                if isinstance(item, dict)
                else getattr(item, "mode", "reactive")
            )
            if (mode or "reactive") == "reactive":
                return True
    return False


def task_has_keyword_monitor(task_config: Optional[Dict[str, Any]]) -> bool:
    """任务动作中是否包含关键词监听（action=8）。"""
    for action in _iter_chat_actions(task_config):
        raw_act = (
            action.get("action")
            if isinstance(action, dict) and "action" in action
            else (
                action.get("action_type")
                if isinstance(action, dict)
                else getattr(action, "action", None)
            )
        )
        try:
            if isinstance(raw_act, str):
                from tg_signer.config import SupportAction

                try:
                    act_int = int(SupportAction[raw_act].value)
                except KeyError:
                    act_int = int(raw_act)
            else:
                act_int = int(raw_act)
            if act_int == _KEYWORD_MONITOR_ACTION_ID:
                return True
        except (TypeError, ValueError):
            continue
    return False


def validate_chats_regex_safety(chats: Optional[List[Dict[str, Any]]]) -> None:
    """写入前校验 chats 内全部动作与图节点正则，阻断灾难性回溯正则落盘。

    判据与运行时一致（validate_action_regex_safety），保证「能写入即可加载」。
    """
    if not chats:
        return

    def _check_pattern(pattern: Optional[str], context: str) -> None:
        if pattern and isinstance(pattern, str):
            import re

            try:
                re.compile(pattern)
            except Exception as e:
                raise ValueError(f"{context} 正则表达式语法错误 '{pattern}': {e}")
            if is_unsafe_keyword_regex(pattern):
                raise ValueError(
                    f"{context} 正则存在灾难性回溯风险（可能导致服务无响应），请避免 "
                    f"「组内含可变长度且整体被重复」的写法: {pattern}"
                )

    def _check_patterns(patterns: Any, context: str) -> None:
        if isinstance(patterns, (list, tuple)):
            for idx, pat in enumerate(patterns):
                _check_pattern(pat, f"{context}[{idx}]")
        elif isinstance(patterns, str):
            _check_pattern(patterns, context)

    def _check_graph_regex(graph_dict: Dict[str, Any], visited: set) -> None:
        if not isinstance(graph_dict, dict):
            return
        gid = id(graph_dict)
        if gid in visited:
            return
        visited.add(gid)
        nodes = graph_dict.get("nodes") or {}
        node_list = (
            nodes.values()
            if isinstance(nodes, dict)
            else (nodes if isinstance(nodes, (list, tuple)) else [])
        )
        for node in node_list:
            if not isinstance(node, dict):
                continue
            nid = node.get("id", "unknown")
            _check_pattern(node.get("regex"), f"节点 '{nid}' regex")
            _check_patterns(
                node.get("filter_patterns"), f"节点 '{nid}' filter_patterns"
            )
            _check_patterns(
                node.get("success_patterns"), f"节点 '{nid}' success_patterns"
            )
            _check_patterns(
                node.get("failure_patterns"), f"节点 '{nid}' failure_patterns"
            )
            params = node.get("params")
            if isinstance(params, dict):
                _check_pattern(
                    params.get("regex"),
                    f"节点 '{nid}' params.regex",
                )
                _check_patterns(
                    params.get("filter_patterns"),
                    f"节点 '{nid}' params.filter_patterns",
                )
                _check_patterns(
                    params.get("success_patterns"),
                    f"节点 '{nid}' params.success_patterns",
                )
                _check_patterns(
                    params.get("failure_patterns"),
                    f"节点 '{nid}' params.failure_patterns",
                )
                validate_action_regex_safety(params)
            sub = node.get("subflow_graph")
            if isinstance(sub, dict):
                _check_graph_regex(sub, visited)
            branches = node.get("branches")
            if isinstance(branches, (list, tuple)):
                for b in branches:
                    if isinstance(b, dict):
                        _check_graph_regex(b, visited)

    for chat in chats:
        if not isinstance(chat, dict):
            continue
        for action in chat.get("actions") or []:
            if isinstance(action, dict):
                validate_action_regex_safety(action)
                _check_patterns(
                    action.get("reply_success_patterns"), "动作 reply_success_patterns"
                )
                _check_patterns(
                    action.get("reply_failure_patterns"), "动作 reply_failure_patterns"
                )

        for step in chat.get("steps") or []:
            if isinstance(step, dict):
                sid = step.get("step_id", "unknown")
                _check_pattern(step.get("regex"), f"步骤 '{sid}' regex")
                _check_patterns(
                    step.get("filter_patterns"), f"步骤 '{sid}' filter_patterns"
                )
                _check_patterns(
                    step.get("success_patterns"), f"步骤 '{sid}' success_patterns"
                )
                _check_patterns(
                    step.get("failure_patterns"), f"步骤 '{sid}' failure_patterns"
                )
                params = step.get("params")
                if isinstance(params, dict):
                    _check_pattern(
                        params.get("regex"),
                        f"步骤 '{sid}' params.regex",
                    )
                    _check_patterns(
                        params.get("filter_patterns"),
                        f"步骤 '{sid}' params.filter_patterns",
                    )
                    _check_patterns(
                        params.get("success_patterns"),
                        f"步骤 '{sid}' params.success_patterns",
                    )
                    _check_patterns(
                        params.get("failure_patterns"),
                        f"步骤 '{sid}' params.failure_patterns",
                    )
                config = step.get("config")
                if isinstance(config, dict):
                    validate_action_regex_safety(config)
                sub = step.get("subflow_graph")
                if isinstance(sub, dict):
                    _check_graph_regex(sub, set())
                branches = step.get("branches")
                if isinstance(branches, (list, tuple)):
                    for b in branches:
                        if isinstance(b, dict):
                            _check_graph_regex(b, set())

        flow_graph = chat.get("flow_graph")
        if isinstance(flow_graph, dict):
            _check_graph_regex(flow_graph, set())
