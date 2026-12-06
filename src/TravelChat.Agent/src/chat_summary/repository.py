from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from psycopg.rows import class_row

if TYPE_CHECKING:
    from src.main import DictRowPool

UPSERT_SQL = """
INSERT INTO chat_summaries (conversation_id, user_id, summary, starter, turn_id, turn_number)
SELECT id, user_id, %s::text, %s::text, %s::text, %s::integer
FROM conversations
WHERE id = %s AND user_id = %s
ON CONFLICT (conversation_id) DO UPDATE SET
    summary = EXCLUDED.summary,
    starter = EXCLUDED.starter,
    turn_id = EXCLUDED.turn_id,
    turn_number = EXCLUDED.turn_number,
    updated_at = now()
WHERE chat_summaries.user_id = EXCLUDED.user_id
    AND chat_summaries.turn_number < EXCLUDED.turn_number
"""

GET_SQL = """
SELECT conversation_id, summary, starter, turn_id, turn_number, updated_at
FROM chat_summaries
WHERE conversation_id = %s AND user_id = %s
"""

NEWEST_STARTERS_SQL = """
SELECT starter
FROM chat_summaries
WHERE user_id = %s AND starter <> ''
ORDER BY updated_at DESC
LIMIT %s
"""

CLEAR_SQL = """
DELETE FROM chat_summaries
WHERE user_id = %s
"""


@dataclass(frozen=True)
class ChatSummaryRow:
    conversation_id: UUID
    summary: str
    starter: str
    turn_id: str
    turn_number: int
    updated_at: datetime


async def upsert(
    pool: DictRowPool,
    conversation_id: UUID,
    uid: UUID,
    *,
    summary: str,
    starter: str,
    turn_id: str,
    turn_number: int,
) -> bool:
    params = (summary, starter, turn_id, turn_number, conversation_id, uid)
    async with pool.connection() as connection:
        cursor = await connection.execute(UPSERT_SQL, params)
        return cursor.rowcount > 0


async def get(pool: DictRowPool, conversation_id: UUID, uid: UUID) -> ChatSummaryRow | None:
    async with (
        pool.connection() as connection,
        connection.cursor(row_factory=class_row(ChatSummaryRow)) as cursor,
    ):
        await cursor.execute(GET_SQL, (conversation_id, uid))
        return await cursor.fetchone()


async def newest_starters(pool: DictRowPool, uid: UUID, limit: int = 3) -> list[str]:
    async with pool.connection() as connection:
        cursor = await connection.execute(NEWEST_STARTERS_SQL, (uid, limit))
        rows = await cursor.fetchall()
    return [str(row["starter"]) for row in rows]


async def clear(pool: DictRowPool, uid: UUID) -> int:
    async with pool.connection() as connection:
        cursor = await connection.execute(CLEAR_SQL, (uid,))
        return cursor.rowcount
