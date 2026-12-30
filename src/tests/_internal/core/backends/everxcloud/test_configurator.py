from unittest.mock import patch

import pytest

from dstack._internal.core.backends.everxcloud.configurator import EverXCloudConfigurator
from dstack._internal.core.backends.everxcloud.models import (
    EverXCloudBackendConfigWithCreds,
    EverXCloudCreds,
)
from dstack._internal.core.errors import BackendInvalidCredentialsError

VALIDATE = (
    "dstack._internal.core.backends.everxcloud.api_client.EverXCloudApiClient.validate_api_key"
)


class TestEverXCloudConfigurator:
    def test_validate_config_valid(self):
        config = EverXCloudBackendConfigWithCreds(creds=EverXCloudCreds(api_key="valid"))
        with patch(VALIDATE, return_value=True):
            EverXCloudConfigurator().validate_config(config, default_creds_enabled=True)

    def test_validate_config_invalid(self):
        config = EverXCloudBackendConfigWithCreds(creds=EverXCloudCreds(api_key="invalid"))
        with (
            patch(VALIDATE, return_value=False),
            pytest.raises(BackendInvalidCredentialsError) as exc_info,
        ):
            EverXCloudConfigurator().validate_config(config, default_creds_enabled=True)
        assert exc_info.value.fields == [["creds", "api_key"]]

    def test_roundtrip_through_backend_record(self):
        configurator = EverXCloudConfigurator()
        config = EverXCloudBackendConfigWithCreds(
            regions=["sg"], creds=EverXCloudCreds(api_key="secret")
        )

        record = configurator.create_backend("main", config)

        assert "secret" not in record.config
        restored = configurator.get_backend_config_with_creds(record)
        assert restored.regions == ["sg"]
        assert restored.creds.api_key == "secret"
        assert not hasattr(configurator.get_backend_config_without_creds(record), "creds")
