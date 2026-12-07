"""Compile a sign-task flow for preview without running any actions."""

from dataclasses import dataclass
from typing import Any

from tg_signer.config import SignChatV3
from tg_signer.core.flow_mermaid_adapter import render_mermaid_diagram
from tg_signer.core.flow_models import ExecutionGraph
from tg_signer.core.flow_routing import resolve_execution_engine


@dataclass(frozen=True)
class FlowPreview:
    node_count: int
    entry_node_id: str | None
    mermaid: str
    warnings: tuple[str, ...]


def compile_flow_preview(chat_data: dict[str, Any]) -> FlowPreview:
    """Validate the executable graph and render its optional diagram."""
    chat = SignChatV3(**chat_data)
    warnings: list[str] = []
    graph = ExecutionGraph.compile(chat, warnings=warnings)
    resolve_execution_engine(chat)
    try:
        mermaid = render_mermaid_diagram(graph)
    except Exception:
        mermaid = ""
    return FlowPreview(len(graph.nodes), graph.entry_node_id, mermaid, tuple(warnings))
