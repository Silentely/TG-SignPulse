"""
签到任务聚合与关联查找纯函数

从 SignTaskService._aggregate_tasks / _find_related_task_infos 抽离，
normalize 账号名由调用方注入以复用校验规则。
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Sequence

NormalizeFn = Callable[[Optional[Sequence[Any]], Optional[str]], List[str]]


def first_real_account(names: Sequence[str], fallback: str = "") -> str:
    """跳过通配符，返回第一个真实账号名。"""
    for n in names:
        if n and n != "*":
            return str(n)
    return fallback if fallback and fallback != "*" else ""


def lookup_task_target(
    get_task: Callable[..., dict[str, Any] | None],
    task_name: str,
    account_name: str | None,
) -> tuple[dict[str, Any] | None, str]:
    """Find the requested task and its concrete account for writes or execution."""
    explicit_account = account_name if account_name and account_name != "*" else None
    if explicit_account is not None:
        return get_task(task_name, account_name=explicit_account), explicit_account
    task = get_task(task_name, aggregate=True)
    if not task:
        return task, ""
    return task, first_real_account(
        task.get("account_names") or [], fallback=str(task.get("account_name") or "")
    )


def select_latest_last_run(
    current: Optional[Dict[str, Any]],
    candidate: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """按 time 字符串比较，返回较新的 last_run。"""
    if not isinstance(candidate, dict):
        return current if isinstance(current, dict) else None
    if not isinstance(current, dict):
        return candidate
    current_time = str(current.get("time") or "")
    candidate_time = str(candidate.get("time") or "")
    return candidate if candidate_time > current_time else current


def task_group_key(task: Dict[str, Any]) -> str:
    """聚合键：优先 task_group_id，否则 single:account:name。"""
    group_id = str(task.get("task_group_id") or "").strip()
    if group_id:
        return f"group:{group_id}"
    account_name = str(task.get("account_name") or "").strip()
    task_name = str(task.get("name") or "").strip()
    return f"single:{account_name}:{task_name}"


def aggregate_tasks(
    tasks: List[Dict[str, Any]],
    *,
    normalize_account_names: NormalizeFn,
) -> List[Dict[str, Any]]:
    """按 group key 合并多账号同名任务。"""
    grouped: Dict[str, Dict[str, Any]] = {}

    for task in tasks:
        key = task_group_key(task)
        existing = grouped.get(key)
        if existing is None:
            merged = {
                **task,
                "account_names": normalize_account_names(
                    task.get("account_names"),  # type: ignore[arg-type]
                    task.get("account_name")
                    if isinstance(task.get("account_name"), str)
                    else None,
                ),
            }
            if not merged.get("account_name") or merged.get("account_name") == "*":
                merged["account_name"] = first_real_account(
                    merged["account_names"],
                    str(task.get("account_name") or ""),
                )
            grouped[key] = merged
            continue

        merged_accounts = normalize_account_names(
            [
                *existing.get("account_names", []),
                *list(task.get("account_names") or []),
            ],
            (
                str(existing.get("account_name") or task.get("account_name") or "")
                or None
            ),
        )
        latest_last_run = select_latest_last_run(
            existing.get("last_run")
            if isinstance(existing.get("last_run"), dict)
            else None,
            task.get("last_run") if isinstance(task.get("last_run"), dict) else None,
        )
        latest_last_run_account_name = str(existing.get("last_run_account_name") or "")
        if latest_last_run is task.get("last_run"):
            latest_last_run_account_name = str(task.get("account_name") or "")

        existing["account_names"] = merged_accounts
        existing["account_name"] = first_real_account(
            merged_accounts,
            str(existing.get("account_name") or task.get("account_name") or ""),
        )
        existing["last_run"] = latest_last_run
        existing["last_run_account_name"] = latest_last_run_account_name
        # 标签按首次出现顺序去重合并，与单任务视图保持一致
        existing_tags = [
            str(t).strip() for t in (existing.get("tags") or []) if str(t).strip()
        ]
        task_tags = [str(t).strip() for t in (task.get("tags") or []) if str(t).strip()]
        existing["tags"] = list(dict.fromkeys(existing_tags + task_tags))
        if not existing.get("execution_engine") and task.get("execution_engine"):
            existing["execution_engine"] = task.get("execution_engine")

    return sorted(
        grouped.values(),
        key=lambda item: (
            ",".join(item.get("account_names", [])),
            str(item.get("name") or ""),
        ),
    )


def filter_related_task_infos(
    raw_tasks: List[Dict[str, Any]],
    task_name: str,
    account_name: Optional[str] = None,
    *,
    normalize_account_names: NormalizeFn,
    include_wildcard_remnants: bool = True,
) -> List[Dict[str, Any]]:
    """
    从已加载的 raw 任务列表中筛选与 task_name 关联的条目。

    逻辑与 SignTaskService._find_related_task_infos 一致（不含 list_tasks IO）。
    """
    if account_name:
        current = next(
            (
                task
                for task in raw_tasks
                if task.get("name") == task_name
                and task.get("account_name") == account_name
            ),
            None,
        )
        if current is None:
            return []

        group_id = str(current.get("task_group_id") or "").strip()
        if group_id:
            return [
                task
                for task in raw_tasks
                if task.get("name") == task_name
                and str(task.get("task_group_id") or "").strip() == group_id
            ]

        current_accounts = normalize_account_names(
            current.get("account_names"),  # type: ignore[arg-type]
            current.get("account_name")
            if isinstance(current.get("account_name"), str)
            else None,
        )
        same_name = [task for task in raw_tasks if task.get("name") == task_name]

        def _has_wildcard(task: Dict[str, Any]) -> bool:
            return "*" in normalize_account_names(
                task.get("account_names"),  # type: ignore[arg-type]
                task.get("account_name")
                if isinstance(task.get("account_name"), str)
                else None,
            )

        # 通配任务：副本带 "*" 标记，账号集比较会因 account_name 不同而失配，
        # 必须整体视为一个任务集；只要任一同名副本（含 current）仍带 "*"，
        # 它就能在下一次扩展时把已删副本重新铺开，使删除被撤销。
        if include_wildcard_remnants and any(_has_wildcard(task) for task in same_name):
            return same_name or [current]
        if not include_wildcard_remnants:
            # 启停操作只修改能证明归属的副本。删除时才需要收拢通配残留。
            same_name = [
                task
                for task in same_name
                if not str(task.get("task_group_id") or "").strip()
            ]
            if "*" in current_accounts:
                return [task for task in same_name if _has_wildcard(task)]
        if len(current_accounts) > 1:
            return [
                task
                for task in same_name
                if normalize_account_names(
                    task.get("account_names"),  # type: ignore[arg-type]
                    task.get("account_name")
                    if isinstance(task.get("account_name"), str)
                    else None,
                )
                == current_accounts
            ]
        # 单账号任务：account_names 不含 "*"。此时当前任务与其同名副本是相互独立的
        # 单账号任务（各自显式创建、可指向不同账号），只应作用于当前副本。
        # 若像通配那样按同名整组收窄，删除/替换会把其他账号的同名任务一并误删。
        return [current]

    exact_matches = [task for task in raw_tasks if task.get("name") == task_name]
    if not exact_matches:
        return []
    if len(exact_matches) == 1:
        return exact_matches

    grouped = aggregate_tasks(
        exact_matches, normalize_account_names=normalize_account_names
    )
    if len(grouped) == 1:
        target_key = task_group_key(grouped[0])
        return [task for task in exact_matches if task_group_key(task) == target_key]
    return [exact_matches[0]]
