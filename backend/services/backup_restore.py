"""在线备份恢复、维护模式与运行时恢复协调。"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import tempfile
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO

from filelock import FileLock, Timeout

from backend.scheduler.instance_lock import SCHEDULER_LOCK_FILENAME, has_scheduler_lock
from backend.services.backup_manifest import DATA_TEMP_DIR, LOCAL_SECRET_KEY_FILE

logger = logging.getLogger("backend.ops")


class RestoreConflict(RuntimeError):
    """当前部署或正在执行的恢复阻止本次操作。"""


class RestoreFailed(RuntimeError):
    """归档恢复失败，详细原因保留在服务日志。"""


_restore_maintenance = False
_active_restore_requests = 0


def restore_in_progress() -> bool:
    return _restore_maintenance


def ensure_single_process_restore() -> None:
    """Online restore supports the default single-process server deployment."""
    for variable in ("WEB_CONCURRENCY", "UVICORN_WORKERS"):
        try:
            workers = int(os.getenv(variable, "1"))
        except ValueError:
            workers = 0
        if workers != 1:
            raise RestoreConflict(
                "Online restore requires a single server process; set WEB_CONCURRENCY and UVICORN_WORKERS to 1 and restart before restoring",
            )


def track_restore_request(delta: int) -> None:
    global _active_restore_requests
    _active_restore_requests += delta


async def _stop_restore_services() -> None:
    """Quiesce every in-process producer before replacing its backing files."""
    import backend.scheduler as jobs
    from backend.core.database import get_engine
    from backend.services.chatops_bot import get_chatops_worker
    from backend.services.keyword_monitor import get_keyword_monitor_service
    from backend.services.passkeys import challenges
    from backend.services.semantic.runtime import get_active_semantic_runtime
    from backend.services.sign_tasks import get_sign_task_service
    from tg_signer.core.client import close_cached_clients
    from tg_signer.core.durable_executor import aclose_durable_executor
    from tg_signer.core.plugin_host import cleanup_all_worker_processes

    signs = get_sign_task_service()
    signs.begin_shutdown()
    if jobs.scheduler is not None and jobs.scheduler.running:
        jobs.scheduler.pause()
    await get_chatops_worker().stop()
    await get_keyword_monitor_service().stop()
    await signs.drain_background_runs(timeout=15)
    await jobs.drain_pending_jobs(timeout=30)
    semantic = get_active_semantic_runtime()
    if semantic is not None:
        await semantic.close()
    await close_cached_clients()
    await aclose_durable_executor()
    cleanup_all_worker_processes()
    challenges.clear()
    get_engine().dispose()


async def _start_restore_services() -> None:
    """Reopen storage and check local health before resuming producers."""
    from sqlalchemy import text

    import backend.scheduler as jobs
    from backend.core.database import get_engine
    from backend.services.chatops_bot import get_chatops_worker
    from backend.services.config import get_config_service
    from backend.services.keyword_monitor import get_keyword_monitor_service
    from backend.services.semantic.runtime import get_active_semantic_runtime
    from backend.services.sign_tasks import get_sign_task_service
    from backend.services.telegram import get_telegram_service

    engine = get_engine()
    engine.dispose()
    # A restored archive may contain an older schema. Apply the same metadata
    # creation and lightweight migrations used during normal startup before
    # reopening services that query the database.
    from backend.core.database import Base, run_migrations

    Base.metadata.create_all(bind=engine)
    run_migrations(engine)
    with engine.connect() as connection:
        connection.execute(text("SELECT 1"))
    get_config_service().invalidate_global_settings_cache()
    get_sign_task_service().invalidate_tasks_cache()
    get_telegram_service().invalidate_accounts_cache()
    semantic = get_active_semantic_runtime()
    if semantic is not None:
        semantic.start_workers()
    await jobs.sync_jobs()
    if has_scheduler_lock():
        await get_keyword_monitor_service().restart_from_tasks()
        get_chatops_worker().start()
    else:
        logger.info(
            "Restore: replica node without scheduler lock; skipping keyword monitor and chatops start"
        )
    get_sign_task_service().resume_admission()
    if jobs.scheduler is not None and jobs.scheduler.running:
        jobs.scheduler.resume()


def _can_rename_parent(data_dir: Path) -> bool:
    try:
        if (
            os.path.ismount(str(data_dir))
            or (data_dir / DATA_TEMP_DIR).is_dir()
            or (data_dir / SCHEDULER_LOCK_FILENAME).exists()
        ):
            return False
        if not os.access(str(data_dir.parent), os.W_OK):
            return False
        if (
            data_dir.exists()
            and data_dir.stat().st_dev != data_dir.parent.stat().st_dev
        ):
            return False
        return True
    except Exception:
        return False


def _swap_dir_contents(
    src: Path, dst: Path, exclude_names: set[str] | None = None
) -> None:
    """Move all items from src into dst, creating dst if needed."""
    exclude = exclude_names or set()
    dst.mkdir(parents=True, exist_ok=True)
    items = list(src.iterdir())
    for item in items:
        if item.name in exclude:
            continue
        target = dst / item.name
        if target.exists():
            if target.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink()
        shutil.move(str(item), str(target))


def _keep_local_secret_key(data_dir: Path, staging_dir: Path) -> None:
    """目录整体切换时将实例密钥留在新目录，旧目录仍保留回滚副本。"""
    staged_key = staging_dir / LOCAL_SECRET_KEY_FILE
    if staged_key.is_dir() and not staged_key.is_symlink():
        shutil.rmtree(staged_key)
    else:
        staged_key.unlink(missing_ok=True)
    local_key = data_dir / LOCAL_SECRET_KEY_FILE
    if local_key.is_file():
        with local_key.open("rb") as source:
            fd = os.open(staged_key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as target:
                shutil.copyfileobj(source, target)


async def _activate_staged_restore(data_dir: Path, staging_dir: Path) -> None:
    from backend.services.execution_queue_runtime import (
        pause_execution_worker,
        resume_execution_worker,
    )

    global _restore_maintenance
    ensure_single_process_restore()
    use_parent = (
        _can_rename_parent(data_dir)
        and not (staging_dir / SCHEDULER_LOCK_FILENAME).exists()
    )
    parent_dir = data_dir.parent if use_parent else data_dir
    old = parent_dir / f".{data_dir.name}.restore-old-{uuid.uuid4().hex}"
    failed = parent_dir / f".{data_dir.name}.restore-failed-{uuid.uuid4().hex}"
    local_paths = {LOCAL_SECRET_KEY_FILE, DATA_TEMP_DIR}
    # 保持锁文件所在的 inode，恢复操作及调度主实例的排他锁才能继续生效。
    restore_reserved = {".restore.lock", SCHEDULER_LOCK_FILENAME, *local_paths}
    exclude = {old.name, failed.name, staging_dir.name, *restore_reserved}
    moved_old = False
    moved_new = False
    healthy = True
    _restore_maintenance = True
    try:
        # The restoring request itself occupies one slot; let existing API work finish.
        deadline = asyncio.get_running_loop().time() + 30
        while _active_restore_requests > 1:
            if asyncio.get_running_loop().time() >= deadline:
                raise RuntimeError(
                    "Timed out waiting for active requests before restore"
                )
            await asyncio.sleep(0.05)
        try:
            await pause_execution_worker(timeout=15.0)
        except asyncio.TimeoutError as exc:
            raise RestoreConflict(
                "执行队列仍有任务在运行，无法在线恢复，请稍后重试"
            ) from exc
        healthy = False
        await _stop_restore_services()
        if use_parent:
            _keep_local_secret_key(data_dir, staging_dir)
            data_dir.rename(old)
            moved_old = True
            moved_new = True
            staging_dir.rename(data_dir)
        else:
            old.mkdir(parents=True, exist_ok=True)
            moved_old = True
            _swap_dir_contents(data_dir, old, exclude_names=exclude)
            moved_new = True
            _swap_dir_contents(staging_dir, data_dir, exclude_names=restore_reserved)
        await _start_restore_services()
        healthy = True
    except BaseException:
        if moved_old:
            # Stop any services that partially reopened against the new directory.
            await _stop_restore_services()
            if use_parent:
                if data_dir.exists():
                    data_dir.rename(failed)
                old.rename(data_dir)
            else:
                if moved_new:
                    _swap_dir_contents(data_dir, failed, exclude_names=exclude)
                if old.exists():
                    _swap_dir_contents(old, data_dir)
                    shutil.rmtree(old, ignore_errors=True)
        if not healthy:
            await _start_restore_services()
            healthy = True
        raise
    else:
        shutil.rmtree(old, ignore_errors=True)
        if not use_parent and staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)
    finally:
        # If rollback itself fails, retain both directories and keep maintenance on.
        if healthy:
            resume_execution_worker()
            _restore_maintenance = False


def _stage_uploaded_archive(
    archive: BinaryIO, filename: str, staging_dir: Path, password: str | None
) -> int:
    from backend.services.backup_archive import extract_backup_stream
    from backend.services.backup_crypto import MAX_EXTRACT_BYTES
    from backend.services.backup_manifest import validate_backup_manifest

    size = archive.seek(0, os.SEEK_END)
    if size == 0:
        raise ValueError("上传的文件为空")
    if size > MAX_EXTRACT_BYTES:
        raise ValueError(f"备份文件大小超出限制 ({MAX_EXTRACT_BYTES} 字节)")

    extracted_count = extract_backup_stream(
        archive, staging_dir, password=password, encrypted=filename.endswith(".spbak")
    )
    if extracted_count == 0:
        raise ValueError("备份归档未包含任何可恢复的文件，已取消导入以避免清空现有数据")
    validate_backup_manifest(None, staging_dir)
    return extracted_count


async def restore_archive(
    *,
    data_dir: Path,
    filename: str | None,
    archive: BinaryIO,
    password: str | None,
    release_request_storage: Callable[[], None] | None = None,
) -> int:
    """暂存、校验并在维护窗口内切换归档，返回恢复文件数。"""
    ensure_single_process_restore()
    from backend.services.backup_crypto import BackupDecryptionError

    if not data_dir.exists():
        data_dir.mkdir(parents=True, exist_ok=True)

    filename = (filename or "").strip()
    if not (filename.endswith(".spbak") or filename.endswith(".tar.gz")):
        raise ValueError(
            "仅支持导入 .spbak 或 .tar.gz 格式的备份归档",
        )

    staging_parent = data_dir.parent if _can_rename_parent(data_dir) else data_dir
    staging_dir = Path(
        tempfile.mkdtemp(
            prefix=f".{data_dir.name}.restore-staging-", dir=staging_parent
        )
    )
    switched = False
    try:
        stage_work = asyncio.get_running_loop().run_in_executor(
            None,
            _stage_uploaded_archive,
            archive,
            filename,
            staging_dir,
            password,
        )
        try:
            extracted_count = await asyncio.shield(stage_work)
        except asyncio.CancelledError:
            # 请求持有上传文件。解压线程退出后才能关闭文件和清理暂存目录。
            await asyncio.gather(stage_work, return_exceptions=True)
            raise

        if release_request_storage is not None:
            release_request_storage()

        lock_path = (
            data_dir.parent / f".{data_dir.name}.restore.lock"
            if os.access(str(data_dir.parent), os.W_OK)
            else data_dir / ".restore.lock"
        )
        restore_lock = FileLock(str(lock_path))
        try:
            restore_lock.acquire(timeout=0)
            try:
                await _activate_staged_restore(data_dir, staging_dir)
                switched = True
            finally:
                restore_lock.release()
        except Timeout as exc:
            raise RestoreConflict(
                "已有其他备份恢复操作正在进行，请稍后重试",
            ) from exc
        return extracted_count
    except BackupDecryptionError as exc:
        raise ValueError(f"备份解密失败: {exc}") from exc
    except (ValueError, RestoreConflict):
        raise
    except Exception as exc:
        logger.exception("导入备份归档失败")
        raise RestoreFailed("备份归档导入失败，请查看服务端日志") from exc
    finally:
        if not switched:
            shutil.rmtree(staging_dir, ignore_errors=True)
