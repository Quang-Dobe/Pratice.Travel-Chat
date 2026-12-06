import asyncio
from collections.abc import Iterator
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from psycopg import AsyncConnection
from psycopg.rows import DictRow
from testcontainers.community.postgres import PostgresContainer

from src import main as main_module
from src.auth import CurrentUser, get_current_user
from src.chat_summary import repository as chat_repository
from src.chat_summary.repository import ChatSummaryRow
from src.main import DictRowPool, app
from src.settings import Settings, get_settings
from src.starters.pills import MAX_STARTERS, distinct_starters
from src.utils.tools import Tools

USER_HEADER = "x-test-uid"
TRIP_TABLE_SQL = """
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
TRIP_ROW_SQL = """
INSERT INTO trip_summaries (conversation_id, user_id, destination) VALUES (%s, %s, %s)
"""
TRIP_TABLE_PRESENT_SQL = "SELECT to_regclass('trip_summaries') IS NOT NULL AS present"


def test_distinct_keeps_the_order_and_the_texts_as_they_are() -> None:
    assert distinct_starters(["Chat one", "Chat two"]) == ["Chat one", "Chat two"]


@pytest.mark.parametrize(
    "copy",
    [
        "PLAN ROME",
        "plan rome.",
        "Plan Rome!",
        "Plan Rome?!",
        "Plan Rome…",
        "Plan Rome...",
        "Plan Rome . ",
        "  Plan   Rome  ",
        "plan\trome",
    ],
)
def test_distinct_drops_a_near_duplicate_and_keeps_the_first_copy(copy: str) -> None:
    assert distinct_starters(["Plan Rome", copy]) == ["Plan Rome"]
    assert distinct_starters([copy, "Plan Rome"]) == [copy]


@pytest.mark.parametrize("other", ["Plan Rome in May", "Plan Oslo", "Plan. Rome"])
def test_distinct_keeps_texts_that_differ_beyond_case_space_and_trailing_marks(other: str) -> None:
    assert distinct_starters(["Plan Rome", other]) == ["Plan Rome", other]


def test_distinct_drops_a_repeat_inside_the_list() -> None:
    assert distinct_starters(["Plan Rome", "plan rome.", "PLAN ROME"]) == ["Plan Rome"]


def test_distinct_drops_blank_texts() -> None:
    assert distinct_starters(["", "   ", "Plan Rome", "\n"]) == ["Plan Rome"]


def test_distinct_stops_at_three() -> None:
    assert MAX_STARTERS == 3
    assert distinct_starters(["A", "B", "C", "D", "E"]) == ["A", "B", "C"]


def test_distinct_cap_counts_only_the_kept_texts() -> None:
    assert distinct_starters(["A", "a", "B", "b!", "C", "D"]) == ["A", "B", "C"]


def test_distinct_of_nothing_is_empty() -> None:
    assert distinct_starters([]) == []


async def fake_load_tools(settings: Settings) -> Tools:
    return Tools()


def fake_make_provider(settings: Settings) -> None:
    return None


def fake_current_user(request: Request) -> CurrentUser:
    return CurrentUser(uid=UUID(request.headers[USER_HEADER]), oid="test-oid")


@pytest.fixture(scope="module")
def database_url() -> Iterator[str]:
    with PostgresContainer("postgres:17-alpine") as postgres:
        yield postgres.get_connection_url().replace("+psycopg2", "")


@pytest.fixture(scope="module")
def client(database_url: str) -> Iterator[TestClient]:
    patch = pytest.MonkeyPatch()
    patch.setenv("DATABASE_URL", database_url)
    patch.setenv("JWKS_URL", "http://unused/jwks.json")
    patch.setattr(main_module, "make_provider", fake_make_provider)
    patch.setattr(main_module, "load_tools", fake_load_tools)
    get_settings.cache_clear()
    app.dependency_overrides[get_current_user] = fake_current_user
    try:
        with TestClient(
            app, backend_options={"loop_factory": asyncio.SelectorEventLoop}
        ) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        get_settings.cache_clear()
        patch.undo()


@pytest.fixture
def user_a() -> dict[str, str]:
    return {USER_HEADER: str(uuid4())}


@pytest.fixture
def user_b() -> dict[str, str]:
    return {USER_HEADER: str(uuid4())}


def pool() -> DictRowPool:
    current: DictRowPool = app.state.pool
    return current


def new_chat(client: TestClient, headers: dict[str, str]) -> str:
    created = client.post("/conversations", json={"text": "A chat"}, headers=headers)
    assert created.status_code == 201
    conversation_id: str = created.json()["id"]
    return conversation_id


def keep_starter(
    client: TestClient, headers: dict[str, str], conversation_id: str, starter: str
) -> None:
    async def save() -> bool:
        return await chat_repository.upsert(
            pool(),
            UUID(conversation_id),
            UUID(headers[USER_HEADER]),
            summary=f"Summary of {starter}",
            starter=starter,
            turn_id="turn-1",
            turn_number=1,
        )

    assert client.portal is not None
    assert client.portal.call(save)


def kept_chat(client: TestClient, headers: dict[str, str], starter: str) -> str:
    conversation_id = new_chat(client, headers)
    keep_starter(client, headers, conversation_id, starter)
    return conversation_id


def chat_summary(
    client: TestClient, headers: dict[str, str], conversation_id: str
) -> ChatSummaryRow | None:
    assert client.portal is not None
    return client.portal.call(
        chat_repository.get, pool(), UUID(conversation_id), UUID(headers[USER_HEADER])
    )


def starters(client: TestClient, headers: dict[str, str]) -> dict[str, Any]:
    response = client.get("/conversations/starters", headers=headers)
    assert response.status_code == 200
    body: dict[str, Any] = response.json()
    return body


def conversation_ids(client: TestClient, headers: dict[str, str]) -> set[str]:
    response = client.get("/conversations", headers=headers)
    assert response.status_code == 200
    return {item["id"] for item in response.json()["items"]}


async def trip_table_present(connection: AsyncConnection[DictRow]) -> bool:
    cursor = await connection.execute(TRIP_TABLE_PRESENT_SQL)
    row = await cursor.fetchone()
    assert row is not None
    return bool(row["present"])


def test_fresh_user_is_enabled_with_no_items(client: TestClient, user_a: dict[str, str]) -> None:
    assert starters(client, user_a) == {"enabled": True, "items": []}


def test_a_kept_chat_starter_is_the_one_item(client: TestClient, user_a: dict[str, str]) -> None:
    kept_chat(client, user_a, "Compare Oslo and Bergen")

    assert starters(client, user_a) == {"enabled": True, "items": ["Compare Oslo and Bergen"]}


def test_disabled_returns_no_items_and_can_be_re_enabled(
    client: TestClient, user_a: dict[str, str]
) -> None:
    kept_chat(client, user_a, "Compare Oslo and Bergen")

    off = client.put("/conversations/starters/setting", json={"enabled": False}, headers=user_a)

    assert off.status_code == 200
    assert off.json() == {"enabled": False}
    assert starters(client, user_a) == {"enabled": False, "items": []}
    on = client.put("/conversations/starters/setting", json={"enabled": True}, headers=user_a)
    assert on.json() == {"enabled": True}
    assert starters(client, user_a)["items"] == ["Compare Oslo and Bergen"]


@pytest.mark.parametrize("body", [{"enabled": "yes"}, {"enabled": 1}, {}])
def test_setting_rejects_a_non_bool(
    client: TestClient, user_a: dict[str, str], body: dict[str, Any]
) -> None:
    response = client.put("/conversations/starters/setting", json=body, headers=user_a)

    assert response.status_code == 422
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.json()["status"] == 422


def test_setting_rejects_a_missing_body(client: TestClient, user_a: dict[str, str]) -> None:
    response = client.put("/conversations/starters/setting", headers=user_a)

    assert response.status_code == 422
    assert response.headers["content-type"].startswith("application/problem+json")


def test_setting_and_history_are_owner_scoped(
    client: TestClient, user_a: dict[str, str], user_b: dict[str, str]
) -> None:
    kept_chat(client, user_a, "Compare Oslo and Bergen")
    kept_chat(client, user_b, "Plan a week in Lisbon")

    client.put("/conversations/starters/setting", json={"enabled": False}, headers=user_a)

    assert starters(client, user_a) == {"enabled": False, "items": []}
    assert starters(client, user_b) == {"enabled": True, "items": ["Plan a week in Lisbon"]}


def test_chat_starters_follow_the_latest_summarized_turn(
    client: TestClient, user_a: dict[str, str]
) -> None:
    chats = [new_chat(client, user_a) for _ in range(4)]
    for index in (1, 2, 3, 0):
        keep_starter(client, user_a, chats[index], f"Starter {index}")

    assert starters(client, user_a) == {
        "enabled": True,
        "items": ["Starter 0", "Starter 3", "Starter 2"],
    }


def test_the_same_starter_from_two_chats_shows_once(
    client: TestClient, user_a: dict[str, str]
) -> None:
    kept_chat(client, user_a, "Compare Oslo and Bergen")
    kept_chat(client, user_a, "Plan a week in Lisbon")
    kept_chat(client, user_a, "compare oslo and bergen!")

    assert starters(client, user_a)["items"] == [
        "compare oslo and bergen!",
        "Plan a week in Lisbon",
    ]


def test_at_most_three_starters_are_shown(client: TestClient, user_a: dict[str, str]) -> None:
    for index in range(5):
        kept_chat(client, user_a, f"Starter {index}")

    items = starters(client, user_a)["items"]

    assert items == ["Starter 4", "Starter 3", "Starter 2"]
    assert len(items) <= MAX_STARTERS


def test_a_fourth_newest_chat_never_fills_the_place_of_a_dropped_duplicate(
    client: TestClient, user_a: dict[str, str]
) -> None:
    kept_chat(client, user_a, "Fourth newest starter")
    kept_chat(client, user_a, "Compare Oslo and Bergen")
    kept_chat(client, user_a, "Plan a week in Lisbon")
    kept_chat(client, user_a, "compare oslo and bergen!")

    items = starters(client, user_a)["items"]

    assert items == ["compare oslo and bergen!", "Plan a week in Lisbon"]
    assert "Fourth newest starter" not in items


def test_switch_off_hides_chat_starters_and_switch_on_brings_them_back(
    client: TestClient, user_a: dict[str, str]
) -> None:
    kept_chat(client, user_a, "Compare Oslo and Bergen")
    kept_chat(client, user_a, "Plan a week in Lisbon")

    off = client.put("/conversations/starters/setting", json={"enabled": False}, headers=user_a)

    assert off.status_code == 200
    assert starters(client, user_a) == {"enabled": False, "items": []}
    on = client.put("/conversations/starters/setting", json={"enabled": True}, headers=user_a)
    assert on.status_code == 200
    assert starters(client, user_a) == {
        "enabled": True,
        "items": ["Plan a week in Lisbon", "Compare Oslo and Bergen"],
    }


def test_delete_clears_chat_starters_and_keeps_conversations(
    client: TestClient, user_a: dict[str, str]
) -> None:
    chats = [kept_chat(client, user_a, f"Starter {index}") for index in range(2)]
    before = conversation_ids(client, user_a)
    assert len(starters(client, user_a)["items"]) == 2

    response = client.delete("/conversations/starters/history", headers=user_a)

    assert response.status_code == 204
    assert response.content == b""
    assert starters(client, user_a) == {"enabled": True, "items": []}
    assert all(chat_summary(client, user_a, chat) is None for chat in chats)
    assert conversation_ids(client, user_a) == before
    assert set(chats) <= before


def test_delete_leaves_other_users_chat_starters(
    client: TestClient, user_a: dict[str, str], user_b: dict[str, str]
) -> None:
    kept_chat(client, user_a, "Compare Oslo and Bergen")
    kept_chat(client, user_b, "Plan a week in Lisbon")

    assert client.delete("/conversations/starters/history", headers=user_a).status_code == 204

    assert starters(client, user_a)["items"] == []
    assert starters(client, user_b)["items"] == ["Plan a week in Lisbon"]


def test_another_users_chat_starters_never_show(
    client: TestClient, user_a: dict[str, str], user_b: dict[str, str]
) -> None:
    kept_chat(client, user_a, "Compare Oslo and Bergen")

    assert starters(client, user_b) == {"enabled": True, "items": []}
    kept_chat(client, user_b, "Plan a week in Lisbon")
    assert starters(client, user_b)["items"] == ["Plan a week in Lisbon"]
    assert starters(client, user_a)["items"] == ["Compare Oslo and Bergen"]


def test_the_schema_script_drops_a_re_created_trip_table_and_leaves_the_chat_tables(
    client: TestClient, user_a: dict[str, str]
) -> None:
    chat = kept_chat(client, user_a, "Compare Oslo and Bergen")
    chats_before = conversation_ids(client, user_a)
    summary_before = chat_summary(client, user_a, chat)
    assert summary_before is not None
    uid = UUID(user_a[USER_HEADER])
    schema = main_module.SCHEMA_PATH.read_text(encoding="utf-8")

    async def apply() -> tuple[bool, bool, bool]:
        async with pool().connection() as connection:
            await connection.execute(TRIP_TABLE_SQL)
            await connection.execute(TRIP_ROW_SQL, (UUID(chat), uid, "Tokyo"))
            recreated = await trip_table_present(connection)
            await connection.execute(schema)
            dropped = await trip_table_present(connection)
            await connection.execute(schema)
            return recreated, dropped, await trip_table_present(connection)

    assert client.portal is not None
    assert client.portal.call(apply) == (True, False, False)
    assert conversation_ids(client, user_a) == chats_before
    assert chat_summary(client, user_a, chat) == summary_before
    assert starters(client, user_a)["items"] == ["Compare Oslo and Bergen"]


def test_starters_path_is_not_parsed_as_a_conversation_id(
    client: TestClient, user_a: dict[str, str]
) -> None:
    response = client.get("/conversations/starters", headers=user_a)

    assert response.status_code == 200
    assert response.json() == {"enabled": True, "items": []}
