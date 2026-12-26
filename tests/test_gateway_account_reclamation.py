"""RT-7 回归测试：账号删除/改名后回收 Gateway Actor、PeerResolver 与 RateLimitManager 状态。"""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from backend.core.config import get_settings
from backend.services import account_lifecycle as lifecycle
from backend.services.telegram.accounts import TelegramAccountsMixin
from backend.utils.tg_session import _account_store_cache, set_account_profile
from tg_signer.core.gateway.kurigram_adapter import AccountClientSpec
from tg_signer.core.gateway.rate_limit import AccountRateBudget
from tg_signer.core.gateway.runtime import (
    get_gateway_runtime,
    invalidate_gateway_account,
    reset_gateway_runtime_for_tests,
)


@pytest.fixture(autouse=True)
def _clean_gateway_runtime():
    reset_gateway_runtime_for_tests()
    yield
    reset_gateway_runtime_for_tests()


async def _seed_gateway_state(account_name: str):
    rt = get_gateway_runtime()
    gw = rt.gateway
    spec_file = AccountClientSpec(account_name=account_name, in_memory=False)
    spec_mem = AccountClientSpec(account_name=account_name, in_memory=True)
    await gw.sessions.get_actor(spec_file, invalidate_client_cache=False)
    await gw.sessions.get_actor(spec_mem, invalidate_client_cache=False)
    await gw.peer_resolver.resolve(
        account_name, "@target_bot", lambda ref: _async_val({"id": 1001, "ref": ref})
    )
    gw.rate_limiter.set_account_budget(
        account_name, AccountRateBudget(max_gateway_retries=2)
    )
    gw.rate_limiter.record_flood_wait(account_name, 120.0)
    return rt


async def _async_val(val):
    return val


@pytest.mark.asyncio
async def test_gateway_runtime_invalidate_account_cleans_all_registries_and_keeps_others():
    rt = await _seed_gateway_state("alice")
    await _seed_gateway_state("bob")

    gw = rt.gateway
    assert any(k.startswith("alice::") for k in gw.sessions._actors)
    assert any(k[0] == "alice" for k in gw.peer_resolver._cache)
    assert "alice" in gw.rate_limiter._cooldown_until
    assert "alice" in gw.rate_limiter._account_budgets
    assert "alice" in gw.rate_limiter._stats

    removed = await invalidate_gateway_account("alice")
    assert removed == 2

    # alice 全部清空
    assert not any(k.startswith("alice::") for k in gw.sessions._actors)
    assert not any(k[0] == "alice" for k in gw.peer_resolver._cache)
    assert "alice" not in gw.rate_limiter._cooldown_until
    assert "alice" not in gw.rate_limiter._account_budgets
    assert "alice" not in gw.rate_limiter._stats

    # bob 完整保留
    assert any(k.startswith("bob::") for k in gw.sessions._actors)
    assert any(k[0] == "bob" for k in gw.peer_resolver._cache)
    assert "bob" in gw.rate_limiter._cooldown_until
    assert "bob" in gw.rate_limiter._account_budgets
    assert "bob" in gw.rate_limiter._stats


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["delete", "rename"])
async def test_account_lifecycle_apply_reclaims_old_account_gateway_state(
    operation, tmp_path, monkeypatch
):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    _account_store_cache.clear()
    try:
        session = tmp_path / "sessions"
        session.mkdir()
        (session / "alice.session").write_bytes(b"fake")
        signs = tmp_path / "signs"
        task = signs / "alice" / "daily"
        task.mkdir(parents=True)
        (task / "config.json").write_text(
            json.dumps(
                {
                    "account_name": "alice",
                    "account_names": ["alice"],
                    "execution_mode": "listen",
                }
            ),
            encoding="utf-8",
        )
        history = tmp_path / "history"
        history.mkdir()
        (history / "alice__daily.json").write_text(
            '[{"account_name":"alice"}]', encoding="utf-8"
        )
        set_account_profile("alice", remark="keep")
        telegram = SimpleNamespace(
            session_dir=session,
            _accounts_cache=[{"name": "alice"}],
            _rename_pending_login_records=lambda *a: None,
        )
        telegram.invalidate_accounts_cache = MagicMock(
            side_effect=lambda: setattr(telegram, "_accounts_cache", None)
        )
        tasks = SimpleNamespace(
            signs_dir=signs,
            run_history_dir=history,
            _active_tasks={},
            _background_run_tasks={},
            _run_statuses={},
            _refresh_tasks_cache_after_write=lambda: None,
        )
        monitor = SimpleNamespace(
            _rules=[], stop=AsyncMock(), restart_from_tasks=AsyncMock()
        )
        monkeypatch.setattr(
            lifecycle, "_services", lambda: (telegram, tasks, monitor, None)
        )
        monkeypatch.setattr("tg_signer.core.close_client_by_name", AsyncMock())
        monkeypatch.setattr(lifecycle, "_sync_runtime", AsyncMock())

        rt = await _seed_gateway_state("alice")
        await _seed_gateway_state("bob")

        plan = await lifecycle.build_account_change_plan(
            "alice",
            operation,
            new_name="alice_new" if operation == "rename" else None,
        )
        result = await lifecycle.apply_account_change_plan(plan)
        assert result["success"] is True

        gw = rt.gateway
        assert not any(k.startswith("alice::") for k in gw.sessions._actors)
        assert not any(k[0] == "alice" for k in gw.peer_resolver._cache)
        assert "alice" not in gw.rate_limiter._cooldown_until
        assert "alice" not in gw.rate_limiter._account_budgets
        assert "alice" not in gw.rate_limiter._stats
        assert any(k.startswith("bob::") for k in gw.sessions._actors)
    finally:
        get_settings.cache_clear()
        _account_store_cache.clear()


@pytest.mark.asyncio
async def test_telegram_service_delete_account_reclaims_gateway_and_tolerates_failure(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    _account_store_cache.clear()
    try:
        session = tmp_path / "sessions"
        session.mkdir()
        (session / "alice.session").write_bytes(b"fake")
        (session / "charlie.session").write_bytes(b"fake")

        class _DummyTelegram(TelegramAccountsMixin):
            def __init__(self, session_dir):
                self.session_dir = session_dir
                self._accounts_cache = None

            @staticmethod
            def _normalize_account_name(name: str) -> str:
                return name.strip()

        svc = _DummyTelegram(session)
        monkeypatch.setattr("tg_signer.core.close_client_by_name", AsyncMock())

        rt = await _seed_gateway_state("alice")
        deleted = await svc._delete_account_unlocked("alice")
        assert deleted is True

        gw = rt.gateway
        assert not any(k.startswith("alice::") for k in gw.sessions._actors)
        assert not any(k[0] == "alice" for k in gw.peer_resolver._cache)
        assert "alice" not in gw.rate_limiter._cooldown_until
        assert "alice" not in gw.rate_limiter._stats

        # 回收失败仅记 warning，不阻断删除
        monkeypatch.setattr(
            "tg_signer.core.gateway.runtime.invalidate_gateway_account",
            AsyncMock(side_effect=RuntimeError("boom")),
        )
        with caplog.at_level(logging.WARNING):
            deleted2 = await svc._delete_account_unlocked("charlie")
        assert deleted2 is True
        assert any(
            "Gateway 账号运行态回收失败" in rec.getMessage() for rec in caplog.records
        )
    finally:
        get_settings.cache_clear()
        _account_store_cache.clear()
