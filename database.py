from __future__ import annotations
"""
SQLite 数据库操作模块（全异步）。
priority 四级：critical > urgent > important > general
"""
import json
import aiosqlite
from datetime import datetime, date
from config import DB_PATH

ALL_PRIORITIES = ("critical", "urgent", "important", "general")


async def init_db() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                message_id    INTEGER NOT NULL,
                chat_id       INTEGER NOT NULL,
                chat_title    TEXT,
                chat_username TEXT,
                sender_id     INTEGER,
                sender_name   TEXT,
                text          TEXT,
                priority      TEXT DEFAULT 'general',
                category      TEXT,
                summary       TEXT,
                key_points    TEXT,
                tier          TEXT DEFAULT 'unknown',
                content_urgency TEXT,
                is_vip        INTEGER DEFAULT 0,
                message_url   TEXT,
                timestamp     TEXT NOT NULL,
                created_at    TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # 兼容旧版本（无 tier / content_urgency 列）
        for col, definition in [
            ("tier",            "TEXT DEFAULT 'unknown'"),
            ("content_urgency", "TEXT DEFAULT 'general'"),
        ]:
            try:
                await db.execute(f"ALTER TABLE messages ADD COLUMN {col} {definition}")
            except Exception:
                pass  # 列已存在

        await db.execute("CREATE INDEX IF NOT EXISTS idx_priority  ON messages(priority)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_timestamp ON messages(timestamp)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_chat      ON messages(chat_id)")
        try:
            await db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_unique_msg ON messages(message_id, chat_id)")
        except Exception:
            pass

        await db.execute("""
            CREATE TABLE IF NOT EXISTS vip_users (
                user_id  INTEGER PRIMARY KEY,
                username TEXT,
                added_by INTEGER,
                added_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.commit()


async def save_message(
    *,
    message_id: int,
    chat_id: int,
    chat_title: str,
    chat_username: str | None,
    sender_id: int,
    sender_name: str,
    text: str,
    priority: str,
    category: str,
    summary: str,
    key_points: list,
    tier: str = "unknown",
    content_urgency: str = "general",
    is_vip: bool = False,
    message_url: str,
    timestamp: datetime,
) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT OR IGNORE INTO messages
              (message_id, chat_id, chat_title, chat_username,
               sender_id, sender_name, text,
               priority, category, summary, key_points,
               tier, content_urgency, is_vip, message_url, timestamp)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                message_id, chat_id, chat_title, chat_username,
                sender_id, sender_name, text,
                priority, category, summary,
                json.dumps(key_points, ensure_ascii=False),
                tier, content_urgency,
                1 if is_vip else 0, message_url,
                timestamp.isoformat(),
            ),
        )
        await db.commit()


async def get_messages_by_date(
    target_date: date | None = None,
) -> dict[str, list[dict]]:
    if target_date is None:
        target_date = date.today()
    date_str = target_date.isoformat()

    result: dict[str, list[dict]] = {p: [] for p in ALL_PRIORITIES}

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        for priority in ALL_PRIORITIES:
            async with db.execute(
                """
                SELECT * FROM messages
                WHERE DATE(timestamp) = ? AND priority = ? AND tier != 'unknown'
                ORDER BY timestamp DESC
                """,
                (date_str, priority),
            ) as cur:
                result[priority] = [dict(r) for r in await cur.fetchall()]

    return result


async def get_today_stats() -> dict:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """
            SELECT
                COUNT(*)                                          AS total,
                SUM(CASE WHEN priority='critical'  THEN 1 END)  AS critical,
                SUM(CASE WHEN priority='urgent'    THEN 1 END)  AS urgent,
                SUM(CASE WHEN priority='important' THEN 1 END)  AS important,
                SUM(CASE WHEN priority='general'   THEN 1 END)  AS general,
                COUNT(DISTINCT chat_id)                          AS chats,
                COUNT(DISTINCT sender_id)                        AS senders
            FROM messages
            WHERE DATE(timestamp) = DATE('now')
            """
        ) as cur:
            row = await cur.fetchone()
            cols = [d[0] for d in cur.description]
            return dict(zip(cols, row)) if row else {}


async def add_vip_user(user_id: int, username: str | None, added_by: int) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR REPLACE INTO vip_users (user_id, username, added_by) VALUES (?,?,?)",
            (user_id, username, added_by),
        )
        await db.commit()


async def remove_vip_user(user_id: int) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM vip_users WHERE user_id = ?", (user_id,))
        await db.commit()


async def load_vip_users() -> set[int]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT user_id FROM vip_users") as cur:
            return {row[0] for row in await cur.fetchall()}


async def list_vip_users() -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT user_id, username, added_at FROM vip_users ORDER BY added_at DESC"
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]
