import logging
from contextvars import ContextVar
from queue import Queue

from db.repository import record_node_event

logger = logging.getLogger(__name__)
research_event_queue: ContextVar[Queue | None] = ContextVar(
    "research_event_queue", default=None
)
research_task_id: ContextVar[str | None] = ContextVar("research_task_id", default=None)


def emit_node_event(node: str, status: str, **details) -> None:
    task_id = research_task_id.get()
    if task_id is not None:
        record_node_event(task_id, node, status, details)

    event_queue = research_event_queue.get()
    if event_queue is not None:
        event_queue.put({"node": node, "status": status, **details})


def emit_report_chunk(text: str) -> None:
    event_queue = research_event_queue.get()
    if event_queue is not None and text:
        event_queue.put({"_sse_event": "report_chunk", "text": text})
