"""对单条按钮规则建议做离线对照。仅显式确认主节点后请求 L2。"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.services.semantic.button_replay import (
    read_task_for_replay,
    replay_scope,
    verify_button_suggestion,
)
from tg_signer.ai_protocols import allow_private_ai_endpoints
from tg_signer.ai_tools import ai_endpoint_fingerprint, resolve_ai_endpoint
from tg_signer.decision import (
    ActionScopePolicy,
    DecisionInput,
    DecisionTier,
    LLMDecisionProvider,
    ModelCapability,
    ProviderRegistry,
    ProviderSpec,
    detect_prompt_injection,
)
from tg_signer.semantic.buttons import is_dangerous_button
from tg_signer.semantic.models import config_revision
from tg_signer.semantic.security import redact_sensitive_text


async def compare_reviewed_buttons(
    samples: list[dict], target: str, config: dict, *, confirm_endpoint: str
) -> dict:
    """Only send the objective and selectable labels. No Telegram or task writes."""
    if not confirm_endpoint or confirm_endpoint != ai_endpoint_fingerprint(config):
        raise ValueError("AI_ENDPOINT_CHANGED")
    provider, model, url = resolve_ai_endpoint(config)
    if not config.get("api_key") or not url:
        raise ValueError("AI_CONFIG_REQUIRED")
    if not _safe_label(target):
        raise ValueError("UNSAFE_BUTTON_TARGET")
    allow_private = config.get("allow_private_endpoints")
    if allow_private is None:
        allow_private = allow_private_ai_endpoints()
    registry = ProviderRegistry()
    registry.register(
        ProviderSpec(
            id="shadow",
            base_url=url,
            api_key=config["api_key"],
            model=model,
            capability=ModelCapability(provider_type=provider),
            allow_private=bool(allow_private),
        )
    )
    judge = LLMDecisionProvider(registry)
    report = {"reviewed": 0, "jev_correct": 0, "llm_correct": 0, "llm_unavailable": 0}
    for sample in samples:
        if report["reviewed"] >= 3:
            break
        if sample["label"] not in ("correct", "none"):
            continue
        choices = {b["ref"]: b["text"] for b in sample["buttons"] if b["selectable"]}
        if not choices or not all(map(_safe_label, choices.values())):
            continue
        choices["none"] = "无匹配按钮"
        inp = DecisionInput(
            kind="button",
            scope="offline-button-shadow",
            state={"target": target},
            choices=choices,
            instructions="只判断目标与哪个按钮语义一致。不确定或不匹配时选 none。",
            action_policy=ActionScopePolicy(allowed_actions=frozenset(choices)),
            allowed_tiers=(DecisionTier.L2_LLM,),
            allow_cache=False,
        )
        answer = await judge.evaluate(inp, timeout_seconds=10.0)
        expected = sample["selected"] if sample["label"] == "correct" else "none"
        report["reviewed"] += 1
        report["jev_correct"] += int(sample["selected"] == expected)
        report["llm_correct"] += int(answer.ok and answer.selected == expected)
        report["llm_unavailable"] += int(not answer.ok)
    return report


def _safe_label(value: str) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= 120
        and redact_sensitive_text(value) == value
        and not re.search(r"https?://|t\.me/|[\w.+-]+@[\w.-]+|\d{7,}", value, re.I)
        and not is_dangerous_button(value)
        and not detect_prompt_injection(value)
    )


def main() -> None:
    from backend.core.config import get_settings
    from backend.services.semantic.store import SemanticStore
    from backend.services.sign_tasks import get_sign_task_service
    from tg_signer.ai_tools import OpenAIConfigManager

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suggestion_id", help="按钮建议 ID")
    parser.add_argument(
        "--confirm-endpoint", help="确认允许向此主节点发送已审核的目标及按钮文案"
    )
    args = parser.parse_args()
    workdir = get_settings().resolve_workdir()
    store = SemanticStore(workdir)
    item = store.get_suggestion(args.suggestion_id)
    if not item or item.get("kind") != "button_label":
        parser.error("找不到按钮建议")
    account, task = item["account_name"], item["task_name"]
    config = read_task_for_replay(get_sign_task_service(), account, task)
    if config_revision(config) != item["base_revision"]:
        parser.error("任务配置已变更，请选择当前版本的建议")
    patch = item["patch"]
    observations = store.list_button_replay_observations(
        scope=replay_scope(config, patch["path"], account, task),
        revision=item["base_revision"],
        target=patch["old"],
    )
    report = verify_button_suggestion(config, item, observations)
    if report["status"] != "ready":
        parser.error("请先完成样本审核，只有回放通过的建议才能进行影子评估")
    ai = OpenAIConfigManager(workdir).load_config()
    if not ai or not ai.get("api_key"):
        parser.error("请先配置主 AI")
    if not args.confirm_endpoint:
        provider, model, _ = resolve_ai_endpoint(ai)
        print(
            json.dumps(
                {
                    "provider": provider,
                    "model": model,
                    "suggestion_id": item["id"],
                    "endpoint_fingerprint": ai_endpoint_fingerprint(ai),
                    "eligible_samples": min(
                        3,
                        sum(
                            s["label"] in ("correct", "none") for s in report["samples"]
                        ),
                    ),
                },
                ensure_ascii=False,
            )
        )
        return
    try:
        summary = asyncio.run(
            compare_reviewed_buttons(
                report["samples"],
                patch["old"],
                ai,
                confirm_endpoint=args.confirm_endpoint,
            )
        )
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(summary))


if __name__ == "__main__":
    main()
