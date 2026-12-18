"""单账号、单会话的 PulseFlow 调试 API 契约。"""

from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, StrictBool, conint, root_validator, validator

from backend.utils.names import validate_storage_name
from tg_signer.config import ResolvedTaskTarget

MAX_DEBUG_ACTIONS = 100
DebugActions = list[dict[str, Any]]
DebugStatus = Literal[
    "paused", "running", "cancelling", "unknown", "cancelled", "expired"
]
StepStatus = Literal["success", "failed", "skipped", "unknown"]


class DebugCreate(BaseModel):
    account_name: str
    chat_id: conint(strict=True, ge=-(2**53 - 1), le=2**53 - 1)
    resolved_target: Optional[ResolvedTaskTarget] = None
    actions: Optional[DebugActions] = Field(None, max_items=MAX_DEBUG_ACTIONS)
    task_name: Optional[str] = Field(None, max_length=128)
    template_id: Optional[str] = Field(None, min_length=1, max_length=128)

    @validator("account_name", "task_name")
    def valid_name(cls, value, field):
        return (
            validate_storage_name(value, field_name=field.name)
            if value is not None
            else value
        )

    @validator("chat_id")
    def nonzero_chat_id(cls, value):
        if not value:
            raise ValueError("chat_id 不能为 0")
        return value

    @root_validator(skip_on_failure=True)
    def single_source(cls, values):
        if (
            sum(
                values.get(key) is not None
                for key in ("actions", "task_name", "template_id")
            )
            > 1
        ):
            raise ValueError("actions、task_name 和 template_id 只能指定其中一项")
        return values


class DebugVersion(BaseModel):
    version: conint(strict=True, ge=1)


class DebugExecute(DebugVersion):
    confirm_side_effects: StrictBool = False


class DebugEdit(DebugVersion):
    actions: DebugActions = Field(..., max_items=MAX_DEBUG_ACTIONS)


class DebugResolve(DebugVersion):
    disposition: Literal["applied", "not_applied"]


class DebugButton(BaseModel):
    text: str
    url: Optional[str] = None
    index: Optional[int] = Field(
        None, description="可执行按钮在消息按钮数组中的位置，从 0 开始"
    )


class DebugMessage(BaseModel):
    message_id: int
    text: str
    revision: Optional[str] = Field(None, description="收到该消息时观察到的版本")
    buttons: list[DebugButton] = Field(default_factory=list)
    links: list[str] = Field(default_factory=list)


class DebugStepResult(BaseModel):
    index: int
    status: StepStatus
    message: str = ""
    error_code: Optional[Literal["DEBUG_BUTTON_RESELECT_REQUIRED"]] = None
    replies: list[DebugMessage] = Field(default_factory=list)
    callback_text: Optional[str] = None
    callback_url: Optional[str] = None
    join_status: Optional[str] = None
    retry_after_seconds: Optional[int] = None
    operation_ids: list[str] = Field(default_factory=list)
    manual_disposition: Optional[Literal["applied", "not_applied"]] = None


class DebugNextStep(BaseModel):
    index: int
    action: dict[str, Any]
    side_effects: list[Literal["send_message", "click_button", "join_chat", "call_ai"]]
    requires_confirmation: bool
    retry_observation_only: bool = False


class DebugSessionOut(BaseModel):
    id: str
    account_name: str
    chat_id: int
    resolved_target: Optional[ResolvedTaskTarget] = None
    status: DebugStatus
    version: int
    expires_at: float
    next_index: int
    actions: DebugActions
    next_step: Optional[DebugNextStep]
    last_result: Optional[DebugStepResult]


class DebugExport(BaseModel):
    chat_id: int
    resolved_target: Optional[ResolvedTaskTarget] = None
    actions: Optional[DebugActions] = None
    steps: Optional[list[dict[str, Any]]] = None
