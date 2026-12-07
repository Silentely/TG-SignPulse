"""Resolve Telegram chat avatars with a cache shared across accounts."""

import shutil
import time


async def get_cached_chat_avatar(account_name: str, chat_id: int) -> bytes | None:
    """Try cached and remote avatars, falling back to other available accounts."""
    from backend.core.config import get_settings
    from backend.services import avatar_cache

    settings = get_settings()
    avatar_cache_dir = settings.resolve_workdir() / "avatars" / "chats"
    avatar_cache_dir.mkdir(parents=True, exist_ok=True)

    # Use chat_id-based cache (avatar is global per chat, not per account)
    cache_file = avatar_cache_dir / f"chat_{chat_id}.jpg"
    no_avatar_marker = avatar_cache_dir / f"chat_{chat_id}.no_avatar"

    # Legacy account-specific cache files (for backward compatibility)
    legacy_cache_file = avatar_cache_dir / f"{account_name}_{chat_id}.jpg"

    # If no-avatar marker is recent (7 days), return 404
    if avatar_cache.marker_hits_no_avatar(no_avatar_marker):
        return None

    # If chat-level cache exists and is fresh, use it
    cached = avatar_cache.read_cached_avatar(cache_file)
    if cached is not None:
        return cached

    # If legacy account-specific cache exists, migrate it to chat-level
    if legacy_cache_file.exists():
        age = time.time() - legacy_cache_file.stat().st_mtime
        if age < avatar_cache.AVATAR_CACHE_TTL_SECONDS:
            try:
                shutil.copy2(legacy_cache_file, cache_file)
            except Exception:
                # 拷贝失败（源被并发删除/无权限）时继续走下载分支，避免 500
                cache_file.unlink(missing_ok=True)
            else:
                migrated = avatar_cache.read_avatar_file(cache_file)
                if migrated is not None:
                    return migrated

    # Try to download avatar - first with the requested account, then fall back
    from backend.services.telegram import get_telegram_service
    from backend.utils.tg_session import list_account_names

    telegram_service = get_telegram_service()
    accounts_to_try = [account_name]
    # Add other accounts as fallback
    try:
        all_accounts = list_account_names()
        for acc in all_accounts:
            if acc and acc != account_name and acc not in accounts_to_try:
                accounts_to_try.append(acc)
    except Exception:
        pass

    # 至少一个账号明确返回空（而非全部瞬时异常）才判定"无头像"
    saw_no_avatar = False
    for try_account in accounts_to_try:
        try:
            avatar_bytes = await avatar_cache.get_avatar_bytes(
                cache_file,
                no_avatar_marker,
                lambda a=try_account: telegram_service.download_chat_avatar(a, chat_id),
            )
            if avatar_bytes:
                return avatar_bytes
            saw_no_avatar = True
        except Exception:
            # 瞬时错误：换账号重试，不据此判定无头像
            continue

    # 全部账号都异常时不写标记，避免瞬时故障污染 7 天缓存
    if saw_no_avatar:
        try:
            avatar_cache.mark_no_avatar(no_avatar_marker)
        except Exception:
            pass

    return None
