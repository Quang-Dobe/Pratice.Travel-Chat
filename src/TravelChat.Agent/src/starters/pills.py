import re
from collections.abc import Sequence

MAX_STARTERS = 3
WHITESPACE = re.compile(r"\s+")
TRAILING_MARKS = ".!?… "


def _same_text_key(text: str) -> str:
    return WHITESPACE.sub(" ", text.casefold()).strip().rstrip(TRAILING_MARKS)


def distinct_starters(texts: Sequence[str]) -> list[str]:
    kept: list[str] = []
    seen: set[str] = set()
    for text in texts:
        if len(kept) == MAX_STARTERS:
            break
        key = _same_text_key(text)
        if not text.strip() or key in seen:
            continue
        seen.add(key)
        kept.append(text)
    return kept
