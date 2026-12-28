import re
from datetime import time
from enum import Enum
from functools import cached_property
from typing import (
    Any,
    ClassVar,
    Dict,
    List,
    Literal,
    Optional,
    Tuple,
    Type,
    Union,
)

from pydantic import (
    AnyHttpUrl,
    BaseModel,
    Field,
    ValidationError,
    conint,
    root_validator,
    validator,
)
from typing_extensions import Self, TypeAlias

try:
    from pydantic import ConfigDict
except ImportError:  # pragma: no cover - pydantic v1 compatibility
    ConfigDict = None

from tg_signer.flow_delay import normalize_delay_seconds
from tg_signer.pydantic_compat import IS_V2 as _PYDANTIC_V2
from tg_signer.pydantic_compat import model_dump as _compat_model_dump
from tg_signer.pydantic_compat import model_validate as _compat_model_validate

try:
    from pyrogram.types import Chat, Message
except Exception:  # pragma: no cover - import fallback for unsupported runtimes

    class Chat:  # type: ignore[no-redef]
        pass

    class Message:  # type: ignore[no-redef]
        pass


class BaseJSONConfig(BaseModel):
    version: ClassVar[Union[str, int]] = 0
    olds: ClassVar[Optional[List[Type["BaseJSONConfig"]]]] = None
    is_current: ClassVar[bool] = False

    if _PYDANTIC_V2 and ConfigDict is not None:
        model_config = ConfigDict(
            ignored_types=(cached_property,),
            arbitrary_types_allowed=True,
        )
    else:

        class Config:
            keep_untouched = (cached_property,)
            arbitrary_types_allowed = True

    @classmethod
    def valid(cls, d):
        try:
            return _compat_model_validate(cls, d)
        except (ValidationError, TypeError):
            return None

    def to_jsonable(self):
        return _compat_model_dump(self)

    @classmethod
    def to_current(cls, obj: Self):
        return obj

    @classmethod
    def load(cls, d: dict) -> Optional[Tuple[Self, bool]]:
        if instance := cls.valid(d):
            return instance, False
        for old in cls.olds or []:
            if old_inst := old.valid(d):
                return old.to_current(old_inst), True
        return None


class SignConfigV1(BaseJSONConfig):
    version = 1

    chat_id: int
    sign_text: str
    sign_at: time
    random_seconds: int

    @classmethod
    def to_current(cls, obj: "SignConfigV1"):
        return SignConfigV2(
            chats=[
                SignChatV2(
                    chat_id=obj.chat_id,
                    sign_text=obj.sign_text,
                    delete_after=None,
                )
            ],
            sign_at=str(obj.sign_at),
            random_seconds=obj.random_seconds,
        )


class SignChatV2(BaseJSONConfig):
    version: ClassVar = 2
    chat_id: int
    delete_after: Optional[int] = None
    sign_text: Union[str, Literal["🎲", "🎯", "🏀", "⚽", "🎳", "🎰"]]
    as_dice: bool = False  # 作为Dice类型的emoji进行发送
    text_of_btn_to_click: Optional[str] = None  # 需要点击的按钮的文本
    choose_option_by_image: bool = False  # 需要根据图片选择选项
    has_calculation_problem: bool = False  # 是否有计算题

    @property
    def need_response(self):
        return (
            bool(self.text_of_btn_to_click)
            or self.choose_option_by_image
            or self.has_calculation_problem
        )


class SignConfigV2(BaseJSONConfig):
    version: ClassVar = 2
    olds: ClassVar = [SignConfigV1]
    is_current: ClassVar = False

    chats: List[SignChatV2]
    sign_at: str  # 签到时间，time或crontab表达式
    random_seconds: int = 0
    sign_interval: int = 1  # 连续签到的间隔时间，单位秒
    execution_engine: Optional[str] = None

    @classmethod
    def to_current(cls, obj: Union["SignConfigV2", "SignConfigV1"]):
        if isinstance(obj, SignConfigV1):
            obj = SignConfigV1.to_current(obj)
        v3_chats = []
        for chat in obj.chats:
            actions = []
            if chat.sign_text:
                if chat.as_dice:
                    actions.append(SendDiceAction(dice=chat.sign_text))
                else:
                    actions.append(SendTextAction(text=chat.sign_text))
            if chat.text_of_btn_to_click:
                actions.append(
                    ClickKeyboardByTextAction(text=chat.text_of_btn_to_click)
                )
            if chat.choose_option_by_image:
                actions.append(ChooseOptionByImageAction())
            if chat.has_calculation_problem:
                actions.append(ReplyByCalculationProblemAction())
            v3_chats.append(
                SignChatV3(
                    chat_id=chat.chat_id,
                    delete_after=chat.delete_after,
                    actions=actions,
                )
            )
        return SignConfigV3(
            sign_at=obj.sign_at,
            random_seconds=obj.random_seconds,
            sign_interval=obj.sign_interval,
            chats=v3_chats,
        )


class SupportAction(int, Enum):
    SEND_TEXT = 1  # 发送普通文本
    SEND_DICE = 2  # 发送Dice类型的emoji
    CLICK_KEYBOARD_BY_TEXT = 3  # 根据文本点击键盘
    CHOOSE_OPTION_BY_IMAGE = 4  # 根据图片选择选项
    REPLY_BY_CALCULATION_PROBLEM = 5  # 回复计算题
    REPLY_BY_IMAGE_RECOGNITION = 6  # AI image recognition then send text
    CLICK_BUTTON_BY_CALCULATION_PROBLEM = 7  # AI calculation then click button
    KEYWORD_NOTIFY = 8  # Listen for keywords
    JOIN_CHAT = 10
    REPLY_BY_POETRY = 11  # AI 诗词填空
    AI_GROUP_REPLY = 12
    CUSTOM_PLUGIN = 99  # 自定义插件动作（13-98 预留给未来官方通用动作）

    @property
    def desc(self):
        return {
            SupportAction.SEND_TEXT: "发送普通文本",
            SupportAction.SEND_DICE: "发送Dice类型的emoji",
            SupportAction.CLICK_KEYBOARD_BY_TEXT: "根据文本点击键盘",
            SupportAction.CHOOSE_OPTION_BY_IMAGE: "根据图片选择选项",
            SupportAction.REPLY_BY_CALCULATION_PROBLEM: "回复计算题",
            SupportAction.REPLY_BY_IMAGE_RECOGNITION: "AI image recognition then send text",
            SupportAction.CLICK_BUTTON_BY_CALCULATION_PROBLEM: "AI calculation then click button",
            SupportAction.KEYWORD_NOTIFY: "关键词监听",
            SupportAction.JOIN_CHAT: "加入群组或频道",
            SupportAction.REPLY_BY_POETRY: "AI 诗词填空",
            SupportAction.AI_GROUP_REPLY: "AI 群聊回复",
            SupportAction.CUSTOM_PLUGIN: "自定义插件",
        }[self]


class SignAction(BaseModel):
    action: SupportAction
    delay: Optional[str] = None
    continue_on_error: bool = False
    skip_if_matched: Optional[str] = None
    stop_flow_on_terminal: bool = False
    wait_for_reply: bool = False
    reply_success_patterns: List[str] = Field(default_factory=list)
    reply_failure_patterns: List[str] = Field(default_factory=list)
    reply_timeout_seconds: float = 90.0
    reply_retry_keywords: List[str] = Field(default_factory=list)
    reply_retry_interval: float = 10.0
    reply_retry_max_attempts: int = 3
    semantic_result: Optional[Dict[str, Any]] = None
    semantic_triage: Optional[Dict[str, Any]] = None
    semantic_button: Optional[Dict[str, Any]] = None

    @validator("reply_success_patterns", "reply_failure_patterns", each_item=True)
    def _validate_reply_patterns(cls, v: str) -> str:
        if v:
            try:
                re.compile(v)
            except Exception as e:
                raise ValueError(f"正则表达式语法错误 '{v}': {e}")
            from tg_signer.utils import is_unsafe_keyword_regex

            if is_unsafe_keyword_regex(v):
                raise ValueError(f"正则表达式存在灾难性回溯风险(ReDoS): '{v}'")
        return v


def normalize_join_chat_target(value: object) -> Union[str, int]:
    if isinstance(value, str):
        value = value.strip()
        if re.fullmatch(r"-100[0-9]{1,16}", value):
            value = int(value)
        elif re.fullmatch(r"@[A-Za-z][A-Za-z0-9_]{0,31}", value):
            return value
        else:
            link = re.fullmatch(
                r"(?:https?://)?t\.me/(\+[A-Za-z0-9_-]+|joinchat/[A-Za-z0-9_-]+|[A-Za-z][A-Za-z0-9_]{0,31})/?",
                value,
                flags=re.IGNORECASE,
            )
            if link:
                target = link.group(1)
                if target.startswith("+") or "/" in target:
                    return "https://t.me/" + target
                return "@" + target
    if (
        type(value) is int
        and -(2**63) <= value < -100
        and str(value).startswith("-100")
    ):
        return value
    raise ValueError("加群目标必须为 @用户名、-100 群组 ID 或有效格式的 t.me 链接")


JOIN_CHAT_DAILY_LIMIT = 5
JOIN_CHAT_MIN_INTERVAL_SECONDS = 1
JOIN_CHAT_MAX_INTERVAL_SECONDS = 60


class JoinChatAction(SignAction):
    action: Literal[SupportAction.JOIN_CHAT] = SupportAction.JOIN_CHAT
    chat: Union[int, str] = Field(repr=False)
    daily_limit: Optional[int] = Field(None, ge=1, le=JOIN_CHAT_DAILY_LIMIT)
    min_interval_seconds: Optional[int] = Field(
        None, ge=JOIN_CHAT_MIN_INTERVAL_SECONDS, le=JOIN_CHAT_MAX_INTERVAL_SECONDS
    )

    @validator("daily_limit", "min_interval_seconds", pre=True)
    def _validate_guardrail_integer(cls, value):
        if value is not None and type(value) is not int:
            raise ValueError("加群护栏必须为整数")
        return value

    @validator("chat", pre=True)
    def _validate_chat(cls, value):
        if isinstance(value, str) and ("{{" in value or "{dict:" in value):
            return value
        return normalize_join_chat_target(value)


class SendTextAction(SignAction):
    action: Literal[SupportAction.SEND_TEXT] = SupportAction.SEND_TEXT
    text: str


class SendDiceAction(SignAction):
    action: Literal[SupportAction.SEND_DICE] = SupportAction.SEND_DICE
    dice: Union[Literal["🎲", "🎯", "🏀", "⚽", "🎳", "🎰"], str]


class ClickKeyboardByTextAction(SignAction):
    action: Literal[SupportAction.CLICK_KEYBOARD_BY_TEXT] = (
        SupportAction.CLICK_KEYBOARD_BY_TEXT
    )
    text: str
    match_mode: Optional[Literal["exact"]] = None
    button_index: Optional[conint(strict=True, ge=0)] = None

    @validator("button_index")
    def validate_button_index(cls, value, values):
        if value is not None and values.get("match_mode") != "exact":
            raise ValueError("button_index requires exact match_mode")
        return value


class ChooseOptionByImageAction(SignAction):
    action: Literal[SupportAction.CHOOSE_OPTION_BY_IMAGE] = (
        SupportAction.CHOOSE_OPTION_BY_IMAGE
    )
    ai_prompt: Optional[str] = None
    allow_separate_keyboard: bool = True
    keyboard_wait_seconds: float = Field(5.0, ge=0.0, le=60.0)


class ReplyByPoetryAction(SignAction):
    action: Literal[SupportAction.REPLY_BY_POETRY] = SupportAction.REPLY_BY_POETRY
    ai_prompt: Optional[str] = None
    reply_mode: Literal["auto", "text", "button"] = "auto"


class AiGroupReplyAction(SignAction):
    action: Literal[SupportAction.AI_GROUP_REPLY] = SupportAction.AI_GROUP_REPLY
    reply_requirement: Optional[str] = Field(None, max_length=500, repr=False)
    remind_after_days: Optional[int] = Field(None, ge=1, le=365)
    confirmed_provider: Optional[str] = None
    confirmed_model: Optional[str] = None
    confirmed_endpoint_fingerprint: Optional[str] = None
    confirmed_chat_id: Optional[int] = None

    @validator("reply_requirement", pre=True)
    def _normalize_reply_requirement(cls, value):
        return (value.strip() or None) if isinstance(value, str) else value

    @validator("remind_after_days", "confirmed_chat_id", pre=True)
    def _validate_group_reply_integer(cls, value):
        if value is not None and type(value) is not int:
            raise ValueError("必须为整数")
        return value


class ReplyByCalculationProblemAction(SignAction):
    action: Literal[SupportAction.REPLY_BY_CALCULATION_PROBLEM] = (
        SupportAction.REPLY_BY_CALCULATION_PROBLEM
    )
    ai_prompt: Optional[str] = None


class ReplyByImageRecognitionAction(SignAction):
    action: Literal[SupportAction.REPLY_BY_IMAGE_RECOGNITION] = (
        SupportAction.REPLY_BY_IMAGE_RECOGNITION
    )
    ai_prompt: Optional[str] = None


class ClickButtonByCalculationProblemAction(SignAction):
    action: Literal[SupportAction.CLICK_BUTTON_BY_CALCULATION_PROBLEM] = (
        SupportAction.CLICK_BUTTON_BY_CALCULATION_PROBLEM
    )
    ai_prompt: Optional[str] = None


class KeywordNotifyAction(SignAction):
    action: Literal[SupportAction.KEYWORD_NOTIFY] = SupportAction.KEYWORD_NOTIFY
    keywords: List[str]
    match_mode: Literal["contains", "exact", "regex"] = "contains"
    ignore_case: bool = True
    # 默认忽略自己发送的消息，避免自动回复/后续动作死循环
    ignore_self: bool = True
    # 限定监听时间段（HH:MM，支持跨午夜）；均空表示全天
    active_time_start: Optional[str] = None
    active_time_end: Optional[str] = None
    push_channel: Literal["telegram", "forward", "bark", "custom", "continue"] = (
        "telegram"
    )
    bark_url: Optional[str] = None
    custom_url: Optional[str] = None
    forward_chat_id: Optional[Union[int, str]] = None
    forward_message_thread_id: Optional[int] = None
    continue_chat_id: Optional[Union[int, str]] = None
    continue_message_thread_id: Optional[int] = None
    continue_action_interval: float = 1
    continue_actions: List[Dict[str, Any]] = Field(default_factory=list)

    @root_validator
    def _check_keyword_regex_safety(cls, values):  # noqa: N805
        """阻断灾难性回溯（ReDoS）关键词正则。

        match_mode 定义在 keywords 之后，field validator 拿不到 match_mode，
        必须用 root_validator 在字段校验完成后统一判定。
        """
        from tg_signer.utils import is_unsafe_keyword_regex

        if not isinstance(values, dict):
            return values
        mode = str(values.get("match_mode") or "contains").strip()
        if mode != "regex":
            return values
        raw = values.get("keywords")
        items = raw if isinstance(raw, list) else [raw]
        unsafe = [
            str(k) for k in (items or []) if k and is_unsafe_keyword_regex(str(k))
        ]
        if unsafe:
            raise ValueError(
                "关键词正则存在灾难性回溯风险（可能导致服务无响应），请避免 "
                "「组内含可变长度且整体被重复」的写法，如 ^(\\w+\\s?)*$："
                + "; ".join(unsafe[:3])
            )
        return values


class PluginAction(SignAction):
    action: Literal[SupportAction.CUSTOM_PLUGIN] = SupportAction.CUSTOM_PLUGIN
    plugin_name: str
    mode: Literal["reactive", "active"] = "reactive"
    timeout: Optional[float] = None
    params: Dict[str, Any] = Field(default_factory=dict)


ActionT: TypeAlias = Union[
    SendTextAction,
    SendDiceAction,
    ClickKeyboardByTextAction,
    ChooseOptionByImageAction,
    ReplyByCalculationProblemAction,
    ReplyByImageRecognitionAction,
    ClickButtonByCalculationProblemAction,
    KeywordNotifyAction,
    JoinChatAction,
    ReplyByPoetryAction,
    AiGroupReplyAction,
    PluginAction,
]


class WorkflowConfigError(ValueError):
    """工作流配置与拓扑结构异常基类"""


class FlowNodeType(str, Enum):
    ACTION = "action"
    CONDITION = "condition"
    WAIT_EVENT = "wait_event"
    DELAY = "delay"
    EXTRACTOR = "extractor"
    SUBFLOW = "subflow"
    PARALLEL = "parallel"


class FlowStepConfig(BaseModel):
    step_id: str
    node_type: FlowNodeType = FlowNodeType.ACTION
    name: Optional[str] = None
    next_step_id: Optional[str] = None
    on_failure_step_id: Optional[str] = None
    terminal_policy: str = "ignore"
    terminal_branch_target: Optional[str] = None
    run_if: Optional[str] = None
    skip_if: Optional[str] = None
    timeout_seconds: float = 90.0
    timeout_exact: bool = False
    retry_policy: Dict[str, Any] = Field(default_factory=dict)
    loop_policy: Dict[str, Any] = Field(default_factory=dict)

    # 1. Action 专用
    action_type: Optional[SupportAction] = None
    params: Dict[str, Any] = Field(default_factory=dict)
    config: Optional[Dict[str, Any]] = None

    # 2. Condition 专用
    cases: List[Dict[str, str]] = Field(default_factory=list)
    default_target_id: Optional[str] = None

    # 3. WaitEvent 专用
    event_type: str = "NEW_MESSAGE"
    filter_patterns: List[str] = Field(default_factory=list)
    success_patterns: List[str] = Field(default_factory=list)
    failure_patterns: List[str] = Field(default_factory=list)
    semantic_result: Optional[Dict[str, Any]] = None
    retry_keywords: List[str] = Field(default_factory=list)
    retry_interval: float = 10.0
    max_retries: int = 3
    action_node_id: Optional[str] = None

    @validator(
        "filter_patterns", "success_patterns", "failure_patterns", each_item=True
    )
    def _validate_pattern_syntax(cls, v: str) -> str:
        if v:
            try:
                re.compile(v)
            except Exception as e:
                raise ValueError(f"正则表达式语法错误 '{v}': {e}")
            from tg_signer.utils import is_unsafe_keyword_regex

            if is_unsafe_keyword_regex(v):
                raise ValueError(f"正则表达式存在灾难性回溯风险(ReDoS): '{v}'")
        return v

    # 4. Delay 专用
    delay_seconds: Union[float, str] = 1.0

    @validator("delay_seconds", pre=True)
    def _parse_delay_seconds(cls, value):
        return normalize_delay_seconds(value)

    # 5. Extractor 专用
    source_field: str = "prev.output"
    regex: str = ""
    variable_name: Optional[str] = None
    export_vars: Dict[str, str] = Field(default_factory=dict)

    @root_validator(pre=True)
    def _normalize_flow_step_fields(cls, values):
        if isinstance(values, dict):
            v_name = values.get("variable_name")
            ev = values.get("export_vars")
            if v_name and not ev:
                values["export_vars"] = {"1": v_name}
            if "seconds" in values and "delay_seconds" not in values:
                values["delay_seconds"] = values["seconds"]
        return values

    # 6. Subflow 专用
    subflow_graph: Optional[Dict[str, Any]] = None
    subflow_id: Optional[str] = None
    input_vars: Dict[str, str] = Field(default_factory=dict)
    output_vars: Dict[str, str] = Field(default_factory=dict)

    # 7. Parallel 专用
    branches: List[Dict[str, Any]] = Field(default_factory=list)
    parallel_mode: str = "all"
    max_concurrency: Optional[int] = None
    join_strategy: str = "merge"

    @validator("node_type", pre=True)
    def _parse_node_type(cls, v):
        if not v:
            return FlowNodeType.ACTION
        if isinstance(v, FlowNodeType):
            return v
        try:
            return FlowNodeType(str(v).lower())
        except ValueError:
            raise ValueError(f"未知或不支持的节点类型: {v}")

    @root_validator
    def _validate_node_type_specific_fields(cls, values):
        if not isinstance(values, dict):
            return values
        ntype = values.get("node_type")
        step_id = values.get("step_id", "unknown")

        if ntype == FlowNodeType.ACTION:
            act = values.get("action_type")
            cfg = values.get("config") or {}
            params = values.get("params") or {}
            has_action_in_data = (
                act is not None
                or "action" in cfg
                or "action_type" in cfg
                or "action" in params
                or "action_type" in params
            )
            if not has_action_in_data:
                raise WorkflowConfigError(
                    f"步骤 '{step_id}' 为动作节点，必须提供 action_type"
                )

        elif ntype == FlowNodeType.DELAY:
            d_sec = values.get("delay_seconds")
            if isinstance(d_sec, float) and d_sec < 0:
                raise WorkflowConfigError(f"步骤 '{step_id}' 延迟秒数必须非负: {d_sec}")

        elif ntype == FlowNodeType.CONDITION:
            cases = values.get("cases") or []
            def_t = values.get("default_target_id")
            if not cases and not def_t:
                raise WorkflowConfigError(
                    f"步骤 '{step_id}' 条件节点必须配置 cases 或 default_target_id 至少一个出口"
                )

        elif ntype == FlowNodeType.PARALLEL:
            branches = values.get("branches") or []
            if not branches:
                raise WorkflowConfigError(
                    f"步骤 '{step_id}' 并行节点必须配置非空 branches"
                )

        return values

    @validator("action_type", pre=True)
    def _parse_action_type(cls, v):
        if v is None:
            return None
        if isinstance(v, SupportAction):
            return v
        if isinstance(v, int):
            try:
                return SupportAction(v)
            except ValueError:
                return v
        if isinstance(v, str):
            v_clean = v.strip().upper()
            if hasattr(SupportAction, v_clean):
                return getattr(SupportAction, v_clean)
            try:
                return SupportAction(int(v))
            except (ValueError, TypeError):
                pass
        return v

    if _PYDANTIC_V2 and ConfigDict is not None:
        model_config = ConfigDict(
            use_enum_values=False,
            arbitrary_types_allowed=True,
        )


class WorkflowStepConfig(BaseModel):
    step_id: str
    action_type: SupportAction
    config: Dict[str, Any] = Field(default_factory=dict)
    next_step_id: Optional[str] = None
    on_failure_step_id: Optional[str] = None
    allow_loop: bool = False
    max_retries: Optional[int] = None

    @validator("action_type", pre=True)
    def _parse_action_type(cls, v):
        if isinstance(v, SupportAction):
            return v
        if isinstance(v, int):
            try:
                return SupportAction(v)
            except ValueError:
                return v
        if isinstance(v, str):
            v_clean = v.strip().upper()
            if hasattr(SupportAction, v_clean):
                return getattr(SupportAction, v_clean)
            try:
                return SupportAction(int(v))
            except (ValueError, TypeError):
                pass
        return v

    if _PYDANTIC_V2 and ConfigDict is not None:
        model_config = ConfigDict(
            use_enum_values=False,
            arbitrary_types_allowed=True,
        )

    @root_validator
    def _validate_step_config(cls, values):
        if not isinstance(values, dict):
            return values
        raw_id = values.get("step_id")
        step_id = str(raw_id or "").strip()
        if not step_id:
            raise WorkflowConfigError("step_id 不能为空")
        if step_id in {"COMPLETE", "FAIL"}:
            raise WorkflowConfigError(f"step_id 不能使用保留哨兵名: {step_id}")
        values["step_id"] = step_id

        allow_loop = bool(values.get("allow_loop", False))
        max_retries = values.get("max_retries")
        if allow_loop:
            if max_retries is None or max_retries < 0:
                raise WorkflowConfigError(
                    f"步骤 '{step_id}' 允许循环 (allow_loop=True) 时必须配置非负 max_retries"
                )
        else:
            if max_retries is not None:
                raise WorkflowConfigError(
                    f"步骤 '{step_id}' 未允许循环 (allow_loop=False)，max_retries 必须为 None"
                )

        cfg = values.get("config") or {}
        action_type = values.get("action_type")
        if "action" in cfg:
            raw_action = cfg["action"]
            raw_val = raw_action.value if hasattr(raw_action, "value") else raw_action
            act_val = (
                action_type.value if hasattr(action_type, "value") else action_type
            )
            if raw_val != act_val:
                raise WorkflowConfigError(
                    f"步骤 '{step_id}' config 中的 action ({raw_val}) 与 action_type ({act_val}) 不一致"
                )
        return values

    def to_workflow_step(self):
        from tg_signer.core.workflow_engine import WorkflowStep

        return WorkflowStep(
            step_id=self.step_id,
            action_type=self.action_type,
            next_step_id=self.next_step_id,
            on_failure_step_id=self.on_failure_step_id,
            allow_loop=self.allow_loop,
            max_retries=self.max_retries,
            config=self.config,
        )


ACTION_MODEL_MAP: Dict[SupportAction, Type[SignAction]] = {
    SupportAction.SEND_TEXT: SendTextAction,
    SupportAction.SEND_DICE: SendDiceAction,
    SupportAction.CLICK_KEYBOARD_BY_TEXT: ClickKeyboardByTextAction,
    SupportAction.CHOOSE_OPTION_BY_IMAGE: ChooseOptionByImageAction,
    SupportAction.REPLY_BY_CALCULATION_PROBLEM: ReplyByCalculationProblemAction,
    SupportAction.REPLY_BY_IMAGE_RECOGNITION: ReplyByImageRecognitionAction,
    SupportAction.CLICK_BUTTON_BY_CALCULATION_PROBLEM: ClickButtonByCalculationProblemAction,
    SupportAction.KEYWORD_NOTIFY: KeywordNotifyAction,
    SupportAction.JOIN_CHAT: JoinChatAction,
    SupportAction.REPLY_BY_POETRY: ReplyByPoetryAction,
    SupportAction.AI_GROUP_REPLY: AiGroupReplyAction,
    SupportAction.CUSTOM_PLUGIN: PluginAction,
}


def action_from_step(step: Union[WorkflowStepConfig, FlowStepConfig]) -> ActionT:
    model_cls = ACTION_MODEL_MAP.get(step.action_type)
    if model_cls is None:
        raise WorkflowConfigError(
            f"步骤 '{step.step_id}' 未知的动作类型: {step.action_type}"
        )
    data = dict(getattr(step, "config", None) or {})
    if hasattr(step, "params") and isinstance(step.params, dict):
        data.update(step.params)
    data["action"] = step.action_type
    try:
        return model_cls(**data)
    except (ValidationError, ValueError) as err:
        raise WorkflowConfigError(f"步骤 '{step.step_id}' 动作配置无效: {err}") from err


class ResolvedTaskTarget(BaseModel):
    """可选 peer 恢复信息，任务身份始终取 chat_id。"""

    username: Optional[str] = None

    @validator("username")
    def validate_username(cls, value):
        if value is not None and not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,31}", value):
            raise ValueError("invalid Telegram username")
        return value


class SignChatV3(BaseJSONConfig):
    version: ClassVar = 3
    chat_id: int
    resolved_target: Optional[ResolvedTaskTarget] = None
    name: Optional[str] = None
    delete_after: Optional[int] = None
    actions: Optional[List[ActionT]] = None
    steps: Optional[List[Union[WorkflowStepConfig, FlowStepConfig]]] = None
    flow_graph: Optional[Dict[str, Any]] = None
    initial_step_id: Optional[str] = None
    action_interval: float = 1  # actions的间隔时间，单位秒
    message_thread_id: Optional[int] = None
    next_task_on_success: Optional[str] = None
    next_task_delay_seconds: Optional[float] = None
    execution_engine: Optional[str] = None

    @validator("steps", pre=True)
    def _parse_steps_discriminator(cls, v):
        if not v:
            return v
        parsed = []
        for item in v:
            if isinstance(item, (FlowStepConfig, WorkflowStepConfig)):
                parsed.append(item)
                continue
            if isinstance(item, dict):
                has_node_type = "node_type" in item
                has_flow_specific_fields = any(
                    k in item
                    for k in (
                        "cases",
                        "filter_patterns",
                        "delay_seconds",
                        "regex",
                        "subflow_graph",
                        "branches",
                        "terminal_branch_target",
                    )
                )
                if has_node_type or has_flow_specific_fields:
                    parsed.append(FlowStepConfig(**item))
                else:
                    parsed.append(WorkflowStepConfig(**item))
            else:
                parsed.append(item)
        return parsed

    @root_validator
    def _validate_flow_sources(cls, values):
        if not isinstance(values, dict):
            return values
        actions = values.get("actions")
        steps = values.get("steps")
        flow_graph = values.get("flow_graph")
        initial_step_id = values.get("initial_step_id")

        has_actions = actions is not None
        has_steps = steps is not None
        has_flow_graph = flow_graph is not None

        sources_count = sum(
            1 for flag in (has_actions, has_steps, has_flow_graph) if flag
        )
        if sources_count != 1:
            raise WorkflowConfigError(
                "actions、steps、flow_graph 只能配置且必须配置其中一个非空来源"
            )

        if actions is not None:
            return values

        if flow_graph is not None:
            if not isinstance(flow_graph, dict):
                raise WorkflowConfigError("flow_graph 必须为字典对象")
            return values

        if steps is not None:
            if len(steps) == 0:
                raise WorkflowConfigError("工作流 steps 列表不能为空")

            # 统一校验 step_id 唯一性与非空
            step_ids = []
            for s in steps:
                s_id = getattr(s, "step_id", None) or (
                    s.get("step_id") if isinstance(s, dict) else None
                )
                if not s_id:
                    raise WorkflowConfigError("步骤必须包含非空 step_id")
                if s_id in step_ids:
                    raise WorkflowConfigError(f"存在重复的 step_id: {s_id}")
                step_ids.append(s_id)

            has_flow_step = any(isinstance(s, FlowStepConfig) for s in steps)
            if not has_flow_step:
                if not initial_step_id or not str(initial_step_id).strip():
                    raise WorkflowConfigError(
                        "配置工作流 steps 时必须提供 initial_step_id"
                    )
                if initial_step_id not in step_ids:
                    raise WorkflowConfigError(
                        f"initial_step_id '{initial_step_id}' 不在 steps 列表中"
                    )

            # 静态拓扑校验：统一通过 ExecutionGraph.compile 进行闭环图校验，替代旧版 WorkflowEngine 校验
            from tg_signer.core.flow_models import ExecutionGraph
            from tg_signer.core.flow_normalizer import GraphValidationError

            dummy_chat = cls.construct(
                chat_id=values.get("chat_id", 0),
                steps=steps,
                initial_step_id=initial_step_id,
            )
            try:
                ExecutionGraph.compile(dummy_chat)
            except GraphValidationError as err:
                raise WorkflowConfigError(f"工作流拓扑结构无效: {err}") from err
            except Exception as err:
                raise WorkflowConfigError(f"工作流拓扑结构无效: {err}") from err

        return values

    def to_jsonable(self):
        data = super().to_jsonable()
        if self.flow_graph is not None:
            data.pop("actions", None)
            data.pop("steps", None)
            data.pop("initial_step_id", None)
        elif self.steps is not None:
            data.pop("actions", None)
            data.pop("flow_graph", None)
        elif self.actions is not None:
            data.pop("steps", None)
            data.pop("flow_graph", None)
            data.pop("initial_step_id", None)
        return data

    def __repr__(self) -> str:
        if self.flow_graph is not None:
            return (
                f"SignChatV3(chat_id={self.chat_id}, "
                f"delete_after={self.delete_after}, "
                f"flow_graph=[graph IR]), "
                f"action_interval={self.action_interval}"
            )
        if self.steps is not None:
            return (
                f"SignChatV3(chat_id={self.chat_id}, "
                f"delete_after={self.delete_after}, "
                f"steps=[{len(self.steps)} steps], "
                f"initial_step_id='{self.initial_step_id}'),"
                f"action_interval={self.action_interval}"
            )
        act_len = len(self.actions) if self.actions is not None else 0
        return (
            f"SignChatV3(chat_id={self.chat_id}, "
            f"delete_after={self.delete_after}, "
            f"actions=[{act_len} actions]),"
            f"action_interval={self.action_interval}"
        )

    def __str__(self) -> str:
        from tg_signer.utils import format_sign_chat_box

        return format_sign_chat_box(self)

    @property
    def requires_ai(self) -> bool:
        return self.requires_ai_setup or self.has_ai_group_reply

    @property
    def requires_ai_setup(self) -> bool:
        """动作是否使用旧版运行前 AI 配置流程。"""
        ai_actions = {
            SupportAction.CHOOSE_OPTION_BY_IMAGE,
            SupportAction.REPLY_BY_CALCULATION_PROBLEM,
            SupportAction.REPLY_BY_IMAGE_RECOGNITION,
            SupportAction.CLICK_BUTTON_BY_CALCULATION_PROBLEM,
            SupportAction.REPLY_BY_POETRY,
        }
        return self._has_action_types(ai_actions)

    @property
    def has_ai_group_reply(self) -> bool:
        return self._has_action_types({SupportAction.AI_GROUP_REPLY})

    def _has_action_types(self, types: set[SupportAction]) -> bool:
        action_values = {action.value for action in types}
        action_names = {action.name for action in types}

        def matches(action: Any) -> bool:
            try:
                return (
                    str(action).strip().upper() in action_names
                    or int(action) in action_values
                )
            except (ValueError, TypeError):
                return False

        if self.steps is not None:
            for s in self.steps:
                if matches(getattr(s, "action_type", None)):
                    return True
                sub = getattr(s, "subflow_graph", None)
                if isinstance(sub, dict) and self._graph_has_action_type(
                    sub, matches, set()
                ):
                    return True
                if any(
                    self._graph_has_action_type(branch, matches, set())
                    for branch in getattr(s, "branches", None) or ()
                ):
                    return True
            return False

        if self.actions is not None:
            return any(matches(action.action) for action in self.actions)

        if self.flow_graph is not None:
            return self._graph_has_action_type(self.flow_graph, matches, set())

        return False

    @classmethod
    def _graph_has_action_type(
        cls, graph_dict: Dict[str, Any], matches, visited: set
    ) -> bool:
        if not isinstance(graph_dict, dict):
            return False
        gid = id(graph_dict)
        if gid in visited:
            return False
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
            act = node.get("action_type") or node.get("action")
            if matches(act):
                return True
            sub = node.get("subflow_graph")
            if isinstance(sub, dict) and cls._graph_has_action_type(
                sub, matches, visited
            ):
                return True
            branches = node.get("branches")
            if isinstance(branches, (list, tuple)) and any(
                cls._graph_has_action_type(branch, matches, visited)
                for branch in branches
            ):
                return True
        return False

    @property
    def requires_updates(self) -> bool:
        response_actions = {
            SupportAction.CLICK_KEYBOARD_BY_TEXT,
            SupportAction.CHOOSE_OPTION_BY_IMAGE,
            SupportAction.REPLY_BY_CALCULATION_PROBLEM,
            SupportAction.REPLY_BY_IMAGE_RECOGNITION,
            SupportAction.CLICK_BUTTON_BY_CALCULATION_PROBLEM,
            SupportAction.REPLY_BY_POETRY,
            SupportAction.KEYWORD_NOTIFY,
        }
        resp_vals = {a.value for a in response_actions}
        resp_names = {a.name for a in response_actions}

        def _is_resp_act(action_val: Any) -> bool:
            if (
                action_val in response_actions
                or action_val in resp_vals
                or action_val in resp_names
            ):
                return True
            try:
                return int(action_val) in resp_vals
            except (ValueError, TypeError):
                return False

        if self.steps is not None:
            for s in self.steps:
                nt = getattr(s, "node_type", None)
                if (
                    nt == FlowNodeType.WAIT_EVENT
                    or str(nt).strip().lower() == "wait_event"
                ):
                    return True
                if _is_resp_act(getattr(s, "action_type", None)):
                    return True
                cfg = getattr(s, "config", None) or {}
                if (
                    getattr(s, "action_type", None) == SupportAction.CUSTOM_PLUGIN
                    and cfg.get("mode", "reactive") == "reactive"
                ):
                    return True
                sub = getattr(s, "subflow_graph", None)
                if isinstance(sub, dict) and self._graph_has_updates(
                    sub, _is_resp_act, set()
                ):
                    return True
            return False

        if self.actions is not None:
            for action in self.actions:
                if _is_resp_act(action.action):
                    return True
                if getattr(action, "wait_for_reply", False):
                    return True
                if (
                    action.action == SupportAction.CUSTOM_PLUGIN
                    and getattr(action, "mode", "reactive") == "reactive"
                ):
                    return True
            return False

        if self.flow_graph is not None:
            return self._graph_has_updates(self.flow_graph, _is_resp_act, set())

        return False

    @classmethod
    def _graph_has_updates(
        cls, graph_dict: Dict[str, Any], is_resp_fn, visited: set
    ) -> bool:
        if not isinstance(graph_dict, dict):
            return False
        gid = id(graph_dict)
        if gid in visited:
            return False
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
            nt = str(node.get("node_type") or node.get("type") or "").strip().lower()
            if nt == "wait_event":
                return True
            act = node.get("action_type") or node.get("action")
            if is_resp_fn(act):
                return True
            params = node.get("params") or {}
            if (
                act in (SupportAction.CUSTOM_PLUGIN, 99, "CUSTOM_PLUGIN")
                and params.get("mode", "reactive") == "reactive"
            ):
                return True
            sub = node.get("subflow_graph")
            if isinstance(sub, dict) and cls._graph_has_updates(
                sub, is_resp_fn, visited
            ):
                return True
        return False


class SignConfigV3(BaseJSONConfig):
    version: ClassVar = 3
    olds: ClassVar = [SignConfigV2]
    is_current: ClassVar = True

    _version: Literal[3] = 3
    chats: List[SignChatV3]
    sign_at: str  # 签到时间，time或crontab表达式
    random_seconds: int = 0
    sign_interval: int = 1  # 连续签到的间隔时间，单位秒
    execution_engine: Optional[str] = None

    @property
    def requires_ai(self) -> bool:
        return any(chat.requires_ai for chat in self.chats)

    @property
    def requires_updates(self) -> bool:
        return any(chat.requires_updates for chat in self.chats)


MatchRuleT: TypeAlias = Literal["exact", "contains", "regex", "all"]


class UDPForward(BaseModel):
    type: Literal["udp"] = "udp"
    host: str
    port: int


class HttpCallback(BaseModel):
    type: Literal["http"] = "http"
    url: AnyHttpUrl
    headers: Optional[Dict[str, str]] = None
    method: Literal["post"] = "post"


class MatchConfig(BaseJSONConfig):
    chat_id: Union[int, str] = None  # 聊天id或username
    rule: MatchRuleT = "exact"  # 匹配规则
    rule_value: Optional[str] = None  # 规则值
    from_user_ids: Optional[List[Union[int, str]]] = (
        None  # 发送者id或username，为空时，匹配所有人
    )
    always_ignore_me: bool = False  # 总是忽略自己发送的消息
    default_send_text: Optional[str] = None  # 默认发送内容
    ai_reply: bool = False  # 是否使用AI回复
    ai_prompt: Optional[str] = None
    send_text_search_regex: Optional[str] = None  # 用正则表达式从消息中提取发送内容
    delete_after: Optional[int] = None
    ignore_case: bool = True  # 忽略大小写
    forward_to_chat_id: Optional[Union[int, str]] = (
        None  # 转发消息到该聊天，默认为消息来源
    )
    external_forwards: Optional[List[Union[UDPForward, HttpCallback]]] = (
        None  # 转发到外部
    )
    push_via_server_chan: bool = False  # 将消息通过server酱推送
    server_chan_send_key: Optional[str] = None  # server酱的sendkey

    def __str__(self):
        return (
            f"{self.__class__.__name__}(chat_id={self.chat_id}, rule={self.rule}, rule_value={self.rule_value}),"
            f" default_send_text={self.default_send_text}, send_text_search_regex={self.send_text_search_regex}"
        )

    @cached_property
    def _compiled_rule_regex(self) -> "re.Pattern":
        """regex 规则的预编译 Pattern：消息热路径免逐条重编译。"""
        flags = re.IGNORECASE if self.ignore_case else 0
        return re.compile(self.rule_value, flags=flags)

    @cached_property
    def _compiled_send_text_regex(self) -> "re.Pattern":
        """send_text_search_regex 的预编译 Pattern，仅在该规则启用时使用。"""
        return re.compile(self.send_text_search_regex)

    @cached_property
    def from_user_set(self):
        return {
            (
                "me"
                if u in ["me", "self"]
                else u.lower().strip("@")
                if isinstance(u, str)
                else u
            )
            for u in self.from_user_ids
        }

    def match_user(self, message: "Message"):
        if not message.from_user:
            return True
        if self.always_ignore_me and message.from_user.is_self:
            return False
        if not self.from_user_ids:
            return True
        return (
            message.from_user.id in self.from_user_set
            or (
                message.from_user.username
                and message.from_user.username.lower() in self.from_user_set
            )
            or ("me" in self.from_user_set and message.from_user.is_self)
        )

    def match_text(self, text: str) -> bool:
        """
        根据`rule`校验`text`是否匹配
        """
        rule_value = self.rule_value
        if self.rule == "all":
            return True
        if self.rule == "exact":
            if self.ignore_case:
                return rule_value.lower() == text.lower()
            return rule_value == text
        elif self.rule == "contains":
            if self.ignore_case:
                return rule_value.lower() in text.lower()
            return rule_value in text
        elif self.rule == "regex":
            return bool(self._compiled_rule_regex.search(text))
        return False

    def match_chat(self, chat: "Chat"):
        if isinstance(self.chat_id, int):
            return self.chat_id == chat.id
        return self.chat_id == chat.username

    def match(self, message: "Message"):
        return self.match_chat(message.chat) and bool(
            self.match_user(message) and self.match_text(message.text)
        )

    def get_send_text(self, text: str) -> str:
        send_text = self.default_send_text
        if self.send_text_search_regex:
            m = self._compiled_send_text_regex.search(text)
            if not m:
                return send_text
            try:
                send_text = m.group(1)
            except IndexError as e:
                raise ValueError(
                    f"{self}: 消息文本: 「{text}」匹配成功但未能捕获关键词, 请检查正则表达式"
                ) from e
        return send_text

    @property
    def requires_ai(self) -> bool:
        return bool(self.ai_reply and self.ai_prompt)


class MonitorConfig(BaseJSONConfig):
    """监控配置"""

    version: ClassVar = 1
    is_current: ClassVar = True
    match_cfgs: List[MatchConfig]

    @property
    def chat_ids(self):
        return [cfg.chat_id for cfg in self.match_cfgs]

    @property
    def requires_ai(self) -> bool:
        return any(cfg.requires_ai for cfg in self.match_cfgs)
