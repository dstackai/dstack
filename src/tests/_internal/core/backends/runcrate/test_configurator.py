from datetime import timedelta

import pytest

from dstack._internal.core.backends.configurators import (
    get_configurator,
    list_available_backend_types,
)
from dstack._internal.core.backends.models import BackendConfigWithCreds
from dstack._internal.core.backends.runcrate.api_client import API_URL
from dstack._internal.core.backends.runcrate.backend import RuncrateBackend
from dstack._internal.core.backends.runcrate.compute import RuncrateCompute
from dstack._internal.core.backends.runcrate.configurator import RuncrateConfigurator
from dstack._internal.core.backends.runcrate.models import (
    RuncrateAPIKeyCreds,
    RuncrateBackendConfigWithCreds,
)
from dstack._internal.core.errors import BackendInvalidCredentialsError, ServerClientError
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.server.background.pipeline_tasks.common import get_provisioning_timeout


class TestRuncrateConfigurator:
    def test_registered(self):
        assert BackendType.RUNCRATE in list_available_backend_types()
        assert isinstance(get_configurator(BackendType.RUNCRATE), RuncrateConfigurator)
        parsed = BackendConfigWithCreds.model_validate(
            {
                "type": "runcrate",
                "creds": {"type": "api_key", "api_key": "rc_live_test"},
                "regions": ["global"],
            }
        )
        assert isinstance(parsed.root, RuncrateBackendConfigWithCreds)
        assert get_provisioning_timeout(BackendType.RUNCRATE, "offer-1") == timedelta(minutes=20)

    def test_validate_config_valid_with_regions_and_global(self, http_mock):
        http_mock.get(
            f"{API_URL}/billing/balance",
            json={"data": {"creditsBalance": 25.0, "activeUsageCost": 0.0}},
        )
        config = RuncrateBackendConfigWithCreds(
            creds=RuncrateAPIKeyCreds(api_key="rc_live_valid"),
            regions=["global", "helsinki-finland-5"],
        )

        RuncrateConfigurator().validate_config(config, default_creds_enabled=True)

        assert http_mock.last_request.headers["Authorization"] == "Bearer rc_live_valid"

    @pytest.mark.parametrize("status_code", [401, 403])
    def test_validate_config_invalid_creds(self, http_mock, status_code):
        http_mock.get(
            f"{API_URL}/billing/balance",
            status_code=status_code,
            json={"error": {"code": "unauthorized", "message": "Invalid API key"}},
        )
        config = RuncrateBackendConfigWithCreds(
            creds=RuncrateAPIKeyCreds(api_key="rc_live_invalid"),
        )

        with pytest.raises(BackendInvalidCredentialsError) as exc_info:
            RuncrateConfigurator().validate_config(config, default_creds_enabled=True)

        assert exc_info.value.fields == [["creds", "api_key"]]

    def test_validate_config_rejects_blank_region(self, http_mock):
        config = RuncrateBackendConfigWithCreds(
            creds=RuncrateAPIKeyCreds(api_key="rc_live_valid"),
            regions=["helsinki-finland-5", "  "],
        )

        with pytest.raises(ServerClientError) as exc_info:
            RuncrateConfigurator().validate_config(config, default_creds_enabled=True)

        assert exc_info.value.fields == [["regions"]]
        assert not http_mock.called

    def test_config_round_trip_strips_creds_and_builds_backend(self):
        config = RuncrateBackendConfigWithCreds(
            creds=RuncrateAPIKeyCreds(api_key="rc_live_secret"),
            regions=["desmoines-usa-1", "global"],
        )
        configurator = RuncrateConfigurator()
        record = configurator.create_backend("main", config)

        assert "rc_live_secret" not in record.config
        assert "rc_live_secret" in record.auth

        with_creds = configurator.get_backend_config_with_creds(record)
        assert with_creds.creds.api_key == "rc_live_secret"
        assert with_creds.regions == ["desmoines-usa-1", "global"]

        without_creds = configurator.get_backend_config_without_creds(record)
        assert not hasattr(without_creds, "creds")
        assert without_creds.regions == ["desmoines-usa-1", "global"]

        backend = configurator.get_backend(record)
        try:
            assert isinstance(backend, RuncrateBackend)
            assert isinstance(backend.compute(), RuncrateCompute)
        finally:
            backend.compute().close()
