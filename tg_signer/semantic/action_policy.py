"""Defaults and readable logs for action-level semantic assistance."""

import time
from typing import Any

from tg_signer.context_vars import interactive_debug
from tg_signer.log_utils import safe_text_preview

DEFAULT_RESULT_GOAL = "确认今天已完成签到或打卡，或今日奖励已经领取"


def resolve_action_semantic_policy(value: Any) -> dict[str, Any]:
    """Legacy missing policies inherit assist; explicit off/observe stays explicit."""
    policy = dict(value) if isinstance(value, dict) else {}
    policy.setdefault("mode", "assist")
    return policy


def semantic_runtime_unavailable_reason(runtime: Any) -> str:
    """Describe why JEV cannot run without exposing its key or other secrets."""
    if runtime is None:
        return "JEV runtime provider unavailable"
    try:
        config = runtime.config_store.load()
    except Exception as exc:
        return f"JEV config read failed ({type(exc).__name__})"
    if not config.enabled:
        return f"JEV disabled (config_dir={safe_text_preview(runtime.workdir, 120)})"
    if not config.api_key:
        return (
            "API key missing or could not be decrypted "
            f"(config_dir={safe_text_preview(runtime.workdir, 120)})"
        )
    return (
        "JEV service unavailable despite enabled config and available key "
        f"(config_dir={safe_text_preview(runtime.workdir, 120)})"
    )


def semantic_decision_summary(decision: Any) -> str:
    selected = decision.selected
    probabilities = decision.probabilities or {}
    ranked = sorted(probabilities.values(), reverse=True)
    margin = ranked[0] - ranked[1] if len(ranked) > 1 else 0.0
    return (
        f"状态={safe_text_preview(decision.status, 40)} "
        f"选择={safe_text_preview(selected, 80)} "
        f"候选概率={probabilities.get(selected, 0.0):.3f} 差距={margin:.3f} "
        f"缓存命中={decision.cache_hit} "
        f"原因={safe_text_preview(decision.reason_code or decision.error_message, 120) or '无'}"
    )


async def evaluate_reply_assist(node, ctx, event, *, deadline, log):
    """Evaluate an unmatched reply using the same policy in both execution modes."""
    from tg_signer.semantic.models import DecisionRequest, ResultPolicy
    from tg_signer.semantic.policy import result_disposition
    from tg_signer.semantic.runtime_port import get_registered_semantic_runtime

    policy = resolve_action_semantic_policy(node.semantic_result)
    runtime = get_registered_semantic_runtime()
    if policy["mode"] != "assist" or runtime is None or runtime.service is None:
        return "wait", None
    goal = policy.get("goal") or DEFAULT_RESULT_GOAL
    scope = f"{ctx.account.get('name', '')}:{ctx.system.get('task_name', '')}:{event.chat_id}:{node.id}"
    run_id = ctx.system.get("run_id", "")
    request = DecisionRequest(
        kind="result",
        scope=scope,
        state={"text": event.text or "", "goal": goal},
        choices={
            "success": "成功",
            "already_done": "已完成",
            "needs_action": "需要操作",
            "failure": "失败",
            "unknown": "未知",
        },
        instructions=f"判断回复是否达成目标：{goal}",
        request_key=f"{scope}:{event.event_type}:{event.message_id}:{event.message_revision}",
        config_revision=ctx.system.get("config_revision", ""),
    )
    result_policy = ResultPolicy(
        mode="assist",
        goal=goal,
        min_probability=float(
            policy.get("min_probability", ResultPolicy.min_probability)
        ),
        min_margin=float(policy.get("min_margin", ResultPolicy.min_margin)),
    )
    log(
        f"[JEV 回复] 开始语义判断：步骤={node.id} | 目标={safe_text_preview(goal, 120)} | "
        f"输入文本={safe_text_preview(event.text, 400)}"
    )
    decision = await runtime.service.evaluate(
        request,
        deadline=min(deadline, time.monotonic() + 10.0),
        run_id=run_id,
    )
    if not interactive_debug.get():
        runtime.record_observation(
            request, decision, rule_result="unmatched", run_id=run_id
        )
    disposition = result_disposition(
        decision=decision, policy=result_policy, rule_result="unmatched"
    )
    log(
        f"[JEV 回复] 判断返回：{semantic_decision_summary(decision)} | 处理={disposition}"
    )
    return disposition, decision
