from typing import TYPE_CHECKING
from uuid import UUID

if TYPE_CHECKING:
    from src.main import DictRowPool

GET_ENABLED_SQL = """
SELECT enabled FROM suggestion_settings
WHERE user_id = %s
"""

SET_ENABLED_SQL = """
INSERT INTO suggestion_settings (user_id, enabled)
VALUES (%s, %s)
ON CONFLICT (user_id) DO UPDATE SET enabled = EXCLUDED.enabled, updated_at = now()
RETURNING enabled
"""


async def get_enabled(pool: DictRowPool, uid: UUID) -> bool:
    async with pool.connection() as connection:
        cursor = await connection.execute(GET_ENABLED_SQL, (uid,))
        row = await cursor.fetchone()
    return True if row is None else bool(row["enabled"])


async def set_enabled(pool: DictRowPool, uid: UUID, enabled: bool) -> bool:
    async with pool.connection() as connection:
        cursor = await connection.execute(SET_ENABLED_SQL, (uid, enabled))
        row = await cursor.fetchone()
    if row is None:
        raise RuntimeError("INSERT ... RETURNING produced no row")
    return bool(row["enabled"])
