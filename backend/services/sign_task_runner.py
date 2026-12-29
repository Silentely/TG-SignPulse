"""
签到任务执行主路径

从 SignTaskService 抽离，行为保持不变；service 仅委托调用。
按阶段拆分为独立 helper，每个阶段可独立单测。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
import traceback
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from backend.core.config import get_settings
from backend.services.sign_task_context import (
    ACTIVE_LOG_CLEANUP_DELAY_SECONDS,
    TaskExecutionContext,
    TaskPhase,
    _task_retry_count_var,
)
from backend.services.sign_task_daily import task_succeeded_today
from backend.services.sign_task_failure import FailureCategory, classify_failure
from backend.services.sign_task_run_status import (
    PHASE_CHECKING_ACCOUNT,
    PHASE_COOLDOWN,
    PHASE_FINALIZING,
    PHASE_RUNNING,
    PHASE_WAITING_LOCK,
    is_timeout_error_message,
    resolve_effective_retry_count,
)
from backend.utils.task_logs import extract_last_target_message
from tg_signer.core import get_client_refcount
from tg_signer.core.timeout_defaults import (
    DEFAULT_ACTION_TIMEOUT_SECONDS,
    DEFAULT_TASK_EXECUTION_TIMEOUT_SECONDS,
)

try:
    from tg_signer.core.flow_models import FlowLoopLimitExceededError
except ImportError:
    try:
        from tg_signer.core.flow_engine import (
            FlowLoopLimitExceededError,  # type: ignore
        )
    except ImportError:
        FlowLoopLimitExceededError = None  # type: ignore

try:
    from tg_signer.core.workflow_engine import WorkflowLoopExceededError
except ImportError:
    WorkflowLoopExceededError = FlowLoopLimitExceededError  # type: ignore
from tg_signer.log_utils import safe_exception_summary, safe_traceback_preview
from tg_signer.runtime.errors import is_retry_blocked
from tg_signer.utils import extract_flood_wait_seconds

# 执行参数常量（原散落魔法数字，集中命名便于调参与审查）
# run_once 拉取的会话数量：过大拖慢任务启动，过小可能漏掉目标会话
RUN_ONCE_DIALOGS = 20
# 任务结束后等待 Session 文件锁释放的缓冲秒数，防同账号连续执行冲突
POST_RUN_LOCK_BUFFER_SECONDS = 2
# 最近回复文本展示上限；超出截断（保留 3 字符省略号空间）
LAST_REPLY_MAX_CHARS = 200
# Session 文件锁冲突时的最大重试次数（线性退避见执行处）
SQLITE_LOCK_MAX_RETRIES = 5
# Session 文件锁线性退避的起始秒数与步进秒数
# （刻意区别于瞬态网络错误的指数退避 compute_backoff）
SQLITE_LOCK_BACKOFF_BASE_SECONDS = 3
SQLITE_LOCK_BACKOFF_STEP_SECONDS = 3

# 仅在类型检查期引用 SignTaskService，避免 sign_tasks -> sign_task_runner 顶层循环导入
if TYPE_CHECKING:
    from backend.services.sign_tasks import SignTaskService


settings = get_settings()
_service_logger = logging.getLogger("backend.sign_tasks")
logger = _service_logger


def _set_ctx(ctx: Any, key: str, value: Any) -> None:
    """Helper to mutate state attribute on TaskExecutionContext or key on legacy Dict."""
    if isinstance(ctx, dict):
        ctx[key] = value
    else:
        setattr(ctx, key, value)


# ========== Phase helpers ==========


async def _runner_skip_succeeded_today(
    state: TaskExecutionContext | Dict[str, Any],
) -> None:
    """Phase 1.5: 非手动触发时跳过当天已成功的账号。

    判定复用项目已有的执行记录(last_run 与历史文件),不新增状态存储;
    手动触发(force=True)保持原行为,一个都不跳。
    """
    if state.get("force", True):
        return

    svc: SignTaskService = state["svc"]
    account_name = state["account_name"]
    task_name = state["task_name"]
    raw_task_cfg = state.get("raw_task_cfg") or {}
    if not task_succeeded_today(svc, raw_task_cfg, task_name, account_name):
        return

    _set_ctx(state, "skipped_today", True)
    _set_ctx(state, "success", True)
    task_key = state.get("task_key") or svc._task_key(account_name, task_name)
    message = (
        f"账号 {account_name} 今日已成功执行任务 {task_name}，"
        "跳过本次非手动触发（当日已成功）"
    )
    svc.append_active_log(task_key, message)
    _service_logger.info(message)


async def _runner_load_config(state: TaskExecutionContext | Dict[str, Any]) -> None:
    """Phase 1: 加载任务配置，提取运行参数。"""
    svc: SignTaskService = state["svc"]
    use_snapshot = svc.get_task_storage_mode() == "orm"
    task_dir = svc._resolve_task_dir(state["task_name"], state["account_name"])
    if task_dir is None:
        task_cfg, raw_task_cfg = None, None
    elif use_snapshot:
        task_cfg, raw_task_cfg = await asyncio.to_thread(
            svc._load_task_config, task_dir, return_raw=True, use_orm=True
        )
    else:
        task_cfg, raw_task_cfg = svc._load_task_config(
            task_dir, return_raw=True, use_orm=False
        )
    if not task_cfg:
        raise ValueError(
            f"Task {state['task_name']} does not exist or cannot be loaded"
        )
    _set_ctx(state, "task_cfg", task_cfg)
    _set_ctx(state, "raw_task_cfg", raw_task_cfg)
    _set_ctx(state, "use_task_config_snapshot", use_snapshot)
    _set_ctx(state, "requires_updates", svc._task_requires_updates(task_cfg))
    _set_ctx(state, "has_keyword_monitor", svc._task_has_keyword_monitor(task_cfg))
    _set_ctx(state, "signer_no_updates", not svc._task_requires_updates(task_cfg))
    _set_ctx(
        state, "task_notify_on_failure", bool(task_cfg.get("notify_on_failure", True))
    )
    _set_ctx(
        state, "task_notify_on_success", bool(task_cfg.get("notify_on_success", True))
    )


async def _runner_check_account(state: TaskExecutionContext | Dict[str, Any]) -> None:
    """Phase 2: 账号预检（失败则跳过后续执行）。"""
    from backend.services.sign_task_notify import check_account_before_task

    svc: SignTaskService = state["svc"]
    svc._update_run_phase(
        state["account_name"],
        state["task_name"],
        run_id=state.get("run_id"),
        phase=PHASE_CHECKING_ACCOUNT,
        phase_detail=f"检查账号 {state['account_name']}",
    )
    from backend.services.flood_backoff import get_flood_backoff_manager

    manager = get_flood_backoff_manager()
    is_cooling, remaining = manager.is_cooling_down(state["account_name"])
    if is_cooling:
        _set_ctx(state, "flood_wait_cooling", True)
        _set_ctx(state, "failure_category", FailureCategory.FLOOD_WAIT)
        error_msg = (
            f"账号 {state['account_name']} 处于 Telegram FloodWait 限频冷却中，"
            f"剩余 {remaining} 秒，跳过本次执行以保护账号"
        )
        _set_ctx(state, "error_msg", error_msg)
        task_key = state.get("task_key") or svc._task_key(
            state["account_name"], state["task_name"]
        )
        _set_ctx(state, "task_key", task_key)
        svc.append_active_log(task_key, error_msg)
        return

    invalid_reason = await check_account_before_task(
        account_name=state["account_name"],
        task_name=state["task_name"],
        no_updates=state["signer_no_updates"],
        notify_on_failure=state["task_notify_on_failure"],
    )
    if invalid_reason:
        _set_ctx(state, "account_invalid_detected", True)
        error_msg = (
            f"账号 {state['account_name']} 登录已失效，请重新登录: {invalid_reason}"
        )
        _set_ctx(state, "error_msg", error_msg)
        task_key = state.get("task_key") or svc._task_key(
            state["account_name"], state["task_name"]
        )
        _set_ctx(state, "task_key", task_key)
        svc.append_active_log(task_key, error_msg)


async def _runner_refresh_keyword_monitor(
    state: TaskExecutionContext | Dict[str, Any],
) -> None:
    """Phase 2.5: 刷新关键词后台监听（最佳-effort）。"""
    if not state.get("has_keyword_monitor"):
        return
    from backend.services.keyword_monitor import get_keyword_monitor_service

    svc: SignTaskService = state["svc"]
    task_key = state["task_key"]
    try:
        await get_keyword_monitor_service().restart_from_tasks()
    except Exception as exc:
        svc.append_active_log(task_key, f"关键词后台监听刷新失败: {exc}")


async def _runner_acquire_lock(state: TaskExecutionContext | Dict[str, Any]) -> None:
    """Phase 3: 等待账号锁、处理冷却，并在锁持有期间完成全部执行。"""
    from backend.utils.account_locks import AccountLockLease

    svc: SignTaskService = state["svc"]
    account_lock = state["account_lock"]
    if not isinstance(account_lock, AccountLockLease):
        account_name = state.get("account_name", "")
        task_name = state.get("task_name", "")
        run_id = state.get("run_id") or ""
        account_lock = AccountLockLease(
            lock=account_lock,
            owner_id=f"{account_name}:{task_name}:{run_id or 'default'}",
        )
        _set_ctx(state, "account_lock", account_lock)

    if isinstance(state, TaskExecutionContext):
        state.transition_to(TaskPhase.WAITING_LOCK)

    svc._update_run_phase(
        state["account_name"],
        state["task_name"],
        run_id=state.get("run_id"),
        phase=PHASE_WAITING_LOCK,
        phase_detail=f"等待账号锁 {state['account_name']}",
    )

    try:
        async with account_lock:
            _set_ctx(state, "lock_acquired", True)
            try:
                last_end = svc.get_account_last_run_end(state["account_name"])
                if last_end:
                    gap = time.time() - last_end
                    wait_seconds = svc._account_cooldown_seconds - gap
                    if wait_seconds > 0:
                        wait_i = max(
                            1,
                            int(wait_seconds)
                            if wait_seconds == int(wait_seconds)
                            else int(wait_seconds) + 1,
                        )
                        svc._update_run_phase(
                            state["account_name"],
                            state["task_name"],
                            run_id=state.get("run_id"),
                            phase=PHASE_COOLDOWN,
                            phase_detail=f"等待账号冷却 {wait_i} 秒",
                            wait_seconds=float(wait_i),
                        )
                        svc.append_active_log(
                            state["task_key"], f"等待账号冷却 {wait_i} 秒"
                        )
                        await asyncio.sleep(wait_seconds)

                await _runner_run_task(state)
            except asyncio.CancelledError:
                _set_ctx(state, "cancelled", True)
                raise
            except Exception as e:
                await _runner_handle_error(state, e)
            finally:
                await _runner_finalize(state)
    finally:
        _set_ctx(state, "lock_acquired", False)


async def _runner_run_task(state: TaskExecutionContext | Dict[str, Any]) -> None:
    """Phase 3.5: 在锁持有期间执行任务主流程（转换至 RUNNING 阶段）。"""
    if isinstance(state, TaskExecutionContext):
        state.transition_to(TaskPhase.RUNNING)

    await _runner_setup_logging(state)
    await _runner_resolve_credentials(state)
    await _runner_instantiate_signer(state)
    await _runner_prepare_execution(state)
    await _runner_execute_with_retry(state)


async def _runner_setup_logging(state: TaskExecutionContext | Dict[str, Any]) -> None:
    """Phase 4: 配置 TaskLogHandler 将日志注入 active_logs。"""
    svc: SignTaskService = state["svc"]
    task_key = state["task_key"]
    run_id = state.get("run_id") or ""
    run_key = (state["account_name"], state["task_name"], run_id)
    tg_logger = logging.getLogger("tg-signer")
    log_handler = state["TaskLogHandler"](
        svc.get_active_log_buffer(task_key),
        max_lines=svc.MAX_ACTIVE_LOG_LINES,
        sink=lambda line: svc.append_active_log(task_key, line, run_id),
        target_run_key=run_key,
    )
    log_handler.setLevel(logging.INFO)
    log_handler.setFormatter(logging.Formatter("%(asctime)s - %(message)s"))
    if tg_logger.getEffectiveLevel() > logging.INFO:
        tg_logger.setLevel(logging.INFO)
    tg_logger.addHandler(log_handler)
    _set_ctx(state, "tg_logger", tg_logger)
    _set_ctx(state, "log_handler", log_handler)
    _service_logger.debug(
        "已获取账号锁 %s，开始执行任务 %s",
        state["account_name"],
        state["task_name"],
    )
    svc.append_active_log(
        task_key,
        f"开始执行任务: {state['task_name']} (账号: {state['account_name']})",
    )


async def _runner_resolve_credentials(
    state: TaskExecutionContext | Dict[str, Any],
) -> None:
    """Phase 5: 解析 API 凭据、session 模式、代理配置。"""
    from backend.services.config import get_config_service
    from backend.utils.proxy import build_proxy_dict
    from backend.utils.tg_session import (
        get_session_mode,
        load_account_session_string,
    )

    svc: SignTaskService = state["svc"]
    account_name = state["account_name"]
    config_service = get_config_service()
    from backend.services.telegram.credentials import (
        ensure_session_credentials_match,
        resolve_telegram_credentials,
    )

    credentials = resolve_telegram_credentials(account_name=account_name)
    session_dir = state["settings"].resolve_session_dir()
    ensure_session_credentials_match(account_name, credentials, session_dir=session_dir)
    api_id, api_hash = credentials.as_tuple()

    session_mode = get_session_mode()
    session_string = load_account_session_string(
        account_name, session_dir=session_dir, session_mode=session_mode
    )
    use_in_memory = False
    proxy_dict = None
    proxy_value = svc._get_effective_proxy(account_name)
    if proxy_value and str(proxy_value).strip():
        proxy_dict = build_proxy_dict(str(proxy_value).strip())
        if not proxy_dict:
            raise ValueError(
                f"PROXY_INVALID_BLOCKED: 账号 {account_name} 配置的代理格式非法"
            )

    req_proxy_fn = getattr(config_service, "require_proxy_for_telegram", None)
    if callable(req_proxy_fn) and req_proxy_fn() and not proxy_dict:
        raise ValueError(
            f"PROXY_REQUIRED_BLOCKED: 全局策略强制 Telegram 使用代理，但账号 {account_name} 未配置有效代理"
        )

    if proxy_dict:
        from backend.services.telegram.accounts import get_telegram_account_service

        account_svc = get_telegram_account_service()
        await account_svc.verify_account_proxy(account_name, proxy_dict)

    if session_mode == "string":
        if not session_string:
            _set_ctx(state, "account_invalid_detected", True)
            raise ValueError(f"账号 {account_name} 的 session_string 不存在")
        use_in_memory = True
    else:
        use_in_memory = bool(session_string)
        force_memory = os.getenv("SIGN_TASK_FORCE_IN_MEMORY")
        from tg_signer.core.client import share_file_client

        share_file = share_file_client(account_name, session_dir)
        if share_file:
            _set_ctx(state, "signer_no_updates", False)
        if share_file or force_memory == "0":
            session_string = None
            use_in_memory = False

    _set_ctx(state, "api_id", api_id)
    _set_ctx(state, "api_hash", api_hash)
    _set_ctx(state, "session_dir", session_dir)
    _set_ctx(state, "session_string", session_string)
    _set_ctx(state, "use_in_memory", use_in_memory)
    _set_ctx(state, "proxy_dict", proxy_dict)


async def _runner_instantiate_signer(
    state: TaskExecutionContext | Dict[str, Any],
) -> None:
    """Phase 6: 根据解析出的配置实例化 BackendUserSigner。"""
    svc: SignTaskService = state["svc"]
    from backend.utils.tg_session import get_account_storage_id

    signer = state["BackendUserSigner"](
        task_name=state["task_name"],
        session_dir=str(state["session_dir"]),
        account=state["account_name"],
        workdir=svc.workdir,
        proxy=state["proxy_dict"],
        session_string=state["session_string"],
        in_memory=state["use_in_memory"],
        api_id=state["api_id"],
        api_hash=state["api_hash"],
        no_updates=state["signer_no_updates"],
        storage_account_id=get_account_storage_id(state["account_name"]),
    )
    try:
        signer.task_config = state.get("task_cfg")
        signer.raw_task_config = state.get("raw_task_cfg")
        signer.use_task_config_snapshot = state.get("use_task_config_snapshot", False)
    except Exception:  # noqa: BLE001
        _service_logger.debug(
            "为 signer 绑定 task_config/raw_task_config 失败", exc_info=True
        )
    from backend.services.sign_task_notify import mark_account_invalid

    async def _on_account_unavailable(
        *, account_name: str, task_name: str, message: str
    ) -> None:
        await mark_account_invalid(
            account_name=account_name,
            task_name=task_name,
            message=message,
            notify_on_failure=state.get("task_notify_on_failure", True),
        )

    signer.account_unavailable_alert_handler = _on_account_unavailable
    _set_ctx(state, "signer", signer)


async def _runner_prepare_execution(
    state: TaskExecutionContext | Dict[str, Any],
) -> None:
    """Phase 7: 准备执行上下文（重试次数、超时、阶段标记）。"""
    from backend.services.runtime_settings import (
        get_execution_timeout,
        get_flow_retry_attempts,
    )

    svc: SignTaskService = state["svc"]
    raw_task_cfg = state.get("raw_task_cfg") or {}
    task_retry_count = resolve_effective_retry_count(
        raw_task_cfg, get_flow_retry_attempts()
    )
    _task_retry_count_var.set(task_retry_count)
    try:
        task_timeout = max(
            5.0,
            float(get_execution_timeout() or DEFAULT_TASK_EXECUTION_TIMEOUT_SECONDS),
        )
    except (TypeError, ValueError):
        task_timeout = DEFAULT_TASK_EXECUTION_TIMEOUT_SECONDS

    # 关键词重试有独立的回复窗口；总任务截止时间不能先于这些窗口耗尽。
    from tg_signer.core.flow_models import ActionNode, WaitEventNode
    from tg_signer.core.flow_normalizer import GraphNormalizer

    reply_budget = 0.0
    has_keyword_retries = False
    for chat_cfg in raw_task_cfg.get("chats", []):
        graph = GraphNormalizer.compile(chat_cfg)
        resend_timeout = max(
            (
                float(n.timeout_seconds or DEFAULT_ACTION_TIMEOUT_SECONDS)
                for n in graph.nodes.values()
                if isinstance(n, ActionNode)
            ),
            default=DEFAULT_ACTION_TIMEOUT_SECONDS,
        )
        for node in graph.nodes.values():
            reply_budget += float(
                node.timeout_seconds or DEFAULT_ACTION_TIMEOUT_SECONDS
            )
            if (
                isinstance(node, WaitEventNode)
                and node.retry_keywords
                and node.max_retries > 0
            ):
                has_keyword_retries = True
                reply_budget += (
                    node.max_retries
                    * (
                        float(node.timeout_seconds)
                        + node.retry_interval
                        + resend_timeout
                    )
                    + 3.0
                )
    if has_keyword_retries and reply_budget + 5.0 > task_timeout:
        task_timeout = reply_budget + 5.0
        svc.append_active_log(
            state.get("task_key", f"{state['account_name']}:{state['task_name']}"),
            f"关键词重试执行预算：总任务超时调整为 {task_timeout:.0f} 秒（包含每次回复等待、重试间隔及重发）",
        )

    svc._update_run_phase(
        state["account_name"],
        state["task_name"],
        run_id=state.get("run_id"),
        phase=PHASE_RUNNING,
        phase_detail=f"执行中（超时 {int(task_timeout)}s，重试 {task_retry_count}）",
        wait_seconds=None,
        timeout_seconds=task_timeout,
        retry_count_effective=task_retry_count,
    )

    _set_ctx(state, "task_timeout", task_timeout)


async def _runner_execute_with_retry(
    state: TaskExecutionContext | Dict[str, Any],
) -> None:
    """Phase 8: 带重试的执行循环（数据库锁冲突时退避）。"""
    from backend.utils.tg_session import get_global_semaphore

    svc: SignTaskService = state["svc"]
    signer = state["signer"]
    task_timeout = state["task_timeout"]
    task_key = state["task_key"]

    async with get_global_semaphore():
        max_retries = SQLITE_LOCK_MAX_RETRIES
        for attempt in range(max_retries):
            try:
                await asyncio.wait_for(
                    signer.run_once(num_of_dialogs=RUN_ONCE_DIALOGS),
                    timeout=task_timeout,
                )
                break
            except asyncio.TimeoutError as exc:
                if is_retry_blocked(exc):
                    raise
                _set_ctx(state, "timed_out", True)
                raise RuntimeError(f"任务执行超时（{int(task_timeout)}秒），已强制终止")
            except Exception as e:
                # FloodWait 判定走类型优先的共享解析：str(FloodWait) 不含类名，
                # 仅靠关键词匹配会漏判实例，进而漏登记 FloodWait 冷却。
                wait_sec = extract_flood_wait_seconds(e)
                if wait_sec is not None:
                    from backend.services.flood_backoff import get_flood_backoff_manager

                    get_flood_backoff_manager().record_flood_wait(
                        state["account_name"],
                        wait_seconds=wait_sec,
                        reason=f"Telegram API FloodWait: {str(e)[:100]}",
                    )
                if not is_retry_blocked(e) and "database is locked" in str(e).lower():
                    if attempt < max_retries - 1:
                        # SQLite 锁等待用线性退避（与瞬态网络错误的指数退避
                        # compute_backoff 刻意区分）
                        delay = SQLITE_LOCK_BACKOFF_BASE_SECONDS + (
                            attempt * SQLITE_LOCK_BACKOFF_STEP_SECONDS
                        )
                        svc.append_active_log(
                            task_key,
                            f"Session 被锁定，{delay} 秒后重试... ({attempt + 1}/{max_retries})",
                        )
                        await asyncio.sleep(delay)
                        continue
                raise

    _set_ctx(state, "success", True)
    rows = getattr(getattr(signer, "context", None), "target_results", None)
    if isinstance(rows, list):
        aggregate = getattr(signer.context, "aggregate_status", "not_evaluated")
        _set_ctx(state, "targets", rows)
        _set_ctx(state, "aggregate_status", aggregate)
        _set_ctx(
            state,
            "unknown_side_effects",
            [r for r in rows if r.get("business_status") == "unknown"],
        )
        if aggregate in {"partial", "unknown", "failed", "needs_review"} or getattr(
            signer.context, "account_unavailable", False
        ):
            _set_ctx(state, "success", False)
            if getattr(signer.context, "account_unavailable", None) is True:
                _set_ctx(state, "account_invalid_detected", True)
                if getattr(signer.context, "stop_reason", None):
                    _set_ctx(state, "stop_reason", signer.context.stop_reason)
            _set_ctx(
                state,
                "error_msg",
                f"Task result: {aggregate}; targets requiring attention: "
                + ", ".join(
                    r["chat_id"]
                    for r in rows
                    if r["business_status"]
                    in {"unknown", "failed", "partial", "needs_review"}
                ),
            )
    svc.append_active_log(task_key, "任务执行完成")
    # 增加缓冲时间，防止同账号连续执行任务时 Session 文件锁尚未完全释放
    await asyncio.sleep(POST_RUN_LOCK_BUFFER_SECONDS)


def _has_group_reply_chat(state) -> bool:
    from backend.services.sign_task_config_inspect import chat_has_group_reply

    return any(
        chat_has_group_reply(chat)
        for chat in (state.get("task_cfg") or {}).get("chats", [])
        if isinstance(chat, dict)
    )


async def _runner_parse_reply(state: TaskExecutionContext | Dict[str, Any]) -> None:
    """Phase 9: 从日志流解析最近回复，检测强失败翻转。"""
    svc: SignTaskService = state["svc"]
    final_logs = svc.get_active_log_lines(state["task_key"])
    _set_ctx(state, "final_logs", final_logs)
    _set_ctx(state, "output_str", "\n".join(final_logs))

    last_reply = ""
    signer = state.get("signer")
    if signer and hasattr(signer, "context"):
        if getattr(signer.context, "last_received_text", None):
            last_reply = str(signer.context.last_received_text).strip()
        elif not _has_group_reply_chat(state) and getattr(
            signer.context, "target_messages", None
        ):
            t_msgs = getattr(signer.context, "target_messages", [])
            if t_msgs and t_msgs[-1].text:
                last_reply = str(t_msgs[-1].text).strip()
    if (
        not last_reply
        and not _has_group_reply_chat(state)
        and state.get("target_message")
    ):
        last_reply = str(state["target_message"]).strip()

    if not last_reply and not _has_group_reply_chat(state):
        for line in reversed(final_logs):
            if "收到来自「" in line and (
                "」的消息:" in line or "」对消息的更新，消息:" in line
            ):
                try:
                    splitter = (
                        "」的消息:" if "」的消息:" in line else "」对消息的更新，消息:"
                    )
                    reply_part = line.split(splitter, 1)[-1].strip()
                    if reply_part.startswith("Message:"):
                        reply_part = reply_part[len("Message:") :].strip()

                    if "text: " in reply_part:
                        raw_text = reply_part.split("text: ", 1)[-1]
                        for delimiter in (
                            "\n  InlineKeyboard:",
                            "\nInlineKeyboard:",
                            "\n  ReplyKeyboard:",
                            "\nReplyKeyboard:",
                            "\n  图片:",
                            "\n图片:",
                        ):
                            if delimiter in raw_text:
                                raw_text = raw_text.split(delimiter, 1)[0]
                        text_content = " ".join(raw_text.split()).strip()
                        if text_content:
                            last_reply = text_content
                        elif "图片: " in reply_part:
                            last_reply = (
                                "[图片] "
                                + reply_part.split("图片: ", 1)[-1]
                                .split("\n")[0]
                                .strip()
                            )
                        else:
                            last_reply = reply_part.replace("\n", " ").strip()
                    elif "图片: " in reply_part:
                        last_reply = (
                            "[图片] "
                            + reply_part.split("图片: ", 1)[-1].split("\n")[0].strip()
                        )
                    else:
                        last_reply = reply_part.replace("\n", " ").strip()

                    if len(last_reply) > LAST_REPLY_MAX_CHARS:
                        last_reply = last_reply[: LAST_REPLY_MAX_CHARS - 3] + "..."
                except Exception as e:
                    _service_logger.debug("解析最近回复文本失败: %s", e)
                if last_reply:
                    break

    if last_reply:
        reply_lower = last_reply.lower()
        failure_keywords = (
            "失败",
            "未成功",
            "无法",
            "failed",
            "failure",
            "not found",
        )
        if any(
            keyword in reply_lower for keyword in failure_keywords
        ) and svc._message_indicates_strong_failure(last_reply):
            _set_ctx(state, "success", False)
            error_msg = f"机器人回复疑似失败: {last_reply}"
            _set_ctx(state, "error_msg", error_msg)
            final_logs.append(error_msg)
            svc.append_active_log(state["task_key"], error_msg)
            _set_ctx(state, "output_str", "\n".join(final_logs))

    _set_ctx(state, "last_reply", last_reply)


async def _runner_fetch_target_message(
    state: TaskExecutionContext | Dict[str, Any],
) -> None:
    """Phase 10: 补抓任务对象最后消息（超时则跳过）。"""
    if not state.get("success") or state.get("last_target_message"):
        return

    svc: SignTaskService = state["svc"]
    task_key = state["task_key"]
    signer = state.get("signer")
    task_cfg = state.get("task_cfg")
    final_logs = state.get("final_logs", [])

    if not signer or not task_cfg:
        return

    _service_logger.debug(
        "fetch_target | last_reply=%r | calling chat history fetch",
        state.get("last_reply"),
    )

    last_target_message = state.get("last_reply") or ""
    if not last_target_message:
        if not _has_group_reply_chat(state):
            last_target_message = extract_last_target_message(final_logs)
        if not last_target_message:
            try:
                last_target_fetch_timeout = float(
                    os.getenv("SIGN_TASK_LAST_TARGET_FETCH_TIMEOUT", "5")
                )
                if last_target_fetch_timeout > 0:
                    last_target_message = await asyncio.wait_for(
                        svc._fetch_last_target_message_from_chat_history(
                            signer, task_cfg
                        ),
                        timeout=last_target_fetch_timeout,
                    )
                else:
                    last_target_message = (
                        await svc._fetch_last_target_message_from_chat_history(
                            signer, task_cfg
                        )
                    )
            except asyncio.TimeoutError:
                timeout_log = f"补抓任务对象最后消息超时 ({last_target_fetch_timeout:.1f}s)，已跳过"
                svc.append_active_log(task_key, timeout_log)
                final_logs = svc.get_active_log_lines(task_key)
                _set_ctx(state, "final_logs", final_logs)
                _set_ctx(state, "output_str", "\n".join(final_logs))
                last_target_message = ""
            except Exception:
                # 补抓失败不阻断任务收尾，但需要留痕便于诊断
                _service_logger.warning(
                    "补抓任务对象最后消息失败 [%s/%s]",
                    state["account_name"],
                    state["task_name"],
                    exc_info=True,
                )
                last_target_message = ""
        else:
            _set_ctx(state, "last_reply", last_target_message)

    if last_target_message:
        _set_ctx(state, "last_reply", last_target_message)
        _set_ctx(state, "last_target_message", last_target_message)
    if last_target_message and not any(
        "任务对象最后一条消息:" in str(line) for line in state.get("final_logs", [])
    ):
        last_message_line = f"任务对象最后一条消息: {last_target_message}"
        final_logs = list(state.get("final_logs") or [])
        final_logs.append(last_message_line)
        svc.append_active_log(task_key, last_message_line)
        _set_ctx(state, "final_logs", final_logs)
        _set_ctx(state, "output_str", "\n".join(final_logs))


async def _runner_adaptive_reschedule(
    state: TaskExecutionContext | Dict[str, Any],
) -> None:
    """若任务开启自适应冷却调度，解析回复中的冷却时间并动态调整下次运行时间。"""
    task_cfg = state.get("task_cfg") or {}
    if not task_cfg.get("adaptive_schedule_enabled"):
        return

    # 优先使用 last_reply，其次 last_target_message，再其次从日志尝试提取
    reply_text = state.get("last_reply") or state.get("last_target_message") or ""
    if not reply_text:
        final_logs = state.get("final_logs") or []
        reply_text = extract_last_target_message(final_logs)

    if not reply_text:
        return

    from backend.scheduler import reschedule_sign_task_once
    from tg_signer.core.adaptive_schedule import parse_cooldown_timedelta

    patterns = task_cfg.get("adaptive_schedule_patterns") or []
    cd_delta = parse_cooldown_timedelta(reply_text, custom_patterns=patterns)
    if not cd_delta:
        return

    try:
        padding_sec = max(0, int(task_cfg.get("adaptive_schedule_padding_seconds", 30)))
    except (ValueError, TypeError):
        padding_sec = 30

    from datetime import timedelta, timezone

    from backend.scheduler import _resolve_scheduler_timezone

    sched_tz = _resolve_scheduler_timezone() or timezone.utc
    now = datetime.now(sched_tz)
    next_run = now + cd_delta + timedelta(seconds=padding_sec)

    account_name = state["account_name"]
    task_name = state["task_name"]
    task_key = state["task_key"]
    svc: SignTaskService = state["svc"]

    success = reschedule_sign_task_once(account_name, task_name, next_run)
    reschedule_log = (
        f"[自适应冷却] 检测到冷却时间 {cd_delta}，已动态将下次运行时间调整为 "
        f"{next_run.strftime('%Y-%m-%d %H:%M:%S%z')}"
    )
    if not success:
        reschedule_log += "（调度器未就绪或任务未注册）"

    final_logs = list(state.get("final_logs") or [])
    final_logs.append(reschedule_log)
    _set_ctx(state, "final_logs", final_logs)
    svc.append_active_log(task_key, reschedule_log)
    _set_ctx(state, "output_str", "\n".join(final_logs))
    _service_logger.info(
        "Adaptive reschedule [%s/%s]: cd=%s next_run=%s (success=%s)",
        account_name,
        task_name,
        cd_delta,
        next_run,
        success,
    )


async def _runner_save_run_info(state: TaskExecutionContext | Dict[str, Any]) -> None:
    """Phase 11: 保存执行记录（无论成功失败）。"""
    svc: SignTaskService = state["svc"]
    msg = (
        state["error_msg"] if not state.get("success") else state.get("last_reply", "")
    )
    signer = state.get("signer")
    workflow_path = state.get("workflow_path")
    if not workflow_path and signer and hasattr(signer, "context"):
        wf_path = getattr(signer.context, "workflow_path", None)
        if wf_path:
            workflow_path = list(wf_path)
            _set_ctx(state, "workflow_path", workflow_path)

    details = {}
    if state.get("targets"):
        details = {
            "aggregate_status": state.get("aggregate_status", "not_evaluated"),
            "targets": state.get("targets", []),
            "unknown_side_effects": state.get("unknown_side_effects", []),
            "artifact_id": state.get("artifact_id"),
        }
    last_target = state.get("last_target_message") or state.get("last_reply")
    if last_target:
        details["last_target_message"] = str(last_target).strip()
    # 机器人回复里的余额/积分等数值:抽取失败不影响历史写入
    try:
        from backend.services.sign_task_metrics import extract_metrics_safe

        metrics = extract_metrics_safe(
            last_target,
            (state.get("task_cfg") or {}).get("metric_rules"),
        )
        if metrics:
            details["metrics"] = metrics
    except Exception as metric_exc:
        _service_logger.warning("数值抽取失败(忽略): %s", metric_exc)
    has_split_api = callable(getattr(svc, "persist_run_info", None)) and callable(
        getattr(svc, "apply_run_info_cache", None)
    )
    save_overridden = "_save_run_info" in getattr(svc, "__dict__", {})
    if has_split_api and not save_overridden:
        run_entry = await asyncio.to_thread(
            svc.persist_run_info,
            state["task_name"],
            state.get("success", False),
            msg,
            state["account_name"],
            flow_logs=state.get("final_logs", []),
            workflow_path=workflow_path,
            run_id=state.get("run_id"),
            **details,
        )
        svc.apply_run_info_cache(
            state["task_name"],
            state["account_name"],
            run_entry,
        )
    else:

        def _call_legacy_save() -> None:
            try:
                svc._save_run_info(
                    state["task_name"],
                    state.get("success", False),
                    msg,
                    state["account_name"],
                    flow_logs=state.get("final_logs", []),
                    workflow_path=workflow_path,
                    run_id=state.get("run_id"),
                    **details,
                )
            except TypeError as te:
                if "unexpected keyword argument" in str(te):
                    svc._save_run_info(
                        state["task_name"],
                        state.get("success", False),
                        msg,
                        state["account_name"],
                        flow_logs=state.get("final_logs", []),
                        workflow_path=workflow_path,
                    )
                else:
                    raise

        await asyncio.to_thread(_call_legacy_save)


async def _runner_send_notifications(
    state: TaskExecutionContext | Dict[str, Any],
) -> None:
    """Phase 12: 发送成功/失败通知。"""
    from backend.services.sign_task_notify import (
        send_failure_notification,
        send_success_notification,
    )

    signer_context = getattr(state.get("signer"), "context", None)
    if getattr(signer_context, "group_reply_pending_notification", False):
        return

    channel_ids = (state.get("task_cfg") or {}).get("notify_channel_ids") or []
    success = state.get("success", False)
    if (
        not success
        and not state.get("account_invalid_detected", False)
        and not state.get("flood_wait_cooling", False)
        and state.get("task_notify_on_failure", True)
    ):
        # 失败分类在此阶段计算（run_once 的最终分类赋值在 finalize 之后，
        # 通知阶段先于它执行），保证通知携带可读的失败分类
        failure_category = state.get("failure_category")
        if not failure_category:
            failure_category = classify_failure(
                error=state.get("error_raw") or state.get("error_msg", ""),
                output=state.get("output_str", ""),
                success=False,
            ).value
            if state.get("timed_out"):
                failure_category = FailureCategory.TIMEOUT.value
            _set_ctx(state, "failure_category", failure_category)
        await send_failure_notification(
            run_id=state.get("run_id"),
            aggregate_status=state.get("aggregate_status", ""),
            account_name=state["account_name"],
            task_name=state["task_name"],
            message=state.get("error_msg", "") or state.get("last_reply", ""),
            last_target_message=state.get("last_target_message")
            or state.get("last_reply")
            or None,
            flow_logs=state.get("final_logs", []),
            failure_category=failure_category,
            channel_ids=channel_ids,
        )
    elif success and state.get("task_notify_on_success", True):
        await send_success_notification(
            run_id=state.get("run_id"),
            aggregate_status=state.get("aggregate_status", ""),
            account_name=state["account_name"],
            task_name=state["task_name"],
            message=str(state.get("last_reply", "") or ""),
            channel_ids=channel_ids,
        )


async def _runner_schedule_cleanup(
    state: TaskExecutionContext | Dict[str, Any],
) -> None:
    """Phase 13: 延迟清理 active_logs（60 秒无新日志时回收）。"""
    svc: SignTaskService = state["svc"]
    task_key = state["task_key"]
    svc.schedule_active_log_cleanup(
        task_key,
        delay_seconds=ACTIVE_LOG_CLEANUP_DELAY_SECONDS,
        description=f"active log cleanup {state['account_name']}/{state['task_name']}",
    )


async def _runner_handle_error(
    state: TaskExecutionContext | Dict[str, Any], e: Exception
) -> None:
    """统一异常处理：分类、日志、账号失效标记。"""
    svc: SignTaskService = state["svc"]

    if is_timeout_error_message(str(e)) or state.get("timed_out"):
        _set_ctx(state, "timed_out", True)
    if getattr(e, "failure_category", None):
        _set_ctx(state, "failure_category", str(e.failure_category))

    loop_exceeded_types = tuple(
        t
        for t in (WorkflowLoopExceededError, FlowLoopLimitExceededError)
        if t is not None
    )
    if (loop_exceeded_types and isinstance(e, loop_exceeded_types)) or type(
        e
    ).__name__ in ("WorkflowLoopExceededError", "FlowLoopLimitExceededError"):
        _set_ctx(state, "failure_category", FailureCategory.TASK_LOOP_EXCEEDED.value)
    if (
        getattr(e, "failure_code", None) == "semantic_review_required"
        or type(e).__name__ == "SemanticReviewRequired"
    ):
        _set_ctx(
            state, "failure_category", FailureCategory.SEMANTIC_REVIEW_REQUIRED.value
        )
        _set_ctx(state, "failure_code", "semantic_review_required")
    elif (
        getattr(e, "failure_code", None) == "semantic_stop_requested"
        or type(e).__name__ == "SemanticStopRequested"
    ):
        _set_ctx(
            state, "failure_category", FailureCategory.SEMANTIC_STOP_REQUESTED.value
        )
        _set_ctx(state, "failure_code", "semantic_stop_requested")
    if state.get("account_invalid_detected") or svc._is_invalid_session_error(e):
        _set_ctx(state, "account_invalid_detected", True)
        invalid_message = (
            str(e) or f"账号 {state['account_name']} 登录已失效，请重新登录"
        )
        from backend.services.sign_task_notify import mark_account_invalid

        await mark_account_invalid(
            account_name=state["account_name"],
            task_name=state["task_name"],
            message=invalid_message,
            notify_on_failure=state.get("task_notify_on_failure", True),
        )

    _run_id_tag = f" [run_id={state.get('run_id')}]" if state.get("run_id") else ""

    from backend.services.sign_task_notify import friendly_error_message
    from tg_signer.semantic.security import redact_sensitive_text

    # 原始异常摘要用于失败分类（关键词匹配）与服务日志；
    # 面向面板历史的 error_msg 走友好映射，内部 run_id 不混入用户可见文案
    raw_summary = redact_sensitive_text(safe_exception_summary(e, 300))
    _set_ctx(state, "error_raw", raw_summary)
    error_msg = f"任务执行出错: {friendly_error_message(raw_summary)}"
    _set_ctx(state, "error_msg", error_msg)
    svc.append_active_log(state["task_key"], error_msg)

    _tb = traceback.format_exc()
    _redacted_tb = (
        redact_sensitive_text(_tb) if _tb and _tb != "NoneType: None\n" else ""
    )
    _safe_tb = safe_traceback_preview(_redacted_tb, max_lines=6, max_line_chars=200)
    if _safe_tb:
        for _line in _safe_tb.splitlines():
            svc.append_active_log(state["task_key"], f"  {_line}")

    safe_exc_text = redact_sensitive_text(str(e))
    if _redacted_tb:
        _service_logger.error(
            "任务执行出错%s [%s/%s]: %s\n%s",
            _run_id_tag,
            state["account_name"],
            state["task_name"],
            safe_exc_text,
            _redacted_tb,
        )
    else:
        _service_logger.error(
            "任务执行出错%s [%s/%s]: %s",
            _run_id_tag,
            state["account_name"],
            state["task_name"],
            safe_exc_text,
        )


async def _runner_trigger_chained_task(
    state: TaskExecutionContext | Dict[str, Any],
) -> None:
    """若任务成功且配置了同一账号下的级联任务（next_task_on_success），发起联动执行。
    内置环路循环检测与最大执行深度保护。"""
    signer_context = getattr(state.get("signer"), "context", None)
    business_status = state.get("aggregate_status") or getattr(
        signer_context, "business_status", None
    )
    if business_status in {"partial", "unknown", "failed", "needs_review"}:
        return
    task_cfg = state.get("task_cfg") or {}
    raw_task_cfg = state.get("raw_task_cfg") or {}
    next_task_name = task_cfg.get("next_task_on_success") or raw_task_cfg.get(
        "next_task_on_success"
    )
    if not next_task_name or not isinstance(next_task_name, str):
        return

    next_task_name = next_task_name.strip()
    current_task = str(state.get("task_name") or "").strip()
    if not next_task_name or next_task_name == current_task:
        return

    # 环状死循环检测与深度保护
    visited_chain = list(state.get("visited_chain") or [])
    if current_task and current_task not in visited_chain:
        visited_chain.append(current_task)

    if next_task_name in visited_chain:
        _service_logger.warning(
            "Task chain cycle detected: %s -> %s (path: %s); aborting chain trigger",
            current_task,
            next_task_name,
            " -> ".join(visited_chain + [next_task_name]),
        )
        return

    MAX_CHAIN_DEPTH = 10
    if len(visited_chain) >= MAX_CHAIN_DEPTH:
        _service_logger.warning(
            "Task chain maximum depth (%d) reached at task '%s'; aborting chain trigger",
            MAX_CHAIN_DEPTH,
            current_task,
        )
        return

    account_name = state.get("account_name")
    svc: SignTaskService = state["svc"]

    target_cfg = svc.get_task(next_task_name, account_name=account_name)
    if not target_cfg or not target_cfg.get("enabled", True):
        _service_logger.warning(
            "Task chain: target task '%s' not found or disabled for account '%s'",
            next_task_name,
            account_name,
        )
        return

    delay_val = (
        task_cfg.get("next_task_delay_seconds")
        or raw_task_cfg.get("next_task_delay_seconds")
        or 2.0
    )
    try:
        delay_sec = max(0.01, float(delay_val))
    except (ValueError, TypeError):
        delay_sec = 2.0

    _service_logger.info(
        "Task chain: task '%s' succeeded; triggering next task '%s' for account '%s' in %.1fs (depth=%d)",
        current_task,
        next_task_name,
        account_name,
        delay_sec,
        len(visited_chain),
    )

    next_visited = list(visited_chain)

    async def _run_chained():
        try:
            await asyncio.sleep(delay_sec)
            await svc.start_task_run(
                account_name, next_task_name, visited_chain=next_visited
            )
        except Exception as exc:
            _service_logger.error(
                "Task chain: failed to start chained task '%s' for account '%s': %s",
                next_task_name,
                account_name,
                exc,
            )

    chain_key = svc._task_key(account_name, f"chain-{current_task}-{next_task_name}")
    chained_coro: Optional[asyncio.Task[Any]] = None

    async def _run_chained_wrapper():
        try:
            await _run_chained()
        finally:
            svc._unregister_background_run(chain_key, chained_coro)

    from tg_signer.runtime import get_runtime_context

    supervisor = get_runtime_context().supervisor
    if supervisor.is_closing or svc.is_draining is True:
        _service_logger.info(
            "Task chain skipped during shutdown: '%s' -> '%s' (account=%s)",
            current_task,
            next_task_name,
            account_name,
        )
        return

    chained_coro = supervisor.spawn(
        _run_chained_wrapper(),
        name=f"sign-chain:{account_name}:{current_task}->{next_task_name}",
        group="sign_chains",
        replace_existing=True,
        task_logger=_service_logger,
    )
    svc._register_background_run(chain_key, chained_coro)


async def _runner_record_artifact(state: TaskExecutionContext | Dict[str, Any]) -> None:
    """Persist bounded evidence and expose its id to the history writer."""
    from backend.services.run_artifacts import record_run_artifact
    from tg_signer.semantic.models import config_revision

    signer_context = getattr(state.get("signer"), "context", None)
    raw_config = state.get("raw_task_cfg") or {}
    artifact_id = await asyncio.to_thread(
        record_run_artifact,
        run_id=str(
            state.get("run_id")
            or f"{state.get('account_name', '')}-{state.get('task_name', '')}-{int(time.time() * 1000)}"
        ),
        config_revision=config_revision(raw_config),
        graph_revision=config_revision(raw_config),
        terminal_status=(
            "cancelled"
            if state.get("cancelled")
            else "timeout"
            if state.get("timed_out")
            else state.get("aggregate_status", "not_evaluated")
        ),
        node_outcomes=getattr(signer_context, "flow_trace", [])
        if isinstance(getattr(signer_context, "flow_trace", []), list)
        else [],
        events=getattr(signer_context, "observed_events", [])
        if isinstance(getattr(signer_context, "observed_events", []), list)
        else [],
        receipts=getattr(signer_context, "operation_receipts", [])
        if isinstance(getattr(signer_context, "operation_receipts", []), list)
        else [],
        targets=state.get("targets", []),
    )
    _set_ctx(state, "artifact_id", artifact_id)


async def _runner_finalize(state: TaskExecutionContext | Dict[str, Any]) -> None:
    """统一收尾：更新时间、解析回复、补抓消息、持久化、通知、清理。

    幂等：同一执行上下文只执行一次，避免在持锁收尾与外层 finally 之间重复执行。
    """
    if state.get("finalized"):
        return
    _set_ctx(state, "finalized", True)

    svc: SignTaskService = state["svc"]
    account_name = state["account_name"]
    signer_context = getattr(state.get("signer"), "context", None)
    target_rows = getattr(signer_context, "target_results", None)
    if isinstance(target_rows, list):
        _set_ctx(state, "targets", target_rows)
        _set_ctx(
            state,
            "aggregate_status",
            getattr(signer_context, "aggregate_status", "not_evaluated"),
        )
        _set_ctx(
            state,
            "unknown_side_effects",
            [row for row in target_rows if row.get("business_status") == "unknown"],
        )
    task_key = state["task_key"]
    tg_logger = state.get("tg_logger")
    log_handler = state.get("log_handler")

    # 跳过的执行没有真正操作 Telegram，不应触发账号冷却
    if not state.get("skipped_today"):
        svc.set_account_last_run_end(account_name)
    if state.get("lock_acquired"):
        svc._update_run_phase(
            account_name,
            state["task_name"],
            run_id=state.get("run_id"),
            phase=PHASE_FINALIZING,
            phase_detail="写入执行历史",
        )
    if isinstance(state, TaskExecutionContext):
        # 兼容启动阶段即失败/取消的早退路径：保证终态可达（详见 start_finalizing）
        state.start_finalizing()

    if log_handler is not None and tg_logger is not None:
        tg_logger.removeHandler(log_handler)

    from backend.services.sign_task_backend import current_run_context

    run_token = state.get("run_context_token")
    if run_token is not None:
        try:
            current_run_context.reset(run_token)
        except Exception:
            pass

    final_logs = svc.get_active_log_lines(task_key)
    _set_ctx(state, "final_logs", final_logs)
    _set_ctx(state, "output_str", "\n".join(final_logs))

    try:
        if not state.get("last_reply"):
            await _runner_parse_reply(state)

        signer = state.get("signer")
        if not state.get("last_reply") and signer and hasattr(signer, "context"):
            signer_last_recv = getattr(signer.context, "last_received_text", None)
            if (
                not signer_last_recv
                and state.get("success")
                and not _has_group_reply_chat(state)
            ):
                signer_last_recv = getattr(signer.context, "last_output", None)
            if (
                signer_last_recv
                and isinstance(signer_last_recv, str)
                and signer_last_recv.strip()
            ):
                _recv_text = signer_last_recv.strip()
                # 尽早出现的「等待机器人回复确认超时」是超时汇总文本，不是机器人回复；
                # 关键词重试耗尽时该字段保存的是「最后一次返回」的机器人原文，需保留。
                if (
                    not _recv_text.startswith("等待机器人回复确认超时")
                    or _recv_text.startswith("等待机器人回复确认超时")
                    and "最后一次返回" not in str(state.get("error_raw") or "")
                    and "最后一次返回" not in str(state.get("error_msg") or "")
                    and "此前机器人曾回复" not in _recv_text
                ):
                    _set_ctx(state, "last_reply", _recv_text)

        if state.get("success") and not state.get("skipped_today"):
            await _runner_fetch_target_message(state)
        elif not state.get("last_target_message"):
            combined_err = (
                str(state.get("error_raw") or "")
                + " "
                + str(state.get("error_msg") or "")
            )
            # 仅当确实「无任何回复」时跳过；若日志记录了机器人实际回复
            # （如未匹配/稍后重试/重试耗尽），仍应提取并回传。
            has_bot_reply = any(
                ind in combined_err
                for ind in (
                    "期间收到机器人回复",
                    "此前机器人曾回复",
                    "收到机器人回复",
                    "最后一次返回",
                )
            )
            is_unresponsive = not has_bot_reply and (
                "等待期间未收到机器人的任何回复消息" in combined_err
                or "未收到机器人的任何回复" in combined_err
            )
            if not is_unresponsive:
                from backend.utils.task_logs import extract_last_sent_text

                last_reply_text = str(state.get("last_reply") or "").strip()
                sent_text = extract_last_sent_text(final_logs).strip()
                extracted = extract_last_target_message(final_logs).strip()
                # 日志提取比 last_reply 更贴近本次真实回复（last_reply 可能是
                # 超时汇总或外层异常文本），优先使用提取结果。
                chosen = ""
                for candidate in (extracted, last_reply_text):
                    if not candidate:
                        continue
                    if sent_text and candidate == sent_text:
                        continue
                    if candidate in {
                        "关键词要求重试，已重试 0 次",
                        "等待机器人回复确认超时",
                    }:
                        continue
                    chosen = candidate
                    break
                if chosen:
                    _set_ctx(state, "last_target_message", chosen)

        if not state.get("cancelled") and not state.get("skipped_today"):
            with contextlib.suppress(Exception):
                await _runner_adaptive_reschedule(state)

        # 取消/因当日已成功而跳过的任务不落历史、不通知
        if not state.get("cancelled") and not state.get("skipped_today"):
            try:
                await _runner_record_artifact(state)
            except Exception as exc:
                _service_logger.error(
                    "Failed to persist run artifact before history for task '%s': %s",
                    state.get("task_name"),
                    exc,
                    exc_info=True,
                )
            try:
                await _runner_save_run_info(state)
            except Exception as exc:
                exc_type = "IOError" if type(exc) is OSError else type(exc).__name__
                _set_ctx(
                    state,
                    "persistence_error",
                    {
                        "message": str(exc),
                        "type": exc_type,
                        "timestamp": time.time(),
                    },
                )
                _service_logger.error(
                    "Failed to save run info for task '%s' (account '%s'): %s",
                    state.get("task_name"),
                    state.get("account_name"),
                    exc,
                    exc_info=True,
                )

            try:
                await _runner_send_notifications(state)
            except Exception as exc:
                exc_type = "IOError" if type(exc) is OSError else type(exc).__name__
                _set_ctx(
                    state,
                    "notification_error",
                    {
                        "message": str(exc),
                        "type": exc_type,
                        "timestamp": time.time(),
                    },
                )
                _service_logger.error(
                    "Failed to send notifications for task '%s' (account '%s'): %s",
                    state.get("task_name"),
                    state.get("account_name"),
                    exc,
                    exc_info=True,
                )

            if state.get("success"):
                try:
                    await _runner_trigger_chained_task(state)
                except Exception as chain_err:
                    _service_logger.error(
                        "Task chain trigger failed for '%s': %s",
                        state.get("task_name"),
                        chain_err,
                        exc_info=True,
                    )
    finally:
        svc._active_tasks[task_key] = False

        if not state.get("artifact_id") and not state.get("skipped_today"):
            try:
                await _runner_record_artifact(state)
            except Exception:
                _service_logger.exception("Failed to persist run artifact")
        # 先调度清理再停止客户端：清理注册是同步的，若放在 stop() 之后，
        # stop() 抛出 CancelledError（BaseException）时本次运行的日志将永不回收。
        await _runner_schedule_cleanup(state)
        signer = state.get("signer")
        if signer is not None:
            app = getattr(signer, "app", None)
            if app is not None and getattr(app, "is_connected", False):
                # 客户端由引用计数共享（关键词监听与签到可持有同一连接）：
                # 仅当无人引用时才真正断开，否则会中断正在使用该连接的其它协程。
                # 取不到 key（非 Client 实例的测试替身）时按 0 处理，保持原有清理语义。
                app_key = getattr(app, "key", None) or ""
                if get_client_refcount(app_key) <= 0:
                    # 真正断开前解除 Gateway 借用绑定；若连接仍被监听等其它
                    # 协程引用（refcount>0），保留绑定避免影响共享会话。
                    with contextlib.suppress(Exception):
                        from tg_signer.core.gateway.runtime import (
                            release_gateway_client,
                        )

                        await release_gateway_client(app)
                    with contextlib.suppress(Exception):
                        await app.stop()

        if isinstance(state, TaskExecutionContext):
            state.finish(cancelled=state.cancelled, success=state.success)


# ========== Main orchestrator ==========


async def execute_sign_task(
    svc: "SignTaskService",
    account_name: str,
    task_name: str,
    run_id: Optional[str] = None,
    visited_chain: Optional[List[str]] = None,
    *,
    force: bool = True,
) -> Dict[str, Any]:
    """运行任务并实时捕获日志（In-Process）。

    按阶段拆分为独立 helper，每个阶段可独立单测。

    force=True（默认）表示手动触发，保持原行为；force=False 用于定时/重试
    等非手动路径，会跳过当天已成功执行过的账号。
    """
    from backend.services.sign_task_backend import BackendUserSigner, TaskLogHandler
    from backend.utils.account_locks import get_account_lock
    from backend.utils.names import validate_storage_name

    account_name = validate_storage_name(account_name, field_name="account_name")
    task_name = validate_storage_name(task_name, field_name="task_name")

    try:
        is_running = svc.is_task_running(task_name, account_name, run_id=run_id)
    except TypeError:
        is_running = svc.is_task_running(task_name, account_name)

    if is_running:
        return {
            "success": False,
            "error": "任务已经在运行中",
            "output": "",
            "timed_out": False,
            "failure_category": None,
        }

    # 初始化账号锁（若服务实例已有指定锁则复用，否则从跨服务全局弱引用中获取）
    if (
        hasattr(svc, "_account_locks")
        and svc._account_locks is not None
        and account_name in svc._account_locks
    ):
        raw_lock = svc._account_locks[account_name]
    else:
        raw_lock = get_account_lock(account_name)
        if hasattr(svc, "_account_locks") and svc._account_locks is not None:
            svc._account_locks[account_name] = raw_lock

    from backend.utils.account_locks import AccountLockLease

    account_lock = (
        raw_lock
        if isinstance(raw_lock, AccountLockLease)
        else AccountLockLease(
            lock=raw_lock,
            owner_id=f"{account_name}:{task_name}:{run_id or 'default'}",
        )
    )

    # 定时任务同时触发时排队等待账号锁
    _service_logger.debug("等待获取账号锁 %s...", account_name)
    if run_id:
        _service_logger.info(
            "任务运行 run_id=%s [%s/%s]", run_id, account_name, task_name
        )

    task_key = svc._task_key(account_name, task_name)
    run_key = (account_name, task_name, run_id or "")
    from backend.services.sign_task_backend import current_run_context

    run_token = current_run_context.set(run_key)
    svc._active_tasks[task_key] = True
    svc.init_active_logs(task_key)
    if run_id:
        svc.append_active_log(task_key, f"[run_id={run_id}]")

    ctx = TaskExecutionContext(
        svc=svc,
        account_name=account_name,
        task_name=task_name,
        run_id=run_id,
        task_key=task_key,
        account_lock=account_lock,
        settings=settings,
        BackendUserSigner=BackendUserSigner,
        TaskLogHandler=TaskLogHandler,
        visited_chain=list(visited_chain or []),
        force=force,
    )
    _set_ctx(ctx, "run_context_token", run_token)

    try:
        await _runner_load_config(ctx)
        from tg_signer.runtime.diagnostics import run_trace
        from tg_signer.semantic.models import config_revision

        trace = run_trace.get()
        if trace is not None and ctx.raw_task_cfg is not None:
            # 诊断用配置版本仅接受可序列化的任务定义，不改变旧配置执行路径。
            with contextlib.suppress(TypeError, ValueError):
                run_trace.set(
                    replace(trace, workflow_revision=config_revision(ctx.raw_task_cfg))
                )

        # 非手动触发：当天已成功的账号不再重复签到
        if not ctx.account_invalid_detected:
            await _runner_skip_succeeded_today(ctx)

        if not ctx.account_invalid_detected and not ctx.skipped_today:
            # 记录监听状态
            svc.append_active_log(
                task_key,
                f"消息更新监听: {'开启' if ctx.requires_updates else '关闭'}",
            )
            if ctx.has_keyword_monitor:
                svc.append_active_log(
                    task_key,
                    "关键词监听说明: 该动作由后台常驻监听服务执行；"
                    "本次手动运行只会刷新并展示后台监听状态，不代表监听只运行一次。",
                )

            await _runner_check_account(ctx)

        if (
            not ctx.account_invalid_detected
            and not ctx.skipped_today
            and not ctx.flood_wait_cooling
        ):
            await _runner_refresh_keyword_monitor(ctx)
            await _runner_acquire_lock(ctx)

    except asyncio.CancelledError:
        # 用户取消：不写失败历史、不发失败通知，直接向上传播让调用方置为 CANCELLED
        _set_ctx(ctx, "cancelled", True)
        raise
    except Exception as e:
        await _runner_handle_error(ctx, e)
    finally:
        await _runner_finalize(ctx)

    # Periodic pruning of stale entries to prevent memory growth
    svc._prune_stale_entries()

    # 失败分类（优先用原始异常摘要，error_msg 已做用户友好映射，关键词命中率低）
    if not ctx.success:
        failure_category = (
            ctx.failure_category
            or classify_failure(
                error=ctx.error_raw or ctx.error_msg,
                output=ctx.output_str,
                success=False,
            ).value
        )
        if ctx.timed_out and not ctx.failure_category:
            failure_category = FailureCategory.TIMEOUT.value
        _set_ctx(ctx, "failure_category", failure_category)

    return {
        "success": ctx.success,
        "output": ctx.output_str,
        "error": ctx.error_msg,
        "timed_out": ctx.timed_out,
        # 非手动触发因当日已成功而跳过时为 True；未真正执行时不应计入新历史
        "skipped": ctx.skipped_today,
        "failure_category": ctx.failure_category,
        "workflow_path": ctx.workflow_path,
        "aggregate_status": ctx.aggregate_status,
        "targets": ctx.targets,
        "unknown_side_effects": ctx.unknown_side_effects,
        # 收尾阶段的结构化异常，供调用方写入运行记录便于面板排障
        "persistence_error": ctx.persistence_error,
        "notification_error": ctx.notification_error,
    }


# 兼容旧调用名：部分外部集成按 _runner_loop 引用主编排入口
_runner_loop = execute_sign_task
