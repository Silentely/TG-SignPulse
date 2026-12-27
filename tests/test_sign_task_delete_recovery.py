"""PERS-6 回归测试：删除单向不变式（墓碑先于 rmtree）、删除意图重放与诊断告警。"""

from __future__ import annotations

import json
import logging
import os
import shutil
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.services.persistence_diagnostics import (
    reset_persistence_diagnostics,
    task_deletion_diagnostics_snapshot,
)
from backend.services.sign_tasks import SignTaskService
from backend.utils.atomic_io import write_json_atomic


def _make_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SignTaskService:
    workdir = tmp_path / "workdir"
    workdir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        "backend.core.config.Settings.resolve_workdir",
        lambda self: workdir,
    )
    svc = SignTaskService()
    svc.signs_dir = workdir / "signs"
    svc.signs_dir.mkdir(parents=True, exist_ok=True)
    return svc


def _write_task_config(
    signs_dir: Path,
    account: str,
    task_name: str,
    *,
    account_names: list[str] | None = None,
    task_group_id: str = "",
) -> Path:
    cfg_path = signs_dir / account / task_name / "config.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "name": task_name,
        "account_name": account,
        "account_names": account_names if account_names is not None else [account],
        "sign_at": "0 8 * * *",
        "chats": [{"chat_id": 1001, "actions": [{"action": 1, "text": "/sign"}]}],
        "enabled": True,
    }
    if task_group_id:
        payload["task_group_id"] = task_group_id
    write_json_atomic(cfg_path, payload)
    return cfg_path


@pytest.fixture(autouse=True)
def _clean_diag():
    reset_persistence_diagnostics()
    yield
    reset_persistence_diagnostics()


@pytest.mark.parametrize("failure", ["unlink", "mirror", "queue", "tombstone"])
def test_pending_delete_blocks_name_reuse_until_replayed(
    tmp_path, memory_session_local, monkeypatch, failure
):
    from backend.infrastructure.persistence import get_persistence_bridge
    from backend.infrastructure.persistence.repositories import (
        WildcardTombstoneRepository,
    )
    from backend.services import execution_queue_runtime
    from backend.services.sign_task_crud import TaskAlreadyExists

    svc = _make_service(tmp_path, monkeypatch)
    config = _write_task_config(svc.signs_dir, "acc", "daily")
    monkeypatch.setattr("backend.scheduler.remove_sign_task_job", lambda a, t: None)
    monkeypatch.setattr("backend.scheduler.has_sign_task_job", lambda a, t: False)
    intent = svc.signs_dir / ".task-deletions" / "daily.json"

    def unavailable(*args, **kwargs):
        raise RuntimeError("database offline")

    with monkeypatch.context() as broken:
        if failure == "unlink":
            unlink = Path.unlink

            def fail_unlink(path, *args, **kwargs):
                if path == intent:
                    raise PermissionError("read-only")
                return unlink(path, *args, **kwargs)

            broken.setattr(Path, "unlink", fail_unlink)
        elif failure == "mirror":
            broken.setattr(
                get_persistence_bridge(), "_run_with_table_ensure", unavailable
            )
        elif failure == "queue":
            broken.setattr(execution_queue_runtime, "get_execution_queue", unavailable)
        else:
            broken.setattr(WildcardTombstoneRepository, "record_removed", unavailable)
        assert not svc.delete_task("daily", account_name="acc")
        assert intent.exists()
        assert config.exists() == (failure == "tombstone")
        with pytest.raises(TaskAlreadyExists):
            svc.create_task(
                task_name="daily", account_name="acc", sign_at="08:00", chats=[]
            )
        assert config.exists() == (failure == "tombstone")
    assert svc.replay_pending_task_deletions()["succeeded"] == 1
    assert not intent.exists()
    assert not config.exists()


class TestDeletionUnidirectionalInvariant:
    def test_tombstone_and_intent_written_before_rmtree(
        self, tmp_path: Path, memory_session_local, monkeypatch: pytest.MonkeyPatch
    ):
        """单向不变式：rmtree 执行瞬间，删除意图文件与 DB 墓碑都必须已落盘。"""
        svc = _make_service(tmp_path, monkeypatch)
        _write_task_config(
            svc.signs_dir, "acc_a", "wild_task", account_names=["*"], task_group_id="g1"
        )
        _write_task_config(
            svc.signs_dir, "acc_b", "wild_task", account_names=["*"], task_group_id="g1"
        )
        monkeypatch.setattr("backend.scheduler.remove_sign_task_job", lambda a, t: None)
        monkeypatch.setattr("backend.scheduler.has_sign_task_job", lambda a, t: False)

        events: list[str] = []
        observed_at_rmtree: dict[str, object] = {}

        orig_record = svc.record_wildcard_removed
        orig_rmtree = shutil.rmtree

        def spy_record(account_name, task_name, **kwargs):
            events.append(f"tombstone:{account_name}")
            return orig_record(account_name, task_name, **kwargs)

        def spy_rmtree(path, *args, **kwargs):
            p = Path(path)
            account_name = p.parent.name
            events.append(f"rmtree:{account_name}")
            intent_file = svc.signs_dir / ".task-deletions" / "wild_task.json"
            observed_at_rmtree[account_name] = {
                "intent_exists": intent_file.exists(),
                "tombstone_exists": svc.is_wildcard_removed(account_name, "wild_task"),
                "intent_mode": stat.S_IMODE(intent_file.stat().st_mode)
                if intent_file.exists() and os.name == "posix"
                else None,
                "dir_mode": stat.S_IMODE(intent_file.parent.stat().st_mode)
                if intent_file.parent.exists() and os.name == "posix"
                else None,
            }
            return orig_rmtree(path, *args, **kwargs)

        monkeypatch.setattr(svc, "record_wildcard_removed", spy_record)
        monkeypatch.setattr("backend.services.sign_task_crud.shutil.rmtree", spy_rmtree)

        ok = svc.delete_task("wild_task", account_name="acc_a")
        assert ok is True

        # 每个账号均必须先 tombstone 再 rmtree
        for acc in ("acc_a", "acc_b"):
            assert events.index(f"tombstone:{acc}") < events.index(f"rmtree:{acc}")
            assert observed_at_rmtree[acc]["intent_exists"] is True
            assert observed_at_rmtree[acc]["tombstone_exists"] is True
            if os.name == "posix":
                assert observed_at_rmtree[acc]["intent_mode"] == 0o600
                assert observed_at_rmtree[acc]["dir_mode"] == 0o700

        # 全部收敛后意图文件已清除
        assert not (svc.signs_dir / ".task-deletions" / "wild_task.json").exists()

    def test_crash_after_rmtree_does_not_resurrect_and_replay_converges(
        self, tmp_path: Path, memory_session_local, monkeypatch: pytest.MonkeyPatch
    ):
        """rmtree 后异常中断 → 意图保留 → 通配展开不复活已删账号 → replay 收敛且幂等。"""
        svc = _make_service(tmp_path, monkeypatch)
        _write_task_config(
            svc.signs_dir, "acc_a", "daily", account_names=["acc_a"], task_group_id="g1"
        )
        # 兄弟账号保留通配标记 "*"，但属于独立组（模拟存活兄弟配置）
        _write_task_config(
            svc.signs_dir,
            "acc_b",
            "daily",
            account_names=["*", "acc_b"],
            task_group_id="g2",
        )
        monkeypatch.setattr(
            "backend.services.sign_tasks.list_account_names",
            lambda: ["acc_a", "acc_b"],
        )

        removed_jobs: list[tuple[str, str]] = []
        fail_job_remove = {"active": True}

        def flaky_remove_job(acc: str, task: str) -> None:
            if fail_job_remove["active"]:
                raise RuntimeError("simulated crash after rmtree")
            removed_jobs.append((acc, task))

        monkeypatch.setattr("backend.scheduler.remove_sign_task_job", flaky_remove_job)
        monkeypatch.setattr("backend.scheduler.has_sign_task_job", lambda a, t: False)

        # 1. 首次删除在 rmtree 之后失败
        ok = svc.delete_task("daily", account_name="acc_a")
        assert ok is False

        intent_file = svc.signs_dir / ".task-deletions" / "daily.json"
        assert intent_file.exists()
        assert svc.is_wildcard_removed("acc_a", "daily") is True
        assert not (svc.signs_dir / "acc_a" / "daily").exists()

        # 2. 即使兄弟仍含 "*" 且存在未收敛意图，通配展开不得复活 acc_a
        fail_job_remove["active"] = False
        svc._expand_wildcard_tasks()
        assert not (svc.signs_dir / "acc_a" / "daily" / "config.json").exists()
        # 通配展开前已自动重放收敛：意图清除、兄弟 "*" 已剥离、调度已清理
        assert not intent_file.exists()
        assert ("acc_a", "daily") in removed_jobs
        sibling_cfg = json.loads(
            (svc.signs_dir / "acc_b" / "daily" / "config.json").read_text(
                encoding="utf-8"
            )
        )
        assert "*" not in sibling_cfg["account_names"]
        assert sibling_cfg["account_names"] == ["acc_b"]

        # 3. 再次重放幂等
        second = svc.replay_pending_task_deletions()
        assert second == {"found": 0, "replayed": 0, "succeeded": 0, "failed": 0}

    def test_crash_after_intent_before_tombstone_skips_rmtree_and_replays(
        self, tmp_path: Path, memory_session_local, monkeypatch: pytest.MonkeyPatch
    ):
        """意图写入后、墓碑落盘前失败：绝不执行 rmtree；故障恢复后重放可完全收敛。"""
        svc = _make_service(tmp_path, monkeypatch)
        _write_task_config(
            svc.signs_dir, "acc_a", "early_crash", account_names=["acc_a"]
        )
        monkeypatch.setattr("backend.scheduler.remove_sign_task_job", lambda a, t: None)
        monkeypatch.setattr("backend.scheduler.has_sign_task_job", lambda a, t: False)

        orig_record = svc.record_wildcard_removed
        fail_tombstone = {"active": True}

        def flaky_record(account_name, task_name, **kwargs):
            if fail_tombstone["active"]:
                raise RuntimeError("db unavailable before tombstone")
            return orig_record(account_name, task_name, **kwargs)

        monkeypatch.setattr(svc, "record_wildcard_removed", flaky_record)

        ok = svc.delete_task("early_crash", account_name="acc_a")
        assert ok is False
        # 墓碑未成功落盘，目录必须保持未被 rmtree
        assert (svc.signs_dir / "acc_a" / "early_crash" / "config.json").exists()
        intent_file = svc.signs_dir / ".task-deletions" / "early_crash.json"
        assert intent_file.exists()

        # 恢复后重放收敛
        fail_tombstone["active"] = False
        summary = svc.replay_pending_task_deletions()
        assert summary == {"found": 1, "replayed": 1, "succeeded": 1, "failed": 0}
        assert svc.is_wildcard_removed("acc_a", "early_crash") is True
        assert not (svc.signs_dir / "acc_a" / "early_crash").exists()
        assert not intent_file.exists()


class TestDeletionFailureObservabilityAndDiagnostics:
    def test_sibling_strip_failure_retains_intent_and_records_counter(
        self,
        tmp_path: Path,
        memory_session_local,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ):
        """兄弟配置剥离 "*" 失败 → 返回 False、保留意图、记录 warning + 计数 → 重放收敛。"""
        svc = _make_service(tmp_path, monkeypatch)
        _write_task_config(
            svc.signs_dir,
            "acc_a",
            "strip_t",
            account_names=["acc_a"],
            task_group_id="g1",
        )
        _write_task_config(
            svc.signs_dir,
            "acc_b",
            "strip_t",
            account_names=["*", "acc_b"],
            task_group_id="g2",
        )
        monkeypatch.setattr("backend.scheduler.remove_sign_task_job", lambda a, t: None)
        monkeypatch.setattr("backend.scheduler.has_sign_task_job", lambda a, t: False)

        from backend.services import sign_task_crud as crud_mod

        orig_write = crud_mod.write_json_atomic
        fail_sibling = {"active": True}

        def flaky_write(path, data):
            if fail_sibling["active"] and Path(path).parent.parent.name == "acc_b":
                raise OSError("disk full on sibling strip")
            return orig_write(path, data)

        monkeypatch.setattr(crud_mod, "write_json_atomic", flaky_write)

        with caplog.at_level(logging.WARNING, logger="backend.sign_task_crud"):
            ok = svc.delete_task("strip_t", account_name="acc_a")

        assert ok is False
        assert (svc.signs_dir / ".task-deletions" / "strip_t.json").exists()
        snap = task_deletion_diagnostics_snapshot()
        assert snap["sibling_strip_failures"] == 1
        assert any("通配标记失败" in rec.getMessage() for rec in caplog.records)

        # 故障解除后重放成功
        fail_sibling["active"] = False
        summary = svc.replay_pending_task_deletions()
        assert summary == {"found": 1, "replayed": 1, "succeeded": 1, "failed": 0}
        assert not (svc.signs_dir / ".task-deletions" / "strip_t.json").exists()
        sibling_cfg = json.loads(
            (svc.signs_dir / "acc_b" / "strip_t" / "config.json").read_text(
                encoding="utf-8"
            )
        )
        assert sibling_cfg["account_names"] == ["acc_b"]
        snap2 = task_deletion_diagnostics_snapshot()
        assert snap2["replay_runs"] == 1
        assert snap2["replay_succeeded"] == 1
        assert snap2["replay_failed"] == 0
        assert snap2["last_replay_at"] is not None

    def test_verify_failure_warns_counts_and_diagnostics_redacts_task_names(
        self,
        tmp_path: Path,
        memory_session_local,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ):
        """后置校验失败产生 warning + 诊断计数，runtime-diagnostics 不泄露任务名或账号名。"""
        svc = _make_service(tmp_path, monkeypatch)
        secret_acc = "secret_acc_9911"
        secret_task = "secret_task_9911"
        _write_task_config(
            svc.signs_dir, secret_acc, secret_task, account_names=[secret_acc]
        )
        monkeypatch.setattr("backend.scheduler.remove_sign_task_job", lambda a, t: None)
        monkeypatch.setattr("backend.scheduler.has_sign_task_job", lambda a, t: True)

        with caplog.at_level(logging.WARNING, logger="backend.sign_task_crud"):
            ok = svc.delete_task(secret_task, account_name=secret_acc)

        assert ok is False
        assert (svc.signs_dir / ".task-deletions" / f"{secret_task}.json").exists()
        assert any("删除后置条件失败" in rec.getMessage() for rec in caplog.records)

        from backend.services.ops_diagnostics import get_runtime_diagnostics

        diag = get_runtime_diagnostics(lifecycle=None, telemetry=None)
        assert "task_deletions" in diag
        assert diag["task_deletions"]["verify_failures"] == 1
        serialized = json.dumps(diag, ensure_ascii=False)
        assert secret_acc not in serialized
        assert secret_task not in serialized


class TestStartupDeletionReplayHook:
    def test_startup_replay_switch(self, monkeypatch: pytest.MonkeyPatch):
        from backend import main as main_mod

        monkeypatch.delenv("APP_TASK_DELETION_STARTUP_REPLAY", raising=False)
        assert main_mod._is_startup_task_deletion_replay_enabled() is True
        for raw in ("0", "false", "FALSE", "no", "off"):
            monkeypatch.setenv("APP_TASK_DELETION_STARTUP_REPLAY", raw)
            assert main_mod._is_startup_task_deletion_replay_enabled() is False
        monkeypatch.setenv("APP_TASK_DELETION_STARTUP_REPLAY", "true")
        assert main_mod._is_startup_task_deletion_replay_enabled() is True

    @pytest.mark.asyncio
    async def test_run_startup_deletion_replay_best_effort(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ):
        from backend import main as main_mod

        called = {"count": 0}

        def fake_replay():
            called["count"] += 1
            raise RuntimeError("boom during startup replay")

        monkeypatch.setattr(
            "backend.services.sign_tasks.get_sign_task_service",
            lambda: SimpleNamespace(replay_pending_task_deletions=fake_replay),
        )
        with caplog.at_level(
            logging.WARNING, logger="backend.persistence.deletion_replay"
        ):
            await main_mod._run_startup_task_deletion_replay()

        assert called["count"] == 1
        assert any(
            "启动重放待删除任务意图失败" in r.getMessage() for r in caplog.records
        )


def test_sibling_strip_refreshes_cached_task_list(
    tmp_path: Path,
    memory_session_local,
    monkeypatch: pytest.MonkeyPatch,
):
    """删除触发兄弟副本剥离 "*" 后，热缓存不得继续返回旧通配配置。"""
    svc = _make_service(tmp_path, monkeypatch)
    _write_task_config(
        svc.signs_dir,
        "acc_a",
        "strip_cache",
        account_names=["acc_a"],
        task_group_id="g1",
    )
    _write_task_config(
        svc.signs_dir,
        "acc_b",
        "strip_cache",
        account_names=["*", "acc_b"],
        task_group_id="g2",
    )
    monkeypatch.setattr("backend.scheduler.remove_sign_task_job", lambda a, t: None)
    monkeypatch.setattr("backend.scheduler.has_sign_task_job", lambda a, t: False)

    initial = {t["account_name"]: t for t in svc.list_tasks()}
    assert "*" in initial["acc_b"]["account_names"]

    assert svc.delete_task("strip_cache", account_name="acc_a") is True

    refreshed = {t["account_name"]: t for t in svc.list_tasks()}
    assert list(refreshed) == ["acc_b"]
    assert refreshed["acc_b"]["account_names"] == ["acc_b"]
