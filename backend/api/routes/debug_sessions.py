"""经过鉴权的交互式 PulseFlow 单步调试。"""

from contextlib import contextmanager

from fastapi import APIRouter, Depends, HTTPException

from backend.core.auth import get_current_user_optional
from backend.infrastructure.persistence.debug_sessions import (
    DebugConflict,
    DebugNotFound,
)
from backend.schemas.debug_session import (
    DebugCreate,
    DebugEdit,
    DebugExecute,
    DebugExport,
    DebugResolve,
    DebugSessionOut,
    DebugVersion,
)
from backend.services.debug_actions import copied_actions, export_actions
from backend.services.debug_sessions import DebugGone, DebugService
from backend.services.sign_task_templates import TaskTemplateStore
from backend.services.sign_tasks import get_sign_task_service
from backend.services.telegram import get_telegram_service
from tg_signer.config import ResolvedTaskTarget


def _require_debug_user(user=Depends(get_current_user_optional)):
    if user is None:
        raise HTTPException(
            401,
            "Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


router = APIRouter()


def _debug_service():
    return DebugService()


@contextmanager
def _translate_errors():
    try:
        yield
    except DebugNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except DebugConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except DebugGone as exc:
        raise HTTPException(410, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


def _load_actions(payload: DebugCreate):
    if payload.task_name is None and payload.template_id is None:
        return None, payload.resolved_target
    service = get_sign_task_service()
    if payload.task_name is not None:
        source = service.get_task(payload.task_name, account_name=payload.account_name)
    else:
        template = TaskTemplateStore(service.workdir).get_template(payload.template_id)
        source = template["fields"] if template else None
    if not source:
        raise DebugNotFound("任务或模板不存在")
    chats = [
        chat
        for chat in source.get("chats") or []
        if isinstance(chat, dict) and str(chat.get("chat_id")) == str(payload.chat_id)
    ]
    if not chats:
        raise DebugNotFound("任务或模板中不存在指定目标会话")
    if len(chats) != 1:
        raise ValueError("任务或模板中存在多个相同目标，请提供要调试的动作")
    chat = chats[0]
    hint = chat.get("resolved_target")
    target = payload.resolved_target or (
        ResolvedTaskTarget(**hint) if isinstance(hint, dict) else None
    )
    return copied_actions(chat), target


@router.post("", response_model=DebugSessionOut, status_code=201)
def create_debug_session(
    payload: DebugCreate,
    user=Depends(_require_debug_user),
    service: DebugService = Depends(_debug_service),
):
    with _translate_errors():
        if not get_telegram_service().account_exists(payload.account_name):
            raise DebugNotFound("Telegram 账号不存在")
        actions, target = _load_actions(payload)
        return service.create(
            user.id, payload.copy(update={"resolved_target": target}), actions=actions
        )


@router.get("/{session_id}", response_model=DebugSessionOut)
def get_debug_session(
    session_id: str,
    user=Depends(_require_debug_user),
    service: DebugService = Depends(_debug_service),
):
    with _translate_errors():
        return service.get(user.id, session_id)


@router.put("/{session_id}/actions", response_model=DebugSessionOut)
def edit_debug_actions(
    session_id: str,
    payload: DebugEdit,
    user=Depends(_require_debug_user),
    service: DebugService = Depends(_debug_service),
):
    with _translate_errors():
        return service.edit(user.id, session_id, payload)


@router.post("/{session_id}/step", response_model=DebugSessionOut)
async def execute_debug_step(
    session_id: str,
    payload: DebugExecute,
    user=Depends(_require_debug_user),
    service: DebugService = Depends(_debug_service),
):
    with _translate_errors():
        return await service.step(user.id, session_id, payload)


@router.post("/{session_id}/resolve", response_model=DebugSessionOut)
def resolve_debug_step(
    session_id: str,
    payload: DebugResolve,
    user=Depends(_require_debug_user),
    service: DebugService = Depends(_debug_service),
):
    with _translate_errors():
        return service.resolve(user.id, session_id, payload)


@router.post("/{session_id}/cancel", response_model=DebugSessionOut)
def cancel_debug_session(
    session_id: str,
    payload: DebugVersion,
    user=Depends(_require_debug_user),
    service: DebugService = Depends(_debug_service),
):
    with _translate_errors():
        return service.cancel(user.id, session_id, payload)


@router.get(
    "/{session_id}/export", response_model=DebugExport, response_model_exclude_none=True
)
def export_debug_session(
    session_id: str,
    user=Depends(_require_debug_user),
    service: DebugService = Depends(_debug_service),
):
    with _translate_errors():
        session = service.get(user.id, session_id)
        if session.status == "expired":
            raise DebugGone("调试会话已过期")
        return DebugExport(
            chat_id=session.chat_id,
            resolved_target=session.resolved_target,
            **export_actions(session.chat_id, session.actions),
        )
