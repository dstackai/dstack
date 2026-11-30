import threading
import uuid

import httpx2
import pytest

from dstack._internal.proxy.gateway.app import make_app
from dstack._internal.proxy.gateway.repo.repo import GatewayProxyRepo
from dstack._internal.proxy.lib.models import Replica
from dstack._internal.proxy.lib.testing.common import make_project, make_service
from dstack._internal.utils import ssh as ssh_utils


def make_client(repo: GatewayProxyRepo) -> httpx2.AsyncClient:
    app = make_app(repo)
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://test/")


@pytest.mark.asyncio
class TestListServices:
    async def test_empty(self):
        repo = GatewayProxyRepo()
        client = make_client(repo)
        resp = await client.get("/api/services/list")
        assert resp.status_code == 200
        assert resp.json() == {"services": []}

    @pytest.mark.parametrize("proxy_jump_key", [None, "head-private-key"])
    async def test_list(self, monkeypatch, proxy_jump_key):
        event_loop_thread = threading.get_ident()

        def get_public_key(private_key):
            assert private_key == proxy_jump_key
            # Uncached RSA parsing must run outside the gateway's event loop.
            assert threading.get_ident() != event_loop_thread
            return "public-key"

        monkeypatch.setattr(ssh_utils, "get_public_key_from_private_key", get_public_key)
        repo = GatewayProxyRepo()
        service_id = uuid.uuid4().hex
        replica_id = uuid.uuid4().hex
        service = make_service(
            "test-proj", "srv-1", domain="srv-1.gtw.test", run_id=service_id
        ).with_replicas(
            [
                Replica(
                    id=replica_id,
                    app_port=80,
                    ssh_destination="ubuntu@server",
                    ssh_port=22,
                    ssh_proxy=None,
                    ssh_head_proxy_private_key=proxy_jump_key,
                )
            ]
        )
        await repo.set_project(make_project("test-proj"))
        await repo.set_service(service)
        client = make_client(repo)
        resp = await client.get("/api/services/list")
        assert resp.status_code == 200
        assert resp.json() == {
            "services": [
                {
                    "id": service_id,
                    "project_name": "test-proj",
                    "run_name": "srv-1",
                    "replicas": [
                        {
                            "id": replica_id,
                            "ssh_proxy_jump_public_key": "public-key" if proxy_jump_key else None,
                        }
                    ],
                }
            ]
        }
