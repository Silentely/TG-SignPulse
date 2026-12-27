#!/usr/bin/env python3
"""签到历史按 run_id 对账与重建 CLI（默认只读 dry-run）。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import List, Optional

# 支持从仓库根目录直接执行 python tools/reconcile_task_history.py
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core.config import get_settings  # noqa: E402
from backend.services.sign_task_history_reconcile import reconcile_history  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="TG-SignPulse 签到历史按 run_id 对账与重建工具（默认 dry-run）"
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="执行补齐缺失 ORM 镜像并重建/修正轻量索引（默认仅只读 dry-run）",
    )
    parser.add_argument("--account", type=str, default=None, help="按账号名过滤")
    parser.add_argument("--task", type=str, default=None, help="按任务名过滤")
    parser.add_argument("--run-id", type=str, default=None, help="按 run_id 过滤")
    parser.add_argument(
        "--history-dir",
        type=str,
        default=None,
        help="历史目录路径（默认 <workdir>/history）",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.history_dir:
        history_dir = Path(args.history_dir)
    else:
        settings = get_settings()
        history_dir = settings.resolve_workdir() / "history"

    report = reconcile_history(
        history_dir,
        account_name=args.account,
        task_name=args.task,
        run_id=args.run_id,
        apply=bool(args.apply),
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
