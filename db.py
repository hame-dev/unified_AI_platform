"""
Database layer with conversation threading, full-text search, and model health tracking.
"""

import sqlite3
import json
import csv
import io
from datetime import datetime
from contextlib import contextmanager
from pathlib import Path

import yaml

PROJECT_DIR = Path(__file__).parent.resolve()
_cfg = yaml.safe_load(PROJECT_DIR.joinpath("config.yaml").read_text())
DB_PATH = str(PROJECT_DIR / _cfg["database"]["path"])


@contextmanager
def _connect():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with _connect() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS conversations (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                title       TEXT    NOT NULL DEFAULT 'Untitled',
                created_at  TEXT    NOT NULL,
                updated_at  TEXT    NOT NULL
            );
            CREATE TABLE IF NOT EXISTS messages (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id INTEGER NOT NULL,
                timestamp       TEXT    NOT NULL,
                platform        TEXT    NOT NULL,
                role            TEXT    NOT NULL CHECK (role IN ('user', 'assistant', 'error')),
                content         TEXT    NOT NULL,
                token_estimate  INTEGER DEFAULT 0,
                latency_ms      INTEGER DEFAULT 0,
                FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS model_health (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp   TEXT    NOT NULL,
                platform    TEXT    NOT NULL,
                success     INTEGER NOT NULL CHECK (success IN (0, 1)),
                latency_ms  INTEGER DEFAULT 0,
                error_msg   TEXT    DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(conversation_id, platform);
            CREATE INDEX IF NOT EXISTS idx_messages_search ON messages(content);
            CREATE INDEX IF NOT EXISTS idx_health_platform ON model_health(platform, timestamp);
        """)


def create_conversation(title: str = "Untitled") -> int:
    now = datetime.now().isoformat()
    with _connect() as conn:
        cur = conn.execute(
            "INSERT INTO conversations (title, created_at, updated_at) VALUES (?, ?, ?)",
            (title, now, now),
        )
        return cur.lastrowid


def conversation_exists(conv_id: int) -> bool:
    with _connect() as conn:
        return conn.execute("SELECT 1 FROM conversations WHERE id = ?", (conv_id,)).fetchone() is not None


def list_conversations(limit: int = 50) -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT id, title, created_at, updated_at FROM conversations ORDER BY updated_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def rename_conversation(conv_id: int, new_title: str):
    with _connect() as conn:
        conn.execute("UPDATE conversations SET title = ? WHERE id = ?", (new_title, conv_id))


def delete_conversation(conv_id: int):
    with _connect() as conn:
        conn.execute("DELETE FROM conversations WHERE id = ?", (conv_id,))


def save_message(conv_id: int, platform: str, role: str, content: str, latency_ms: int = 0):
    now = datetime.now().isoformat()
    token_est = max(1, len(content) // 4)
    with _connect() as conn:
        conn.execute(
            "INSERT INTO messages (conversation_id, timestamp, platform, role, content, token_estimate, latency_ms) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (conv_id, now, platform, role, content, token_est, latency_ms),
        )
        conn.execute("UPDATE conversations SET updated_at = ? WHERE id = ?", (now, conv_id))


def get_messages(conv_id: int, platform: str | None = None) -> list[dict]:
    with _connect() as conn:
        if platform:
            rows = conn.execute(
                "SELECT platform, role, content, timestamp, latency_ms "
                "FROM messages WHERE conversation_id = ? AND platform = ? ORDER BY id ASC",
                (conv_id, platform),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT platform, role, content, timestamp, latency_ms "
                "FROM messages WHERE conversation_id = ? ORDER BY id ASC",
                (conv_id,),
            ).fetchall()
        return [dict(r) for r in rows]


def search_messages(query: str, limit: int = 30) -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT m.conversation_id, m.platform, m.role, m.content, m.timestamp, c.title "
            "FROM messages m JOIN conversations c ON m.conversation_id = c.id "
            "WHERE m.content LIKE ? ORDER BY m.timestamp DESC LIMIT ?",
            (f"%{query}%", limit),
        ).fetchall()
        return [dict(r) for r in rows]


def log_health(platform: str, success: bool, latency_ms: int = 0, error_msg: str = ""):
    now = datetime.now().isoformat()
    with _connect() as conn:
        conn.execute(
            "INSERT INTO model_health (timestamp, platform, success, latency_ms, error_msg) VALUES (?, ?, ?, ?, ?)",
            (now, platform, int(success), latency_ms, error_msg),
        )


def get_health_summary() -> dict:
    with _connect() as conn:
        rows = conn.execute("""
            SELECT platform, COUNT(*) AS total, SUM(success) AS successes,
                   ROUND(AVG(CASE WHEN success THEN latency_ms END)) AS avg_latency_ms
            FROM (SELECT * FROM model_health ORDER BY id DESC LIMIT 150)
            GROUP BY platform
        """).fetchall()
        return {
            r["platform"]: {
                "total": r["total"],
                "success_rate": round(r["successes"] / r["total"] * 100, 1) if r["total"] else 0,
                "avg_latency_ms": int(r["avg_latency_ms"] or 0),
            }
            for r in rows
        }


def export_conversation_json(conv_id: int) -> str:
    return json.dumps(get_messages(conv_id), indent=2, ensure_ascii=False)


def export_conversation_csv(conv_id: int) -> str:
    msgs = get_messages(conv_id)
    if not msgs:
        return ""
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(msgs[0].keys()))
    writer.writeheader()
    writer.writerows(msgs)
    return buf.getvalue()
