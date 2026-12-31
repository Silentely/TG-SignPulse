from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

import pytest


def _tree_manifest(
    root: Path, *, ignore_prefixes: tuple[str, ...] = ()
) -> dict[str, str]:
    """Return {relative_posix_path: sha256_hex} for all files under root."""
    manifest: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if any(part.startswith(ignore_prefixes) for part in rel.parts):
            continue
        if path.is_file():
            manifest[rel.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return manifest


def _all_files_on_disk(root: Path) -> dict[str, list[str]]:
    """Map filename -> list of sha256 digests anywhere under root (including hidden dirs)."""
    found: dict[str, list[str]] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            found.setdefault(path.name, []).append(digest)
    return found


@pytest.mark.asyncio
async def test_mount_restore_failure_midway_moving_old_data_rolls_back_full_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.services import backup_restore as ops

    data = tmp_path / "data"
    data.mkdir()
    (data / "alpha.txt").write_text("old-alpha-payload", encoding="utf-8")
    (data / "beta_dir").mkdir()
    (data / "beta_dir" / "nested.txt").write_text("old-beta-payload", encoding="utf-8")

    before_manifest = _tree_manifest(data)
    assert len(before_manifest) == 2

    stage = data / ".data.restore-staging-test"
    stage.mkdir()
    (stage / "alpha.txt").write_text("new-alpha-payload", encoding="utf-8")
    (stage / "gamma.txt").write_text("new-gamma-payload", encoding="utf-8")

    monkeypatch.setattr(ops, "_can_rename_parent", lambda _: False)

    events: list[tuple[str, object]] = []
    start_snapshots: list[dict[str, str]] = []

    async def fake_stop() -> None:
        events.append(("stop", ops.restore_in_progress()))

    async def fake_start() -> None:
        snap = _tree_manifest(data, ignore_prefixes=(".data.restore-",))
        start_snapshots.append(snap)
        events.append(("start", ops.restore_in_progress(), snap))

    monkeypatch.setattr(ops, "_stop_restore_services", fake_stop)
    monkeypatch.setattr(ops, "_start_restore_services", fake_start)

    real_move = shutil.move
    move_calls = 0

    def failing_move(src: str, dst: str, *args, **kwargs):
        nonlocal move_calls
        move_calls += 1
        if move_calls == 2:
            raise OSError("simulated I/O error before second old-item move")
        return real_move(src, dst, *args, **kwargs)

    monkeypatch.setattr(ops.shutil, "move", failing_move)

    try:
        with pytest.raises(OSError, match="simulated I/O error"):
            await ops._activate_staged_restore(data, stage)

        # Service restart must happen BEFORE maintenance mode is lifted
        assert len(start_snapshots) == 1
        start_event = [e for e in events if e[0] == "start"][0]
        assert start_event[1] is True, (
            "maintenance mode must still be True during service start"
        )

        # Crucially: the application must NOT start against a partial/mangled directory
        assert start_snapshots[0] == before_manifest, (
            f"services restarted on incomplete data_dir: {start_snapshots[0]} != {before_manifest}"
        )

        # Final directory must match the exact pre-restore tree (ignoring staging dir)
        after_manifest = _tree_manifest(
            data, ignore_prefixes=(".data.restore-staging-",)
        )
        assert after_manifest == before_manifest
        assert not list(data.glob(".data.restore-old-*"))
        assert not ops.restore_in_progress()
    finally:
        ops._restore_maintenance = False


@pytest.mark.asyncio
async def test_mount_restore_failure_midway_moving_new_data_rolls_back_full_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.services import backup_restore as ops

    data = tmp_path / "data"
    data.mkdir()
    (data / "alpha.txt").write_text("old-alpha-payload", encoding="utf-8")
    (data / "beta_dir").mkdir()
    (data / "beta_dir" / "nested.txt").write_text("old-beta-payload", encoding="utf-8")

    before_manifest = _tree_manifest(data)

    stage = data / ".data.restore-staging-test"
    stage.mkdir()
    (stage / "new_one.txt").write_text("new-one-payload", encoding="utf-8")
    (stage / "new_two.txt").write_text("new-two-payload", encoding="utf-8")

    monkeypatch.setattr(ops, "_can_rename_parent", lambda _: False)

    start_snapshots: list[tuple[bool, dict[str, str]]] = []

    async def fake_stop() -> None:
        pass

    async def fake_start() -> None:
        snap = _tree_manifest(data, ignore_prefixes=(".data.restore-",))
        start_snapshots.append((ops.restore_in_progress(), snap))

    monkeypatch.setattr(ops, "_stop_restore_services", fake_stop)
    monkeypatch.setattr(ops, "_start_restore_services", fake_start)

    real_move = shutil.move
    move_calls = 0

    def failing_move(src: str, dst: str, *args, **kwargs):
        nonlocal move_calls
        move_calls += 1
        # Moves 1 & 2: old data -> old dir; Move 3: new_one -> data; Move 4: fail before new_two
        if move_calls == 4:
            raise OSError("simulated I/O error before second new-item move")
        return real_move(src, dst, *args, **kwargs)

    monkeypatch.setattr(ops.shutil, "move", failing_move)

    try:
        with pytest.raises(OSError, match="simulated I/O error"):
            await ops._activate_staged_restore(data, stage)

        assert len(start_snapshots) == 1
        maintenance_during_start, snap = start_snapshots[0]
        assert maintenance_during_start is True
        assert snap == before_manifest

        after_manifest = _tree_manifest(
            data, ignore_prefixes=(".data.restore-staging-", ".data.restore-failed-")
        )
        assert after_manifest == before_manifest
        assert not list(data.glob(".data.restore-old-*"))
        assert not ops.restore_in_progress()
    finally:
        ops._restore_maintenance = False


@pytest.mark.asyncio
async def test_mount_restore_rollback_failure_keeps_maintenance_and_recoverable_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.services import backup_restore as ops

    data = tmp_path / "data"
    data.mkdir()
    (data / "alpha.txt").write_text("old-alpha-payload", encoding="utf-8")
    (data / "beta.txt").write_text("old-beta-payload", encoding="utf-8")

    alpha_hash = hashlib.sha256(b"old-alpha-payload").hexdigest()
    beta_hash = hashlib.sha256(b"old-beta-payload").hexdigest()

    stage = data / ".data.restore-staging-test"
    stage.mkdir()
    (stage / "alpha.txt").write_text("new-alpha-payload", encoding="utf-8")

    monkeypatch.setattr(ops, "_can_rename_parent", lambda _: False)

    start_called = False

    async def fake_stop() -> None:
        pass

    async def fake_start() -> None:
        nonlocal start_called
        start_called = True

    monkeypatch.setattr(ops, "_stop_restore_services", fake_stop)
    monkeypatch.setattr(ops, "_start_restore_services", fake_start)

    real_move = shutil.move
    move_calls = 0

    def failing_move(src: str, dst: str, *args, **kwargs):
        nonlocal move_calls
        move_calls += 1
        # Move 1 succeeds (alpha or beta -> old); Move 2 fails (primary); Move 3 fails (rollback)
        if move_calls == 2:
            raise OSError("primary move failed")
        if move_calls == 3:
            raise OSError("rollback move failed")
        return real_move(src, dst, *args, **kwargs)

    monkeypatch.setattr(ops.shutil, "move", failing_move)

    try:
        with pytest.raises(OSError, match="rollback move failed"):
            await ops._activate_staged_restore(data, stage)

        # Must NOT restart services on a broken tree, and must keep maintenance mode ON
        assert start_called is False
        assert ops.restore_in_progress() is True

        # Original files must still be recoverable on disk (in data_dir or old dir)
        disk_files = _all_files_on_disk(data)
        assert alpha_hash in disk_files.get("alpha.txt", [])
        assert beta_hash in disk_files.get("beta.txt", [])
        assert list(data.glob(".data.restore-old-*"))
    finally:
        ops._restore_maintenance = False


@pytest.mark.asyncio
async def test_parent_rename_restore_path_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.services import backup_restore as ops

    data = tmp_path / "data"
    data.mkdir()
    (data / "alpha.txt").write_text("old-alpha", encoding="utf-8")
    stage = tmp_path / "stage"
    stage.mkdir()
    (stage / "alpha.txt").write_text("new-alpha", encoding="utf-8")

    events: list[tuple[str, bool]] = []

    async def fake_stop() -> None:
        events.append(("stop", ops.restore_in_progress()))

    async def fake_start() -> None:
        events.append(("start", ops.restore_in_progress()))

    monkeypatch.setattr(ops, "_stop_restore_services", fake_stop)
    monkeypatch.setattr(ops, "_start_restore_services", fake_start)

    await ops._activate_staged_restore(data, stage)
    assert (data / "alpha.txt").read_text(encoding="utf-8") == "new-alpha"
    assert events == [("stop", True), ("start", True)]
    assert not list(tmp_path.glob(".data.restore-old-*"))
    assert not ops.restore_in_progress()


@pytest.mark.asyncio
@pytest.mark.parametrize("archive_contains_lock", [False, True])
async def test_restore_preserves_held_scheduler_lock(
    tmp_path, monkeypatch, archive_contains_lock
):
    from filelock import FileLock, Timeout

    from backend.scheduler.instance_lock import SCHEDULER_LOCK_FILENAME
    from backend.services import backup_restore as ops

    data = tmp_path / "data"
    data.mkdir()
    stage = tmp_path / "stage"
    stage.mkdir()
    (stage / "config.json").write_text("{}", encoding="utf-8")
    if archive_contains_lock:
        (stage / SCHEDULER_LOCK_FILENAME).write_text("archived", encoding="utf-8")
    lock_path = data / SCHEDULER_LOCK_FILENAME

    async def no_op():
        pass

    monkeypatch.setattr(ops, "_stop_restore_services", no_op)
    monkeypatch.setattr(ops, "_start_restore_services", no_op)
    with FileLock(str(lock_path)):
        inode = lock_path.stat().st_ino
        await ops._activate_staged_restore(data, stage)
        assert lock_path.stat().st_ino == inode
        with pytest.raises(Timeout):
            FileLock(str(lock_path)).acquire(timeout=0)

    assert (data / "config.json").is_file()
