import asyncio
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Annotated, AsyncGenerator, Optional

from fastapi import Depends, FastAPI, Request, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from dstack._internal.proxy.lib.auth import BaseProxyAuthProvider, ProxyCaller
from dstack._internal.proxy.lib.errors import ProxyError, UnexpectedProxyError
from dstack._internal.proxy.lib.metering import BaseProxyMeter
from dstack._internal.proxy.lib.quotas import BaseProxyQuotas
from dstack._internal.proxy.lib.repo import BaseProxyRepo
from dstack._internal.proxy.lib.services.service_connection import ServiceConnectionPool

# 64 MiB, the size of the largest request that Nginx lets in
MAX_LARGE_REQUEST_SLOTS = 64


@dataclass(frozen=True)
class LargeRequestSlots:
    """
    A large request to a model takes a slot per MiB until it is sent to the service.
    """

    free: asyncio.Semaphore = field(
        default_factory=lambda: asyncio.Semaphore(MAX_LARGE_REQUEST_SLOTS)
    )
    turn: asyncio.Lock = field(default_factory=asyncio.Lock)
    """Held while a request takes its slots, so that two requests never wait for each other's."""


class ProxyDependencyInjector(ABC):
    """
    An injector instance stored in FastAPI's app.state.proxy_dependency_injector
    configures dstack-proxy to use a specific set of dependencies, e.g.
    a specific repo implementation.
    """

    def __init__(self) -> None:
        self._service_conn_pool = ServiceConnectionPool()

    # Abstract AsyncGenerator does not need async def since
    # type checkers infer a different type without yield in body.
    # https://mypy.readthedocs.io/en/stable/more_types.html#asynchronous-iterators

    @abstractmethod
    def get_repo(self) -> AsyncGenerator[BaseProxyRepo, None]:
        pass

    @abstractmethod
    def get_auth_provider(self) -> AsyncGenerator[BaseProxyAuthProvider, None]:
        pass

    @abstractmethod
    def get_meter(self) -> BaseProxyMeter:
        pass

    @abstractmethod
    def get_quotas(self) -> BaseProxyQuotas:
        pass

    async def get_service_connection_pool(self) -> ServiceConnectionPool:
        return self._service_conn_pool

    def get_large_request_slots(self) -> Optional[LargeRequestSlots]:
        """
        `None` if large requests do not wait for each other.
        """
        return None


def get_injector_from_app(app: FastAPI) -> ProxyDependencyInjector:
    injector = app.state.proxy_dependency_injector
    if not isinstance(injector, ProxyDependencyInjector):
        raise UnexpectedProxyError(f"Unexpected proxy_dependency_injector type {type(injector)}")
    return injector


async def get_injector(request: Request) -> ProxyDependencyInjector:
    return get_injector_from_app(request.app)


async def get_proxy_repo(
    injector: Annotated[ProxyDependencyInjector, Depends(get_injector)],
) -> AsyncGenerator[BaseProxyRepo, None]:
    async for repo in injector.get_repo():
        yield repo


async def get_proxy_auth_provider(
    injector: Annotated[ProxyDependencyInjector, Depends(get_injector)],
) -> AsyncGenerator[BaseProxyAuthProvider, None]:
    async for provider in injector.get_auth_provider():
        yield provider


async def get_proxy_meter(
    injector: Annotated[ProxyDependencyInjector, Depends(get_injector)],
) -> BaseProxyMeter:
    return injector.get_meter()


async def get_proxy_quotas(
    injector: Annotated[ProxyDependencyInjector, Depends(get_injector)],
) -> BaseProxyQuotas:
    return injector.get_quotas()


async def get_service_connection_pool(
    injector: Annotated[ProxyDependencyInjector, Depends(get_injector)],
) -> ServiceConnectionPool:
    return await injector.get_service_connection_pool()


async def get_large_request_slots(
    injector: Annotated[ProxyDependencyInjector, Depends(get_injector)],
) -> Optional[LargeRequestSlots]:
    return injector.get_large_request_slots()


class ProxyAuthContext:
    def __init__(self, project_name: str, token: Optional[str], provider: BaseProxyAuthProvider):
        self._project_name = project_name
        self._token = token
        self._provider = provider

    async def enforce(self) -> None:
        if self._token is None or not await self._provider.is_project_member(
            self._project_name, self._token
        ):
            raise self._forbidden_error()

    async def get_caller(self) -> ProxyCaller:
        """
        Returns who makes the request. Raises the same error as `enforce`
        unless the token belongs to a member of the project or to a global admin.
        The auth provider may raise a 404 `ProxyError` instead if the project does not exist.
        """
        if self._token is None:
            raise self._forbidden_error()
        caller = await self._provider.get_caller(self._project_name, self._token)
        if caller is None:
            raise self._forbidden_error()
        return caller

    def _forbidden_error(self) -> ProxyError:
        return ProxyError(
            f"Unauthenticated or unauthorized to access project {self._project_name}",
            status.HTTP_403_FORBIDDEN,
        )


class ProxyAuth:
    def __init__(self, auto_enforce: bool):
        self._auto_enforce = auto_enforce

    async def __call__(
        self,
        project_name: str,
        token: Annotated[
            Optional[HTTPAuthorizationCredentials], Security(HTTPBearer(auto_error=False))
        ],
        provider: Annotated[BaseProxyAuthProvider, Depends(get_proxy_auth_provider)],
    ) -> ProxyAuthContext:
        context = ProxyAuthContext(
            project_name=project_name,
            token=token.credentials if token is not None else None,
            provider=provider,
        )
        if self._auto_enforce:
            await context.enforce()
        return context


async def get_proxy_caller(
    auth: Annotated[ProxyAuthContext, Depends(ProxyAuth(auto_enforce=False))],
) -> ProxyCaller:
    return await auth.get_caller()
