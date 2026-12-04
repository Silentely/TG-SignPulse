"""Shared sign-task read models."""

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


class LastRunInfo(BaseModel):
    time: str
    success: bool
    message: str = ""


class ActiveRunSummary(BaseModel):
    """任务列表 / 活跃运行轻量摘要。"""

    run_id: str = ""
    state: str = "running"
    phase: Optional[str] = None
    phase_detail: str = ""
    account_name: str = ""
    task_name: str = ""
    started_at: Optional[str] = None
    wait_seconds: Optional[float] = None


class SignTaskOut(BaseModel):
    revision: Optional[str] = None
    name: str
    account_name: str = ""
    account_names: List[str] = Field(default_factory=list)
    sign_at: str
    chats: List[Dict[str, Any]]
    random_seconds: int
    jitter_seconds: int = 0
    sign_interval: int
    enabled: bool
    last_run: Optional[LastRunInfo] = None
    execution_mode: Optional[str] = "fixed"
    range_start: Optional[str] = None
    range_end: Optional[str] = None
    notify_on_failure: bool = True
    notify_on_success: bool = True
    notify_channel_ids: List[str] = Field(default_factory=list)
    task_group_id: str = ""
    last_run_account_name: str = ""
    retry_count: int = 3
    tags: List[str] = Field(default_factory=list)
    adaptive_schedule_enabled: bool = False
    adaptive_schedule_patterns: List[str] = Field(default_factory=list)
    adaptive_schedule_padding_seconds: int = 30
    next_task_on_success: Optional[str] = ""
    next_task_delay_seconds: Optional[float] = 2.0
    active_run: Optional[ActiveRunSummary] = None
    execution_engine: Optional[str] = None
    template_id: str = ""
    metric_rules: List[Dict[str, Any]] = Field(default_factory=list)
