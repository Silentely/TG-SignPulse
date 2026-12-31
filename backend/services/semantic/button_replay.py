"""Read-only replay for rule suggestions that replace a button label."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from tg_signer.atomic_io import path_write_lock, read_json_safe
from tg_signer.compat import button_text_matches, clean_text_for_match
from tg_signer.decision.self_healing import (
    RuleHealingProposal,
    RuleHealingValidator,
    SelfHealingGuardError,
)
from tg_signer.semantic.models import config_revision

_BUTTON_PATH = re.compile(
    r"/chats/(\d+)/(actions|steps)/(\d+)(?:/(config|params))?/text"
)
_BUTTON_TYPES = {"3", "CLICK_KEYBOARD_BY_TEXT"}


def read_task_for_replay(service: Any, account: str, task: str) -> dict[str, Any]:
    try:
        path = service.resolve_task_config_path(account_name=account, task_name=task)
    except TypeError as exc:
        raise FileNotFoundError("TASK_CONFIG_NOT_FOUND") from exc
    if not path:
        raise FileNotFoundError("TASK_CONFIG_NOT_FOUND")
    with path_write_lock(path):
        config = read_json_safe(path)
    if not isinstance(config, dict):
        raise FileNotFoundError("TASK_CONFIG_NOT_FOUND")
    return config


def propose_button_replacement(
    config: dict[str, Any], *, scope: str, revision: str, old: str, new: str
) -> dict[str, Any] | None:
    account, task, chat_id, thread_id, _ = scope.split(":", 4)
    scoped = ":".join((account, task, chat_id, thread_id))
    if not revision or config_revision(config) != revision or not new or old == new:
        return None
    paths = []
    for chat_index, chat in enumerate(config.get("chats", [])):
        thread = str(chat.get("message_thread_id") or 0)
        if str(chat.get("chat_id")) != chat_id or thread != (
            "0" if thread_id == "None" else thread_id
        ):
            continue
        for index, action in enumerate(chat.get("actions") or []):
            if (
                str(action.get("action")).upper() in _BUTTON_TYPES
                and action.get("text") == old
            ):
                paths.append(f"/chats/{chat_index}/actions/{index}/text")
        for index, step in enumerate(chat.get("steps") or []):
            if str(step.get("action_type")).upper() not in _BUTTON_TYPES:
                continue
            candidates = [
                field
                for field in ("params", "config")
                if "text" in (step.get(field) or {})
            ]
            if len(candidates) == 1 and step[candidates[0]]["text"] == old:
                field = candidates[0]
                paths.append(f"/chats/{chat_index}/steps/{index}/{field}/text")
    if len(paths) != 1:
        return None
    identity = json.dumps([scoped, revision, paths[0], new], ensure_ascii=False)
    return {
        "id": hashlib.sha256(identity.encode()).hexdigest(),
        "scope": scoped,
        "account_name": account,
        "task_name": task,
        "kind": "button_label",
        "base_revision": revision,
        "patch": {"op": "replace", "path": paths[0], "old": old, "value": new},
    }


def _button_action(config: dict[str, Any], path: str) -> dict[str, Any]:
    match = _BUTTON_PATH.fullmatch(path)
    if not match:
        raise ValueError("SEMANTIC_REPLAY_UNSUPPORTED_PATH")
    chat_index, section, index, field = match.groups()
    try:
        node = config["chats"][int(chat_index)][section][int(index)]
        if (
            str(node.get("action" if section == "actions" else "action_type")).upper()
            not in _BUTTON_TYPES
        ):
            raise ValueError("SEMANTIC_REPLAY_UNSUPPORTED_ACTION")
        if section == "actions" and field is None:
            return node
        if section == "steps" and field is not None:
            primary = node[field]
            other = node.get("config" if field == "params" else "params") or {}
            if (
                "text" in primary
                and "text" not in other
                and not any(
                    key in primary and key in other and primary[key] != other[key]
                    for key in ("match_mode", "button_index")
                )
            ):
                return {**other, **primary}
        raise ValueError("SEMANTIC_REPLAY_UNSUPPORTED_PATH")
    except (IndexError, KeyError, TypeError, AttributeError) as exc:
        raise ValueError("SEMANTIC_REPLAY_ACTION_NOT_FOUND") from exc


def replay_scope(config: dict[str, Any], path: str, account: str, task: str) -> str:
    _button_action(config, path)
    match = _BUTTON_PATH.fullmatch(path)
    assert match is not None
    chat = config["chats"][int(match.group(1))]
    return f"{account}:{task}:{chat['chat_id']}:{chat.get('message_thread_id') or 0}"


def _matches(action: dict[str, Any], buttons: list[dict[str, Any]]) -> list[str]:
    text = action["text"]
    if action.get("match_mode") == "exact":
        index = action.get("button_index")
        if index is not None:
            buttons = [buttons[index]] if 0 <= index < len(buttons) else []
        return [button["ref"] for button in buttons if button["text"] == text]
    target = clean_text_for_match(text)
    return [
        button["ref"]
        for button in buttons
        if button_text_matches(target, clean_text_for_match(button["text"]))
    ]


def verify_button_suggestion(
    config: dict[str, Any],
    suggestion: dict[str, Any],
    observations: list[dict[str, Any]],
) -> dict[str, Any]:
    patch = suggestion["patch"]
    path = patch["path"]
    if (
        patch.get("op", "replace") != "replace"
        or not isinstance(patch.get("value"), str)
        or not patch["value"].strip()
    ):
        raise ValueError("SEMANTIC_REPLAY_UNSUPPORTED_PATCH")
    old_action = _button_action(config, path)
    if old_action.get("text") != patch.get("old"):
        raise ValueError("SEMANTIC_REPLAY_OLD_VALUE_CHANGED")
    proposal = RuleHealingProposal(
        proposal_id=suggestion["id"],
        task_name=suggestion.get("task_name", ""),
        account_name=suggestion.get("account_name", ""),
        kind="button_label",
        path=path,
        old_value=patch["old"],
        proposed_value=patch["value"],
        source_config_revision=suggestion["base_revision"],
    )
    samples: list[dict[str, Any]] = []
    improvements = 0

    def replay(patched: dict[str, Any]) -> bool:
        nonlocal improvements
        new_action = _button_action(patched, path)
        for observation in observations:
            buttons = observation["button_replay"]
            old_matches = _matches(old_action, buttons)
            new_matches = _matches(new_action, buttons)
            label = observation.get("human_label")
            selected = observation.get("selected")
            if len(new_matches) > 1 or any(
                b["ref"] in new_matches and not b["selectable"] for b in buttons
            ):
                status = "failed"
            elif label == "correct":
                status = "passed" if new_matches == [selected] else "failed"
                if status == "passed" and old_matches != new_matches:
                    improvements += 1
            elif label == "none":
                status = "failed" if new_matches else "passed"
            elif label == "incorrect" and selected in new_matches:
                status = "failed"
            else:
                status = "needs_review" if new_matches != old_matches else "unchanged"
            samples.append(
                {
                    "id": observation["id"],
                    "buttons": buttons,
                    "selected": selected,
                    "label": label,
                    "old_matches": old_matches,
                    "new_matches": new_matches,
                    "status": status,
                }
            )
        return improvements > 0 and all(
            sample["status"] in {"passed", "unchanged"} for sample in samples
        )

    validator = RuleHealingValidator()
    validator.validate_static(proposal)
    try:
        validator.verify_with_replay(proposal, config, replay)
    except SelfHealingGuardError as exc:
        if exc.code != "VERIFICATION_FAILED":
            raise
    status = (
        "ready"
        if proposal.verification_passed
        else (
            "failed"
            if any(sample["status"] == "failed" for sample in samples)
            else "needs_review"
        )
    )
    return {"status": status, "samples": samples}
