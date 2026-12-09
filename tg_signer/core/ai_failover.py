"""向后兼容别名：多节点 AI 故障转移实现已下沉到 :mod:`tg_signer.ai_failover`。

历史模块路径 ``tg_signer.core.ai_failover`` 仍必须可用，但它会先执行
``tg_signer.core`` 包的导入副作用（加载插件目录）。决策域等纯领域模块应
直接依赖 ``tg_signer.ai_failover``，避免导入时触发无关的插件 I/O。

这里用 ``sys.modules`` 别名而非 ``from ... import *``，确保补丁与模块
全局变量（例如测试中对 ``tg_signer.core.ai_failover.httpx`` 的 patch）
仍然作用于同一个实现模块。
"""

from __future__ import annotations

import sys

from tg_signer import ai_failover as _implementation

sys.modules[__name__] = _implementation
