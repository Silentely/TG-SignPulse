import asyncio
import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.services.semantic.config import JevConfigStore
from backend.services.semantic.store import SemanticStore
from tg_signer.decision.engine import DecisionEngine
from tg_signer.decision.jev_adapter import JEVSemanticEngine, SystemOneAdapter
from tg_signer.semantic.breaker import CircuitBreaker
from tg_signer.semantic.cache import JevDecisionCache
from tg_signer.semantic.client import JevClient
from tg_signer.semantic.models import Decision, DecisionRequest, config_revision
from tg_signer.semantic.runtime_port import register_semantic_runtime_provider
from tg_signer.semantic.service import SemanticService

logger = logging.getLogger("backend.services.semantic.runtime")


def scope_key(
    account: str, task: str, chat_id: int, thread_id: int | None, node_id: str
) -> str:
    thread_str = str(thread_id) if thread_id is not None else "0"
    return f"{account}:{task}:{chat_id}:{thread_str}:{node_id}"


class SemanticRuntime:
    def __init__(self, workdir: Path):
        self.workdir = Path(workdir)
        self.config_store = JevConfigStore(self.workdir)
        self.semantic_store = SemanticStore(self.workdir)
        self._breaker = CircuitBreaker()
        self._cache = JevDecisionCache(namespace="gen_0")
        self._service: SemanticService | None = None
        self._decision_engine: DecisionEngine | None = None
        self._generation: int = -1
        self._queue: asyncio.Queue[tuple[DecisionRequest, str, str, float]] = (
            asyncio.Queue(maxsize=100)
        )
        self._workers: list[asyncio.Task] = []
        self._closing_tasks: set[asyncio.Task] = set()
        self._running = False

    def _track_close_service(self, service: SemanticService) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(service.close(), name="semantic-service-close")
        self._closing_tasks.add(task)

        def _on_close_done(done: asyncio.Task[Any]) -> None:
            self._closing_tasks.discard(done)
            if done.cancelled():
                return
            try:
                exc = done.exception()
            except asyncio.CancelledError:
                return
            if exc is not None:
                logger.debug("SemanticService 后台关闭失败: %s", exc)

        task.add_done_callback(_on_close_done)

    def _ensure_service(self) -> SemanticService | None:
        cfg = self.config_store.load()
        if not cfg.enabled or not cfg.api_key:
            if self._service is not None:
                self._track_close_service(self._service)
                self._service = None
                self._decision_engine = None
            return None

        if self._service is None or self._generation != cfg.generation:
            if self._service is not None:
                self._track_close_service(self._service)
            # 配置代际切换时新建缓存命名空间与熔断器，隔离旧错误与旧缓存
            self._cache = JevDecisionCache(namespace=f"gen_{cfg.generation}")
            self._breaker = CircuitBreaker()
            client = JevClient(
                api_key=cfg.api_key,
                base_url=cfg.base_url,
                model=cfg.model,
                timeout=cfg.timeout_seconds,
                breaker=self._breaker,
                cache=self._cache,
                is_saved_key=True,
            )
            self._service = SemanticService(
                client,
                max_concurrency=cfg.max_concurrency,
                max_calls_per_run=cfg.max_calls_per_run,
                max_calls_per_minute=cfg.max_calls_per_minute,
            )
            self._decision_engine = DecisionEngine(
                jev_engine=JEVSemanticEngine(SystemOneAdapter(service=self._service))
            )
            self._service._decision_engine = self._decision_engine
            self._generation = cfg.generation
        return self._service

    @property
    def service(self) -> SemanticService | None:
        return self._ensure_service()

    @property
    def decision_engine(self) -> DecisionEngine:
        """暴露统一 DecisionEngine 门面（无可用 JEV 时仍可用于 L0/L2/L3 路由）。"""
        self._ensure_service()
        if self._decision_engine is None:
            self._decision_engine = DecisionEngine()
        return self._decision_engine

    def get_stats(self) -> dict[str, Any]:
        if (
            self._service is not None
            and getattr(self._service, "client", None) is not None
        ):
            return self._service.client.get_stats()
        return {
            "total_calls": 0,
            "success_calls": 0,
            "failed_calls": 0,
            "escalate_calls": 0,
            "cache_hits": 0,
            "cache_misses": 0,
            "cache_hit_rate": 0.0,
            "breaker": self._breaker.snapshot(),
            "cache": self._cache.stats(),
        }

    def record_observation(
        self,
        request: DecisionRequest,
        decision: Decision,
        *,
        rule_result: str = "",
        run_id: str = "",
        button_replay: list[dict[str, Any]] | None = None,
        accepted_button: bool = False,
    ) -> None:
        now_ts = time.time()
        now_iso = datetime.now(timezone.utc).isoformat()
        reason_code = decision.reason_code
        if not reason_code and rule_result == "unmatched":
            reason_code = "rule_unmatched"
        elif not reason_code:
            reason_code = "ok" if decision.status == "ok" else "unknown"

        row = {
            "scope": request.scope,
            "run_id": run_id,
            "kind": request.kind,
            "request_key": request.request_key,
            "config_revision": request.config_revision,
            "model": decision.model,
            "selected": decision.selected,
            "probabilities": decision.probabilities,
            "confidence": decision.confidence,
            "accepted": decision.status == "ok",
            "reason_code": reason_code,
            "elapsed_ms": decision.elapsed_ms,
            "input_tokens": decision.input_tokens,
            "rule_result": rule_result,
            "created_at": now_ts,
            "observed_at": now_iso,
            "state": request.state,
        }
        replay_enabled = bool(button_replay) and self.config_store.load().drift_enabled
        if replay_enabled:
            row["button_replay"] = button_replay
        self.semantic_store.append(row)
        if replay_enabled and accepted_button:
            from backend.services.semantic.button_replay import (
                propose_button_replacement,
                read_task_for_replay,
            )
            from backend.services.sign_tasks import get_sign_task_service

            selected = next(
                (
                    button["text"]
                    for button in button_replay or ()
                    if button["ref"] == decision.selected and button["selectable"]
                ),
                None,
            )
            if not selected:
                return
            try:
                account, task, _ = request.scope.split(":", 2)
                config = read_task_for_replay(get_sign_task_service(), account, task)
                suggestion = propose_button_replacement(
                    config,
                    scope=request.scope,
                    revision=request.config_revision,
                    old=request.state["target"],
                    new=selected,
                )
                if suggestion:
                    self.semantic_store.save_suggestion(
                        {**suggestion, "confidence": decision.confidence}
                    )
            except (
                FileNotFoundError,
                OSError,
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
            ):
                logger.debug("当前 JEV 按钮观测无法定位当前版本的任务动作")

    def is_current(
        self,
        *,
        account_name: str,
        task_name: str,
        revision: str,
        generation: int,
    ) -> bool:
        cfg = self.config_store.load()
        if cfg.generation != generation:
            return False
        from backend.services.sign_tasks import SignTaskService

        task_svc = SignTaskService()
        task = task_svc.get_task(task_name, account_name=account_name)
        if not task:
            return False
        task_dict = task.dict() if hasattr(task, "dict") else dict(task)
        current_rev = config_revision(task_dict)
        return current_rev == revision

    def enqueue_observation(
        self,
        request: DecisionRequest,
        *,
        rule_result: str,
        run_id: str,
        deadline: float,
    ) -> bool:
        if self._queue.full():
            logger.warning(
                "SemanticRuntime observation queue is full (%d), dropping observation for scope=%s",
                self._queue.maxsize,
                request.scope,
            )
            return False
        try:
            self._queue.put_nowait((request, rule_result, run_id, deadline))
            return True
        except asyncio.QueueFull:
            logger.warning(
                "SemanticRuntime observation queue full on put_nowait, dropping observation for scope=%s",
                request.scope,
            )
            return False

    async def _worker_loop(self) -> None:
        while self._running:
            try:
                item = await self._queue.get()
            except asyncio.CancelledError:
                break
            try:
                request, rule_result, run_id, deadline = item
                svc = self.service
                if svc:
                    decision = await svc.evaluate(
                        request, deadline=deadline, run_id=run_id
                    )
                else:
                    decision = Decision(
                        status="disabled", reason_code="SERVICE_DISABLED"
                    )
                self.record_observation(
                    request, decision, rule_result=rule_result, run_id=run_id
                )
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(
                    "Error processing semantic observation: %s (scope=%s, request_key=%s)",
                    e,
                    getattr(item[0], "scope", "unknown"),
                    getattr(item[0], "request_key", "unknown"),
                    exc_info=True,
                )
            finally:
                self._queue.task_done()

    def start_workers(self, num_workers: int = 2) -> None:
        if self._running:
            return
        self._running = True
        for idx in range(num_workers):
            self._workers.append(
                asyncio.create_task(self._worker_loop(), name=f"semantic-worker-{idx}")
            )

    async def close(self) -> None:
        self._running = False
        workers = list(self._workers)
        self._workers.clear()
        for w in workers:
            if not w.done():
                w.cancel()
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)
        while self._closing_tasks:
            pending_closes = list(self._closing_tasks)
            self._closing_tasks.clear()
            await asyncio.gather(*pending_closes, return_exceptions=True)
        if self._service:
            svc = self._service
            self._service = None
            await svc.close()


_GLOBAL_RUNTIME: SemanticRuntime | None = None
_RUNTIMES_BY_WORKDIR: dict[Path, SemanticRuntime] = {}
_RUNTIME_REGISTRY_LOCK = threading.RLock()


def get_semantic_runtime(workdir: Path | None = None) -> SemanticRuntime:
    global _GLOBAL_RUNTIME
    if workdir is None:
        from backend.core.config import get_settings

        workdir = get_settings().resolve_workdir()
    resolved_workdir = Path(workdir).expanduser().resolve()
    with _RUNTIME_REGISTRY_LOCK:
        runtime = _RUNTIMES_BY_WORKDIR.get(resolved_workdir)
        if runtime is None:
            runtime = SemanticRuntime(resolved_workdir)
            _RUNTIMES_BY_WORKDIR[resolved_workdir] = runtime
        # Keep the active runtime aligned with the same workdir used by config and task services.
        _GLOBAL_RUNTIME = runtime
        return runtime


def get_active_semantic_runtime() -> SemanticRuntime | None:
    return _GLOBAL_RUNTIME


async def close_all_semantic_runtimes() -> None:
    """停机时排空并关闭所有已创建的 SemanticRuntime 实例。"""
    with _RUNTIME_REGISTRY_LOCK:
        runtimes = list(_RUNTIMES_BY_WORKDIR.values())
        if _GLOBAL_RUNTIME is not None and _GLOBAL_RUNTIME not in runtimes:
            runtimes.append(_GLOBAL_RUNTIME)
    for runtime in runtimes:
        try:
            await runtime.close()
        except Exception:
            logger.debug("关闭 SemanticRuntime 失败", exc_info=True)


# 自动向 tg_signer 核心层注册当前适配器实现，保障单向依赖
register_semantic_runtime_provider(get_semantic_runtime)
