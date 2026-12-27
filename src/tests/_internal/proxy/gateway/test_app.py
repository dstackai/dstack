import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest
import time_machine

from dstack._internal.proxy.gateway import app as app_module
from dstack._internal.proxy.gateway.app import lifespan, make_app
from dstack._internal.proxy.gateway.models import GlobalProxyConfig, ModelEntrypoint
from dstack._internal.proxy.gateway.repo.repo import GatewayProxyRepo
from dstack._internal.proxy.gateway.schemas.registry import ImportMetering, ImportQuotas
from dstack._internal.proxy.gateway.services.metering import GatewayProxyMeter
from dstack._internal.proxy.gateway.services.nginx import Nginx
from dstack._internal.proxy.gateway.services.quotas import GatewayProxyQuotas
from dstack._internal.proxy.gateway.testing.common import Mocks, make_otel_settings
from dstack._internal.proxy.lib.auth import ProxyCaller
from dstack._internal.proxy.lib.errors import ProxyError
from dstack._internal.proxy.lib.testing.common import make_project, make_service


@pytest.mark.asyncio
async def test_lifespan(tmp_path: Path, system_mocks: Mocks) -> None:
    repo = GatewayProxyRepo()
    await repo.set_project(make_project("test-proj"))
    await repo.set_entrypoint(
        ModelEntrypoint(project_name="proj-1", domain="gateway.gtw.test", https=True)
    )
    await repo.set_service(
        make_service("test-proj", "test-run", domain="test-run.gtw.test", https=True)
    )
    nginx_dir = tmp_path / "nginx"
    conf_dir = nginx_dir / "sites-enabled"
    conf_dir.mkdir(parents=True)
    app = make_app(repo=repo, nginx=Nginx(nginx_dir=nginx_dir))
    async with lifespan(app):
        assert (conf_dir / "00-log-format.conf").exists()
        assert (conf_dir / "443-gateway.gtw.test.conf").exists()
        assert (conf_dir / "443-test-run.gtw.test.conf").exists()
        assert (nginx_dir / "nginx.conf").exists()
        assert system_mocks.open_conn.call_count == 1
        assert system_mocks.close_conn.call_count == 0
    assert system_mocks.close_conn.call_count == 1


@pytest.mark.asyncio
async def test_lifespan_applies_saved_otel_settings(
    tmp_path: Path, system_mocks: Mocks, monkeypatch: pytest.MonkeyPatch
) -> None:
    apply_settings = Mock(return_value=False)
    monkeypatch.setattr(app_module.otel, "apply_settings", apply_settings)
    repo = GatewayProxyRepo()
    otel_settings = make_otel_settings(traces_enabled=True)
    await repo.set_config(GlobalProxyConfig(otel_settings=otel_settings))
    (tmp_path / "nginx" / "sites-enabled").mkdir(parents=True)
    app = make_app(repo=repo, nginx=Nginx(nginx_dir=tmp_path / "nginx"))

    async with lifespan(app):
        apply_settings.assert_called_once_with(otel_settings)


@pytest.mark.asyncio
async def test_lifespan_writes_metered_tokens_on_shutdown_and_passes_the_batch_to_quotas(
    tmp_path: Path, system_mocks: Mocks
) -> None:
    nginx_dir = tmp_path / "nginx"
    (nginx_dir / "sites-enabled").mkdir(parents=True)
    meter = GatewayProxyMeter(tmp_path / "metering")
    quotas = GatewayProxyQuotas()
    app = make_app(
        repo=GatewayProxyRepo(), nginx=Nginx(nginx_dir=nginx_dir), meter=meter, quotas=quotas
    )
    caller = ProxyCaller(project_id=uuid.uuid4(), user_id=uuid.uuid4(), owner_id=uuid.uuid4())
    export_id = uuid.uuid4()
    hour = datetime(2026, 11, 20, 10, tzinfo=timezone.utc)

    def sync(tokens_this_hour: int, last_batch_no: int) -> None:
        metering = ImportMetering(
            project_id=caller.project_id,
            export_id=export_id,
            name="test-model",
            tokens_this_hour=tokens_this_hour,
            tokens_today=tokens_this_hour,
            requests_today=1,
        )
        quotas.set(
            [
                ImportQuotas(
                    export_id=export_id, name="test-model", priced=False, tokens_per_hour=20
                )
            ],
            None,
            [metering],
            hour,
            last_batch_no,
        )

    with time_machine.travel(hour.replace(minute=30), tick=False):
        sync(tokens_this_hour=0, last_batch_no=0)
        async with lifespan(app):
            meter.add(
                caller,
                make_service("test-proj", "test-run"),
                export_id.hex,
                "test-model",
                input_tokens=9,
                cached_input_tokens=0,
                output_tokens=1,
            )
            quotas.add_tokens(caller, export_id.hex, "test-model", 10)
        assert (tmp_path / "metering" / "1.json").exists()
        # The quotas have got the batch, so a sync that includes it does not count it twice.
        sync(tokens_this_hour=10, last_batch_no=1)
        quotas.check_request(caller, export_id.hex, "test-model", stream=False, n=1)


@pytest.mark.asyncio
async def test_restarted_app_counts_from_the_last_sync_and_its_later_batches(
    tmp_path: Path, system_mocks: Mocks
) -> None:
    nginx_dir = tmp_path / "nginx"
    (nginx_dir / "sites-enabled").mkdir(parents=True)
    caller = ProxyCaller(project_id=uuid.uuid4(), user_id=uuid.uuid4(), owner_id=uuid.uuid4())
    service = make_service("exporter-proj", "test-run")
    export_id = uuid.uuid4()
    hour = datetime(2026, 11, 20, 10, tzinfo=timezone.utc)
    with time_machine.travel(hour.replace(minute=30), tick=False):
        meter = GatewayProxyMeter(tmp_path / "metering")
        for tokens in (10, 40):
            meter.add(
                caller,
                service,
                export_id.hex,
                "test-model",
                input_tokens=tokens,
                cached_input_tokens=0,
                output_tokens=0,
            )
            await meter.flush()
        # The last metering before the restart: 60 tokens this hour, the replica's batch 1 included.
        import_quotas = [
            ImportQuotas(export_id=export_id, name="test-model", priced=False, tokens_per_hour=100)
        ]
        quotas = GatewayProxyQuotas(tmp_path / "import-quotas.json")
        quotas.set(
            import_quotas,
            None,
            [
                ImportMetering(
                    project_id=caller.project_id,
                    export_id=export_id,
                    name="test-model",
                    tokens_this_hour=60,
                    tokens_today=60,
                    requests_today=2,
                )
            ],
            hour,
            1,
        )
        # A sync without the metering, as when the server fails to read it, keeps it.
        quotas.set(import_quotas, None)
        quotas.save()

        quotas = GatewayProxyQuotas(tmp_path / "import-quotas.json")
        app = make_app(
            repo=GatewayProxyRepo(),
            nginx=Nginx(nginx_dir=nginx_dir),
            meter=GatewayProxyMeter(tmp_path / "metering"),
            quotas=quotas,
        )
        async with lifespan(app):
            # The quota is reached with the 40 tokens of batch 2, which the sync does not include.
            with pytest.raises(ProxyError) as exc_info:
                quotas.check_request(caller, export_id.hex, "test-model", stream=False, n=1)
            assert exc_info.value.status_code == 429
