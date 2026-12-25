"""测试执行器在调度动作时对 ai_prompt 模板宏变量的渲染能力。"""

from __future__ import annotations

from tg_signer.config import ReplyByCalculationProblemAction
from tg_signer.core.signer_runner import _copy_action_with
from tg_signer.core.template import render_template


def test_ai_prompt_template_rendering():
    action = ReplyByCalculationProblemAction(
        ai_prompt="当前账号: {{ account.name }}，请解决题目"
    )
    tmpl_ctx = {
        "account": {"name": "test_bot_1"},
        "chat": {"id": 12345, "name": "Test Group"},
    }
    rendered_prompt = render_template(action.ai_prompt, tmpl_ctx)
    assert rendered_prompt == "当前账号: test_bot_1，请解决题目"
    new_action = _copy_action_with(action, ai_prompt=rendered_prompt)
    assert new_action.ai_prompt == "当前账号: test_bot_1，请解决题目"


def test_copy_action_with_is_shared_between_flow_adapter_and_signer_runner():
    from types import SimpleNamespace

    from tg_signer.core import flow_adapter, signer_runner

    assert flow_adapter._copy_action_with is signer_runner._copy_action_with
    assert flow_adapter.copy_action_with is signer_runner._copy_action_with

    # 覆盖普通对象（无 model_copy / copy 方法）的浅拷贝与字段更新
    plain = SimpleNamespace(text="old", extra=1)
    cloned = flow_adapter.copy_action_with(plain, text="new")
    assert cloned is not plain
    assert cloned.text == "new"
    assert cloned.extra == 1
    assert plain.text == "old"
