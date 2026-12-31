import json
from types import SimpleNamespace

import pytest

from tg_signer.ai_failover import AIProviderManager
from tg_signer.ai_tools import ai_endpoint_fingerprint
from tools.evaluate_button_shadow import compare_reviewed_buttons


@pytest.mark.asyncio
async def test_button_shadow_is_explicit_bounded_and_blind(monkeypatch):
    config = {
        "provider": "openai",
        "model": "gpt-5-nano",
        "base_url": "https://example.test/v1",
        "api_key": "fixture",
    }
    observations = [
        {
            "id": "not-sent",
            "selected": "b0_1",
            "label": label,
            "buttons": [
                {"ref": "b0_1", "text": "今日签到", "selectable": True},
                {"ref": "b0_2", "text": "链接内容", "selectable": False},
            ],
        }
        for label in (None, "incorrect", "correct", "none", "correct", "none")
    ]
    sent = []

    async def mock_provider(self, provider, payload, timeout):
        sent.append(json.dumps(payload, ensure_ascii=False))
        return {
            "choices": [
                {"message": {"content": '{"selected":"b0_1","confidence":0.9}'}}
            ]
        }

    monkeypatch.setattr(AIProviderManager, "_call_single_provider", mock_provider)
    with pytest.raises(ValueError, match="AI_ENDPOINT_CHANGED"):
        await compare_reviewed_buttons(
            observations, "签到", config, confirm_endpoint="obsolete"
        )
    assert sent == []
    confirmed = ai_endpoint_fingerprint(config)
    report = await compare_reviewed_buttons(
        observations, "签到", config, confirm_endpoint=confirmed
    )
    assert report == {
        "reviewed": 3,
        "jev_correct": 2,
        "llm_correct": 2,
        "llm_unavailable": 0,
    }
    assert len(sent) == 3

    for request in sent:
        assert "今日签到" in request
        payload = json.loads(request)
        assert payload["max_completion_tokens"] == 512
        assert "temperature" not in payload
        assert not any(
            key in request for key in ("not-sent", "链接内容", "human_label", "fixture")
        )
    with pytest.raises(ValueError, match="UNSAFE_BUTTON_TARGET"):
        await compare_reviewed_buttons(
            observations,
            "https://example.com/private",
            config,
            confirm_endpoint=confirmed,
        )
    assert len(sent) == 3


@pytest.mark.asyncio
async def test_shadow_respects_private_endpoint_opt_in(monkeypatch):
    from tg_signer.decision import (
        LLMDecisionProvider,
        LLMDecisionResult,
        ProviderRegistry,
    )

    config = {
        "provider": "openai",
        "model": "gpt-5-nano",
        "base_url": "http://127.0.0.1:8080/v1",
        "api_key": "fixture",
        "allow_private_endpoints": True,
    }
    captured = []
    original_register = ProviderRegistry.register

    def register(registry, spec):
        captured.append(spec)
        return original_register(registry, spec)

    async def unavailable(*args, **kwargs):
        return LLMDecisionResult(ok=False, reason_code="PROVIDER_UNAVAILABLE")

    monkeypatch.setattr(ProviderRegistry, "register", register)
    monkeypatch.setattr(LLMDecisionProvider, "evaluate", unavailable)
    sample = {
        "id": "s1",
        "selected": "b0_0",
        "label": "correct",
        "buttons": [{"ref": "b0_0", "text": "今日签到", "selectable": True}],
    }
    report = await compare_reviewed_buttons(
        [sample],
        "签到",
        config,
        confirm_endpoint=ai_endpoint_fingerprint(config),
    )
    assert report["reviewed"] == 1
    assert captured and captured[0].allow_private is True
    assert captured[0].to_failover_config().allow_private is True


def test_shadow_dry_run_reads_only_the_reviewed_revision(tmp_path, monkeypatch, capsys):
    import sys

    from backend.core import config as app_config
    from backend.services import sign_tasks
    from backend.services.semantic.button_replay import propose_button_replacement
    from backend.services.semantic.store import SemanticStore
    from tg_signer.ai_tools import OpenAIConfigManager
    from tg_signer.semantic.models import config_revision
    from tools.evaluate_button_shadow import main

    task = {"chats": [{"chat_id": 11, "actions": [{"action": 3, "text": "领取"}]}]}
    file = tmp_path / "config.json"
    file.write_text(json.dumps(task))
    store = SemanticStore(tmp_path)
    revision = config_revision(task)
    scope = "acct:daily:11:0:8"
    item = propose_button_replacement(
        task, scope=scope, revision=revision, old="领取", new="签到"
    )
    assert item
    suggestion = store.save_suggestion(item)
    observation = store.append(
        {
            "kind": "button",
            "scope": scope,
            "config_revision": revision,
            "state": {"target": "领取"},
            "selected": "b0_0",
            "button_replay": [{"ref": "b0_0", "text": "签到", "selectable": True}],
        }
    )
    monkeypatch.setattr(
        app_config,
        "get_settings",
        lambda: SimpleNamespace(resolve_workdir=lambda: tmp_path),
    )
    monkeypatch.setattr(
        sign_tasks,
        "get_sign_task_service",
        lambda: SimpleNamespace(resolve_task_config_path=lambda **kw: file),
    )
    monkeypatch.setattr(
        OpenAIConfigManager,
        "load_config",
        lambda self: {"api_key": "fixture", "model": "test"},
    )
    monkeypatch.setattr(sys, "argv", ["shadow", suggestion])
    with pytest.raises(SystemExit, match="2"):
        main()
    store.label(observation, scope="acct:daily", label="correct")
    before = store.records_path.read_bytes()
    capsys.readouterr()
    main()
    summary = json.loads(capsys.readouterr().out)
    assert summary["eligible_samples"] == 1
    assert summary["endpoint_fingerprint"]
    assert store.records_path.read_bytes() == before
    assert json.loads(file.read_text()) == task
