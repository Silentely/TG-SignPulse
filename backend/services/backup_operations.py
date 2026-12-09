"""备份状态查询、导出交付及 WebDAV 运维用例。"""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import shutil
import tempfile
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from backend.services.backup_manifest import (
    DATA_TEMP_DIR,
    build_backup_manifest,
    external_backup_paths,
)

logger = logging.getLogger("backend.ops")


class BackupNotFound(LookupError):
    """数据目录、下载票据或备份文件已不存在。"""


class BackupRemoteError(RuntimeError):
    """WebDAV 未能上传或打开备份文件。"""


class BackupExportFailed(RuntimeError):
    """无法导出归档。"""


def _extract_webdav_proxy(cfg: Dict[str, Any]) -> Optional[str]:
    """从配置字典中提取 WebDAV 代理设置（优先 webdav_proxy，回退全局 global_proxy / proxy）。"""
    return (
        str(
            cfg.get("webdav_proxy") or cfg.get("global_proxy") or cfg.get("proxy") or ""
        ).strip()
        or None
    )


def _human_size(num: int) -> str:
    if num is None or num < 0:
        return "0 B"
    value = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{num} B"


def _dir_size(path: Path, *, exclude_work_dir: bool = False) -> int:
    total = 0
    if not path.exists():
        return 0
    if path.is_file():
        return path.stat().st_size
    for root, directories, files in os.walk(path):
        if exclude_work_dir and Path(root) == path and DATA_TEMP_DIR in directories:
            directories.remove(DATA_TEMP_DIR)
        for name in files:
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:
                continue
    return total


# backup/status 的 total 全量扫盘缓存：os.walk 整目录含全部会话与备份包，
# 每次请求重扫开销大；短 TTL 足以反映备份增减
_DIR_SIZE_CACHE_TTL_SECONDS = 60.0
_dir_size_cache: Dict[str, tuple[float, int]] = {}
_dir_size_lock = threading.Lock()


def _dir_size_cached(path: Path) -> int:
    key = str(path)
    now = time.monotonic()
    with _dir_size_lock:
        cached = _dir_size_cache.get(key)
        if cached is not None and now - cached[0] < _DIR_SIZE_CACHE_TTL_SECONDS:
            return cached[1]
    size = _dir_size(path, exclude_work_dir=True)
    with _dir_size_lock:
        _dir_size_cache[key] = (now, size)
    return size


def get_backup_status(data_dir: Path) -> dict[str, Any]:
    from backend.services.config import get_config_service
    from backend.utils.storage import is_writable_dir

    recommended = [entry.relative_path for entry in build_backup_manifest(data_dir)]
    entries: List[Dict[str, Any]] = []
    total = 0
    for rel in recommended:
        p = data_dir / rel
        size = _dir_size(p, exclude_work_dir=p == data_dir)
        total += size
        entries.append(
            {
                "path": rel,
                "exists": p.exists(),
                "size_bytes": size,
                "size_human": _human_size(size),
            }
        )
    try:
        total = max(total, _dir_size_cached(data_dir))
    except Exception as exc:
        logger.debug("计算数据目录大小失败: %s", exc)

    cfg = get_config_service().get_global_settings()
    webdav_configured = bool((cfg.get("webdav_url") or "").strip())
    auto_backup_enabled = bool(cfg.get("auto_backup_enabled"))

    local_auto: List[Dict[str, Any]] = []
    backup_dir = data_dir / "backups"
    if backup_dir.is_dir():
        # glob 到 stat 之间文件可能被并发清理（prune/上传后删副本）：
        # 先带容错收集 (mtime, path)，避免 FileNotFoundError 使整个接口 500
        stat_entries: List[tuple[float, Path]] = []
        for p in [
            f
            for f in backup_dir.glob("auto-*.*")
            if f.name.endswith((".tar.gz", ".spbak"))
        ]:
            try:
                stat_entries.append((p.stat().st_mtime, p))
            except OSError:
                continue
        files = [
            p for _, p in sorted(stat_entries, key=lambda item: item[0], reverse=True)
        ][:5]
        for f in files:
            try:
                st = f.stat()
                local_auto.append(
                    {
                        "name": f.name,
                        "size_bytes": st.st_size,
                        "size_human": _human_size(st.st_size),
                        "mtime": datetime.fromtimestamp(
                            st.st_mtime, tz=timezone.utc
                        ).isoformat(),
                    }
                )
            except OSError:
                continue

    raw_target = str(cfg.get("backup_target") or "auto").strip().lower()
    normalized_target = raw_target if raw_target in {"auto", "webdav"} else "auto"

    return {
        "data_dir": str(data_dir),
        "writable": is_writable_dir(data_dir),
        "size_bytes": total,
        "size_human": _human_size(total),
        "entries": entries,
        "recommended_paths": recommended,
        "notes": [
            "完整备份含数据库、会话与 .signer（任务配置与历史），敏感请妥善保管。",
            "JSON 配置导出不含会话；二者用途不同，勿混用。",
            "不含 .admin_bootstrap_password（避免初始密码随备份传播）。",
            "自动备份在 WebDAV 上传成功后会删除本地副本；失败或未配置时保留本地文件。",
            "备份落点支持 WebDAV 远端备份与本地直接导出。",
        ],
        "restore_hint": (
            "恢复：停止服务 → 解压 tar.gz 到 APP_DATA_DIR 覆盖对应路径 → 重启。"
            "详见文档运维手册。"
        ),
        "webdav_configured": webdav_configured,
        "backup_target": normalized_target,
        "auto_backup_enabled": auto_backup_enabled,
        "local_auto_backups": local_auto,
        "external_paths": external_backup_paths(data_dir),
    }


@dataclass
class BackupDownload:
    tmp_dir: Path
    archive_path: Path
    filename: str
    media_type: str
    external_paths: str
    expires_at: float = float("inf")

    def cleanup(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)


_BACKUP_DOWNLOAD_TTL_SECONDS = 120.0
_MAX_PENDING_BACKUP_DOWNLOADS = 16
_backup_downloads_lock = threading.Lock()
_backup_downloads: Dict[str, BackupDownload] = {}


def _prune_expired_backup_downloads(now: Optional[float] = None) -> None:
    cutoff = time.monotonic() if now is None else now
    expired: List[Path] = []
    with _backup_downloads_lock:
        for token, entry in list(_backup_downloads.items()):
            if entry.expires_at <= cutoff:
                _backup_downloads.pop(token, None)
                expired.append(entry.tmp_dir)
    for tmp_dir in expired:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _register_backup_download(
    *,
    tmp_dir: Path,
    archive_path: Path,
    filename: str,
    media_type: str,
    external_paths: str,
    ttl_seconds: float = _BACKUP_DOWNLOAD_TTL_SECONDS,
) -> str:
    _prune_expired_backup_downloads()
    token = secrets.token_urlsafe(32)
    entry = BackupDownload(
        tmp_dir=tmp_dir,
        archive_path=archive_path,
        filename=filename,
        media_type=media_type,
        external_paths=external_paths,
        expires_at=time.monotonic() + ttl_seconds,
    )
    evicted: List[Path] = []
    with _backup_downloads_lock:
        while len(_backup_downloads) >= _MAX_PENDING_BACKUP_DOWNLOADS:
            oldest_token = next(iter(_backup_downloads))
            oldest = _backup_downloads.pop(oldest_token)
            evicted.append(oldest.tmp_dir)
        _backup_downloads[token] = entry
    for old_dir in evicted:
        shutil.rmtree(old_dir, ignore_errors=True)

    timer = threading.Timer(ttl_seconds, _prune_expired_backup_downloads)
    timer.daemon = True
    timer.start()
    return token


def claim_backup_download(token: str) -> BackupDownload:
    _prune_expired_backup_downloads()
    with _backup_downloads_lock:
        entry = _backup_downloads.pop(token, None)
    if entry is None or entry.expires_at <= time.monotonic():
        if entry is not None:
            shutil.rmtree(entry.tmp_dir, ignore_errors=True)
        raise BackupNotFound(
            "备份下载票据无效或已过期，请重新导出",
        )
    if not entry.archive_path.exists():
        shutil.rmtree(entry.tmp_dir, ignore_errors=True)
        raise BackupNotFound(
            "备份文件已不存在，请重新导出",
        )

    return entry


@dataclass(frozen=True)
class BackupDownloadTicket:
    token: str
    filename: str
    size_bytes: int
    external_paths: list[str]


async def export_backup(
    data_dir: Path,
    *,
    target: str | None,
    archive_format: str | None,
    delivery: str | None,
    password: str | None,
    default_encrypt: bool,
) -> BackupDownload | BackupDownloadTicket | dict[str, Any]:
    from backend.services.backup_archive import create_backup_tarball
    from backend.services.config import get_config_service
    from backend.services.webdav_client import upload_file_to_webdav

    if not data_dir.exists():
        raise BackupNotFound(
            "数据目录不存在",
        )

    cfg = get_config_service().get_global_settings()
    if target is not None:
        req_target = str(target).strip().lower()
        if req_target not in {"auto", "webdav", "download"}:
            raise ValueError(
                "无效的备份目标，仅支持 auto、webdav、download",
            )
    else:
        configured = str(cfg.get("backup_target") or "auto").strip().lower()
        req_target = configured if configured in {"auto", "webdav"} else "auto"

    webdav_url = (cfg.get("webdav_url") or "").strip()
    webdav_user = str(cfg.get("webdav_username") or "").strip()
    webdav_password = str(cfg.get("webdav_password") or "")
    webdav_remote = (
        str(cfg.get("webdav_remote_dir") or "tg-signpulse-backups").strip()
        or "tg-signpulse-backups"
    )

    if req_target == "webdav":
        if not webdav_url:
            raise ValueError(
                "备份目标为 WebDAV，但 WebDAV 服务地址未配置",
            )
        do_webdav = True
    elif req_target == "download":
        do_webdav = False
    else:  # auto
        do_webdav = bool(webdav_url)

    if do_webdav:
        if not webdav_user:
            raise ValueError(
                "WebDAV 用户名未配置，请先保存用户名",
            )
        if not webdav_password.strip():
            raise ValueError(
                "WebDAV 密码未配置，请先填写并保存密码",
            )

    req_format = (
        archive_format.strip().lower() if isinstance(archive_format, str) else ""
    )
    if req_format and req_format not in {"spbak", "tar.gz"}:
        raise ValueError(
            "无效的备份格式，仅支持 spbak 或 tar.gz",
        )

    req_password = password if isinstance(password, str) else None
    use_spbak = (req_format == "spbak") or (
        not req_format and bool(default_encrypt or req_password)
    )
    if req_format == "tar.gz":
        use_spbak = False

    ext = "spbak" if use_spbak else "tar.gz"
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    tmp_dir = Path(tempfile.mkdtemp(prefix="tg-signpulse-backup-"))
    archive_path = tmp_dir / f"tg-signpulse-backup-{ts}.{ext}"

    tar_kwargs = {}
    if req_password:
        tar_kwargs["password"] = req_password
    if req_format == "tar.gz":
        tar_kwargs["encrypt"] = False
    elif req_format == "spbak":
        tar_kwargs["encrypt"] = True

    try:
        backup_paths = tuple(
            entry.relative_path for entry in build_backup_manifest(data_dir)
        )
        await asyncio.to_thread(
            create_backup_tarball,
            data_dir,
            archive_path,
            backup_paths,
            **tar_kwargs,
        )
        if not archive_path.exists() or archive_path.stat().st_size == 0:
            raise ValueError(
                "没有可备份的文件",
            )

        if do_webdav:
            try:
                wd_proxy = _extract_webdav_proxy(cfg)
                skip_ssl = bool(cfg.get("webdav_skip_ssl_verify"))
                result = await asyncio.to_thread(
                    upload_file_to_webdav,
                    base_url=webdav_url,
                    username=webdav_user,
                    password=webdav_password,
                    remote_dir=webdav_remote,
                    local_path=archive_path,
                    proxy=wd_proxy,
                    skip_ssl_verify=skip_ssl,
                    allow_private=bool(cfg.get("webdav_allow_private")),
                )
            except ValueError:
                raise
            except Exception as exc:
                logger.exception("WebDAV 上传失败")
                raise BackupRemoteError(
                    f"WebDAV 上传失败: {exc}",
                ) from exc
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            return {
                "success": True,
                "mode": "webdav",
                "message": "备份已上传到 WebDAV",
                "remote_url": result.get("remote_url"),
                "filename": result.get("filename"),
                "size_bytes": result.get("size_bytes"),
                "external_paths": external_backup_paths(data_dir),
            }

        # 回退为本地下载
        media_type = "application/octet-stream" if use_spbak else "application/gzip"
        external_paths_list = external_backup_paths(data_dir)
        external_paths_hdr = ",".join(external_paths_list)

        req_delivery = (
            delivery.strip().lower() if isinstance(delivery, str) else "stream"
        )
        if req_delivery == "ticket":
            token = _register_backup_download(
                tmp_dir=tmp_dir,
                archive_path=archive_path,
                filename=archive_path.name,
                media_type=media_type,
                external_paths=external_paths_hdr,
            )
            return BackupDownloadTicket(
                token=token,
                filename=archive_path.name,
                size_bytes=archive_path.stat().st_size,
                external_paths=external_paths_list,
            )

        return BackupDownload(
            tmp_dir=tmp_dir,
            archive_path=archive_path,
            filename=archive_path.name,
            media_type=media_type,
            external_paths=external_paths_hdr,
        )
    except (BackupRemoteError, ValueError):
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    except Exception as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        logger.exception("导出备份失败")
        raise BackupExportFailed(
            f"导出备份失败: {exc}",
        ) from exc
    except BaseException:
        # CancelledError/KeyboardInterrupt 同样必须清理：归档含会话与数据库，
        # 取消后残留在临时目录等于明文凭据泄露。
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise


class WebDavTestResponse(BaseModel):
    success: bool
    message: str
    status_code: Optional[int] = None


class WebDavFileEntry(BaseModel):
    name: str
    href: str = ""
    size_bytes: Optional[int] = None
    mtime: Optional[str] = None


class WebDavListResponse(BaseModel):
    success: bool
    files: List[WebDavFileEntry] = Field(default_factory=list)
    message: str = ""
    status_code: Optional[int] = None


def check_backup_webdav() -> WebDavTestResponse:
    from backend.services.config import get_config_service
    from backend.services.webdav_client import check_webdav_connection

    cfg = get_config_service().get_global_settings()
    try:
        wd_proxy = _extract_webdav_proxy(cfg)
        skip_ssl = bool(cfg.get("webdav_skip_ssl_verify"))
        result = check_webdav_connection(
            base_url=str(cfg.get("webdav_url") or ""),
            username=str(cfg.get("webdav_username") or ""),
            password=str(cfg.get("webdav_password") or ""),
            remote_dir=str(cfg.get("webdav_remote_dir") or "tg-signpulse-backups"),
            proxy=wd_proxy,
            skip_ssl_verify=skip_ssl,
            allow_private=bool(cfg.get("webdav_allow_private")),
        )
        return WebDavTestResponse(**result)
    except ValueError as exc:
        return WebDavTestResponse(success=False, message=str(exc))
    except Exception as exc:
        logger.exception("WebDAV 测试失败")
        return WebDavTestResponse(success=False, message=f"测试失败: {exc}")


def list_backup_webdav_files() -> WebDavListResponse:
    from backend.services.config import get_config_service
    from backend.services.webdav_client import list_webdav_files

    cfg = get_config_service().get_global_settings()
    url = (cfg.get("webdav_url") or "").strip()
    if not url:
        return WebDavListResponse(
            success=False,
            message="未配置 WebDAV URL",
        )
    try:
        wd_proxy = _extract_webdav_proxy(cfg)
        skip_ssl = bool(cfg.get("webdav_skip_ssl_verify"))
        result = list_webdav_files(
            base_url=url,
            username=str(cfg.get("webdav_username") or ""),
            password=str(cfg.get("webdav_password") or ""),
            remote_dir=str(cfg.get("webdav_remote_dir") or "tg-signpulse-backups"),
            name_suffixes=(".tar.gz", ".spbak"),
            limit=20,
            proxy=wd_proxy,
            skip_ssl_verify=skip_ssl,
            allow_private=bool(cfg.get("webdav_allow_private")),
        )
        files = [WebDavFileEntry(**entry) for entry in (result.get("files") or [])]
        return WebDavListResponse(
            success=bool(result.get("success")),
            files=files,
            message=str(result.get("message") or ""),
            status_code=result.get("status_code"),
        )
    except ValueError as exc:
        return WebDavListResponse(success=False, message=str(exc))
    except Exception as exc:
        logger.exception("WebDAV 列表失败")
        return WebDavListResponse(success=False, message=f"列表失败: {exc}")


def open_backup_webdav_stream(name: str) -> tuple[str, str, Iterator[bytes]]:
    from backend.services.config import get_config_service
    from backend.services.webdav_client import (
        iter_webdav_file,
        validate_backup_filename,
    )

    safe_name = validate_backup_filename(name)

    cfg = get_config_service().get_global_settings()
    url = (cfg.get("webdav_url") or "").strip()
    if not url:
        raise ValueError(
            "未配置 WebDAV URL",
        )

    try:
        # 先拉取首块以尽早失败；再拼接剩余流
        wd_proxy = _extract_webdav_proxy(cfg)
        skip_ssl = bool(cfg.get("webdav_skip_ssl_verify"))
        stream = iter_webdav_file(
            base_url=url,
            username=str(cfg.get("webdav_username") or ""),
            password=str(cfg.get("webdav_password") or ""),
            remote_dir=str(cfg.get("webdav_remote_dir") or "tg-signpulse-backups"),
            filename=safe_name,
            proxy=wd_proxy,
            skip_ssl_verify=skip_ssl,
            allow_private=bool(cfg.get("webdav_allow_private")),
        )
        first = next(stream)

        def _body():
            try:
                yield first
                yield from stream
            finally:
                # 客户端断开时 Starlette 不会关闭同步生成器；显式关闭底层流，
                # 让 iter_webdav_file 的 finally 及时释放 httpx 连接。
                close = getattr(stream, "close", None)
                if callable(close):
                    close()

        media_type = (
            "application/octet-stream"
            if safe_name.endswith(".spbak")
            else "application/gzip"
        )
        return safe_name, media_type, _body()
    except ValueError:
        raise
    except StopIteration:
        raise BackupRemoteError(
            "WebDAV 下载结果为空",
        ) from None
    except Exception as exc:
        logger.exception("WebDAV 下载失败")
        raise BackupRemoteError(
            f"WebDAV 下载失败: {exc}",
        ) from exc
