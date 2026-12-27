from __future__ import annotations

import logging
from typing import Any, Callable

from tg_signer.compat import errors
from tg_signer.core.client import _is_callback_data_invalid

logger = logging.getLogger(__name__)


def _log(
    log_func: Callable[..., Any] | None,
    msg: str,
    level: str = "INFO",
) -> None:
    if not log_func:
        return
    try:
        log_func(msg, level=level)
    except TypeError:
        try:
            log_func(msg, level)
        except TypeError:
            try:
                log_func(msg)
            except Exception:
                pass
    except Exception:
        pass


async def click_inline_button_unified(
    message: Any,
    button: Any,
    log_func: Callable[..., Any] | None = None,
    *,
    raise_on_error: bool = False,
) -> bool:
    """Click an inline button on a message in a unified, safe manner.

    Prioritizes button text, falling back to button callback_data.
    Guards against missing attributes without raising AttributeError or TypeError.
    Use raise_on_error to let the caller classify RPC failures other than DATA_INVALID.
    """
    if message is None or button is None:
        return False

    click = getattr(message, "click", None)
    if not callable(click):
        return False

    btn_text = getattr(button, "text", None)
    callback_data = getattr(button, "callback_data", None)
    target = (
        btn_text
        if (btn_text is not None and str(btn_text).strip() != "")
        else callback_data
    )

    if target is None:
        return False

    try:
        from tg_signer.core.operation_receipts import (
            ReplaySideEffectBlockedError,
            mark_operation_attempted,
        )

        mark_operation_attempted()
        res = await click(target)
        _log(log_func, "点击完成", level="INFO")
        return False if res is False else True
    except ReplaySideEffectBlockedError:
        raise
    except (AttributeError, TypeError):
        return False
    except (errors.RPCError, Exception) as exc:
        if _is_callback_data_invalid(exc):
            _log(
                log_func,
                "Message.click 也无法确认按钮回调，继续等待机器人后续消息确认",
                level="WARNING",
            )
        elif raise_on_error:
            raise
        else:
            _log(
                log_func,
                f"Message.click 无法确认按钮回调: {exc}",
                level="WARNING",
            )
        return False
