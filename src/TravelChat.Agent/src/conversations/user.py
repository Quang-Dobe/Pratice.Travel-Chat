import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Annotated

import httpx
from fastapi import Depends
from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError
from pydantic.alias_generators import to_camel

from src.auth import BearerTokenDep
from src.graph.state import Profile
from src.settings import Settings, get_settings

logger = logging.getLogger(__name__)

USER_TIMEOUT_SECONDS = 2.0
ME_PATH = "/users/me"
MAX_FIELD_LENGTH = 100

type UserReader = Callable[[], Awaitable[Profile | None]]

FieldText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=MAX_FIELD_LENGTH)]


class ProfileBody(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    nationality: FieldText | None = None
    second_passport: FieldText | None = None
    home_city: FieldText | None = None
    language: FieldText | None = None

    def to_profile(self) -> Profile | None:
        profile = Profile(
            nationality=self.nationality or None,
            secondPassport=self.second_passport or None,
            homeCity=self.home_city or None,
            language=self.language or None,
        )
        return profile if any(profile.values()) else None


class UserBody(BaseModel):
    profile: ProfileBody | None = None


async def read_user(
    url: str, token: str, *, transport: httpx.AsyncBaseTransport | None = None
) -> Profile | None:
    endpoint = f"{url.rstrip('/')}{ME_PATH}"
    headers = {"Authorization": f"Bearer {token}"}
    try:
        async with (
            asyncio.timeout(USER_TIMEOUT_SECONDS),
            httpx.AsyncClient(timeout=USER_TIMEOUT_SECONDS, transport=transport) as client,
        ):
            response = await client.get(endpoint, headers=headers)
    except httpx.HTTPError, TimeoutError:
        logger.warning("The user service did not return the profile; continuing without it")
        return None
    if response.status_code != httpx.codes.OK:
        logger.warning("The user service answered %s for the profile", response.status_code)
        return None
    try:
        body = UserBody.model_validate_json(response.content)
    except ValidationError:
        logger.warning("The user service sent a profile that cannot be used")
        return None
    return body.profile.to_profile() if body.profile is not None else None


def get_user_reader(
    token: BearerTokenDep, settings: Annotated[Settings, Depends(get_settings)]
) -> UserReader:
    async def read() -> Profile | None:
        if token is None:
            return None
        return await read_user(settings.user_url, token)

    return read


UserReaderDep = Annotated[UserReader, Depends(get_user_reader)]
