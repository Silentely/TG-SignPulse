from fastapi import APIRouter

from backend.api.routes import (
    account_cleanup,
    accounts,
    ai_group_reply,
    auth,
    batch,
    config,
    data_dict,
    debug_sessions,
    events,
    keyword_hits,
    logs,
    ops,
    passkeys,
    plugins,
    runtime,
    semantic,
    sign_tasks_v2,
    task_templates,
    user,
)

router = APIRouter()
router.include_router(auth.router, prefix="/auth", tags=["auth"])
router.include_router(user.router, prefix="/user", tags=["user"])
router.include_router(passkeys.router, tags=["passkeys"])
router.include_router(account_cleanup.router, prefix="/accounts", tags=["accounts"])
router.include_router(accounts.router, prefix="/accounts", tags=["accounts"])
# 旧版 /api/tasks 已移除；请使用 /sign-tasks
router.include_router(sign_tasks_v2.router, prefix="/sign-tasks", tags=["sign-tasks"])
router.include_router(
    ai_group_reply.router, prefix="/sign-tasks/ai-group-reply", tags=["sign-tasks"]
)
router.include_router(
    debug_sessions.router, prefix="/debug-sessions", tags=["debug-sessions"]
)
router.include_router(
    task_templates.router, prefix="/task-templates", tags=["task-templates"]
)
router.include_router(logs.router, prefix="/logs", tags=["logs"])
router.include_router(config.router, prefix="/config", tags=["config"])
router.include_router(events.router, prefix="/events", tags=["events"])
router.include_router(batch.router, prefix="/batch", tags=["batch"])
router.include_router(ops.router, prefix="/ops", tags=["ops"])
router.include_router(runtime.router, prefix="/runtime", tags=["runtime"])
router.include_router(
    keyword_hits.router, prefix="/keyword-hits", tags=["keyword-hits"]
)
router.include_router(plugins.router, prefix="/plugins", tags=["plugins"])
router.include_router(data_dict.router, prefix="/data-dict", tags=["data-dict"])
router.include_router(
    data_dict.presets_router, prefix="/data-dict-presets", tags=["data-dict"]
)
router.include_router(semantic.router)
