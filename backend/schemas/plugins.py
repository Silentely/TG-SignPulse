"""Plugin management Pydantic request and response schemas."""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional, Union

from pydantic import BaseModel, Field


class PluginMetricsModel(BaseModel):
    run_count: int = 0
    success_count: int = 0
    failure_count: int = 0
    last_run_at: Optional[str] = None
    last_duration_ms: float = 0.0
    avg_duration_ms: float = 0.0
    success_rate: float = 0.0
    last_error: Optional[str] = None


class PluginInfo(BaseModel):
    context_version: int = 1
    plugin_api: Optional[str] = None
    min_app_version: Optional[str] = None
    name: str
    mode: str
    description: str = ""
    version: str = "1.0.0"
    updated_at: str = ""
    author: str = ""
    source_path: Optional[str] = None
    params_schema: List[Dict[str, Any]] = Field(default_factory=list)
    enabled: bool = True
    builtin: bool = False
    # 运行时从仓库社区目录加载（未复制到本地安装目录）
    community: bool = False
    permissions: List[str] = Field(default_factory=list)
    doc: Optional[str] = None
    category: Optional[str] = None
    tags: List[str] = Field(default_factory=list)
    icon: Optional[str] = None
    homepage: Optional[str] = None
    isolation_mode: str = "subprocess"
    recent_results: List[bool] = Field(default_factory=list)
    metrics: Optional[PluginMetricsModel] = None


class PluginStorageRecord(BaseModel):
    key: str
    value: Any
    expires_at: Optional[float] = None
    ttl_remaining: Optional[float] = None


class PluginStorageNamespaceData(BaseModel):
    namespace: str
    is_test: bool = False
    chat_id: Optional[str] = None
    records: List[PluginStorageRecord] = Field(default_factory=list)


class PluginStorageResponse(BaseModel):
    plugin_name: str
    total_records: int
    namespaces: List[PluginStorageNamespaceData] = Field(default_factory=list)


class ClearPluginStorageResponse(BaseModel):
    success: bool
    plugin_name: str
    deleted_count: int
    message: str


class PluginSourceResponse(BaseModel):
    name: str
    version: str = "1.0.0"
    updated_at: str = ""
    author: str = ""
    builtin: bool = False
    source_path: Optional[str] = None
    source: str


class UpdatePluginSourceRequest(BaseModel):
    source: str = Field(..., description="更新后的 Python 插件源码")
    force: bool = Field(default=False, description="是否强制保存存在高危审计警告的源码")


class CreatePluginRequest(BaseModel):
    name: str = Field(
        ...,
        pattern=r"^[a-zA-Z0-9_]{3,32}$",
        description="插件英文标识（3-32位字母数字下划线）",
    )
    mode: Literal["reactive", "active"] = "reactive"
    template: Literal[
        "basic_reactive",
        "basic_active",
        "storage_counter",
        "regex_extractor",
        "webhook_alert",
        "http_api_fetcher",
        "command_router",
        "keyword_reply",
    ] = "basic_reactive"
    description: str = Field(default="", max_length=200)
    author: str = Field(default="", max_length=50)
    version: str = Field(default="1.0.0", pattern=r"^\d+\.\d+\.\d+$")


class PluginConfigResponse(BaseModel):
    name: str
    params: Dict[str, Any] = Field(default_factory=dict)
    is_customized: bool = False


class UpdatePluginConfigRequest(BaseModel):
    params: Dict[str, Any] = Field(default_factory=dict)


class CheckSyntaxRequest(BaseModel):
    source: str


class CheckSyntaxResponse(BaseModel):
    valid: bool
    line: Optional[int] = None
    column: Optional[int] = None
    error: Optional[str] = None


class AuditPluginRequest(BaseModel):
    source: str


class AuditPluginWarning(BaseModel):
    line: int
    column: int
    severity: str
    rule: str
    message: str


class AuditPluginResponse(BaseModel):
    passed: bool
    score: int = 100
    risk_level: str = "safe"
    warnings: List[AuditPluginWarning] = Field(default_factory=list)
    detected_capabilities: List[str] = Field(default_factory=list)
    declared_permissions: List[str] = Field(default_factory=list)
    undeclared_capabilities: List[str] = Field(default_factory=list)
    can_save_safely: bool = True


class FormatPluginSourceRequest(BaseModel):
    source: str


class FormatPluginSourceResponse(BaseModel):
    formatted: str
    changed: bool
    formatter: str = "black"
    lossy: bool = False


class ImportBundleResponse(BaseModel):
    imported_count: int = 0
    files: List[str] = Field(default_factory=list)
    errors: List[str] = Field(default_factory=list)


class ClonePluginRequest(BaseModel):
    new_name: str = Field(
        ..., pattern=r"^[a-zA-Z0-9_]{3,32}$", description="新插件标识"
    )
    description: Optional[str] = Field(default=None, max_length=200)


class BatchTogglePluginsRequest(BaseModel):
    enabled: bool = Field(..., description="是否批量启用自定义插件")


class PluginLoadErrorItem(BaseModel):
    file_path: str
    plugin_name: str
    error_type: str
    error_message: str
    missing_module: Optional[str] = None
    suggested_command: Optional[str] = None
    timestamp: str = ""


class PluginDiagnosticsResponse(BaseModel):
    total_loaded: int
    total_errors: int
    load_errors: List[PluginLoadErrorItem]


class ReloadPluginsResponse(BaseModel):
    count: int
    plugins: List[PluginInfo]


class PluginTestRequest(BaseModel):
    text: str = Field(default="", description="模拟接收到的 Telegram 消息文本")
    params: Dict[str, Any] = Field(default_factory=dict, description="插件自定义参数")
    reset_storage: bool = Field(
        default=False, description="测试前是否重置测试命名空间内的持久化存储"
    )
    chat_id: Optional[Union[int, str]] = Field(default=None, description="模拟会话 ID")
    sender_name: Optional[str] = Field(default=None, description="模拟发送者名称")
    timeout: Optional[float] = Field(
        default=None,
        gt=0,
        le=300,
        description="单次测试最大超时时间(秒)，范围 (0, 300]",
    )


PluginInfo.update_forward_refs()


PluginTestRequest.update_forward_refs()


class PluginTestResponse(BaseModel):
    outcome: str = "unknown"
    outputs: Dict[str, Any] = Field(default_factory=dict)
    evidence: List[Dict[str, Any]] = Field(default_factory=list)
    name: str
    mode: str = "reactive"
    success: bool
    handled: bool
    isolation: str = "in_process"
    killed: bool = False
    reply_text: Optional[str] = None
    sent_messages: List[str] = Field(default_factory=list)
    reacted_emojis: List[str] = Field(default_factory=list)
    logs: List[str] = Field(default_factory=list)
    duration_ms: float = 0.0
    error: Optional[str] = None
    traceback: Optional[str] = None
    error_line: Optional[int] = None
    param_warnings: List[str] = Field(default_factory=list)


class MarketPluginItem(BaseModel):
    plugin_api: Optional[str] = None
    id: str
    name: str
    version: str
    mode: str = "reactive"
    category: str = "utility"
    description: str = ""
    author: str = ""
    homepage: Optional[str] = None
    icon: Optional[str] = "puzzle"
    tags: List[str] = Field(default_factory=list)
    min_app_version: Optional[str] = "1.8.0"
    permissions: List[str] = Field(default_factory=list)
    params_schema: List[Dict[str, Any]] = Field(default_factory=list)
    download_url: str
    sha256: Optional[str] = None
    size: int = 0
    readme: Optional[str] = None
    updated_at: Optional[str] = None
    installed: bool = False
    installed_version: Optional[str] = None
    installed_is_builtin: bool = False
    # 插件当前是否已从仓库社区目录加载（未复制到本地安装目录）
    loaded: bool = False
    # 插件当前是否已在运行时注册表中（区分「已安装但未加载」与仓库目录加载）
    runtime_loaded: bool = False
    # 插件当前是否处于启用状态（社区开关关闭时会为 False）
    runtime_enabled: bool = False
    status: Literal["not_installed", "loaded", "installed", "upgradable"] = (
        "not_installed"
    )


class MarketSourceConfig(BaseModel):
    source_type: Literal["github", "jsdelivr", "ghproxy", "local", "custom"]
    custom_url: Optional[str] = None
    active_url: str


class UpdateMarketSourceRequest(BaseModel):
    source_type: Literal["github", "jsdelivr", "ghproxy", "local", "custom"]
    custom_url: Optional[str] = None


class MarketCatalogResponse(BaseModel):
    total: int
    source_type: str
    source_url: str
    plugins: List[MarketPluginItem]
    cached: bool = False


class InstallRemotePluginRequest(BaseModel):
    url: str = Field(description="远程插件文件 URL (.py 或 raw gist/github)")
    filename: Optional[str] = Field(
        default=None, description="指定保存的文件名，如 custom_sign.py"
    )


class PluginManifestItem(BaseModel):
    name: str
    mode: str
    description: str
    version: str = "1.0.0"
    updated_at: str = ""
    author: str = ""
    enabled: bool = True
    builtin: bool = False
    permissions: List[str] = Field(default_factory=list)
    params_schema: List[Dict[str, Any]] = Field(default_factory=list)
    doc: Optional[str] = None


__all__ = [
    "AuditPluginRequest",
    "AuditPluginResponse",
    "AuditPluginWarning",
    "BatchTogglePluginsRequest",
    "CheckSyntaxRequest",
    "CheckSyntaxResponse",
    "ClearPluginStorageResponse",
    "ClonePluginRequest",
    "CreatePluginRequest",
    "FormatPluginSourceRequest",
    "FormatPluginSourceResponse",
    "ImportBundleResponse",
    "InstallRemotePluginRequest",
    "MarketCatalogResponse",
    "MarketPluginItem",
    "MarketSourceConfig",
    "PluginConfigResponse",
    "PluginDiagnosticsResponse",
    "PluginInfo",
    "PluginLoadErrorItem",
    "PluginManifestItem",
    "PluginMetricsModel",
    "PluginSourceResponse",
    "PluginStorageNamespaceData",
    "PluginStorageRecord",
    "PluginStorageResponse",
    "PluginTestRequest",
    "PluginTestResponse",
    "ReloadPluginsResponse",
    "UpdateMarketSourceRequest",
    "UpdatePluginConfigRequest",
    "UpdatePluginSourceRequest",
]
