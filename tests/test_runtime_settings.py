"""运行时设置解析单元测试。"""

from __future__ import annotations

from unittest.mock import patch

from backend.services.runtime_settings import (
    get_execution_timeout,
    get_sign_interval_seconds,
    resolve_int_setting,
)


def test_resolve_prefers_global_over_env(monkeypatch):
    monkeypatch.setenv("SIGN_TASK_EXECUTION_TIMEOUT", "999")
    assert (
        resolve_int_setting(
            {"sign_task_execution_timeout": 120},
            "sign_task_execution_timeout",
            "SIGN_TASK_EXECUTION_TIMEOUT",
            300,
            min_v=30,
            max_v=3600,
        )
        == 120
    )


def test_resolve_falls_back_to_env(monkeypatch):
    monkeypatch.setenv("SIGN_TASK_EXECUTION_TIMEOUT", "180")
    assert (
        resolve_int_setting(
            {},
            "sign_task_execution_timeout",
            "SIGN_TASK_EXECUTION_TIMEOUT",
            300,
        )
        == 180
    )


def test_resolve_clamps_minmax():
    assert (
        resolve_int_setting(
            {"sign_task_execution_timeout": 5},
            "sign_task_execution_timeout",
            "SIGN_TASK_EXECUTION_TIMEOUT",
            300,
            min_v=30,
            max_v=3600,
        )
        == 30
    )


def test_get_execution_timeout_default(monkeypatch):
    monkeypatch.delenv("SIGN_TASK_EXECUTION_TIMEOUT", raising=False)
    with patch(
        "backend.services.runtime_settings._global_settings",
        return_value={},
    ):
        assert get_execution_timeout() == 300


def test_get_execution_timeout_reads_global(monkeypatch):
    monkeypatch.delenv("SIGN_TASK_EXECUTION_TIMEOUT", raising=False)
    with patch(
        "backend.services.runtime_settings._global_settings",
        return_value={"sign_task_execution_timeout": 321},
    ):
        assert get_execution_timeout() == 321


def test_sign_interval_none_when_empty():
    with patch(
        "backend.services.runtime_settings._global_settings",
        return_value={"sign_interval": None},
    ):
        assert get_sign_interval_seconds() is None


def test_resolve_invalid_raw_falls_back_to_default():
    assert (
        resolve_int_setting(
            {"sign_task_execution_timeout": "not-a-number"},
            "sign_task_execution_timeout",
            "SIGN_TASK_EXECUTION_TIMEOUT",
            300,
        )
        == 300
    )


def test_sign_interval_clamped():
    with patch(
        "backend.services.runtime_settings._global_settings",
        return_value={"sign_interval": 99999},
    ):
        assert get_sign_interval_seconds() == 3600


def test_dead_reply_getters_removed_from_backend_runtime_settings():
    from backend.services import runtime_settings

    for dead_name in (
        "get_reply_timeout",
        "get_retry_interval",
        "get_retry_max_attempts",
        "get_retry_keywords",
    ):
        assert not hasattr(runtime_settings, dead_name)


def test_persistence_repositories_share_utc_now_helper():
    from datetime import timezone

    from backend.infrastructure.persistence import (
        execution_repositories,
        outbox_repository,
        queue_repositories,
        repositories,
    )
    from backend.infrastructure.persistence.time_utils import utc_now

    for mod in (
        repositories,
        queue_repositories,
        execution_repositories,
        outbox_repository,
    ):
        assert mod._utc_now is utc_now
    now = utc_now()
    assert now.tzinfo == timezone.utc
