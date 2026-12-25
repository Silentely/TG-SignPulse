"""签到任务历史只读查询服务。

承载 SignTaskService 的全部只读历史读取、分页、过滤、详情、趋势、日历与按任务历史日志查询，
与既有纯函数模块 `sign_task_history_query.py` 互补而不替代。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from backend.services.sign_task_history_store import SignTaskHistoryStore
from backend.services.sign_task_text import repair_mojibake as _default_repair_mojibake

_service_logger = logging.getLogger("backend.sign_tasks")

HistoryStoreGetter = Callable[[], Optional[SignTaskHistoryStore]]
ListTasksFn = Callable[..., List[Dict[str, Any]]]
GetTaskFn = Callable[..., Optional[Dict[str, Any]]]
NormalizeAccountNamesFn = Callable[[Any, Any], List[str]]
RepairMojibakeFn = Callable[[str], str]
IntGetter = Callable[[], int]
KeywordMonitorServiceGetter = Callable[[], Any]


def _default_get_keyword_monitor_service() -> Any:
    from backend.services.keyword_monitor import get_keyword_monitor_service

    return get_keyword_monitor_service()


def _default_normalize_account_names(
    account_names: Optional[List[str]] = None,
    account_name: Optional[str] = None,
) -> List[str]:
    result: List[str] = []
    seen: set[str] = set()
    for raw in [*(account_names or []), account_name]:
        if raw is None:
            continue
        name = str(raw).strip()
        if not name or name in seen:
            continue
        seen.add(name)
        result.append(name)
    return result


class SignTaskHistoryQueryService:
    """签到任务历史只读查询服务。

    通过回调动态获取所属服务的 `history_store` 与任务元数据能力，
    确保运行期替换 `history_store` 或 monkeypatch 任务查询时即时生效。
    """

    def __init__(
        self,
        *,
        get_history_store: HistoryStoreGetter,
        list_tasks: Optional[ListTasksFn] = None,
        get_task: Optional[GetTaskFn] = None,
        normalize_account_names: Optional[NormalizeAccountNamesFn] = None,
        repair_mojibake: Optional[RepairMojibakeFn] = None,
        get_max_flow_lines: Optional[IntGetter] = None,
        get_max_line_chars: Optional[IntGetter] = None,
        get_keyword_monitor_service: Optional[KeywordMonitorServiceGetter] = None,
    ) -> None:
        self._get_history_store = get_history_store
        self._list_tasks = list_tasks or (lambda *args, **kwargs: [])
        self._get_task = get_task or (lambda *args, **kwargs: None)
        self._normalize_account_names = (
            normalize_account_names or _default_normalize_account_names
        )
        self._repair_mojibake = repair_mojibake or _default_repair_mojibake
        self._get_max_flow_lines = get_max_flow_lines or (lambda: 5000)
        self._get_max_line_chars = get_max_line_chars or (lambda: 2000)
        self._get_keyword_monitor_service = (
            get_keyword_monitor_service or _default_get_keyword_monitor_service
        )

    @property
    def history_store(self) -> SignTaskHistoryStore:
        store = self._get_history_store()
        if store is None:
            raise RuntimeError("SignTaskHistoryStore is not initialized")
        return store

    def get_history(
        self,
        account: Optional[str] = None,
        task: Optional[str] = None,
        limit: int = 50,
        date_filter: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        return self.history_store.query_history(
            account=account, task=task, limit=limit, date_filter=date_filter
        )

    def get_history_page(
        self,
        account: Optional[str] = None,
        task: Optional[str] = None,
        limit: int = 50,
        date_filter: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        return self.get_history(
            account=account, task=task, limit=limit, date_filter=date_filter
        )

    def get_task_history(
        self,
        task_name: str,
        account_name: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        return self.history_store.query_history(
            account=account_name, task=task_name, limit=limit
        )

    def get_recent_history_logs(self, limit: int = 50) -> List[Dict[str, Any]]:
        return self.history_store.query_history(limit=limit)

    def get_filtered_history_logs(
        self,
        account_name: Optional[str] = None,
        date: Optional[str] = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        return self.history_store.query_history(
            account=account_name, limit=limit, date_filter=date
        )

    def get_account_history_logs(
        self, account_name: str, limit: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        return self.history_store.query_history(account=account_name, limit=limit)

    def get_history_entry(
        self, account: str, task: str, created_at: str
    ) -> Optional[Dict[str, Any]]:
        return self.history_store.get_history_entry(
            account=account, task=task, created_at=created_at
        )

    def get_history_detail(
        self, account: str, task: str, created_at: str
    ) -> Optional[Dict[str, Any]]:
        return self.get_history_entry(account=account, task=task, created_at=created_at)

    def get_history_log_detail(
        self, account_name: str, task_name: str, created_at: str
    ) -> Optional[Dict[str, Any]]:
        return self.get_history_entry(
            account=account_name, task=task_name, created_at=created_at
        )

    def get_history_trends(self, days: int = 7) -> Dict[str, Any]:
        return self.history_store.get_history_trends(days=days)

    def normalize_flow_logs(
        self, flow_logs: Optional[List[str]]
    ) -> tuple[List[str], bool, int]:
        return SignTaskHistoryStore.normalize_flow_logs(
            flow_logs,
            repair=self._repair_mojibake,
            max_lines=self._get_max_flow_lines(),
            max_line_chars=self._get_max_line_chars(),
        )

    def load_history_entries(
        self, task_name: str, account_name: str = ""
    ) -> List[Dict[str, Any]]:
        return self.history_store.load_entries(account_name, task_name)

    def resolve_existing_history_file(
        self, task_name: str, account_name: str = ""
    ) -> Optional[Path]:
        return self.history_store.resolve_history_file(account_name, task_name)

    def legacy_history_candidates(
        self, task_name: str, account_name: str
    ) -> List[Path]:
        return self.history_store.legacy_history_candidates(account_name, task_name)

    @staticmethod
    def load_history_payload_from_file(history_file: Path) -> List[Any]:
        return SignTaskHistoryStore.load_payload_from_file(history_file)

    @staticmethod
    def count_history_entries(data: Any) -> int:
        return SignTaskHistoryStore.count_history_entries(data)

    def get_task_calendar_entries(
        self, task_name: str, account_name: str
    ) -> list[dict[str, Any]]:
        from backend.services.sign_task_history_io import (
            filter_history_entries,
            legacy_history_file_path,
            load_history_payload_from_file,
        )

        store = self.history_store
        history_file = store.resolve_history_file(account_name, task_name)
        if history_file is None:
            return []

        entries = filter_history_entries(
            load_history_payload_from_file(history_file, strict=True),
            account_name=account_name,
        )
        if history_file == legacy_history_file_path(
            store.history_dir, task_name
        ) and any(not entry.get("account_name") for entry in entries):
            # Task-only history predates account-scoped filenames. Untagged
            # rows can be attributed only when there is a single known owner.
            owners = {
                account
                for task in self._list_tasks()
                if task.get("name") == task_name
                for account in self._normalize_account_names(
                    task.get("account_names"), task.get("account_name")
                )
            }
            if owners != {account_name}:
                return [entry for entry in entries if entry.get("account_name")]
        return entries

    def get_task_history_logs(
        self, task_name: str, account_name: Optional[str] = None, limit: int = 20
    ) -> List[Dict[str, Any]]:
        limit = max(1, min(int(limit), 200))

        if account_name:
            result: List[Dict[str, Any]] = []
            try:
                monitor_entry = (
                    self._get_keyword_monitor_service().get_task_history_entry(
                        task_name,
                        account_name,
                    )
                )
                if monitor_entry:
                    result.append(monitor_entry)
            except Exception as exc:
                _service_logger.debug(
                    "获取监控历史条目失败 %s/%s: %s", account_name, task_name, exc
                )

            history_items = self.history_store.query_history(
                account=account_name,
                task=task_name,
                limit=limit,
            )
            result.extend(history_items)
            return result[:limit]

        merged: List[Dict[str, Any]] = []
        task = self._get_task(task_name, aggregate=True)
        if not task:
            return []

        for current_account in self._normalize_account_names(
            task.get("account_names"), task.get("account_name")
        ):
            merged.extend(
                self.get_task_history_logs(
                    task_name=task_name,
                    account_name=current_account,
                    limit=limit,
                )
            )

        return sorted(
            merged,
            key=lambda x: str(x.get("time") or x.get("created_at") or ""),
            reverse=True,
        )[:limit]
