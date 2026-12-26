"""Bounded, redacted execution evidence persisted for every terminal state."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from tg_signer.atomic_io import path_write_lock, read_json_safe, write_json_atomic
from tg_signer.semantic.security import redact_sensitive_mapping

MAX_ARTIFACTS = 1000
MAX_ARTIFACT_BYTES = 524288


def artifact_root() -> Path:
    from backend.core.config import get_settings

    return get_settings().resolve_workdir() / "run_artifacts"


def redact_artifact(value: Any) -> Any:
    return redact_sensitive_mapping(
        value,
        replacement="[REDACTED]",
        max_list_items=500,
        max_str_chars=2000,
        unserializable_placeholder="[UNSERIALIZABLE]",
    )


def _artifact_path(run_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", run_id):
        raise ValueError("Invalid run artifact identifier")
    return artifact_root() / f"{run_id}.json"


def record_run_artifact(
    *,
    run_id: str,
    config_revision: str,
    graph_revision: str,
    terminal_status: str,
    node_outcomes: list[dict[str, Any]],
    events: list[dict[str, Any]],
    receipts: list[dict[str, Any]],
    **metadata: Any,
) -> str:
    target = _artifact_path(run_id)
    payload = redact_artifact(
        {
            "version": 1,
            "run_id": run_id,
            "config_revision": config_revision,
            "graph_revision": graph_revision,
            "terminal_status": terminal_status,
            "node_outcomes": node_outcomes,
            "events": events,
            "receipts": receipts,
            **metadata,
        }
    )
    if len(json.dumps(payload).encode()) > MAX_ARTIFACT_BYTES:
        raise ValueError("Run artifact exceeds size limit")
    target.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(target, payload)
    return run_id


def prune_run_artifacts(
    max_artifacts: int | None = None,
    *,
    root: Path | None = None,
) -> int:
    """Prune oldest run artifact JSON files down to ``max_artifacts``.

    Intended to run during startup / periodic maintenance rather than on every
    task run, eliminating per-run O(N) directory glob + stat overhead.
    """
    limit = MAX_ARTIFACTS if max_artifacts is None else max(0, int(max_artifacts))
    target_dir = root if root is not None else artifact_root()
    if not target_dir.exists():
        return 0
    removed = 0
    with path_write_lock(target_dir / ".retention"):
        stamped: list[tuple[int, Path]] = []
        for candidate in target_dir.glob("*.json"):
            try:
                mtime_ns = candidate.stat().st_mtime_ns
            except FileNotFoundError:
                continue
            stamped.append((mtime_ns, candidate))
        stamped.sort(key=lambda item: item[0])
        excess = max(0, len(stamped) - limit)
        for _, old in stamped[:excess]:
            try:
                old.unlink()
                removed += 1
            except FileNotFoundError:
                continue
    return removed


def load_run_artifact(run_id: str) -> dict[str, Any] | None:
    return read_json_safe(_artifact_path(run_id), default=None)
