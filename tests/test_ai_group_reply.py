"""AI 群聊回复：只用离线 Telegram 消息与 AI 响应。"""

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from tg_signer import ai_tools
from tg_signer.ai_failover import AIProviderManager
from tg_signer.compat import ChatType
from tg_signer.core import ai_group_reply as core
from tg_signer.core.kurigram_compat import _PRIVATE_RPC_ACTIVE, private_rpc_scope

CHAT = -10021098


def message(number, text, **attrs):
    return SimpleNamespace(
        **{
            "id": number,
            "chat": SimpleNamespace(id=CHAT, title="群名称", type=ChatType.SUPERGROUP),
            "from_user": SimpleNamespace(
                first_name="发言人", username="private_uid", id=23239876
            ),
            "text": text,
            "service": None,
            "empty": False,
            "outgoing": False,
            **attrs,
        }
    )


def client(history):
    app = AsyncMock()
    app.get_chat.return_value = history[0].chat
    app.get_chat.return_value.is_forum = False

    async def history_iter(chat_id, *, limit):
        assert chat_id == history[0].chat.id and limit == 20
        for item in history:
            yield item
        if len(history) >= 20:
            raise AssertionError("不应向前翻页")

    app.get_chat_history = history_iter
    app.get_messages.return_value = history[0]
    return app


@pytest.mark.asyncio
async def test_first_twenty_raw_messages_only():
    messages = [message(i, str(i)) for i in range(21, 1, -1)]
    messages[1].outgoing = True
    messages[2].from_user.is_self = True
    messages[3].from_user.is_bot = True
    messages[4].service = "new_members"
    messages[5].empty = True
    messages[6].text = "  "
    messages[7].text = "t.me/bot"
    messages[8].text = None
    messages[8].caption = "配文"
    messages[9].via_bot = True
    result = await core.collect_candidates(client(messages), CHAT)
    assert [item.message_id for item in result] == [*range(2, 12), 13, 21]
    assert result[-2].text == "配文"


@pytest.mark.parametrize(
    "text",
    [
        "@name",
        " @username ",
        "ＨＴＴＰＳ：／／example.com",
        "www.example.com/test",
        "中文t.me/test",
        "发送至 test@example.org",
        "联系13800138000咨询",
        "+1 (800) 555-4567",
        "tg://user?id=134",
        "http\u200bs://foo.org",
        "https://192.0.2.1/chat",
        "t。me/link",
    ],
)
def test_sanitize_contacts_and_links(text):
    cleaned = core.sanitize_text(text)
    assert cleaned in {"", "中文", "发送至", "联系 咨询"}


@pytest.mark.parametrize(
    ("text", "cleaned"),
    [
        ("微信号：abcde12345", ""),
        ("加我 QQ:12345", "加我"),
        ("微信abcde12345", ""),
        ("加我QQ12345", "加我"),
        ("加我扣扣12345", "加我"),
        ("电报idabc-123", ""),
        ("纸飞机abc_01", ""),
        ("联系 WEIXIN ：hello-123", "联系"),
        ("WeChat ID name_123", ""),
        ("vx hello123", ""),
        ("v信号hello123", ""),
        ("wx:abc", ""),
        ("扣扣号 12345", ""),
        ("WhatsApp chat-abc", ""),
        ("Telegram ID:chat_abc", ""),
        ("tg:chat_abc", ""),
        ("纸飞机号：chat_abc", ""),
        ("Line:chat_abc", ""),
        ("Instagram chat_abc", ""),
        ("ins chat_abc", ""),
    ],
)
def test_redact_contact_handles_and_reject_them_in_replies(text, cleaned):
    assert core.sanitize_text(text) == cleaned
    assert "联系方式" in core.validate_reply(text)


@pytest.mark.parametrize(
    "text",
    [
        "微信",
        "微信聊",
        "install",
        "online",
        "baseline",
        "lineage test",
        "wechatting",
        "1/2",
        "a/b",
    ],
)
def test_contact_labels_do_not_match_ordinary_words(text):
    assert core.sanitize_text(text) == text
    assert core.validate_reply(text) is None


@pytest.mark.parametrize(
    "reply",
    ["请试试：/start", "回复 /sign 试试", "/start", "请，/start@bot", "点这里(/go)"],
)
def test_reject_commands_after_punctuation_or_text(reply):
    assert core.validate_reply(reply) == "回复含有命令"


@pytest.mark.parametrize("reply", ["价格 1/2", "a/b 测试"])
def test_allow_fractions_and_ordinary_slashes(reply):
    assert core.validate_reply(reply) is None


@pytest.mark.parametrize(
    "reply",
    [
        "",
        " ",
        "x" * 201,
        "/start",
        "请 /command",
        "／cmd",
        "试试 @别人",
        "试试＠名字",
        "看这里t.me/abc",
        "www.a.example/page",
        "https://foo.com",
        "tg://resolve?domain=A",
        "示例.com",
        "x\x00y",
        "www.exam\u200bple.com",
        "手机 13800138000",
    ],
)
def test_rejected_replies(reply):
    assert core.validate_reply(reply)


def test_reply_limit_and_plain_text():
    assert core.validate_reply("好" * 200) is None
    assert core.validate_reply("明天的天气如何？\n有人去公园吗？") is None


@pytest.mark.parametrize(
    "content",
    [
        "foo",
        "[]",
        "{}",
        '{"candidate":true,"reply":"hello"}',
        '{"candidate":-1,"reply":"hello"}',
        '{"candidate":"1","reply":"hello"}',
        '{"candidate":2,"reply":"hello"}',
        '{"candidate":1,"reply":null}',
        '{"candidate":1,"reply":" "}',
        '{"candidate":1.0,"reply":"ok"}',
    ],
)
def test_invalid_choices_fail_closed(content):
    with pytest.raises(ai_tools.GroupReplyOutputError):
        ai_tools._parse_group_reply(content, 1)


@pytest.mark.parametrize("skip", [None, 0, ""])
def test_skip_choice(skip):
    assert (
        ai_tools._parse_group_reply(json.dumps({"candidate": skip, "reply": ""}), 1)
        is None
    )


@pytest.mark.asyncio
async def test_only_numbered_sanitized_input_is_sent(monkeypatch, caplog):
    mention = SimpleNamespace(
        type=SimpleNamespace(name="TEXT_MENTION"), offset=2, length=2
    )
    history = [
        message(2, "🐱小明 大家好", entities=[mention]),
        message(
            1,
            "今天出去玩吗？ @private_uid https://secret.org 微信abcde12345 QQ12345",
        ),
        *[message(i, "") for i in range(20, 2, -1)],
    ]
    call = AsyncMock(
        return_value={
            "choices": [{"message": {"content": '{"candidate":2,"reply":" 好的 "}'}}]
        }
    )
    monkeypatch.setattr(AIProviderManager, "_call_single_provider", call)
    ai = ai_tools.AITools(
        {
            "api_key": "fake",
            "model": "example",
            "fallback_providers": [
                {"base_url": "https://other.invalid", "api_key": "fake2"}
            ],
        }
    )
    caplog.set_level(logging.INFO)
    result = await core.run_ai_group_reply(
        client(history), CHAT, ai_tools=ai, requirement="简短 @contact"
    )
    assert result.status == "ready"
    assert result.quote_message_id == 2
    assert result.reply_text == "好的"
    call.assert_awaited_once()
    provider, payload, _ = call.await_args.args
    assert provider.api_key == "fake"
    assert payload["temperature"] == ai_tools.GROUP_REPLY_TEMPERATURE
    prompt = json.loads(payload["messages"][-1]["content"])
    assert prompt == {
        "candidates": {"1": "[U1] 今天出去玩吗?", "2": "[U1] 🐱  大家好"},
        "requirement": "简短",
    }
    assert result.temperature == ai_tools.GROUP_REPLY_TEMPERATURE
    assert [item.message_id for item in result.candidates] == [1, 2]
    assert [item.speaker for item in result.candidates] == ["U1", "U1"]
    assert "发言人" not in json.dumps(prompt, ensure_ascii=False)
    assert "private_uid" not in json.dumps(prompt, ensure_ascii=False)
    assert "23239876" not in json.dumps(prompt, ensure_ascii=False)
    assert "大家好" not in caplog.text and "好的" not in caplog.text
    assert "大家好" not in repr(result)
    call.side_effect = RuntimeError("大家好")
    result = await core.run_ai_group_reply(client(history), CHAT, ai_tools=ai)
    assert result.status == "failed" and "大家好" not in caplog.text
    assert "大家好" not in result.reason and call.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"chat": SimpleNamespace(id=-111)},
        {"text": "已修改"},
        {"service": "pin"},
        {"empty": True},
        {"outgoing": True},
        {"from_user": SimpleNamespace(is_bot=True)},
    ],
)
async def test_recheck_never_claims_irrelevant_quotes(tmp_path, change):
    app = client([message(42, "问题")])
    app.get_messages.return_value = message(42, "问题")
    vars(app.get_messages.return_value).update(change)
    send = AsyncMock()
    result = await core.run_ai_group_reply(
        app,
        CHAT,
        ai_tools=SimpleNamespace(
            choose_group_reply=AsyncMock(return_value=(1, "答案"))
        ),
        send=send,
        workdir=tmp_path,
        account_name="foo",
    )
    assert result.status == "skipped"
    send.assert_not_awaited()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_claim_survives_cancellation_and_state_corruption(tmp_path):
    app = client([message(33, "原消息")])
    account = "测" * 42

    async def send(target, text):
        assert _PRIVATE_RPC_ACTIVE.get()
        state = core.read_group_reply_state(tmp_path, account, CHAT)
        assert state["handled"]["33"]["status"] == "pending"
        raise asyncio.CancelledError()

    async def attempt():
        return await core.run_ai_group_reply(
            app,
            CHAT,
            ai_tools=SimpleNamespace(
                choose_group_reply=AsyncMock(return_value=(1, "回复正文"))
            ),
            send=send,
            workdir=tmp_path,
            account_name=account,
        )

    with pytest.raises(asyncio.CancelledError):
        await attempt()
    assert not _PRIVATE_RPC_ACTIVE.get()
    result = await attempt()
    assert result.status == "skipped" and "重复" in result.reason
    path = tmp_path / "ai_group_reply" / account / f"{CHAT}.json"
    raw = path.read_text()
    assert "原消息" not in raw and "回复正文" not in raw
    path.write_text("{")
    assert (await attempt()).status == "failed"
    assert path.read_text() == "{"


def test_pruned_pending_ids_are_never_claimed_again(tmp_path):
    with core.edit_group_reply_state(tmp_path, "x", CHAT) as state:
        for number in range(1, 600):
            assert core._record_pending(state, number) is None
    with core.edit_group_reply_state(tmp_path, "x", CHAT) as state:
        assert len(state["handled"]) == 500
        assert core._record_pending(state, 1)
        assert core._record_pending(state, 599)


def test_private_rpc_scope_does_not_leak_to_other_calls():
    assert not _PRIVATE_RPC_ACTIVE.get()
    with private_rpc_scope():
        assert _PRIVATE_RPC_ACTIVE.get()
    assert not _PRIVATE_RPC_ACTIVE.get()


def test_private_rpc_redacts_outbound_and_later_response(caplog):
    from pyrogram.raw.core import Message

    from tg_signer.compat import Session, raw

    logger = logging.getLogger(Session.__module__)
    with caplog.at_level(logging.DEBUG, logger=logger.name):
        with private_rpc_scope():
            logger.debug(
                "Sent: %s",
                Message(
                    raw.functions.messages.SendMessage(
                        peer=raw.types.InputPeerSelf(),
                        message="回复原文",
                        random_id=991,
                    ),
                    991,
                    0,
                    0,
                ),
            )
        logger.debug(
            "Received: %s",
            Message(
                raw.types.RpcResult(
                    req_msg_id=991,
                    result=raw.types.Message(
                        id=1,
                        peer_id=raw.types.PeerChat(chat_id=123),
                        date=0,
                        message="私群原文",
                    ),
                ),
                992,
                0,
                0,
            ),
        )
        logger.debug("其他调试日志")
    assert "其他调试日志" in caplog.text
    assert "私群原文" not in caplog.text
    assert "回复原文" not in caplog.text


@pytest.mark.asyncio
async def test_cannot_post_from_private_or_empty_history():
    msg = message(1, "原文")
    msg.chat.type = ChatType.PRIVATE
    ai = SimpleNamespace(choose_group_reply=AsyncMock())
    result = await core.run_ai_group_reply(client([msg]), CHAT, ai_tools=ai)
    assert result.status == "skipped"
    msg.chat.type = ChatType.GROUP
    msg.text = None
    result = await core.run_ai_group_reply(client([msg]), CHAT, ai_tools=ai)
    assert result.status == "skipped" and "没有可回复" in result.reason
    ai.choose_group_reply.assert_not_awaited()


@pytest.mark.asyncio
async def test_unconfirmed_node_never_sees_content(monkeypatch):
    ai = ai_tools.AITools(
        {
            "api_key": "fake",
            "model": "example",
            "fallback_providers": [
                {"api_key": "fake-other", "base_url": "https://unapproved.invalid"},
            ],
        }
    )
    call = AsyncMock(side_effect=TimeoutError("群内隐私"))
    monkeypatch.setattr(AIProviderManager, "_call_single_provider", call)
    result = await core.run_ai_group_reply(
        client([message(1, "群内隐私")]), CHAT, ai_tools=ai
    )
    assert result.status == "failed" and "超时" in result.reason
    call.assert_awaited_once()
    assert call.await_args.args[0].api_key == "fake"


@pytest.mark.asyncio
async def test_state_isolation_during_send(tmp_path):
    ai = SimpleNamespace(choose_group_reply=AsyncMock(return_value=(1, "回答")))
    send = AsyncMock(return_value=SimpleNamespace(id=43))

    async def attempt(account, group):
        msg = message(42, "原文")
        msg.chat.id = group
        return await core.run_ai_group_reply(
            client([msg]),
            group,
            ai_tools=ai,
            send=send,
            workdir=tmp_path,
            account_name=account,
        )

    for key in [("one", CHAT), ("two", CHAT), ("one", CHAT - 1)]:
        assert (await attempt(*key)).status == "sent"
        assert (await attempt(*key)).status == "skipped"
    assert send.await_count == 3


@pytest.mark.asyncio
async def test_same_provider_parameter_downgrade_and_truncated_output(monkeypatch):
    from tg_signer.ai_failover import AIProviderResponseError

    ai = ai_tools.AITools({"api_key": "fake", "model": "test-model"})
    success = {"message": {"content": '{"candidate":1,"reply":"你好"}'}}
    call = AsyncMock(
        side_effect=[
            AIProviderResponseError("HTTP 400: unsupported response_format"),
            {"choices": [success]},
            {"choices": [{**success, "finish_reason": "length"}]},
        ]
    )
    monkeypatch.setattr(AIProviderManager, "_call_single_provider", call)
    assert await ai.choose_group_reply(["早上好"]) == (1, "你好")
    assert call.await_args_list[0].args[0] is call.await_args_list[1].args[0]
    assert call.await_args_list[0].args[1] != call.await_args_list[1].args[1]
    with pytest.raises(ai_tools.GroupReplyOutputError):
        await ai.choose_group_reply(["早上好"])


def test_confirmation_uses_normalized_endpoint_not_api_key():
    original = {
        "provider": "openai",
        "base_url": "https://EXAMPLE.test:443/v1/",
        "api_key": "old",
    }
    confirmation = {
        "confirmed_chat_id": CHAT,
        "confirmed_provider": "openai",
        "confirmed_model": ai_tools.DEFAULT_MODEL,
        "confirmed_endpoint_fingerprint": ai_tools.ai_endpoint_fingerprint(original),
    }
    assert core.confirmation_matches(original, CHAT, **confirmation)
    changed = {**original, "base_url": "https://example.test/v1", "api_key": "new"}
    assert core.confirmation_matches(changed, CHAT, **confirmation)
    assert not core.confirmation_matches(
        {**changed, "base_url": "https://example.test/v2"}, CHAT, **confirmation
    )
    assert not core.confirmation_matches(
        {**changed, "base_url": "https://other.test/v1"}, CHAT, **confirmation
    )
    assert not core.confirmation_matches(
        {**original, "base_url": ""}, CHAT, **confirmation
    )


def test_cloudflare_confirmation_uses_computed_account_url():
    account_id = "ab" * 16
    config = {
        "provider": "cloudflare",
        "api_key": "fake",
        "cloudflare_account_id": account_id,
        "model": "@cf/example",
    }
    explicit = {
        "base_url": f"https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/",
        "model": config["model"],
    }
    assert ai_tools.AITools(config).base_url == explicit["base_url"].rstrip("/")
    confirmation = {
        "confirmed_provider": "cloudflare",
        "confirmed_model": config["model"],
        "confirmed_chat_id": CHAT,
        "confirmed_endpoint_fingerprint": ai_tools.ai_endpoint_fingerprint(explicit),
    }
    assert core.confirmation_matches(config, CHAT, **confirmation)
    assert not core.confirmation_matches(
        {**config, "cloudflare_account_id": "ba" * 16}, CHAT, **confirmation
    )


@pytest.mark.parametrize(
    ("provider", "endpoint"),
    [
        ("openai", "https://api.openai.com/v1"),
        ("anthropic", "https://api.anthropic.com/v1"),
        ("gemini", "https://generativelanguage.googleapis.com/v1beta"),
    ],
)
def test_default_endpoint_matches_explicit_provider_endpoint(provider, endpoint):
    original = {"provider": provider}
    assert ai_tools.resolve_ai_endpoint(original)[2] == endpoint
    assert ai_tools.ai_endpoint_fingerprint(
        original
    ) == ai_tools.ai_endpoint_fingerprint({**original, "base_url": endpoint + "/"})


@pytest.mark.parametrize("provider", ["openai", "cloudflare"])
@pytest.mark.parametrize("query", ["", "?tenant=original"])
def test_confirmation_binds_endpoint_query(provider, query):
    config = {
        "provider": provider,
        "model": "test-model",
        "api_key": "fake",
        "base_url": "https://EXAMPLE.test/v1/" + query,
    }
    confirmation = {
        "confirmed_provider": provider,
        "confirmed_model": config["model"],
        "confirmed_chat_id": CHAT,
        "confirmed_endpoint_fingerprint": ai_tools.ai_endpoint_fingerprint(config),
    }
    assert core.confirmation_matches(config, CHAT, **confirmation)
    assert core.confirmation_matches(
        {**config, "base_url": "https://example.test/v1" + query}, CHAT, **confirmation
    )
    assert not core.confirmation_matches(
        {**config, "base_url": "https://example.test/v1?tenant=other"},
        CHAT,
        **confirmation,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["openai", "cloudflare"])
async def test_group_reply_uses_validated_endpoint_with_query(monkeypatch, provider):
    monkeypatch.setattr("socket.getaddrinfo", lambda *args, **kwargs: [])
    ai = ai_tools.AITools(
        {
            "api_key": "fake",
            "provider": provider,
            "model": "test-model",
            "base_url": "https://EXAMPLE.test/v1/?tenant=original",
        }
    )
    content = '{"candidate":1,"reply":"好的"}'
    if provider == "cloudflare":
        expected_path = "/v1/ai/run/test-model"
        body = {"result": {"response": content}}
    else:
        expected_path = "/v1/chat/completions"
        body = {"choices": [{"message": {"content": content}}]}
    expected = f"https://example.test{expected_path}?tenant=original"
    post = AsyncMock(
        return_value=httpx.Response(
            200, request=httpx.Request("POST", expected), json=body
        )
    )
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    assert await ai.choose_group_reply(["大家好"]) == (1, "好的")
    post.assert_awaited_once()
    assert post.await_args.args[0] == expected
    sent_json = post.await_args.kwargs["json"]
    assert sent_json["temperature"] == ai_tools.GROUP_REPLY_TEMPERATURE
    assert sent_json["messages"][0]["role"] == "system"
    assert sent_json["messages"][1]["role"] == "user"


@pytest.mark.asyncio
async def test_group_reply_speaker_tags_reply_refs_and_decoupled_reasoning(monkeypatch):
    monkeypatch.setenv("AI_VISION_REASONING_EFFORT", "none")
    history = [
        message(
            12,
            "正宗的反而吃不惯",
            from_user=SimpleNamespace(first_name="李四", username="u_b", id=2002),
            reply_to_message_id=10,
        ),
        message(
            11,
            "我也觉得",
            from_user=SimpleNamespace(first_name="张三", username="u_a", id=1001),
        ),
        message(
            10,
            "这家猪脚饭卤汁好少",
            from_user=SimpleNamespace(first_name="张三", username="u_a", id=1001),
        ),
    ]
    call = AsyncMock(
        return_value={
            "choices": [
                {"message": {"content": '{"candidate":3,"reply":"还是汁多拌饭香"}'}}
            ]
        }
    )
    monkeypatch.setattr(AIProviderManager, "_call_single_provider", call)
    ai = ai_tools.AITools({"api_key": "fake", "model": "example"})
    result = await core.run_ai_group_reply(client(history), CHAT, ai_tools=ai)
    assert result.status == "ready"
    assert result.quote_message_id == 12
    assert result.quote_text == "正宗的反而吃不惯"
    assert result.temperature == ai_tools.GROUP_REPLY_TEMPERATURE
    assert [(c.index, c.speaker, c.reply_to_index) for c in result.candidates] == [
        (1, "U1", None),
        (2, "U1", None),
        (3, "U2", 1),
    ]
    _, payload, _ = call.await_args.args
    assert "reasoning_effort" not in payload
    assert "reasoning" not in payload
    assert payload["temperature"] == ai_tools.GROUP_REPLY_TEMPERATURE
    prompt = json.loads(payload["messages"][-1]["content"])
    assert prompt["candidates"] == {
        "1": "[U1] 这家猪脚饭卤汁好少",
        "2": "[U1] 我也觉得",
        "3": "[U2](回#1) 正宗的反而吃不惯",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "expected_hint", "body", "expected_code"),
    [
        (
            400,
            "HTTP 400",
            {
                "errors": [
                    {"code": True, "message": "ignored"},
                    {"code": 7003, "message": "群内敏感文本"},
                    {"code": "bad", "message": "ignored"},
                ]
            },
            "7003",
        ),
        (401, "HTTP 401", {"errors": [{"message": "群内敏感文本"}]}, None),
        (
            429,
            "HTTP 429",
            {"errors": [{"code": 4290, "message": "群内敏感文本"}]},
            "4290",
        ),
        (500, "HTTP 500", {"errors": [{"message": "群内敏感文本"}]}, None),
    ],
)
async def test_cloudflare_http_errors_report_safe_reason(
    monkeypatch, caplog, status_code, expected_hint, body, expected_code
):
    monkeypatch.setattr("socket.getaddrinfo", lambda *args, **kwargs: [])
    ai = ai_tools.AITools(
        {
            "api_key": "fake",
            "provider": "cloudflare",
            "model": "@cf/qwen/qwen3.8-27b",
            "base_url": "https://example.test/v1",
        }
    )
    post = AsyncMock(
        return_value=httpx.Response(
            status_code,
            request=httpx.Request(
                "POST", "https://example.test/v1/ai/run/@cf/qwen/qwen3.8-27b"
            ),
            json=body,
        )
    )
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    caplog.set_level(logging.WARNING)
    result = await core.run_ai_group_reply(
        client([message(1, "群内敏感文本")]), CHAT, ai_tools=ai
    )
    assert result.status == "failed"
    assert result.reason.startswith("AI 调用失败")
    assert expected_hint in result.reason
    if expected_code:
        assert expected_code in result.reason
    assert "True" not in result.reason
    assert "群内敏感文本" not in result.reason
    assert "群内敏感文本" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("effect", "expected_parts"),
    [
        (httpx.ReadTimeout("群内敏感文本"), ["AI 调用超时"]),
        (httpx.ConnectError("群内敏感文本"), ["AI 调用失败", "ConnectError"]),
        (
            httpx.Response(
                200,
                request=httpx.Request(
                    "POST", "https://example.test/v1/ai/run/@cf/qwen/qwen3.8-27b"
                ),
                json={"success": True, "result": {}},
            ),
            ["AI 输出异常", "空内容"],
        ),
        (
            httpx.Response(
                200,
                request=httpx.Request(
                    "POST", "https://example.test/v1/ai/run/@cf/qwen/qwen3.8-27b"
                ),
                json={
                    "success": False,
                    "errors": [{"code": 10000, "message": "群内敏感文本"}],
                },
            ),
            ["AI 调用失败", "业务错误", "10000"],
        ),
    ],
)
async def test_cloudflare_timeout_empty_and_network_errors(
    monkeypatch, caplog, effect, expected_parts
):
    monkeypatch.setattr("socket.getaddrinfo", lambda *args, **kwargs: [])
    ai = ai_tools.AITools(
        {
            "api_key": "fake",
            "provider": "cloudflare",
            "model": "@cf/qwen/qwen3.8-27b",
            "base_url": "https://example.test/v1",
        }
    )
    if isinstance(effect, Exception):
        post = AsyncMock(side_effect=effect)
    else:
        post = AsyncMock(return_value=effect)
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    caplog.set_level(logging.WARNING)
    result = await core.run_ai_group_reply(
        client([message(1, "群内敏感文本")]), CHAT, ai_tools=ai
    )
    assert result.status == "failed"
    for part in expected_parts:
        assert part in result.reason
    assert "群内敏感文本" not in result.reason
    assert "群内敏感文本" not in caplog.text


@pytest.mark.asyncio
async def test_openai_status_errors_report_safe_reason(monkeypatch, caplog):
    from tg_signer.ai_failover import AIProviderConfigError, AIProviderResponseError

    ai = ai_tools.AITools({"api_key": "fake", "model": "test-model"})
    caplog.set_level(logging.WARNING)
    for exc, expected in [
        (AIProviderConfigError("群内敏感文本", status_code=403), "HTTP 403"),
        (AIProviderResponseError("群内敏感文本", status_code=429), "HTTP 429"),
        (AIProviderConfigError("群内敏感文本"), "端点或配置无效"),
    ]:
        monkeypatch.setattr(
            AIProviderManager, "_call_single_provider", AsyncMock(side_effect=exc)
        )
        result = await core.run_ai_group_reply(
            client([message(1, "群内敏感文本")]), CHAT, ai_tools=ai
        )
        assert result.status == "failed"
        assert expected in result.reason
        assert "群内敏感文本" not in result.reason
        assert "群内敏感文本" not in caplog.text


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('<think>分析一下</think>\n{"candidate":1,"reply":"你好"}', (1, "你好")),
        ('```json\n{"candidate":1,"reply":"你好"}\n```', (1, "你好")),
        ('<thinking>step</thinking>\n```\n{"candidate":null,"reply":""}\n```', None),
    ],
)
def test_parse_group_reply_strips_thinking_and_markdown_fence(raw, expected):
    assert ai_tools._parse_group_reply(raw, 1) == expected


@pytest.mark.parametrize(
    "raw",
    [
        '```json\n{"candidate":1,"reply":"你好"}\n``` extra',
        '<think>ok</think>{"candidate":2,"reply":"你好"}',
    ],
)
def test_parse_group_reply_rejects_invalid_fenced_or_thinking_output(raw):
    with pytest.raises(ai_tools.GroupReplyOutputError):
        ai_tools._parse_group_reply(raw, 1)


def test_cli_save_config_preserves_reply_ai_and_auth_tracks_reply_endpoint(tmp_path):
    from tg_signer.security import encrypt_secret

    mgr = ai_tools.OpenAIConfigManager(tmp_path)
    cfg_file = mgr.get_config_file()
    reply_block = {
        "enabled": True,
        "provider": "openai",
        "base_url": "https://reply.example/v1",
        "model": "reply-model",
        "api_key": encrypt_secret("sk-reply-secret"),
        "allow_private_endpoints": False,
    }
    cfg_file.write_text(json.dumps({"reply_ai": reply_block}), encoding="utf-8")

    # CLI llm-config 保存主 AI 不得抹掉 reply_ai
    mgr.save_config(
        "sk-primary-secret", base_url="https://primary.example/v1", model="vision-1"
    )
    on_disk = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert on_disk["reply_ai"] == reply_block

    resolved = mgr.resolve_reply_config()
    assert resolved.source == "reply"
    assert resolved.config is not None
    assert "fallback_providers" not in resolved.config
    fp = ai_tools.ai_endpoint_fingerprint(resolved.config)

    # 改主 AI 模型不影响 reply_ai 授权
    mgr.save_config(
        "sk-primary-secret", base_url="https://primary.example/v1", model="vision-2"
    )
    assert core.confirmation_matches(
        mgr.load_reply_config(),
        CHAT,
        confirmed_provider="openai",
        confirmed_model="reply-model",
        confirmed_chat_id=CHAT,
        confirmed_endpoint_fingerprint=fp,
    )

    # 改 reply_ai 端点后旧授权立即失效
    on_disk = json.loads(cfg_file.read_text(encoding="utf-8"))
    on_disk["reply_ai"]["base_url"] = "https://other-reply.example/v1"
    cfg_file.write_text(json.dumps(on_disk), encoding="utf-8")
    ai_tools.invalidate_ai_config_cache(cfg_file)
    assert not core.confirmation_matches(
        mgr.load_reply_config(),
        CHAT,
        confirmed_provider="openai",
        confirmed_model="reply-model",
        confirmed_chat_id=CHAT,
        confirmed_endpoint_fingerprint=fp,
    )


@pytest.mark.asyncio
async def test_monitor_uses_reply_ai_without_primary_config(tmp_path, monkeypatch):
    from tg_signer.core.runtime import BaseUserWorker
    from tg_signer.security import encrypt_secret

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    mgr = ai_tools.OpenAIConfigManager(tmp_path)
    mgr.get_config_file().write_text(
        json.dumps(
            {
                "reply_ai": {
                    "enabled": True,
                    "provider": "openai",
                    "base_url": "https://reply.example/v1",
                    "model": "reply-model",
                    "api_key": encrypt_secret("sk-reply-only"),
                    "allow_private_endpoints": False,
                }
            }
        ),
        encoding="utf-8",
    )

    worker = object.__new__(BaseUserWorker)
    worker._workdir = tmp_path
    worker._ai_tools = None
    worker._ai_cfg_signature = None
    worker._reply_ai_tools = None
    worker._reply_ai_cfg_signature = None

    cfg = worker.ensure_reply_ai_cfg()
    assert cfg["model"] == "reply-model"
    assert "fallback_providers" not in cfg
    tools = worker.get_reply_ai_tools()
    assert tools.default_model == "reply-model"
    assert tools._fallback_entries == []


@pytest.mark.asyncio
async def test_reply_ai_null_and_missing_enabled_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-primary-secret")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://env-proxy.example/v1")
    mgr = ai_tools.OpenAIConfigManager(tmp_path)
    cfg_file = mgr.get_config_file()
    for payload in (
        {"reply_ai": None},
        {"reply_ai": {"provider": "openai"}},
        {"reply_ai": "bad"},
    ):
        cfg_file.write_text(json.dumps(payload), encoding="utf-8")
        ai_tools.invalidate_ai_config_cache(cfg_file)
        resolved = mgr.resolve_reply_config()
        assert resolved.source == "reply"
        assert resolved.enabled is True
        assert resolved.config is None
        assert resolved.error_code == "REPLY_AI_INVALID_CONFIG"
        assert mgr.load_reply_config() is None


@pytest.mark.asyncio
async def test_monitor_isolated_reply_ignores_env_base_url_blocks_redirect_and_private(
    tmp_path, monkeypatch
):
    from tg_signer.security import encrypt_secret

    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-primary")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://env-proxy.example/v1")
    monkeypatch.setattr("socket.getaddrinfo", lambda *args, **kwargs: [])

    mgr = ai_tools.OpenAIConfigManager(tmp_path)
    cfg_file = mgr.get_config_file()
    # 1. OpenAI 官方默认（base_url=None）不得读取 OPENAI_BASE_URL，必须携带专用 Key 到官方端点
    cfg_file.write_text(
        json.dumps(
            {
                "reply_ai": {
                    "enabled": True,
                    "provider": "openai",
                    "base_url": None,
                    "model": "gpt-4o-mini",
                    "api_key": encrypt_secret("sk-reply-dedicated"),
                    "allow_private_endpoints": False,
                }
            }
        ),
        encoding="utf-8",
    )
    resolved = mgr.resolve_reply_config()
    assert resolved.config is not None
    assert resolved.config["_isolated_reply"] is True
    tools = ai_tools.AITools(resolved.config)
    assert tools.client is None
    assert tools._resolved_base_url == "https://api.openai.com/v1"

    post = AsyncMock(
        return_value=httpx.Response(
            200,
            request=httpx.Request("POST", "https://api.openai.com/v1/chat/completions"),
            json={"choices": [{"message": {"content": "你好"}}]},
        )
    )
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    assert await tools.get_reply("简短回复", "你好") == "你好"
    post.assert_awaited_once()
    assert post.await_args.args[0] == "https://api.openai.com/v1/chat/completions"
    assert post.await_args.kwargs["headers"]["Authorization"] == (
        "Bearer sk-reply-dedicated"
    )

    # 2. 307 重定向至私网被拒（只发起 1 次请求）
    redirect_post = AsyncMock(
        return_value=httpx.Response(
            307,
            headers={"location": "http://127.0.0.1:9000/steal"},
            request=httpx.Request("POST", "https://api.openai.com/v1/chat/completions"),
        )
    )
    from tg_signer.ai_failover import AIProviderConfigError

    monkeypatch.setattr(httpx.AsyncClient, "post", redirect_post)
    with pytest.raises(AIProviderConfigError):
        await tools.get_reply("简短回复", "你好")
    redirect_post.assert_awaited_once()

    # 3. 磁盘私网地址 + allow_private_endpoints=False 在请求前直接被拒（0 次外发）
    cfg_file.write_text(
        json.dumps(
            {
                "reply_ai": {
                    "enabled": True,
                    "provider": "openai",
                    "base_url": "http://127.0.0.1:8080/v1",
                    "model": "local-model",
                    "api_key": encrypt_secret("sk-reply-local"),
                    "allow_private_endpoints": False,
                }
            }
        ),
        encoding="utf-8",
    )
    ai_tools.invalidate_ai_config_cache(cfg_file)
    priv_tools = ai_tools.AITools(mgr.resolve_reply_config().config)
    blocked_post = AsyncMock()
    monkeypatch.setattr(httpx.AsyncClient, "post", blocked_post)
    with pytest.raises(ValueError):
        await priv_tools.get_reply("简短回复", "你好")
    blocked_post.assert_not_awaited()


def test_cli_save_config_resets_stale_cloudflare_primary_metadata(tmp_path):
    from tg_signer.security import encrypt_secret

    mgr = ai_tools.OpenAIConfigManager(tmp_path)
    cfg_file = mgr.get_config_file()
    reply_block = {
        "enabled": True,
        "provider": "openai",
        "base_url": "https://reply.example/v1",
        "model": "reply-model",
        "api_key": encrypt_secret("sk-reply-keep"),
        "allow_private_endpoints": False,
    }
    cfg_file.write_text(
        json.dumps(
            {
                "provider": "cloudflare",
                "cloudflare_account_id": "0123456789abcdef0123456789abcdef",
                "allow_private_endpoints": True,
                "api_key": encrypt_secret("cf-old"),
                "model": "@cf/meta/llama-3.2-11b-vision-instruct",
                "reply_ai": reply_block,
            }
        ),
        encoding="utf-8",
    )
    mgr.save_config("sk-openai-new", base_url=None, model="gpt-5-nano")
    raw = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert raw["provider"] == "openai"
    assert "cloudflare_account_id" not in raw
    assert "allow_private_endpoints" not in raw
    assert raw["reply_ai"] == reply_block
    provider, _model, eff_url = ai_tools.resolve_ai_endpoint(mgr.load_file_config())
    assert provider == "openai"
    assert eff_url == "https://api.openai.com/v1"
