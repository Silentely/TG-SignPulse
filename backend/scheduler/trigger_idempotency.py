"""Semantic Trigger Idempotency Key builders (Phase 5b).

Explicitly distinguishes:
- Manual / API / ChatOps triggers (never blocked by coarse daily dedup)
- Scheduled / Random-Window triggers (per account, task, local_date, slot, revision)
- Offline Compensation triggers (per account, task, local_date, reason)
- Failure Retries (per origin_run_id and attempt)
- Keyword / Plugin event triggers (per message/event identifier)
"""

from __future__ import annotations

import uuid
from typing import Optional

from backend.infrastructure.queue.execution_queue import TriggerSource
from tg_signer.semantic.models import (
    CONFIG_REVISION_UNKNOWN,
    normalize_config_revision,
)


def build_trigger_idempotency_key(
    *,
    trigger_source: TriggerSource,
    account_name: str,
    task_name: str,
    local_date: Optional[str] = None,
    slot_id: str = "default",
    config_revision: str = CONFIG_REVISION_UNKNOWN,
    request_id: Optional[str] = None,
    origin_run_id: Optional[str] = None,
    retry_attempt: Optional[int] = None,
    event_id: Optional[str] = None,
    compensation_reason: str = "missed_window",
) -> str:
    """Build a scoped idempotency key that never blocks legitimate manual runs."""
    if origin_run_id is not None and retry_attempt is not None:
        return f"retry:{origin_run_id}:attempt:{int(retry_attempt)}"

    if trigger_source in {
        TriggerSource.MANUAL,
        TriggerSource.API,
        TriggerSource.CHATOPS,
    }:
        # Only deduplicate identical caller request_id retries; fresh manual runs always pass.
        token = request_id or uuid.uuid4().hex
        return f"{trigger_source.value}:{account_name}:{task_name}:{token}"

    if trigger_source in {TriggerSource.SCHEDULED, TriggerSource.RANDOM_WINDOW}:
        day = local_date or "unknown_day"
        rev = normalize_config_revision(config_revision)
        return f"sched:{account_name}:{task_name}:{day}:{slot_id}:{rev}"

    if trigger_source == TriggerSource.COMPENSATION:
        day = local_date or "unknown_day"
        return f"comp:{account_name}:{task_name}:{day}:{compensation_reason}"

    if trigger_source in {TriggerSource.KEYWORD, TriggerSource.PLUGIN}:
        ev = event_id or uuid.uuid4().hex
        return f"{trigger_source.value}:{account_name}:{task_name}:{ev}"

    return f"{trigger_source.value}:{account_name}:{task_name}:{uuid.uuid4().hex}"
