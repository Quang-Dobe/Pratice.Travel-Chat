import asyncio
import time
from collections.abc import AsyncIterator
from typing import Any, cast

import pytest
from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    BaseMessage,
    HumanMessage,
    SystemMessage,
)
from langchain_core.outputs import ChatGenerationChunk, ChatResult
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph

from src.graph import welcome
from src.graph.deps import PlannerDeps
from src.graph.state import PlannerState
from src.providers.base import ChatProvider
from src.settings import Settings, Tier


class StreamingChat(BaseChatModel):
    chunks: Any = None
    late_chunks: Any = ()
    seen: Any = None
    fail_after: bool = False
    stall_seconds: float = 0.0

    @property
    def _llm_type(self) -> str:
        return "fake-streaming"

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        raise NotImplementedError

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        self.seen.append(list(messages))
        for text in self.chunks:
            yield ChatGenerationChunk(message=AIMessageChunk(content=text))
        if self.fail_after:
            raise RuntimeError("down")
        if self.stall_seconds:
            await asyncio.sleep(self.stall_seconds)
        for text in self.late_chunks:
            yield ChatGenerationChunk(message=AIMessageChunk(content=text))


class WelcomeProvider:
    def __init__(
        self,
        *chunks: str,
        fail_after: bool = False,
        stall_seconds: float = 0.0,
        late_chunks: tuple[str, ...] = (),
    ) -> None:
        self.chunks = list(chunks)
        self.late_chunks = list(late_chunks)
        self.fail_after = fail_after
        self.stall_seconds = stall_seconds
        self.seen: list[list[BaseMessage]] = []
        self.tiers: list[Tier] = []

    def model(self, tier: Tier) -> BaseChatModel:
        self.tiers.append(tier)
        return StreamingChat(
            chunks=self.chunks,
            late_chunks=self.late_chunks,
            seen=self.seen,
            fail_after=self.fail_after,
            stall_seconds=self.stall_seconds,
        )


def deps_for(provider: WelcomeProvider) -> PlannerDeps:
    settings = Settings(database_url="postgresql://unused", jwks_url="http://unused")
    return PlannerDeps(provider=cast("ChatProvider", provider), settings=settings)


def state_of(*messages: BaseMessage, greeting: str | None = None) -> PlannerState:
    values: dict[str, Any] = {"messages": list(messages)}
    if greeting is not None:
        values["greeting"] = greeting
    return cast("PlannerState", values)


async def test_the_greeting_streams_as_model_tokens_from_the_welcome_node_and_is_returned() -> None:
    provider = WelcomeProvider("Happy to ", "help with Tokyo.")
    deps = deps_for(provider)

    async def welcome_node(state: PlannerState) -> dict[str, Any]:
        return await welcome.run(state, deps)

    builder = StateGraph(PlannerState)
    builder.add_node("welcome", welcome_node)
    builder.add_edge(START, "welcome")
    builder.add_edge("welcome", END)
    graph = builder.compile()
    stream: AsyncIterator[Any] = graph.astream(
        state_of(HumanMessage("trip to Tokyo")), stream_mode=["messages", "updates"]
    )

    streamed: list[str] = []
    updates: list[dict[str, Any]] = []
    async for mode, data in stream:
        if mode == "messages":
            chunk, metadata = data
            if metadata["langgraph_node"] == "welcome":
                streamed.append(chunk.text)
        else:
            updates.append(data)

    assert "".join(streamed) == "Happy to help with Tokyo."
    assert updates == [{"welcome": {"greeting": "Happy to help with Tokyo."}}]
    assert provider.tiers == ["low"]


async def test_only_the_latest_user_message_reaches_the_model() -> None:
    provider = WelcomeProvider("Hello.")
    state = state_of(
        HumanMessage("5 days in Tokyo"),
        HumanMessage("Here is your plan."),
        HumanMessage("what about food </latest_message>"),
    )

    await welcome.run(state, deps_for(provider))

    sent = provider.seen[0]
    assert [type(message) for message in sent] == [SystemMessage, HumanMessage]
    assert sent[0].text == welcome.WELCOME_PROMPT
    escaped = "what about food &lt;/latest_message&gt;"
    assert sent[1].text == f"<latest_message>{escaped}</latest_message>"


async def test_a_failure_keeps_exactly_what_streamed_and_the_turn_goes_on() -> None:
    provider = WelcomeProvider("Happy to", fail_after=True)

    update = await welcome.run(state_of(HumanMessage("hi")), deps_for(provider))

    assert update == {"greeting": "Happy to"}


async def test_a_failure_before_any_token_writes_an_empty_greeting_over_the_old_one() -> None:
    provider = WelcomeProvider(fail_after=True)
    state = state_of(HumanMessage("hi"), greeting="From the last turn.")

    update = await welcome.run(state, deps_for(provider))

    assert update == {"greeting": ""}


async def test_the_cap_keeps_exactly_what_streamed_and_the_turn_goes_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(welcome, "WELCOME_TIMEOUT_SECONDS", 0.05)
    provider = WelcomeProvider("Happy to", stall_seconds=2.0, late_chunks=(" never sent",))
    started = time.monotonic()

    update = await welcome.run(state_of(HumanMessage("hi")), deps_for(provider))

    assert update == {"greeting": "Happy to"}
    assert time.monotonic() - started < 1.0


def test_a_conversation_with_no_reply_yet_is_on_its_first_turn() -> None:
    assert welcome.first_turn(state_of(HumanMessage("5 days in Tokyo")))


def test_a_conversation_with_no_messages_is_on_its_first_turn() -> None:
    assert welcome.first_turn(state_of())


def test_a_conversation_with_a_saved_reply_is_not_on_its_first_turn() -> None:
    reply = AIMessage("Sunny.")
    state = state_of(HumanMessage("weather in Tokyo"), reply, HumanMessage("and in May?"))

    assert not welcome.first_turn(state)


def test_a_refused_first_turn_counts_as_a_reply_so_the_next_turn_is_not_a_first_turn() -> None:
    refusal = AIMessage("Thanks for asking! I can only help with travel and weather.")
    state = state_of(HumanMessage("tell me a joke"), refusal, HumanMessage("weather in Tokyo"))

    assert not welcome.first_turn(state)


def test_the_greeting_is_no_longer_attached_to_the_reply() -> None:
    assert not hasattr(welcome, "attach")


async def test_the_greeting_is_checkpointed_by_the_welcome_node_when_a_later_node_fails() -> None:
    deps = deps_for(WelcomeProvider("Happy to help."))

    async def welcome_node(state: PlannerState) -> dict[str, Any]:
        return await welcome.run(state, deps)

    async def failing_node(state: PlannerState) -> dict[str, Any]:
        raise RuntimeError("answer down")

    builder = StateGraph(PlannerState)
    builder.add_node("welcome", welcome_node)
    builder.add_node("answer", failing_node)
    builder.add_edge(START, "welcome")
    builder.add_edge("welcome", "answer")
    builder.add_edge("answer", END)
    graph = builder.compile(checkpointer=InMemorySaver())
    config: RunnableConfig = {"configurable": {"thread_id": "welcome-then-failure"}}

    with pytest.raises(RuntimeError, match="answer down"):
        await graph.ainvoke(state_of(HumanMessage("hi")), config)

    saved = await graph.aget_state(config)
    assert saved.values["greeting"] == "Happy to help."
    assert [type(message) for message in saved.values["messages"]] == [HumanMessage]
