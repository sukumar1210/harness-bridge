from __future__ import annotations

import logging
import os
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

logger = logging.getLogger("harness-bridge.local_store")

DEFAULT_SESSIONS_DB = Path.home() / ".harness-bridge" / "sessions.db"


def get_local_db_path() -> Path:
    """Return the resolved path to sessions.db."""
    custom = os.environ.get("HARNESS_BRIDGE_SESSIONS_DB")
    if custom:
        return Path(custom).expanduser().resolve()
    return DEFAULT_SESSIONS_DB


def get_db_connection(db_path: Path | None = None) -> sqlite3.Connection:
    """Get an initialized SQLite connection in WAL mode."""
    target = db_path or get_local_db_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA foreign_keys = ON;")
    init_schema(conn)
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    """Initialize local single-room storage tables."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS local_sessions (
            session_id TEXT PRIMARY KEY,
            harness TEXT NOT NULL,
            workspace_mode TEXT NOT NULL DEFAULT 'inherit',
            status TEXT NOT NULL DEFAULT 'running',
            created_at REAL NOT NULL,
            last_turn_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS local_room_messages (
            message_id TEXT PRIMARY KEY,
            room_id TEXT NOT NULL DEFAULT 'local_default',
            sender_session_id TEXT NOT NULL,
            recipient_session_id TEXT,
            message_type TEXT NOT NULL DEFAULT 'text',
            content TEXT NOT NULL,
            created_at REAL NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_local_messages_lookup
            ON local_room_messages (room_id, created_at ASC);
        """
    )
    conn.commit()


async def store_local_message(
    room_id: str = "local_default",
    sender_session_id: str = "local_lead",
    recipient_session_id: str | None = None,
    message_type: str = "text",
    content: str = "",
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Store a dialogue message in the local SQLite engine."""
    msg_id = f"msg_{uuid.uuid4()}"
    now = time.time()
    with get_db_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO local_room_messages
            (message_id, room_id, sender_session_id, recipient_session_id, message_type, content, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (msg_id, room_id, sender_session_id, recipient_session_id, message_type, content, now),
        )
        conn.commit()

    return {
        "message_id": msg_id,
        "room_id": room_id,
        "sender_session_id": sender_session_id,
        "recipient_session_id": recipient_session_id,
        "message_type": message_type,
        "content": content,
        "created_at": now,
    }


async def get_local_messages(
    room_id: str = "local_default",
    limit: int = 50,
    since: float | None = None,
    session_id: str | None = None,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Retrieve dialogue history from the local SQLite engine."""
    since_val = since or 0.0
    with get_db_connection(db_path) as conn:
        if session_id:
            cursor = conn.execute(
                """
                SELECT * FROM local_room_messages
                WHERE room_id = ? AND created_at > ?
                  AND (recipient_session_id IS NULL OR recipient_session_id = ? OR sender_session_id = ?)
                ORDER BY created_at ASC
                LIMIT ?
                """,
                (room_id, since_val, session_id, session_id, limit),
            )
        else:
            cursor = conn.execute(
                """
                SELECT * FROM local_room_messages
                WHERE room_id = ? AND created_at > ?
                ORDER BY created_at ASC
                LIMIT ?
                """,
                (room_id, since_val, limit),
            )
        rows = cursor.fetchall()
        return [dict(r) for r in rows]


async def list_local_peers(
    room_id: str = "local_default",
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    """List distinct participants in the local single-room scope."""
    with get_db_connection(db_path) as conn:
        # Get active sessions and message participants
        cursor = conn.execute(
            """
            SELECT DISTINCT sender_session_id as session_id FROM local_room_messages
            WHERE room_id = ?
            UNION
            SELECT session_id FROM local_sessions
            """,
            (room_id,),
        )
        rows = cursor.fetchall()
        peers: list[dict[str, Any]] = []
        for r in rows:
            sid = r["session_id"]
            if sid:
                peers.append(
                    {
                        "session_id": sid,
                        "role": "lead" if "lead" in sid else "peer",
                        "online": True,
                    }
                )
        if not peers:
            peers.append({"session_id": "local_session", "role": "lead", "online": True})
        return peers


async def register_local_session(
    session_id: str,
    harness: str = "local",
    workspace_mode: str = "inherit",
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Register or heartbeat an active local session."""
    now = time.time()
    with get_db_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO local_sessions (session_id, harness, workspace_mode, status, created_at, last_turn_at)
            VALUES (?, ?, ?, 'running', ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET last_turn_at = excluded.last_turn_at
            """,
            (session_id, harness, workspace_mode, now, now),
        )
        conn.commit()
    return {
        "session_id": session_id,
        "harness": harness,
        "workspace_mode": workspace_mode,
        "status": "running",
        "created_at": now,
        "last_turn_at": now,
    }
