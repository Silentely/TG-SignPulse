from __future__ import annotations

import ast
import base64
import datetime
import hashlib
import json
import random
import re
import urllib.parse
import uuid
from typing import Any, Callable, Dict, Optional

# 数据字典条目解析器（由宿主应用注册，解耦独立 CLI 与 Web 宿主）
DataDictResolver = Callable[[str, str], Optional[str]]
_DATA_DICT_RESOLVER: Optional[DataDictResolver] = None


def set_data_dict_resolver(resolver: Optional[DataDictResolver]) -> None:
    """注册外部数据字典条目解析器（由宿主应用注册，避免 tg_signer 逆向依赖 backend）。"""
    global _DATA_DICT_RESOLVER
    _DATA_DICT_RESOLVER = resolver


def get_data_dict_resolver() -> Optional[DataDictResolver]:
    """获取当前注册的数据字典解析器。"""
    return _DATA_DICT_RESOLVER


def _resolve_dict_entry(name: str, mode: str) -> Optional[str]:
    """通过依赖注入的解析器读取数据字典；若未注入且处于完整应用环境，兼容性回退。"""
    if _DATA_DICT_RESOLVER is not None:
        try:
            return _DATA_DICT_RESOLVER(name, mode)
        except Exception:
            pass
    # 宿主回退：允许在未显式调用 set_data_dict_resolver 时按需获取单例
    try:
        import sys

        if "backend.services.data_dict" in sys.modules or "backend" in sys.modules:
            from backend.services.data_dict import get_data_dict_service

            return get_data_dict_service().get_entry(name, mode=mode)
    except Exception:
        pass
    return None


# 匹配 {{ expression }}
_TEMPLATE_PATTERN = re.compile(r"\{\{\s*(.*?)\s*\}\}")

# 匹配 {dict:name} 或 {dict:name:round_robin}
_DICT_MACRO_PATTERN = re.compile(r"\{dict:([a-zA-Z0-9_-]+)(?::(random|round_robin))?\}")
_TEMPLATE_OR_MACRO_PATTERN = re.compile(
    rf"{_TEMPLATE_PATTERN.pattern}|{_DICT_MACRO_PATTERN.pattern}"
)


def _render_dict_macros(template_str: str) -> str:
    """解析并替换字符串中的 {dict:name} 与 {dict:name:round_robin} 动态词条宏。"""
    if not isinstance(template_str, str) or "{dict:" not in template_str:
        return template_str

    def _replace_dict_macro(match: re.Match) -> str:
        name = match.group(1)
        mode = match.group(2) or "random"
        val = _resolve_dict_entry(name, mode)
        return val if val is not None else match.group(0)

    return _DICT_MACRO_PATTERN.sub(_replace_dict_macro, template_str)


class _SafeEvaluator(ast.NodeVisitor):
    """基于 AST 的安全表达式求值器，杜绝代码注入与属性逃逸。"""

    ALLOWED_NODE_TYPES = (
        ast.Expression,
        ast.Constant,
        ast.Name,
        ast.Attribute,
        ast.Subscript,
        ast.Call,
        ast.BinOp,
        ast.UnaryOp,
        ast.Add,
        ast.Sub,
        ast.Mult,
        ast.Div,
        ast.Mod,
        ast.USub,
        ast.UAdd,
        ast.List,
        ast.Tuple,
        ast.Dict,
        ast.Starred,
        ast.IfExp,
        ast.Compare,
        ast.Eq,
        ast.NotEq,
        ast.Lt,
        ast.LtE,
        ast.Gt,
        ast.GtE,
        ast.In,
        ast.NotIn,
    )

    def __init__(self, context: Dict[str, Any]):
        self.context = context

    def evaluate(self, expr_str: str) -> Any:
        expr_str = expr_str.strip()
        if not expr_str:
            return ""
        # 兼容模板点号数字索引，如 steps.1.output 转换为 steps[1].output
        norm_expr = re.sub(
            r"([a-zA-Z0-9_\]])\.([0-9]+)(?=\.|$|\[)", r"\1[\2]", expr_str
        )
        # 兼容三元表达式 cond ? val1 : val2 转换为标准 if-else 表达式
        if "?" in norm_expr and ":" in norm_expr:
            m = re.match(r"^(.+?)\s*\?\s*(.+?)\s*:\s*(.+)$", norm_expr)
            if m:
                norm_expr = f"({m.group(2).strip()}) if ({m.group(1).strip()}) else ({m.group(3).strip()})"
        parsed = ast.parse(norm_expr, mode="eval")
        return self.visit(parsed)

    def generic_visit(self, node: ast.AST) -> Any:
        if not isinstance(node, self.ALLOWED_NODE_TYPES):
            raise ValueError(f"安全限制：不支持的表达式节点类型 {type(node).__name__}")
        return super().generic_visit(node)

    def visit_Expression(self, node: ast.Expression) -> Any:
        return self.visit(node.body)

    def visit_Constant(self, node: ast.Constant) -> Any:
        return node.value

    def visit_Name(self, node: ast.Name) -> Any:
        if node.id.startswith("__"):
            raise ValueError(f"安全限制：禁止访问私有变量 {node.id}")
        if node.id in self.context:
            return self.context[node.id]
        raise NameError(f"未定义的模板变量: '{node.id}'")

    def visit_Attribute(self, node: ast.Attribute) -> Any:
        attr_lower = node.attr.lower()
        if node.attr.startswith("__") or attr_lower in (
            "format",
            "format_map",
            "__globals__",
            "__code__",
            "__closure__",
            "__func__",
            "__self__",
            "__subclasses__",
            "__bases__",
            "__mro__",
            "gi_frame",
            "cr_frame",
            "f_locals",
            "f_globals",
            "f_builtins",
        ):
            raise ValueError(f"安全限制：禁止访问受保护属性或格式化方法 {node.attr}")
        obj = self.visit(node.value)
        if obj is None:
            return ""
        if isinstance(obj, dict):
            return obj.get(node.attr, "")
        if hasattr(obj, node.attr):
            attr_val = getattr(obj, node.attr)
            # 禁止调用危险的内置方法或模块属性
            if hasattr(attr_val, "__self__") and isinstance(
                attr_val.__self__, (type, type(object))
            ):
                raise ValueError(f"安全限制：禁止访问类型方法 {node.attr}")
            return attr_val
        return ""

    def visit_Subscript(self, node: ast.Subscript) -> Any:
        obj = self.visit(node.value)
        # 针对 Python 3.8 的 ast.Index 兼容
        if hasattr(ast, "Index") and isinstance(node.slice, ast.Index):  # type: ignore[attr-defined]
            key = self.visit(node.slice.value)  # type: ignore[attr-defined]
        else:
            key = self.visit(node.slice)

        if obj is None:
            return ""
        try:
            return obj[key]
        except (KeyError, IndexError, TypeError):
            # 支持数字字符串作为 dict 键的灵活匹配
            if isinstance(obj, dict) and str(key) in obj:
                return obj[str(key)]
            return ""

    def visit_Starred(self, node: ast.Starred) -> Any:
        return self.visit(node.value)

    def visit_Call(self, node: ast.Call) -> Any:
        func = self.visit(node.func)
        if not callable(func):
            raise TypeError(f"'{func}' 不是可调用对象")
        args = []
        for arg in node.args:
            if isinstance(arg, ast.Starred):
                unpacked = self.visit(arg.value)
                if isinstance(unpacked, (list, tuple, set)):
                    args.extend(unpacked)
                else:
                    args.append(unpacked)
            else:
                args.append(self.visit(arg))
        kwargs = {}
        for kw in node.keywords:
            if kw.arg is None:
                unpacked = self.visit(kw.value)
                if isinstance(unpacked, dict):
                    kwargs.update(unpacked)
            else:
                kwargs[kw.arg] = self.visit(kw.value)
        return func(*args, **kwargs)

    def visit_BinOp(self, node: ast.BinOp) -> Any:
        left = self.visit(node.left)
        right = self.visit(node.right)
        if isinstance(node.op, ast.Add):
            return left + right
        elif isinstance(node.op, ast.Sub):
            return left - right
        elif isinstance(node.op, ast.Mult):
            return left * right
        elif isinstance(node.op, ast.Div):
            return left / right
        elif isinstance(node.op, ast.Mod):
            return left % right
        raise ValueError(f"不支持的运算符 {type(node.op).__name__}")

    def visit_UnaryOp(self, node: ast.UnaryOp) -> Any:
        operand = self.visit(node.operand)
        if isinstance(node.op, ast.USub):
            return -operand
        elif isinstance(node.op, ast.UAdd):
            return +operand
        raise ValueError(f"不支持的一元运算符 {type(node.op).__name__}")

    def visit_IfExp(self, node: ast.IfExp) -> Any:
        test_val = self.visit(node.test)
        if test_val:
            return self.visit(node.body)
        return self.visit(node.orelse)

    def visit_Compare(self, node: ast.Compare) -> Any:
        left = self.visit(node.left)
        for op, comparator in zip(node.ops, node.comparators, strict=True):
            right = self.visit(comparator)
            if isinstance(op, ast.Eq):
                res = left == right
            elif isinstance(op, ast.NotEq):
                res = left != right
            elif isinstance(op, ast.Lt):
                res = left < right
            elif isinstance(op, ast.LtE):
                res = left <= right
            elif isinstance(op, ast.Gt):
                res = left > right
            elif isinstance(op, ast.GtE):
                res = left >= right
            elif isinstance(op, ast.In):
                res = left in right
            elif isinstance(op, ast.NotIn):
                res = left not in right
            else:
                raise ValueError(f"不支持的比较运算符 {type(op).__name__}")
            if not res:
                return False
            left = right
        return True

    def visit_List(self, node: ast.List) -> Any:
        res = []
        for elt in node.elts:
            if isinstance(elt, ast.Starred):
                unpacked = self.visit(elt.value)
                if isinstance(unpacked, (list, tuple, set)):
                    res.extend(unpacked)
                else:
                    res.append(unpacked)
            else:
                res.append(self.visit(elt))
        return res

    def visit_Tuple(self, node: ast.Tuple) -> Any:
        res = []
        for elt in node.elts:
            if isinstance(elt, ast.Starred):
                unpacked = self.visit(elt.value)
                if isinstance(unpacked, (list, tuple, set)):
                    res.extend(unpacked)
                else:
                    res.append(unpacked)
            else:
                res.append(self.visit(elt))
        return tuple(res)

    def visit_Dict(self, node: ast.Dict) -> Any:
        res = {}
        for k, v in zip(node.keys, node.values, strict=True):
            if k is None:
                unpacked = self.visit(v)
                if isinstance(unpacked, dict):
                    res.update(unpacked)
            else:
                res[self.visit(k)] = self.visit(v)
        return res


def _build_default_template_context(
    extra_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """构建默认的安全上下文函数与变量。"""
    now = datetime.datetime.now()
    utcnow = datetime.datetime.now(datetime.timezone.utc)

    def _random_int(a: int, b: int) -> int:
        return random.randint(int(a), int(b))

    def _random_choice(*choices: Any) -> Any:
        if not choices:
            return ""
        if len(choices) == 1 and isinstance(choices[0], (list, tuple)):
            choices = choices[0]
        return random.choice(choices)

    def _gen_uuid(short: bool = True) -> str:
        uid = str(uuid.uuid4())
        return uid.replace("-", "")[:8] if short else uid

    def _dict_entry(name: str, mode: str = "random") -> str:
        val = _resolve_dict_entry(name, mode)
        return val if val is not None else ""

    def _extract_re(pattern: str, text: Any, group: int | str = 1) -> str:
        if not text:
            return ""
        m = re.search(str(pattern), str(text))
        if not m:
            return ""
        try:
            if isinstance(group, int):
                return m.group(group)
            return m.groupdict().get(str(group), "")
        except (IndexError, KeyError):
            return m.group(0)

    def _json_dumps(obj: Any) -> str:
        return json.dumps(obj, ensure_ascii=False)

    def _json_loads(text: Any) -> Any:
        if not text:
            return None
        return json.loads(str(text))

    def _add(a: Any, b: Any) -> Any:
        try:
            return a + b
        except Exception:
            return float(a) + float(b)

    def _sub(a: Any, b: Any) -> Any:
        try:
            return a - b
        except Exception:
            return float(a) - float(b)

    def _mul(a: Any, b: Any) -> Any:
        try:
            return a * b
        except Exception:
            return float(a) * float(b)

    def _div(a: Any, b: Any) -> Any:
        try:
            divisor = float(b)
            return 0 if divisor == 0 else float(a) / divisor
        except Exception:
            return 0

    def _mod(a: Any, b: Any) -> Any:
        try:
            divisor = int(b)
            return 0 if divisor == 0 else int(a) % divisor
        except Exception:
            return 0

    def _clamp(val: Any, min_v: Any, max_v: Any) -> Any:
        try:
            return max(min_v, min(val, max_v))
        except Exception:
            return val

    def _ternary(cond: Any, val_true: Any, val_false: Any) -> Any:
        return val_true if cond else val_false

    def _base64_encode(text: Any) -> str:
        try:
            return base64.b64encode(str(text).encode("utf-8")).decode("utf-8")
        except Exception:
            return ""

    def _base64_decode(text: Any) -> str:
        try:
            return base64.b64decode(str(text)).decode("utf-8", errors="replace")
        except Exception:
            return ""

    def _md5(text: Any) -> str:
        try:
            return hashlib.md5(str(text).encode("utf-8")).hexdigest()
        except Exception:
            return ""

    def _sha256(text: Any) -> str:
        try:
            return hashlib.sha256(str(text).encode("utf-8")).hexdigest()
        except Exception:
            return ""

    def _url_encode(text: Any) -> str:
        try:
            return urllib.parse.quote(str(text))
        except Exception:
            return ""

    def _url_decode(text: Any) -> str:
        try:
            return urllib.parse.unquote(str(text))
        except Exception:
            return ""

    def _replace_str(text: Any, old: Any, new: Any) -> str:
        try:
            return str(text).replace(str(old), str(new))
        except Exception:
            return str(text)

    def _split_str(text: Any, sep: Any = None) -> list[str]:
        try:
            return str(text).split(sep if sep is not None else None)
        except Exception:
            return [str(text)]

    def _join_seq(items: Any, sep: Any = "") -> str:
        try:
            if isinstance(items, (list, tuple, set)):
                return str(sep).join(str(i) for i in items)
            return str(items)
        except Exception:
            return ""

    ctx: Dict[str, Any] = {
        "now": now,
        "utcnow": utcnow,
        "date": now.strftime("%Y-%m-%d"),
        "time": now.strftime("%H:%M:%S"),
        "timestamp": int(now.timestamp()),
        "timestamp_ms": int(now.timestamp() * 1000),
        "year": now.year,
        "month": f"{now.month:02d}",
        "day": f"{now.day:02d}",
        "weekday": now.isoweekday(),
        "random_int": _random_int,
        "randint": _random_int,
        "random_choice": _random_choice,
        "choice": _random_choice,
        "uuid": _gen_uuid,
        "dict_entry": _dict_entry,
        "extract": _extract_re,
        "re_search": _extract_re,
        "json_dumps": _json_dumps,
        "json_loads": _json_loads,
        "add": _add,
        "sub": _sub,
        "mul": _mul,
        "div": _div,
        "mod": _mod,
        "clamp": _clamp,
        "ternary": _ternary,
        "iff": _ternary,
        "base64_encode": _base64_encode,
        "b64encode": _base64_encode,
        "base64_decode": _base64_decode,
        "b64decode": _base64_decode,
        "md5": _md5,
        "sha256": _sha256,
        "url_encode": _url_encode,
        "url_decode": _url_decode,
        "trim": lambda s: str(s).strip(),
        "strip": lambda s: str(s).strip(),
        "upper": lambda s: str(s).upper(),
        "lower": lambda s: str(s).lower(),
        "replace": _replace_str,
        "split": _split_str,
        "join": _join_seq,
        "str": str,
        "int": int,
        "float": float,
        "bool": bool,
        "list": list,
        "dict": dict,
        "len": len,
        "min": min,
        "max": max,
        "abs": abs,
        "round": round,
        "sum": sum,
    }
    if extra_context:
        ctx.update(extra_context)
    return ctx


def render_template(
    template_str: str,
    context: Optional[Dict[str, Any]] = None,
    *,
    expand_inserted_macros: bool = True,
) -> str:
    """对字符串中的 {{ expression }} 以及 {dict:...} 宏进行安全渲染。

    先计算 {{ expression }} 表达式，再替换 {dict:...} 词条宏，
    杜绝词条内容中包含的 {{ ... }} 发生二次求值注入。
    """
    if not isinstance(template_str, str):
        return template_str

    if not expand_inserted_macros:
        evaluator = _SafeEvaluator(_build_default_template_context(context))

        def _replace_original(match: re.Match) -> str:
            if match.group(1) is None:
                return _render_dict_macros(match.group(0))
            return _render_expression(match, evaluator)

        return _TEMPLATE_OR_MACRO_PATTERN.sub(_replace_original, template_str)

    result_str = template_str
    if "{{" in result_str:
        full_context = _build_default_template_context(context)
        evaluator = _SafeEvaluator(full_context)

        result_str = _TEMPLATE_PATTERN.sub(
            lambda match: _render_expression(match, evaluator), result_str
        )

    result_str = _render_dict_macros(result_str)
    return result_str


def _render_expression(match: re.Match, evaluator: _SafeEvaluator) -> str:
    try:
        val = evaluator.evaluate(match.group(1))
        return "" if val is None else str(val)
    except Exception:
        return match.group(0)


def render_template_recursive(
    data: Any,
    context: Optional[Dict[str, Any]] = None,
) -> Any:
    """递归渲染字典、列表、元组或字符串中的模板宏变量。"""
    if isinstance(data, str):
        return render_template(data, context)
    elif isinstance(data, dict):
        return {k: render_template_recursive(v, context) for k, v in data.items()}
    elif isinstance(data, list):
        return [render_template_recursive(item, context) for item in data]
    elif isinstance(data, tuple):
        return tuple(render_template_recursive(item, context) for item in data)
    return data
