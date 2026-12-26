import json

import pytest


def test_artifact_redacts_sensitive_fields_and_is_retained_for_all_terminal_states(
    tmp_path, monkeypatch
):
    from backend.services import run_artifacts as store

    monkeypatch.setattr(store, "artifact_root", lambda: tmp_path)
    for state in ("success", "failed", "timeout", "cancelled", "partial", "unknown"):
        store.record_run_artifact(
            run_id=state,
            config_revision="r1",
            graph_revision="g1",
            terminal_status=state,
            node_outcomes=[{"node_id": "a", "api_key": "secret-value"}],
            events=[],
            receipts=[],
        )
        row = store.load_run_artifact(state)
        assert row["terminal_status"] == state
        assert "secret-value" not in json.dumps(row)
    with pytest.raises(ValueError):
        store.load_run_artifact("../secrets")


def test_artifact_retention_removes_oldest_record(tmp_path, monkeypatch):
    from pathlib import Path

    from backend.services import run_artifacts as store

    monkeypatch.setattr(store, "artifact_root", lambda: tmp_path)
    monkeypatch.setattr(store, "MAX_ARTIFACTS", 2)

    glob_calls = 0
    orig_glob = Path.glob

    def _counting_glob(self, pattern, *args, **kwargs):
        nonlocal glob_calls
        if self == tmp_path and pattern == "*.json":
            glob_calls += 1
        return orig_glob(self, pattern, *args, **kwargs)

    monkeypatch.setattr(Path, "glob", _counting_glob)
    for i in range(3):
        store.record_run_artifact(
            run_id=f"run{i}",
            config_revision="r",
            graph_revision="g",
            terminal_status="failed",
            node_outcomes=[],
            events=[],
            receipts=[],
        )
    # PERF-2: per-run artifact writes must never scan the artifact directory
    assert glob_calls == 0
    assert len(list(orig_glob(tmp_path, "*.json"))) == 3

    removed = store.prune_run_artifacts()
    assert removed == 1
    assert len(list(orig_glob(tmp_path, "*.json"))) == 2
    assert store.load_run_artifact("run0") is None
