import asyncio
import logging
from typing import TYPE_CHECKING
from uuid import UUID

from src.chat_summary.build import HandedTurn, summarize_turn
from src.graph.deps import PlannerDeps

if TYPE_CHECKING:
    from src.main import DictRowPool

logger = logging.getLogger(__name__)

SUMMARY_TIMEOUT_SECONDS = 8.0


class SummaryRunner:
    def __init__(self, deps: PlannerDeps, pool: DictRowPool) -> None:
        self._deps = deps
        self._pool = pool
        self._tasks: set[asyncio.Task[None]] = set()
        self._by_user: dict[UUID, set[asyncio.Task[None]]] = {}

    def schedule(self, uid: UUID, conversation_id: UUID, turn: HandedTurn) -> None:
        task = asyncio.create_task(self._job(uid, conversation_id, turn))
        self._tasks.add(task)
        self._by_user.setdefault(uid, set()).add(task)
        task.add_done_callback(lambda finished: self._forget(uid, finished))

    async def settle(self, uid: UUID) -> None:
        pending = set(self._by_user.get(uid, ()))
        if pending:
            await asyncio.wait(pending)

    async def drain(self) -> None:
        await asyncio.gather(*self._tasks, return_exceptions=True)

    def _forget(self, uid: UUID, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        owned = self._by_user.get(uid)
        if owned is None:
            return
        owned.discard(task)
        if not owned:
            del self._by_user[uid]

    async def _job(self, uid: UUID, conversation_id: UUID, turn: HandedTurn) -> None:
        try:
            async with asyncio.timeout(SUMMARY_TIMEOUT_SECONDS):
                await summarize_turn(self._deps, self._pool, uid, conversation_id, turn)
        except TimeoutError:
            logger.warning(
                "Chat summary for conversation %s timed out after %s seconds",
                conversation_id,
                SUMMARY_TIMEOUT_SECONDS,
            )
        except Exception:
            logger.exception("Chat summary for conversation %s failed", conversation_id)
