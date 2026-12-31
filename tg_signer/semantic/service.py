import asyncio
import logging
import time
from typing import Any, Callable

from tg_signer.context_vars import interactive_debug
from tg_signer.log_utils import safe_text_preview
from tg_signer.semantic.client import JevClient
from tg_signer.semantic.models import Decision, DecisionRequest

logger = logging.getLogger("tg_signer.semantic.service")


class SemanticService:
    def __init__(
        self,
        client: JevClient,
        *,
        max_concurrency: int = 2,
        max_calls_per_run: int = 6,
        max_calls_per_minute: int = 60,
        isolated: bool = False,
        record_callback: Callable[[DecisionRequest, Decision, str], Any] | None = None,
    ):
        self.client = client
        self._isolated = isolated
        self._debug_service: SemanticService | None = None
        self._max_concurrency = max_concurrency
        self.max_calls_per_run = max_calls_per_run
        self.max_calls_per_minute = max_calls_per_minute
        self.record_callback = record_callback
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._run_call_counts: dict[str, int] = {}
        self._minute_window: list[float] = []
        self._decision_engine: Any = None

    def get_decision_engine(self) -> Any:
        """返回绑定当前 JEV 服务的 DecisionEngine 门面（惰性初始化避免循环导入）。"""
        if self._decision_engine is None:
            from tg_signer.decision.engine import DecisionEngine
            from tg_signer.decision.jev_adapter import (
                JEVSemanticEngine,
                SystemOneAdapter,
            )

            self._decision_engine = DecisionEngine(
                jev_engine=JEVSemanticEngine(SystemOneAdapter(service=self))
            )
        return self._decision_engine

    def finish_run(self, run_id: str) -> None:
        self._run_call_counts.pop(run_id, None)

    def _check_rate_limits(self, run_id: str) -> str | None:
        if self.max_calls_per_run > 0:
            count = self._run_call_counts.get(run_id, 0)
            if count >= self.max_calls_per_run:
                return "RUN_BUDGET_EXCEEDED"

        now = time.monotonic()
        if self.max_calls_per_minute > 0:
            self._minute_window = [t for t in self._minute_window if now - t < 60.0]
            if len(self._minute_window) >= self.max_calls_per_minute:
                return "MINUTE_BUDGET_EXCEEDED"

        return None

    def _consume_call(self, run_id: str) -> None:
        if self.max_calls_per_run > 0:
            if len(self._run_call_counts) > 2000:
                keep = list(self._run_call_counts.keys())[-1000:]
                self._run_call_counts = {k: self._run_call_counts[k] for k in keep}
            self._run_call_counts[run_id] = self._run_call_counts.get(run_id, 0) + 1
        if self.max_calls_per_minute > 0:
            self._minute_window.append(time.monotonic())

    async def _evaluate_jev_direct(
        self,
        request: DecisionRequest,
        *,
        deadline: float,
        run_id: str,
    ) -> Decision:
        req_scope = safe_text_preview(getattr(request, "scope", ""), max_chars=160)
        safe_run_id = safe_text_preview(run_id, max_chars=120)
        budget_err = self._check_rate_limits(run_id)
        if budget_err:
            logger.warning(
                "jev_service_rate_limit: reason=%s run_id=%s scope=%s",
                budget_err,
                safe_run_id,
                req_scope,
            )
            decision = Decision(status="budget_exceeded", reason_code=budget_err)
            if self.record_callback:
                try:
                    self.record_callback(request, decision, run_id)
                except Exception:
                    pass
            return decision

        now = time.monotonic()
        if now >= deadline:
            logger.warning(
                "jev_service_rate_limit: reason=DEADLINE_EXCEEDED run_id=%s scope=%s",
                safe_run_id,
                req_scope,
            )
            decision = Decision(
                status="budget_exceeded", reason_code="DEADLINE_EXCEEDED"
            )
            if self.record_callback:
                try:
                    self.record_callback(request, decision, run_id)
                except Exception:
                    pass
            return decision

        self._consume_call(run_id)

        async def query() -> Decision:
            async with self._semaphore:
                return await self.client.query_choice(request, deadline=deadline)

        try:
            decision = await asyncio.wait_for(
                query(), timeout=max(0.0, deadline - time.monotonic())
            )
        except asyncio.TimeoutError:
            decision = Decision(
                status="budget_exceeded", reason_code="DEADLINE_EXCEEDED"
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if interactive_debug.get():
                from tg_signer.core.operation_receipts import UnknownOperationResult

                if isinstance(exc, UnknownOperationResult):
                    raise
            decision = Decision(
                status="invalid", reason_code=f"SERVICE_{type(exc).__name__}"
            )

        if self.record_callback:
            try:
                self.record_callback(request, decision, run_id)
            except Exception:
                pass

        return decision

    async def evaluate(
        self,
        request: DecisionRequest,
        *,
        deadline: float,
        run_id: str,
    ) -> Decision:
        """经由统一 DecisionEngine / DecisionRouter 路由执行语义决策，保持原返回契约不变。"""
        if interactive_debug.get() and not self._isolated:
            if self._debug_service is None:
                self._debug_service = SemanticService(
                    self.client.for_debug(),
                    max_concurrency=self._max_concurrency,
                    max_calls_per_run=self.max_calls_per_run,
                    max_calls_per_minute=self.max_calls_per_minute,
                    isolated=True,
                )
            return await self._debug_service.evaluate(
                request, deadline=deadline, run_id=run_id
            )

        from tg_signer.decision.models import (
            ActionScopePolicy,
            DecisionInput,
            DecisionTier,
        )

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            # 保留既有 DEADLINE_EXCEEDED 精确语义与回调
            return await self._evaluate_jev_direct(
                request, deadline=deadline, run_id=run_id
            )

        engine = self.get_decision_engine()
        inp = DecisionInput(
            kind=request.kind,
            scope=request.scope,
            state=dict(request.state),
            choices=dict(request.choices),
            instructions=request.instructions,
            request_key=request.request_key,
            config_revision=request.config_revision,
            run_id=run_id,
            allowed_tiers=(DecisionTier.L1_JEV, DecisionTier.L3_SAFE_STOP),
            action_policy=ActionScopePolicy(require_manual_on_injection=False),
            allow_cache=False,  # 由既有 JevClient.cache 保持原缓存语义
        )
        outcome = await engine.decide(inp, timeout_seconds=remaining)
        if outcome.raw_decision is not None:
            return outcome.raw_decision
        return Decision(
            status="invalid" if outcome.status != "ok" else "ok",
            selected=outcome.selected,
            probabilities=dict(outcome.probabilities),
            confidence=outcome.confidence,
            reason_code=outcome.reason_code,
        )

    async def close(self) -> None:
        self._run_call_counts.clear()
        self._minute_window.clear()
        if self._debug_service is not None:
            await self._debug_service.close()
        await self.client.close()
