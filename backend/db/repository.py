from datetime import datetime, timedelta, timezone
from json import dumps, loads
import sqlite3
import os
import logging
from uuid import uuid4

from db.database import connect_database
from core.memory import task_memory, working_memory
from core.token_count import count_tokens, truncate_to_tokens

logger = logging.getLogger(__name__)

STAGE_NAMES = ("plan_research", "search_web", "review_evidence", "write_report")
PLAN_CONFIRMATION_TTL_MINUTES = 30
WORKING_MEMORY_MAX_TOKENS = 2048
WORKING_MEMORY_QUESTION_TOKENS = 1500
WORKING_MEMORY_ASSISTANT_TOKENS = (
    WORKING_MEMORY_MAX_TOKENS - WORKING_MEMORY_QUESTION_TOKENS - 148
)


def _refresh_task_memory(task_id: str) -> None:
    task = get_research_task(task_id)
    if task is not None:
        task_memory.put(task_id, task)


def _working_memory_key(user_id: str, session_id: str) -> str:
    return f"{user_id}\x00{session_id}"


def _refresh_working_memory(user_id: str, session_id: str) -> dict:
    with connect_database() as connection:
        question_rows = connection.execute(
            "SELECT content FROM conversation_messages "
            "WHERE user_id = ? AND session_id = ? AND role = 'user' ORDER BY id DESC",
            (user_id, session_id),
        )
        assistant_rows = connection.execute(
            "SELECT substr(content, 1, 8192) AS content FROM conversation_messages "
            "WHERE user_id = ? AND session_id = ? AND role = 'assistant' "
            "ORDER BY id DESC LIMIT 4",
            (user_id, session_id),
        ).fetchall()

        user_questions = []
        question_tokens = 0
        for row in question_rows:
            remaining = WORKING_MEMORY_QUESTION_TOKENS - question_tokens
            if remaining <= 0:
                break
            question = truncate_to_tokens(row["content"], remaining)
            used_tokens = count_tokens(question)
            if used_tokens:
                user_questions.append(question)
                question_tokens += used_tokens

    user_questions.reverse()
    assistant_messages = []
    assistant_tokens = 0
    for row in assistant_rows:
        remaining = WORKING_MEMORY_ASSISTANT_TOKENS - assistant_tokens
        if remaining <= 0:
            break
        content = truncate_to_tokens(row["content"], remaining)
        used_tokens = count_tokens(content)
        if used_tokens:
            assistant_messages.append({"role": "assistant", "content": content})
            assistant_tokens += used_tokens
    assistant_messages.reverse()
    memory = {
        "user_questions": user_questions,
        "recent_messages": assistant_messages,
        "token_count": question_tokens + assistant_tokens,
    }
    working_memory.put(_working_memory_key(user_id, session_id), memory)
    return memory


def create_research_task(topic: str, user_id: str, session_id: str, plan_mode: bool = False) -> dict:
    task_id = str(uuid4())
    now = datetime.now(timezone.utc).isoformat()
    plan_expires_at = None
    stage_status = {name: "waiting" for name in STAGE_NAMES}
    graph_state = {
        "topic": topic,
        "user_id": user_id,
        "session_id": session_id,
        "research_questions": [],
        "sources": [],
        "completed_search_questions": [],
        "expanded_questions": [],
        "pending_search_queries": [],
        "coverage_reviews": [],
        "search_round": 0,
        "search_round_active": False,
        "max_search_rounds": 3,
        "coverage_needs_search": False,
        "report": "",
    }
    with connect_database() as connection:
        connection.execute(
            """
            INSERT INTO research_tasks
                (id, user_id, topic, stage_status, status, graph_state, sources, session_id, created_at, updated_at, plan_expires_at, plan_mode)
            VALUES (?, ?, ?, ?, 'queued', ?, '[]', ?, ?, ?, ?, ?)
            """,
            (task_id, user_id, topic, dumps(stage_status), dumps(graph_state), session_id, now, now, plan_expires_at, int(plan_mode)),
        )
        connection.execute(
            "INSERT INTO research_events (task_id, event_name, payload, created_at) "
            "VALUES (?, 'task', ?, ?)",
                (task_id, dumps({"id": task_id, "topic": topic, "session_id": session_id, "plan_mode": plan_mode, "created_at": now}, ensure_ascii=False), now),
        )
    _refresh_task_memory(task_id)
    return {
        "id": task_id,
        "user_id": user_id,
        "topic": topic,
        "session_id": session_id,
        "created_at": now,
        "plan_expires_at": plan_expires_at,
        "plan_mode": plan_mode,
    }


def append_conversation_message(
    user_id: str, session_id: str, task_id: str | None, role: str, content: str
) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with connect_database() as connection:
        if role == "assistant" and task_id is not None:
            connection.execute(
                "INSERT INTO conversation_messages (user_id, session_id, task_id, role, content, created_at) "
                "SELECT ?, ?, ?, ?, ?, ? WHERE NOT EXISTS ("
                "SELECT 1 FROM conversation_messages WHERE task_id = ? AND role = 'assistant')",
                (user_id, session_id, task_id, role, content, now, task_id),
            )
        else:
            connection.execute(
                "INSERT INTO conversation_messages (user_id, session_id, task_id, role, content, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (user_id, session_id, task_id, role, content, now),
            )
    _refresh_working_memory(user_id, session_id)


def get_working_memory(user_id: str, session_id: str) -> dict:
    cache_key = _working_memory_key(user_id, session_id)
    cached = working_memory.get(cache_key)
    if cached is not None:
        return cached
    return _refresh_working_memory(user_id, session_id)


def update_research_task(task_id: str, **fields) -> None:
    if not fields:
        return
    fields["updated_at"] = datetime.now(timezone.utc).isoformat()
    assignments = ", ".join(f"{name} = ?" for name in fields)
    values = [
        dumps(value, ensure_ascii=False)
        if name in {"questions", "stage_status", "graph_state", "sources"}
        else value
        for name, value in fields.items()
    ]
    with connect_database() as connection:
        connection.execute(
            f"UPDATE research_tasks SET {assignments} WHERE id = ?",
            (*values, task_id),
        )
    _refresh_task_memory(task_id)
    # SQLite is the source of truth.  Only after its transaction has committed
    # do we mirror a completed report to Qdrant for semantic memory retrieval.
    # A Qdrant/model failure must never roll back or hide a completed report.
    if fields.get("status") == "completed" and fields.get("report"):
        _sync_completed_task_memory(task_id)


def _sync_completed_task_memory(task_id: str) -> None:
    task = get_research_task(task_id)
    if task is None or not task.get("report"):
        return
    try:
        from core.episodic_memory import index_episode

        index_episode(
            task_id=task["id"],
            user_id=task["user_id"],
            session_id=task.get("session_id", ""),
            question=task["topic"],
            answer=task["report"],
            created_at=task.get("created_at"),
        )
    except Exception:
        logger.exception("episodic memory indexing failed task_id=%s", task_id)


def record_node_event(task_id: str, node: str, status: str, details: dict) -> None:
    payload = {"node": node, "status": status, **details}
    now = datetime.now(timezone.utc).isoformat()
    with connect_database() as connection:
        if status in {"started", "completed", "failed"}:
            row = connection.execute(
                "SELECT stage_status, graph_state FROM research_tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if row is not None:
                stage_status = loads(row["stage_status"])
                stage_status[node] = {
                    "started": "running",
                    "completed": "completed",
                    "failed": "failed",
                }.get(status, "waiting")
                fields = {
                    "stage_status": stage_status,
                    "status": "running",
                    "current_stage": node if status == "started" else None,
                }
                if node == "plan_research" and status == "completed":
                    questions = details.get("questions", [])
                    fields["questions"] = questions
                    graph_state = loads(row["graph_state"] or "{}")
                    graph_state["research_questions"] = questions
                    fields["graph_state"] = graph_state
                assignments = ", ".join(f"{name} = ?" for name in fields)
                values = [
                    dumps(value, ensure_ascii=False)
                    if name in {"questions", "stage_status", "graph_state"}
                    else value
                    for name, value in fields.items()
                ]
                connection.execute(
                    f"UPDATE research_tasks SET {assignments}, updated_at = ? WHERE id = ?",
                    (*values, now, task_id),
                )
        connection.execute(
            "INSERT INTO research_events (task_id, event_name, payload, created_at) "
            "VALUES (?, 'node', ?, ?)",
            (task_id, dumps(payload, ensure_ascii=False), now),
        )
    _refresh_task_memory(task_id)


def append_research_event(task_id: str, event_name: str, payload: dict) -> int:
    now = datetime.now(timezone.utc).isoformat()
    with connect_database() as connection:
        cursor = connection.execute(
            "INSERT INTO research_events (task_id, event_name, payload, created_at) "
            "VALUES (?, ?, ?, ?)",
            (task_id, event_name, dumps(payload, ensure_ascii=False), now),
        )
        event_id = cursor.lastrowid
    _refresh_task_memory(task_id)
    return event_id


def save_graph_checkpoint(task_id: str, state_updates: dict) -> dict:
    with connect_database() as connection:
        row = connection.execute(
            "SELECT graph_state FROM research_tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"Research task {task_id} does not exist")
        graph_state = loads(row["graph_state"] or "{}")
        graph_state.update(state_updates)
        fields = {"graph_state": dumps(graph_state, ensure_ascii=False)}
        if "sources" in state_updates:
            fields["sources"] = dumps(state_updates["sources"], ensure_ascii=False)
        assignments = ", ".join(f"{name} = ?" for name in fields)
        connection.execute(
            f"UPDATE research_tasks SET {assignments}, updated_at = ? WHERE id = ?",
            (*fields.values(), datetime.now(timezone.utc).isoformat(), task_id),
        )
    _refresh_task_memory(task_id)
    return graph_state


def serialize_research_task(row: sqlite3.Row) -> dict:
    task = dict(row)
    task["questions"] = loads(task["questions"])
    task["stage_status"] = loads(task["stage_status"])
    task["graph_state"] = loads(task.get("graph_state") or "{}")
    task["sources"] = loads(task.get("sources") or "[]")
    return task


def get_research_task(task_id: str, user_id: str | None = None) -> dict | None:
    with connect_database() as connection:
        if user_id is None:
            row = connection.execute(
                "SELECT * FROM research_tasks WHERE id = ?", (task_id,)
            ).fetchone()
        else:
            row = connection.execute(
                "SELECT * FROM research_tasks WHERE id = ? AND user_id = ?",
                (task_id, user_id),
            ).fetchone()
    if row is None:
        return None
    return serialize_research_task(row)


def mark_running_tasks_interrupted() -> int:
    """Mark work left running by a previous server process as resumable."""
    now = datetime.now(timezone.utc).isoformat()
    with connect_database() as connection:
        rows = connection.execute(
            "SELECT id, user_id, session_id, topic, owner_process_id, plan_mode, "
            "stage_status, graph_state "
            "FROM research_tasks WHERE status = 'running'"
        ).fetchall()
        interrupted_ids = []
        awaiting_plan_ids = []
        completed_tasks = []
        for row in rows:
            stage_status = loads(row["stage_status"] or "{}")
            state = loads(row["graph_state"] or "{}")
            if (
                state.get("report")
                and all(stage_status.get(name) == "completed" for name in STAGE_NAMES)
            ):
                completed_tasks.append({
                    "id": row["id"], "user_id": row["user_id"],
                    "session_id": row["session_id"], "topic": row["topic"],
                    "report": state["report"], "sources": state.get("sources", []),
                    "coverage_reviews": state.get("coverage_reviews", []),
                })
                continue
            owner_pid = row["owner_process_id"]
            try:
                if owner_pid is None:
                    raise ProcessLookupError
                os.kill(owner_pid, 0)
            except (OSError, TypeError, ValueError):
                if (
                    row["plan_mode"]
                    and stage_status.get("plan_research") == "completed"
                    and stage_status.get("search_web") != "completed"
                    and state.get("awaiting_confirmation") is not False
                ):
                    awaiting_plan_ids.append(row["id"])
                else:
                    interrupted_ids.append(row["id"])
        if not interrupted_ids and not awaiting_plan_ids and not completed_tasks:
            return 0
        connection.executemany(
            "UPDATE research_tasks SET status = 'completed', current_stage = NULL, "
            "report = ?, sources = ?, error = NULL, owner_process_id = NULL, "
            "updated_at = ? WHERE id = ? AND status = 'running'",
            [
                (item["report"], dumps(item["sources"], ensure_ascii=False), now, item["id"])
                for item in completed_tasks
            ],
        )
        connection.executemany(
            "INSERT INTO research_events (task_id, event_name, payload, created_at) "
            "VALUES (?, 'result', ?, ?)",
            [
                (
                    item["id"],
                    dumps({
                        "task_id": item["id"], "topic": item["topic"],
                        "report": item["report"], "sources": item["sources"],
                        "coverage_reviews": item["coverage_reviews"],
                    }, ensure_ascii=False),
                    now,
                )
                for item in completed_tasks
            ],
        )
        connection.executemany(
            "UPDATE research_tasks SET status = 'interrupted', current_stage = NULL, "
            "owner_process_id = NULL, updated_at = ? WHERE id = ? AND status = 'running'",
            [(now, task_id) for task_id in interrupted_ids],
        )
        connection.executemany(
            "INSERT INTO research_events (task_id, event_name, payload, created_at) "
            "VALUES (?, 'interrupted', '{}', ?)",
            [(task_id, now) for task_id in interrupted_ids],
        )
        plan_expires_at = (
            datetime.now(timezone.utc) + timedelta(minutes=PLAN_CONFIRMATION_TTL_MINUTES)
        ).isoformat()
        connection.executemany(
            "UPDATE research_tasks SET status = 'awaiting_plan', current_stage = NULL, "
            "plan_expires_at = ?, owner_process_id = NULL, updated_at = ? "
            "WHERE id = ? AND status = 'running'",
            [(plan_expires_at, now, task_id) for task_id in awaiting_plan_ids],
        )
        connection.executemany(
            "INSERT INTO research_events (task_id, event_name, payload, created_at) "
            "VALUES (?, 'plan_recovered', ?, ?)",
            [
                (
                    task_id,
                    dumps({"expires_at": plan_expires_at}, ensure_ascii=False),
                    now,
                )
                for task_id in awaiting_plan_ids
            ],
        )
    for item in completed_tasks:
        append_conversation_message(
            item["user_id"], item["session_id"], item["id"], "assistant", item["report"]
        )
        _sync_completed_task_memory(item["id"])
    for task_id in interrupted_ids + awaiting_plan_ids + [item["id"] for item in completed_tasks]:
        _refresh_task_memory(task_id)
    return len(interrupted_ids) + len(awaiting_plan_ids) + len(completed_tasks)


def claim_interrupted_research_task(task_id: str, user_id: str) -> dict | None:
    """Atomically claim an interrupted task so concurrent resume calls cannot duplicate it."""
    now = datetime.now(timezone.utc).isoformat()
    with connect_database() as connection:
        cursor = connection.execute(
            "UPDATE research_tasks SET status = 'running', owner_process_id = ?, updated_at = ? "
            "WHERE id = ? AND user_id = ? AND status = 'interrupted'",
            (os.getpid(), now, task_id, user_id),
        )
        if not cursor.rowcount:
            return None
        row = connection.execute(
            "SELECT * FROM research_tasks WHERE id = ? AND user_id = ?",
            (task_id, user_id),
        ).fetchone()
        connection.execute(
            "INSERT INTO research_events (task_id, event_name, payload, created_at) "
            "VALUES (?, 'resume_claimed', '{}', ?)",
            (task_id, now),
        )
    task = serialize_research_task(row)
    task_memory.put(task_id, task)
    return task


def list_research_tasks(user_id: str) -> list[dict]:
    with connect_database() as connection:
        rows = connection.execute(
            "SELECT * FROM research_tasks WHERE user_id = ? ORDER BY created_at DESC",
            (user_id,),
        ).fetchall()
    return [serialize_research_task(row) for row in rows]


def list_research_events(task_id: str, user_id: str) -> list[dict]:
    with connect_database() as connection:
        rows = connection.execute(
            "SELECT event.id, event.event_name, event.payload, event.created_at "
            "FROM research_events AS event JOIN research_tasks AS task "
            "ON task.id = event.task_id WHERE event.task_id = ? AND task.user_id = ? "
            "ORDER BY event.id",
            (task_id, user_id),
        ).fetchall()
    return [
        {
            "id": row["id"],
            "event": row["event_name"],
            "data": loads(row["payload"]),
            "created_at": row["created_at"],
        }
        for row in rows
    ]


def expire_pending_research_tasks() -> int:
    now = datetime.now(timezone.utc).isoformat()
    with connect_database() as connection:
        rows = connection.execute(
            "SELECT id FROM research_tasks WHERE status = 'awaiting_plan' "
            "AND plan_expires_at IS NOT NULL AND plan_expires_at <= ?",
            (now,),
        ).fetchall()
        for row in rows:
            cursor = connection.execute(
                "UPDATE research_tasks SET status = 'timed_out', plan_expires_at = NULL, "
                "updated_at = ? WHERE id = ? AND status = 'awaiting_plan'",
                (now, row["id"]),
            )
            if cursor.rowcount:
                connection.execute(
                    "INSERT INTO research_events (task_id, event_name, payload, created_at) "
                    "VALUES (?, 'plan_expired', '{}', ?)", (row["id"], now),
                )
    for row in rows:
        _refresh_task_memory(row["id"])
    return len(rows)


def get_plan_expiry_time() -> str:
    return (datetime.now(timezone.utc) + timedelta(minutes=PLAN_CONFIRMATION_TTL_MINUTES)).isoformat()


def resolve_research_plan(task_id: str, user_id: str, questions: list[str]) -> dict | None:
    now = datetime.now(timezone.utc).isoformat()
    with connect_database() as connection:
        row = connection.execute(
            "SELECT graph_state, questions FROM research_tasks "
            "WHERE id = ? AND user_id = ? AND status = 'awaiting_plan' "
            "AND plan_expires_at > ?",
            (task_id, user_id, now),
        ).fetchone()
        if row is None:
            return None
        state = loads(row["graph_state"] or "{}")
        state["research_questions"] = questions
        state["awaiting_confirmation"] = False
        previous_questions = loads(row["questions"] or "[]")
        cursor = connection.execute(
            "UPDATE research_tasks SET questions = ?, graph_state = ?, status = 'running', "
            "plan_expires_at = NULL, updated_at = ? WHERE id = ? AND status = 'awaiting_plan'",
            (dumps(questions, ensure_ascii=False), dumps(state, ensure_ascii=False), now, task_id),
        )
        if not cursor.rowcount:
            return None
        if questions != previous_questions:
            connection.execute(
                "INSERT INTO research_events (task_id, event_name, payload, created_at) VALUES (?, 'plan_edited', ?, ?)",
                (task_id, dumps({"questions": questions, "user_id": user_id}, ensure_ascii=False), now),
            )
        connection.execute(
            "INSERT INTO research_events (task_id, event_name, payload, created_at) VALUES (?, 'plan_confirmed', ?, ?)",
            (task_id, dumps({"questions": questions, "user_id": user_id}, ensure_ascii=False), now),
        )
    _refresh_task_memory(task_id)
    return state


def cancel_pending_research_plan(task_id: str, user_id: str) -> bool:
    now = datetime.now(timezone.utc).isoformat()
    with connect_database() as connection:
        cursor = connection.execute(
            "UPDATE research_tasks SET status = 'cancelled', plan_expires_at = NULL, updated_at = ? "
            "WHERE id = ? AND user_id = ? AND status = 'awaiting_plan'",
            (now, task_id, user_id),
        )
        if not cursor.rowcount:
            return False
        connection.execute(
            "INSERT INTO research_events (task_id, event_name, payload, created_at) VALUES (?, 'plan_cancelled', ?, ?)",
            (task_id, dumps({"user_id": user_id}, ensure_ascii=False), now),
        )
    _refresh_task_memory(task_id)
    return True
