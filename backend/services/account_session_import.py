"""Account session import policy shared independently of HTTP transport."""

from __future__ import annotations

import base64
from typing import TYPE_CHECKING, Any

from backend.utils.names import validate_storage_name

if TYPE_CHECKING:
    from backend.services.telegram import TelegramService

MAX_SESSION_UPLOAD_SIZE = 50 * 1024 * 1024
_ZIP_SIGNATURES = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")


class SessionPayloadTooLarge(ValueError):
    """Upload exceeds the session import size limit."""


def validate_session_import(account_name: str, payload: bytes | str) -> str:
    """Validate shared import inputs before opening a Telegram session."""
    if not account_name:
        raise ValueError("account_name is required")
    if not payload:
        raise ValueError(
            "No session payload provided (file or session_content is required)"
        )
    limit = (
        MAX_SESSION_UPLOAD_SIZE * 4 // 3
        if isinstance(payload, str)
        else MAX_SESSION_UPLOAD_SIZE
    )
    if len(payload) > limit:
        raise SessionPayloadTooLarge("Session payload exceeds 50MB limit")
    return validate_storage_name(account_name, field_name="account_name")


async def import_account_session(
    telegram: TelegramService,
    account_name: str,
    payload: bytes | str,
    *,
    session_type: str = "auto",
    force: bool = False,
    proxy: str | None = None,
    tdata_password: str | None = None,
    api_id: int | str | None = None,
    api_hash: str | None = None,
) -> dict[str, Any]:
    """Dispatch a normalized upload to the standard or Telegram Desktop importer."""
    if isinstance(payload, bytes):
        archive = payload
    else:
        try:
            archive = base64.b64decode(payload.strip())
        except ValueError:
            archive = b""
    if archive.startswith(_ZIP_SIGNATURES):
        return await telegram.import_tdata_session(
            account_name=account_name,
            zip_payload=archive,
            password=tdata_password,
            force=force,
            proxy=proxy,
            api_id=api_id,
            api_hash=api_hash,
        )
    return await telegram.import_session(
        account_name=account_name,
        payload=payload,
        session_type=session_type,
        force=force,
        proxy=proxy,
        api_id=api_id,
        api_hash=api_hash,
    )
