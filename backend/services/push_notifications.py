from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import re
import sys
from datetime import datetime
from typing import Any, Dict, Iterable, Optional
from urllib.parse import quote, urlparse

import httpx

from backend.utils.time import utc_now_iso_z_seconds

logger = logging.getLogger("backend.push_notifications")

_RE_BOT_TOKEN = re.compile(r"bot\d+:[A-Za-z0-9_-]+")
_RE_URL_SECRET = re.compile(
    r"""([?&](?:key|token|access_token|sendkey|secret)=)[^\s&\x27\x22]+""",
    re.IGNORECASE,
)
_RE_FEISHU_PATH_SECRET = re.compile(
    r"(https?://[^/]+/open-apis/bot/v2/hook/)[^/\s\x27\x22?#]+",
    re.IGNORECASE,
)
_RE_DISCORD_PATH_SECRET = re.compile(
    r"(https?://[^/]+/api/webhooks/\d+/)[^/\s\x27\x22?#]+",
    re.IGNORECASE,
)
_RE_BARK_PATH_SECRET = re.compile(
    r"(https?://(?:api\.)?day\.app/)[^/\s\x27\x22?#]+",
    re.IGNORECASE,
)
_RE_SLACK_PATH_SECRET = re.compile(
    r"(https?://hooks\.slack\.com/services/)[^/\s\x27\x22?#]+",
    re.IGNORECASE,
)
# 仅有 scheme://host 的 URL 前缀；用于按已知目标地址掩码其后的路径与 query
_RE_URL_HOST = re.compile(r"https?://[^/\s\x27\x22?#]+", re.IGNORECASE)


def sanitize_push_error(exc: Any, *, secret_urls: Iterable[Optional[str]] = ()) -> str:
    """脱敏推送异常信息中的 Telegram Bot Token 及 URL 密钥，防止泄露至日志。

    固定规则覆盖 Telegram / 企微 / 钉钉 / 飞书 / Discord 与官方 Bark 域名；
    ``secret_urls`` 供调用方传入本次实际推送的目标地址，命中时按整个 host 掩码其后
    的路径与 query，覆盖自建 Bark 服务器、自定义推送地址等密钥位于路径段、
    固定规则无法识别的场景。
    """
    text = str(exc)
    for raw_url in secret_urls:
        host_match = _RE_URL_HOST.match(str(raw_url or "").strip())
        if host_match is None:
            continue
        host = host_match.group(0)
        if host in text:
            text = re.sub(
                rf"{re.escape(host)}[^\s\x27\x22]*", f"{host}/[REDACTED]", text
            )
    text = _RE_BOT_TOKEN.sub("bot[REDACTED]", text)
    text = _RE_URL_SECRET.sub(r"\g<1>[REDACTED]", text)
    text = _RE_FEISHU_PATH_SECRET.sub(r"\g<1>[REDACTED]", text)
    text = _RE_DISCORD_PATH_SECRET.sub(r"\g<1>[REDACTED]", text)
    text = _RE_BARK_PATH_SECRET.sub(r"\g<1>[REDACTED]", text)
    text = _RE_SLACK_PATH_SECRET.sub(r"\g<1>[REDACTED]", text)
    return text


# Telegram Bot API 单条消息上限；留余量避免 parse_mode=HTML 时超限报错
_TG_MSG_LIMIT = 3900

# 推送通道共享 HTTP 客户端：签到成败/关键词命中通知是热点路径，
# 每条通知新建 AsyncClient 会重复 TCP+TLS 握手；进程内复用同一连接池。
_PUSH_HTTP_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
_PUSH_HTTP_LIMITS = httpx.Limits(max_keepalive_connections=5, max_connections=10)
_shared_http_client: Optional[httpx.AsyncClient] = None
_shared_http_client_loop: Optional[asyncio.AbstractEventLoop] = None

_shared_tg_client: Optional[httpx.AsyncClient] = None
_shared_tg_client_proxy: Optional[str] = None
_shared_tg_client_loop: Optional[asyncio.AbstractEventLoop] = None
_pending_close_tasks: set[asyncio.Task[Any]] = set()


def _schedule_client_aclose(
    client: httpx.AsyncClient, loop: asyncio.AbstractEventLoop
) -> None:
    """在同一事件循环内受跟踪地关闭被替换的共享 HTTP 客户端。"""
    try:
        task = loop.create_task(client.aclose(), name="push-http-aclose")
    except Exception:
        return
    _pending_close_tasks.add(task)

    def _on_done(done: asyncio.Task[Any]) -> None:
        _pending_close_tasks.discard(done)
        if done.cancelled():
            return
        try:
            exc = done.exception()
        except asyncio.CancelledError:
            return
        if exc is not None:
            logger.debug("后台关闭推送共享 HTTP 客户端失败: %s", exc)

    task.add_done_callback(_on_done)


def _get_shared_http_client() -> httpx.AsyncClient:
    """获取共享客户端；按事件循环缓存，换 loop（如测试隔离）时自动重建。"""
    global _shared_http_client, _shared_http_client_loop
    loop = asyncio.get_running_loop()
    client = _shared_http_client
    if (
        client is None
        or getattr(client, "is_closed", True)
        or _shared_http_client_loop is not loop
    ):
        # 旧客户端归属其它事件循环：在当前 loop 上 schedule aclose() 会操作
        # 跨 loop 的 transport，属于未定义行为。这里直接丢弃引用交给 GC，
        # 有序释放统一走 close_shared_http_client()。
        client = httpx.AsyncClient(timeout=_PUSH_HTTP_TIMEOUT, limits=_PUSH_HTTP_LIMITS)
        _shared_http_client = client
        _shared_http_client_loop = loop
    return client


def _get_shared_telegram_client(proxy_url: Optional[str] = None) -> httpx.AsyncClient:
    """获取专用于 Telegram Bot API 的共享客户端；当代理设置变动或 loop 切换时自动重建。"""
    global _shared_tg_client, _shared_tg_client_proxy, _shared_tg_client_loop
    loop = asyncio.get_running_loop()
    client = _shared_tg_client
    if (
        client is None
        or getattr(client, "is_closed", True)
        or _shared_tg_client_loop is not loop
        or _shared_tg_client_proxy != proxy_url
    ):
        # 仅在同事件循环代理变更时调度受跟踪关闭；跨 loop 替换不操作旧 loop transport
        if (
            client is not None
            and not getattr(client, "is_closed", True)
            and _shared_tg_client_loop is loop
        ):
            _schedule_client_aclose(client, loop)
        client = httpx.AsyncClient(
            proxy=proxy_url,
            timeout=_PUSH_HTTP_TIMEOUT,
            limits=_PUSH_HTTP_LIMITS,
        )
        _shared_tg_client = client
        _shared_tg_client_proxy = proxy_url
        _shared_tg_client_loop = loop
    return client


async def close_shared_http_client(timeout: float = 3.0) -> None:
    """进程关闭时释放共享连接池并排空挂起的 aclose 任务（backend.main.on_shutdown 调用）。"""
    global _shared_http_client, _shared_http_client_loop
    global _shared_tg_client, _shared_tg_client_proxy, _shared_tg_client_loop

    for c in (_shared_http_client, _shared_tg_client):
        if c is not None and not getattr(c, "is_closed", True):
            try:
                await c.aclose()
            except Exception:
                logger.debug("关闭推送共享 HTTP 客户端失败", exc_info=True)
    _shared_http_client = None
    _shared_http_client_loop = None
    _shared_tg_client = None
    _shared_tg_client_proxy = None
    _shared_tg_client_loop = None

    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None

    pending = [
        t
        for t in list(_pending_close_tasks)
        if not t.done() and (current_loop is None or t.get_loop() is current_loop)
    ]
    if pending:
        try:
            await asyncio.wait_for(
                asyncio.gather(*pending, return_exceptions=True),
                timeout=max(0.1, float(timeout)),
            )
        except asyncio.TimeoutError:
            for t in pending:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
    for t in list(_pending_close_tasks):
        if t.done():
            _pending_close_tasks.discard(t)


def _html_escape(value: Any) -> str:
    """转义 HTML 特殊字符，供 parse_mode=HTML 通知文本使用。"""
    return str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _safe_msg_truncate(text: str, parse_mode: Optional[str] = None) -> str:
    """截断到 Telegram 消息上限，HTML 模式下保持标签闭合。

    parse_mode=HTML 时若截断点落在标签内部或存在未闭合标签，
    Telegram 会返回 400；这里用标签栈找到最后一个平衡位置回退，
    保证输出不包含未闭合标签。
    """
    if len(text) <= _TG_MSG_LIMIT:
        return text
    if parse_mode != "HTML":
        return text[:_TG_MSG_LIMIT]

    head = text[:_TG_MSG_LIMIT]
    stack: list[str] = []
    safe_pos = 0  # 最后一次标签栈为空（或自闭合）后的位置
    i = 0
    while True:
        lt = head.find("<", i)
        if lt == -1:
            break
        gt = head.find(">", lt)
        if gt == -1:
            break  # 到头部末尾仍未见闭合，视为残缺，回退
        tag = head[lt : gt + 1]
        if tag.startswith("</"):
            name = tag[2:-1].strip().split(" ")[0]
            if stack and stack[-1] == name:
                stack.pop()
                if not stack:
                    safe_pos = gt + 1
        elif tag.endswith("/>"):
            safe_pos = gt + 1
        else:
            name = tag[1:-1].strip().split(" ")[0]
            stack.append(name)
        i = gt + 1

    if not stack:
        return head
    if safe_pos == 0:
        # 没有任何平衡点（头部即为残缺标签），退回纯截断并剥离残缺标签
        import re as _re

        return _re.sub(r"<[^>]*$", "", head)
    return head[:safe_pos]


def build_html_notification(
    *,
    title: str,
    fields: list[tuple[str, str]],
    footer: str = "",
) -> str:
    """构建 Telegram HTML 格式通知文本。

    - 标题加粗，字段标签加粗、值用等宽 code，整体逐行累积。
    - 字段值先按原始文本截断再转义，避免截断点切开 HTML 实体
      （如 &amp; 被切成 &am）导致 parse_mode=HTML 解析失败。
    - 返回的文本配合 parse_mode="HTML" 发送，长度不超过 _TG_MSG_LIMIT。
    """
    lines = [f"<b>{_html_escape(title)}</b>"]
    for label, value in fields:
        if not value:
            continue
        lines.append(
            f"<b>{_html_escape(label)}</b>: <code>{_html_escape(str(value)[:2000])}</code>"
        )
    if footer:
        lines.append(_html_escape(str(footer)[:2000]))

    text = ""
    truncated = False
    for line in lines:
        if len(text) + len(line) + 1 > _TG_MSG_LIMIT:
            truncated = True
            break
        text = f"{text}\n{line}" if text else line
    if truncated:
        # 丢弃后续行时必须显式标记，否则用户会把残缺内容当作完整内容
        # （尤其「建议」与日志尾巴被静默吃掉时，通知会失去排障价值）
        marker = "…（内容过长已截断，详情见面板日志）"
        while text and len(text) + len(marker) + 1 > _TG_MSG_LIMIT:
            head, sep, _ = text.rpartition("\n")
            if not sep:
                # 单行即占满预算：直接退回纯标记，避免空转
                text = ""
                break
            text = head
        text = f"{text}\n{marker}" if text else marker
    return text


def _as_int_or_none(value: Any) -> Optional[int]:
    try:
        if value is None or str(value).strip() == "":
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _bot_config(settings: Dict[str, Any]) -> tuple[str, str, Optional[int]]:
    """统一读取 Bot 通知凭据：token / chat_id 去空白，话题 ID 容错解析。

    供关键词推送、登录通知、任务成败通知等共用，避免各处重复魔法键读取。
    """
    token = (settings.get("telegram_bot_token") or "").strip()
    chat_id = (settings.get("telegram_bot_chat_id") or "").strip()
    thread_id = _as_int_or_none(settings.get("telegram_bot_message_thread_id"))
    return token, chat_id, thread_id


def is_in_quiet_hours(settings: Dict[str, Any], now: Optional[datetime] = None) -> bool:
    """判断当前是否处于通知静默时段（支持跨午夜，兼容 HH:MM 与 HH:MM:SS）。"""
    if not settings.get("telegram_bot_quiet_hours_enabled"):
        return False
    from backend.utils.time_window import parse_hhmm, resolve_tz

    start_t = parse_hhmm(settings.get("telegram_bot_quiet_hours_start") or "23:00")
    end_t = parse_hhmm(settings.get("telegram_bot_quiet_hours_end") or "07:00")
    if start_t is None or end_t is None:
        return False
    start_m = start_t.hour * 60 + start_t.minute
    end_m = end_t.hour * 60 + end_t.minute
    if start_m == end_m:
        return False

    tz_name = str(settings.get("timezone") or "UTC")
    tz = resolve_tz(tz_name)
    current = now or datetime.now(tz)
    if current.tzinfo is None:
        current = current.replace(tzinfo=tz)
    else:
        current = current.astimezone(tz)
    minutes = current.hour * 60 + current.minute
    if start_m < end_m:
        return start_m <= minutes < end_m
    return minutes >= start_m or minutes < end_m


async def send_telegram_bot_message(
    *,
    bot_token: str,
    chat_id: str,
    text: str,
    message_thread_id: Optional[int] = None,
    parse_mode: Optional[str] = None,
    proxy: Optional[str] = None,
) -> None:
    payload: Dict[str, Any] = {
        "chat_id": chat_id,
        "text": _safe_msg_truncate(text, parse_mode),
        "disable_web_page_preview": False,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if message_thread_id is not None:
        payload["message_thread_id"] = message_thread_id

    effective_proxy = proxy
    if effective_proxy is None:
        try:
            from backend.services.config import get_config_service

            effective_proxy = get_config_service().get_global_proxy()
        except Exception:
            effective_proxy = None

    proxy_url: Optional[str] = None
    if effective_proxy:
        from backend.utils.proxy import format_proxy_url

        proxy_url = format_proxy_url(effective_proxy)

    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    # Retry once only when connection establishment/pool acquisition failed.
    # A timeout after sending or HTTP 5xx can follow remote acceptance.
    last_exc: Optional[Exception] = None
    for attempt in (1, 2):
        try:
            client = _get_shared_telegram_client(proxy_url=proxy_url)
            response = await client.post(url, json=payload)
            response.raise_for_status()
            if hasattr(response, "json") and callable(response.json):
                try:
                    data = response.json()
                    if isinstance(data, dict) and not data.get("ok", True):
                        desc = data.get("description", "Telegram API returned ok=false")
                        raise RuntimeError(f"Telegram Bot API error: {desc}")
                except (ValueError, TypeError):
                    pass
            return
        except (httpx.RequestError, httpx.HTTPStatusError) as exc:
            # Only a connection/pool failure proves no request was accepted.
            # Read/write failures and HTTP 5xx are ambiguous and must not replay.
            if not isinstance(
                exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
            ):
                raise
            last_exc = exc
            if attempt == 1:
                logger.warning(
                    "Telegram 通知发送失败，准备重试: %s", sanitize_push_error(exc)
                )
                await asyncio.sleep(1.0)
    assert last_exc is not None
    raise last_exc


def _validate_push_target_url(url: str) -> None:
    """校验外部 Webhook 推送地址仅指向公网，防止 SSRF 探测内网与云元数据泄露。

    复用 tg_signer.utils.validate_public_http_url 的白名单式校验：
    解析出的所有候选地址（含 IPv4-mapped、6to4、Teredo 内嵌 IPv4）必须全部为
    is_global 的公网地址，否则抛 ValueError。
    """
    from tg_signer.utils import validate_public_http_url

    if not url or not (url.startswith("http://") or url.startswith("https://")):
        raise ValueError("URL 格式无效，必须以 http:// 或 https:// 开头")
    validate_public_http_url(url)


def _resolve_pinned_push_target(
    url: str,
) -> tuple[str, dict[str, str], dict[str, Any]]:
    """校验外部 Webhook 推送地址仅指向公网，并返回 (pinned_url, headers, extensions) 防范 DNS 重绑定 SSRF。"""
    from tg_signer.utils import validate_public_http_url

    if not url or not (url.startswith("http://") or url.startswith("https://")):
        raise ValueError("URL 格式无效，必须以 http:// 或 https:// 开头")
    pinned_ip, hostname = validate_public_http_url(url)
    parsed_url = urlparse(url)
    default_port = {"http": 80, "https": 443}.get(parsed_url.scheme)
    host_for_url = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
    netloc = (
        host_for_url if parsed_url.port is None else f"{host_for_url}:{parsed_url.port}"
    )
    if parsed_url.username:
        credential = parsed_url.username
        if parsed_url.password:
            credential = f"{credential}:{parsed_url.password}"
        netloc = f"{credential}@{netloc}"
    pinned_url = parsed_url._replace(netloc=netloc).geturl()
    formatted_host = (
        f"[{hostname}]"
        if ":" in hostname and not hostname.startswith("[")
        else hostname
    )
    host_header = (
        formatted_host
        if parsed_url.port in (None, default_port)
        else f"{formatted_host}:{parsed_url.port}"
    )
    headers = {"Host": host_header}
    extensions = {"sni_hostname": hostname} if parsed_url.scheme == "https" else {}
    return pinned_url, headers, extensions


async def _http_post_retry_once(
    *,
    url: str,
    channel: str,
    json_body: Optional[dict] = None,
    timeout: float = 10.0,
    method: str = "POST",
) -> httpx.Response:
    """Retry once only before sending: connect/pool failures.

    HTTP 5xx and read/write failures have unknown delivery and are never replayed.
    The historical helper name and signature remain compatible.
    """
    # 统一单次公网校验与 IP 钉扎，防止 DNS 重绑定 SSRF；校验失败严格 fail-closed
    target_url, headers, extensions = _resolve_pinned_push_target(url)

    last_exc: Optional[Exception] = None
    for attempt in (1, 2):
        try:
            client = _get_shared_http_client()
            if method == "GET":
                response = await client.get(
                    target_url,
                    headers=headers or None,
                    extensions=extensions or None,
                    timeout=timeout,
                )
            else:
                response = await client.post(
                    target_url,
                    json=json_body,
                    headers=headers or None,
                    extensions=extensions or None,
                    timeout=timeout,
                )
            response.raise_for_status()
            return response
        except (httpx.RequestError, httpx.HTTPStatusError) as exc:
            # Only a connection/pool failure proves no request was accepted.
            # Read/write failures and HTTP 5xx are ambiguous and must not replay.
            if not isinstance(
                exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
            ):
                raise
            last_exc = exc
            if attempt == 1:
                logger.warning(
                    "%s 通知发送失败，准备重试: %s",
                    channel,
                    sanitize_push_error(exc, secret_urls=(url, target_url)),
                )
                await asyncio.sleep(1.0)
    assert last_exc is not None
    raise last_exc


async def send_keyword_push(settings: Dict[str, Any], payload: Dict[str, Any]) -> None:
    # 与失败/成功/账号失效/登录/备份通知一致：静默时段内跳过关键词命中推送，
    # 避免高频命中通道在夜间打扰；跳过时留 debug 日志便于排障
    if is_in_quiet_hours(settings):
        logger.debug("关键词命中推送处于静默时段，跳过推送")
        return
    channel = (settings.get("keyword_monitor_push_channel") or "telegram").strip()
    title = str(payload.get("title") or "TG-SignPulse 关键词命中")
    body = str(payload.get("body") or "")
    url = str(payload.get("url") or "")
    # 多通道标题统一带状态 emoji，避免各通道展示不一致
    if not title.startswith("🔔"):
        title = f"🔔 {title}"

    if channel in ("server_chan", "server酱"):
        sendkey = (
            settings.get("keyword_monitor_server_chan_send_key")
            or settings.get("server_chan_send_key")
            or ""
        ).strip()
        if not sendkey:
            logger.warning("Server酱 sendkey 未配置")
            return
        from tg_signer.notification.server_chan import sc_send

        await sc_send(sendkey, title, desp=body)
        return

    if channel == "telegram":
        bot_token, chat_id, thread_id = _bot_config(settings)
        if not bot_token or not chat_id:
            logger.warning("关键词监听 Telegram 通知未配置")
            return
        fields: list[tuple[str, str]] = [
            ("时间 (UTC)", utc_now_iso_z_seconds()),
            ("账号", payload.get("account_name") or ""),
            ("任务", payload.get("task_name") or ""),
            ("关键词", payload.get("keyword") or ""),
            ("会话", payload.get("chat_title") or ""),
        ]
        sender = payload.get("sender")
        if sender:
            fields.append(("发送者", str(sender)))
        # Telegram 用结构化字段承载 账号/任务/关键词/会话，footer 只放命中原文，
        # 避免与 body（含 任务/会话/关键词 行的完整文本）重复展示
        footer = str(payload.get("text") or body or "")
        text = build_html_notification(
            title=title,
            fields=fields,
            footer=footer,
        )
        if url:
            text += f"\n\n🔗 链接: {_html_escape(url)}"
        await send_telegram_bot_message(
            bot_token=bot_token,
            chat_id=chat_id,
            text=text,
            message_thread_id=thread_id,
            parse_mode="HTML",
        )
        return

    if channel == "bark":
        bark_url = (settings.get("keyword_monitor_bark_url") or "").strip()
        if not bark_url:
            logger.warning("关键词监听 Bark 地址未配置")
            return
        data = {"title": title, "body": body}
        if url:
            data["url"] = url
        await _http_post_retry_once(url=bark_url, channel="Bark", json_body=data)
        return

    custom_url = (settings.get("keyword_monitor_custom_url") or "").strip()
    if not custom_url:
        logger.warning("关键词监听自定义推送地址未配置")
        return

    request_payload = dict(payload)
    request_payload["title"] = title
    request_payload["body"] = body
    request_payload["url"] = url

    if any(token in custom_url for token in ("{title}", "{body}", "{url}")):
        final_url = (
            custom_url.replace("{title}", quote(title))
            .replace("{body}", quote(body))
            .replace("{url}", quote(url))
        )
        await _http_post_retry_once(url=final_url, channel="自定义推送", method="GET")
        return

    await _http_post_retry_once(
        url=custom_url, channel="自定义推送", json_body=request_payload
    )


async def send_login_notification(
    settings: Dict[str, Any],
    *,
    username: str,
    ip_address: str,
) -> None:
    if not settings.get("telegram_bot_notify_enabled"):
        return
    if not settings.get("telegram_bot_login_notify_enabled"):
        return
    if is_in_quiet_hours(settings):
        return

    bot_token, chat_id, thread_id = _bot_config(settings)
    if not bot_token or not chat_id:
        logger.warning("Telegram 登录通知未配置")
        return

    text = build_html_notification(
        title="🔐 TG-SignPulse 登录成功通知",
        fields=[
            ("时间 (UTC)", utc_now_iso_z_seconds()),
            ("用户", username or ""),
            ("IP", ip_address or "未知"),
        ],
    )
    # 登录通知由 FastAPI 后台任务触发，异常若逃逸会由 ASGI 服务器打出含
    # Bot Token 的完整 traceback，故此处就地吞掉并按脱敏文本告警
    try:
        await send_telegram_bot_message(
            bot_token=bot_token,
            chat_id=chat_id,
            text=text,
            message_thread_id=thread_id,
            parse_mode="HTML",
        )
    except Exception as exc:
        logger.warning("Telegram 登录通知发送失败: %s", sanitize_push_error(exc))


async def send_outbox_telegram_message(
    *,
    event_type: str,
    account_name: str = "",
    task_name: str = "",
    run_id: str | None = None,
    aggregate_status: str = "",
    **message_kwargs: Any,
) -> str:
    """Record one run/event/channel receipt while keeping message bodies ephemeral.

    Legacy callers without a run ID receive a fresh event identity. Callers that
    retry the same event must pass its original run ID for durable deduplication.
    """
    from uuid import uuid4

    from backend.services.notification_outbox import (
        NotificationDeliveryError,
        NotificationOutbox,
        make_notification_envelope,
    )

    envelope = make_notification_envelope(
        event_type=event_type,
        account_name=account_name,
        task_name=task_name,
        run_id=run_id or str(uuid4()),
        aggregate_status=aggregate_status,
        payload={
            key: value for key, value in message_kwargs.items() if key != "bot_token"
        },
    )
    box = NotificationOutbox()
    # Destinations are hashed so changing a recipient is a separate channel,
    # without storing chat IDs or credentials in the outbox.
    import hashlib
    import json

    target = json.dumps(
        [message_kwargs.get("chat_id"), message_kwargs.get("message_thread_id")]
    )
    channel = "telegram:" + hashlib.sha256(target.encode()).hexdigest()[:24]
    box.enqueue_notification(envelope, channel)
    state = await box.deliver_notification(
        envelope.notification_id,
        channel,
        lambda: send_telegram_bot_message(**message_kwargs),
    )
    if state != "sent":
        logger.warning(
            "Notification %s channel=%s delivery=%s",
            envelope.notification_id,
            channel,
            state,
        )
        raise NotificationDeliveryError(envelope.notification_id, state)
    return state


async def send_task_success_notification(
    settings: Dict[str, Any],
    *,
    account_name: str,
    task_name: str,
    message: str = "",
    run_id: str | None = None,
    aggregate_status: str = "success",
) -> None:
    """任务成功时的 Bot 通知。"""
    if not settings.get("telegram_bot_notify_enabled"):
        return
    if not settings.get("telegram_bot_task_success_enabled"):
        return
    if is_in_quiet_hours(settings):
        return

    bot_token, chat_id, thread_id = _bot_config(settings)
    if not bot_token or not chat_id:
        return

    fields = [
        ("时间 (UTC)", utc_now_iso_z_seconds()),
        ("账号", account_name),
        ("任务", task_name),
        ("摘要", str(message)[:500] or "已完成"),
    ]
    text = build_html_notification(
        title=f"✅ {account_name} · {task_name} 执行成功",
        fields=fields,
    )
    await send_outbox_telegram_message(
        event_type="task_success",
        account_name=account_name,
        task_name=task_name,
        run_id=run_id,
        aggregate_status=aggregate_status,
        bot_token=bot_token,
        chat_id=chat_id,
        text=text,
        message_thread_id=thread_id,
        parse_mode="HTML",
    )


async def send_auto_backup_failure_notification(
    settings: Dict[str, Any],
    *,
    error: str,
    detail: str = "",
    run_id: str | None = None,
) -> None:
    """自动备份失败时的 Bot 通知（打包失败或 WebDAV 上传失败）。

    仅依赖通知总开关 + 已配置 Token/Chat；不绑定任务失败开关
    （备份是运维事件，与签到任务失败相互独立）。静默时段仍跳过。
    """
    if not settings.get("telegram_bot_notify_enabled"):
        return
    if is_in_quiet_hours(settings):
        return

    bot_token, chat_id, thread_id = _bot_config(settings)
    if not bot_token or not chat_id:
        return

    fields = [
        ("时间 (UTC)", utc_now_iso_z_seconds()),
        ("原因", str(error)[:800]),
    ]
    if detail:
        fields.append(("详情", str(detail)[:500]))
    text = build_html_notification(
        title="🗄️ TG-SignPulse 自动备份失败",
        fields=fields,
    )
    try:
        await send_outbox_telegram_message(
            event_type="backup_failure",
            run_id=run_id,
            aggregate_status="failure",
            bot_token=bot_token,
            chat_id=chat_id,
            text=text,
            message_thread_id=thread_id,
            parse_mode="HTML",
        )
    except Exception as exc:
        logger.warning("自动备份失败通知发送失败: %s", sanitize_push_error(exc))


async def send_wecom_message(webhook_url: str, title: str, text: str) -> None:
    """发送企业微信群机器人 Webhook 通知。"""
    if not webhook_url or not webhook_url.strip():
        return
    content = f"### {title}\n{text}"
    payload = {"msgtype": "markdown", "markdown": {"content": content[:4000]}}
    await _http_post_retry_once(
        url=webhook_url.strip(), channel="WeCom", json_body=payload
    )


async def send_feishu_message(webhook_url: str, title: str, text: str) -> None:
    """发送飞书自定义机器人 Webhook 通知（支持富文本卡片）。"""
    if not webhook_url or not webhook_url.strip():
        return
    payload = {
        "msg_type": "interactive",
        "card": {
            "header": {"title": {"tag": "plain_text", "content": title[:100]}},
            "elements": [
                {"tag": "div", "text": {"tag": "lark_md", "content": text[:3000]}}
            ],
        },
    }
    await _http_post_retry_once(
        url=webhook_url.strip(), channel="Feishu", json_body=payload
    )


async def send_dingtalk_message(webhook_url: str, title: str, text: str) -> None:
    """发送钉钉群机器人 Webhook 通知。"""
    if not webhook_url or not webhook_url.strip():
        return
    content = f"### {title}\n\n{text}"
    payload = {
        "msgtype": "markdown",
        "markdown": {
            "title": title[:100],
            "text": content[:4000],
        },
    }
    await _http_post_retry_once(
        url=webhook_url.strip(), channel="DingTalk", json_body=payload
    )


async def send_discord_message(webhook_url: str, title: str, text: str) -> None:
    """发送 Discord Webhook 通知。"""
    if not webhook_url or not webhook_url.strip():
        return
    payload = {
        "username": "TG-SignPulse",
        "embeds": [
            {
                "title": title[:256],
                "description": text[:4000],
                "color": 3447003,
            }
        ],
    }
    await _http_post_retry_once(
        url=webhook_url.strip(), channel="Discord", json_body=payload
    )


# Built-in HTTP notification plugins with no configurable outbound proxy.
_APPRISE_HTTP_SCHEMES = frozenset(
    {
        "json",
        "jsons",
        "form",
        "forms",
        "xml",
        "xmls",
        "ntfy",
        "ntfys",
        "gotify",
        "gotifys",
        "bark",
        "barks",
        "tgram",
        "telegram",
        "discord",
        "slack",
        "pover",
        "pbul",
        "schan",
        "dingtalk",
        "feishu",
        "wxpusher",
    }
)


_RE_GENERIC_URL = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://[^\s\x27\x22]+")
_RE_INLINE_SECRET_KV = re.compile(
    r"(\b(?:key|token|access_token|sendkey|secret|password|apikey|api_key)\s*[=:]\s*)[^\s&,;\x27\x22]+",
    re.IGNORECASE,
)


def _sanitize_apprise_error(exc: Any, url: str) -> str:
    """脱敏 Apprise 发送异常，确保不泄露任意 scheme URL 及其路径/凭据。"""
    text = sanitize_push_error(exc, secret_urls=(url,))
    if url and url in text:
        text = text.replace(url, "[REDACTED_URL]")
    text = _RE_GENERIC_URL.sub(
        lambda m: f"{m.group(0).split('://', 1)[0]}://[REDACTED]",
        text,
    )
    text = _RE_INLINE_SECRET_KV.sub(r"\g<1>[REDACTED]", text)
    return text


def _validate_apprise_url(url: str) -> str:
    """Accept one built-in notification URL, without Apprise list or tag syntax."""
    if any(char.isspace() or char in ",;|" for char in url):
        raise ValueError("每行只能配置一个 Apprise URL")
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    if scheme in ("http", "https"):
        scheme = "jsons" if scheme == "https" else "json"
    if scheme not in _APPRISE_HTTP_SCHEMES or not parsed.netloc:
        raise ValueError("不支持的 Apprise 通知协议或缺少目标")
    return parsed._replace(scheme=scheme).geturl()


async def _deliver_apprise(url: str, title: str, body: str, timeout: float) -> bool:
    from tg_signer.core.plugin_host import build_sanitized_worker_env

    worker_env = build_sanitized_worker_env()
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "backend.services.apprise_worker",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
        env=worker_env,
    )
    try:
        payload = json.dumps((url, title, body)).encode("utf-8")
        await asyncio.wait_for(process.communicate(payload), timeout)
        return process.returncode == 0
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()


async def send_apprise_notification(
    urls_text: str,
    title: str,
    body: str,
    *,
    timeout: float = 15.0,
    max_urls: int = 20,
    max_concurrency: int = 4,
) -> dict[str, Any]:
    """通过 Apprise 向多条外部通知 URL 并发推送消息。

    - 未安装 ``apprise`` 时优雅降级返回 ``APPRISE_NOT_INSTALLED``，绝不抛 ImportError
    - 逐条检查协议，发送进程在每次建连时执行公网地址校验
    - 超过 ``max_urls`` 的多余 URL 自动跳过并记入 skipped
    - 使用有界并发信号量与单条超时隔离每条 URL 的成败，错误信息严格脱敏
    """
    raw_lines = [
        line.strip() for line in str(urls_text or "").splitlines() if line.strip()
    ]
    if not raw_lines:
        return {"sent": 0, "failed": 0, "skipped": 0, "errors": []}

    if importlib.util.find_spec("apprise") is None:
        logger.warning(
            "未安装可选依赖 apprise（APPRISE_NOT_INSTALLED），跳过 Apprise 通知渠道"
        )
        return {
            "sent": 0,
            "failed": 0,
            "skipped": len(raw_lines),
            "errors": ["APPRISE_NOT_INSTALLED"],
        }

    skipped = 0
    errors: list[str] = []

    if len(raw_lines) > max_urls:
        overflow = len(raw_lines) - max_urls
        skipped += overflow
        errors.append(f"超过单次最大 URL 上限 ({max_urls})，已跳过多余 {overflow} 条")
        raw_lines = raw_lines[:max_urls]

    valid_urls: list[str] = []
    for url in raw_lines:
        try:
            valid_urls.append(_validate_apprise_url(url))
        except Exception as exc:
            skipped += 1
            errors.append(f"URL 被拒绝: {_sanitize_apprise_error(exc, url)}")

    if not valid_urls:
        return {"sent": 0, "failed": 0, "skipped": skipped, "errors": errors}

    sem = asyncio.Semaphore(max(1, int(max_concurrency)))
    sent = 0
    failed = 0

    async def _dispatch_one(target_url: str) -> tuple[bool, Optional[str]]:
        async with sem:
            try:
                ok = await _deliver_apprise(target_url, title, body, timeout)
                if ok:
                    return True, None
                return False, "Apprise 发送返回失败"
            except asyncio.TimeoutError:
                return False, f"Apprise 发送超时 (>{timeout}s)"
            except Exception as exc:
                return False, _sanitize_apprise_error(exc, target_url)

    outcomes = await asyncio.gather(*(_dispatch_one(u) for u in valid_urls))
    for ok, err in outcomes:
        if ok:
            sent += 1
        else:
            failed += 1
            if err:
                errors.append(err)

    return {"sent": sent, "failed": failed, "skipped": skipped, "errors": errors}


async def _send_apprise_channel(urls_text: str, title: str, text: str) -> bool:
    """矩阵分发层的 Apprise 适配器：记录告警但不抛异常，确保其余渠道继续执行。"""
    result = await send_apprise_notification(urls_text, title, text)
    if result.get("errors"):
        logger.warning(
            "Apprise 通知部分或全部未送达 (sent=%d, failed=%d, skipped=%d): %s",
            result.get("sent", 0),
            result.get("failed", 0),
            result.get("skipped", 0),
            "; ".join(result["errors"][:5]),
        )

    return bool(result.get("sent"))


async def dispatch_matrix_notification(
    settings: Dict[str, Any],
    *,
    title: str,
    fields: list[tuple[str, str]],
    footer: str = "",
    channel_ids: Optional[list[str]] = None,
) -> bool:
    """统一向外部 Webhook 矩阵(企业微信、飞书、钉钉、Discord、Apprise)分发通知。

    ``channel_ids`` 为 None 时保持原行为(向所有已配置的渠道发送);
    传入列表时只发送任务选中的渠道,缺失或未知的渠道记日志后跳过。
    至少一个渠道成功分发时返回 True，供按周期去重的通知记录本次结果。
    """
    if is_in_quiet_hours(settings):
        return False

    from backend.services.notification_channels import (
        NOTIFY_CHANNELS,
        normalize_channel_ids,
        resolve_channel_webhook,
    )

    md_lines = []
    for label, val in fields:
        if val:
            md_lines.append(f"**{label}**: `{val}`")
    if footer:
        md_lines.append(f"\n{footer}")
    body_text = "\n".join(md_lines)

    senders = {
        "wecom": send_wecom_message,
        "feishu": send_feishu_message,
        "dingtalk": send_dingtalk_message,
        "discord": send_discord_message,
        "apprise": _send_apprise_channel,
    }

    if channel_ids is None:
        selected = list(NOTIFY_CHANNELS)
        strict = False
    else:
        selected = normalize_channel_ids(channel_ids)
        strict = True

    delivered = False
    for channel_id in selected:
        channel = NOTIFY_CHANNELS.get(channel_id)
        if channel is None:
            logger.warning("通知渠道 %s 不存在,已跳过该渠道", channel_id)
            continue
        url = resolve_channel_webhook(settings, channel_id)
        if not url:
            if strict:
                logger.warning(
                    "通知渠道 %s(%s)未配置 Webhook,已跳过该渠道 (可在系统设置中配置 %s)",
                    channel_id,
                    channel.label,
                    channel.settings_key,
                )
            continue
        try:
            result = await senders[channel_id](url, title, body_text)
            # 普通 Webhook 发送失败会抛异常，Apprise 则显式返回是否有成功渠道。
            if result is not False:
                delivered = True
        except Exception as exc:
            logger.warning(
                "%s通知发送失败: %s", channel.label, sanitize_push_error(exc)
            )
    return delivered
