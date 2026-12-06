from typing import Any, Literal, NotRequired, TypedDict, get_args

from langgraph.graph import MessagesState

from src.utils.tools import ToolUse
from src.utils.trip import Budget, Day, Option, ReviewPin, Trip

type CardStatus = Literal["open", "approved", "replaced"]
VisaNeed = Literal["none", "evisa", "on_arrival", "required", "unknown"]

VISA_NEEDS: tuple[VisaNeed, ...] = get_args(VisaNeed)


class Picked(TypedDict):
    flightId: str
    hotelId: str


class BriefLink(TypedDict):
    title: str
    url: str


class Visa(TypedDict):
    passport: str
    need: VisaNeed
    kind: str
    summary: str
    links: list[BriefLink]


class Advisory(TypedDict):
    issuer: str
    summary: str
    links: list[BriefLink]


class Event(TypedDict):
    name: str
    date: str
    place: str
    url: str
    source: str


class BriefingKey(TypedDict):
    destination: str
    startDate: str
    endDate: str
    passports: list[str]
    language: str


class Briefing(TypedDict):
    key: BriefingKey
    visa: Visa | None
    needsNationality: bool
    advisory: Advisory | None
    events: list[Event]


class PlanCard(TypedDict):
    id: str
    messageId: str
    status: CardStatus
    flights: list[Option]
    hotels: list[Option]
    picked: Picked
    days: list[Day]
    budget: Budget
    reviewPins: NotRequired[list[ReviewPin]]
    briefing: NotRequired[Briefing]


class Pill(TypedDict):
    text: str
    action: str | None


class Profile(TypedDict):
    nationality: str | None
    secondPassport: str | None
    homeCity: str | None
    language: str | None


class PlannerState(MessagesState):
    verdict: str
    route: str
    details: dict[str, Any]
    change: str | None
    focus: str | None
    ask_budget: bool
    action: dict[str, Any] | None
    titled: bool
    greeting: str
    trip: Trip
    cards: list[PlanCard]
    pills: list[Pill]
    calls: list[ToolUse]
    note: str | None
    remember: bool
    profile: Profile | None
    chat_nationality: str | None
    chat_language: str | None


def card_payload(card: PlanCard) -> dict[str, Any]:
    return {key: value for key, value in card.items() if key != "messageId"}


def briefing_payload(briefing: Briefing) -> dict[str, Any]:
    return {key: value for key, value in briefing.items() if key != "key"}
