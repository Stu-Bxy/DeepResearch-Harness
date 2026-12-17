from pathlib import Path
from json import dumps
import sqlite3

DATABASE_PATH = Path(__file__).resolve().parents[1] / "research.db"


def connect_database() -> sqlite3.Connection:
    connection = sqlite3.connect(DATABASE_PATH, timeout=30)
    connection.row_factory = sqlite3.Row
    return connection


def initialize_database(legacy_user_id: str = "local-user") -> None:
    with connect_database() as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS research_tasks (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL DEFAULT '',
                topic TEXT NOT NULL,
                questions TEXT NOT NULL DEFAULT '[]',
                stage_status TEXT NOT NULL,
                status TEXT NOT NULL,
                current_stage TEXT,
                report TEXT,
                sources TEXT NOT NULL DEFAULT '[]',
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(research_tasks)")
        }
        if "graph_state" not in columns:
            connection.execute(
                "ALTER TABLE research_tasks ADD COLUMN graph_state TEXT NOT NULL DEFAULT '{}'"
            )
        if "session_id" not in columns:
            connection.execute(
                "ALTER TABLE research_tasks ADD COLUMN session_id TEXT NOT NULL DEFAULT ''"
            )
        if "sources" not in columns:
            connection.execute(
                "ALTER TABLE research_tasks ADD COLUMN sources TEXT NOT NULL DEFAULT '[]'"
            )
        if "user_id" not in columns:
            connection.execute(
                "ALTER TABLE research_tasks ADD COLUMN user_id TEXT NOT NULL DEFAULT ''"
            )
        if "plan_expires_at" not in columns:
            connection.execute("ALTER TABLE research_tasks ADD COLUMN plan_expires_at TEXT")
        if "plan_mode" not in columns:
            connection.execute("ALTER TABLE research_tasks ADD COLUMN plan_mode INTEGER NOT NULL DEFAULT 0")
        if "owner_process_id" not in columns:
            connection.execute("ALTER TABLE research_tasks ADD COLUMN owner_process_id INTEGER")
        connection.execute(
            "UPDATE research_tasks SET user_id = ? WHERE user_id = ''",
            (legacy_user_id,),
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS research_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL,
                event_name TEXT NOT NULL,
                payload TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY(task_id) REFERENCES research_tasks(id)
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS conversation_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL DEFAULT '',
                session_id TEXT NOT NULL,
                task_id TEXT,
                role TEXT NOT NULL CHECK(role IN ('user', 'assistant')),
                content TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        message_columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(conversation_messages)")
        }
        if "user_id" not in message_columns:
            connection.execute(
                "ALTER TABLE conversation_messages ADD COLUMN user_id TEXT NOT NULL DEFAULT ''"
            )
        connection.execute(
            "UPDATE conversation_messages SET user_id = ? WHERE user_id = ''",
            (legacy_user_id,),
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_conversation_messages_user_session_id "
            "ON conversation_messages(user_id, session_id, id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_research_events_task_id_id "
            "ON research_events(task_id, id)"
        )
        legacy_tasks = connection.execute(
            """
            SELECT task.id, task.topic, task.session_id, task.created_at
            FROM research_tasks AS task
            LEFT JOIN research_events AS event ON event.task_id = task.id
            WHERE event.id IS NULL
            """
        ).fetchall()
        for task in legacy_tasks:
            connection.execute(
                "INSERT INTO research_events (task_id, event_name, payload, created_at) "
                "VALUES (?, 'task', ?, ?)",
                (
                    task["id"],
                    dumps(
                        {
                            "id": task["id"],
                            "topic": task["topic"],
                            "session_id": task["session_id"],
                            "created_at": task["created_at"],
                        },
                        ensure_ascii=False,
                    ),
                    task["created_at"],
                ),
            )
