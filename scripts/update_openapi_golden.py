#!/usr/bin/env python3
"""导出确定排序的 FastAPI OpenAPI 契约 golden 文件。

用法：
    .venv/bin/python scripts/update_openapi_golden.py
"""

from __future__ import annotations

import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
GOLDEN_PATH = REPO_ROOT / "tests" / "baselines" / "openapi_golden.json"


def build_openapi_golden() -> dict:
    from backend.main import app

    schema = app.openapi()
    return {
        "openapi": schema.get("openapi"),
        "paths": schema.get("paths", {}),
        "components": schema.get("components", {}),
    }


def main() -> None:
    golden = build_openapi_golden()
    GOLDEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    GOLDEN_PATH.write_text(
        json.dumps(golden, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(
        f"Wrote OpenAPI golden -> {GOLDEN_PATH} "
        f"({len(golden['paths'])} paths, "
        f"{len(golden['components'].get('schemas', {}))} schemas)"
    )


if __name__ == "__main__":
    main()
