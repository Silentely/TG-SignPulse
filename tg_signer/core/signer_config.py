"""UserSigner 配置交互 Mixin（从 runtime.py 拆分）。

CLI 配置询问、签名记录与聊天缓存；执行编排见 signer_runner.py。
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import random
from collections import defaultdict
from datetime import time as dt_time
from typing import List, Optional

from croniter import croniter
from pydantic import ValidationError

from tg_signer.config import (
    ActionT,
    ChooseOptionByImageAction,
    ClickButtonByCalculationProblemAction,
    ClickKeyboardByTextAction,
    JoinChatAction,
    PluginAction,
    ReplyByCalculationProblemAction,
    ReplyByImageRecognitionAction,
    SendDiceAction,
    SendTextAction,
    SignChatV3,
    SignConfigV3,
    SupportAction,
)
from tg_signer.core.client import OPENAI_USE_PROMPT, make_dirs
from tg_signer.core.context import UserSignerWorkerContext
from tg_signer.core.plugins import PluginTimeoutError
from tg_signer.pydantic_compat import model_validate
from tg_signer.runtime.errors import is_retry_blocked
from tg_signer.utils import UserInput, extract_flood_wait_seconds, print_to_user

_logger = logging.getLogger("tg-signer.signer_config")

# 长 FloodWait 阈值：等待秒数超过该值的限流不纳入步级重试。
# 与 compat.call_with_retry 的 max_flood_wait 默认值对齐（该处超限即上抛）。
FLOOD_WAIT_RETRY_MAX_SECONDS = 120


class SignerConfigMixin:
    def ensure_ctx(self) -> UserSignerWorkerContext:
        return UserSignerWorkerContext(
            sign_chats=defaultdict(list),
            chat_messages=defaultdict(dict),
            waiting_message=None,
            stop_after_current_action=False,
            stop_reason=None,
            last_callback_answer=None,
            current_action_index=None,
            current_action_total=None,
            current_action_description="",
            logged_action_message_markers=set(),
        )

    @staticmethod
    def _resolve_action_delay(action, fallback_delay: float) -> float:
        try:
            fallback = float(fallback_delay or 0)
            if math.isnan(fallback) or math.isinf(fallback) or fallback < 0:
                fallback = 0.0
        except (TypeError, ValueError):
            fallback = 0.0

        raw_delay = getattr(action, "delay", None)
        if raw_delay is None:
            return fallback

        delay_text = str(raw_delay).strip()
        if not delay_text:
            return fallback

        try:
            if "-" in delay_text:
                start_text, end_text = delay_text.split("-", 1)
                start = float(start_text)
                end = float(end_text)
                if (
                    math.isnan(start)
                    or math.isnan(end)
                    or math.isinf(start)
                    or math.isinf(end)
                ):
                    return fallback
                if end < start:
                    start, end = end, start
                res = random.uniform(start, end)
                if math.isnan(res) or math.isinf(res) or res < 0:
                    return fallback
                return res
            val = float(delay_text)
            if math.isnan(val) or math.isinf(val) or val < 0:
                return fallback
            return val
        except (TypeError, ValueError):
            return fallback

    def _load_chat_cache(self) -> List[dict]:
        account_name = getattr(self, "_account", None)
        if not account_name:
            return []
        cache_file = self.tasks_dir / str(account_name) / "chats_cache.json"
        if not cache_file.exists():
            return []
        try:
            with open(cache_file, "r", encoding="utf-8") as fp:
                data = json.load(fp)
            return data if isinstance(data, list) else []
        except (OSError, json.JSONDecodeError) as exc:
            # 缓存损坏不阻断执行（降级为无缓存），但留痕便于排查
            _logger.debug("读取聊天缓存失败 %s: %s", cache_file, exc)
            return []

    def _find_cached_chat(self, chat_id: int, name: Optional[str]) -> Optional[dict]:
        entries = self._load_chat_cache()

        candidate_ids = {chat_id}
        if isinstance(chat_id, int):
            candidate_ids.add(-chat_id)
            try:
                candidate_ids.add(int(f"-100{abs(chat_id)}"))
            except Exception:
                pass

        def _search_entries(cache_entries: List[dict]) -> Optional[dict]:
            for entry in cache_entries:
                try:
                    if entry.get("id") in candidate_ids:
                        return entry
                except Exception:
                    continue
            if name:
                name_key = name.strip().lower().lstrip("@")
                for entry in cache_entries:
                    username = (entry.get("username") or "").strip().lower()
                    title = (entry.get("title") or "").strip().lower()
                    if username and username == name_key:
                        return entry
                    if title and title == name.strip().lower():
                        return entry
            return None

        # 1. Search current account cache
        found = _search_entries(entries)
        if found:
            return found

        # 2. Search all other accounts caches
        try:
            for account_dir in self.tasks_dir.iterdir():
                if not account_dir.is_dir() or account_dir.name == self._account:
                    continue
                other_cache_file = account_dir / "chats_cache.json"
                if other_cache_file.exists():
                    try:
                        with open(other_cache_file, "r", encoding="utf-8") as fp:
                            other_data = json.load(fp)
                        if isinstance(other_data, list):
                            found = _search_entries(other_data)
                            if found:
                                return found
                    except (OSError, json.JSONDecodeError) as exc:
                        _logger.debug(
                            "读取其他账号聊天缓存失败 %s: %s", other_cache_file, exc
                        )
                        continue
        except OSError as exc:
            _logger.debug("遍历聊天缓存目录失败 %s: %s", self.tasks_dir, exc)

        return None

    @property
    def sign_record_file(self):
        sign_record_dir = self.task_dir / str(self.user.id)
        make_dirs(sign_record_dir)
        return sign_record_dir / "sign_record.json"

    def _ask_actions(
        self, input_: UserInput, available_actions: List[SupportAction] = None
    ) -> List[ActionT]:
        print_to_user(f"{input_.index_str}开始配置<动作>，请按照实际签到顺序配置。")
        available_actions = available_actions or list(SupportAction)
        actions = []
        while True:
            try:
                local_input_ = UserInput()
                print_to_user(f"第{len(actions) + 1}个动作: ")
                for action in available_actions:
                    print_to_user(f"  {action.value}: {action.desc}")
                print_to_user()
                action_str = local_input_("输入对应的数字选择动作: ").strip()
                action = SupportAction(int(action_str))
                if action not in available_actions:
                    raise ValueError(f"不支持的动作: {action}")
                if len(actions) == 0 and action not in [
                    SupportAction.SEND_TEXT,
                    SupportAction.SEND_DICE,
                    SupportAction.JOIN_CHAT,
                ]:
                    raise ValueError(
                        "第一个动作必须为发送文本、发送骰子或加入群组或频道"
                    )
                if action == SupportAction.SEND_TEXT:
                    text = local_input_("输入要发送的文本: ")
                    actions.append(SendTextAction(text=text))
                elif action == SupportAction.SEND_DICE:
                    dice = local_input_("输入要发送的骰子（如 🎲, 🎯）: ")
                    actions.append(SendDiceAction(dice=dice))
                elif action == SupportAction.CLICK_KEYBOARD_BY_TEXT:
                    text_of_btn_to_click = local_input_("键盘中需要点击的按钮文本: ")
                    actions.append(ClickKeyboardByTextAction(text=text_of_btn_to_click))
                elif action == SupportAction.CHOOSE_OPTION_BY_IMAGE:
                    print_to_user(
                        "图片识别将使用大模型回答，请确保大模型支持图片识别。"
                    )
                    actions.append(ChooseOptionByImageAction())
                elif action == SupportAction.REPLY_BY_CALCULATION_PROBLEM:
                    print_to_user("计算题将使用大模型回答。")
                    actions.append(ReplyByCalculationProblemAction())
                elif action == SupportAction.REPLY_BY_IMAGE_RECOGNITION:
                    print_to_user(
                        "AI will recognize text from image and send it automatically."
                    )
                    actions.append(ReplyByImageRecognitionAction())
                elif action == SupportAction.CLICK_BUTTON_BY_CALCULATION_PROBLEM:
                    print_to_user(
                        "AI will calculate the answer and click the matching button."
                    )
                    actions.append(ClickButtonByCalculationProblemAction())
                elif action == SupportAction.JOIN_CHAT:
                    target = local_input_(
                        "输入加群目标（@用户名、-100 群组 ID 或 t.me 链接）: "
                    )
                    actions.append(JoinChatAction(chat=target))
                elif action == SupportAction.CUSTOM_PLUGIN:
                    plugin_name = local_input_(
                        "输入插件名称 (如 math_solver): "
                    ).strip()
                    mode_str = local_input_(
                        "选择插件执行模式 (1: 监听响应 reactive, 2: 主动执行 active) [默认 1]: "
                    ).strip()
                    mode = "active" if mode_str == "2" else "reactive"
                    actions.append(PluginAction(plugin_name=plugin_name, mode=mode))
                else:
                    raise ValueError(f"不支持的动作: {action}")
                if local_input_("是否继续添加动作？(y/N)：").strip().lower() != "y":
                    break
            except (ValueError, ValidationError) as e:
                print_to_user("错误: ")
                print_to_user(e)
        input_.incr()
        return actions

    def ask_one(self) -> SignChatV3:
        input_ = UserInput(numbering_lang="chinese_simple")
        chat_id = int(input_("Chat ID（登录时最近对话输出中的ID）: "))
        name = input_("Chat名称（可选）: ")
        actions = self._ask_actions(input_)
        delete_after = (
            input_(
                "等待N秒后删除消息（发送消息后等待进行删除, '0'表示立即删除, 不需要删除直接回车）, N: "
            )
            or None
        )
        if delete_after:
            delete_after = int(delete_after)
        cfgs = {
            "chat_id": chat_id,
            "name": name,
            "delete_after": delete_after,
            "actions": actions,
        }

        return model_validate(SignChatV3, cfgs)

    def ask_for_config(self) -> "SignConfigV3":
        chats = []
        i = 1
        print_to_user(f"开始配置任务<{self.task_name}>\n")
        while True:
            print_to_user(f"第{i}个任务: ")
            try:
                chat = self.ask_one()
                print_to_user(chat)
                print_to_user(f"第{i}个任务配置成功\n")
                chats.append(chat)
            except Exception as e:
                print_to_user(e)
                print_to_user("配置失败")
                i -= 1
            continue_ = input("继续配置任务？(y/N)：")
            if continue_.strip().lower() != "y":
                break
            i += 1
        sign_at_prompt = "签到时间（time或crontab表达式，如'06:00:00'或'0 6 * * *'）: "
        sign_at_str = input(sign_at_prompt) or "06:00:00"
        while not (sign_at := self._validate_sign_at(sign_at_str)):
            print_to_user("请输入正确的时间格式")
            sign_at_str = input(sign_at_prompt) or "06:00:00"

        random_seconds_str = input("签到时间误差随机秒数（默认为0）: ") or "0"
        random_seconds = int(float(random_seconds_str))

        config = model_validate(
            SignConfigV3,
            {
                "chats": chats,
                "sign_at": sign_at,
                "random_seconds": random_seconds,
            },
        )
        if config.requires_ai:
            print_to_user(OPENAI_USE_PROMPT)
        return config

    @classmethod
    def _validate_sign_at(cls, sign_at_str: str) -> Optional[str]:
        if not sign_at_str or not isinstance(sign_at_str, str):
            return None
        sign_at_str = sign_at_str.replace("：", ":").strip()
        if not sign_at_str:
            return None

        try:
            sign_at = dt_time.fromisoformat(sign_at_str)
            crontab_expr = cls._time_to_crontab(sign_at)
        except (ValueError, TypeError):
            try:
                croniter(sign_at_str)
                crontab_expr = sign_at_str
            except (ValueError, TypeError):
                # CroniterBadCronError 继承自 ValueError，非法 cron 统一在此判定为无效
                return None
        return crontab_expr

    @staticmethod
    def _time_to_crontab(sign_at: dt_time) -> str:
        return f"{sign_at.minute} {sign_at.hour} * * *"

    def load_sign_record(self):
        sign_record = {}
        if not self.sign_record_file.is_file():
            try:
                from tg_signer.atomic_io import write_json_atomic

                write_json_atomic(self.sign_record_file, sign_record)
            except Exception:
                with open(self.sign_record_file, "w", encoding="utf-8") as fp:
                    json.dump(sign_record, fp)
            return sign_record

        try:
            with open(self.sign_record_file, "r", encoding="utf-8") as fp:
                sign_record = json.load(fp)
            if not isinstance(sign_record, dict):
                sign_record = {}
        except Exception as exc:
            _logger.warning(
                "签到记录文件损坏或不可读，重置为空字典: %s (%s)",
                self.sign_record_file,
                exc,
            )
            sign_record = {}
            try:
                from tg_signer.atomic_io import write_json_atomic

                write_json_atomic(self.sign_record_file, sign_record)
            except Exception:
                pass
        return sign_record

    @staticmethod
    def _is_transient_step_error(exc: Exception) -> bool:
        """判断步骤级错误是否为瞬时故障（值得在当前步骤重试）。
        仅用于流程内步级重试，避免因单步瞬时失败而重启整个脚本流程。
        配额耗尽、计费限制等永久错误不视为瞬时故障；
        长 FloodWait（超过 FLOOD_WAIT_RETRY_MAX_SECONDS）同样不重试：
        等待时间已超出单步可承受范围，应由上层登记冷却并结束本次运行。
        """
        if is_retry_blocked(exc):
            return False
        if isinstance(exc, PluginTimeoutError):
            return False
        if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
            return True
        flood_seconds = extract_flood_wait_seconds(exc)
        if flood_seconds is not None and flood_seconds > FLOOD_WAIT_RETRY_MAX_SECONDS:
            return False
        text = str(exc).lower()
        # 永久错误优先排除，避免 "429 Too Many Requests: insufficient_quota" 被误判
        permanent_markers = (
            "quota exceeded",
            "resource_exhausted",
            "insufficient_quota",
            "billing hard limit",
            "out of quota",
            "exceeded your current quota",
            "check your plan and billing",
            "invalid api key",
            "invalid_request_error",
            "authentication",
            "permission denied",
        )
        if any(marker in text for marker in permanent_markers):
            return False
        transient_markers = (
            "timeout",
            "timed out",
            "connection reset",
            "connection refused",
            "connection aborted",
            "temporary failure",
            "service unavailable",
            "bad gateway",
            "gateway timeout",
            "too many requests",
            "rate limit",
            "floodwait",
            "flood_wait",
            "flood wait",
            "network is unreachable",
        )
        return any(marker in text for marker in transient_markers)
