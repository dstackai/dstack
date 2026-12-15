import time
import uuid
from dataclasses import dataclass
from typing import Callable, Optional
from urllib.parse import quote

import httpx2
from cachetools import TTLCache
from fastapi import status
from pydantic import BaseModel

from dstack._internal.core.models.users import GlobalRole
from dstack._internal.proxy.lib.auth import BaseProxyAuthProvider, ProxyCaller
from dstack._internal.proxy.lib.errors import ProxyError, UnexpectedProxyError

_AUTH_CACHE_TTL_SECONDS = 60
"""Seconds to cache allowed or denied access for each project/token pair,
and the answer that the project does not exist."""
_USER_ID_CACHE_TTL_SECONDS = 3600
"""Seconds to cache the user ID of each token. Access is still rechecked
every `_AUTH_CACHE_TTL_SECONDS`, so a revoked token stops working within that time."""
_CACHE_MAX_SIZE = 10_000
"""Entries in each cache of answers for tokens that the server accepts.
Only real tokens reach these caches, so the limit only bounds memory."""
_DENIED_ACCESS_CACHE_MAX_SIZE = 1000
"""Entries in the cache of denied access and missing projects.
Kept small because anyone can add entries by sending made-up tokens."""


@dataclass(frozen=True)
class _ProjectAccess:
    """The server's answer on whether a token can access a project."""

    project_id: Optional[uuid.UUID]
    """`None` if access is denied or the project does not exist."""
    owner_id: Optional[uuid.UUID] = None
    """The project's owner. `None` if `project_id` is."""
    member_ids: frozenset[uuid.UUID] = frozenset()
    """The project's members. The server also allows global admins,
    and any user if the project is public."""
    project_exists: bool = True
    """`False` if the server has no project with this name."""


class GatewayProxyAuthProvider(BaseProxyAuthProvider):
    def __init__(
        self,
        server_client: httpx2.AsyncClient,
        timer: Callable[[], float] = time.monotonic,
    ) -> None:
        self._server_client = server_client
        # Denials are cached so that a client that keeps sending a wrong or revoked token,
        # or keeps requesting a project that does not exist, costs one server request
        # per TTL instead of one per request. They are cached apart from allowed access
        # because anyone can create denials with made-up tokens: in a shared cache, a flood
        # of them would evict access cached for valid tokens.
        self._allowed_access_cache: TTLCache[tuple[str, str], _ProjectAccess, float] = TTLCache(
            maxsize=_CACHE_MAX_SIZE, ttl=_AUTH_CACHE_TTL_SECONDS, timer=timer
        )
        self._denied_access_cache: TTLCache[tuple[str, str], _ProjectAccess, float] = TTLCache(
            maxsize=_DENIED_ACCESS_CACHE_MAX_SIZE, ttl=_AUTH_CACHE_TTL_SECONDS, timer=timer
        )
        self._user_id_cache: TTLCache[str, uuid.UUID, float] = TTLCache(
            maxsize=_CACHE_MAX_SIZE, ttl=_USER_ID_CACHE_TTL_SECONDS, timer=timer
        )
        self._global_admin_cache: TTLCache[str, bool, float] = TTLCache(
            maxsize=_CACHE_MAX_SIZE, ttl=_AUTH_CACHE_TTL_SECONDS, timer=timer
        )

    async def is_project_member(self, project_name: str, token: str) -> bool:
        access = await self._get_project_access(project_name, token)
        return access.project_id is not None

    async def get_caller(self, project_name: str, token: str) -> Optional[ProxyCaller]:
        access = await self._get_project_access(project_name, token)
        if not access.project_exists:
            raise ProxyError(f"Project {project_name} not found", status.HTTP_404_NOT_FOUND)
        if access.project_id is None or access.owner_id is None:
            return None
        user_id = await self._get_user_id(token)
        if user_id is None:
            return None
        if user_id not in access.member_ids and not await self._is_global_admin(token):
            return None
        return ProxyCaller(project_id=access.project_id, user_id=user_id, owner_id=access.owner_id)

    async def _get_project_access(self, project_name: str, token: str) -> _ProjectAccess:
        key = (project_name, token)
        access = self._allowed_access_cache.get(key)
        if access is None:
            access = self._denied_access_cache.get(key)
        if access is not None:
            return access
        access = await self._fetch_project_access(project_name, token)
        if access.project_id is not None:
            self._allowed_access_cache[key] = access
        else:
            self._denied_access_cache[key] = access
        return access

    async def _fetch_project_access(self, project_name: str, token: str) -> _ProjectAccess:
        # The project name comes from the URL of the user's request, so it is quoted.
        resp = await self._request(
            f"/api/projects/{quote(project_name, safe='')}/get", token, allow_not_found=True
        )
        if resp is None:
            return _ProjectAccess(project_id=None)
        if resp.status_code == httpx2.codes.NOT_FOUND:
            return _ProjectAccess(project_id=None, project_exists=False)
        project = _Project.model_validate_json(resp.content)
        return _ProjectAccess(
            project_id=project.project_id,
            owner_id=project.owner.id,
            member_ids=frozenset(member.user.id for member in project.members),
        )

    async def _get_user_id(self, token: str) -> Optional[uuid.UUID]:
        user_id = self._user_id_cache.get(token)
        if user_id is not None:
            return user_id
        user = await self._get_user(token)
        if user is None:
            return None
        self._user_id_cache[token] = user.id
        return user.id

    async def _is_global_admin(self, token: str) -> bool:
        is_admin = self._global_admin_cache.get(token)
        if is_admin is not None:
            return is_admin
        user = await self._get_user(token)
        is_admin = user is not None and user.global_role == GlobalRole.ADMIN
        self._global_admin_cache[token] = is_admin
        return is_admin

    async def _get_user(self, token: str) -> Optional["_User"]:
        resp = await self._request("/api/users/get_my_user", token)
        if resp is None:
            return None
        return _User.model_validate_json(resp.content)

    async def _request(
        self, path: str, token: str, allow_not_found: bool = False
    ) -> Optional[httpx2.Response]:
        """
        Returns `None` if the server denies access with the token.
        With `allow_not_found`, returns the server's 404 response instead of raising.
        """
        try:
            resp = await self._server_client.post(
                path, headers={"Authorization": f"Bearer {token}"}
            )
            if resp.status_code == httpx2.codes.FORBIDDEN:
                return None
            if not (allow_not_found and resp.status_code == httpx2.codes.NOT_FOUND):
                resp.raise_for_status()
        except httpx2.HTTPError as e:
            raise UnexpectedProxyError(
                f"Failed requesting dstack-server to check access: {e!r}"
            ) from e
        return resp


# Only the fields that the gateway app needs are parsed from the server's responses,
# so that changes to the other fields cannot break gateways that are not updated yet.


class _ProjectUser(BaseModel):
    id: uuid.UUID


class _Member(BaseModel):
    user: _ProjectUser


class _Project(BaseModel):
    project_id: uuid.UUID
    owner: _ProjectUser
    members: list[_Member]


class _User(BaseModel):
    id: uuid.UUID
    global_role: str
