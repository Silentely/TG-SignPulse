"""TG-SignPulse Community Plugin: Group Keepalive."""

from __future__ import annotations

import asyncio
import random
import time
from typing import Any, Dict, List

from tg_signer.core.plugins import (
    PluginContext,
    PluginMessageNotFoundError,
    PluginRegistry,
)
from tg_signer.core.template import render_template

VERSION = "1.0.0"
AUTHOR = "TG-SignPulse"
PERMISSIONS = ["message_write", "storage"]
MAX_DELETE_DELAY_SECONDS = 20
LAST_SENT_STORAGE_KEY = "keepalive:last_sent_at"

PARAMS_SCHEMA: List[Dict[str, Any]] = [
    {
        "name": "messages_text",
        "label": "候选发言文案（每行一条）",
        "type": "string",
        "default": "冒泡打卡\n日常活跃一下\n路过看看",
        "required": True,
        "placeholder": "每行一条候选文案，支持 {dict:名称} 素材字典宏",
        "description": "多行文本，每次触发随机抽取其中非空的一行发送，支持素材字典宏与模板变量",
    },
    {
        "name": "delete_after_seconds",
        "label": "发送后自动撤回秒数",
        "type": "int",
        "default": 0,
        "required": False,
        "placeholder": "0 表示不撤回，最大 20 秒",
        "description": "发言后等待指定秒数自动撤回（0–20，0 表示不撤回；上限 20 秒以避免触发 30 秒插件超时）",
    },
    {
        "name": "min_interval_minutes",
        "label": "最小发言冷却间隔（分钟）",
        "type": "int",
        "default": 60,
        "required": False,
        "placeholder": "默认 60 分钟",
        "description": "通过持久化存储记录上次发言时间，冷却期内再次触发将直接跳过，防止高频刷屏",
    },
]


def _parse_int_param(raw: Any, default: int) -> int:
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except (ValueError, TypeError):
        return default


def _extract_message_id(sent_msg: Any) -> Any:
    if sent_msg is None:
        return None
    msg_id = getattr(sent_msg, "id", None)
    if msg_id is not None:
        return msg_id
    if isinstance(sent_msg, dict):
        return sent_msg.get("id")
    return None


@PluginRegistry.register(
    name="group_keepalive",
    mode="active",
    description="面向群保号场景的主动执行插件：随机发送多行文案（支持素材宏），内置冷却防刷屏与可选 0-20s 自动撤回。",
    version=VERSION,
    author=AUTHOR,
    context_version=2,
    plugin_api="2.0",
    min_app_version="1.9.0",
    permissions=PERMISSIONS,
    params_schema=PARAMS_SCHEMA,
)
async def handle_group_keepalive(ctx: PluginContext) -> bool:
    """Active plugin: send one random keep-alive line with cooldown and optional auto-delete."""
    params = ctx.params or {}

    raw_messages = str(params.get("messages_text") or "")
    candidates = [line.strip() for line in raw_messages.splitlines() if line.strip()]
    if not candidates:
        ctx.log(
            "[group_keepalive] messages_text 未配置有效文案，跳过发送", level="WARNING"
        )
        return False

    delete_after = max(
        0,
        min(
            MAX_DELETE_DELAY_SECONDS,
            _parse_int_param(params.get("delete_after_seconds"), 0),
        ),
    )
    min_interval_minutes = max(
        0, _parse_int_param(params.get("min_interval_minutes"), 60)
    )

    now = time.time()
    if min_interval_minutes > 0:
        last_sent_raw = await ctx.storage.get(LAST_SENT_STORAGE_KEY)
        if last_sent_raw is not None:
            try:
                elapsed = now - float(last_sent_raw)
                cooldown_seconds = min_interval_minutes * 60
                if 0 <= elapsed < cooldown_seconds:
                    remaining = int(cooldown_seconds - elapsed)
                    ctx.log(
                        f"[group_keepalive] 距离上次保号发言仍在冷却期内（剩余约 {remaining} 秒），跳过本次发言"
                    )
                    return True
            except (ValueError, TypeError):
                pass

    chosen_template = random.choice(candidates)
    try:
        text_to_send = str(render_template(chosen_template) or "").strip()
    except Exception as exc:
        ctx.log(
            f"[group_keepalive] 模板/素材宏渲染异常，回退原始文案: {exc}",
            level="WARNING",
        )
        text_to_send = chosen_template

    if not text_to_send:
        ctx.log("[group_keepalive] 渲染后的文案为空，跳过发送", level="WARNING")
        return False

    sent_msg = await ctx.send_message(text_to_send)
    await ctx.storage.set(LAST_SENT_STORAGE_KEY, now)
    ctx.log("[group_keepalive] 已发送群保号发言并刷新冷却时间")

    if delete_after > 0:
        ctx.log(f"[group_keepalive] 将在 {delete_after} 秒后尝试撤回保号消息...")
        await asyncio.sleep(delete_after)
        msg_id = _extract_message_id(sent_msg)
        if msg_id is None:
            ctx.log(
                "[group_keepalive] 未获取到已发送消息 ID，跳过自动撤回", level="WARNING"
            )
            return True
        try:
            await ctx.delete_message(message_id=msg_id)
            ctx.log(f"[group_keepalive] 已自动撤回保号消息: {msg_id}")
        except PluginMessageNotFoundError:
            ctx.log(f"[group_keepalive] 消息 {msg_id} 已不存在或已被撤回，安全忽略")
        except Exception as exc:
            ctx.log(
                f"[group_keepalive] 自动撤回消息 {msg_id} 失败（可能缺少撤回权限），忽略以防重复刷屏: {exc}",
                level="WARNING",
            )

    return True
