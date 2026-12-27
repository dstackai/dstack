import uuid
from typing import AsyncGenerator, Optional

from dstack._internal.proxy.lib.auth import BaseProxyAuthProvider
from dstack._internal.proxy.lib.deps import LargeRequestSlots, ProxyDependencyInjector
from dstack._internal.proxy.lib.metering import BaseProxyMeter
from dstack._internal.proxy.lib.models import Project, Replica, Service
from dstack._internal.proxy.lib.quotas import BaseProxyQuotas
from dstack._internal.proxy.lib.repo import BaseProxyRepo
from dstack._internal.proxy.lib.testing.metering import ProxyTestMeter
from dstack._internal.proxy.lib.testing.quotas import ProxyTestQuotas


class ProxyTestDependencyInjector(ProxyDependencyInjector):
    def __init__(
        self,
        repo: BaseProxyRepo,
        auth: BaseProxyAuthProvider,
        meter: Optional[BaseProxyMeter] = None,
        quotas: Optional[BaseProxyQuotas] = None,
    ) -> None:
        super().__init__()
        self._repo = repo
        self._auth = auth
        self._meter = meter or ProxyTestMeter()
        self._quotas = quotas or ProxyTestQuotas()
        self._large_request_slots = LargeRequestSlots()

    async def get_repo(self) -> AsyncGenerator[BaseProxyRepo, None]:
        yield self._repo

    async def get_auth_provider(self) -> AsyncGenerator[BaseProxyAuthProvider, None]:
        yield self._auth

    def get_meter(self) -> BaseProxyMeter:
        return self._meter

    def get_quotas(self) -> BaseProxyQuotas:
        return self._quotas

    def get_large_request_slots(self) -> LargeRequestSlots:
        return self._large_request_slots


def make_project(name: str) -> Project:
    return Project(name=name, ssh_private_key="secret")


def make_service(
    project_name: str,
    run_name: str,
    domain: Optional[str] = None,
    https: Optional[bool] = None,
    auth: bool = False,
    strip_prefix: bool = True,
    run_id: Optional[str] = None,
) -> Service:
    if run_id is None:
        run_id = uuid.uuid4().hex
    return Service(
        id=run_id,
        project_name=project_name,
        run_name=run_name,
        domain=domain,
        https=https,
        auth=auth,
        client_max_body_size=2**20,
        strip_prefix=strip_prefix,
        replicas=(
            Replica(
                id="xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
                app_port=80,
                ssh_destination="ubuntu@server",
                ssh_port=22,
                ssh_proxy=None,
            ),
        ),
    )
