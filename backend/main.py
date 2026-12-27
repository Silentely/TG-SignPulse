from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from fastapi import FastAPI, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from sqlalchemy.exc import SQLAlchemyError

from backend.api import router as api_router  # noqa: E402
from backend.core.body_limit import RequestBodyLimitMiddleware  # noqa: E402
from backend.core.config import get_settings  # noqa: E402
from backend.core.database import (  # noqa: E402
    Base,
    dispose_database_connections,
    get_engine,
    get_session_local,
    init_engine,
    run_migrations,
)
from backend.core.rate_limit_middleware import RateLimitMiddleware  # noqa: E402
from backend.core.security_headers import SecurityHeadersMiddleware  # noqa: E402
from backend.core.static_cache import (  # noqa: E402
    ImmutableStaticFiles,
    apply_static_cache_headers,
    should_skip_spa_fallback,
)
from backend.scheduler import (  # noqa: E402
    init_scheduler,
    run_startup_catch_up,
    shutdown_scheduler,
    sync_jobs,
)
from backend.services.users import ensure_admin  # noqa: E402
from backend.utils.paths import ensure_data_dirs  # noqa: E402
from tg_signer.async_utils import create_logged_task  # noqa: E402


# Silence /health check logs
class HealthCheckFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        return "/health" not in msg and "/healthz" not in msg and "/readyz" not in msg


# 配置后端日志等级，支持 LOG_LEVEL 环境变量
def _configure_backend_logging():
    """配置后端日志等级，从环境变量 LOG_LEVEL 读取，默认为 INFO

    日志等级说明：
    - DEBUG: 详细的调试信息，包括 uvicorn 访问日志（过滤健康检查端点）
    - INFO: 应用常规运行信息（默认）
    - WARNING: 警告信息
    - ERROR: 错误信息
    - CRITICAL: 严重错误

    访问日志处理：
    直接删除 uvicorn.access 的所有 handler，从根源禁用访问日志输出。
    DEBUG 模式下重新启用，但过滤健康检查端点以减少噪音。
    """
    log_level = os.environ.get("LOG_LEVEL", "INFO").upper()
    level_no = logging.getLevelName(log_level)

    # 验证日志等级有效性
    if not isinstance(level_no, int):
        logging.warning("Invalid LOG_LEVEL '%s', falling back to INFO", log_level)
        level_no = logging.INFO

    # 配置根日志器和主要模块日志器
    root = logging.getLogger()
    root.setLevel(level_no)
    # 确保 root logger 有 handler，否则 INFO 级别消息会被 lastResort 静默丢弃
    if not root.handlers:
        _handler = logging.StreamHandler()
        _handler.setLevel(level_no)
        _handler.setFormatter(
            logging.Formatter(
                "[%(levelname)s] [%(name)s] %(asctime)s %(filename)s %(lineno)s %(message)s"
            )
        )
        root.addHandler(_handler)
    logging.getLogger("backend").setLevel(level_no)
    logging.getLogger("uvicorn").setLevel(level_no)
    # 无论 LOG_LEVEL 为何，限制 httpx / httpcore 产生海量 Telegram 长轮询 trace 日志
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    # 默认启用 uvicorn.access 访问日志（保留生产审计轨迹），同时过滤健康检查端点噪音
    access_logger = logging.getLogger("uvicorn.access")
    access_logger.handlers.clear()
    access_logger.propagate = False

    disable_access_log = os.getenv("DISABLE_ACCESS_LOG", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    if not disable_access_log:
        access_logger.disabled = False
        access_logger.setLevel(
            logging.INFO if level_no > logging.DEBUG else logging.DEBUG
        )
        access_logger.addFilter(HealthCheckFilter())
        handler = logging.StreamHandler()
        handler.setLevel(access_logger.level)
        handler.setFormatter(
            logging.Formatter(
                "[%(levelname)s] [%(name)s] %(asctime)s %(filename)s %(lineno)s %(message)s"
            )
        )
        access_logger.addHandler(handler)
    else:
        access_logger.disabled = True


# 注意：不在此处调用 _configure_backend_logging()
# 因为 uvicorn 启动后会重置 logging 配置，需要在 on_startup 事件中重新配置

settings = get_settings()


@asynccontextmanager
async def lifespan(fastapi_app: FastAPI):
    await on_startup()
    try:
        yield
    finally:
        await on_shutdown()


def _app_version() -> str:
    """解析应用版本：优先 version_info，失败回退到包版本，最终回退占位符。

    仅捕获导入与属性访问相关的具体异常，避免吞掉编程错误；
    降级时记录 warning 日志便于排障。
    """
    try:
        from backend.utils.version_info import get_local_version_info

        return str(get_local_version_info().get("version") or "0.0.0")
    except (ImportError, AttributeError, ValueError, TypeError):
        logging.getLogger("backend.startup").debug(
            "version_info 解析失败，回退到 tg_signer.__version__",
            exc_info=True,
        )
        try:
            from tg_signer import __version__

            return str(__version__)
        except (ImportError, AttributeError):
            logging.getLogger("backend.startup").warning(
                "tg_signer.__version__ 也不可用，版本回退到 0.0.0",
                exc_info=True,
            )
            return "0.0.0"


def _docs_urls() -> tuple[str | None, str | None, str | None]:
    """返回 (docs_url, redoc_url, openapi_url)。

    安全加固：生产环境默认禁用 Swagger UI、ReDoc 与 OpenAPI 规范端点，
    防止公网部署时接口结构与参数模型被探测泄露；仅当显式设置环境变量
    ENABLE_API_DOCS=true/1 时启用。
    """
    flag = os.environ.get("ENABLE_API_DOCS", "").strip().lower()
    enabled = flag in ("1", "true", "yes", "on") or getattr(
        settings, "enable_api_docs", False
    )
    if enabled:
        return ("/docs", "/redoc", "/openapi.json")
    return (None, None, None)


_docs_url, _redoc_url, _openapi_url = _docs_urls()

app = FastAPI(
    title=settings.app_name,
    version=_app_version(),
    lifespan=lifespan,
    docs_url=_docs_url,
    redoc_url=_redoc_url,
    openapi_url=_openapi_url,
)
app.state.ready = False
app.state.startup_completed = False
app.state.automation_status = "starting"
app.state.startup_components = {}
app.state.startup_errors = {}
app.state.start_time = time.time()


@app.exception_handler(SQLAlchemyError)
async def database_exception_handler(request: Request, exc: SQLAlchemyError):
    # 在 ExceptionMiddleware 内处理，避免把含 SQL 参数的异常交给 ASGI 服务器。
    logging.getLogger("backend.exception").error(
        "Unhandled database exception: %s", type(exc).__name__
    )
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"detail": "Internal Server Error"},
    )


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    """全局异常处理器：仅捕获未处理的异常，不拦截 HTTPException"""
    # FastAPI 的 HTTPException（401/403/404 等）应由框架正常处理
    from fastapi.exceptions import HTTPException as FastAPIHTTPException

    if isinstance(exc, FastAPIHTTPException):
        raise exc
    if isinstance(exc, SQLAlchemyError):
        return await database_exception_handler(request, exc)

    # 记录请求上下文便于复现：方法/路径/客户端 IP/脱敏 query；
    # 异常文本与 traceback 均走中心脱敏，避免凭据/URL userinfo 入日志
    import traceback as _traceback

    from tg_signer.semantic.security import redact_sensitive_text

    context = _safe_request_context(request)
    safe_exc = redact_sensitive_text(str(exc))
    raw_tb = _traceback.format_exc()
    safe_tb = (
        redact_sensitive_text(raw_tb) if raw_tb and raw_tb != "NoneType: None\n" else ""
    )
    try:
        sanitized_exc_obj: BaseException = type(exc)(safe_exc)
    except Exception:
        sanitized_exc_obj = RuntimeError(safe_exc)
    safe_exc_info = (type(sanitized_exc_obj), sanitized_exc_obj, None)
    if safe_tb:
        logging.getLogger("backend.exception").error(
            "Unhandled exception on %s %s (client=%s): %s%s\n%s",
            request.method,
            request.url.path,
            context["client"],
            safe_exc,
            context["query"],
            safe_tb,
            exc_info=safe_exc_info,
        )
    else:
        logging.getLogger("backend.exception").error(
            "Unhandled exception on %s %s (client=%s): %s%s",
            request.method,
            request.url.path,
            context["client"],
            safe_exc,
            context["query"],
            exc_info=safe_exc_info,
        )
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"detail": "Internal Server Error"},
    )


_SENSITIVE_QUERY_KEYS = {"token", "password", "secret", "key", "code", "auth"}


def _safe_request_context(request: Request) -> dict[str, str]:
    """提取异常日志用的请求上下文；敏感查询参数脱敏，不读取请求体。"""
    client = request.client.host if request.client else "-"
    raw_query = request.url.query
    if not raw_query:
        return {"client": client, "query": ""}
    parts = []
    for pair in raw_query.split("&"):
        if "=" not in pair:
            parts.append(pair)
            continue
        k, v = pair.split("=", 1)
        # 精确命中敏感键，或带 token/password/secret 前缀的变体（如 x_token、api_secret）
        # 打码；不按 "key" 子串匹配，避免误伤 keyword 等业务参数
        k_lower = k.lower()
        if k_lower in _SENSITIVE_QUERY_KEYS or any(
            k_lower.endswith(s) for s in ("token", "password", "secret")
        ):
            parts.append(f"{k}=***")
        else:
            parts.append(pair)
    return {"client": client, "query": f" ?{'&'.join(parts)}"}


@app.middleware("http")
async def restore_maintenance_gate(request: Request, call_next):
    from backend.services.backup_restore import (
        restore_in_progress,
        track_restore_request,
    )

    if request.url.path in ("/health", "/healthz", "/readyz"):
        return await call_next(request)

    if restore_in_progress():
        return JSONResponse(
            status_code=503,
            content={"detail": "Backup restore maintenance in progress"},
            headers={"Retry-After": "5"},
        )
    track_restore_request(1)
    try:
        return await call_next(request)
    finally:
        track_restore_request(-1)


app.add_middleware(GZipMiddleware, minimum_size=1000)

app.add_middleware(RateLimitMiddleware)

app.add_middleware(RequestBodyLimitMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_allow_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept"],
)

# 最外层：为所有响应（含 CORS/限流/请求体/维护闸门）补齐安全头、请求 ID 与 HSTS
app.add_middleware(SecurityHeadersMiddleware, docs_enabled=_docs_url is not None)

# API 路由必须在静态文件挂载之前注册，并使用 /api 前缀
app.include_router(api_router, prefix="/api")


@app.get("/health")
def health_check() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/healthz")
def health_checkz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/readyz")
def ready_check(response: Response) -> dict:
    """就绪探针：启动中或主节点核心自动化失败时 503；降级或就绪时附带角色与子系统状态。"""
    startup_completed = getattr(app.state, "startup_completed", False)
    is_ready = getattr(app.state, "ready", False)
    automation_status = getattr(app.state, "automation_status", None)
    startup_components = dict(getattr(app.state, "startup_components", {}) or {})
    startup_errors = dict(getattr(app.state, "startup_errors", {}) or {})

    if not is_ready and not startup_completed:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {"status": "starting"}

    sync_failures_count = 0
    try:
        from backend.services.sign_tasks import get_sign_task_service

        sync_failures_count = len(get_sign_task_service().get_sync_failures())
    except Exception as exc:
        logging.getLogger("backend.readyz").debug("读取 sync_failures 失败: %s", exc)

    payload: dict = {}
    if not is_ready:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        payload["status"] = "not_ready"
    elif automation_status == "degraded" or sync_failures_count > 0:
        payload["status"] = "degraded"
    else:
        payload["status"] = "ready"
    payload["sync_failures"] = sync_failures_count

    try:
        from backend.scheduler.instance_lock import has_scheduler_lock

        lock_held = has_scheduler_lock()
        payload["scheduler_lock_held"] = lock_held
        # 旧 /api/tasks 已移除，写能力恒为 false
        payload["legacy_tasks_writable"] = False
        payload["legacy_tasks_removed"] = True
        # 副本进程（未持锁）时显式提示：业务 cron 不在本实例执行
        payload["scheduler_role"] = "primary" if lock_held else "replica"
        if automation_status is None:
            automation_status = "ok" if lock_held else "standby"
    except (ImportError, AttributeError) as exc:
        logging.getLogger("backend.readyz").debug("ready 附加信息失败: %s", exc)

    if automation_status is not None:
        payload["automation_status"] = automation_status
    payload["startup_components"] = startup_components
    payload["startup_errors"] = startup_errors
    return payload


# 静态前端托管（单容器生产环境，FastAPI 提供前端 SPA 静态文件）
# 挂载 Vite 构建产物静态资源
web_dir = Path("/web")
assets_dir = web_dir / "assets"
frontend_dev_url = os.getenv("FRONTEND_DEV_SERVER_URL", "http://127.0.0.1:3000")

if assets_dir.exists():
    app.mount(
        "/assets",
        ImmutableStaticFiles(directory=str(assets_dir)),
        name="spa_assets",
    )


def _resolve_web_file(full_path: str) -> Path | None:
    """安全解析文件路径，防止路径遍历攻击"""
    web_root = web_dir.resolve()
    candidate = (web_root / full_path).resolve()
    try:
        candidate.relative_to(web_root)
    except ValueError:
        return None
    if candidate.exists() and candidate.is_file():
        return candidate
    return None


# 若未启用 API 文档，对 /openapi.json 直接返回标准 404 JSON，避免探测脚本或 API 客户端获得 SPA HTML 页面
if _openapi_url is None:

    @app.get("/openapi.json", include_in_schema=False)
    async def _openapi_disabled():
        return JSONResponse(status_code=404, content={"detail": "Not Found"})


# Catch-all 路由：处理所有前端路由，返回 index.html
# 注意：若启用了 API 文档，FastAPI 的 /docs、/redoc 在此路由之前已自动注册；
# 默认未启用时，这些前端路径由 SPA 兜底并交由前端 404 页面友好展示。


@app.get("/{full_path:path}")
async def serve_spa(full_path: str):
    """
    SPA fallback: 对于所有非 API 路由，返回 index.html
    这样刷新页面时不会 404
    """
    # 未匹配到任何 API 路由时返回标准 404，避免被 SPA 入口掩盖
    if full_path == "api" or full_path.startswith("api/"):
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"detail": "Not Found"},
        )

    web_root = web_dir.resolve()
    # 检查是否是静态文件请求（带路径遍历防护）
    file_path = _resolve_web_file(full_path)
    if file_path is not None:
        response = FileResponse(file_path)
        apply_static_cache_headers(response, file_path.relative_to(web_root))
        return response

    # 尝试添加 .html 后缀
    html_path = _resolve_web_file(f"{full_path}.html")
    if html_path is not None:
        response = FileResponse(html_path)
        apply_static_cache_headers(response, html_path.relative_to(web_root))
        return response

    # 缺失的 PWA/静态资源必须返回 404，不能被 SPA fallback 包装成 index.html
    if should_skip_spa_fallback(full_path):
        return Response(content="Not Found", status_code=status.HTTP_404_NOT_FOUND)

    # 否则返回 index.html（SPA 路由）
    index_path = _resolve_web_file("index.html")
    if index_path is not None:
        response = FileResponse(index_path)
        apply_static_cache_headers(response, index_path.relative_to(web_root))
        return response

    # 如果 index.html 也不存在，开发模式下重定向到前端开发服务器，生产环境返回 404
    if os.getenv("FRONTEND_DEV_SERVER_URL"):
        normalized_path = full_path if full_path.startswith("/") else f"/{full_path}"
        if not normalized_path:
            normalized_path = "/"

        parsed_frontend = urlsplit(frontend_dev_url)
        redirect_target = urlunsplit(
            (
                parsed_frontend.scheme,
                parsed_frontend.netloc,
                normalized_path,
                "",
                "",
            )
        )
        return RedirectResponse(
            url=redirect_target, status_code=status.HTTP_307_TEMPORARY_REDIRECT
        )

    return Response(content="Not Found", status_code=status.HTTP_404_NOT_FOUND)


def _migrate_telegram_secrets() -> None:
    from backend.services.config import get_config_service
    from backend.utils.tg_session import (
        count_plaintext_account_secrets,
        migrate_account_secret_fields,
    )

    logger = logging.getLogger("backend.startup")
    for field, migrate, count in (
        (
            "Telegram api_hash",
            lambda: get_config_service().migrate_telegram_config_secret(),
            lambda: get_config_service().count_plaintext_telegram_config_secrets(),
        ),
        (
            "账号 api_hash / proxy",
            migrate_account_secret_fields,
            count_plaintext_account_secrets,
        ),
    ):
        try:
            migrate()
        except Exception as exc:
            logger.warning(
                "%s 加密迁移失败，下次启动将重试: %s", field, type(exc).__name__
            )
        try:
            remaining = count()
        except Exception as exc:
            logger.warning("%s 明文凭据审计失败: %s", field, type(exc).__name__)
        else:
            log = logger.warning if remaining else logger.info
            log("%s 迁移后剩余明文凭据数=%d", field, remaining)


async def on_startup() -> None:
    # 重新应用日志配置（uvicorn 启动后会重新配置 logging，覆盖之前的设置）
    _configure_backend_logging()

    from backend.services.task_config_io import verify_single_writer_environment

    verify_single_writer_environment()

    # 版本标记
    _git_branch = os.getenv("GIT_BRANCH", "dev")
    _git_sha = os.getenv("GIT_SHA", "dev")[:7]
    logging.getLogger("backend.startup").info(
        "TG-SignPulse version=%s-%s", _git_branch, _git_sha
    )

    ensure_data_dirs(settings)
    try:
        from backend.utils.paths import tighten_data_permissions

        tightened = tighten_data_permissions(settings)
        if tightened:
            logging.getLogger("backend.startup").info(
                "已收敛 %d 个数据目录/敏感文件权限为仅属主访问", tightened
            )
    except Exception as exc:
        logging.getLogger("backend.startup").warning(
            "收敛数据目录权限异常（可忽略）: %s", exc
        )
    await asyncio.to_thread(_migrate_telegram_secrets)
    try:
        from backend.services.config import get_config_service
        from backend.services.config_mixins import apply_global_settings_to_env

        apply_global_settings_to_env(get_config_service().get_global_settings())
    except Exception:
        logging.getLogger("backend.startup").debug(
            "全局设置回灌环境变量失败（可忽略）", exc_info=True
        )
    try:
        # Gateway 开关解析器：面板/环境变量统一下发到 tg_signer 默认执行路径。
        from backend.services.runtime_settings import get_gateway_enabled
        from tg_signer.core.gateway.runtime import set_gateway_policy_resolver

        set_gateway_policy_resolver(get_gateway_enabled)
    except Exception:
        logging.getLogger("backend.startup").debug(
            "Telegram Gateway 开关注册失败（可忽略）", exc_info=True
        )
    try:
        from backend.services.plugins import initialize_plugins_registry

        # 按面板设置加载插件，刷新导入阶段按旧环境变量加载的注册表。
        count, disabled_count = initialize_plugins_registry()
        logging.getLogger("backend.startup").info(
            "已扫描加载 %d 个自定义扩展插件 (已持久化禁用 %d 个)",
            count,
            disabled_count,
        )
    except Exception as exc:
        logging.getLogger("backend.startup").warning("扫描插件目录异常: %s", exc)

    # 清理过期头像缓存（7 天 TTL），避免长期运行累积陈旧文件
    try:
        from backend.services import avatar_cache

        avatar_root = settings.resolve_workdir() / "avatars"
        for sub_dir in (avatar_root, avatar_root / "chats"):
            avatar_cache.cleanup_avatar_cache(sub_dir)
    except Exception:
        logging.getLogger("backend.startup").debug(
            "清理过期头像缓存失败（可忽略）", exc_info=True
        )
    init_engine()
    Base.metadata.create_all(bind=get_engine())
    run_migrations(get_engine())
    with get_session_local()() as db:
        ensure_admin(db)
    try:
        from backend.services.data_dict import get_data_dict_service

        get_data_dict_service()
    except Exception as exc:
        logging.getLogger("backend.startup").warning(
            "初始化素材数据字典服务异常: %s", exc
        )
    sched = await init_scheduler(sync_on_startup=False)

    # Pre-export session strings from .session files to avoid SQLite locks during task execution
    # sqlite 打开/锁等待是同步阻塞调用，挪到线程池执行：
    # 账号多或锁竞争时不阻塞事件循环，避免 /healthz、/readyz 探针被拖垮
    await asyncio.to_thread(_pre_export_session_strings)

    # 初始化统一运行时上下文并重置监督器状态（兼容单进程多次 lifespan 启停）
    from tg_signer.runtime import get_runtime_context

    runtime_ctx = get_runtime_context()
    runtime_ctx.supervisor.reset()
    runtime_ctx.lifecycle.mark_starting()
    app.state.runtime = runtime_ctx
    if sched is not None:
        from apscheduler.events import EVENT_JOB_SUBMITTED

        from backend.services.ops_diagnostics import record_scheduler_delay

        sched.remove_listener(record_scheduler_delay)
        sched.add_listener(record_scheduler_delay, EVENT_JOB_SUBMITTED)
    runtime_ctx.supervisor.spawn(
        runtime_ctx.telemetry.sample_loop_lag(),
        name="backend-event-loop-lag",
        group="core",
    )

    from backend.services.debug_sessions import cleanup_debug_sessions

    runtime_ctx.supervisor.spawn(
        cleanup_debug_sessions(),
        name="backend-debug-session-cleanup",
        group="core",
    )

    # 持久执行队列 Worker：仅持调度锁的主实例消费，避免多副本重复执行。
    # 启动失败时保持 enabled 但 Worker 不运行，调度器会自动回退直接执行。
    queue_status = "disabled"
    try:
        from backend.scheduler.instance_lock import has_scheduler_lock
        from backend.services import execution_queue_runtime as queue_runtime

        if queue_runtime.get_execution_queue_enabled():
            if has_scheduler_lock():
                queue_runtime.start_execution_worker()
                queue_status = "ok"
            else:
                queue_status = "skipped_replica"
    except Exception:
        queue_status = "failed"
        logging.getLogger("backend.startup").exception(
            "持久执行队列 Worker 启动失败，调度器将回退直接执行"
        )
    app.state.execution_worker_status = queue_status

    async def _close_semantic_runtime_if_active() -> None:
        from backend.services.semantic.runtime import close_all_semantic_runtimes

        await close_all_semantic_runtimes()

    async def _close_monitor_http_if_active() -> None:
        from tg_signer.core.monitor import close_monitor_http_client

        await close_monitor_http_client()

    async def _close_event_bus_if_active() -> None:
        from tg_signer.runtime.events import get_event_bus

        await get_event_bus().close()

    runtime_ctx.resources.register(
        "monitor_http_client", _close_monitor_http_if_active, timeout=5.0
    )
    runtime_ctx.resources.register(
        "semantic_runtime", _close_semantic_runtime_if_active, timeout=5.0
    )
    runtime_ctx.resources.register("event_bus", _close_event_bus_if_active, timeout=5.0)

    # 启动内存监控后台任务（阈值可通过 MEMORY_THRESHOLD_MB 覆盖）
    app.state.memory_monitor_task = runtime_ctx.supervisor.spawn(
        _memory_monitor_loop(),
        name="backend-memory-monitor",
        group="core",
        replace_existing=True,
        task_logger=logging.getLogger("backend.memory_monitor"),
    )

    app.state.startup_task = runtime_ctx.supervisor.spawn(
        _post_startup(),
        name="backend-delayed-startup",
        group="core",
        replace_existing=True,
        task_logger=logging.getLogger("backend.startup"),
    )


def _is_startup_task_mirror_reconcile_enabled() -> bool:
    """读取启动任务镜像只读对账开关（默认开启，显式设为 false/0/no/off 关闭）。"""
    raw = (
        str(os.getenv("APP_TASK_MIRROR_STARTUP_RECONCILE", "true") or "")
        .strip()
        .lower()
    )
    if not raw:
        return True
    return raw not in {"0", "false", "no", "off"}


async def _run_startup_task_mirror_reconcile() -> None:
    """启动后 best-effort 只读对账任务配置镜像，失败仅 warning 不影响就绪状态。"""
    reconcile_logger = logging.getLogger("backend.persistence.reconcile")
    try:
        from backend.services.task_mirror_reconcile import reconcile_task_mirror

        await asyncio.to_thread(reconcile_task_mirror, apply=False)
    except Exception as exc:
        reconcile_logger.warning("启动任务镜像只读对账失败（忽略）: %s", exc)


def _is_startup_task_deletion_replay_enabled() -> bool:
    """读取启动任务删除意图重放开关（默认开启，显式设为 false/0/no/off 关闭）。"""
    raw = (
        str(os.getenv("APP_TASK_DELETION_STARTUP_REPLAY", "true") or "").strip().lower()
    )
    if not raw:
        return True
    return raw not in {"0", "false", "no", "off"}


async def _run_startup_task_deletion_replay() -> None:
    """启动后 best-effort 重放未收敛的任务删除意图，失败仅 warning 不影响就绪状态。"""
    replay_logger = logging.getLogger("backend.persistence.deletion_replay")
    try:
        from backend.services.sign_tasks import get_sign_task_service

        await asyncio.to_thread(get_sign_task_service().replay_pending_task_deletions)
    except Exception as exc:
        replay_logger.warning("启动重放待删除任务意图失败（忽略）: %s", exc)


async def _post_startup() -> None:
    startup_logger = logging.getLogger("backend.startup")
    app.state.ready = False
    app.state.startup_completed = False
    app.state.automation_status = "starting"
    components: dict[str, str] = {}
    errors: dict[str, str] = {}

    from backend.scheduler.instance_lock import has_scheduler_lock

    lock_held = has_scheduler_lock()
    if not lock_held:
        try:
            await sync_jobs()
        except Exception as exc:
            startup_logger.warning("副本实例跳过调度同步时出现异常（忽略）: %s", exc)
        components = {
            "scheduler_sync": "skipped_replica",
            "keyword_monitor": "skipped_replica",
            "chatops": "skipped_replica",
            "startup_catch_up": "skipped_replica",
            "execution_worker": "skipped_replica",
        }
        startup_logger.info(
            "当前实例为只读/副本实例（未持有调度锁），跳过关键词监控和 ChatOps 机器人长轮询启动"
        )
        app.state.automation_status = "standby"
        app.state.ready = True
    else:
        worker_status = getattr(app.state, "execution_worker_status", "disabled")
        components["execution_worker"] = worker_status
        if worker_status == "failed":
            errors["execution_worker"] = "Execution queue worker failed to start"
        try:
            await sync_jobs()
            components["scheduler_sync"] = "ok"
        except Exception as exc:
            components["scheduler_sync"] = "failed"
            errors["scheduler_sync"] = f"{type(exc).__name__}: {exc}"
            startup_logger.exception("Delayed scheduler sync failed: %s", exc)

        # 启动后 best-effort 清理过期运行工件（retention 移出每 run 热路径）
        try:
            from backend.services.run_artifacts import prune_run_artifacts

            pruned_artifacts = await asyncio.to_thread(prune_run_artifacts)
            if pruned_artifacts:
                startup_logger.info("启动清理过期运行工件 %d 个", pruned_artifacts)
        except Exception as exc:
            startup_logger.warning("启动清理运行工件失败（忽略）: %s", exc)

        # 启动后 best-effort 重放未收敛的任务删除意图：后台执行，不阻塞就绪，不影响组件状态
        if _is_startup_task_deletion_replay_enabled():
            try:
                app.state.deletion_replay_task = create_logged_task(
                    _run_startup_task_deletion_replay(),
                    logger=logging.getLogger("backend.persistence.deletion_replay"),
                    description="startup task deletion replay",
                )
            except Exception as exc:
                startup_logger.warning("调度启动任务删除意图重放失败（忽略）: %s", exc)
        else:
            app.state.deletion_replay_task = None

        # 启动后 best-effort 只读对账任务配置镜像：后台执行，不阻塞就绪，不影响组件状态
        if _is_startup_task_mirror_reconcile_enabled():
            try:
                app.state.mirror_reconcile_task = create_logged_task(
                    _run_startup_task_mirror_reconcile(),
                    logger=logging.getLogger("backend.persistence.reconcile"),
                    description="startup task mirror reconcile",
                )
            except Exception as exc:
                startup_logger.warning("调度启动任务镜像对账失败（忽略）: %s", exc)
        else:
            app.state.mirror_reconcile_task = None

        try:
            from backend.services.keyword_monitor import get_keyword_monitor_service

            await get_keyword_monitor_service().restart_from_tasks()
            components["keyword_monitor"] = "ok"
        except Exception as exc:
            components["keyword_monitor"] = "failed"
            errors["keyword_monitor"] = f"{type(exc).__name__}: {exc}"
            startup_logger.exception("Keyword monitor startup failed: %s", exc)

        try:
            from backend.services.chatops_bot import get_chatops_worker

            get_chatops_worker().start()
            components["chatops"] = "ok"
        except Exception as exc:
            components["chatops"] = "failed"
            errors["chatops"] = f"{type(exc).__name__}: {exc}"
            startup_logger.exception("ChatOps worker startup failed: %s", exc)

        # 启动补跑：单独后台任务，不阻塞就绪探针
        try:
            app.state.catch_up_task = create_logged_task(
                run_startup_catch_up(),
                logger=logging.getLogger("backend.scheduler"),
                description="sign task startup catch-up",
            )
            components["startup_catch_up"] = "scheduled"
        except Exception as exc:
            components["startup_catch_up"] = "failed"
            errors["startup_catch_up"] = f"{type(exc).__name__}: {exc}"
            startup_logger.exception("Startup catch-up scheduling failed: %s", exc)

        if "scheduler_sync" in errors:
            # 主节点核心调度同步失败，阻断就绪探针（503），避免假就绪
            app.state.automation_status = "failed"
            app.state.ready = False
        elif errors:
            # 核心调度可用但辅助自动化启动失败，显式报告降级
            app.state.automation_status = "degraded"
            app.state.ready = True
        else:
            app.state.automation_status = "ok"
            app.state.ready = True

    app.state.startup_components = components
    app.state.startup_errors = errors
    app.state.startup_completed = True

    from tg_signer.runtime import get_runtime_context

    runtime_ctx = get_runtime_context()
    for comp_name, comp_status in components.items():
        runtime_ctx.lifecycle.set_component_health(
            comp_name, comp_status, detail=errors.get(comp_name, "")
        )
    if app.state.automation_status == "ok":
        runtime_ctx.lifecycle.mark_running()
    elif app.state.automation_status == "degraded":
        runtime_ctx.lifecycle.mark_degraded()
    elif app.state.automation_status == "standby":
        runtime_ctx.lifecycle.mark_standby()
    else:
        runtime_ctx.lifecycle.mark_failed()
    # 启动完成汇总：一次日志携带版本/监听地址/数据目录，便于部署排障
    startup_logger.info(
        "面板启动完成 version=%s host=%s port=%s data_dir=%s automation_status=%s",
        _app_version(),
        settings.host,
        settings.port,
        settings.resolve_workdir(),
        app.state.automation_status,
    )


def _pre_export_session_strings() -> None:
    """Export session strings from all .session files at startup to enable in-memory mode."""
    from backend.utils.tg_session import (
        get_session_mode,
        load_session_string_file,
    )

    session_dir = settings.resolve_session_dir()
    logger = logging.getLogger("backend.startup")

    # Clean up any stray "*" directories (legacy bug from update_task wildcard handling)
    try:
        signs_dir = settings.resolve_workdir() / "signs"
        wildcard_dir = signs_dir / "*"
        if wildcard_dir.exists() and wildcard_dir.is_dir():
            import shutil

            shutil.rmtree(wildcard_dir)
            logger.info("已清理遗留的 '*' 任务目录")
    except OSError as exc:
        logger.warning("清理通配符目录失败: %s", exc)

    # Only needed in file mode - string mode already has session strings
    if get_session_mode() == "string":
        return

    # Export for all accounts that have .session files
    exported = 0
    for session_file in session_dir.glob("*.session"):
        account_name = session_file.stem
        # load_session_string_file will auto-export if .session_string doesn't exist
        result = load_session_string_file(session_dir, account_name)
        if result:
            exported += 1

    if exported:
        logger.info("为内存任务执行预导出 %s 个会话串", exported)


async def _memory_monitor_loop() -> None:
    """周期性检查进程内存，超阈值时告警并可选触发 GC。"""
    from backend.utils.memory_monitor import MemoryMonitor

    threshold_mb = float(os.getenv("MEMORY_THRESHOLD_MB", "512") or "512")
    interval_s = float(os.getenv("MEMORY_CHECK_INTERVAL_S", "60") or "60")
    monitor = MemoryMonitor(
        threshold_mb=max(threshold_mb, 64.0),
        check_interval=max(interval_s, 10.0),
        gc_enabled=True,
    )
    app.state.memory_monitor = monitor
    logger = logging.getLogger("backend.memory_monitor")
    logger.info(
        "内存监控已启动 threshold=%.0fMB interval=%.0fs",
        monitor.threshold_mb,
        monitor.check_interval,
    )
    try:
        while True:
            try:
                # check 内含 psutil 系统调用，超阈值还会全量 gc.collect()，
                # 挪到线程池执行，避免 GC 长暂停波及事件循环上的请求与 SSE
                await asyncio.to_thread(monitor.check)
            except Exception:
                # 内存检查可能因 psutil 系统调用瞬时失败；保留宽捕获确保监控循环不退出
                logger.exception("内存检查失败")
            await asyncio.sleep(monitor.check_interval)
    except asyncio.CancelledError:
        stats = monitor.get_stats()
        logger.info(
            "内存监控已停止 current_rss=%.1fMB alerts=%s",
            stats.get("current_rss_mb", 0),
            stats.get("alert_count", 0),
        )
        raise


async def on_shutdown() -> None:
    log = logging.getLogger("backend.shutdown")
    try:
        for task_attr in (
            "startup_task",
            "catch_up_task",
            "deletion_replay_task",
            "mirror_reconcile_task",
            "memory_monitor_task",
        ):
            bg_task = getattr(app.state, task_attr, None)
            if bg_task is not None and not bg_task.done():
                bg_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await bg_task
            setattr(app.state, task_attr, None)

        # 先静默所有签到任务生产者，再排空进行中的任务，避免 drain 快照后又出现新任务。
        sign_task_service = None
        try:
            from backend.services.sign_tasks import get_sign_task_service

            sign_task_service = get_sign_task_service()
            sign_task_service.begin_shutdown()
        except Exception:
            log.exception("Prepare sign task shutdown failed")

        # 仅停止 APScheduler，保留调度锁直到所有后台生产者停止且在途任务排空
        shutdown_scheduler(release_lock=False)

        # 先停止队列消费并给在途作业 15 秒自然完成；超时作业由 Worker 放回队列，
        # 下次启动继续执行，不会在停机过程中丢失。
        try:
            from backend.services import execution_queue_runtime

            await execution_queue_runtime.stop_execution_worker(
                timeout=15.0, drain=True
            )
        except Exception:
            log.exception("Execution queue worker shutdown failed")

        try:
            from backend.services.keyword_monitor import get_keyword_monitor_service

            await get_keyword_monitor_service().stop()
        except Exception:
            # 隔离各后台服务关闭异常，避免前一项失败跳过后续关闭与排空
            log.exception("Keyword monitor shutdown failed")

        try:
            from backend.services.chatops_bot import get_chatops_worker

            await get_chatops_worker().stop()
        except Exception:
            log.exception("ChatOps worker shutdown failed")

        if sign_task_service is not None:
            try:
                await sign_task_service.drain_background_runs(timeout=15.0)
            except Exception:
                log.exception("Drain sign tasks on shutdown failed")

        # 释放推送通知的共享 HTTP 连接池
        try:
            from backend.services.push_notifications import close_shared_http_client

            await close_shared_http_client()
        except Exception:
            log.exception("Push HTTP client shutdown failed")

        # 清理所有插件 Worker 子进程，防止孤儿进程残留
        try:
            from tg_signer.core.plugin_host import cleanup_all_worker_processes

            cleaned = cleanup_all_worker_processes()
            if cleaned > 0:
                log.info("Cleaned up %d plugin worker process(es) on shutdown", cleaned)
        except Exception:
            log.exception("Plugin worker processes cleanup failed")

        # 统一收尾剩余受监督后台任务（延迟清理/后台 Job 等）并释放已注册资源
        # （包括 SemanticRuntime、EventBus 与 monitor_http_client）
        try:
            from tg_signer.runtime import get_runtime_context

            runtime_ctx = get_runtime_context()
            shutdown_result = await runtime_ctx.lifecycle.shutdown(task_timeout=5.0)
            supervisor_res = (shutdown_result or {}).get("supervisor") or {}
            remaining = int(supervisor_res.get("remaining", 0) or 0)
            if remaining > 0:
                pending_names = [
                    item["name"]
                    for item in runtime_ctx.supervisor.snapshot()
                    if not item.get("done")
                ]
                log.warning(
                    "Runtime shutdown left %d remaining supervised task(s): %s",
                    remaining,
                    pending_names,
                )
                # reset 前做一次短时二次收敛，不阻塞停机
                second_res = await runtime_ctx.supervisor.shutdown(timeout=1.0)
                still_remaining = int((second_res or {}).get("remaining", 0) or 0)
                if still_remaining > 0:
                    still_names = [
                        item["name"]
                        for item in runtime_ctx.supervisor.snapshot()
                        if not item.get("done")
                    ]
                    log.warning(
                        "Runtime shutdown still has %d supervised task(s) before reset: %s",
                        still_remaining,
                        still_names,
                    )
            runtime_ctx.supervisor.reset()
        except Exception:
            log.exception("Runtime lifecycle shutdown failed")

        # 兜底排空全局事件总线消费者（即使未经过 on_startup 注册 resource）
        try:
            from tg_signer.runtime.events import get_event_bus

            await get_event_bus().close()
        except Exception:
            log.exception("Event bus shutdown failed")

        # 受监督任务停止后再释放 Gateway 借用绑定与 Actor，避免已取消任务
        # 在注册表清空后重新创建一套无人关闭的运行时。
        # （不关闭仍在引用计数生命周期内的会话）
        try:
            from tg_signer.core.gateway.runtime import shutdown_gateway_runtime

            await shutdown_gateway_runtime()
        except Exception:
            log.exception("Telegram Gateway shutdown failed")

        # 停机收尾所有缓存的 Telegram 客户端并排空待回收/延迟关闭任务，
        # 避免停机后残留 connected 孤儿连接；失败仅告警不阻断停机。
        try:
            from tg_signer.core.client import close_cached_clients

            await close_cached_clients()
        except Exception as exc:
            log.warning("Close cached Telegram clients on shutdown failed: %s", exc)

        # 排空并关闭 durable 持久化专用线程池，避免停机遗留写库线程
        try:
            from tg_signer.core.durable_executor import aclose_durable_executor

            await aclose_durable_executor(wait=True)
        except Exception as exc:
            log.warning(
                "Close durable persistence executor on shutdown failed: %s", exc
            )

        try:
            await asyncio.to_thread(dispose_database_connections)
        except Exception as exc:
            log.warning(
                "Dispose database connections on shutdown failed: %s",
                type(exc).__name__,
            )
    finally:
        # 必须在所有后台生产者停止且在途任务排空后再释放调度锁，防止新旧主节点所有权重叠
        try:
            from backend.scheduler.instance_lock import release_scheduler_lock

            release_scheduler_lock()
        except Exception:
            log.exception("Scheduler lock release failed")
