import asyncio
import logging

from src.briefing.build import Display, briefing_key, briefing_language, build, passports
from src.graph.deps import PlannerDeps
from src.graph.state import Briefing, PlannerState
from src.utils.tools import NOTICES_MUTED
from src.utils.trip import Brief, Trip

logger = logging.getLogger(__name__)

BRIEFING_TIMEOUT_SECONDS = 25.0


def _is_empty(briefing: Briefing) -> bool:
    return not (
        briefing["visa"]
        or briefing["advisory"]
        or briefing["events"]
        or briefing["needsNationality"]
    )


async def card_briefing(
    state: PlannerState, deps: PlannerDeps, previous: Briefing | None
) -> Briefing | None:
    brief = (state.get("trip") or Trip()).get("brief") or Brief()
    held = passports(state)
    language = briefing_language(state)
    muted = NOTICES_MUTED.set(True)
    try:
        async with asyncio.timeout(BRIEFING_TIMEOUT_SECONDS):
            briefing = await build(
                deps,
                briefing_key(brief, held, language),
                display=Display(destination=brief.get("destination", ""), passports=held),
                language=language,
                previous=previous,
            )
    except Exception:
        logger.exception("Briefing failed; the card stays as it is")
        return None
    finally:
        NOTICES_MUTED.reset(muted)
    return None if _is_empty(briefing) else briefing
