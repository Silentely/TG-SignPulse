"""将签到或处理通知归类为可供工作流条件判断的状态。"""

import re

from tg_signer.core.plugins import PluginContext, PluginRegistry

_PATTERNS = {
    "success": re.compile(
        r"(?:签到|打卡|领取|处理)成功|\b(?:check[ -]?in|claim) successful\b"
    ),
    "already_handled": re.compile(
        r"(?:今日|今天|本次)?已(?:经)?(?:签到|打卡|领取|处理)|\balready (?:checked in|claimed|processed)\b"
    ),
    "retry": re.compile(
        r"稍后重试|请重试|操作频繁|\b(?:try again later|rate limit(?:ed)?)\b"
    ),
}
_INCOMPLETE = re.compile(
    r"未(?:能)?(?:成功|签到|打卡|领取|处理)|失败|待验证|请(?:先|完成)验证|才能|并非|是否|[?？]|\b(?:failed|not successful)\b"
)


@PluginRegistry.register(
    name="reply_classifier",
    mode="reactive",
    description="识别回复状态，提供成功、已处理、重试和未知四类分支变量。",
    category="helper",
    author="TG-SignPulse",
    context_version=2,
    plugin_api="2.0",
    min_app_version="2.8.0",
    output_contract="reply_classification",
    permissions=[],
)
def classify_reply(ctx: PluginContext) -> dict:
    message = ctx.message
    if message is None:
        return {"handled": False}

    text = (message.text or message.caption or "").casefold()
    matches = [label for label, pattern in _PATTERNS.items() if pattern.search(text)]
    if _INCOMPLETE.search(text):
        matches = [label for label in matches if label == "retry"]
    label = matches[0] if len(matches) == 1 else "unknown"
    return {"handled": True, "outputs": {"reply_classification": label}}
