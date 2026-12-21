"""SQLite memory store — Tier 3: persistent structured storage.

Uses aiosqlite for async database operations. Stores conversation messages
and extracted facts with ISO 8601 timestamps.

NEVER use :memory: database in tests with multiple connections — it doesn't
share data across connections. Use tmp_path file DB instead.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

import aiosqlite

logger = logging.getLogger(__name__)

# DDL from scaffold v3.2
_MESSAGES_DDL = """
CREATE TABLE IF NOT EXISTS messages (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL,
    role            TEXT NOT NULL,
    content         TEXT NOT NULL,
    metadata_json   TEXT DEFAULT '{}',
    created_at      TEXT NOT NULL
);
"""
_MESSAGES_INDEX = "CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(conversation_id);"

_FACTS_DDL = """
CREATE TABLE IF NOT EXISTS facts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL,
    fact            TEXT NOT NULL,
    created_at      TEXT NOT NULL
);
"""
_FACTS_INDEX = "CREATE INDEX IF NOT EXISTS idx_facts_conv ON facts(conversation_id);"

_CONVERSATIONS_DDL = """
CREATE TABLE IF NOT EXISTS conversations (
    id                  TEXT PRIMARY KEY,
    title               TEXT NOT NULL DEFAULT '',
    summary             TEXT NOT NULL DEFAULT '',
    compacted_before_id INTEGER NOT NULL DEFAULT 0,
    reasoning_effort    TEXT NOT NULL DEFAULT '',
    last_prompt_tokens  INTEGER NOT NULL DEFAULT 0,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);
"""
_CONVERSATIONS_INDEX = (
    "CREATE INDEX IF NOT EXISTS idx_conversations_updated ON conversations(updated_at DESC);"
)


def _make_title_from_text(text: str, max_len: int = 48) -> str:
    """Derive a clean single-line session title from the first user message."""
    clean = " ".join((text or "").strip().split())
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 1].rstrip() + "…"


class SQLiteStore:
    """Async SQLite store for messages and facts.

    Attributes:
        _db_path: Path to SQLite database file.
    """

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path

    async def initialize(self) -> None:
        """Create tables if they don't exist."""
        async with aiosqlite.connect(self._db_path) as db:
            await db.execute(_MESSAGES_DDL)
            await db.execute(_MESSAGES_INDEX)
            await db.execute(_FACTS_DDL)
            await db.execute(_FACTS_INDEX)
            await db.execute(_CONVERSATIONS_DDL)
            await db.execute(_CONVERSATIONS_INDEX)
            await db.commit()
        logger.info("SQLite initialized at %s", self._db_path)

    async def save(
        self,
        conv_id: str,
        role: str,
        content: str,
        metadata: dict[str, Any] | None = None,
    ) -> int:
        """Save a message to the messages table and keep conversation metadata fresh.

        Args:
            conv_id: Conversation identifier.
            role: Message role.
            content: Message content.
            metadata: Optional metadata dict (serialized to JSON).

        Returns:
            Inserted row ID.
        """
        now = datetime.now(timezone.utc).isoformat()
        metadata_json = json.dumps(metadata or {}, ensure_ascii=False)
        title_hint = _make_title_from_text(content) if role == "user" else ""

        async with aiosqlite.connect(self._db_path) as db:
            cursor = await db.execute(
                "INSERT INTO messages (conversation_id, role, content, metadata_json, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (conv_id, role, content, metadata_json, now),
            )
            await db.execute(
                """
                INSERT INTO conversations (id, title, created_at, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    updated_at = excluded.updated_at,
                    title = CASE
                        WHEN conversations.title = '' AND excluded.title != '' THEN excluded.title
                        ELSE conversations.title
                    END
                """,
                (conv_id, title_hint, now, now),
            )
            await db.commit()
            row_id = cursor.lastrowid
            logger.debug("Saved message id=%s for conv=%s role=%s", row_id, conv_id, role)
            return row_id  # type: ignore[return-value]

    async def get_history(
        self,
        conv_id: str,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Get conversation history.

        Args:
            conv_id: Conversation identifier.
            limit: Max messages to return.

        Returns:
            List of message dicts ordered by created_at.
        """
        async with aiosqlite.connect(self._db_path) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                "SELECT id, conversation_id, role, content, metadata_json, created_at "
                "FROM messages WHERE conversation_id = ? "
                "ORDER BY created_at ASC LIMIT ?",
                (conv_id, limit),
            )
            rows = await cursor.fetchall()
            results = []
            for row in rows:
                d = dict(row)
                # Deserialize metadata_json to match save() input contract
                try:
                    d["metadata"] = json.loads(d.pop("metadata_json", "{}"))
                except (json.JSONDecodeError, TypeError):
                    d["metadata"] = {}
                results.append(d)
            return results

    async def keyword_search(
        self,
        query: str,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Simple keyword search across messages.

        Uses LIKE for Layer 1. FTS5 can be added in Layer 2 if needed.

        Args:
            query: Search term.
            limit: Max results.

        Returns:
            List of matching message dicts.
        """
        async with aiosqlite.connect(self._db_path) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                "SELECT id, conversation_id, role, content, metadata_json, created_at "
                "FROM messages WHERE content LIKE ? "
                "ORDER BY created_at DESC LIMIT ?",
                (f"%{query}%", limit),
            )
            rows = await cursor.fetchall()
            results = []
            for row in rows:
                d = dict(row)
                try:
                    d["metadata"] = json.loads(d.pop("metadata_json", "{}"))
                except (json.JSONDecodeError, TypeError):
                    d["metadata"] = {}
                results.append(d)
            return results

    async def save_fact(self, conv_id: str, fact: str) -> int:
        """Save an extracted fact.

        Args:
            conv_id: Source conversation.
            fact: Fact text.

        Returns:
            Inserted row ID.
        """
        now = datetime.now(timezone.utc).isoformat()
        async with aiosqlite.connect(self._db_path) as db:
            cursor = await db.execute(
                "INSERT INTO facts (conversation_id, fact, created_at) VALUES (?, ?, ?)",
                (conv_id, fact, now),
            )
            await db.commit()
            return cursor.lastrowid  # type: ignore[return-value]

    # ── Conversation Session Management ──────────────────────────────

    async def create_conversation(
        self,
        conv_id: str,
        title: str = "",
        reasoning_effort: str = "",
    ) -> dict[str, Any]:
        """Create or touch a conversation session record."""
        now = datetime.now(timezone.utc).isoformat()
        clean_title = _make_title_from_text(title) if title else ""
        async with aiosqlite.connect(self._db_path) as db:
            await db.execute(
                """
                INSERT INTO conversations (id, title, reasoning_effort, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    updated_at = excluded.updated_at,
                    title = CASE WHEN excluded.title != '' THEN excluded.title ELSE conversations.title END,
                    reasoning_effort = CASE
                        WHEN excluded.reasoning_effort != '' THEN excluded.reasoning_effort
                        ELSE conversations.reasoning_effort
                    END
                """,
                (conv_id, clean_title, reasoning_effort, now, now),
            )
            await db.commit()
        return await self.get_conversation(conv_id) or {
            "id": conv_id,
            "title": clean_title,
            "summary": "",
            "compacted_before_id": 0,
            "reasoning_effort": reasoning_effort,
            "last_prompt_tokens": 0,
            "message_count": 0,
            "created_at": now,
            "updated_at": now,
        }

    async def rename_conversation(self, conv_id: str, title: str) -> bool:
        """Rename an existing conversation (creates record if only messages exist)."""
        now = datetime.now(timezone.utc).isoformat()
        clean_title = _make_title_from_text(title, max_len=80)
        async with aiosqlite.connect(self._db_path) as db:
            await db.execute(
                """
                INSERT INTO conversations (id, title, created_at, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    title = excluded.title,
                    updated_at = excluded.updated_at
                """,
                (conv_id, clean_title, now, now),
            )
            await db.commit()
        return True

    async def get_conversation(self, conv_id: str) -> dict[str, Any] | None:
        """Fetch conversation metadata + message count (backfills legacy message-only sessions)."""
        async with aiosqlite.connect(self._db_path) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                """
                SELECT c.id, c.title, c.summary, c.compacted_before_id,
                       c.reasoning_effort, c.last_prompt_tokens, c.created_at, c.updated_at,
                       COUNT(m.id) AS message_count
                FROM conversations c
                LEFT JOIN messages m ON m.conversation_id = c.id
                WHERE c.id = ?
                GROUP BY c.id
                """,
                (conv_id,),
            )
            row = await cursor.fetchone()
            if row is not None:
                return dict(row)

            # Fallback for legacy sessions written before `conversations` table existed
            cursor = await db.execute(
                """
                SELECT conversation_id AS id,
                       MIN(created_at) AS created_at,
                       MAX(created_at) AS updated_at,
                       COUNT(id) AS message_count
                FROM messages
                WHERE conversation_id = ?
                GROUP BY conversation_id
                """,
                (conv_id,),
            )
            legacy = await cursor.fetchone()
            if legacy is None:
                return None

            first_user = await db.execute(
                "SELECT content FROM messages WHERE conversation_id = ? AND role = 'user' ORDER BY id ASC LIMIT 1",
                (conv_id,),
            )
            first_row = await first_user.fetchone()
            title = _make_title_from_text(first_row["content"]) if first_row else ""
            return {
                "id": legacy["id"],
                "title": title,
                "summary": "",
                "compacted_before_id": 0,
                "reasoning_effort": "",
                "last_prompt_tokens": 0,
                "message_count": legacy["message_count"],
                "created_at": legacy["created_at"],
                "updated_at": legacy["updated_at"],
            }

    async def list_conversations(self, limit: int = 30) -> list[dict[str, Any]]:
        """List recent conversations (including legacy message-only ones) newest first."""
        async with aiosqlite.connect(self._db_path) as db:
            db.row_factory = aiosqlite.Row
            # Ensure any legacy conversation_id in messages is also surfaced
            cursor = await db.execute(
                """
                SELECT c.id, c.title, c.summary, c.compacted_before_id,
                       c.reasoning_effort, c.last_prompt_tokens, c.created_at, c.updated_at,
                       COUNT(m.id) AS message_count
                FROM conversations c
                LEFT JOIN messages m ON m.conversation_id = c.id
                GROUP BY c.id
                ORDER BY c.updated_at DESC
                LIMIT ?
                """,
                (limit,),
            )
            rows = [dict(r) for r in await cursor.fetchall()]
            seen_ids = {r["id"] for r in rows}

            legacy_cur = await db.execute(
                """
                SELECT conversation_id AS id,
                       MIN(created_at) AS created_at,
                       MAX(created_at) AS updated_at,
                       COUNT(id) AS message_count
                FROM messages
                GROUP BY conversation_id
                ORDER BY MAX(created_at) DESC
                LIMIT ?
                """,
                (limit,),
            )
            for lrow in await legacy_cur.fetchall():
                cid = lrow["id"]
                if cid in seen_ids:
                    continue
                first_cur = await db.execute(
                    "SELECT content FROM messages WHERE conversation_id = ? AND role = 'user' ORDER BY id ASC LIMIT 1",
                    (cid,),
                )
                first_msg = await first_cur.fetchone()
                rows.append({
                    "id": cid,
                    "title": _make_title_from_text(first_msg["content"]) if first_msg else "",
                    "summary": "",
                    "compacted_before_id": 0,
                    "reasoning_effort": "",
                    "last_prompt_tokens": 0,
                    "message_count": lrow["message_count"],
                    "created_at": lrow["created_at"],
                    "updated_at": lrow["updated_at"],
                })

            rows.sort(key=lambda r: r.get("updated_at") or "", reverse=True)
            return rows[:limit]

    async def get_latest_conversation(self, exclude_id: str | None = None) -> dict[str, Any] | None:
        """Return most recently updated conversation (optionally excluding current empty session)."""
        sessions = await self.list_conversations(limit=20)
        for sess in sessions:
            if exclude_id and sess["id"] == exclude_id:
                continue
            if sess.get("message_count", 0) > 0 or sess.get("summary"):
                return sess
        for sess in sessions:
            if not exclude_id or sess["id"] != exclude_id:
                return sess
        return None

    async def resolve_conversation(
        self,
        selector: str,
        current_conv_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Resolve a session by 'last', 1-based list index, full ID, or unique ID prefix."""
        token = (selector or "").strip()
        if not token or token.lower() == "last":
            return await self.get_latest_conversation(exclude_id=current_conv_id)

        sessions = await self.list_conversations(limit=50)
        if token.isdigit():
            idx = int(token) - 1
            if 0 <= idx < len(sessions):
                return sessions[idx]

        # Exact match first
        for sess in sessions:
            if sess["id"] == token:
                return sess

        # Prefix match
        matches = [sess for sess in sessions if sess["id"].startswith(token)]
        if len(matches) == 1:
            return matches[0]
        return await self.get_conversation(token)

    async def get_active_history(
        self,
        conv_id: str,
        after_id: int = 0,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """Get messages with id > after_id ordered chronologically by id."""
        async with aiosqlite.connect(self._db_path) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                "SELECT id, conversation_id, role, content, metadata_json, created_at "
                "FROM messages WHERE conversation_id = ? AND id > ? "
                "ORDER BY id ASC LIMIT ?",
                (conv_id, after_id, limit),
            )
            rows = await cursor.fetchall()
            results = []
            for row in rows:
                d = dict(row)
                try:
                    d["metadata"] = json.loads(d.pop("metadata_json", "{}"))
                except (json.JSONDecodeError, TypeError):
                    d["metadata"] = {}
                results.append(d)
            return results

    async def save_compaction(
        self,
        conv_id: str,
        summary: str,
        compacted_before_id: int,
        last_prompt_tokens: int = 0,
    ) -> None:
        """Persist compacted summary and message watermark for a conversation."""
        now = datetime.now(timezone.utc).isoformat()
        async with aiosqlite.connect(self._db_path) as db:
            await db.execute(
                """
                INSERT INTO conversations (id, summary, compacted_before_id, last_prompt_tokens, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    summary = excluded.summary,
                    compacted_before_id = excluded.compacted_before_id,
                    last_prompt_tokens = excluded.last_prompt_tokens,
                    updated_at = excluded.updated_at
                """,
                (conv_id, summary, compacted_before_id, last_prompt_tokens, now, now),
            )
            await db.commit()

    async def update_conversation_meta(
        self,
        conv_id: str,
        reasoning_effort: str | None = None,
        last_prompt_tokens: int | None = None,
    ) -> None:
        """Update per-conversation effort and/or last measured prompt token count."""
        now = datetime.now(timezone.utc).isoformat()
        async with aiosqlite.connect(self._db_path) as db:
            await db.execute(
                """
                INSERT INTO conversations (id, reasoning_effort, last_prompt_tokens, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    reasoning_effort = COALESCE(?, conversations.reasoning_effort),
                    last_prompt_tokens = COALESCE(?, conversations.last_prompt_tokens),
                    updated_at = excluded.updated_at
                """,
                (
                    conv_id,
                    reasoning_effort or "",
                    last_prompt_tokens or 0,
                    now,
                    now,
                    reasoning_effort,
                    last_prompt_tokens,
                ),
            )
            await db.commit()
