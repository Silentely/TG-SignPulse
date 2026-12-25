"""决策域的导入边界：不得因导入 decision 包而触发 core 包的插件扫描副作用。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_core_ai_failover_is_alias_of_canonical_module():
    """历史路径保持兼容，且与规范模块是同一个对象（patch 仍可生效）。"""
    import tg_signer.ai_failover as canonical
    import tg_signer.core.ai_failover as legacy

    assert legacy is canonical
    assert legacy.AIProviderManager is canonical.AIProviderManager


def test_decision_import_does_not_pull_in_core_package():
    """决策域是纯领域模块，导入它不应加载插件目录或执行插件代码。"""
    code = (
        "import sys\n"
        "import tg_signer.decision\n"
        "assert 'tg_signer.core' not in sys.modules, "
        "'decision import must not load tg_signer.core'\n"
        "print('ok')\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    env.pop("APP_DATA_DIR", None)
    env.pop("TG_SIGNER_DATA_DIR", None)
    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip().endswith("ok")


def test_ai_tools_uses_canonical_ai_failover_import():
    """生产内部模块 tg_signer/ai_tools.py 不得继续依赖旧 shim tg_signer.core.ai_failover。"""
    source = (REPO_ROOT / "tg_signer" / "ai_tools.py").read_text(encoding="utf-8")
    assert "tg_signer.core.ai_failover" not in source
