# tg_signer/core/flow_context.py
from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Dict, Optional

if TYPE_CHECKING:
    from tg_signer.core.flow_models import TargetMessage

from tg_signer.core.flow_models import StepOutcome, redact_sensitive_value
from tg_signer.core.operation_receipts import OperationAttemptState, OperationReceipt
from tg_signer.core.template import render_template


def _split_top_level(expr: str, sep: str, maxsplit: int = -1) -> list:
    """按分隔符切分表达式，跳过单/双引号内的字面量以及圆括号内的子表达式。

    避免 `vars.name == "cats and dogs"` 或 `(A or B) and C` 这类结构被错误切分。
    maxsplit < 0 表示不限制切分次数；未命中分隔符时返回单元素列表。
    """
    parts: list = []
    buf: list = []
    quote: Optional[str] = None
    paren_depth = 0
    splits = 0
    idx = 0
    while idx < len(expr):
        ch = expr[idx]
        if quote is not None:
            buf.append(ch)
            if ch == quote:
                quote = None
            idx += 1
            continue
        if ch in {"'", '"'}:
            quote = ch
            buf.append(ch)
            idx += 1
            continue
        if ch == "(":
            paren_depth += 1
            buf.append(ch)
            idx += 1
            continue
        if ch == ")":
            if paren_depth > 0:
                paren_depth -= 1
            buf.append(ch)
            idx += 1
            continue
        if (
            paren_depth == 0
            and (maxsplit < 0 or splits < maxsplit)
            and expr.startswith(sep, idx)
        ):
            parts.append("".join(buf))
            buf = []
            splits += 1
            idx += len(sep)
            continue
        buf.append(ch)
        idx += 1
    parts.append("".join(buf))
    return parts


class ScopedFlowContext:
    """四级作用域上下文管理器：system -> account -> vars -> steps"""

    def __init__(
        self,
        system: Optional[Dict[str, Any]] = None,
        account: Optional[Dict[str, Any]] = None,
    ):
        self.system = system or {}
        self.account = account or {}
        self.vars: Dict[str, Any] = {}
        self.step_outcomes: Dict[str, StepOutcome] = {}
        self.step_history: list[StepOutcome] = []
        self.last_output: str = ""
        self.topic_last_outputs: Dict[tuple[int, int], str] = {}
        self.operation_receipts: list[OperationReceipt] = []
        self.checkpoint_owner_node_id: str | None = None
        self.last_received_text: str = ""
        self.target_messages: list[TargetMessage] = []

    def begin_operation(
        self, operation_id: str, node_id: str, attempt: int, kind: str
    ) -> OperationReceipt:
        receipt = OperationReceipt(operation_id, node_id, attempt, kind)
        self.operation_receipts.append(receipt)
        return receipt

    def get_operation_receipt(self, operation_id: str) -> Optional[OperationReceipt]:
        return next(
            (
                r
                for r in reversed(self.operation_receipts)
                if r.operation_id == operation_id
            ),
            None,
        )

    def mark_operation_attempted(
        self, operation_id: str, remote_id: Optional[str] = None
    ) -> OperationReceipt:
        receipt = self.get_operation_receipt(operation_id)
        if receipt is None:
            raise KeyError(operation_id)
        receipt.state = OperationAttemptState.ATTEMPTED
        receipt.remote_id = remote_id
        return receipt

    def mark_operation_confirmed(
        self, operation_id: str, evidence: dict[str, Any]
    ) -> OperationReceipt:
        receipt = self.get_operation_receipt(operation_id)
        if receipt is None:
            raise KeyError(operation_id)
        receipt.state = OperationAttemptState.CONFIRMED
        receipt.evidence = dict(evidence)
        return receipt

    def set_last_output(
        self,
        output: str,
        chat_id: Optional[int] = None,
        thread_id: Optional[int] = None,
    ) -> None:
        """Store topic output separately; retain the legacy slot for plain chats."""
        if chat_id is not None and thread_id is not None:
            self.topic_last_outputs[(chat_id, thread_id)] = output
        else:
            self.last_output = output

    def get_last_output(
        self, chat_id: Optional[int] = None, thread_id: Optional[int] = None
    ) -> str:
        if chat_id is not None and thread_id is not None:
            return self.topic_last_outputs.get((chat_id, thread_id), "")
        return self.last_output

    def set_var(self, key: str, value: Any) -> None:
        self.vars[key] = value

    def get_var(self, key: str, default: Any = None) -> Any:
        return self.vars.get(key, default)

    def has_var(self, key: str) -> bool:
        return key in self.vars

    def get(self, path: str, default: Any = None) -> Any:
        """支持点号路径安全读取任意作用域变量（如 vars.token、account.name 等）"""
        scope = self.build_scope_dict()
        val = self._resolve_path(scope, path)
        return val if val is not None else default

    def to_dict(self, redact_sensitive: bool = False) -> Dict[str, Any]:
        """将上下文完整状态序列化为字典，支持断点备份与脱敏输出"""
        vars_dict = (
            redact_sensitive_value(self.vars) if redact_sensitive else dict(self.vars)
        )
        account_dict = (
            redact_sensitive_value(self.account)
            if redact_sensitive
            else dict(self.account)
        )
        return {
            "system": dict(self.system),
            "account": account_dict,
            "vars": vars_dict,
            "last_output": self.last_output,
            "last_received_text": self.last_received_text,
            "target_messages": [
                {
                    "chat_id": tm.chat_id,
                    "message_id": tm.message_id,
                    "thread_id": tm.thread_id,
                    "kind": tm.kind,
                    "text": tm.text,
                    "received_at": tm.received_at,
                    "source": tm.source,
                }
                for tm in getattr(self, "target_messages", [])
            ],
            "topic_last_outputs": [
                {"chat_id": chat_id, "thread_id": thread_id, "output": output}
                for (chat_id, thread_id), output in self.topic_last_outputs.items()
            ],
            "step_outcomes": {
                nid: so.to_dict(redact_sensitive=redact_sensitive)
                for nid, so in self.step_outcomes.items()
            },
            "step_history": [
                so.to_dict(redact_sensitive=redact_sensitive)
                for so in self.step_history
            ],
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> ScopedFlowContext:
        """从字典无损还原上下文状态"""
        ctx = cls(
            system=dict(data.get("system", {})),
            account=dict(data.get("account", {})),
        )
        ctx.vars = dict(data.get("vars", {}))
        ctx.last_output = data.get("last_output", "")
        ctx.last_received_text = str(data.get("last_received_text", ""))
        raw_target_messages = data.get("target_messages")
        if isinstance(raw_target_messages, list):
            from tg_signer.core.flow_models import TargetMessage

            ctx.target_messages = [
                TargetMessage(**tm) if isinstance(tm, dict) else tm
                for tm in raw_target_messages
            ]
        for item in data.get("topic_last_outputs", []):
            if isinstance(item, dict):
                ctx.topic_last_outputs[
                    (int(item["chat_id"]), int(item["thread_id"]))
                ] = item["output"]
        raw_outcomes = data.get("step_outcomes", {})
        for nid, o_dict in raw_outcomes.items():
            if isinstance(o_dict, StepOutcome):
                ctx.step_outcomes[nid] = o_dict
            elif isinstance(o_dict, dict):
                ctx.step_outcomes[nid] = StepOutcome.from_dict(o_dict)
        raw_history = data.get("step_history")
        if isinstance(raw_history, list):
            ctx.step_history = [
                StepOutcome.from_dict(item)
                for item in raw_history
                if isinstance(item, dict)
            ]
        else:
            ctx.step_history = list(ctx.step_outcomes.values())
        return ctx

    def record_step_outcome(self, outcome: StepOutcome) -> None:
        self.step_outcomes[outcome.node_id] = outcome
        self.step_history.append(outcome)
        if outcome.output_text and outcome.updates_last_output:
            self.last_output = outcome.output_text
        if outcome.extracted_vars:
            self.vars.update(outcome.extracted_vars)

    def build_scope_dict(self, default_output: str = "") -> Dict[str, Any]:
        """构建渲染与条件判定时可见的完整层次结构字典"""
        curr_output = self.last_output or default_output
        steps_dict: Dict[str, Any] = {}
        ordered_outcomes: list[StepOutcome] = list(self.step_outcomes.values())

        for idx, so in enumerate(ordered_outcomes, start=1):
            step_obj: Dict[str, Any] = {
                "output": so.output_text,
                "status": so.status.value,
                "matched_terminal": so.matched_terminal,
            }
            if so.extracted_vars:
                step_obj.update(so.extracted_vars)
            step_obj.update(so.reply_fields)
            steps_dict[so.node_id] = step_obj
            steps_dict[str(idx)] = step_obj

        prev = {"output": curr_output, "buttons": [], "links": []}
        if self.step_history:
            prev.update(self.step_history[-1].reply_fields)
        scope = {
            "system": self.system,
            "account": self.account,
            "vars": self.vars,
            "steps": steps_dict,
            "step": steps_dict,
            "prev": prev,
            "last_output": curr_output,
            "last_received_text": getattr(self, "last_received_text", ""),
        }
        return scope

    def render(self, template_str: str) -> str:
        """将模板中的四级作用域插值渲染为实际文本"""
        scope = self.build_scope_dict()
        return render_template(template_str, scope)

    def _eval_operand(self, scope: Dict[str, Any], raw_part: str) -> Any:
        """智能解析判定操作数：支持字符串字面量、布尔值、数值与作用域变量"""
        text = raw_part.strip()
        if not text:
            return ""
        # 1. 引号包裹的字符串字面量
        if (text.startswith("'") and text.endswith("'")) or (
            text.startswith('"') and text.endswith('"')
        ):
            return text[1:-1]
        # 2. 布尔与空值字面量
        low = text.lower()
        if low == "true":
            return True
        if low == "false":
            return False
        if low in ("none", "null"):
            return None
        # 3. 整型或浮点数字面量
        if text.isdigit() or (text.startswith("-") and text[1:].isdigit()):
            try:
                return int(text)
            except ValueError:
                pass
        try:
            return float(text)
        except ValueError:
            pass
        # 4. 尝试变量路径解析
        resolved = self._resolve_path(scope, text)
        if resolved is not None:
            return resolved
        return text

    def eval_expression(self, expr: str, default: Any = None) -> Any:
        """安全求值表达式，支持三元表达式 cond ? val1 : val2 与直接变量解析"""
        if not expr:
            return default
        expr = expr.strip()
        scope = self.build_scope_dict()
        if "?" in expr and ":" in expr:
            m = re.match(r"^(.+?)\s*\?\s*(.+?)\s*:\s*(.+)$", expr)
            if m:
                cond_part = m.group(1).strip()
                val_true = m.group(2).strip()
                val_false = m.group(3).strip()
                if self.eval_condition(cond_part):
                    return self._eval_operand(scope, val_true)
                else:
                    return self._eval_operand(scope, val_false)
        return self._eval_operand(scope, expr)

    def eval_condition(self, expr: str, default_output: str = "") -> bool:
        if not expr:
            return True
        scope = self.build_scope_dict(default_output)
        expr = expr.strip()

        # 剥离成对的外层括号
        while expr.startswith("(") and expr.endswith(")"):
            depth = 0
            is_matched_outer = True
            for c in expr[:-1]:
                if c == "(":
                    depth += 1
                elif c == ")":
                    depth -= 1
                    if depth == 0:
                        is_matched_outer = False
                        break
            if is_matched_outer and depth == 1:
                expr = expr[1:-1].strip()
            else:
                break

        # 复合表达式取反支持：not (expr) 或 !(expr)
        if expr.startswith("not ") and expr[4:].strip().startswith("("):
            return not self.eval_condition(expr[4:].strip(), default_output)
        if expr.startswith("!") and expr[1:].strip().startswith("("):
            return not self.eval_condition(expr[1:].strip(), default_output)

        # 0. 复合逻辑或/与判定（支持表达式组合）
        if " or " in expr:
            sub_exprs = _split_top_level(expr, " or ")
            if len(sub_exprs) > 1:
                return any(
                    self.eval_condition(sub.strip(), default_output)
                    for sub in sub_exprs
                )
        if " and " in expr:
            sub_exprs = _split_top_level(expr, " and ")
            if len(sub_exprs) > 1:
                return all(
                    self.eval_condition(sub.strip(), default_output)
                    for sub in sub_exprs
                )

        # 1. 成员包含关系判定
        if " not in " in expr:
            parts = _split_top_level(expr, " not in ", 1)
            if len(parts) == 2:
                target = self._eval_operand(scope, parts[0])
                src = self._eval_operand(scope, parts[1])
                if isinstance(src, (list, tuple, set)):
                    return target not in src
                return str(target) not in str(src)
        elif " in " in expr:
            parts = _split_top_level(expr, " in ", 1)
            if len(parts) == 2:
                target = self._eval_operand(scope, parts[0])
                src = self._eval_operand(scope, parts[1])
                if isinstance(src, (list, tuple, set)):
                    return target in src
                return str(target) in str(src)

        # 2. 文本包含关系判定
        if " not contains " in expr:
            parts = _split_top_level(expr, " not contains ", 1)
            if len(parts) == 2:
                src = self._eval_operand(scope, parts[0])
                target = self._eval_operand(scope, parts[1])
                if isinstance(src, (list, tuple, set)):
                    return target not in src
                return str(target) not in str(src)
        elif " contains " in expr:
            parts = _split_top_level(expr, " contains ", 1)
            if len(parts) == 2:
                src = self._eval_operand(scope, parts[0])
                target = self._eval_operand(scope, parts[1])
                if isinstance(src, (list, tuple, set)):
                    return target in src
                return str(target) in str(src)

        # 3. 正则匹配
        if " matches " in expr:
            parts = _split_top_level(expr, " matches ", 1)
            if len(parts) == 2:
                src_val = str(self._eval_operand(scope, parts[0]) or "")
                pattern = str(self._eval_operand(scope, parts[1]) or "")
                try:
                    return bool(re.search(pattern, src_val))
                except re.error:
                    return False

        # 4. 数值大小比较（优先检测复合比较符号）
        if " >= " in expr:
            parts = _split_top_level(expr, " >= ", 1)
            if len(parts) == 2:
                v1 = self._eval_operand(scope, parts[0])
                v2 = self._eval_operand(scope, parts[1])
                try:
                    return float(v1) >= float(v2)
                except (ValueError, TypeError):
                    return False
        elif " <= " in expr:
            parts = _split_top_level(expr, " <= ", 1)
            if len(parts) == 2:
                v1 = self._eval_operand(scope, parts[0])
                v2 = self._eval_operand(scope, parts[1])
                try:
                    return float(v1) <= float(v2)
                except (ValueError, TypeError):
                    return False
        elif " > " in expr:
            parts = _split_top_level(expr, " > ", 1)
            if len(parts) == 2:
                v1 = self._eval_operand(scope, parts[0])
                v2 = self._eval_operand(scope, parts[1])
                try:
                    return float(v1) > float(v2)
                except (ValueError, TypeError):
                    return False
        elif " < " in expr:
            parts = _split_top_level(expr, " < ", 1)
            if len(parts) == 2:
                v1 = self._eval_operand(scope, parts[0])
                v2 = self._eval_operand(scope, parts[1])
                try:
                    return float(v1) < float(v2)
                except (ValueError, TypeError):
                    return False

        # 5. 相等性判定
        if " == " in expr:
            parts = _split_top_level(expr, " == ", 1)
            if len(parts) == 2:
                v1 = self._eval_operand(scope, parts[0])
                v2 = self._eval_operand(scope, parts[1])
                if isinstance(v1, (int, float)) and isinstance(v2, (int, float)):
                    return v1 == v2
                if isinstance(v1, bool) or isinstance(v2, bool):
                    return bool(v1) is bool(v2)
                return str(v1) == str(v2)

        if " != " in expr:
            parts = _split_top_level(expr, " != ", 1)
            if len(parts) == 2:
                v1 = self._eval_operand(scope, parts[0])
                v2 = self._eval_operand(scope, parts[1])
                if isinstance(v1, (int, float)) and isinstance(v2, (int, float)):
                    return v1 != v2
                if isinstance(v1, bool) or isinstance(v2, bool):
                    return bool(v1) is not bool(v2)
                return str(v1) != str(v2)

        # 6. 单一变量真值或取反（如 !vars.disabled, not vars.disabled, vars.enabled）
        if expr.startswith("!"):
            var_path = expr[1:].strip()
            return not bool(self._resolve_path(scope, var_path))
        if expr.startswith("not "):
            var_path = expr[4:].strip()
            return not bool(self._resolve_path(scope, var_path))

        # 7. 单一变量真值直接判定
        if expr:
            return bool(self._resolve_path(scope, expr))

        return True

    # 别名，保持与引擎调用语义一致
    evaluate_condition = eval_condition

    def _resolve_path(self, data: Dict[str, Any], path: str) -> Any:
        tokens = path.split(".")
        cur: Any = data
        for t in tokens:
            if isinstance(cur, dict):
                if t in cur:
                    cur = cur[t]
                elif t.isdigit() and int(t) in cur:
                    cur = cur[int(t)]
                else:
                    return None
            elif isinstance(cur, (list, tuple)) and t.isdigit():
                idx = int(t)
                if 0 <= idx < len(cur):
                    cur = cur[idx]
                else:
                    return None
            else:
                return None
        return cur
