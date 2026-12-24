"""原子安全 Session 备份与重置服务。

严格遵循“先关闭客户端 -> 临时目录复制并校验大小/SHA256 -> 0700/0600 原子 rename ->
再清理原文件与双写 string 存储 -> 记结构化审计事件”顺序，杜绝未备份直接 unlink。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import shutil
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.services.account_lifecycle import _SESSION_SUFFIXES
from backend.utils.names import validate_storage_name
from backend.utils.tg_session import (
    delete_account_session_string,
    delete_session_string_file,
    get_account_session_string,
)
from tg_signer.compat import is_session_invalid_error
from tg_signer.core import close_client_by_name

__all__ = [
    "backup_and_reset_account_session",
    "is_session_invalid_error",
]

logger = logging.getLogger("backend.services.account_session_recovery")
audit_logger = logging.getLogger("backend.audit.account_session_recovery")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _verify_copied_file(src: Path, dst: Path) -> tuple[int, str]:
    """校验备份文件与源文件的大小和 SHA256 一致。"""
    src_size = src.stat().st_size
    dst_size = dst.stat().st_size
    if src_size != dst_size:
        raise RuntimeError(
            f"SESSION_BACKUP_VERIFY_FAILED: size mismatch for {src.name} "
            f"({dst_size} != {src_size})"
        )
    src_hash = _sha256_file(src)
    dst_hash = _sha256_file(dst)
    if src_hash != dst_hash:
        raise RuntimeError(
            f"SESSION_BACKUP_VERIFY_FAILED: sha256 mismatch for {src.name}"
        )
    return dst_size, dst_hash


def _verify_written_bytes(dst: Path, expected_bytes: bytes) -> tuple[int, str]:
    """校验写入的加密备份文件与预期字节的大小和 SHA256 一致。"""
    expected_size = len(expected_bytes)
    dst_size = dst.stat().st_size
    if dst_size != expected_size:
        raise RuntimeError(
            f"SESSION_BACKUP_VERIFY_FAILED: size mismatch for {dst.name} "
            f"({dst_size} != {expected_size})"
        )
    expected_hash = _sha256_bytes(expected_bytes)
    dst_hash = _sha256_file(dst)
    if dst_hash != expected_hash:
        raise RuntimeError(
            f"SESSION_BACKUP_VERIFY_FAILED: sha256 mismatch for {dst.name}"
        )
    return dst_size, dst_hash


def _emit_audit_event(payload: dict[str, Any]) -> None:
    """记录不含任何凭据明文的结构化审计事件。"""
    audit_logger.info(
        json.dumps(payload, ensure_ascii=False, sort_keys=True),
        extra={"audit_event": payload},
    )


def _allocate_backup_dir(backup_root: Path, account_name: str) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    candidate = backup_root / f"{account_name}-{stamp}"
    if not candidate.exists():
        return candidate
    return backup_root / f"{account_name}-{stamp}-{uuid.uuid4().hex[:6]}"


async def backup_and_reset_account_session(
    session_dir: Path,
    account_name: str,
    *,
    session_mode: str = "file",
    reason: str = "manual",
    trigger: str = "manual",
) -> dict[str, Any]:
    """原子备份、校验并清理指定账号的会话文件与字符串凭据。

    任何备份或校验失败都会立即中止并清理临时目录，绝不删除原会话数据。
    """
    account_name = validate_storage_name(account_name, field_name="account_name")
    session_dir = Path(session_dir)

    # 1. 先关闭活跃客户端，避免 SQLite/WAL 句柄占用或半写状态
    try:
        await close_client_by_name(account_name, workdir=session_dir, strict=True)
    except Exception as exc:
        logger.warning("关闭客户端失败，取消 Session 重置 account=%s", account_name)
        raise RuntimeError("SESSION_CLIENT_CLOSE_FAILED") from exc

    # 2. 盘点所有待备份的会话文件与账号存储中的 session_string
    source_files: list[Path] = []
    for suffix in _SESSION_SUFFIXES:
        candidate = session_dir / f"{account_name}{suffix}"
        if candidate.is_file():
            source_files.append(candidate)

    try:
        stored_session_string = get_account_session_string(account_name, strict=True)
    except Exception as exc:
        logger.warning("读取账号存储失败，取消 Session 重置 account=%s", account_name)
        raise RuntimeError("SESSION_STORE_READ_FAILED") from exc

    backed_up = False
    final_dir: Path | None = None
    expected_artifacts = len(source_files) + (
        1 if stored_session_string is not None else 0
    )

    # 3. 临时目录复制 + 权限收敛 + 大小/SHA256 校验 + 原子 rename
    if expected_artifacts > 0:
        backup_root = session_dir / "session_backup"
        backup_root.mkdir(parents=True, exist_ok=True)
        os.chmod(backup_root, 0o700)

        tmp_dir = Path(
            tempfile.mkdtemp(prefix=f".tmp-{account_name}-", dir=str(backup_root))
        )
        os.chmod(tmp_dir, 0o700)

        manifest_files: list[dict[str, Any]] = []
        try:
            for src in source_files:
                dst = tmp_dir / src.name
                shutil.copy2(src, dst)
                os.chmod(dst, 0o600)
                size, digest = _verify_copied_file(src, dst)
                manifest_files.append(
                    {"name": dst.name, "size": size, "sha256": digest}
                )

            if stored_session_string is not None:
                from tg_signer.security import encrypt_secret

                encrypted_payload = encrypt_secret(stored_session_string).encode(
                    "utf-8"
                )
                store_dst = tmp_dir / f"{account_name}.store_session_string"
                store_dst.write_bytes(encrypted_payload)
                os.chmod(store_dst, 0o600)
                size, digest = _verify_written_bytes(store_dst, encrypted_payload)
                manifest_files.append(
                    {"name": store_dst.name, "size": size, "sha256": digest}
                )

            if len(manifest_files) != expected_artifacts:
                raise RuntimeError(
                    "SESSION_BACKUP_VERIFY_FAILED: backed-up file count mismatch"
                )

            manifest = {
                "account_name": account_name,
                "session_mode": session_mode,
                "reason": reason,
                "trigger": trigger,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "files": manifest_files,
            }
            manifest_path = tmp_dir / "manifest.json"
            manifest_path.write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.chmod(manifest_path, 0o600)

            final_dir = _allocate_backup_dir(backup_root, account_name)
            os.replace(tmp_dir, final_dir)
            os.chmod(final_dir, 0o700)
            backed_up = True
        except Exception as exc:
            with contextlib.suppress(Exception):
                shutil.rmtree(tmp_dir, ignore_errors=True)
            _emit_audit_event(
                {
                    "event": "account_session_reset_failed",
                    "account_name": account_name,
                    "session_mode": session_mode,
                    "reason": reason,
                    "trigger": trigger,
                    "error": type(exc).__name__,
                }
            )
            raise

    # 4. 备份校验通过后清理原会话文件与双写 string 存储
    removed_files: list[str] = []
    partial_cleanup = False

    for src in source_files:
        try:
            src.unlink()
            removed_files.append(src.name)
        except FileNotFoundError:
            continue
        except OSError as exc:
            partial_cleanup = True
            logger.warning("清理原会话文件失败 path=%s: %s", src, exc)

    if session_mode == "string" or stored_session_string is not None:
        try:
            delete_account_session_string(account_name)
            if stored_session_string is not None:
                removed_files.append("account_store:session_string")
        except Exception as exc:
            partial_cleanup = True
            logger.warning(
                "清理账号存储 session_string 失败 account=%s: %s", account_name, exc
            )
        try:
            delete_session_string_file(session_dir, account_name)
        except Exception as exc:
            partial_cleanup = True
            logger.warning(
                "清理 .session_string 文件失败 account=%s: %s", account_name, exc
            )

    result: dict[str, Any] = {
        "backed_up": backed_up,
        "backup_dir": str(final_dir) if final_dir is not None else None,
        "removed_files": removed_files,
        "partial_cleanup": partial_cleanup,
        "reason": reason,
    }
    _emit_audit_event(
        {
            "event": "account_session_reset",
            "account_name": account_name,
            "session_mode": session_mode,
            "reason": reason,
            "trigger": trigger,
            "backed_up": backed_up,
            "backup_dir": result["backup_dir"],
            "removed_count": len(removed_files),
            "partial_cleanup": partial_cleanup,
        }
    )
    return result
