import asyncio
import json
import logging
import time
from collections import Counter
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator, Sequence
from dataclasses import replace
from datetime import date, timedelta
from types import SimpleNamespace
from typing import Any, Literal, cast
from uuid import UUID, uuid4

import anthropic
import httpx2
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.messages.tool import tool_call_chunk
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.runnables import Runnable, RunnableLambda
from langchain_core.tools import BaseTool, StructuredTool, ToolException
from langgraph.graph import END, START, StateGraph
from psycopg import AsyncConnection
from psycopg.rows import DictRow
from pydantic import BaseModel
from testcontainers.community.postgres import PostgresContainer

from src import main as main_module
from src.auth import CurrentUser, get_current_user
from src.briefing import card as card_module
from src.briefing.build import BRIEFING_PROMPT, AdvisoryRead, BriefingRead, EventRead, VisaRead
from src.briefing.tool import EVENTS_BRIEFING_TOOL, NO_NATIONALITY, VISA_HEADING, VISA_TOOL
from src.chat_summary import repository as chat_repository
from src.chat_summary import runner as runner_module
from src.chat_summary.build import MAX_SUMMARY_LENGTH, SUMMARY_PROMPT, ChatSummary, HandedTurn
from src.chat_summary.repository import ChatSummaryRow
from src.conversations import repository as conversations_repository
from src.conversations.router import PlanCardItem
from src.conversations.router import _build_messages as build_messages
from src.conversations.router import _stream_turn as stream_turn
from src.conversations.router import router as conversations_router
from src.conversations.user import UserReader, get_user_reader
from src.graph.answer import SYSTEM_PROMPT as ANSWER_PROMPT
from src.graph.builder import ChatGraph, build_graph, thread_config
from src.graph.classify import Classification
from src.graph.deps import PlannerDeps
from src.graph.refuse import REFUSAL
from src.graph.state import Briefing, PlanCard, PlannerState, Profile, VisaNeed
from src.graph.suggest import CARD_PILLS_PROMPT, FALLBACK, PILLS_PROMPT, FollowUps, Pills
from src.graph.welcome import WELCOME_PROMPT
from src.main import app
from src.settings import Settings, Tier, get_settings
from src.starters import repository as starters_repository
from src.starters.router import router as starters_router
from src.utils import tools as tools_module
from src.utils.modules import load
from src.utils.prompt import tag
from src.utils.reviews import PinName, PinNames
from src.utils.tools import Tools, calculator, time_tool, with_events
from src.utils.trip import Brief, today

USER_HEADER = "x-test-uid"
ANSWER = "It is sunny in Tokyo."
TITLE = "Tokyo weather"
PILLS: list[dict[str, Any]] = [
    {"text": "Plan a trip", "action": None},
    {"text": "Check flights", "action": None},
    {"text": "Find a hotel", "action": None},
]
CARD_PILLS: list[dict[str, Any]] = [
    {"text": "Approve", "action": "approve"},
    {"text": "Reject", "action": "reject"},
    *PILLS[:2],
]
WEATHER_CALL = {"name": "weather__forecast", "kind": "retrieve"}
CARD_KEYS = {"id", "status", "flights", "hotels", "picked", "days", "budget", "reviewPins"}
extract_module = load("extract")
Details = extract_module.Details
Extraction = extract_module.Extraction
type Turn = tuple[Classification, Any]

DETAIL_FIELDS = (
    "destination",
    "origin",
    "start_date",
    "end_date",
    "length_days",
    "travellers",
    "budget_level",
    "budget_usd",
    "interests",
    "flight_criteria",
    "hotel_criteria",
)
itinerary_module = load("draft_itinerary")


def listing(prefix: str, label: str, base: float) -> str:
    return json.dumps(
        [
            {
                "id": f"{prefix}{index}",
                "summary": f"{label} {index}",
                "priceUsd": base + index,
                "deepLink": f"https://{label.lower()}.example/{prefix}{index}",
            }
            for index in range(1, 5)
        ]
    )


FLIGHTS = listing("f", "Flight", 400.0)
HOTELS = listing("h", "Hotel", 600.0)

PROMPTS: list[str] = []
SEARCH_QUERIES: list[str] = []
EVENT_CALLS: list[tuple[str, str, str]] = []


def prompt_text(messages: Sequence[BaseMessage]) -> str:
    return "\n".join(str(message.content) for message in messages)


class FakeChat(BaseChatModel):
    script: Any = None
    delay: float = 0.0

    @property
    def _llm_type(self) -> str:
        return "fake"

    def _next(self) -> AIMessage:
        if not self.script:
            raise RuntimeError("no scripted reply")
        reply = self.script.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return cast("AIMessage", reply)

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        PROMPTS.append(prompt_text(messages))
        reply = self._next()
        time.sleep(self.delay)
        return ChatResult(generations=[ChatGeneration(message=reply)])

    def _stream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> Iterator[ChatGenerationChunk]:
        PROMPTS.append(prompt_text(messages))
        reply = self._next()
        time.sleep(self.delay)
        chunks = [
            tool_call_chunk(
                name=call["name"], args=json.dumps(call["args"]), id=call["id"], index=i
            )
            for i, call in enumerate(reply.tool_calls)
        ]
        yield ChatGenerationChunk(
            message=AIMessageChunk(content=reply.content, tool_call_chunks=chunks)
        )


def classification(
    *,
    route: Literal["answer", "plan"] = "answer",
    verdict: Literal["travel", "weather", "off_topic"] = "weather",
    change: Literal["flights", "hotel"] | None = None,
    budget_focus: Literal["none", "hotels", "flights", "places"] = "none",
    nationality: str | None = None,
    language: str | None = None,
    **details: Any,
) -> Turn:
    fields: dict[str, Any] = dict.fromkeys(DETAIL_FIELDS)
    fields.update(details)
    extraction = (
        Extraction(brief=Details(**fields), change=change or "none", budget_focus=budget_focus)
        if route == "plan"
        else None
    )
    decision = Classification(
        verdict=verdict, route=route, nationality=nationality, language=language
    )
    return decision, extraction


def queue_turns(queues: dict[str, list[Any]], *turns: Turn) -> None:
    queues["Classification"] = [turn[0] for turn in turns]
    queues["Extraction"] = [turn[1] for turn in turns if turn[1] is not None]


class FakeProvider:
    def __init__(self) -> None:
        self.model_calls: list[str] = []
        self.scripts: dict[str, list[Any]] = {}
        self.queues: dict[str, list[Any]] = {}
        self.fetch_requests: list[str] = []
        self.delays: dict[str, float] = {}
        self.reset()

    def reset(self) -> None:
        keys: tuple[str, ...] = (
            "low",
            "medium",
            "answer",
            "weather",
            "places",
            "flights",
            "hotels",
        )
        keys += ("search", "fetch", "artifact", "visa", "events")
        self.scripts = {key: [] for key in keys}
        self.scripts["low"].append(AIMessage(TITLE))
        days = [
            itinerary_module.DayDraft(date="", activities=["Tsukiji market", "Senso-ji"], stops=[])
        ] * 5
        self.queues = {
            "Pills": [Pills(items=["Plan a trip", "Check flights"])],
            "FollowUps": [
                FollowUps(
                    deeper="Plan a trip",
                    earlier_topic="Check flights",
                    new_topic="Find a hotel",
                )
            ],
            "ItineraryDraft": [itinerary_module.ItineraryDraft(days=days)],
            "PinNames": [PinNames(items=[])],
            "BriefingRead": [BriefingRead(visas=[], advisory=None, events=[])],
            "ChatSummary": [ChatSummary(summary="Asked about the weather.", starter="")],
        }
        queue_turns(self.queues, classification())
        self.model_calls = []
        self.fetch_requests = []
        self.delays = {}

    @property
    def errors(self) -> type[Exception]:
        return anthropic.APIError

    def model(self, tier: Tier) -> BaseChatModel:
        self.model_calls.append(tier)
        script = self.scripts["low" if tier == "low" else "medium"]
        return FakeChat(script=script, delay=self.delays.get(tier, 0.0))

    def system(self, prompt: str, hint: str) -> SystemMessage:
        return SystemMessage(f"{prompt}\n{hint}")

    def with_tools(
        self, model: BaseChatModel, tools: Sequence[BaseTool], final: bool
    ) -> Runnable[Any, Any]:
        name = tools[0].name
        key = name.split("__")[0] if "__" in name else "answer"
        chat = FakeChat(script=self.scripts[key], delay=getattr(model, "delay", 0.0))
        if key != "fetch":
            return chat

        def record(messages: list[BaseMessage]) -> list[BaseMessage]:
            if not any(isinstance(message, ToolMessage) for message in messages):
                humans = [message for message in messages if isinstance(message, HumanMessage)]
                self.fetch_requests.append(str(humans[-1].content))
            return messages

        return RunnableLambda(record) | chat

    def structured(self, model: BaseChatModel, schema: type[BaseModel]) -> Runnable[Any, Any]:
        name = schema.__name__

        def pick(_: Any) -> BaseModel:
            PROMPTS.append(prompt_text(_))
            time.sleep(getattr(model, "delay", 0.0))
            queue = self.queues[name]
            item = queue.pop(0) if len(queue) > 1 else queue[0]
            if isinstance(item, Exception):
                raise item
            return cast("BaseModel", item)

        return RunnableLambda(pick)


PROVIDER = FakeProvider()


def make_fake_provider(settings: Settings) -> FakeProvider:
    return PROVIDER


async def forecast(city: str, startDate: str = "", endDate: str = "") -> str:
    day = {
        "date": (today() + timedelta(days=14)).isoformat(),
        "highC": 20,
        "lowC": 12,
        "rainChancePct": 30,
    }
    return json.dumps({"city": city, "days": [day]})


async def attractions(city: str, interests: list[str] | None = None) -> str:
    return json.dumps([{"name": "Senso-ji", "category": "temple"}])


async def flights_search(
    origin: str, destination: str, departDate: str, returnDate: str, travellers: int = 1
) -> str:
    return FLIGHTS


async def hotels_search(city: str, checkIn: str, checkOut: str, travellers: int = 1) -> str:
    return HOTELS


GEO_POINTS: dict[str, tuple[float, float]] = {}


async def geocode_places(places: list[str]) -> str:
    return json.dumps(
        [
            {"name": name, "lat": GEO_POINTS[name][0], "lon": GEO_POINTS[name][1]}
            for name in places
            if name in GEO_POINTS
        ]
    )


SEARCH_HITS = [
    {"title": "Gracery guests", "url": "https://reviews.example/gracery", "snippet": "Great."},
    {"title": "Old blog", "url": "http://insecure.example/gracery", "snippet": "Fine."},
    {"title": "Trip notes", "url": "https://notes.example/tokyo", "snippet": "Nice."},
]
REVIEW_ANSWER = "Guests praise the quiet rooms."
GRACERY_LINKS = [
    {"title": "Gracery guests", "url": "https://reviews.example/gracery"},
    {"title": "Trip notes", "url": "https://notes.example/tokyo"},
]


LOOKUP_FAILURES: dict[str, Callable[[], Exception]] = {}


def break_lookup(tool: str) -> None:
    if (failure := LOOKUP_FAILURES.get(tool)) is not None:
        raise failure()


async def web_search(query: str) -> str:
    SEARCH_QUERIES.append(query)
    break_lookup("search")
    return json.dumps(SEARCH_HITS)


fetched: list[str] = []


async def fetch_page(url: str) -> str:
    break_lookup("fetch")
    fetched.append(url)
    return json.dumps({"title": "Gracery guests", "url": url, "text": "Quiet rooms."})


async def events_search(city: str, start: str, end: str) -> str:
    EVENT_CALLS.append((city, start, end))
    break_lookup("events")
    event = {
        "name": "Tokyo Food Fair",
        "date": start,
        "place": "Ueno Park",
        "url": "https://events.example/food-fair",
        "source": "ticketmaster",
    }
    return json.dumps([event])


def data_tool(function: Any, name: str) -> BaseTool:
    tool = StructuredTool.from_function(coroutine=function, name=name, description=name)
    return with_events(tool)


async def fake_load_tools(settings: Settings) -> Tools:
    return Tools(
        local=[with_events(calculator), with_events(time_tool)],
        domains={
            "weather": [data_tool(forecast, "weather__forecast")],
            "places": [data_tool(attractions, "places__attractions")],
            "flights": [data_tool(flights_search, "flights__search")],
            "hotels": [data_tool(hotels_search, "hotels__search")],
            "geo": [data_tool(geocode_places, "geo__geocode")],
            "search": [data_tool(web_search, "search__web")],
            "fetch": [data_tool(fetch_page, "fetch__page")],
            "events": [data_tool(events_search, "events__search")],
        },
    )


def call_reply(name: str, args: dict[str, Any], text: str = "") -> AIMessage:
    call = {"name": name, "args": args, "id": f"call-{uuid4().hex[:8]}"}
    return AIMessage(content=text, tool_calls=[call])


def script_weather_answer(preamble: str = "") -> None:
    PROVIDER.scripts["answer"] += [
        call_reply("weather_agent", {"request": "Tokyo"}, text=preamble),
        AIMessage(ANSWER),
    ]
    PROVIDER.scripts["weather"] += [
        call_reply("weather__forecast", {"city": "Tokyo"}),
        AIMessage("Sunny."),
    ]


def script_demo() -> None:
    queue_turns(
        PROVIDER.queues,
        classification(
            route="plan",
            verdict="travel",
            destination="Tokyo",
            origin="Singapore",
            length_days=3,
            interests=["food"],
        ),
    )
    flights = {"origin": "SIN", "destination": "TYO", "departDate": "d", "returnDate": "r"}
    PROVIDER.scripts["flights"] += [
        call_reply("flights__search", flights),
        AIMessage("Nonstop is cheapest."),
    ]
    stay = {"city": "Tokyo", "checkIn": "a", "checkOut": "b"}
    PROVIDER.scripts["hotels"] += [call_reply("hotels__search", stay), AIMessage("Central.")]
    PROVIDER.scripts["weather"] += [
        call_reply("weather__forecast", {"city": "Tokyo", "startDate": "a", "endDate": "b"}),
        AIMessage("Mild."),
    ]
    PROVIDER.scripts["places"] += [
        call_reply("places__attractions", {"city": "Tokyo"}),
        AIMessage("Temples."),
    ]


PROFILES: dict[str, Profile] = {}


def make_profile(
    nationality: str | None = None,
    second_passport: str | None = None,
    home_city: str | None = None,
    language: str | None = None,
) -> Profile:
    return Profile(
        nationality=nationality,
        secondPassport=second_passport,
        homeCity=home_city,
        language=language,
    )


@pytest.fixture(autouse=True)
def reset_fakes() -> None:
    PROVIDER.reset()
    PROFILES.clear()
    PROMPTS.clear()
    SEARCH_QUERIES.clear()
    EVENT_CALLS.clear()


def fake_current_user(request: Request) -> CurrentUser:
    return CurrentUser(uid=UUID(request.headers[USER_HEADER]), oid="test-oid")


def fake_user_reader(request: Request) -> UserReader:
    async def read() -> Profile | None:
        return PROFILES.get(request.headers[USER_HEADER])

    return read


@pytest.fixture(scope="module")
def database_url() -> Iterator[str]:
    with PostgresContainer("postgres:17-alpine") as postgres:
        yield postgres.get_connection_url().replace("+psycopg2", "")


@pytest.fixture(scope="module")
def client(database_url: str) -> Iterator[TestClient]:
    patch = pytest.MonkeyPatch()
    patch.setenv("DATABASE_URL", database_url)
    patch.setenv("JWKS_URL", "http://unused/jwks.json")
    patch.setattr(main_module, "make_provider", make_fake_provider)
    patch.setattr(main_module, "load_tools", fake_load_tools)
    get_settings.cache_clear()
    app.dependency_overrides[get_current_user] = fake_current_user
    app.dependency_overrides[get_user_reader] = fake_user_reader
    try:
        with TestClient(
            app, backend_options={"loop_factory": asyncio.SelectorEventLoop}
        ) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_user_reader, None)
        get_settings.cache_clear()
        patch.undo()


@pytest.fixture
def user_a() -> dict[str, str]:
    return {USER_HEADER: str(uuid4())}


@pytest.fixture
def user_b() -> dict[str, str]:
    return {USER_HEADER: str(uuid4())}


def create(client: TestClient, headers: dict[str, str], text: str) -> dict[str, Any]:
    response = client.post("/conversations", json={"text": text}, headers=headers)
    assert response.status_code == 201
    body: dict[str, Any] = response.json()
    return body


def parse_frames(body: str) -> list[tuple[str, Any]]:
    frames: list[tuple[str, Any]] = []
    for block in body.split("\n\n"):
        lines = [line for line in block.split("\n") if line and not line.startswith(":")]
        if not lines:
            continue
        event = next(line.removeprefix("event: ") for line in lines if line.startswith("event: "))
        data = next(line.removeprefix("data: ") for line in lines if line.startswith("data: "))
        frames.append((event, json.loads(data)))
    return frames


def events_of(frames: list[tuple[str, Any]]) -> list[str]:
    return [event for event, _ in frames]


def tokens_of(frames: list[tuple[str, Any]]) -> list[str]:
    return [data["text"] for event, data in frames if event == "token"]


def frame_data(frames: list[tuple[str, Any]], name: str) -> dict[str, Any]:
    return cast("dict[str, Any]", next(data for event, data in frames if event == name))


def user_item(text: str) -> dict[str, Any]:
    return {
        "role": "user",
        "text": text,
        "toolCalls": [],
        "planCard": None,
        "pills": [],
        "sources": [],
        "artifacts": [],
    }


def assistant_item(
    text: str,
    calls: list[dict[str, str]] | None = None,
    pills: list[dict[str, Any]] | None = None,
    card: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "role": "assistant",
        "text": text,
        "toolCalls": calls or [],
        "planCard": card,
        "pills": pills or [],
        "sources": [],
        "artifacts": [],
    }


def drain_summaries(client: TestClient) -> None:
    assert client.portal is not None
    client.portal.call(app.state.summaries.drain)


def send(
    client: TestClient,
    headers: dict[str, str],
    conversation_id: str,
    text: str,
    action: dict[str, Any] | None = None,
) -> str:
    body: dict[str, Any] = {"text": text}
    if action is not None:
        body["action"] = action
    response = client.post(f"/conversations/{conversation_id}/messages", json=body, headers=headers)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    drain_summaries(client)
    return response.text


def detail_of(client: TestClient, headers: dict[str, str], conversation_id: str) -> dict[str, Any]:
    response = client.get(f"/conversations/{conversation_id}", headers=headers)
    body: dict[str, Any] = response.json()
    return body


def test_list_is_newest_first(client: TestClient, user_a: dict[str, str]) -> None:
    create(client, user_a, "first")
    create(client, user_a, "second")

    response = client.get("/conversations", headers=user_a)

    assert response.status_code == 200
    assert [item["title"] for item in response.json()["items"]] == ["second", "first"]


def test_create_sets_title_and_returns_camel_case_item(
    client: TestClient, user_a: dict[str, str]
) -> None:
    text = "  plan a relaxing week long trip through the mountains of northern Vietnam  "

    item = create(client, user_a, text)

    assert item["title"] == "plan a relaxing week long trip through the…"
    assert set(item) == {"id", "title", "createdAt"}


def test_other_user_gets_404_and_empty_list(
    client: TestClient, user_a: dict[str, str], user_b: dict[str, str]
) -> None:
    conversation_id = create(client, user_a, "private")["id"]

    get_response = client.get(f"/conversations/{conversation_id}", headers=user_b)
    send_response = client.post(
        f"/conversations/{conversation_id}/messages", json={"text": "hi"}, headers=user_b
    )
    list_response = client.get("/conversations", headers=user_b)

    assert get_response.status_code == 404
    assert get_response.headers["content-type"].startswith("application/problem+json")
    assert send_response.status_code == 404
    assert list_response.json() == {"items": []}
    assert client.get(f"/conversations/{conversation_id}", headers=user_a).status_code == 200


def test_unknown_conversation_is_404(client: TestClient, user_a: dict[str, str]) -> None:
    assert client.get(f"/conversations/{uuid4()}", headers=user_a).status_code == 404


def test_malformed_conversation_id_is_404(client: TestClient, user_a: dict[str, str]) -> None:
    get_response = client.get("/conversations/garbage", headers=user_a)
    send_response = client.post(
        "/conversations/garbage/messages", json={"text": "hi"}, headers=user_a
    )

    assert get_response.status_code == 404
    assert get_response.headers["content-type"].startswith("application/problem+json")
    assert send_response.status_code == 404


@pytest.mark.parametrize("text", ["", "   \n\t "])
def test_empty_text_is_422(client: TestClient, user_a: dict[str, str], text: str) -> None:
    conversation_id = create(client, user_a, "real")["id"]

    create_response = client.post("/conversations", json={"text": text}, headers=user_a)
    send_response = client.post(
        f"/conversations/{conversation_id}/messages", json={"text": text}, headers=user_a
    )

    assert create_response.status_code == 422
    assert send_response.status_code == 422


def test_new_conversation_has_no_messages(client: TestClient, user_a: dict[str, str]) -> None:
    item = create(client, user_a, "fresh")

    response = client.get(f"/conversations/{item['id']}", headers=user_a)

    assert response.json() == {**item, "messages": []}


@pytest.mark.parametrize(
    "action",
    [
        {"type": "cancel"},
        {"type": "approve"},
        {"type": "approve", "cardId": "c1", "flightId": "f1"},
        {"type": "approve", "cardId": "c1", "hotelId": "h1"},
        {"type": "approve", "flightId": "f1", "hotelId": "h1"},
        {"type": "approve", "cardId": "", "flightId": "f1", "hotelId": "h1"},
        {},
    ],
)
def test_an_unknown_action_or_an_approve_without_its_ids_is_422(
    client: TestClient, user_a: dict[str, str], action: dict[str, Any]
) -> None:
    conversation_id = create(client, user_a, "trip")["id"]

    response = client.post(
        f"/conversations/{conversation_id}/messages",
        json={"text": "Approve", "action": action},
        headers=user_a,
    )

    assert response.status_code == 422
    assert response.headers["content-type"].startswith("application/problem+json")
    assert detail_of(client, user_a, conversation_id)["messages"] == []


def test_the_approvals_route_is_gone(client: TestClient, user_a: dict[str, str]) -> None:
    conversation_id = create(client, user_a, "trip")["id"]

    response = client.post(
        f"/conversations/{conversation_id}/approvals",
        json={"approvalId": "x", "optionId": "f1"},
        headers=user_a,
    )

    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/problem+json")


def test_send_streams_tool_calls_tokens_pills_then_done_and_turn_is_readable(
    client: TestClient, user_a: dict[str, str]
) -> None:
    script_weather_answer()
    conversation_id = create(client, user_a, "weather in Tokyo")["id"]

    frames = parse_frames(send(client, user_a, conversation_id, "weather in Tokyo"))

    events = events_of(frames)
    assert events[0] == "tool_call"
    assert events[-2:] == ["pills", "done"]
    assert set(events) == {"tool_call", "token", "pills", "done"}
    assert frames[0][1] == {"kind": "retrieve", "name": "weather__forecast", "status": "started"}
    assert "".join(tokens_of(frames)) == ANSWER
    assert frames[-2][1] == {"items": PILLS}
    assert frames[-1] == ("done", {})
    detail = detail_of(client, user_a, conversation_id)
    assert detail["messages"] == [
        user_item("weather in Tokyo"),
        assistant_item(ANSWER, calls=[WEATHER_CALL], pills=PILLS),
    ]
    assert "pendingApprovalId" not in detail


def first_words_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if "First words" in record.getMessage()]


def test_an_answer_turn_logs_one_first_words_line(
    client: TestClient, user_a: dict[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    script_weather_answer()
    conversation_id = create(client, user_a, "weather in Tokyo")["id"]

    send(client, user_a, conversation_id, "weather in Tokyo")

    records = first_words_records(caplog)
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    assert records[0].name == "src.conversations.router"
    assert records[0].args is not None
    conversation, elapsed_ms = cast("tuple[UUID, int]", records[0].args)
    assert str(conversation) == conversation_id
    assert elapsed_ms >= 0


def test_an_off_topic_turn_logs_one_first_words_line(
    client: TestClient, user_a: dict[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    queue_turns(PROVIDER.queues, classification(verdict="off_topic"))
    conversation_id = create(client, user_a, "tell me a joke")["id"]

    send(client, user_a, conversation_id, "tell me a joke")

    records = first_words_records(caplog)
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    assert records[0].name == "src.conversations.router"
    assert records[0].args is not None
    _, elapsed_ms = cast("tuple[UUID, int]", records[0].args)
    assert elapsed_ms >= 0


def test_the_root_logger_keeps_its_default_level() -> None:
    assert main_module.app is not None
    assert logging.getLogger().level == logging.WARNING
    assert logging.getLogger("src").level == logging.INFO


def test_text_from_two_model_calls_is_one_bubble_live_and_reloaded(
    client: TestClient, user_a: dict[str, str]
) -> None:
    script_weather_answer(preamble="Let me check.")
    conversation_id = create(client, user_a, "weather in Tokyo")["id"]

    frames = parse_frames(send(client, user_a, conversation_id, "weather in Tokyo"))

    tokens = tokens_of(frames)
    expected = f"Let me check.\n\n{ANSWER}"
    assert tokens == ["Let me check.", "\n\n", ANSWER]
    assert "".join(tokens) == expected
    detail = detail_of(client, user_a, conversation_id)
    assert detail["messages"] == [
        user_item("weather in Tokyo"),
        assistant_item(expected, calls=[WEATHER_CALL], pills=PILLS),
    ]


GREETING = "Sure, let me look into that."
LATER_GREETING = "Of course, one moment."


def welcome_calls() -> int:
    return sum(WELCOME_PROMPT in prompt for prompt in PROMPTS)


def chat_summary_calls() -> int:
    return sum(SUMMARY_PROMPT in prompt for prompt in PROMPTS)


def test_a_travel_turn_streams_the_greeting_one_break_then_the_answer(
    client: TestClient, user_a: dict[str, str]
) -> None:
    PROVIDER.scripts["low"].append(AIMessage(GREETING))
    script_weather_answer()
    conversation_id = create(client, user_a, "weather in Tokyo")["id"]

    frames = parse_frames(send(client, user_a, conversation_id, "weather in Tokyo"))

    assert tokens_of(frames) == [GREETING, "\n\n", ANSWER]
    assert "notice" not in events_of(frames)


def test_a_plan_turn_streams_the_greeting_one_break_then_the_plan_text(
    client: TestClient, user_a: dict[str, str]
) -> None:
    PROVIDER.scripts["low"].append(AIMessage(GREETING))
    script_demo()
    conversation_id = create(client, user_a, "3 days in Tokyo from Singapore")["id"]

    frames = parse_frames(send(client, user_a, conversation_id, "3 days in Tokyo from Singapore"))

    tokens = tokens_of(frames)
    assert tokens[:2] == [GREETING, "\n\n"]
    assert tokens.count("\n\n") == 1
    assert "".join(tokens[2:]).startswith("Here is your 3-day plan for Tokyo")


def test_a_second_answer_turn_streams_no_greeting_and_its_only_low_tier_call_is_the_summary(
    client: TestClient, user_a: dict[str, str]
) -> None:
    PROVIDER.scripts["low"].append(AIMessage(GREETING))
    script_weather_answer()
    conversation_id, _ = run_turn(client, user_a, "weather in Tokyo")
    PROVIDER.model_calls.clear()
    PROMPTS.clear()
    PROVIDER.scripts["low"].append(AIMessage(LATER_GREETING))
    script_weather_answer()

    frames = parse_frames(send(client, user_a, conversation_id, "and tomorrow"))

    assert tokens_of(frames) == [ANSWER]
    assert PROVIDER.model_calls.count("low") == 1
    assert chat_summary_calls() == 1
    assert welcome_calls() == 0


def test_a_second_plan_turn_streams_no_greeting_and_no_break(
    client: TestClient, user_a: dict[str, str]
) -> None:
    script_demo()
    conversation_id, _ = run_turn(client, user_a, TRIP_TEXT)
    queue_turns(PROVIDER.queues, classification(route="plan", budget_usd=3000))
    PROVIDER.scripts["low"].append(AIMessage(LATER_GREETING))
    PROVIDER.scripts["medium"].append(AIMessage("Where should the extra money go?"))
    PROMPTS.clear()

    frames = parse_frames(send(client, user_a, conversation_id, "Raise the budget to $3000"))

    assert tokens_of(frames) == ["Where should the extra money go?"]
    assert welcome_calls() == 0


def test_the_first_turn_saves_the_greeting_in_state_and_not_on_the_reply(
    client: TestClient, user_a: dict[str, str]
) -> None:
    PROVIDER.scripts["low"].append(AIMessage(GREETING))
    script_weather_answer()

    conversation_id, _ = run_turn(client, user_a, "weather in Tokyo")

    values = stored_values(client, user_a, conversation_id)
    [reply] = [message for message in values["messages"] if isinstance(message, AIMessage)]
    assert values["greeting"] == GREETING
    assert "greeting" not in reply.additional_kwargs


def test_a_later_turn_keeps_the_greeting_saved_on_the_first_turn(
    client: TestClient, user_a: dict[str, str]
) -> None:
    PROVIDER.scripts["low"].append(AIMessage(GREETING))
    script_weather_answer()
    conversation_id, _ = run_turn(client, user_a, "weather in Tokyo")
    PROVIDER.scripts["low"].append(AIMessage(LATER_GREETING))
    script_weather_answer()

    send(client, user_a, conversation_id, "and tomorrow")

    assert stored_values(client, user_a, conversation_id)["greeting"] == GREETING


def test_a_first_turn_that_fails_after_the_greeting_still_saves_the_greeting(
    client: TestClient, user_a: dict[str, str]
) -> None:
    PROVIDER.scripts["low"].append(AIMessage(GREETING))
    PROVIDER.scripts["answer"].append(RuntimeError("answer down"))
    conversation_id = create(client, user_a, "weather in Tokyo")["id"]

    frames = parse_frames(send(client, user_a, conversation_id, "weather in Tokyo"))

    assert tokens_of(frames) == [GREETING]
    assert frames[-2] == ("notice", {"message": "The AI model is unavailable right now."})
    assert stored_values(client, user_a, conversation_id)["greeting"] == GREETING


def test_an_off_topic_first_turn_does_not_greet_and_neither_does_the_next_turn(
    client: TestClient, user_a: dict[str, str]
) -> None:
    queue_turns(
        PROVIDER.queues, classification(verdict="off_topic"), classification(verdict="travel")
    )
    PROVIDER.scripts["low"] += [AIMessage("Tokyo weather"), AIMessage(GREETING)]
    script_weather_answer()
    conversation_id, refused = run_turn(client, user_a, "tell me a joke")

    answered = parse_frames(send(client, user_a, conversation_id, "weather in Tokyo"))

    assert "".join(tokens_of(refused)) == REFUSAL
    assert tokens_of(answered) == [ANSWER]
    assert welcome_calls() == 0
    assert not stored_values(client, user_a, conversation_id).get("greeting")
    detail = detail_of(client, user_a, conversation_id)
    assert [message["text"] for message in detail["messages"]] == [
        "tell me a joke",
        REFUSAL,
        "weather in Tokyo",
        ANSWER,
    ]


def test_a_reopened_greeted_answer_turn_reads_as_its_streamed_tokens_in_one_reply(
    client: TestClient, user_a: dict[str, str]
) -> None:
    PROVIDER.scripts["low"].append(AIMessage(GREETING))
    script_weather_answer()
    conversation_id = create(client, user_a, "weather in Tokyo")["id"]

    frames = parse_frames(send(client, user_a, conversation_id, "weather in Tokyo"))

    streamed = "".join(tokens_of(frames))
    assert streamed == f"{GREETING}\n\n{ANSWER}"
    detail = detail_of(client, user_a, conversation_id)
    assert detail["messages"] == [
        user_item("weather in Tokyo"),
        assistant_item(streamed, calls=[WEATHER_CALL], pills=PILLS),
    ]


def test_a_reopened_greeted_plan_turn_reads_as_its_streamed_tokens_in_one_reply(
    client: TestClient, user_a: dict[str, str]
) -> None:
    PROVIDER.scripts["low"].append(AIMessage(GREETING))
    script_demo()
    conversation_id = create(client, user_a, "3 days in Tokyo from Singapore")["id"]

    frames = parse_frames(send(client, user_a, conversation_id, "3 days in Tokyo from Singapore"))

    streamed = "".join(tokens_of(frames))
    assert streamed.startswith(f"{GREETING}\n\n")
    detail = detail_of(client, user_a, conversation_id)
    [user, reply] = detail["messages"]
    assert user == user_item("3 days in Tokyo from Singapore")
    assert reply["text"] == streamed
    assert reply["planCard"] is not None


def test_the_state_greeting_opens_the_first_assistant_reply_only() -> None:
    messages = [
        HumanMessage("one"),
        AIMessage("Sunny.", id="m1"),
        HumanMessage("two"),
        AIMessage("Rainy.", id="m2"),
    ]

    items = build_messages(messages, [], [], greeting="Happy to help.")

    assert [item.text for item in items] == ["one", "Happy to help.\n\nSunny.", "two", "Rainy."]


@pytest.mark.parametrize("greeting", ["", "  \n"])
def test_a_blank_state_greeting_changes_no_reply(greeting: str) -> None:
    [item] = build_messages([AIMessage("Sunny.", id="m1")], [], [], greeting=greeting)

    assert item.text == "Sunny."


def test_a_state_greeting_with_no_reply_to_open_adds_no_message() -> None:
    items = build_messages([HumanMessage("one")], [], [], greeting="Happy to help.")

    assert [item.text for item in items] == ["one"]


def test_an_off_topic_turn_streams_the_refusal_with_no_greeting_and_no_break(
    client: TestClient, user_a: dict[str, str]
) -> None:
    PROVIDER.scripts["low"].append(AIMessage(GREETING))
    queue_turns(PROVIDER.queues, classification(verdict="off_topic"))
    conversation_id = create(client, user_a, "tell me a joke")["id"]

    frames = parse_frames(send(client, user_a, conversation_id, "tell me a joke"))

    tokens = tokens_of(frames)
    assert "".join(tokens) == REFUSAL
    assert GREETING not in tokens
    assert "\n\n" not in tokens


def test_a_failed_greeting_adds_no_break_and_no_notice(
    client: TestClient, user_a: dict[str, str]
) -> None:
    PROVIDER.scripts["low"].append(RuntimeError("greeting down"))
    script_weather_answer()
    conversation_id = create(client, user_a, "weather in Tokyo")["id"]

    frames = parse_frames(send(client, user_a, conversation_id, "weather in Tokyo"))

    assert tokens_of(frames) == [ANSWER]
    assert "notice" not in events_of(frames)
    detail = detail_of(client, user_a, conversation_id)
    assert [message["text"] for message in detail["messages"]] == ["weather in Tokyo", ANSWER]


def test_title_is_replaced_after_the_first_turn_only(
    client: TestClient, user_a: dict[str, str]
) -> None:
    PROVIDER.scripts["answer"] += [AIMessage("First."), AIMessage("Second.")]
    PROVIDER.scripts["low"] += [AIMessage("Hello.")]
    conversation_id = create(client, user_a, "weather in Tokyo please")["id"]

    send(client, user_a, conversation_id, "weather in Tokyo please")
    send(client, user_a, conversation_id, "and tomorrow")

    detail = detail_of(client, user_a, conversation_id)
    assert detail["title"] == TITLE
    assert PROVIDER.model_calls.count("low") == 2 + chat_summary_calls()
    assert chat_summary_calls() == 2
    listed = client.get("/conversations", headers=user_a).json()["items"]
    assert [item["title"] for item in listed] == [TITLE]


def test_second_turn_appends_to_the_thread(client: TestClient, user_a: dict[str, str]) -> None:
    PROVIDER.scripts["answer"] += [AIMessage("First."), AIMessage("Second.")]
    conversation_id = create(client, user_a, "one")["id"]

    for text in ("one", "two"):
        send(client, user_a, conversation_id, text)

    detail = detail_of(client, user_a, conversation_id)
    assert [message["text"] for message in detail["messages"]] == [
        "one",
        "First.",
        "two",
        "Second.",
    ]


def stored_values(
    client: TestClient, headers: dict[str, str], conversation_id: str
) -> dict[str, Any]:
    assert client.portal is not None
    graph: ChatGraph = app.state.graph
    config = thread_config(UUID(headers[USER_HEADER]), UUID(conversation_id))
    snapshot = client.portal.call(graph.aget_state, config)
    values: dict[str, Any] = snapshot.values
    return values


def test_a_turn_stores_the_callers_profile_in_state(
    client: TestClient, user_a: dict[str, str], user_b: dict[str, str]
) -> None:
    mine = make_profile(nationality="Vietnamese", home_city="Hanoi", language="Vietnamese")
    PROFILES[user_a[USER_HEADER]] = mine
    PROFILES[user_b[USER_HEADER]] = make_profile(nationality="French")
    script_weather_answer()
    conversation_id = create(client, user_a, "weather in Tokyo")["id"]

    send(client, user_a, conversation_id, "weather in Tokyo")

    assert stored_values(client, user_a, conversation_id)["profile"] == mine


def test_each_turn_reads_the_profile_again_so_a_cleared_field_is_gone(
    client: TestClient, user_a: dict[str, str]
) -> None:
    uid = user_a[USER_HEADER]
    PROFILES[uid] = make_profile(nationality="Vietnamese", home_city="Hanoi")
    PROVIDER.scripts["answer"] += [AIMessage("First."), AIMessage("Second."), AIMessage("Third.")]
    conversation_id = create(client, user_a, "one")["id"]

    send(client, user_a, conversation_id, "one")
    assert stored_values(client, user_a, conversation_id)["profile"] == PROFILES[uid]
    cleared = make_profile(language="Vietnamese")
    PROFILES[uid] = cleared
    send(client, user_a, conversation_id, "two")
    assert stored_values(client, user_a, conversation_id)["profile"] == cleared
    PROFILES.clear()
    send(client, user_a, conversation_id, "three")

    assert stored_values(client, user_a, conversation_id).get("profile") is None


def test_a_failing_profile_read_still_ends_with_pills_then_done(
    client: TestClient,
    user_a: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def failing_reader(request: Request) -> UserReader:
        async def read() -> Profile | None:
            raise RuntimeError("user service down")

        return read

    monkeypatch.setitem(app.dependency_overrides, get_user_reader, failing_reader)
    script_weather_answer()
    conversation_id = create(client, user_a, "weather in Tokyo")["id"]

    frames = parse_frames(send(client, user_a, conversation_id, "weather in Tokyo"))

    events = events_of(frames)
    assert events[-2:] == ["pills", "done"]
    assert "notice" not in events
    assert "".join(tokens_of(frames)) == ANSWER
    assert stored_values(client, user_a, conversation_id).get("profile") is None
    failures = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert any("profile" in record.getMessage() for record in failures)


def test_a_friends_nationality_stays_in_that_conversation_only(
    client: TestClient, user_a: dict[str, str]
) -> None:
    uid = user_a[USER_HEADER]
    PROFILES[uid] = make_profile(nationality="Vietnamese")
    PROVIDER.scripts["answer"] += [AIMessage("First."), AIMessage("Second."), AIMessage("Third.")]
    queue_turns(PROVIDER.queues, classification(nationality="French"), classification())
    first_id = create(client, user_a, "visa for my friend who is French")["id"]

    send(client, user_a, first_id, "visa for my friend who is French")
    assert stored_values(client, user_a, first_id)["chat_nationality"] == "French"
    send(client, user_a, first_id, "and the weather?")
    assert stored_values(client, user_a, first_id)["chat_nationality"] == "French"
    second_id = create(client, user_a, "visa for me")["id"]
    send(client, user_a, second_id, "visa for me")

    other = stored_values(client, user_a, second_id)
    assert other.get("chat_nationality") is None
    assert other["profile"] == make_profile(nationality="Vietnamese")


def test_without_a_model_key_the_turn_gets_a_notice_and_is_not_saved(
    client: TestClient, user_a: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    unconfigured = PlannerDeps(provider=None, settings=get_settings())
    monkeypatch.setattr(app.state, "planner", unconfigured)
    conversation_id = create(client, user_a, "hello")["id"]

    frames = parse_frames(send(client, user_a, conversation_id, "hello"))

    assert frames == [
        ("notice", {"message": "The AI model is not configured."}),
        ("done", {}),
    ]
    assert detail_of(client, user_a, conversation_id)["messages"] == []


def test_unexpected_failure_ends_with_a_notice_then_done(
    client: TestClient, user_a: dict[str, str]
) -> None:
    PROVIDER.queues["Classification"] = [RuntimeError("boom")]
    conversation_id = create(client, user_a, "weather in Tokyo")["id"]

    frames = parse_frames(send(client, user_a, conversation_id, "weather in Tokyo"))

    assert frames[-2] == ("notice", {"message": "The AI model is unavailable right now."})
    assert frames[-1] == ("done", {})


def test_model_connection_error_ends_with_a_notice_then_done(
    client: TestClient, user_a: dict[str, str]
) -> None:
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    PROVIDER.queues["Classification"] = [anthropic.APIConnectionError(request=request)]
    conversation_id = create(client, user_a, "weather in Tokyo")["id"]

    frames = parse_frames(send(client, user_a, conversation_id, "weather in Tokyo"))

    assert frames[-2] == ("notice", {"message": "The AI model is unavailable right now."})
    assert frames[-1] == ("done", {})


def test_a_plan_turn_streams_the_card_and_the_detail_rebuilds_it_with_pills(
    client: TestClient, user_a: dict[str, str]
) -> None:
    script_demo()
    conversation_id = create(client, user_a, "3 days in Tokyo from Singapore")["id"]

    frames = parse_frames(send(client, user_a, conversation_id, "3 days in Tokyo from Singapore"))

    events = events_of(frames)
    assert events[0] == "tool_call"
    assert events[-1] == "done"
    assert events.count("plan_card") == events.count("briefing") == events.count("pills") == 1
    assert events.index("plan_card") < events.index("briefing") < events.index("pills")
    card = frame_data(frames, "plan_card")
    briefing = frame_data(frames, "briefing")["briefing"]
    assert set(card) == CARD_KEYS
    assert card["status"] == "open"
    assert [option["id"] for option in card["flights"]] == ["f1", "f2", "f3"]
    assert card["flights"][0] == {
        "id": "f1",
        "summary": "Flight 1",
        "priceUsd": 401.0,
        "deepLink": "https://flight.example/f1",
        "legs": [],
        "location": None,
    }
    assert card["reviewPins"] == []
    assert [option["id"] for option in card["hotels"]] == ["h1", "h2", "h3"]
    assert card["picked"] == {"flightId": "f1", "hotelId": "h1"}
    assert [day["costUsd"] for day in card["days"]] == [90.0, 90.0, 90.0]
    assert card["days"][0]["weather"] == "12 to 20 °C, 30% chance of rain"
    assert card["budget"] == {
        "flightUsd": 401.0,
        "hotelUsd": 601.0,
        "dailyUsd": 270.0,
        "totalUsd": 1272.0,
        "budgetUsd": None,
        "overBudget": False,
    }
    assert frame_data(frames, "pills") == {"items": CARD_PILLS}
    text = "".join(tokens_of(frames))
    assert text.startswith("Here is your 3-day plan for Tokyo, and I hope you enjoy it!")
    detail = detail_of(client, user_a, conversation_id)
    calls = [
        {"name": "flights__search", "kind": "retrieve"},
        {"name": "hotels__search", "kind": "retrieve"},
        {"name": "weather__forecast", "kind": "retrieve"},
        {"name": "places__attractions", "kind": "retrieve"},
        {"name": "calculator", "kind": "calculate"},
        {"name": "geo__geocode", "kind": "retrieve"},
    ]
    assert detail["messages"] == [
        user_item("3 days in Tokyo from Singapore"),
        assistant_item(text, calls=calls, pills=CARD_PILLS, card={**card, "briefing": briefing}),
    ]


def test_approve_confirms_the_picks_and_the_old_card_reloads_as_approved(
    client: TestClient, user_a: dict[str, str]
) -> None:
    script_demo()
    conversation_id = create(client, user_a, "3 days in Tokyo from Singapore")["id"]
    first = parse_frames(send(client, user_a, conversation_id, "3 days in Tokyo from Singapore"))
    card = frame_data(first, "plan_card")
    action = {"type": "approve", "cardId": card["id"], "flightId": "f2", "hotelId": "h3"}

    frames = parse_frames(send(client, user_a, conversation_id, "Approve", action))

    assert events_of(frames) == ["token", "pills", "done"]
    text = "".join(tokens_of(frames))
    assert "https://flight.example/f2" in text
    assert "https://hotel.example/h3" in text
    assert frames[1][1] == {"items": PILLS}
    detail = detail_of(client, user_a, conversation_id)
    first_turn, approve_click, confirmation = detail["messages"][1:]
    assert first_turn["planCard"]["id"] == card["id"]
    assert first_turn["planCard"]["status"] == "approved"
    assert first_turn["planCard"]["picked"] == {"flightId": "f2", "hotelId": "h3"}
    assert first_turn["pills"] == []
    assert approve_click == user_item("Approve")
    assert confirmation["planCard"] is None
    assert confirmation["text"] == text
    assert confirmation["pills"] == PILLS


def test_reject_needs_no_ids_and_asks_what_to_change(
    client: TestClient, user_a: dict[str, str]
) -> None:
    PROVIDER.scripts["low"][:] = [AIMessage(GREETING)]
    PROVIDER.scripts["medium"].append(AIMessage("What would you like to change?"))
    conversation_id = create(client, user_a, "trip")["id"]

    frames = parse_frames(send(client, user_a, conversation_id, "Reject", {"type": "reject"}))

    assert tokens_of(frames) == [GREETING, "\n\n", "What would you like to change?"]
    assert events_of(frames)[-2:] == ["pills", "done"]
    detail = detail_of(client, user_a, conversation_id)
    assert [message["text"] for message in detail["messages"]] == [
        "Reject",
        f"{GREETING}\n\nWhat would you like to change?",
    ]


def test_a_budget_change_streams_the_question_about_where_the_money_goes(
    client: TestClient, user_a: dict[str, str]
) -> None:
    script_demo()
    conversation_id = create(client, user_a, "3 days in Tokyo from Singapore")["id"]
    send(client, user_a, conversation_id, "3 days in Tokyo from Singapore")
    queue_turns(PROVIDER.queues, classification(route="plan", budget_usd=3000))
    PROVIDER.scripts["medium"].append(AIMessage("Where should the extra money go?"))

    frames = parse_frames(send(client, user_a, conversation_id, "Raise the budget to $3000"))

    assert "".join(tokens_of(frames)) == "Where should the extra money go?"
    assert "plan_card" not in events_of(frames)


def test_an_approve_with_no_plan_gets_the_note_and_no_card(
    client: TestClient, user_a: dict[str, str]
) -> None:
    PROVIDER.scripts["low"][:] = [AIMessage(GREETING)]
    conversation_id = create(client, user_a, "trip")["id"]
    action = {"type": "approve", "cardId": "ghost", "flightId": "f1", "hotelId": "h1"}

    frames = parse_frames(send(client, user_a, conversation_id, "Approve", action))

    assert "plan_card" not in events_of(frames)
    tokens = tokens_of(frames)
    assert tokens[:2] == [GREETING, "\n\n"]
    assert "".join(tokens[2:]).startswith("There is no plan to approve yet.")


def airport(code: str, name: str) -> dict[str, Any]:
    return {"code": code, "name": name, "lat": None, "lon": None}


def test_the_event_and_the_detail_carry_legs_location_stops_and_review_pins(
    client: TestClient, user_a: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    flights = json.loads(FLIGHTS)
    flights[0]["legs"] = [
        {
            "from": airport("SIN", "Changi Airport"),
            "to": airport("HND", "Haneda Airport"),
            "departs": "2026-11-10 08:00",
            "arrives": "2026-11-10 16:00",
        }
    ]
    hotels = json.loads(HOTELS)
    hotels[0]["location"] = {"lat": 35.6, "lon": 139.7}
    monkeypatch.setitem(globals(), "FLIGHTS", json.dumps(flights))
    monkeypatch.setitem(globals(), "HOTELS", json.dumps(hotels))
    monkeypatch.setitem(GEO_POINTS, "Changi Airport", (1.36, 103.99))
    monkeypatch.setitem(GEO_POINTS, "Haneda Airport", (35.55, 139.78))
    monkeypatch.setitem(GEO_POINTS, "Senso-ji, Tokyo", (35.71, 139.79))
    script_demo()
    days = [
        itinerary_module.DayDraft(date="", activities=["Senso-ji"], stops=["senso-ji", "Ghost"])
    ] * 3
    PROVIDER.queues["ItineraryDraft"] = [itinerary_module.ItineraryDraft(days=days)]
    conversation_id = create(client, user_a, "3 days in Tokyo from Singapore")["id"]

    frames = parse_frames(send(client, user_a, conversation_id, "3 days in Tokyo from Singapore"))

    card = next(data for event, data in frames if event == "plan_card")
    assert set(card) == CARD_KEYS
    [leg] = card["flights"][0]["legs"]
    assert leg["from"] == {"code": "SIN", "name": "Changi Airport", "lat": 1.36, "lon": 103.99}
    assert leg["to"] == {"code": "HND", "name": "Haneda Airport", "lat": 35.55, "lon": 139.78}
    assert card["flights"][1]["legs"] == []
    assert card["hotels"][0]["location"] == {"lat": 35.6, "lon": 139.7}
    assert card["hotels"][1]["location"] is None
    assert [day["stops"] for day in card["days"]] == [
        [{"name": "Senso-ji", "lat": 35.71, "lon": 139.79}]
    ] * 3
    assert card["reviewPins"] == []
    detail = detail_of(client, user_a, conversation_id)
    briefing = frame_data(frames, "briefing")["briefing"]
    assert detail["messages"][1]["planCard"] == {**card, "briefing": briefing}
    used = [call["name"] for call in detail["messages"][1]["toolCalls"]]
    assert "geo__geocode" in used


def sprint_1_card() -> dict[str, Any]:
    return {
        "messageId": "m1",
        "id": "c1",
        "status": "open",
        "flights": [
            {"id": "f1", "summary": "Flight 1", "priceUsd": 1.0, "deepLink": "https://x.example"}
        ],
        "hotels": [],
        "picked": {"flightId": "f1", "hotelId": ""},
        "days": [{"date": "2026-11-10", "activities": ["Walk"], "weather": "mild", "costUsd": 9}],
        "budget": {
            "flightUsd": 1.0,
            "hotelUsd": 0.0,
            "dailyUsd": 9.0,
            "totalUsd": 10.0,
            "budgetUsd": None,
            "overBudget": False,
        },
    }


def test_a_card_saved_in_sprint_1_still_validates_with_empty_map_fields() -> None:
    saved = {key: value for key, value in sprint_1_card().items() if key != "messageId"}

    item = PlanCardItem.model_validate(saved).model_dump(by_alias=True)

    assert item["flights"][0]["legs"] == []
    assert item["flights"][0]["location"] is None
    assert item["days"][0]["stops"] == []
    assert item["reviewPins"] == []


def test_the_detail_of_a_conversation_whose_card_has_no_review_pins_still_builds() -> None:
    card = cast("PlanCard", sprint_1_card())
    assert "reviewPins" not in card

    [item] = build_messages([AIMessage("Here is your plan.", id="m1")], [card], [])

    assert item.plan_card is not None
    assert item.plan_card.review_pins == []
    assert item.plan_card.days[0].stops == []


def test_a_message_saved_before_sources_existed_builds_with_none() -> None:
    [item] = build_messages([AIMessage("Hello.", id="m1")], [], [])

    assert item.sources == []


def test_the_detail_of_a_message_carries_the_sources_saved_on_it() -> None:
    saved = [{"subject": "Hotel Gracery", "links": GRACERY_LINKS}]
    message = AIMessage("Guests like it.", id="m1", additional_kwargs={"sources": saved})

    [item] = build_messages([message], [], [])

    assert item.model_dump(by_alias=True)["sources"] == saved


def script_review_answer(
    *requests: str, fetch_url: str = "https://reviews.example/gracery"
) -> None:
    subjects = requests or ("Hotel Gracery Tokyo reviews",)
    for request in subjects:
        PROVIDER.scripts["answer"].append(call_reply("search_agent", {"request": request}))
        PROVIDER.scripts["search"] += [
            call_reply("search__web", {"query": request}),
            AIMessage("Guests like it."),
        ]
    fetch = {"url": fetch_url}
    PROVIDER.scripts["answer"].append(AIMessage(REVIEW_ANSWER))
    PROVIDER.scripts["fetch"] += [call_reply("fetch__page", fetch), AIMessage("Quiet rooms.")]
    PROVIDER.queues["Classification"] = [Classification(verdict="travel", route="answer")]


def test_a_review_turn_streams_sources_saves_them_and_makes_no_pin_call_without_a_card(
    client: TestClient, user_a: dict[str, str]
) -> None:
    script_review_answer()
    PROVIDER.queues["PinNames"] = [
        PinNames(items=[PinName(name="Ichiran", kind="restaurant")]),
        PinNames(items=[]),
    ]
    text = "What do people say about Hotel Gracery?"
    conversation_id = create(client, user_a, text)["id"]

    frames = parse_frames(send(client, user_a, conversation_id, text))

    events = events_of(frames)
    used = [data["name"] for event, data in frames if event == "tool_call"]
    assert {"search__web", "fetch__page"} <= set(used)
    assert "map_pins" not in events
    assert events[-2:] == ["pills", "done"]
    items = [{"subject": "Hotel Gracery Tokyo reviews", "links": GRACERY_LINKS}]
    assert [data for event, data in frames if event == "sources"] == [{"items": items}]
    assert "".join(tokens_of(frames)) == REVIEW_ANSWER
    assert len(PROVIDER.queues["PinNames"]) == 2
    detail = detail_of(client, user_a, conversation_id)
    assert detail["messages"][-1]["sources"] == items
    assert detail["messages"][-1]["text"] == REVIEW_ANSWER


def test_a_review_turn_after_a_plan_pins_found_places_on_the_latest_card(
    client: TestClient, user_a: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(GEO_POINTS, "Ichiran, Tokyo", (35.69, 139.7))
    script_demo()
    conversation_id = create(client, user_a, "3 days in Tokyo from Singapore")["id"]
    first = parse_frames(send(client, user_a, conversation_id, "3 days in Tokyo from Singapore"))
    card = next(data for event, data in first if event == "plan_card")
    script_review_answer()
    PROVIDER.queues["PinNames"] = [
        PinNames(
            items=[
                PinName(name="Ichiran", kind="restaurant"),
                PinName(name="Nowhere Cafe", kind="restaurant"),
            ]
        )
    ]

    frames = parse_frames(send(client, user_a, conversation_id, "Any reviews for Hotel Gracery?"))

    events = events_of(frames)
    assert events.index("sources") < events.index("map_pins")
    pin = {"name": "Ichiran", "kind": "restaurant", "lat": 35.69, "lon": 139.7}
    assert [data for event, data in frames if event == "map_pins"] == [
        {"cardId": card["id"], "pins": [pin]}
    ]
    detail = detail_of(client, user_a, conversation_id)
    assert detail["messages"][1]["planCard"]["reviewPins"] == [pin]
    review = detail["messages"][3]
    items = [{"subject": "Hotel Gracery Tokyo reviews", "links": GRACERY_LINKS}]
    assert review["sources"] == items
    assert {"name": "geo__geocode", "kind": "retrieve"} in review["toolCalls"]


def test_a_hit_url_with_an_ampersand_is_fetched_unescaped_and_listed_first(
    client: TestClient, user_a: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "https://example.com/r?id=1&lang=en"
    other = {"title": "Other", "url": "https://other.example/x", "snippet": "."}
    page = {"title": "Reviews", "url": url, "snippet": "."}
    monkeypatch.setitem(globals(), "SEARCH_HITS", [other, page])
    fetched.clear()
    script_review_answer(fetch_url=url.replace("&", "&amp;"))
    conversation_id = create(client, user_a, "Reviews please")["id"]

    frames = parse_frames(send(client, user_a, conversation_id, "Reviews please"))

    assert fetched == [url]
    [sourced] = [data for event, data in frames if event == "sources"]
    assert [link["url"] for link in sourced["items"][0]["links"]] == [url, other["url"]]


def test_a_url_that_search_did_not_return_is_refused_and_never_fetched(
    client: TestClient, user_a: dict[str, str]
) -> None:
    fetched.clear()
    script_review_answer(fetch_url="https://evil.example/steer")
    conversation_id = create(client, user_a, "Reviews please")["id"]

    frames = parse_frames(send(client, user_a, conversation_id, "Reviews please"))

    assert fetched == []
    assert "fetch__page" not in [d["name"] for e, d in frames if e == "tool_call"]
    [sourced] = [data for event, data in frames if event == "sources"]
    assert sourced["items"][0]["links"] == GRACERY_LINKS
    detail = detail_of(client, user_a, conversation_id)
    names = [call["name"] for call in detail["messages"][-1]["toolCalls"]]
    assert "fetch__page" not in names
    assert "search__web" in names


def test_the_answer_runs_the_search_agent_at_most_twice_per_turn(
    client: TestClient, user_a: dict[str, str]
) -> None:
    script_review_answer("Hotel A Tokyo", "Ramen B Tokyo")
    PROVIDER.scripts["answer"].insert(2, call_reply("search_agent", {"request": "Cafe C Tokyo"}))
    conversation_id = create(client, user_a, "Reviews please")["id"]

    frames = parse_frames(send(client, user_a, conversation_id, "Reviews please"))

    assert "notice" not in events_of(frames)
    [sourced] = [data for event, data in frames if event == "sources"]
    assert [item["subject"] for item in sourced["items"]] == ["Hotel A Tokyo", "Ramen B Tokyo"]
    assert PROVIDER.scripts["search"] == []


def test_a_search_with_no_fetch_makes_the_code_fetch_the_top_three_hits(
    client: TestClient, user_a: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    hits = [
        {"title": f"Hit {n}", "url": f"https://reviews.example/{n}", "snippet": "."}
        for n in range(1, 5)
    ]
    monkeypatch.setitem(globals(), "SEARCH_HITS", hits)
    fetched.clear()
    script_review_answer(fetch_url="https://reviews.example/2")
    conversation_id = create(client, user_a, "Reviews please")["id"]

    frames = parse_frames(send(client, user_a, conversation_id, "Reviews please"))

    assert fetched == ["https://reviews.example/2"]
    used = [data["name"] for event, data in frames if event == "tool_call"]
    assert {"search__web", "fetch__page"} <= set(used)
    assert "".join(tokens_of(frames)) == REVIEW_ANSWER
    [sourced] = [data for event, data in frames if event == "sources"]
    assert sourced["items"][0]["links"][0]["url"] == "https://reviews.example/2"
    [request] = PROVIDER.fetch_requests
    assert "report what reviewers say about Hotel Gracery Tokyo reviews" in request
    positions = [request.index(hit_item["url"]) for hit_item in hits[:3]]
    assert positions == sorted(positions)
    assert hits[3]["url"] not in request


def test_a_model_made_fetch_in_the_search_round_means_no_automatic_fetch(
    client: TestClient, user_a: dict[str, str]
) -> None:
    fetched.clear()
    url = "https://reviews.example/gracery"
    both = AIMessage(
        content="",
        tool_calls=[
            {"name": "search_agent", "args": {"request": "Hotel Gracery"}, "id": "c-search"},
            {"name": "fetch_agent", "args": {"request": url}, "id": "c-fetch"},
        ],
    )
    PROVIDER.scripts["answer"] += [both, AIMessage(REVIEW_ANSWER)]
    PROVIDER.scripts["search"] += [call_reply("search__web", {"query": "g"}), AIMessage("Ok.")]
    PROVIDER.scripts["fetch"] += [call_reply("fetch__page", {"url": url}), AIMessage("Quiet.")]
    PROVIDER.queues["Classification"] = [Classification(verdict="travel", route="answer")]
    conversation_id = create(client, user_a, "Reviews please")["id"]

    frames = parse_frames(send(client, user_a, conversation_id, "Reviews please"))

    assert fetched == [url]
    assert PROVIDER.scripts["fetch"] == []
    assert "".join(tokens_of(frames)) == REVIEW_ANSWER


def test_a_search_without_hits_makes_no_automatic_fetch(
    client: TestClient, user_a: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(globals(), "SEARCH_HITS", [])
    fetched.clear()
    script_review_answer()
    conversation_id = create(client, user_a, "Reviews please")["id"]

    frames = parse_frames(send(client, user_a, conversation_id, "Reviews please"))

    assert fetched == []
    assert len(PROVIDER.scripts["fetch"]) == 2
    assert "notice" not in events_of(frames)
    assert "".join(tokens_of(frames)) == REVIEW_ANSWER


def test_without_a_fetch_agent_a_search_is_answered_with_no_fetch_attempt(
    client: TestClient, user_a: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delitem(app.state.planner.agents, "fetch")
    fetched.clear()
    script_review_answer()
    PROVIDER.scripts["fetch"].clear()
    conversation_id = create(client, user_a, "Reviews please")["id"]

    frames = parse_frames(send(client, user_a, conversation_id, "Reviews please"))

    assert fetched == []
    assert PROVIDER.fetch_requests == []
    assert "notice" not in events_of(frames)
    used = [data["name"] for event, data in frames if event == "tool_call"]
    assert "search__web" in used
    assert "fetch__page" not in used
    assert "".join(tokens_of(frames)) == REVIEW_ANSWER


def test_a_third_model_made_fetch_is_refused_and_no_automatic_fetch_fires(
    client: TestClient, user_a: dict[str, str]
) -> None:
    fetched.clear()
    url = "https://reviews.example/gracery"
    first_round = AIMessage(
        content="",
        tool_calls=[
            {"name": "search_agent", "args": {"request": "Hotel Gracery"}, "id": "c-search"},
            {"name": "fetch_agent", "args": {"request": url}, "id": "c-fetch-1"},
        ],
    )
    PROVIDER.scripts["answer"] += [
        first_round,
        call_reply("fetch_agent", {"request": url}),
        call_reply("fetch_agent", {"request": url}),
        AIMessage(REVIEW_ANSWER),
    ]
    PROVIDER.scripts["search"] += [call_reply("search__web", {"query": "g"}), AIMessage("Ok.")]
    for _ in range(2):
        PROVIDER.scripts["fetch"] += [call_reply("fetch__page", {"url": url}), AIMessage("Quiet.")]
    PROVIDER.queues["Classification"] = [Classification(verdict="travel", route="answer")]
    conversation_id = create(client, user_a, "Reviews please")["id"]

    frames = parse_frames(send(client, user_a, conversation_id, "Reviews please"))

    assert fetched == [url, url]
    assert len(PROVIDER.fetch_requests) == 2
    assert PROVIDER.scripts["fetch"] == []
    assert PROVIDER.scripts["answer"] == []
    assert "notice" not in events_of(frames)
    assert "".join(tokens_of(frames)) == REVIEW_ANSWER


EXPORT_ANSWER = "Your file is ready."
CSV_HEADER = "Section,Date,Item,Details,Weather,Cost in USD"


def script_export(fmt: str) -> None:
    PROVIDER.queues["Classification"] = [Classification(verdict="travel", route="answer")]
    PROVIDER.scripts["answer"] += [
        call_reply("artifact_agent", {"request": fmt}),
        AIMessage(EXPORT_ANSWER),
    ]
    PROVIDER.scripts["artifact"] += [
        call_reply("artifact__export", {"format": fmt}),
        AIMessage("Done."),
    ]


def plan_and_export(
    client: TestClient, headers: dict[str, str], fmt: str = "csv"
) -> tuple[str, list[tuple[str, Any]]]:
    script_demo()
    conversation_id = create(client, headers, "3 days in Tokyo from Singapore")["id"]
    send(client, headers, conversation_id, "3 days in Tokyo from Singapore")
    script_export(fmt)
    frames = parse_frames(send(client, headers, conversation_id, "Send me the plan as a file"))
    return conversation_id, frames


def artifact_of(frames: list[tuple[str, Any]]) -> dict[str, Any]:
    [artifact] = [data for event, data in frames if event == "artifact"]
    return cast("dict[str, Any]", artifact)


def download(
    client: TestClient, headers: dict[str, str], conversation_id: str, artifact: dict[str, Any]
) -> Any:
    return client.get(f"/conversations/{conversation_id}/exports/{artifact['id']}", headers=headers)


def test_an_export_turn_streams_the_artifact_and_the_detail_carries_it(
    client: TestClient, user_a: dict[str, str]
) -> None:
    conversation_id, frames = plan_and_export(client, user_a)

    artifact = artifact_of(frames)
    assert set(artifact) == {"id", "format", "fileName", "url", "draft"}
    assert artifact["format"] == "csv"
    assert artifact["fileName"] == "tokyo-plan-draft.csv"
    assert artifact["draft"] is True
    assert artifact["url"] == f"/api/conversations/{conversation_id}/exports/{artifact['id']}"
    assert events_of(frames)[-2:] == ["pills", "done"]
    assert "".join(tokens_of(frames)) == EXPORT_ANSWER
    assert artifact["url"] not in "".join(tokens_of(frames))
    detail = detail_of(client, user_a, conversation_id)
    assert detail["messages"][-1]["artifacts"] == [artifact]
    assert detail["messages"][1]["artifacts"] == []
    assert {"name": "artifact__export", "kind": "retrieve"} in detail["messages"][-1]["toolCalls"]


def test_the_owner_downloads_the_file_with_the_safe_headers(
    client: TestClient, user_a: dict[str, str]
) -> None:
    conversation_id, frames = plan_and_export(client, user_a)
    artifact = artifact_of(frames)

    response = download(client, user_a, conversation_id, artifact)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert response.headers["content-disposition"] == 'attachment; filename="tokyo-plan-draft.csv"'
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "private, no-store"
    body = response.content.decode("utf-8-sig")
    assert response.content.startswith(b"\xef\xbb\xbf")
    assert body.splitlines()[0] == CSV_HEADER
    assert "Draft — not approved" in body


def test_another_users_export_is_a_404(
    client: TestClient, user_a: dict[str, str], user_b: dict[str, str]
) -> None:
    conversation_id, frames = plan_and_export(client, user_a)
    artifact = artifact_of(frames)

    response = download(client, user_b, conversation_id, artifact)

    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/problem+json")
    assert "attachment" not in response.headers.get("content-disposition", "")


def test_an_unknown_malformed_or_foreign_export_is_a_404(
    client: TestClient, user_a: dict[str, str]
) -> None:
    conversation_id, frames = plan_and_export(client, user_a)
    artifact = artifact_of(frames)
    other_id = create(client, user_a, "another chat")["id"]

    for path in (
        f"/conversations/{conversation_id}/exports/{uuid4()}",
        f"/conversations/{conversation_id}/exports/garbage",
        f"/conversations/{other_id}/exports/{artifact['id']}",
        f"/conversations/{uuid4()}/exports/{artifact['id']}",
    ):
        response = client.get(path, headers=user_a)
        assert response.status_code == 404
        assert response.headers["content-type"].startswith("application/problem+json")


def test_an_export_without_a_plan_card_makes_no_file(
    client: TestClient, user_a: dict[str, str]
) -> None:
    script_export("csv")
    conversation_id = create(client, user_a, "Send me the plan")["id"]

    frames = parse_frames(send(client, user_a, conversation_id, "Send me the plan"))

    assert "artifact" not in events_of(frames)
    detail = detail_of(client, user_a, conversation_id)
    assert detail["messages"][-1]["artifacts"] == []


def test_an_approved_plan_exports_a_final_file(client: TestClient, user_a: dict[str, str]) -> None:
    script_demo()
    conversation_id = create(client, user_a, "3 days in Tokyo from Singapore")["id"]
    first = parse_frames(send(client, user_a, conversation_id, "3 days in Tokyo from Singapore"))
    card = next(data for event, data in first if event == "plan_card")
    action = {"type": "approve", "cardId": card["id"], "flightId": "f2", "hotelId": "h3"}
    send(client, user_a, conversation_id, "Approve", action)
    script_export("excel")

    frames = parse_frames(send(client, user_a, conversation_id, "Export it to excel"))

    artifact = artifact_of(frames)
    assert artifact["format"] == "xlsx"
    assert artifact["fileName"] == "tokyo-plan.xlsx"
    assert artifact["draft"] is False
    response = download(client, user_a, conversation_id, artifact)
    assert response.status_code == 200
    assert response.content.startswith(b"PK")


def test_a_message_saved_before_exports_existed_builds_with_none() -> None:
    [item] = build_messages([AIMessage("Hello.", id="m1")], [], [])

    assert item.artifacts == []


def test_the_detail_of_a_message_carries_the_artifacts_saved_on_it() -> None:
    saved = [
        {
            "id": str(uuid4()),
            "format": "docx",
            "fileName": "tokyo-plan.docx",
            "url": "/api/conversations/c/exports/e",
            "draft": False,
        }
    ]
    message = AIMessage("Ready.", id="m1", additional_kwargs={"artifacts": saved})

    [item] = build_messages([message], [], [])

    assert item.model_dump(by_alias=True)["artifacts"] == saved


TIER_DELAYS = {"low": 0.05, "medium": 0.2, "high": 0.5}
TRIP_TEXT = "3 days in Tokyo from Singapore"
MESSAGES = {
    "travel": "weather in Tokyo",
    "plan": TRIP_TEXT,
    "off_topic": "tell me a joke",
}


def script_kind(kind: str, greeted: bool) -> None:
    PROVIDER.reset()
    if greeted:
        PROVIDER.scripts["low"].append(AIMessage(GREETING))
    if kind == "off_topic":
        queue_turns(PROVIDER.queues, classification(verdict="off_topic"))
    elif kind == "plan":
        script_demo()
    else:
        script_weather_answer()
        queue_turns(PROVIDER.queues, classification(verdict="travel"))


def run_turn(
    client: TestClient, headers: dict[str, str], text: str
) -> tuple[str, list[tuple[str, Any]]]:
    conversation_id = create(client, headers, text)["id"]
    return conversation_id, parse_frames(send(client, headers, conversation_id, text))


def first_words_ms(caplog: pytest.LogCaptureFixture) -> int:
    [record] = first_words_records(caplog)
    assert record.args is not None
    _, elapsed_ms = cast("tuple[UUID, int]", record.args)
    return elapsed_ms


def timed_first_words(
    client: TestClient, headers: dict[str, str], caplog: pytest.LogCaptureFixture, text: str
) -> int:
    conversation_id = create(client, headers, text)["id"]
    caplog.clear()
    send(client, headers, conversation_id, text)
    return first_words_ms(caplog)


def graph_with_classify_tier(tier: Tier) -> Any:
    planner = app.state.planner
    settings = planner.settings.model_copy(update={"classify_tier": tier})
    return build_graph(app.state.graph.checkpointer, replace(planner, settings=settings))


def test_e2e_3_approving_a_plan_does_not_greet_again(
    client: TestClient, user_a: dict[str, str]
) -> None:
    script_demo()
    conversation_id, first = run_turn(client, user_a, TRIP_TEXT)
    card = next(data for event, data in first if event == "plan_card")
    PROVIDER.scripts["low"].append(AIMessage(LATER_GREETING))
    PROMPTS.clear()
    action = {"type": "approve", "cardId": card["id"], "flightId": "f2", "hotelId": "h3"}

    frames = parse_frames(send(client, user_a, conversation_id, "Approve", action))

    tokens = tokens_of(frames)
    assert LATER_GREETING not in tokens
    assert "\n\n" not in tokens
    assert "https://flight.example/f2" in "".join(tokens)
    assert welcome_calls() == 0
    assert "notice" not in events_of(frames)


def test_e2e_4_rejecting_a_plan_does_not_greet_again(
    client: TestClient, user_a: dict[str, str]
) -> None:
    script_demo()
    conversation_id, _ = run_turn(client, user_a, TRIP_TEXT)
    PROVIDER.scripts["low"].append(AIMessage(LATER_GREETING))
    PROVIDER.scripts["medium"].append(AIMessage("What would you like to change?"))
    PROMPTS.clear()

    frames = parse_frames(send(client, user_a, conversation_id, "Reject", {"type": "reject"}))

    assert tokens_of(frames) == ["What would you like to change?"]
    assert welcome_calls() == 0
    assert "notice" not in events_of(frames)


@pytest.mark.parametrize("kind", ["travel", "off_topic"])
def test_e2e_6_classify_asks_the_medium_tier_model_by_default(
    client: TestClient, user_a: dict[str, str], kind: str
) -> None:
    script_kind(kind, greeted=False)

    run_turn(client, user_a, MESSAGES[kind])

    assert get_settings().classify_tier == "medium"
    assert PROVIDER.model_calls[0] == "medium"
    assert "high" not in PROVIDER.model_calls


@pytest.mark.parametrize("kind", ["travel", "plan", "off_topic"])
def test_e2e_7_first_words_arrive_sooner_than_today(
    client: TestClient,
    user_a: dict[str, str],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    text = MESSAGES[kind]
    with monkeypatch.context() as today_path:
        today_path.setattr(app.state, "graph", graph_with_classify_tier("high"))
        script_kind(kind, greeted=False)
        PROVIDER.delays.update(TIER_DELAYS)
        before = timed_first_words(client, user_a, caplog, text)
    script_kind(kind, greeted=True)
    PROVIDER.delays.update(TIER_DELAYS)

    after = timed_first_words(client, user_a, caplog, text)

    assert after < before


def test_e2e_8_a_reopened_conversation_shows_the_greeting_before_the_first_reply_only(
    client: TestClient, user_a: dict[str, str]
) -> None:
    script_demo()
    PROVIDER.scripts["low"].append(AIMessage("Happy to plan that."))
    conversation_id, plan_frames = run_turn(client, user_a, TRIP_TEXT)
    PROVIDER.scripts["low"].append(AIMessage(LATER_GREETING))
    script_weather_answer()
    queue_turns(PROVIDER.queues, classification())
    answer_frames = parse_frames(send(client, user_a, conversation_id, "weather in Tokyo"))

    streamed_plan = "".join(tokens_of(plan_frames))
    assert streamed_plan.startswith("Happy to plan that.\n\n")
    assert tokens_of(answer_frames) == [ANSWER]
    detail = detail_of(client, user_a, conversation_id)
    texts = [message["text"] for message in detail["messages"]]
    assert texts == [TRIP_TEXT, streamed_plan, "weather in Tokyo", ANSWER]


def test_e2e_9_each_kind_of_message_lands_on_the_same_path_as_today(
    client: TestClient, user_a: dict[str, str]
) -> None:
    script_kind("off_topic", greeted=False)
    _, refused = run_turn(client, user_a, MESSAGES["off_topic"])
    script_kind("travel", greeted=False)
    _, answered = run_turn(client, user_a, MESSAGES["travel"])
    script_kind("plan", greeted=False)
    _, planned = run_turn(client, user_a, MESSAGES["plan"])

    assert "".join(tokens_of(refused)) == REFUSAL
    assert "plan_card" not in events_of(refused)
    assert tokens_of(answered) == [ANSWER]
    assert "plan_card" not in events_of(answered)
    assert "tool_call" in events_of(answered)
    assert "plan_card" in events_of(planned)


def test_e2e_11_only_the_first_turn_makes_the_greeting_call_and_later_turns_make_none(
    client: TestClient, user_a: dict[str, str]
) -> None:
    PROVIDER.scripts["low"].append(AIMessage(GREETING))
    script_weather_answer()
    conversation_id, _ = run_turn(client, user_a, "weather in Tokyo")
    assert welcome_calls() == 1
    PROVIDER.model_calls.clear()
    PROVIDER.scripts["low"].append(AIMessage(LATER_GREETING))
    script_weather_answer()

    send(client, user_a, conversation_id, "and tomorrow")

    assert PROVIDER.model_calls.count("low") == 1
    assert chat_summary_calls() == 2
    assert len(PROVIDER.scripts["low"]) == 1
    PROVIDER.model_calls.clear()
    queue_turns(PROVIDER.queues, classification(verdict="off_topic"))

    send(client, user_a, conversation_id, "tell me a joke")

    assert PROVIDER.model_calls.count("low") == 0
    assert chat_summary_calls() == 2
    assert len(PROVIDER.scripts["low"]) == 1
    assert welcome_calls() == 1


def test_e2e_12_no_words_appear_before_classify_has_finished(
    client: TestClient, user_a: dict[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    script_kind("travel", greeted=True)
    PROVIDER.delays["medium"] = 0.3
    conversation_id = create(client, user_a, MESSAGES["travel"])["id"]
    caplog.clear()

    frames = parse_frames(send(client, user_a, conversation_id, MESSAGES["travel"]))

    assert tokens_of(frames) == [GREETING, "\n\n", ANSWER]
    elapsed_ms = first_words_ms(caplog)
    assert elapsed_ms >= 290
    assert elapsed_ms < 800


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("travel", {"low": 3, "medium": 3}),
        ("plan", {"low": 4, "medium": 4}),
    ],
)
def test_e2e_13_every_other_step_keeps_its_model_tier(
    client: TestClient, user_a: dict[str, str], kind: str, expected: dict[str, int]
) -> None:
    script_kind(kind, greeted=True)

    run_turn(client, user_a, MESSAGES[kind])

    settings = get_settings()
    assert (settings.answer_tier, settings.title_tier, settings.helper_tier) == (
        "medium",
        "low",
        "low",
    )
    assert Counter(PROVIDER.model_calls) == expected


def test_e2e_14_the_greeting_then_the_answer_then_the_pills_arrive_in_order(
    client: TestClient, user_a: dict[str, str]
) -> None:
    script_kind("travel", greeted=True)

    _, frames = run_turn(client, user_a, MESSAGES["travel"])

    events = events_of(frames)
    token_positions = [index for index, event in enumerate(events) if event == "token"]
    assert tokens_of(frames) == [GREETING, "\n\n", ANSWER]
    assert token_positions[0] < events.index("tool_call")
    assert token_positions[-1] < events.index("pills")
    assert events[-2:] == ["pills", "done"]
    assert frames[-2][1] == {"items": PILLS}


def script_dated_plan() -> tuple[str, str]:
    script_demo()
    start = (today() + timedelta(days=30)).isoformat()
    end = (today() + timedelta(days=33)).isoformat()
    queue_turns(
        PROVIDER.queues,
        classification(
            route="plan",
            verdict="travel",
            destination="Tokyo",
            origin="Singapore",
            start_date=start,
            end_date=end,
            interests=["food"],
        ),
    )
    return start, end


def switch_remembering(client: TestClient, headers: dict[str, str], enabled: bool) -> None:
    assert client.portal is not None
    pool = app.state.pool
    uid = UUID(headers[USER_HEADER])
    client.portal.call(starters_repository.set_enabled, pool, uid, enabled)


STARTERS_PATH = "/conversations/starters"


def starters_of(client: TestClient, headers: dict[str, str]) -> dict[str, Any]:
    response = client.get(STARTERS_PATH, headers=headers)
    assert response.status_code == 200
    body: dict[str, Any] = response.json()
    return body


def set_starters(client: TestClient, headers: dict[str, str], enabled: bool) -> None:
    response = client.put(f"{STARTERS_PATH}/setting", json={"enabled": enabled}, headers=headers)
    assert response.status_code == 200
    assert response.json() == {"enabled": enabled}


def clear_starters(client: TestClient, headers: dict[str, str]) -> None:
    assert client.delete(f"{STARTERS_PATH}/history", headers=headers).status_code == 204


class StateBeforeStepI(PlannerState):
    summarized: Brief | None


OLD_SUMMARIZED = Brief(destination="Tokyo", interests=["food"])
OLD_REPLY_ID = "reply-saved-before-step-i"


def save_checkpoint_holding_summarized(
    client: TestClient, headers: dict[str, str], conversation_id: str
) -> None:
    async def earlier_turn(state: StateBeforeStepI) -> dict[str, Any]:
        return {
            "messages": [AIMessage(ANSWER, id=OLD_REPLY_ID)],
            "summarized": OLD_SUMMARIZED,
            "titled": True,
        }

    builder = StateGraph(StateBeforeStepI)
    builder.add_node("earlier", earlier_turn)
    builder.add_edge(START, "earlier")
    builder.add_edge("earlier", END)
    before_step_i = builder.compile(checkpointer=app.state.graph.checkpointer)
    config = thread_config(UUID(headers[USER_HEADER]), UUID(conversation_id))
    first = cast("StateBeforeStepI", {"messages": [HumanMessage("weather in Tokyo")]})
    assert client.portal is not None
    client.portal.call(before_step_i.ainvoke, first, config)


def test_a_conversation_whose_checkpoint_holds_the_removed_summarized_key_opens_and_takes_a_turn(
    client: TestClient, user_a: dict[str, str]
) -> None:
    conversation_id = create(client, user_a, "weather in Tokyo")["id"]
    save_checkpoint_holding_summarized(client, user_a, conversation_id)
    config = thread_config(UUID(user_a[USER_HEADER]), UUID(conversation_id))
    assert client.portal is not None
    saved = client.portal.call(app.state.graph.checkpointer.aget_tuple, config)
    assert saved is not None
    assert saved.checkpoint["channel_values"]["summarized"] == OLD_SUMMARIZED

    opened = detail_of(client, user_a, conversation_id)

    assert [message["text"] for message in opened["messages"]] == ["weather in Tokyo", ANSWER]
    script_weather_answer()
    frames = parse_frames(send(client, user_a, conversation_id, "and tomorrow"))
    assert events_of(frames)[-2:] == ["pills", "done"]
    assert "notice" not in events_of(frames)
    assert "".join(tokens_of(frames)) == ANSWER
    reopened = detail_of(client, user_a, conversation_id)
    assert [message["text"] for message in reopened["messages"]] == [
        "weather in Tokyo",
        ANSWER,
        "and tomorrow",
        ANSWER,
    ]


BRIEFING_BUDGET = 3
LOOKUP_TOOLS = frozenset({"search__web", "fetch__page", "events__search"})
STALL_SECONDS = 30.0
SHORT_BUDGET_SECONDS = 0.05


def script_briefing(headers: dict[str, str]) -> tuple[str, str]:
    PROFILES[headers[USER_HEADER]] = make_profile(nationality="French")
    start, end = script_dated_plan()
    read = BriefingRead(
        visas=[
            VisaRead(
                passport="French",
                need="none",
                kind=None,
                summary="No visa is needed for a short tourist stay.",
            )
        ],
        advisory=AdvisoryRead(
            issuer="Ministry of Foreign Affairs", summary="Exercise normal caution."
        ),
        events=[EventRead(name="Sakura Night Walk", date=start, place="Meguro River", hit=1)],
    )
    PROVIDER.queues["BriefingRead"] = [read] * BRIEFING_BUDGET
    return start, end


def briefing_reads() -> int:
    return BRIEFING_BUDGET - len(PROVIDER.queues["BriefingRead"])


def lookups_of(frames: list[tuple[str, Any]]) -> list[str]:
    return [
        data["name"]
        for event, data in frames
        if event == "tool_call" and data["status"] == "started" and data["name"] in LOOKUP_TOOLS
    ]


def test_the_briefing_frame_names_its_card_and_holds_the_built_parts(
    client: TestClient, user_a: dict[str, str]
) -> None:
    script_briefing(user_a)

    _, frames = run_turn(client, user_a, TRIP_TEXT)

    card = frame_data(frames, "plan_card")
    frame = frame_data(frames, "briefing")
    assert set(frame) == {"cardId", "briefing"}
    assert frame["cardId"] == card["id"]
    briefing = frame["briefing"]
    assert set(briefing) == {"visa", "needsNationality", "advisory", "events"}
    assert briefing["needsNationality"] is False
    assert briefing["visa"]["passport"] == "French"
    assert briefing["visa"]["need"] == "none"
    assert briefing["visa"]["links"] == GRACERY_LINKS
    assert briefing["advisory"]["issuer"] == "Ministry of Foreign Affairs"
    assert {event["name"] for event in briefing["events"]} == {
        "Sakura Night Walk",
        "Tokyo Food Fair",
    }
    assert briefing_reads() == 1


def test_the_detail_card_holds_the_briefing_the_stream_sent_and_the_state_keeps_its_key(
    client: TestClient, user_a: dict[str, str]
) -> None:
    start, end = script_briefing(user_a)
    conversation_id, frames = run_turn(client, user_a, TRIP_TEXT)

    sent = frame_data(frames, "briefing")["briefing"]

    detail = detail_of(client, user_a, conversation_id)
    assert detail["messages"][1]["planCard"]["briefing"] == sent
    stored = stored_values(client, user_a, conversation_id)["cards"][0]["briefing"]
    assert stored["key"] == {
        "destination": "tokyo",
        "startDate": start,
        "endDate": end,
        "passports": ["french"],
        "language": "",
    }
    assert {name: value for name, value in stored.items() if name != "key"} == sent


def test_approve_works_on_a_card_that_has_a_briefing(
    client: TestClient, user_a: dict[str, str]
) -> None:
    script_briefing(user_a)
    conversation_id, first = run_turn(client, user_a, TRIP_TEXT)
    card = frame_data(first, "plan_card")
    sent = frame_data(first, "briefing")["briefing"]
    action = {"type": "approve", "cardId": card["id"], "flightId": "f2", "hotelId": "h3"}

    frames = parse_frames(send(client, user_a, conversation_id, "Approve", action))

    assert events_of(frames) == ["token", "pills", "done"]
    approved = detail_of(client, user_a, conversation_id)["messages"][1]["planCard"]
    assert approved["status"] == "approved"
    assert approved["picked"] == {"flightId": "f2", "hotelId": "h3"}
    assert approved["briefing"] == sent


def test_a_stored_card_without_a_briefing_builds_with_none() -> None:
    card = cast("PlanCard", sprint_1_card())
    assert "briefing" not in card

    [item] = build_messages([AIMessage("Here is your plan.", id="m1")], [card], [])

    assert item.plan_card is not None
    assert item.plan_card.briefing is None


def test_a_stored_card_with_a_briefing_builds_it_without_its_key() -> None:
    parts: dict[str, Any] = {
        "visa": {
            "passport": "French",
            "need": "none",
            "kind": "",
            "summary": "No visa is needed.",
            "links": GRACERY_LINKS,
        },
        "needsNationality": False,
        "advisory": None,
        "events": [],
    }
    key = {"destination": "tokyo", "startDate": "", "endDate": "", "passports": ["french"]}
    card = cast("PlanCard", {**sprint_1_card(), "briefing": {"key": key, **parts}})

    [item] = build_messages([AIMessage("Here is your plan.", id="m1")], [card], [])

    assert item.plan_card is not None
    assert item.plan_card.model_dump(by_alias=True)["briefing"] == parts


async def failing_build(*args: Any, **kwargs: Any) -> Briefing:
    raise RuntimeError("the lookups are down")


async def stalled_build(*args: Any, **kwargs: Any) -> Briefing:
    await asyncio.sleep(STALL_SECONDS)
    raise AssertionError("the budget should have cut this off")


@pytest.mark.parametrize(
    "broken_build", [failing_build, stalled_build], ids=["raises", "runs-past-the-budget"]
)
def test_a_briefing_that_breaks_leaves_the_card_as_it_is_and_the_turn_ends_pills_then_done(
    client: TestClient,
    user_a: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    broken_build: Callable[..., Awaitable[Briefing]],
) -> None:
    monkeypatch.setattr(card_module, "build", broken_build)
    monkeypatch.setattr(card_module, "BRIEFING_TIMEOUT_SECONDS", SHORT_BUDGET_SECONDS)
    script_demo()

    conversation_id, frames = run_turn(client, user_a, TRIP_TEXT)

    events = events_of(frames)
    assert "plan_card" in events
    assert "briefing" not in events
    assert "notice" not in events
    assert events[-2:] == ["pills", "done"]
    assert any("Briefing failed" in record.getMessage() for record in caplog.records)
    assert_card_stands_without_briefing(client, user_a, conversation_id, frames)


def assert_card_stands_without_briefing(
    client: TestClient,
    headers: dict[str, str],
    conversation_id: str,
    frames: list[tuple[str, Any]],
) -> None:
    card = frame_data(frames, "plan_card")
    shown = detail_of(client, headers, conversation_id)["messages"][1]["planCard"]
    assert shown["briefing"] is None
    assert "briefing" not in stored_values(client, headers, conversation_id)["cards"][0]
    action = {"type": "approve", "cardId": card["id"], "flightId": "f2", "hotelId": "h3"}

    approved = parse_frames(send(client, headers, conversation_id, "Approve", action))

    assert "https://flight.example/f2" in "".join(tokens_of(approved))
    after = detail_of(client, headers, conversation_id)["messages"][1]["planCard"]
    assert after["status"] == "approved"


def provider_down() -> Exception:
    return RuntimeError("the provider is down")


def missing_key() -> Exception:
    return ToolException("Web search is unavailable: no key set.")


def break_every_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    for tool in ("search", "fetch", "events"):
        monkeypatch.setitem(LOOKUP_FAILURES, tool, provider_down)


def test_a_briefing_whose_every_lookup_fails_sends_nothing_and_the_card_still_approves(
    client: TestClient, user_a: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    PROFILES[user_a[USER_HEADER]] = make_profile(nationality="French")
    break_every_lookup(monkeypatch)
    script_dated_plan()

    conversation_id, frames = run_turn(client, user_a, TRIP_TEXT)

    events = events_of(frames)
    assert "plan_card" in events
    assert "briefing" not in events
    assert "notice" not in events
    assert events[-1] == "done"
    assert "search__web" in lookups_of(frames)
    assert_card_stands_without_briefing(client, user_a, conversation_id, frames)


def test_a_briefing_that_only_asks_for_a_nationality_is_still_sent(
    client: TestClient, user_a: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    break_every_lookup(monkeypatch)
    script_dated_plan()

    conversation_id, frames = run_turn(client, user_a, TRIP_TEXT)

    briefing = frame_data(frames, "briefing")["briefing"]
    assert briefing == {"visa": None, "needsNationality": True, "advisory": None, "events": []}
    shown = detail_of(client, user_a, conversation_id)["messages"][1]["planCard"]
    assert shown["briefing"] == briefing


def test_a_missing_provider_key_during_the_briefing_sends_no_notice(
    client: TestClient, user_a: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(LOOKUP_FAILURES, "search", missing_key)
    script_dated_plan()

    _, frames = run_turn(client, user_a, TRIP_TEXT)

    assert "notice" not in events_of(frames)
    assert "search__web" in lookups_of(frames)
    briefing = frame_data(frames, "briefing")["briefing"]
    assert [event["name"] for event in briefing["events"]] == ["Tokyo Food Fair"]


def keyless_search() -> BaseTool:
    async def search(query: str = "") -> str:
        raise ToolException("Web search is unavailable: no key set.")

    return with_events(
        StructuredTool.from_function(coroutine=search, name="search__web", description="search")
    )


@pytest.mark.parametrize(
    ("muted", "expected"),
    [(False, ["tool_call", "tool_call", "notice"]), (True, ["tool_call", "tool_call"])],
)
async def test_with_events_sends_the_no_key_notice_only_when_it_is_not_muted(
    monkeypatch: pytest.MonkeyPatch, muted: bool, expected: list[str]
) -> None:
    captured: list[dict[str, Any]] = []
    monkeypatch.setattr(tools_module, "get_stream_writer", lambda: captured.append)
    token = tools_module.NOTICES_MUTED.set(muted)
    try:
        await keyless_search().ainvoke({"query": "visa"})
    finally:
        tools_module.NOTICES_MUTED.reset(token)

    assert [event["event"] for event in captured] == expected


def test_a_second_plan_with_the_same_key_makes_no_new_lookups(
    client: TestClient, user_a: dict[str, str]
) -> None:
    script_briefing(user_a)
    conversation_id, first = run_turn(client, user_a, TRIP_TEXT)
    assert lookups_of(first) != []
    assert briefing_reads() == 1

    second = parse_frames(send(client, user_a, conversation_id, TRIP_TEXT))

    assert lookups_of(second) == []
    assert briefing_reads() == 1
    new_card = frame_data(second, "plan_card")
    assert new_card["id"] != frame_data(first, "plan_card")["id"]
    reused = frame_data(second, "briefing")
    assert reused["cardId"] == new_card["id"]
    assert reused["briefing"] == frame_data(first, "briefing")["briefing"]


DB_FRENCH_SUMMARY = "No visa is needed for a short tourist stay."
DB_ADVISORY = AdvisoryRead(issuer="Ministry of Foreign Affairs", summary="Exercise normal caution.")
DB_VISA_ANSWER = "Here is what I found on the visa rules."
DB_EVENTS_ANSWER = "Here is what is on in Tokyo."
DB_ASK_NATIONALITY = "Which passport should I check the visa rules for?"
DB_ASK_ORIGIN = "Which city will you be flying from?"
DB_LANGUAGE_LINE = "<reply_language>Vietnamese</reply_language>"
DB_ENGLISH_LINE = "<reply_language>English</reply_language>"
DB_VIETNAMESE_SUMMARY = "A visa from an embassy is needed before travel."
DB_BUDGET_SECONDS = 0.2


def db_window() -> tuple[str, str]:
    return (today() + timedelta(days=30)).isoformat(), (today() + timedelta(days=33)).isoformat()


def db_day(iso: str, days: int) -> str:
    return (date.fromisoformat(iso) + timedelta(days=days)).isoformat()


def db_visa(passport: str, need: VisaNeed, summary: str) -> VisaRead:
    return VisaRead(passport=passport, need=need, kind=None, summary=summary)


def db_read(start: str) -> BriefingRead:
    return BriefingRead(
        visas=[db_visa("French", "none", DB_FRENCH_SUMMARY)],
        advisory=DB_ADVISORY,
        events=[EventRead(name="Sakura Night Walk", date=start, place="Meguro River", hit=1)],
    )


def db_vietnamese_read(start: str) -> BriefingRead:
    return BriefingRead(
        visas=[db_visa("Vietnamese", "required", DB_VIETNAMESE_SUMMARY)],
        advisory=DB_ADVISORY,
        events=[EventRead(name="Sakura Night Walk", date=start, place="Meguro River", hit=1)],
    )


def db_french_read(text: str = DB_FRENCH_SUMMARY) -> BriefingRead:
    return BriefingRead(visas=[db_visa("French", "none", text)], advisory=DB_ADVISORY, events=[])


def db_food_fair(start: str) -> dict[str, str]:
    return {
        "name": "Tokyo Food Fair",
        "date": start,
        "place": "Ueno Park",
        "url": "https://events.example/food-fair",
        "source": "ticketmaster",
    }


def db_plan_turn(start: str, end: str, **details: Any) -> Turn:
    fields: dict[str, Any] = {
        "destination": "Tokyo",
        "origin": "Singapore",
        "start_date": start,
        "end_date": end,
        "interests": ["food"],
    }
    fields.update(details)
    return classification(route="plan", verdict="travel", **fields)


def db_script_trip(
    headers: dict[str, str],
    profile: Profile | None = None,
    read: BriefingRead | None = None,
    **details: Any,
) -> tuple[str, str]:
    if profile is not None:
        PROFILES[headers[USER_HEADER]] = profile
    script_demo()
    start, end = db_window()
    queue_turns(PROVIDER.queues, db_plan_turn(start, end, **details))
    if read is not None:
        PROVIDER.queues["BriefingRead"] = [read] * BRIEFING_BUDGET
    return start, end


def db_script_visa_answer(text: str, destination: str = "Japan") -> None:
    arguments: dict[str, Any] = {"destination": destination, "topics": ["visa"]}
    PROVIDER.scripts["answer"] += [
        call_reply("visa_agent", {"request": f"Visa rule for {destination}"}),
        AIMessage(text),
    ]
    PROVIDER.scripts["visa"] += [
        call_reply(VISA_TOOL, arguments),
        AIMessage("The visa answer is in."),
    ]


def db_script_visa_then_plan(**details: Any) -> tuple[str, str]:
    script_demo()
    db_script_visa_answer(DB_ASK_NATIONALITY)
    start, end = db_window()
    queue_turns(
        PROVIDER.queues,
        classification(route="answer", verdict="travel"),
        db_plan_turn(start, end, **details),
    )
    return start, end


def db_outside_calls() -> tuple[int, int, int]:
    return len(SEARCH_QUERIES), len(EVENT_CALLS), len(fetched)


def db_seen(text: str) -> bool:
    return any(text in prompt for prompt in PROMPTS)


def test_db_e2e_2_the_card_briefing_follows_the_easier_passport(
    client: TestClient, user_a: dict[str, str]
) -> None:
    read = BriefingRead(
        visas=[
            db_visa("Vietnamese", "required", "A visa from an embassy is needed before travel."),
            db_visa("French", "none", DB_FRENCH_SUMMARY),
        ],
        advisory=DB_ADVISORY,
        events=[],
    )
    profile = make_profile(nationality="Vietnamese", second_passport="French")
    db_script_trip(user_a, profile, read)

    conversation_id, frames = run_turn(client, user_a, TRIP_TEXT)

    briefing = frame_data(frames, "briefing")["briefing"]
    assert briefing["needsNationality"] is False
    visa = briefing["visa"]
    assert (visa["passport"], visa["need"], visa["summary"]) == (
        "French",
        "none",
        DB_FRENCH_SUMMARY,
    )
    assert visa["links"] == GRACERY_LINKS
    assert briefing["advisory"]["issuer"] == "Ministry of Foreign Affairs"
    assert briefing["advisory"]["links"] == GRACERY_LINKS
    assert "Vietnamese passport visa requirements Tokyo" in SEARCH_QUERIES
    assert "French passport visa requirements Tokyo" in SEARCH_QUERIES
    shown = detail_of(client, user_a, conversation_id)["messages"][1]["planCard"]
    assert shown["briefing"] == briefing


def test_db_e2e_3_the_card_lists_a_shared_event_once_and_drops_the_one_out_of_range(
    client: TestClient, user_a: dict[str, str]
) -> None:
    start, end = db_window()
    outside = db_day(end, 90)
    read = BriefingRead(
        visas=[],
        advisory=None,
        events=[
            EventRead(name="Tokyo Food Fair", date=start, place="Ueno Park", hit=2),
            EventRead(name="Winter Illumination", date=outside, place="Marunouchi", hit=1),
        ],
    )
    db_script_trip(user_a, make_profile(nationality="French"), read)

    _, frames = run_turn(client, user_a, TRIP_TEXT)

    assert [("Tokyo", start, end)] == EVENT_CALLS
    assert briefing_reads() == 1
    briefing = frame_data(frames, "briefing")["briefing"]
    assert briefing["events"] == [db_food_fair(start)]
    assert "Winter Illumination" not in json.dumps(frames)


def test_db_e2e_4_a_visa_question_uses_the_profile_nationality_and_cites_sources(
    client: TestClient, user_a: dict[str, str]
) -> None:
    PROFILES[user_a[USER_HEADER]] = make_profile(nationality="Vietnamese")
    read = BriefingRead(
        visas=[db_visa("Vietnamese", "evisa", "Vietnamese passport holders apply for an eVisa.")],
        advisory=None,
        events=[],
    )
    PROVIDER.queues["BriefingRead"] = [read] * BRIEFING_BUDGET
    queue_turns(PROVIDER.queues, classification(route="answer", verdict="travel"))
    db_script_visa_answer(DB_VISA_ANSWER)

    conversation_id, frames = run_turn(client, user_a, "do I need a visa for Japan?")

    assert SEARCH_QUERIES == ["Vietnamese passport visa requirements Japan"]
    assert db_seen('<visa passport="Vietnamese" need="evisa">')
    subject = VISA_HEADING.format(place="Japan")
    assert "check official sources" in subject
    items = [{"subject": subject, "links": GRACERY_LINKS}]
    assert [data for event, data in frames if event == "sources"] == [{"items": items}]
    assert DB_VISA_ANSWER in "".join(tokens_of(frames))
    assert events_of(frames)[-2:] == ["pills", "done"]
    assert detail_of(client, user_a, conversation_id)["messages"][-1]["sources"] == items


def test_db_e2e_5_an_events_question_lists_only_events_inside_the_dates(
    client: TestClient, user_a: dict[str, str]
) -> None:
    start, end = db_window()
    inside = db_day(start, 1)
    read = BriefingRead(
        visas=[],
        advisory=None,
        events=[
            EventRead(name="Cherry Blossom Night", date=inside, place="Meguro River", hit=2),
            EventRead(name="Winter Lights", date=db_day(end, 60), place="Marunouchi", hit=1),
        ],
    )
    PROVIDER.queues["BriefingRead"] = [read] * BRIEFING_BUDGET
    queue_turns(PROVIDER.queues, classification(route="answer", verdict="travel"))
    arguments: dict[str, Any] = {"destination": "Tokyo", "start_date": start, "end_date": end}
    PROVIDER.scripts["answer"] += [
        call_reply("events_agent", {"request": f"Events in Tokyo from {start} to {end}"}),
        AIMessage(DB_EVENTS_ANSWER),
    ]
    PROVIDER.scripts["events"] += [
        call_reply(EVENTS_BRIEFING_TOOL, arguments),
        AIMessage("The events are in."),
    ]

    _, frames = run_turn(client, user_a, f"What is on in Tokyo from {start} to {end}?")

    [sources] = [data for event, data in frames if event == "sources"]
    fair = db_food_fair(start)
    assert sources["items"] == [
        {
            "subject": f"Tokyo Food Fair, {start}, Ueno Park",
            "links": [{"title": fair["source"], "url": fair["url"]}],
        },
        {
            "subject": f"Cherry Blossom Night, {inside}, Meguro River",
            "links": [{"title": "web", "url": "https://notes.example/tokyo"}],
        },
    ]
    assert [("Tokyo", start, end)] == EVENT_CALLS
    assert db_seen("Cherry Blossom Night")
    assert not db_seen("Winter Lights")
    assert DB_EVENTS_ANSWER in "".join(tokens_of(frames))


def test_db_e2e_6_a_friends_nationality_applies_to_one_conversation_only(
    client: TestClient, user_a: dict[str, str]
) -> None:
    uid = user_a[USER_HEADER]
    mine = make_profile(nationality="Vietnamese")
    start, end = db_script_trip(user_a, mine)
    reads = [db_french_read(), db_french_read(), db_vietnamese_read(start)]
    PROVIDER.queues["BriefingRead"] = reads
    db_script_visa_answer(DB_VISA_ANSWER)
    queue_turns(PROVIDER.queues, classification(verdict="travel", nationality="French"))
    friend_id, _ = run_turn(client, user_a, "A visa for Japan for my friend who is French")
    assert SEARCH_QUERIES == ["French passport visa requirements Japan"]
    assert db_seen('<visa passport="French" need="none">')
    assert stored_values(client, user_a, friend_id)["chat_nationality"] == "French"
    queue_turns(PROVIDER.queues, db_plan_turn(start, end))
    SEARCH_QUERIES.clear()

    plan = parse_frames(send(client, user_a, friend_id, "Plan Tokyo for those dates"))

    briefing = frame_data(plan, "briefing")["briefing"]
    assert briefing["visa"]["passport"] == "French"
    assert briefing["advisory"]["issuer"] == "Ministry of Foreign Affairs"
    assert "French passport visa requirements Tokyo" in SEARCH_QUERIES
    assert not any("Vietnamese" in query for query in SEARCH_QUERIES)
    friend = stored_values(client, user_a, friend_id)
    assert friend["cards"][0]["briefing"]["key"]["passports"] == ["french"]
    db_script_visa_answer(DB_VISA_ANSWER)
    queue_turns(PROVIDER.queues, classification(verdict="travel"))
    SEARCH_QUERIES.clear()

    own_id, _ = run_turn(client, user_a, "do I need a visa for Japan?")

    assert SEARCH_QUERIES == ["Vietnamese passport visa requirements Japan"]
    assert db_seen('<visa passport="Vietnamese" need="required">')
    other = stored_values(client, user_a, own_id)
    assert other.get("chat_nationality") is None
    assert other["profile"] == mine
    assert PROFILES[uid] == mine


def test_db_e2e_7_the_home_city_becomes_the_departure_point(
    client: TestClient, user_a: dict[str, str]
) -> None:
    db_script_trip(user_a, make_profile(home_city="Hanoi"), origin=None)
    PROVIDER.scripts["medium"].append(AIMessage(DB_ASK_ORIGIN))

    conversation_id, frames = run_turn(client, user_a, "Plan Tokyo for those dates")

    assert "plan_card" in events_of(frames)
    assert DB_ASK_ORIGIN not in "".join(tokens_of(frames))
    assert len(PROVIDER.scripts["medium"]) == 1
    brief = stored_values(client, user_a, conversation_id)["trip"]["brief"]
    assert brief["origin"] == "Hanoi"
    assert db_seen("Search round-trip flights from Hanoi to Tokyo")


def test_db_e2e_8_replies_follow_the_preferred_language(
    client: TestClient, user_a: dict[str, str]
) -> None:
    PROFILES[user_a[USER_HEADER]] = make_profile(language="Vietnamese")
    PROVIDER.scripts["low"].append(AIMessage(GREETING))
    script_weather_answer()
    queue_turns(PROVIDER.queues, classification(verdict="travel"))

    run_turn(client, user_a, "What is the weather like in Tokyo?")

    for head in (WELCOME_PROMPT, ANSWER_PROMPT, PILLS_PROMPT):
        carrying = [prompt for prompt in PROMPTS if head in prompt]
        assert carrying
        assert all(DB_LANGUAGE_LINE in prompt for prompt in carrying)


def test_db_e2e_9_a_cleared_profile_gets_the_ask_for_nationality_and_departure_city(
    client: TestClient, user_a: dict[str, str]
) -> None:
    PROFILES[user_a[USER_HEADER]] = make_profile()
    db_script_visa_then_plan(origin=None)
    PROVIDER.scripts["medium"].append(AIMessage(DB_ASK_ORIGIN))
    conversation_id = create(client, user_a, "do I need a visa for Japan?")["id"]

    visa = parse_frames(send(client, user_a, conversation_id, "do I need a visa for Japan?"))
    plan = parse_frames(send(client, user_a, conversation_id, "Plan Tokyo for those dates"))

    assert db_seen(NO_NATIONALITY)
    assert DB_ASK_NATIONALITY in "".join(tokens_of(visa))
    assert "sources" not in events_of(visa)
    assert SEARCH_QUERIES == []
    assert "plan_card" not in events_of(plan)
    assert DB_ASK_ORIGIN in "".join(tokens_of(plan))
    assert db_seen("<missing_fields>origin</missing_fields>")
    brief = stored_values(client, user_a, conversation_id)["trip"]["brief"]
    assert not brief.get("origin")


async def db_stall_search(query: str) -> str:
    await asyncio.sleep(STALL_SECONDS)
    return "[]"


async def db_stall_events(city: str, start: str, end: str) -> str:
    await asyncio.sleep(STALL_SECONDS)
    return "[]"


@pytest.mark.parametrize("break_briefing", ["lookups-raise", "lookups-stall"])
def test_db_e2e_10_the_card_works_as_today_when_the_briefing_breaks(
    client: TestClient,
    user_a: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    break_briefing: str,
) -> None:
    if break_briefing == "lookups-raise":
        break_every_lookup(monkeypatch)
        PROVIDER.queues["BriefingRead"] = [provider_down()]
    else:
        domains = app.state.planner.tools.domains
        monkeypatch.setitem(domains, "search", [data_tool(db_stall_search, "search__web")])
        monkeypatch.setitem(domains, "events", [data_tool(db_stall_events, "events__search")])
        monkeypatch.setattr(card_module, "BRIEFING_TIMEOUT_SECONDS", DB_BUDGET_SECONDS)
    db_script_trip(user_a, make_profile(nationality="French"))
    started = time.monotonic()

    conversation_id, frames = run_turn(client, user_a, TRIP_TEXT)

    assert time.monotonic() - started < STALL_SECONDS / 2
    events = events_of(frames)
    assert set(frame_data(frames, "plan_card")) == CARD_KEYS
    assert "search__web" in lookups_of(frames)
    assert "briefing" not in events
    assert "notice" not in events
    assert "pills" in events
    assert events[-1] == "done"
    assert_card_stands_without_briefing(client, user_a, conversation_id, frames)


def test_db_e2e_11_a_repeat_plan_leans_on_the_cached_results(
    client: TestClient, user_a: dict[str, str]
) -> None:
    start, _ = db_window()
    db_script_trip(user_a, make_profile(nationality="French"), db_read(start))
    before = db_outside_calls()
    conversation_id, first = run_turn(client, user_a, TRIP_TEXT)
    after_first = db_outside_calls()
    assert all(now > was for now, was in zip(after_first, before, strict=True))
    assert briefing_reads() == 1

    second = parse_frames(send(client, user_a, conversation_id, TRIP_TEXT))

    assert db_outside_calls() == after_first
    assert briefing_reads() == 1
    shown = frame_data(second, "briefing")
    assert shown["cardId"] == frame_data(second, "plan_card")["id"]
    assert shown["cardId"] != frame_data(first, "plan_card")["id"]
    assert shown["briefing"] == frame_data(first, "briefing")["briefing"]
    assert shown["briefing"]["visa"] is not None


def test_db_e2e_13_no_nationality_asks_in_chat_and_on_the_card(
    client: TestClient, user_a: dict[str, str]
) -> None:
    PROFILES[user_a[USER_HEADER]] = make_profile(home_city="Hanoi")
    db_script_visa_then_plan(origin=None)
    conversation_id = create(client, user_a, "do I need a visa for Japan?")["id"]

    visa = parse_frames(send(client, user_a, conversation_id, "do I need a visa for Japan?"))
    plan = parse_frames(send(client, user_a, conversation_id, "Plan Tokyo for those dates"))

    assert db_seen(NO_NATIONALITY)
    assert DB_ASK_NATIONALITY in "".join(tokens_of(visa))
    assert not any("passport visa requirements" in query for query in SEARCH_QUERIES)
    briefing = frame_data(plan, "briefing")["briefing"]
    assert briefing["needsNationality"] is True
    assert briefing["visa"] is None
    shown = detail_of(client, user_a, conversation_id)["messages"][3]["planCard"]
    assert shown["briefing"] == briefing


def test_db_e2e_14_a_departure_named_in_chat_beats_the_home_city(
    client: TestClient, user_a: dict[str, str]
) -> None:
    db_script_trip(user_a, make_profile(home_city="Hanoi"), origin="Ho Chi Minh City")

    text = "Plan Tokyo departing from Ho Chi Minh City"

    conversation_id, frames = run_turn(client, user_a, text)

    assert "plan_card" in events_of(frames)
    brief = stored_values(client, user_a, conversation_id)["trip"]["brief"]
    assert brief["origin"] == "Ho Chi Minh City"
    assert db_seen("Search round-trip flights from Ho Chi Minh City to Tokyo")
    assert not db_seen("Search round-trip flights from Hanoi")


def test_db_e2e_15_the_downloaded_plan_file_holds_no_briefing(
    client: TestClient, user_a: dict[str, str]
) -> None:
    start, _ = db_window()
    db_script_trip(user_a, make_profile(nationality="French"), db_read(start))
    conversation_id, first = run_turn(client, user_a, TRIP_TEXT)
    sent = frame_data(first, "briefing")["briefing"]
    assert sent["visa"] is not None
    assert sent["advisory"] is not None
    assert sent["events"] != []
    script_export("html")

    frames = parse_frames(send(client, user_a, conversation_id, "Send me the plan as a file"))
    artifact = artifact_of(frames)
    response = download(client, user_a, conversation_id, artifact)

    assert artifact["fileName"] == "tokyo-plan-draft.html"
    assert response.status_code == 200
    text = response.content.decode("utf-8")
    assert "Trip plan: Tokyo" in text
    assert "Flight 1" in text
    briefing_content = (
        DB_FRENCH_SUMMARY,
        "Ministry of Foreign Affairs",
        "Sakura Night Walk",
        "Tokyo Food Fair",
    )
    assert not any(held in text for held in briefing_content)
    assert "visa" not in text.lower()
    assert "advisory" not in text.lower()


DB_FRIEND_TEXT = "for my friend who is French"
DB_FRIEND_ANSWER = "Here is what applies to your French friend."


def db_script_friend(headers: dict[str, str]) -> None:
    start, end = db_script_trip(headers, make_profile(nationality="Vietnamese"))
    queue_turns(
        PROVIDER.queues,
        db_plan_turn(start, end),
        classification(route="answer", verdict="travel", nationality="French"),
    )
    PROVIDER.queues["BriefingRead"] = [db_vietnamese_read(start), db_french_read()]
    PROVIDER.scripts["answer"].append(AIMessage(DB_FRIEND_ANSWER))


def db_read_prompts() -> list[str]:
    return [prompt for prompt in PROMPTS if BRIEFING_PROMPT in prompt]


def db_read_calls() -> int:
    return len(db_read_prompts())


def db_approve(
    client: TestClient, headers: dict[str, str], conversation_id: str, card: dict[str, Any]
) -> list[tuple[str, Any]]:
    action = {"type": "approve", "cardId": card["id"], "flightId": "f2", "hotelId": "h3"}
    return parse_frames(send(client, headers, conversation_id, "Approve", action))


def test_db_e2e_17_an_approved_card_keeps_its_briefing_when_a_friend_is_named(
    client: TestClient, user_a: dict[str, str]
) -> None:
    db_script_friend(user_a)
    conversation_id, first = run_turn(client, user_a, TRIP_TEXT)
    card = frame_data(first, "plan_card")
    before = frame_data(first, "briefing")["briefing"]
    db_approve(client, user_a, conversation_id, card)
    SEARCH_QUERIES.clear()
    EVENT_CALLS.clear()
    pages_before = len(fetched)

    frames = parse_frames(send(client, user_a, conversation_id, DB_FRIEND_TEXT))

    events = events_of(frames)
    assert "briefing" not in events
    assert events[-2:] == ["pills", "done"]
    assert lookups_of(frames) == []
    assert (SEARCH_QUERIES, EVENT_CALLS) == ([], [])
    assert len(fetched) == pages_before
    assert db_read_calls() == 1
    shown = detail_of(client, user_a, conversation_id)["messages"][1]["planCard"]
    assert shown["status"] == "approved"
    assert shown["briefing"] == before
    assert shown["briefing"]["visa"]["passport"] == "Vietnamese"
    assert shown["briefing"]["visa"]["summary"] == DB_VIETNAMESE_SUMMARY
    stored = stored_values(client, user_a, conversation_id)
    assert stored["chat_nationality"] == "French"
    assert stored["cards"][0]["briefing"]["key"]["passports"] == ["vietnamese"]


DB_FRENCH_SUMMARY_VIETNAMESE = "Không cần thị thực cho kỳ lưu trú ngắn của khách du lịch."
DB_FRENCH_SUMMARY_NEW_CHAT = "French passport holders need no visa for a short tourist stay."


def db_parts(stored: dict[str, Any]) -> dict[str, Any]:
    return {name: value for name, value in stored.items() if name != "key"}


def test_db_e2e_19_a_plan_asked_for_in_vietnamese_rebuilds_the_card_briefing(
    client: TestClient, user_a: dict[str, str]
) -> None:
    uid = user_a[USER_HEADER]
    mine = make_profile(nationality="French", language="English")
    start, end = db_script_trip(user_a, mine)
    PROVIDER.queues["BriefingRead"] = [
        db_french_read(DB_FRENCH_SUMMARY),
        db_french_read(DB_FRENCH_SUMMARY_VIETNAMESE),
        db_french_read(DB_FRENCH_SUMMARY_NEW_CHAT),
    ]

    chat_id, first = run_turn(client, user_a, TRIP_TEXT)

    first_card = frame_data(first, "plan_card")
    english = frame_data(first, "briefing")
    assert english["cardId"] == first_card["id"]
    assert english["briefing"]["visa"]["passport"] == "French"
    assert english["briefing"]["visa"]["summary"] == DB_FRENCH_SUMMARY
    [first_read] = db_read_prompts()
    assert DB_ENGLISH_LINE in first_read
    assert DB_LANGUAGE_LINE not in first_read
    assert stored_values(client, user_a, chat_id).get("chat_language") is None
    rebuild = classification(route="plan", verdict="travel", language="Vietnamese")
    queue_turns(PROVIDER.queues, rebuild)
    PROMPTS.clear()

    second = parse_frames(send(client, user_a, chat_id, "show my plan in Vietnamese"))

    events = events_of(second)
    assert events.count("plan_card") == events.count("briefing") == events.count("pills") == 1
    assert events.index("plan_card") < events.index("briefing") < events.index("pills")
    assert events[-1] == "done"
    new_card = frame_data(second, "plan_card")
    assert new_card["id"] != first_card["id"]
    vietnamese = frame_data(second, "briefing")
    assert vietnamese["cardId"] == new_card["id"]
    assert vietnamese["briefing"]["visa"]["passport"] == "French"
    assert vietnamese["briefing"]["visa"]["summary"] == DB_FRENCH_SUMMARY_VIETNAMESE
    [second_read] = db_read_prompts()
    assert DB_LANGUAGE_LINE in second_read
    assert DB_ENGLISH_LINE not in second_read
    text = "".join(tokens_of(second))
    assert text.startswith("Here is your ")
    assert " plan for Tokyo, and I hope you enjoy it!" in text
    [pills_prompt] = [prompt for prompt in PROMPTS if CARD_PILLS_PROMPT in prompt]
    assert DB_ENGLISH_LINE in pills_prompt
    assert DB_LANGUAGE_LINE not in pills_prompt
    stored = stored_values(client, user_a, chat_id)
    assert stored["chat_language"] == "Vietnamese"
    assert stored["profile"] == mine
    assert PROFILES[uid] == mine
    earlier, later = stored["cards"]
    assert earlier["briefing"]["key"]["language"] == "english"
    assert db_parts(earlier["briefing"]) == english["briefing"]
    assert later["briefing"]["key"]["language"] == "vietnamese"
    assert db_parts(later["briefing"]) == vietnamese["briefing"]
    shown = detail_of(client, user_a, chat_id)["messages"]
    assert shown[1]["planCard"]["briefing"] == english["briefing"]
    assert shown[3]["planCard"]["briefing"] == vietnamese["briefing"]
    script_demo()
    queue_turns(PROVIDER.queues, db_plan_turn(start, end))
    PROMPTS.clear()

    other_id, third = run_turn(client, user_a, TRIP_TEXT)

    fresh = frame_data(third, "briefing")["briefing"]
    assert fresh["visa"]["summary"] == DB_FRENCH_SUMMARY_NEW_CHAT
    [third_read] = db_read_prompts()
    assert DB_ENGLISH_LINE in third_read
    assert DB_LANGUAGE_LINE not in third_read
    other = stored_values(client, user_a, other_id)
    assert other.get("chat_language") is None
    assert other["cards"][0]["briefing"]["key"]["language"] == "english"
    assert other["profile"] == mine
    assert PROFILES[uid] == mine


CHAT_STARTER = "What is the weather in Tokyo next week?"
SLOW_HELPER_SECONDS = 1.0
PRESSES: list[dict[str, str]] = [
    {"type": "reject"},
    {"type": "approve", "cardId": "ghost", "flightId": "f1", "hotelId": "h1"},
]


class HandOffSpy:
    def __init__(self, real: Callable[[UUID, UUID, HandedTurn], None]) -> None:
        self.real = real
        self.calls: list[tuple[UUID, UUID, HandedTurn]] = []

    @property
    def targets(self) -> list[tuple[UUID, UUID]]:
        return [(uid, conversation_id) for uid, conversation_id, _ in self.calls]

    def __call__(self, uid: UUID, conversation_id: UUID, turn: HandedTurn) -> None:
        self.calls.append((uid, conversation_id, turn))
        self.real(uid, conversation_id, turn)


def spy_on_hand_offs(monkeypatch: pytest.MonkeyPatch) -> HandOffSpy:
    spy = HandOffSpy(app.state.summaries.schedule)
    monkeypatch.setattr(app.state.summaries, "schedule", spy)
    return spy


def stored_chat_summary(
    client: TestClient, headers: dict[str, str], conversation_id: str
) -> ChatSummaryRow | None:
    assert client.portal is not None
    uid = UUID(headers[USER_HEADER])
    return client.portal.call(chat_repository.get, app.state.pool, UUID(conversation_id), uid)


def post_turn(client: TestClient, headers: dict[str, str], conversation_id: str, text: str) -> str:
    response = client.post(
        f"/conversations/{conversation_id}/messages", json={"text": text}, headers=headers
    )
    assert response.status_code == 200
    return response.text


def keep_chat_starter() -> None:
    PROVIDER.queues["ChatSummary"] = [
        ChatSummary(summary="Weather in Tokyo.", starter=CHAT_STARTER)
    ]


def script_first_weather_turn() -> None:
    PROVIDER.scripts["low"].append(AIMessage(GREETING))
    script_weather_answer()


def test_a_typed_turn_hands_the_signed_in_callers_id_and_chat_to_the_runner(
    client: TestClient,
    user_a: dict[str, str],
    user_b: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spy = spy_on_hand_offs(monkeypatch)
    script_weather_answer()
    first_chat = create(client, user_a, "weather in Tokyo")["id"]
    send(client, user_a, first_chat, "weather in Tokyo")
    script_weather_answer()
    second_chat = create(client, user_b, "weather in Tokyo")["id"]
    send(client, user_b, second_chat, "weather in Tokyo")

    assert spy.targets == [
        (UUID(user_a[USER_HEADER]), UUID(first_chat)),
        (UUID(user_b[USER_HEADER]), UUID(second_chat)),
    ]
    assert stored_chat_summary(client, user_a, first_chat) is not None
    assert stored_chat_summary(client, user_b, second_chat) is not None
    assert stored_chat_summary(client, user_b, first_chat) is None


def test_the_handed_turn_carries_the_replys_id_number_and_question_and_no_turn_frame_shows(
    client: TestClient, user_a: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    spy = spy_on_hand_offs(monkeypatch)
    PROFILES[user_a[USER_HEADER]] = make_profile(language="Vietnamese")
    script_weather_answer()
    conversation_id = create(client, user_a, "weather in Tokyo")["id"]
    first = parse_frames(send(client, user_a, conversation_id, "weather in Tokyo"))
    script_weather_answer()
    second = parse_frames(send(client, user_a, conversation_id, "and tomorrow"))

    replies = reply_ids(client, user_a, conversation_id)
    [(_, _, one), (_, _, two)] = spy.calls
    assert len(replies) == 2
    assert (one.reply_id, one.turn_number, one.question) == (replies[0], 1, "weather in Tokyo")
    assert (one.answer, one.earlier, one.language) == (ANSWER, "", "Vietnamese")
    assert (two.reply_id, two.turn_number, two.question) == (replies[1], 3, "and tomorrow")
    assert two.earlier == f"User: weather in Tokyo\nAssistant: {ANSWER}"
    assert "turn" not in events_of(first)
    assert "turn" not in events_of(second)
    assert events_of(first)[-2:] == ["pills", "done"]
    assert events_of(second)[-2:] == ["pills", "done"]


@pytest.mark.parametrize("action", PRESSES, ids=["reject", "approve"])
def test_an_approve_or_reject_press_hands_nothing_to_the_runner(
    client: TestClient,
    user_a: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    action: dict[str, str],
) -> None:
    spy = spy_on_hand_offs(monkeypatch)
    PROVIDER.scripts["medium"].append(AIMessage("What would you like to change?"))
    conversation_id = create(client, user_a, "trip")["id"]

    frames = parse_frames(send(client, user_a, conversation_id, "Press", action))

    assert events_of(frames)[-1] == "done"
    assert "notice" not in events_of(frames)
    assert spy.calls == []
    assert stored_chat_summary(client, user_a, conversation_id) is None
    assert chat_summary_calls() == 0


def test_with_remembering_off_nothing_is_handed_to_the_runner(
    client: TestClient, user_a: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    spy = spy_on_hand_offs(monkeypatch)
    switch_remembering(client, user_a, False)
    script_weather_answer()
    conversation_id = create(client, user_a, "weather in Tokyo")["id"]

    send(client, user_a, conversation_id, "weather in Tokyo")

    assert spy.calls == []
    assert stored_chat_summary(client, user_a, conversation_id) is None
    assert chat_summary_calls() == 0


def test_a_failing_turn_hands_nothing_to_the_runner(
    client: TestClient, user_a: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    spy = spy_on_hand_offs(monkeypatch)
    PROVIDER.queues["Classification"] = [RuntimeError("boom")]
    conversation_id = create(client, user_a, "weather in Tokyo")["id"]

    frames = parse_frames(send(client, user_a, conversation_id, "weather in Tokyo"))

    assert frames[-2] == ("notice", {"message": "The AI model is unavailable right now."})
    assert frames[-1] == ("done", {})
    assert spy.calls == []
    assert stored_chat_summary(client, user_a, conversation_id) is None
    assert chat_summary_calls() == 0


def test_without_a_model_key_nothing_is_handed_to_the_runner(
    client: TestClient, user_a: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    spy = spy_on_hand_offs(monkeypatch)
    unconfigured = PlannerDeps(provider=None, settings=get_settings())
    monkeypatch.setattr(app.state, "planner", unconfigured)
    conversation_id = create(client, user_a, "hello")["id"]

    send(client, user_a, conversation_id, "hello")

    assert spy.calls == []
    assert stored_chat_summary(client, user_a, conversation_id) is None


def test_the_reply_ends_without_waiting_for_a_slow_summary(
    client: TestClient, user_a: dict[str, str]
) -> None:
    keep_chat_starter()
    script_first_weather_turn()
    conversation_id, _ = run_turn(client, user_a, "weather in Tokyo")
    kept = stored_chat_summary(client, user_a, conversation_id)
    assert kept is not None
    script_weather_answer()
    PROVIDER.delays["low"] = SLOW_HELPER_SECONDS

    frames = parse_frames(post_turn(client, user_a, conversation_id, "and tomorrow"))

    assert events_of(frames)[-2:] == ["pills", "done"]
    assert stored_chat_summary(client, user_a, conversation_id) == kept
    drain_summaries(client)
    updated = stored_chat_summary(client, user_a, conversation_id)
    assert updated is not None
    assert updated.turn_id != kept.turn_id


def test_a_summary_that_fails_never_reaches_the_reply_or_the_new_chat_screen(
    client: TestClient, user_a: dict[str, str]
) -> None:
    PROVIDER.queues["ChatSummary"] = [RuntimeError("helper down")]
    script_weather_answer()

    conversation_id, frames = run_turn(client, user_a, "weather in Tokyo")

    assert events_of(frames)[-2:] == ["pills", "done"]
    assert "notice" not in events_of(frames)
    assert stored_chat_summary(client, user_a, conversation_id) is None
    assert starters_of(client, user_a) == {"enabled": True, "items": []}


def test_a_summary_in_flight_during_a_clear_leaves_no_row_and_no_chat_starter(
    client: TestClient, user_a: dict[str, str]
) -> None:
    keep_chat_starter()
    script_first_weather_turn()
    conversation_id, _ = run_turn(client, user_a, "weather in Tokyo")
    assert starters_of(client, user_a)["items"] == [CHAT_STARTER]
    script_weather_answer()
    PROVIDER.delays["low"] = SLOW_HELPER_SECONDS
    post_turn(client, user_a, conversation_id, "and tomorrow")

    clear_starters(client, user_a)
    drain_summaries(client)

    assert stored_chat_summary(client, user_a, conversation_id) is None
    assert starters_of(client, user_a) == {"enabled": True, "items": []}


def test_a_typed_turn_finished_after_a_clear_stores_its_row_and_its_starter_shows(
    client: TestClient, user_a: dict[str, str]
) -> None:
    keep_chat_starter()
    script_first_weather_turn()
    run_turn(client, user_a, "weather in Tokyo")
    clear_starters(client, user_a)
    assert starters_of(client, user_a)["items"] == []
    script_first_weather_turn()

    conversation_id, _ = run_turn(client, user_a, "weather in Oslo")

    row = stored_chat_summary(client, user_a, conversation_id)
    assert row is not None
    assert (row.summary, row.starter) == ("Weather in Tokyo.", CHAT_STARTER)
    assert starters_of(client, user_a)["items"] == [CHAT_STARTER]


HUNG_LIMIT_SECONDS = 0.3
STOP_BUDGET_SECONDS = 5.0
PRESS_BY_KIND = {"reject": PRESSES[0], "approve": PRESSES[1]}


def script_chat_summary(summary: str, starter: str = "") -> None:
    PROVIDER.queues["ChatSummary"] = [ChatSummary(summary=summary, starter=starter)]


def weather_turn(
    client: TestClient,
    headers: dict[str, str],
    *,
    summary: str,
    starter: str = "",
    text: str = "weather in Tokyo",
    conversation_id: str | None = None,
) -> str:
    queue_turns(PROVIDER.queues, classification())
    script_chat_summary(summary, starter)
    script_weather_answer()
    chat = conversation_id or create(client, headers, text)["id"]
    send(client, headers, chat, text)
    return chat


def reply_ids(client: TestClient, headers: dict[str, str], conversation_id: str) -> list[str]:
    messages = stored_values(client, headers, conversation_id)["messages"]
    return [
        str(message.id)
        for message in messages
        if isinstance(message, AIMessage) and message.text.strip()
    ]


def test_cs_e2e_1_a_finished_typed_turn_updates_the_chat_summary(
    client: TestClient, user_a: dict[str, str]
) -> None:
    conversation_id = weather_turn(client, user_a, summary="Asked about Tokyo weather.")
    [first_reply] = reply_ids(client, user_a, conversation_id)
    first = stored_chat_summary(client, user_a, conversation_id)
    assert first is not None
    assert (first.summary, first.turn_id, first.turn_number) == (
        "Asked about Tokyo weather.",
        first_reply,
        1,
    )
    PROMPTS.clear()

    weather_turn(
        client,
        user_a,
        summary="Asked about Tokyo, then Oslo.",
        text="and Oslo?",
        conversation_id=conversation_id,
    )

    replies = reply_ids(client, user_a, conversation_id)
    second = stored_chat_summary(client, user_a, conversation_id)
    assert len(replies) == 2
    assert second is not None
    assert (second.summary, second.turn_id, second.turn_number) == (
        "Asked about Tokyo, then Oslo.",
        replies[-1],
        3,
    )
    assert second.turn_id != first.turn_id
    [prompt] = [text for text in PROMPTS if SUMMARY_PROMPT in text]
    assert "Asked about Tokyo weather." in prompt
    assert "and Oslo?" in prompt


def test_cs_e2e_2_a_weather_chat_gets_a_summary_and_one_starter(
    client: TestClient, user_a: dict[str, str]
) -> None:
    conversation_id = weather_turn(
        client, user_a, summary="Weather in Tokyo.", starter=CHAT_STARTER
    )

    row = stored_chat_summary(client, user_a, conversation_id)
    assert row is not None
    assert (row.summary, row.starter) == ("Weather in Tokyo.", CHAT_STARTER)
    assert starters_of(client, user_a) == {"enabled": True, "items": [CHAT_STARTER]}


def test_cs_e2e_3_the_new_chat_screen_orders_dedupes_and_limits_starters(
    client: TestClient, user_a: dict[str, str]
) -> None:
    oldest = weather_turn(client, user_a, summary="First.", starter="Starter from the oldest chat")
    weather_turn(client, user_a, summary="Second.", starter="Starter from the second chat")
    weather_turn(client, user_a, summary="Third.", starter="Starter from the third chat")
    weather_turn(
        client, user_a, summary="Fourth.", starter="plan another food trip to da nang in march!"
    )
    weather_turn(
        client,
        user_a,
        summary="Oldest, again.",
        starter="Plan another food trip to Da Nang in March",
        conversation_id=oldest,
    )
    row = stored_chat_summary(client, user_a, oldest)
    assert row is not None
    assert (row.starter, row.turn_number) == ("Plan another food trip to Da Nang in March", 3)

    items = starters_of(client, user_a)["items"]

    assert items == ["Plan another food trip to Da Nang in March", "Starter from the third chat"]
    assert len(items) <= 3
    assert "Starter from the second chat" not in items
    assert "Starter from the oldest chat" not in items


def test_cs_e2e_4_picking_a_chat_starter_opens_a_new_conversation(
    client: TestClient, user_a: dict[str, str]
) -> None:
    first = weather_turn(client, user_a, summary="Weather in Tokyo.", starter=CHAT_STARTER)
    before = detail_of(client, user_a, first)
    [picked] = starters_of(client, user_a)["items"]
    script_weather_answer()

    conversation_id, frames = run_turn(client, user_a, picked)

    assert picked == CHAT_STARTER
    assert conversation_id != first
    assert "".join(tokens_of(frames)) == ANSWER
    assert events_of(frames)[-2:] == ["pills", "done"]
    messages = detail_of(client, user_a, conversation_id)["messages"]
    assert [(message["role"], message["text"]) for message in messages] == [
        ("user", CHAT_STARTER),
        ("assistant", ANSWER),
    ]
    assert detail_of(client, user_a, first) == before
    listed = client.get("/conversations", headers=user_a).json()["items"]
    assert {item["id"] for item in listed} == {first, conversation_id}


def test_cs_e2e_5_a_normal_reply_shows_three_pills_one_of_each_kind(
    client: TestClient, user_a: dict[str, str]
) -> None:
    conversation_id = weather_turn(client, user_a, summary="Tokyo weather.")
    PROVIDER.queues["FollowUps"] = [
        FollowUps(
            deeper="Oslo in winter",
            earlier_topic="Back to Tokyo weather",
            new_topic="Plan a Lima trip",
        )
    ]
    script_weather_answer()
    PROMPTS.clear()

    frames = parse_frames(send(client, user_a, conversation_id, "weather in Oslo"))

    expected = [
        {"text": "Oslo in winter", "action": None},
        {"text": "Back to Tokyo weather", "action": None},
        {"text": "Plan a Lima trip", "action": None},
    ]
    assert events_of(frames)[-2:] == ["pills", "done"]
    assert frame_data(frames, "pills") == {"items": expected}
    assert detail_of(client, user_a, conversation_id)["messages"][-1]["pills"] == expected
    [prompt] = [text for text in PROMPTS if PILLS_PROMPT in text]
    assert "User: weather in Tokyo" in prompt
    assert "User: weather in Oslo" in prompt


def test_cs_e2e_6_a_plan_card_reply_keeps_approve_reject_and_change_requests(
    client: TestClient, user_a: dict[str, str]
) -> None:
    script_demo()

    conversation_id, frames = run_turn(client, user_a, TRIP_TEXT)

    assert "plan_card" in events_of(frames)
    assert frame_data(frames, "pills") == {"items": CARD_PILLS}
    assert [item["action"] for item in CARD_PILLS] == ["approve", "reject", None, None]
    assert not any(PILLS_PROMPT in prompt for prompt in PROMPTS)
    assert detail_of(client, user_a, conversation_id)["messages"][-1]["pills"] == CARD_PILLS


def test_cs_e2e_7_with_the_switch_off_no_summary_is_built_and_no_chat_starter_shows(
    client: TestClient, user_a: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    conversation_id = weather_turn(
        client, user_a, summary="Weather in Tokyo.", starter=CHAT_STARTER
    )
    kept = stored_chat_summary(client, user_a, conversation_id)
    assert kept is not None
    set_starters(client, user_a, False)
    spy = spy_on_hand_offs(monkeypatch)
    PROMPTS.clear()

    weather_turn(
        client,
        user_a,
        summary="Must not be stored.",
        starter="Must not show",
        text="and tomorrow",
        conversation_id=conversation_id,
    )

    assert spy.calls == []
    assert chat_summary_calls() == 0
    assert stored_chat_summary(client, user_a, conversation_id) == kept
    assert starters_of(client, user_a) == {"enabled": False, "items": []}


def test_cs_e2e_8_turning_the_switch_back_on_brings_the_kept_starters_back(
    client: TestClient, user_a: dict[str, str]
) -> None:
    conversation_id = weather_turn(
        client, user_a, summary="Weather in Tokyo.", starter=CHAT_STARTER
    )
    set_starters(client, user_a, False)
    weather_turn(
        client,
        user_a,
        summary="Must not be stored.",
        starter="Must not show",
        text="and tomorrow",
        conversation_id=conversation_id,
    )
    assert starters_of(client, user_a) == {"enabled": False, "items": []}

    set_starters(client, user_a, True)

    assert starters_of(client, user_a) == {"enabled": True, "items": [CHAT_STARTER]}
    weather_turn(
        client,
        user_a,
        summary="Tokyo, then Oslo.",
        starter="Plan Oslo",
        text="and Oslo?",
        conversation_id=conversation_id,
    )
    row = stored_chat_summary(client, user_a, conversation_id)
    assert row is not None
    assert (row.summary, row.starter) == ("Tokyo, then Oslo.", "Plan Oslo")
    assert starters_of(client, user_a)["items"] == ["Plan Oslo"]


def test_cs_e2e_9_clearing_the_suggestion_history_removes_chat_starters_only(
    client: TestClient, user_a: dict[str, str]
) -> None:
    kept = [
        weather_turn(client, user_a, summary=f"Chat {number}.", starter=f"Starter {number}")
        for number in range(3)
    ]
    saved_before_the_change = create(client, user_a, "weather in Tokyo")["id"]
    save_checkpoint_holding_summarized(client, user_a, saved_before_the_change)
    ids = [*kept, saved_before_the_change]
    assert len(starters_of(client, user_a)["items"]) == 3
    before = [detail_of(client, user_a, conversation_id) for conversation_id in ids]

    clear_starters(client, user_a)

    assert starters_of(client, user_a) == {"enabled": True, "items": []}
    assert [stored_chat_summary(client, user_a, chat) for chat in ids] == [None] * len(ids)
    assert [detail_of(client, user_a, conversation_id) for conversation_id in ids] == before
    listed = client.get("/conversations", headers=user_a).json()["items"]
    assert {item["id"] for item in listed} == set(ids)
    script_weather_answer()

    frames = parse_frames(send(client, user_a, saved_before_the_change, "and tomorrow"))

    assert events_of(frames)[-2:] == ["pills", "done"]
    assert "notice" not in events_of(frames)
    assert "".join(tokens_of(frames)) == ANSWER
    reopened = detail_of(client, user_a, saved_before_the_change)
    assert [message["text"] for message in reopened["messages"]] == [
        "weather in Tokyo",
        ANSWER,
        "and tomorrow",
        ANSWER,
    ]


TRIP_STARTER = "Plan another 3 days in Tokyo from Singapore"
OLD_TRIP_TABLE_SQL = """
CREATE TABLE trip_summaries (
    conversation_id uuid PRIMARY KEY REFERENCES conversations (id),
    user_id uuid NOT NULL,
    destination text NOT NULL,
    start_date date,
    end_date date,
    trip_type text,
    preferences text[] NOT NULL DEFAULT '{}' CHECK (cardinality(preferences) <= 3),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ix_trip_summaries_user_id_updated_at ON trip_summaries (user_id, updated_at DESC);
"""
OLD_TRIP_ROW_SQL = """
INSERT INTO trip_summaries (conversation_id, user_id, destination) VALUES (%s, %s, %s)
"""
OLD_TRIP_TABLE_PRESENT_SQL = "SELECT to_regclass('trip_summaries') IS NOT NULL AS present"


async def old_trip_table_present(connection: AsyncConnection[DictRow]) -> bool:
    cursor = await connection.execute(OLD_TRIP_TABLE_PRESENT_SQL)
    row = await cursor.fetchone()
    assert row is not None
    return bool(row["present"])


def test_cs_e2e_19_a_trip_plan_chat_gets_a_chat_starter_and_an_old_trip_summary_gives_none(
    client: TestClient, user_a: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    uid = UUID(user_a[USER_HEADER])
    older_chat = create(client, user_a, "Kyoto in spring")["id"]
    schema = main_module.SCHEMA_PATH.read_text(encoding="utf-8")

    async def keep_an_old_trip_summary_then_start_up() -> tuple[bool, bool]:
        async with app.state.pool.connection() as connection:
            await connection.execute(OLD_TRIP_TABLE_SQL)
            await connection.execute(OLD_TRIP_ROW_SQL, (UUID(older_chat), uid, "Kyoto"))
            kept = await old_trip_table_present(connection)
            await connection.execute(schema)
            return kept, await old_trip_table_present(connection)

    assert client.portal is not None
    assert client.portal.call(keep_an_old_trip_summary_then_start_up) == (True, False)
    assert starters_of(client, user_a) == {"enabled": True, "items": []}
    spy = spy_on_hand_offs(monkeypatch)
    script_demo()
    script_chat_summary("Planned 3 days in Tokyo from Singapore.", TRIP_STARTER)

    trip_chat, frames = run_turn(client, user_a, TRIP_TEXT)

    events = events_of(frames)
    assert events[-1] == "done"
    assert events.count("plan_card") == events.count("pills") == 1
    assert events.index("plan_card") < events.index("pills")
    assert frame_data(frames, "pills") == {"items": CARD_PILLS}
    [reply] = reply_ids(client, user_a, trip_chat)
    [(handed_uid, handed_chat, turn)] = spy.calls
    assert (handed_uid, handed_chat) == (uid, UUID(trip_chat))
    assert (turn.reply_id, turn.turn_number, turn.question) == (reply, 1, TRIP_TEXT)
    assert turn.answer.startswith("Here is your 3-day plan for Tokyo")
    row = stored_chat_summary(client, user_a, trip_chat)
    assert row is not None
    assert (row.summary, row.starter, row.turn_id, row.turn_number) == (
        "Planned 3 days in Tokyo from Singapore.",
        TRIP_STARTER,
        reply,
        1,
    )
    items = starters_of(client, user_a)["items"]
    assert items == [TRIP_STARTER]
    assert not any("Kyoto" in item for item in items)
    assert stored_chat_summary(client, user_a, older_chat) is None


@pytest.mark.parametrize("trouble", ["slow", "failing"])
def test_cs_e2e_10_a_slow_or_failing_summarizer_never_holds_up_the_user(
    client: TestClient, user_a: dict[str, str], trouble: str
) -> None:
    weather_turn(client, user_a, summary="Kept earlier.", starter=CHAT_STARTER)
    as_today = starters_of(client, user_a)
    assert as_today == {"enabled": True, "items": [CHAT_STARTER]}
    conversation_id = weather_turn(client, user_a, summary="Weather in Tokyo.")
    kept = stored_chat_summary(client, user_a, conversation_id)
    assert kept is not None
    assert starters_of(client, user_a) == as_today
    queue_turns(PROVIDER.queues, classification())
    script_weather_answer()
    PROVIDER.queues["FollowUps"] = [RuntimeError("pills down")]
    if trouble == "slow":
        PROVIDER.delays["low"] = SLOW_HELPER_SECONDS
    else:
        PROVIDER.queues["ChatSummary"] = [RuntimeError("helper down")]

    frames = parse_frames(post_turn(client, user_a, conversation_id, "and tomorrow"))

    assert events_of(frames)[-2:] == ["pills", "done"]
    assert "notice" not in events_of(frames)
    fallback = [{"text": text, "action": None} for text in FALLBACK]
    assert frame_data(frames, "pills") == {"items": fallback}
    assert stored_chat_summary(client, user_a, conversation_id) == kept
    assert starters_of(client, user_a) == as_today
    drain_summaries(client)
    settled = stored_chat_summary(client, user_a, conversation_id)
    assert settled is not None
    assert (settled.turn_id != kept.turn_id) is (trouble == "slow")
    assert starters_of(client, user_a) == as_today


def test_cs_e2e_11_one_helper_call_per_turn_and_none_on_the_new_chat_screen(
    client: TestClient, user_a: dict[str, str]
) -> None:
    conversation_id = weather_turn(client, user_a, summary="Tokyo.", starter="Plan Tokyo")
    PROMPTS.clear()
    PROVIDER.model_calls.clear()

    weather_turn(
        client,
        user_a,
        summary="Tokyo, then Oslo.",
        starter=CHAT_STARTER,
        text="and Oslo?",
        conversation_id=conversation_id,
    )

    assert chat_summary_calls() == 1
    assert PROVIDER.model_calls.count("low") == 1
    row = stored_chat_summary(client, user_a, conversation_id)
    assert row is not None
    assert (row.summary, row.starter) == ("Tokyo, then Oslo.", CHAT_STARTER)
    PROMPTS.clear()
    PROVIDER.model_calls.clear()

    for _ in range(3):
        assert starters_of(client, user_a)["items"] == [CHAT_STARTER]

    assert PROVIDER.model_calls == []
    assert PROMPTS == []


def test_cs_e2e_12_a_long_summary_stays_short(client: TestClient, user_a: dict[str, str]) -> None:
    long_summary = "The user is weighing a long list of places to visit. " * 60

    conversation_id = weather_turn(client, user_a, summary=long_summary, starter=CHAT_STARTER)

    row = stored_chat_summary(client, user_a, conversation_id)
    assert row is not None
    assert 0 < len(row.summary) <= MAX_SUMMARY_LENGTH
    assert long_summary.startswith(row.summary)


def test_cs_e2e_13_another_users_starters_never_show(
    client: TestClient, user_a: dict[str, str], user_b: dict[str, str]
) -> None:
    chat_a = weather_turn(client, user_a, summary="A.", starter="Starter that belongs to user A")
    assert starters_of(client, user_a)["items"] == ["Starter that belongs to user A"]

    assert starters_of(client, user_b) == {"enabled": True, "items": []}
    assert stored_chat_summary(client, user_b, chat_a) is None
    weather_turn(client, user_b, summary="B.", starter="Starter that belongs to user B")

    assert starters_of(client, user_b)["items"] == ["Starter that belongs to user B"]
    assert starters_of(client, user_a)["items"] == ["Starter that belongs to user A"]


async def cut_before_done(headers: dict[str, str], conversation_id: str, text: str) -> list[str]:
    uid = UUID(headers[USER_HEADER])
    conversation = await conversations_repository.get_for_user(
        app.state.pool, UUID(conversation_id), uid
    )
    assert conversation is not None
    request = cast("Request", SimpleNamespace(app=app))
    turn_input = cast(
        "PlannerState", {"messages": [HumanMessage(text)], "remember": True, "profile": None}
    )
    events = cast(
        "AsyncGenerator[Any]",
        stream_turn(
            request,
            conversation,
            CurrentUser(uid=uid, oid="test-oid"),
            anthropic.APIError,
            turn_input,
            True,
        ),
    )
    seen: list[str] = []
    async for event in events:
        seen.append(str(event.event))
        if event.event == "pills":
            break
    await events.aclose()
    return seen


def play_uncounted_turn(
    client: TestClient, headers: dict[str, str], conversation_id: str, kind: str
) -> None:
    if kind == "off_topic":
        queue_turns(PROVIDER.queues, classification(verdict="off_topic"))
        send(client, headers, conversation_id, MESSAGES["off_topic"])
    elif kind == "notice":
        PROVIDER.queues["Classification"] = [RuntimeError("boom")]
        send(client, headers, conversation_id, "and tomorrow")
    elif kind == "disconnect":
        script_weather_answer()
        assert client.portal is not None
        seen = client.portal.call(cut_before_done, headers, conversation_id, "and tomorrow")
        assert seen[-1] == "pills"
        assert "done" not in seen
        drain_summaries(client)
    else:
        PROVIDER.scripts["medium"].append(AIMessage("What would you like to change?"))
        send(client, headers, conversation_id, "Press", PRESS_BY_KIND[kind])


@pytest.mark.parametrize("kind", ["off_topic", "reject", "approve", "notice", "disconnect"])
def test_cs_e2e_14_turns_that_do_not_count_leave_the_summary_unchanged(
    client: TestClient, user_a: dict[str, str], monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    conversation_id = weather_turn(
        client, user_a, summary="Weather in Tokyo.", starter=CHAT_STARTER
    )
    kept = stored_chat_summary(client, user_a, conversation_id)
    assert kept is not None
    script_chat_summary("Must not replace the kept summary.", "Must not show")
    spy = spy_on_hand_offs(monkeypatch)
    PROMPTS.clear()

    play_uncounted_turn(client, user_a, conversation_id, kind)

    assert spy.calls == []
    assert chat_summary_calls() == 0
    assert stored_chat_summary(client, user_a, conversation_id) == kept
    assert starters_of(client, user_a)["items"] == [CHAT_STARTER]


@pytest.mark.parametrize(
    "earlier",
    ["Try a Lisbon trip", ""],
    ids=["a second new topic", "a blank slot"],
)
def test_cs_e2e_15_with_no_earlier_topic_there_are_still_three_pills(
    client: TestClient, user_a: dict[str, str], earlier: str
) -> None:
    PROVIDER.queues["FollowUps"] = [
        FollowUps(
            deeper="What should I pack for Tokyo?",
            earlier_topic=earlier,
            new_topic="Find a hotel in Rome",
        )
    ]
    script_weather_answer()

    _, frames = run_turn(client, user_a, "weather in Tokyo")

    items = frame_data(frames, "pills")["items"]
    assert [item["text"] for item in items] == [
        "What should I pack for Tokyo?",
        earlier or FALLBACK[0],
        "Find a hotel in Rome",
    ]
    assert all(item["action"] is None for item in items)
    [prompt] = [text for text in PROMPTS if PILLS_PROMPT in text]
    assert "User: weather in Tokyo" in prompt


HELD_TURN_ANSWERS = {
    "weather in Tokyo": ChatSummary(summary="Covers turn one.", starter="Starter one"),
    "and Oslo?": ChatSummary(summary="Covers turns one and two.", starter="Starter two"),
    "and Lima?": ChatSummary(summary="Covers turns one and three.", starter="Starter three"),
    "and Rome?": ChatSummary(summary="Covers turns one to four.", starter="Starter four"),
}


def current_question_of(prompt: str) -> str:
    block = prompt.rsplit("<current_turn>", 1)[1].split("</current_turn>", 1)[0]
    return next(
        line.removeprefix("User: ") for line in block.splitlines() if line.startswith("User: ")
    )


class SummaryGate:
    def __init__(self, holding: frozenset[str]) -> None:
        self.holding = holding
        self.held: list[str] = []
        self.reached = asyncio.Event()
        self.opened = asyncio.Event()

    def wait_until_held(self, client: TestClient) -> None:
        async def arrival() -> None:
            await asyncio.wait_for(self.reached.wait(), STOP_BUDGET_SECONDS)

        assert client.portal is not None
        client.portal.call(arrival)

    def release(self, client: TestClient) -> None:
        assert client.portal is not None
        client.portal.call(self.opened.set)


def hold_summaries(monkeypatch: pytest.MonkeyPatch, *questions: str) -> SummaryGate:
    gate = SummaryGate(frozenset(questions))
    other_calls = PROVIDER.structured

    async def answer(messages: Any) -> BaseModel:
        prompt = prompt_text(messages)
        PROMPTS.append(prompt)
        question = current_question_of(prompt)
        if question in gate.holding:
            gate.held.append(prompt)
            if len(gate.held) == len(gate.holding):
                gate.reached.set()
            await gate.opened.wait()
        return HELD_TURN_ANSWERS[question]

    def structured(model: BaseChatModel, schema: type[BaseModel]) -> Runnable[Any, Any]:
        if schema is ChatSummary:
            return RunnableLambda(answer)
        return other_calls(model, schema)

    monkeypatch.setattr(PROVIDER, "structured", structured)
    return gate


def wait_for_chat_summary(
    client: TestClient, headers: dict[str, str], conversation_id: str
) -> ChatSummaryRow:
    deadline = time.monotonic() + STOP_BUDGET_SECONDS
    while time.monotonic() < deadline:
        row = stored_chat_summary(client, headers, conversation_id)
        if row is not None:
            return row
        time.sleep(0.02)
    pytest.fail("the chat summary was never stored")


def test_cs_e2e_16_two_close_turns_share_a_previous_summary_and_the_next_turn_corrects_it(
    client: TestClient, user_a: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    spy = spy_on_hand_offs(monkeypatch)
    conversation_id = weather_turn(
        client, user_a, summary="Covers turn one.", starter="Starter one"
    )
    first = stored_chat_summary(client, user_a, conversation_id)
    assert first is not None
    gate = hold_summaries(monkeypatch, "and Oslo?", "and Lima?")
    try:
        for question in ("and Oslo?", "and Lima?"):
            script_weather_answer()
            frames = parse_frames(post_turn(client, user_a, conversation_id, question))
            assert events_of(frames)[-2:] == ["pills", "done"]
        gate.wait_until_held(client)
        assert stored_chat_summary(client, user_a, conversation_id) == first
        assert len(gate.held) == 2
        for prompt in gate.held:
            assert tag("previous_summary", "Covers turn one.") in prompt
    finally:
        gate.release(client)
    drain_summaries(client)
    replies = reply_ids(client, user_a, conversation_id)
    stale = stored_chat_summary(client, user_a, conversation_id)
    assert len(replies) == 3
    assert stale is not None
    assert (stale.summary, stale.turn_id, stale.turn_number) == (
        "Covers turns one and three.",
        replies[2],
        5,
    )
    script_weather_answer()

    frames = parse_frames(send(client, user_a, conversation_id, "and Rome?"))

    assert events_of(frames)[-2:] == ["pills", "done"]
    replies = reply_ids(client, user_a, conversation_id)
    corrected = stored_chat_summary(client, user_a, conversation_id)
    assert len(replies) == 4
    assert corrected is not None
    assert (corrected.summary, corrected.turn_id, corrected.turn_number) == (
        "Covers turns one to four.",
        replies[3],
        7,
    )
    [prompt] = [
        text
        for text in PROMPTS
        if SUMMARY_PROMPT in text and current_question_of(text) == "and Rome?"
    ]
    assert tag("previous_summary", "Covers turns one and three.") in prompt
    for question in ("weather in Tokyo", "and Oslo?", "and Lima?"):
        assert question in prompt
    assert [turn.turn_number for _, _, turn in spy.calls] == [1, 3, 5, 7]


def stopping_app() -> FastAPI:
    probe = FastAPI(lifespan=main_module.lifespan)
    probe.include_router(starters_router)
    probe.include_router(conversations_router)
    probe.dependency_overrides[get_current_user] = fake_current_user
    probe.dependency_overrides[get_user_reader] = fake_user_reader
    return probe


def stopping_client(probe: FastAPI) -> TestClient:
    return TestClient(probe, backend_options={"loop_factory": asyncio.SelectorEventLoop})


def hang_on_summaries(monkeypatch: pytest.MonkeyPatch) -> None:
    other_calls = PROVIDER.structured

    async def never_answers(_: Any) -> BaseModel:
        await asyncio.Event().wait()
        return ChatSummary(summary="", starter="")

    def structured(model: BaseChatModel, schema: type[BaseModel]) -> Runnable[Any, Any]:
        if schema is ChatSummary:
            return RunnableLambda(never_answers)
        return other_calls(model, schema)

    monkeypatch.setattr(PROVIDER, "structured", structured)


def test_cs_e2e_17_a_normal_shutdown_finishes_the_summary_work_first(
    client: TestClient, user_a: dict[str, str]
) -> None:
    conversation_id = weather_turn(
        client, user_a, summary="Weather in Tokyo.", starter=CHAT_STARTER
    )
    kept = stored_chat_summary(client, user_a, conversation_id)
    assert kept is not None
    script_chat_summary("Tokyo, then tomorrow.", "Plan tomorrow in Tokyo")
    script_weather_answer()
    PROVIDER.delays["low"] = SLOW_HELPER_SECONDS
    probe = stopping_app()

    with stopping_client(probe) as running:
        frames = parse_frames(post_turn(running, user_a, conversation_id, "and tomorrow"))
        assert events_of(frames)[-2:] == ["pills", "done"]
        assert stored_chat_summary(client, user_a, conversation_id) == kept

    row = stored_chat_summary(client, user_a, conversation_id)
    assert row is not None
    assert (row.summary, row.starter) == ("Tokyo, then tomorrow.", "Plan tomorrow in Tokyo")
    assert row.turn_id != kept.turn_id


def test_cs_e2e_18_a_hung_summary_job_is_cut_off_at_shutdown(
    client: TestClient,
    user_a: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    conversation_id = weather_turn(
        client, user_a, summary="Weather in Tokyo.", starter=CHAT_STARTER
    )
    kept = stored_chat_summary(client, user_a, conversation_id)
    assert kept is not None
    monkeypatch.setattr(runner_module, "SUMMARY_TIMEOUT_SECONDS", HUNG_LIMIT_SECONDS)
    hang_on_summaries(monkeypatch)
    script_weather_answer()
    probe = stopping_app()

    with stopping_client(probe) as running:
        frames = parse_frames(post_turn(running, user_a, conversation_id, "and tomorrow"))
        assert events_of(frames)[-2:] == ["pills", "done"]
        asked_to_stop = time.monotonic()
    stopped_after = time.monotonic() - asked_to_stop

    assert stopped_after < STOP_BUDGET_SECONDS
    assert stored_chat_summary(client, user_a, conversation_id) == kept
    timeouts = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING and "timed out" in record.getMessage()
    ]
    assert len(timeouts) == 1


def test_cs_e2e_20_an_older_turns_late_summary_never_replaces_a_newer_one(
    client: TestClient, user_a: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    spy = spy_on_hand_offs(monkeypatch)
    gate = hold_summaries(monkeypatch, "weather in Tokyo")
    conversation_id = create(client, user_a, "weather in Tokyo")["id"]
    try:
        script_weather_answer()
        first = parse_frames(post_turn(client, user_a, conversation_id, "weather in Tokyo"))
        assert events_of(first)[-2:] == ["pills", "done"]
        gate.wait_until_held(client)
        script_weather_answer()
        second = parse_frames(post_turn(client, user_a, conversation_id, "and Oslo?"))
        assert events_of(second)[-2:] == ["pills", "done"]
        newer = wait_for_chat_summary(client, user_a, conversation_id)
        replies = reply_ids(client, user_a, conversation_id)
        assert len(replies) == 2
        assert (newer.summary, newer.turn_id, newer.turn_number) == (
            "Covers turns one and two.",
            replies[1],
            3,
        )
    finally:
        gate.release(client)
    drain_summaries(client)

    [late] = gate.held
    assert current_question_of(late) == "weather in Tokyo"
    assert stored_chat_summary(client, user_a, conversation_id) == newer
    assert [turn.turn_number for _, _, turn in spy.calls] == [1, 3]
