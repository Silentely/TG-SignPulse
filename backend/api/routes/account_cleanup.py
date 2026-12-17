"""Authenticated manual cleanup with durable, at-most-once request receipts."""

from __future__ import annotations

import json
import math
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, StrictInt, root_validator, validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.core.auth import get_current_user
from backend.core.database import get_db
from backend.models.account_cleanup import AccountCleanupReceipt
from backend.models.user import User
from backend.services.telegram import get_telegram_service
from backend.utils.account_locks import AccountLockTimeout
from backend.utils.names import validate_storage_name
from backend.utils.time import utc_now
from tg_signer.core.gateway.rate_limit import FloodWaitActiveError

router = APIRouter()


class CleanupItem(BaseModel):
    account_name: str
    target_id: StrictInt
    operation: Literal["leave_chat", "block_user"]

    @validator("account_name")
    def validate_account_name(cls, value):
        return validate_storage_name(value, field_name="account_name")

    @validator("target_id")
    def validate_target_id(cls, value):
        if not 0 < abs(value) <= 2**53 - 1:
            raise ValueError("target_id 必须是非零 JavaScript 安全整数")
        return value

    class Config:
        extra = "forbid"


class CleanupTarget(BaseModel):
    id: int
    title: str
    type: Literal["group", "supergroup", "forum", "channel", "bot", "private"]
    operation: Literal["leave_chat", "block_user"]


class CleanupTargetsResponse(BaseModel):
    targets: list[CleanupTarget]


class CleanupResult(CleanupItem):
    status: Literal["success", "failed", "cooldown", "manual_review"]
    code: str
    message: str
    retry_after_seconds: float | None = None


class CleanupReceiptResponse(BaseModel):
    request_id: UUID
    results: list[CleanupResult]


class CleanupExecuteRequest(BaseModel):
    request_id: UUID
    confirmed: Literal[True]
    items: list[CleanupItem] = Field(..., min_items=1, max_items=100)

    @validator("confirmed", pre=True)
    def require_explicit_confirmation(cls, value):
        if value is not True:
            raise ValueError("请明确确认清理操作")
        return value

    @root_validator(skip_on_failure=True)
    def reject_duplicates(cls, values):
        keys = [(i.account_name, i.target_id, i.operation) for i in values["items"]]
        if len(keys) != len(set(keys)):
            raise ValueError("清理目标重复")
        return values

    class Config:
        extra = "forbid"


def _receipt_payload(receipt: AccountCleanupReceipt) -> dict:
    return {
        "request_id": receipt.request_id,
        "results": json.loads(receipt.results_json),
    }


def _existing_payload(receipt, user_id: int, items_json: str) -> dict:
    if receipt.user_id != user_id or receipt.items_json != items_json:
        raise HTTPException(status_code=409, detail="清理请求编号已使用，请核对原回执")
    return _receipt_payload(receipt)


@router.get("/{account_name}/cleanup/targets", response_model=CleanupTargetsResponse)
async def list_cleanup_targets(
    account_name: str, current_user: User = Depends(get_current_user)
):
    try:
        account_name = validate_storage_name(account_name, field_name="account_name")
        targets = await get_telegram_service().list_cleanup_targets(account_name)
        return {"targets": targets}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="账号无效或不存在") from exc
    except AccountLockTimeout as exc:
        raise HTTPException(status_code=409, detail="账号正在使用，请稍后重试") from exc
    except FloodWaitActiveError as exc:
        retry_after = max(1, math.ceil(exc.retry_after_seconds))
        raise HTTPException(
            status_code=429,
            detail="账号处于 Telegram 冷却中，请稍后重试",
            headers={"Retry-After": str(retry_after)},
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=502, detail="获取清理目标失败，请稍后重试"
        ) from exc


@router.get(
    "/cleanup/receipts/{request_id}",
    response_model=CleanupReceiptResponse,
    response_model_exclude_none=True,
)
async def get_cleanup_receipt(
    request_id: UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    receipt = db.get(AccountCleanupReceipt, str(request_id))
    if receipt is None or receipt.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="清理回执不存在")
    return _receipt_payload(receipt)


@router.post(
    "/cleanup/execute",
    response_model=CleanupReceiptResponse,
    response_model_exclude_none=True,
)
async def execute_cleanup(
    body: CleanupExecuteRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    request_id = str(body.request_id)
    items = [item.dict() for item in body.items]
    items_json = json.dumps(items, ensure_ascii=False, sort_keys=True)
    existing = db.get(AccountCleanupReceipt, request_id)
    if existing is not None:
        return _existing_payload(existing, current_user.id, items_json)

    # Commit the claim before the first RPC. A crash, cancellation or concurrent
    # retry must preserve uncertainty and must never cause an automatic resend.
    results = [
        {
            **item,
            "status": "manual_review",
            "code": "RESULT_UNCONFIRMED",
            "message": "执行结果尚未确认，请查询回执并人工核查 Telegram 状态",
        }
        for item in items
    ]
    receipt = AccountCleanupReceipt(
        request_id=request_id,
        user_id=current_user.id,
        items_json=items_json,
        results_json=json.dumps(results, ensure_ascii=False),
        created_at=utc_now(),
    )
    db.add(receipt)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.get(AccountCleanupReceipt, request_id)
        if existing is None:
            raise
        return _existing_payload(existing, current_user.id, items_json)

    service = get_telegram_service()
    for index, item in enumerate(items):
        try:
            result = await service.execute_cleanup_item(
                item["account_name"], item["target_id"], item["operation"]
            )
        except Exception:
            # The durable default also covers unexpected failures without
            # exposing session details or guessing whether Telegram applied it.
            result = results[index]
        results[index] = result
        receipt.results_json = json.dumps(results, ensure_ascii=False)
        db.commit()
    return _receipt_payload(receipt)
