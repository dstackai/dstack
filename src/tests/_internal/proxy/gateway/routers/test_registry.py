import asyncio
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from unittest.mock import patch

import httpx2
import pytest
import time_machine

from dstack._internal.core.errors import SSHError
from dstack._internal.core.models.instances import SSHConnectionParams
from dstack._internal.proxy.gateway.app import make_app
from dstack._internal.proxy.gateway.repo.repo import GatewayProxyRepo
from dstack._internal.proxy.gateway.services.nginx import Nginx
from dstack._internal.proxy.gateway.services.quotas import GatewayProxyQuotas
from dstack._internal.proxy.gateway.testing.common import Mocks
from dstack._internal.proxy.lib.auth import ProxyCaller
from dstack._internal.proxy.lib.errors import ProxyError
from dstack._internal.proxy.lib.models import ChatModel, OpenAIChatModelFormat
from dstack._internal.proxy.lib.services.service_connection import ServiceConnection
from dstack._internal.proxy.lib.testing.common import make_project, make_service
from dstack._internal.server.testing.common import get_ssh_key
from tests._internal.utils.test_ssh import PRIVATE_KEY, PUBLIC_KEY


def make_client(
    nginx_dir: Path,
    repo: Optional[GatewayProxyRepo] = None,
    quotas: Optional[GatewayProxyQuotas] = None,
) -> httpx2.AsyncClient:
    (nginx_dir / "sites-enabled").mkdir(exist_ok=True)
    app = make_app(
        repo=repo or GatewayProxyRepo(), nginx=Nginx(nginx_dir=nginx_dir), quotas=quotas
    )
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://test/")


def register_service_payload(
    run_name: str = "test-run",
    domain: str = "test-run.gtw.test",
    https: bool = False,
    auth: bool = False,
    client_max_body_size: int = 1024,
    options: Optional[dict] = None,
    rate_limits: Optional[list[dict]] = None,
    read_timeout: Optional[int] = None,
) -> dict:
    payload = {
        "id": uuid.uuid4().hex,
        "run_name": run_name,
        "domain": domain,
        "https": https,
        "auth": auth,
        "client_max_body_size": client_max_body_size,
        "options": options or {},
        "rate_limits": rate_limits or [],
        "ssh_private_key": "private-key",
    }
    if read_timeout is not None:
        payload["read_timeout"] = read_timeout
    return payload


def register_replica_payload(job_id: str = "xxx-xxx") -> dict:
    return {
        "job_id": job_id,
        "app_port": 8888,
        "ssh_host": "host.test",
        "ssh_port": 22,
        "ssh_proxy": None,
        "ssh_head_proxy": None,
        "ssh_head_proxy_private_key": None,
    }


def register_replica_payload_with_head_proxy(job_id: str = "xxx-xxx") -> dict:
    return {
        "job_id": job_id,
        "app_port": 8888,
        "ssh_host": "host.test",
        "ssh_port": 22,
        "ssh_proxy": None,
        "ssh_head_proxy": {
            "hostname": "proxy.test",
            "username": "debian",
            "port": 222,
        },
        "ssh_head_proxy_private_key": "private-key",
    }


def sample_model_options(name: str = "test-model") -> dict:
    return {
        "openai": {
            "model": {
                "type": "chat",
                "name": name,
                "format": "openai",
                "prefix": "/v1",
            }
        }
    }


def hold_drains(mocks: Mocks) -> asyncio.Event:
    """Keep the connections of removed replicas draining until the returned event is set."""
    drained = asyncio.Event()

    async def wait_until_idle(socket_path: Path) -> bool:
        await drained.wait()
        return True

    mocks.wait_until_idle.side_effect = wait_until_idle
    return drained


async def wait_for_closed_connections(mocks: Mocks, count: int) -> None:
    """Wait for drained connections, which are closed in the background."""

    async def closed() -> None:
        while mocks.close_conn.await_count < count:
            await asyncio.sleep(0)

    await asyncio.wait_for(closed(), timeout=5)


@pytest.mark.asyncio
class TestUpdateReplicaProxyJumpKeys:
    async def test_saves_key_without_opening_a_missing_connection(self, tmp_path, system_mocks):
        state_file = tmp_path / "state.json"
        repo = GatewayProxyRepo(file=state_file)
        project = make_project("project")
        service = make_service(project.name, "run", domain="run.test")
        replica = service.replicas[0].model_copy(
            update={
                "ssh_head_proxy": SSHConnectionParams(
                    hostname="jump.test", username="ubuntu", port=22
                ),
                "ssh_head_proxy_private_key": PRIVATE_KEY,
            }
        )
        await repo.set_project(project)
        await repo.set_service(service.with_replicas((replica,)))
        # A registered replica may have no connection after a failed gateway restore.
        client = make_client(tmp_path, repo=repo)
        replacement = get_ssh_key()

        with patch.object(repo, "save", wraps=repo.save) as save:
            response = await client.post(
                "/api/registry/replicas/proxy_jump_keys",
                json={
                    "replicas": [
                        {
                            "project_name": project.name,
                            "run_name": service.run_name,
                            "job_id": replica.id,
                            "ssh_proxy_jump_private_key": replacement.private,
                        }
                    ]
                },
            )
            assert response.status_code == 200
            assert response.json() == {"failures": {}}
            save.assert_called_once()

        restored = await GatewayProxyRepo.load(state_file).get_service(
            project.name, service.run_name
        )
        assert restored is not None
        assert restored.replicas[0].ssh_head_proxy_private_key == replacement.private
        services = (await client.get("/api/services/list")).json()["services"]
        assert services[0]["replicas"][0]["ssh_proxy_jump_public_key"] == replacement.public
        system_mocks.open_conn.assert_not_awaited()
        system_mocks.close_conn.assert_not_awaited()
        system_mocks.reload_nginx.assert_not_called()

    @pytest.mark.parametrize("failure", ["missing", "key-file", "state-save"])
    async def test_batch_saves_once_preserves_tunnels_and_retries_failures(
        self, tmp_path, system_mocks, monkeypatch, failure
    ):
        state_file = tmp_path / "state.json"
        repo = GatewayProxyRepo(file=state_file)
        client = make_client(tmp_path, repo=repo)
        replacement = get_ssh_key()
        updates = []
        for n in range(2):
            project, run, job = f"project-{n}", f"run-{n}", f"job-{n}"
            response = await client.post(
                f"/api/registry/{project}/services/register",
                json=register_service_payload(run_name=run, domain=f"{run}.test"),
            )
            assert response.status_code == 200
            payload = register_replica_payload_with_head_proxy(job_id=job)
            payload["ssh_head_proxy_private_key"] = PRIVATE_KEY
            response = await client.post(
                f"/api/registry/{project}/services/{run}/replicas/register", json=payload
            )
            assert response.status_code == 200
            updates.append(
                dict(
                    project_name=project,
                    run_name=run,
                    job_id=job,
                    ssh_proxy_jump_private_key=replacement.private,
                )
            )
        # Populate the cached old public keys before replacing their private keys.
        before = (await client.get("/api/services/list")).json()
        assert all(
            service["replicas"][0]["ssh_proxy_jump_public_key"] == " ".join(PUBLIC_KEY.split()[:2])
            for service in before["services"]
        )
        system_mocks.open_conn.reset_mock()
        system_mocks.close_conn.reset_mock()
        system_mocks.reload_nginx.reset_mock()
        if failure == "state-save":
            with patch.object(repo, "save", side_effect=OSError("state save failed")):
                with pytest.raises(OSError, match="state save failed"):
                    await client.post(
                        "/api/registry/replicas/proxy_jump_keys", json={"replicas": updates}
                    )
            # Keep reporting the old keys so the server retries the failed save.
            assert (await client.get("/api/services/list")).json() == before
            restored = GatewayProxyRepo.load(state_file)
            for n in range(2):
                service = await restored.get_service(f"project-{n}", f"run-{n}")
                assert service is not None
                assert service.replicas[0].ssh_head_proxy_private_key == PRIVATE_KEY
        batch = list(updates)
        if failure == "missing":
            batch.append({**updates[0], "job_id": "missing"})
        original_update = ServiceConnection.update_proxy_jump_key

        async def fail_one_key_file(connection, replica):
            if replica.id == "job-1":
                raise OSError("key file write failed")
            return await original_update(connection, replica)

        with patch.object(repo, "save", wraps=repo.save) as save:
            with monkeypatch.context() as scoped:
                if failure == "key-file":
                    scoped.setattr(ServiceConnection, "update_proxy_jump_key", fail_one_key_file)
                response = await client.post(
                    "/api/registry/replicas/proxy_jump_keys", json={"replicas": batch}
                )
            assert response.status_code == 200
            expected_failures = {
                "missing": {"missing"},
                "key-file": {"job-1"},
                "state-save": set(),
            }
            assert set(response.json()["failures"]) == expected_failures[failure]
            assert save.call_count == 1
            restored = GatewayProxyRepo.load(state_file)
            for n in range(2):
                service = await restored.get_service(f"project-{n}", f"run-{n}")
                assert service is not None and len(service.replicas) == 1
                expected = PRIVATE_KEY if failure == "key-file" and n == 1 else replacement.private
                assert service.replicas[0].ssh_head_proxy_private_key == expected
            # Retry a failed write, then repeat a successful batch as after a lost response.
            for _ in range(2):
                response = await client.post(
                    "/api/registry/replicas/proxy_jump_keys", json={"replicas": updates}
                )
                assert response.json() == {"failures": {}}
                assert save.call_count == (2 if failure == "key-file" else 1)
        after = (await client.get("/api/services/list")).json()
        assert all(
            service["replicas"][0]["ssh_proxy_jump_public_key"] == replacement.public
            for service in after["services"]
        )
        system_mocks.open_conn.assert_not_awaited()
        system_mocks.close_conn.assert_not_awaited()
        system_mocks.reload_nginx.assert_not_called()


@pytest.mark.asyncio
class TestRegisterService:
    async def test_register(self, tmp_path: Path, system_mocks: Mocks) -> None:
        client = make_client(tmp_path)
        resp = await client.post(
            "/api/registry/test-proj/services/register",
            json=register_service_payload(
                run_name="test-run",
                domain="test-run.gtw.test",
                https=False,
                auth=False,
                client_max_body_size=1024,
            ),
        )
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}
        conf = (tmp_path / "sites-enabled" / "443-test-run.gtw.test.conf").read_text()
        # general
        assert system_mocks.reload_nginx.call_count == 1
        assert "server_name test-run.gtw.test;" in conf
        assert "client_max_body_size 1024;" in conf
        assert "listen 80;" in conf
        # no https
        assert system_mocks.run_certbot.call_count == 0
        assert "listen 443" not in conf
        # no auth
        assert "auth_request /_dstack_auth;" not in conf
        # no replicas
        assert "upstream" not in conf
        assert "return 503;" in conf

    async def test_legacy_register_without_id(self, tmp_path: Path, system_mocks: Mocks) -> None:
        repo = GatewayProxyRepo()
        client = make_client(tmp_path, repo=repo)
        payload = register_service_payload(run_name="test-run", domain="test-run.gtw.test")
        del payload["id"]
        resp = await client.post("/api/registry/test-proj/services/register", json=payload)
        assert resp.status_code == 200
        service = await repo.get_service("test-proj", "test-run")
        assert service is not None
        assert service.id is None

    async def test_register_with_https(self, tmp_path: Path, system_mocks: Mocks) -> None:
        client = make_client(tmp_path)
        resp = await client.post(
            "/api/registry/test-proj/services/register",
            json=register_service_payload(domain="test-run.gtw.test", https=True),
        )
        assert resp.status_code == 200
        conf = (tmp_path / "sites-enabled" / "443-test-run.gtw.test.conf").read_text()
        assert "listen 80;" in conf
        assert "listen 443 ssl;" in conf
        assert "ssl_certificate /etc/letsencrypt/live/test-run.gtw.test/fullchain.pem;" in conf
        assert "ssl_certificate_key /etc/letsencrypt/live/test-run.gtw.test/privkey.pem;" in conf
        assert system_mocks.run_certbot.call_count == 1

    async def test_register_with_auth(self, tmp_path: Path, system_mocks: Mocks) -> None:
        client = make_client(tmp_path)
        resp = await client.post(
            "/api/registry/test-proj/services/register",
            json=register_service_payload(domain="test-run.gtw.test", auth=True),
        )
        assert resp.status_code == 200
        conf = (tmp_path / "sites-enabled" / "443-test-run.gtw.test.conf").read_text()
        assert "auth_request /_dstack_auth;" in conf
        assert "proxy_pass http://localhost:8000/api/auth/test-proj;" in conf
        assert 'proxy_set_header traceparent "";' in conf
        assert 'proxy_set_header tracestate "";' in conf
        assert 'proxy_set_header baggage "";' in conf

    async def test_register_same_name_error(self, tmp_path: Path, system_mocks: Mocks) -> None:
        client = make_client(tmp_path)
        resp = await client.post(
            "/api/registry/test-proj/services/register",
            json=register_service_payload(run_name="test-run", domain="test-run-1.gtw.test"),
        )
        assert resp.status_code == 200
        resp = await client.post(
            "/api/registry/test-proj/services/register",
            json=register_service_payload(run_name="test-run", domain="test-run-2.gtw.test"),
        )
        assert resp.status_code == 400
        assert resp.json() == {"detail": "Service test-proj/test-run is already registered"}
        assert (tmp_path / "sites-enabled" / "443-test-run-1.gtw.test.conf").exists()
        assert not (tmp_path / "sites-enabled" / "443-test-run-2.gtw.test.conf").exists()
        assert system_mocks.reload_nginx.call_count == 1

    async def test_register_same_name_in_different_projects(
        self, tmp_path: Path, system_mocks
    ) -> None:
        client = make_client(tmp_path)
        resp = await client.post(
            "/api/registry/proj-1/services/register",
            json=register_service_payload(run_name="test-run", domain="test-run.proj-1.gtw.test"),
        )
        assert resp.status_code == 200
        resp = await client.post(
            "/api/registry/proj-2/services/register",
            json=register_service_payload(run_name="test-run", domain="test-run.proj-2.gtw.test"),
        )
        assert resp.status_code == 200
        assert (tmp_path / "sites-enabled" / "443-test-run.proj-1.gtw.test.conf").exists()
        assert (tmp_path / "sites-enabled" / "443-test-run.proj-2.gtw.test.conf").exists()

    async def test_register_same_domain_error(self, tmp_path: Path, system_mocks: Mocks) -> None:
        client = make_client(tmp_path)
        resp = await client.post(
            "/api/registry/test-proj-1/services/register",
            json=register_service_payload(run_name="test-run", domain="test-run.gtw.test"),
        )
        assert resp.status_code == 200
        resp = await client.post(
            "/api/registry/test-proj/services/register",
            json=register_service_payload(run_name="test-run", domain="test-run.gtw.test"),
        )
        assert resp.status_code == 400
        assert resp.json() == {
            "detail": "Domain name 'test-run.gtw.test' is already taken by another service"
        }
        assert (tmp_path / "sites-enabled" / "443-test-run.gtw.test.conf").exists()
        assert system_mocks.reload_nginx.call_count == 1

    @time_machine.travel(datetime(2024, 12, 12, 0, 30, tzinfo=timezone.utc), tick=False)
    async def test_register_with_model(self, tmp_path: Path, system_mocks: Mocks) -> None:
        repo = GatewayProxyRepo()
        client = make_client(tmp_path, repo=repo)
        resp = await client.post(
            "/api/registry/test-proj/services/register",
            json=register_service_payload(
                run_name="test-run",
                options=sample_model_options(name="test-model"),
            ),
        )
        assert resp.status_code == 200
        assert await repo.list_models("test-proj") == [
            ChatModel(
                project_name="test-proj",
                name="test-model",
                created_at=datetime(2024, 12, 12, 0, 30, tzinfo=timezone.utc),
                run_name="test-run",
                format_spec=OpenAIChatModelFormat(prefix="/v1"),
            )
        ]
        resp = await client.post(
            "/api/registry/test-proj/services/test-run/replicas/register",
            json=register_replica_payload(),
        )
        assert resp.status_code == 200
        conf = (tmp_path / "sites-enabled" / "443-test-run.gtw.test.conf").read_text()
        assert "proxy_buffering off;" in conf

    async def test_register_with_read_timeout(self, tmp_path: Path, system_mocks: Mocks) -> None:
        repo = GatewayProxyRepo()
        client = make_client(tmp_path, repo=repo)
        resp = await client.post(
            "/api/registry/test-proj/services/register",
            json=register_service_payload(run_name="test-run", read_timeout=900),
        )
        assert resp.status_code == 200
        service = await repo.get_service("test-proj", "test-run")
        assert service is not None
        assert service.read_timeout == 900
        resp = await client.post(
            "/api/registry/test-proj/services/test-run/replicas/register",
            json=register_replica_payload(),
        )
        assert resp.status_code == 200
        conf = (tmp_path / "sites-enabled" / "443-test-run.gtw.test.conf").read_text()
        assert conf.count("proxy_read_timeout 900s;") == 2
        assert "proxy_read_timeout 300s;" not in conf

    async def test_register_with_rate_limits(self, tmp_path: Path, system_mocks: Mocks) -> None:
        client = make_client(tmp_path)
        resp = await client.post(
            "/api/registry/test-proj/services/register",
            json=register_service_payload(
                domain="test-run.gtw.test",
                rate_limits=[
                    {
                        "prefix": "/a",
                        "key": {"type": "ip_address"},
                        "rps": 2.5,
                        "burst": 5,
                    },
                    {
                        "prefix": "/b",
                        "key": {"type": "header", "header": "X-Api-Key"},
                        "rps": 1,
                        "burst": 0,
                    },
                ],
            ),
        )
        assert resp.status_code == 200
        conf = (tmp_path / "sites-enabled" / "443-test-run.gtw.test.conf").read_text()
        assert (
            "limit_req_zone $binary_remote_addr zone=0.test-run.gtw.test:10m rate=150r/m;" in conf
        )
        assert "limit_req_zone $http_x_api_key zone=1.test-run.gtw.test:10m rate=60r/m;" in conf
        assert "location /a {" in conf
        assert "location /b {" in conf
        assert "location / {" in conf
        assert "limit_req zone=0.test-run.gtw.test burst=5 nodelay;" in conf
        assert "limit_req zone=1.test-run.gtw.test;" in conf

    async def test_register_with_root_rate_limit(
        self, tmp_path: Path, system_mocks: Mocks
    ) -> None:
        client = make_client(tmp_path)
        resp = await client.post(
            "/api/registry/test-proj/services/register",
            json=register_service_payload(
                domain="test-run.gtw.test",
                rate_limits=[
                    {"prefix": "/", "key": {"type": "ip_address"}, "rps": 1, "burst": 1},
                ],
            ),
        )
        assert resp.status_code == 200
        conf = (tmp_path / "sites-enabled" / "443-test-run.gtw.test.conf").read_text()
        assert (
            "limit_req_zone $binary_remote_addr zone=0.test-run.gtw.test:10m rate=60r/m;" in conf
        )
        assert "location / {" in conf
        assert "limit_req zone=0.test-run.gtw.test burst=1 nodelay;" in conf

    async def test_register_without_rate_limits(self, tmp_path: Path, system_mocks: Mocks) -> None:
        client = make_client(tmp_path)
        resp = await client.post(
            "/api/registry/test-proj/services/register",
            json=register_service_payload(domain="test-run.gtw.test", rate_limits=[]),
        )
        assert resp.status_code == 200
        conf = (tmp_path / "sites-enabled" / "443-test-run.gtw.test.conf").read_text()
        assert "limit_req_zone" not in conf
        assert "limit_req zone=" not in conf
        assert "location / {" in conf


@pytest.mark.asyncio
class TestRegisterReplica:
    async def test_register(self, tmp_path: Path, system_mocks: Mocks) -> None:
        client = make_client(tmp_path)
        # register service
        resp = await client.post(
            "/api/registry/test-proj/services/register",
            json=register_service_payload(run_name="test-run", domain="test-run.gtw.test"),
        )
        assert resp.status_code == 200
        conf = (tmp_path / "sites-enabled" / "443-test-run.gtw.test.conf").read_text()
        assert "upstream" not in conf
        # register 2 replicas
        resp = await client.post(
            "/api/registry/test-proj/services/test-run/replicas/register",
            json=register_replica_payload(job_id="xxx-xxx"),
        )
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}
        resp = await client.post(
            "/api/registry/test-proj/services/test-run/replicas/register",
            json=register_replica_payload_with_head_proxy(job_id="yyy-yyy"),
        )
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}
        conf = (tmp_path / "sites-enabled" / "443-test-run.gtw.test.conf").read_text()
        assert "upstream test-run.gtw.test.upstream" in conf
        assert (m1 := re.search(r"server unix:/(.+)/replica.sock;  # replica xxx-xxx", conf))
        assert (m2 := re.search(r"server unix:/(.+)/replica.sock;  # replica yyy-yyy", conf))
        assert m1.group(1) != m2.group(1)
        assert "proxy_buffering" not in conf
        assert system_mocks.reload_nginx.call_count == 3
        assert system_mocks.open_conn.call_count == 2

    async def test_register_no_service_error(self, tmp_path: Path, system_mocks: Mocks) -> None:
        client = make_client(tmp_path)
        resp = await client.post(
            "/api/registry/test-proj/services/test-run/replicas/register",
            json=register_replica_payload(),
        )
        assert resp.status_code == 400
        assert resp.json() == {
            "detail": "Service test-proj/test-run does not exist, cannot register replica"
        }
        assert system_mocks.reload_nginx.call_count == 0
        assert system_mocks.open_conn.call_count == 0

    async def test_register_twice_error(self, tmp_path: Path, system_mocks: Mocks) -> None:
        client = make_client(tmp_path)
        # register service
        resp = await client.post(
            "/api/registry/test-proj/services/register",
            json=register_service_payload(run_name="test-run", domain="test-run.gtw.test"),
        )
        assert resp.status_code == 200
        # register replica
        resp = await client.post(
            "/api/registry/test-proj/services/test-run/replicas/register",
            json=register_replica_payload(job_id="aaa-aaa"),
        )
        assert resp.status_code == 200
        # register the same replica
        resp = await client.post(
            "/api/registry/test-proj/services/test-run/replicas/register",
            json=register_replica_payload(job_id="aaa-aaa"),
        )
        assert resp.status_code == 400
        assert resp.json() == {
            "detail": "Replica aaa-aaa already exists in service test-proj/test-run"
        }
        assert system_mocks.reload_nginx.call_count == 2
        assert system_mocks.open_conn.call_count == 1

    async def test_register_connection_error(self, tmp_path: Path, system_mocks: Mocks) -> None:
        client = make_client(tmp_path)
        # register service
        resp = await client.post(
            "/api/registry/test-proj/services/register",
            json=register_service_payload(run_name="test-run", domain="test-run.gtw.test"),
        )
        assert resp.status_code == 200
        conf_before = (tmp_path / "sites-enabled" / "443-test-run.gtw.test.conf").read_text()
        # register invalid replica
        system_mocks.open_conn.side_effect = SSHError("test error")
        resp = await client.post(
            "/api/registry/test-proj/services/test-run/replicas/register",
            json=register_replica_payload(job_id="abc-def"),
        )
        assert resp.status_code == 400
        assert resp.json() == {
            "detail": "Cannot register replica abc-def in service test-proj/test-run: test error"
        }
        conf_after = (tmp_path / "sites-enabled" / "443-test-run.gtw.test.conf").read_text()
        assert conf_after == conf_before


@pytest.mark.asyncio
class TestSetServiceId:
    async def test_set_id(self, tmp_path: Path, system_mocks: Mocks) -> None:
        repo = GatewayProxyRepo()
        client = make_client(tmp_path, repo=repo)
        # simulate a service registered before IDs were introduced
        await repo.set_project(make_project("test-proj"))
        await repo.set_service(
            make_service("test-proj", "test-run", domain="test-run.gtw.test").model_copy(
                update={"id": None}
            )
        )
        new_id = uuid.uuid4().hex
        resp = await client.post(
            "/api/registry/test-proj/services/test-run/set_id",
            json={"id": new_id},
        )
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}
        service = await repo.get_service("test-proj", "test-run")
        assert service is not None
        assert service.id == new_id

    async def test_set_id_no_service_error(self, tmp_path: Path, system_mocks: Mocks) -> None:
        client = make_client(tmp_path)
        resp = await client.post(
            "/api/registry/test-proj/services/test-run/set_id",
            json={"id": uuid.uuid4().hex},
        )
        assert resp.status_code == 400
        assert resp.json() == {
            "detail": "Service test-proj/test-run does not exist, cannot set ID"
        }

    async def test_set_id_already_set_error(self, tmp_path: Path, system_mocks: Mocks) -> None:
        client = make_client(tmp_path)
        resp = await client.post(
            "/api/registry/test-proj/services/register",
            json=register_service_payload(run_name="test-run", domain="test-run.gtw.test"),
        )
        assert resp.status_code == 200
        resp = await client.post(
            "/api/registry/test-proj/services/test-run/set_id",
            json={"id": uuid.uuid4().hex},
        )
        assert resp.status_code == 400
        assert resp.json() == {"detail": "Service test-proj/test-run already has an ID"}


@pytest.mark.asyncio
class TestUnregisterService:
    async def test_unregister(self, tmp_path: Path, system_mocks: Mocks) -> None:
        client = make_client(tmp_path)
        # register service
        resp = await client.post(
            "/api/registry/test-proj/services/register",
            json=register_service_payload(run_name="test-run", domain="test-run.gtw.test"),
        )
        assert resp.status_code == 200
        assert (tmp_path / "sites-enabled" / "443-test-run.gtw.test.conf").exists()
        # unregister service
        resp = await client.post("/api/registry/test-proj/services/test-run/unregister")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}
        assert not (tmp_path / "sites-enabled" / "443-test-run.gtw.test.conf").exists()
        assert system_mocks.reload_nginx.call_count == 2

    async def test_unregister_not_registered_error(
        self, tmp_path: Path, system_mocks: Mocks
    ) -> None:
        client = make_client(tmp_path)
        resp = await client.post("/api/registry/test-proj/services/test-run/unregister")
        assert resp.status_code == 400
        assert resp.json() == {
            "detail": "Service test-proj/test-run is not registered, cannot unregister"
        }
        assert system_mocks.reload_nginx.call_count == 0

    async def test_unregister_with_replicas(self, tmp_path: Path, system_mocks: Mocks) -> None:
        drained = hold_drains(system_mocks)
        client = make_client(tmp_path)
        # register service
        resp = await client.post(
            "/api/registry/test-proj/services/register",
            json=register_service_payload(run_name="test-run", domain="test-run.gtw.test"),
        )
        assert resp.status_code == 200
        # register 2 replicas
        for job_id in ("xxx-xxx", "yyy-yyy"):
            resp = await client.post(
                "/api/registry/test-proj/services/test-run/replicas/register",
                json=register_replica_payload(job_id=job_id),
            )
            assert resp.status_code == 200
        assert (tmp_path / "sites-enabled" / "443-test-run.gtw.test.conf").exists()
        # unregister service
        resp = await client.post("/api/registry/test-proj/services/test-run/unregister")
        assert resp.status_code == 200
        assert not (tmp_path / "sites-enabled" / "443-test-run.gtw.test.conf").exists()
        assert system_mocks.reload_nginx.call_count == 4
        # Requests already sent to the replicas can still finish
        system_mocks.close_conn.assert_not_awaited()
        drained.set()
        await wait_for_closed_connections(system_mocks, 2)

    async def test_unregister_with_model(self, tmp_path: Path, system_mocks: Mocks) -> None:
        repo = GatewayProxyRepo()
        client = make_client(tmp_path, repo=repo)
        # register service
        resp = await client.post(
            "/api/registry/test-proj/services/register",
            json=register_service_payload(run_name="test-run", options=sample_model_options()),
        )
        assert resp.status_code == 200
        assert len(await repo.list_models("test-proj")) == 1
        # unregister service
        resp = await client.post("/api/registry/test-proj/services/test-run/unregister")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}
        assert len(await repo.list_models("test-proj")) == 0


@pytest.mark.asyncio
class TestDrain:
    async def test_drain_waits_for_in_flight_requests(
        self, tmp_path: Path, system_mocks: Mocks
    ) -> None:
        drained = hold_drains(system_mocks)
        client = make_client(tmp_path)
        response = await client.post(
            "/api/registry/test-proj/services/register",
            json=register_service_payload(run_name="test-run", domain="test-run.gtw.test"),
        )
        assert response.status_code == 200
        response = await client.post(
            "/api/registry/test-proj/services/test-run/replicas/register",
            json=register_replica_payload(job_id="replica"),
        )
        assert response.status_code == 200

        draining = asyncio.create_task(client.post("/api/registry/drain"))

        async def wait_for_drain() -> None:
            while system_mocks.wait_until_idle.await_count == 0:
                await asyncio.sleep(0)

        await asyncio.wait_for(wait_for_drain(), timeout=5)
        assert not draining.done()
        system_mocks.close_conn.assert_not_awaited()

        drained.set()
        response = await asyncio.wait_for(draining, timeout=5)

        assert response.status_code == 200
        assert response.json() == {"status": "ok"}
        system_mocks.close_conn.assert_awaited_once()


@pytest.mark.asyncio
class TestUnregisterReplica:
    async def test_unregister(self, tmp_path: Path, system_mocks: Mocks) -> None:
        drained = hold_drains(system_mocks)
        client = make_client(tmp_path)
        # register service
        resp = await client.post(
            "/api/registry/test-proj/services/register",
            json=register_service_payload(run_name="test-run", domain="test-run.gtw.test"),
        )
        assert resp.status_code == 200
        # register 2 replicas
        for job_id in ("xxx-xxx", "yyy-yyy"):
            resp = await client.post(
                "/api/registry/test-proj/services/test-run/replicas/register",
                json=register_replica_payload(job_id=job_id),
            )
            assert resp.status_code == 200
        conf = (tmp_path / "sites-enabled" / "443-test-run.gtw.test.conf").read_text()
        assert "replica xxx-xxx" in conf
        assert "replica yyy-yyy" in conf
        # unregister 1 replica
        resp = await client.post(
            "/api/registry/test-proj/services/test-run/replicas/yyy-yyy/unregister"
        )
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}
        conf = (tmp_path / "sites-enabled" / "443-test-run.gtw.test.conf").read_text()
        assert "replica xxx-xxx" in conf
        assert "replica yyy-yyy" not in conf
        assert system_mocks.reload_nginx.call_count == 4
        # Requests already sent to the replica can still finish
        system_mocks.close_conn.assert_not_awaited()
        drained.set()
        await wait_for_closed_connections(system_mocks, 1)
        system_mocks.wait_until_idle.assert_awaited_once()

    async def test_unregister_no_replica_error(self, tmp_path: Path, system_mocks: Mocks) -> None:
        client = make_client(tmp_path)
        # register service
        resp = await client.post(
            "/api/registry/test-proj/services/register",
            json=register_service_payload(run_name="test-run"),
        )
        assert resp.status_code == 200
        # unregister nonexistent replica
        resp = await client.post(
            "/api/registry/test-proj/services/test-run/replicas/xxx-yyy/unregister"
        )
        assert resp.status_code == 400
        assert resp.json() == {
            "detail": (
                "Replica xxx-yyy does not exist in service test-proj/test-run, cannot unregister"
            )
        }
        assert system_mocks.reload_nginx.call_count == 1
        assert system_mocks.close_conn.call_count == 0

    async def test_unregister_no_service_error(self, tmp_path: Path, system_mocks: Mocks) -> None:
        client = make_client(tmp_path)
        resp = await client.post(
            "/api/registry/test-proj/services/test-run/replicas/xxx-yyy/unregister"
        )
        assert resp.status_code == 400
        assert resp.json() == {
            "detail": "Service test-proj/test-run does not exist, cannot unregister replica"
        }
        assert system_mocks.reload_nginx.call_count == 0
        assert system_mocks.close_conn.call_count == 0


@pytest.mark.asyncio
class TestRegisterEntrypoint:
    async def test_register(self, tmp_path: Path, system_mocks: Mocks) -> None:
        client = make_client(tmp_path)
        resp = await client.post(
            "/api/registry/test-proj/entrypoints/register",
            json={"domain": "gateway.gtw.test", "https": False},
        )
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}
        conf = (tmp_path / "sites-enabled" / "443-gateway.gtw.test.conf").read_text()
        assert "proxy_pass http://localhost:8000/api/models/;" in conf
        assert 'proxy_set_header traceparent "";' in conf
        assert 'proxy_set_header tracestate "";' in conf
        assert 'proxy_set_header baggage "";' in conf
        assert "listen 80;" in conf
        assert "listen 443" not in conf
        assert system_mocks.reload_nginx.call_count == 1
        assert system_mocks.run_certbot.call_count == 0

    async def test_register_with_read_timeout(self, tmp_path: Path, system_mocks: Mocks) -> None:
        repo = GatewayProxyRepo()
        client = make_client(tmp_path, repo=repo)
        resp = await client.post(
            "/api/registry/test-proj/entrypoints/register",
            json={"domain": "gateway.gtw.test", "https": False, "read_timeout": 900},
        )
        assert resp.status_code == 200
        conf = (tmp_path / "sites-enabled" / "443-gateway.gtw.test.conf").read_text()
        assert "proxy_read_timeout 900s;" in conf
        [entrypoint] = await repo.list_entrypoints()
        assert entrypoint.read_timeout == 900

    async def test_register_with_https(self, tmp_path: Path, system_mocks: Mocks) -> None:
        client = make_client(tmp_path)
        resp = await client.post(
            "/api/registry/test-proj/entrypoints/register",
            json={"domain": "gateway.gtw.test", "https": True},
        )
        assert resp.status_code == 200
        conf = (tmp_path / "sites-enabled" / "443-gateway.gtw.test.conf").read_text()
        assert "proxy_pass http://localhost:8000/api/models/;" in conf
        assert "listen 80;" in conf
        assert "listen 443 ssl;" in conf
        assert system_mocks.reload_nginx.call_count == 1
        assert system_mocks.run_certbot.call_count == 1


@pytest.mark.asyncio
class TestImports:
    async def test_register_list_unregister(self, tmp_path: Path) -> None:
        client = make_client(tmp_path)
        export_id = uuid.uuid4().hex
        assert (await client.get("/api/registry/imports/list")).json() == {"imports": []}
        for _ in range(2):  # registering an import again changes nothing
            resp = await client.post(
                "/api/registry/Importer-Proj/imports/register",
                json={
                    "export_id": export_id,
                    "exporter_project": "Exporter-Proj",
                    "name": "Test/Model",
                },
            )
            assert resp.status_code == 200
            assert resp.json() == {"status": "ok"}
        imports = {
            "imports": [
                {
                    "importer_project": "importer-proj",
                    "export_id": export_id,
                    "exporter_project": "exporter-proj",
                    "name": "Test/Model",
                }
            ]
        }
        resp = await client.get("/api/registry/imports/list")
        assert resp.status_code == 200
        assert resp.json() == imports

        # The project imports the model through this export, not through the given one.
        resp = await client.post(
            "/api/registry/Importer-Proj/imports/unregister",
            json={"export_id": uuid.uuid4().hex, "name": "Test/Model"},
        )
        assert resp.status_code == 200
        assert (await client.get("/api/registry/imports/list")).json() == imports

        resp = await client.post(
            "/api/registry/Importer-Proj/imports/unregister",
            json={"export_id": export_id, "name": "Test/Model"},
        )
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}
        assert (await client.get("/api/registry/imports/list")).json() == {"imports": []}

    async def test_register_list_unregister_global_import(self, tmp_path: Path) -> None:
        client = make_client(tmp_path)
        export_id = uuid.uuid4().hex
        previous_export_id = uuid.uuid4().hex
        project_import = {
            "importer_project": "importer-proj",
            "export_id": export_id,
            "exporter_project": "exporter-proj",
            "name": "Test/Model",
        }
        global_import = {**project_import, "importer_project": None}
        resp = await client.post(
            "/api/registry/Importer-Proj/imports/register",
            json={
                "export_id": export_id,
                "exporter_project": "Exporter-Proj",
                "name": "Test/Model",
            },
        )
        assert resp.status_code == 200
        # The global import of the model through another export is replaced,
        # and registering an import again changes nothing.
        for global_export_id in (previous_export_id, export_id, export_id):
            resp = await client.post(
                "/api/registry/global-imports/register",
                json={
                    "export_id": global_export_id,
                    "exporter_project": "Exporter-Proj",
                    "name": "Test/Model",
                },
            )
            assert resp.status_code == 200
            assert resp.json() == {"status": "ok"}
        imports = {"imports": [project_import, global_import]}
        resp = await client.get("/api/registry/imports/list")
        assert resp.status_code == 200
        assert resp.json() == imports

        # The global import of the model is through this export, not through the given one.
        resp = await client.post(
            "/api/registry/global-imports/unregister",
            json={"export_id": previous_export_id, "name": "Test/Model"},
        )
        assert resp.status_code == 200
        assert (await client.get("/api/registry/imports/list")).json() == imports

        resp = await client.post(
            "/api/registry/global-imports/unregister",
            json={"export_id": export_id, "name": "Test/Model"},
        )
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}
        assert (await client.get("/api/registry/imports/list")).json() == {
            "imports": [project_import]
        }


@pytest.mark.asyncio
class TestSetImportQuotas:
    async def test_replaces_quotas_and_keeps_owners_with_balance_if_not_sent(
        self, tmp_path: Path
    ) -> None:
        quotas = GatewayProxyQuotas()
        client = make_client(tmp_path, quotas=quotas)
        export_id = uuid.uuid4()
        caller = ProxyCaller(project_id=uuid.uuid4(), user_id=uuid.uuid4(), owner_id=uuid.uuid4())
        caller_without_balance = ProxyCaller(
            project_id=uuid.uuid4(), user_id=uuid.uuid4(), owner_id=uuid.uuid4()
        )

        def get_status(caller: ProxyCaller, name: str) -> int:
            try:
                quotas.check_request(caller, export_id.hex, name, stream=False, n=1)
            except ProxyError as e:
                return e.status_code
            return 200

        model_1 = {"export_id": str(export_id), "name": "model-1", "priced": True}
        model_2 = {"export_id": str(export_id), "name": "model-2", "priced": True}
        resp = await client.post(
            "/api/registry/imports/quotas/set",
            json={
                "quotas": [{**model_1, "requests_per_minute": 1}, model_2],
                "owners_with_balance": [str(caller.owner_id)],
            },
        )
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}
        assert [get_status(caller, "model-1") for _ in range(2)] == [200, 429]
        assert get_status(caller_without_balance, "model-2") == 402

        # Quotas that are not sent anymore do not apply, and the owners that were sent stay.
        resp = await client.post("/api/registry/imports/quotas/set", json={"quotas": [model_1]})
        assert resp.status_code == 200
        assert [get_status(caller, "model-1") for _ in range(2)] == [200, 200]
        assert get_status(caller_without_balance, "model-1") == 402
        assert get_status(caller_without_balance, "model-2") == 200

        # An empty list of owners replaces the one that the gateway has.
        resp = await client.post(
            "/api/registry/imports/quotas/set",
            json={"quotas": [model_1], "owners_with_balance": []},
        )
        assert resp.status_code == 200
        assert get_status(caller, "model-1") == 402
