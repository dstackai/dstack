from unittest.mock import patch

import pytest
from verda.exceptions import APIException

from dstack._internal.core.backends.verda.configurator import (
    VerdaConfigurator,
)
from dstack._internal.core.backends.verda.models import (
    VerdaBackendConfigWithCreds,
    VerdaCreds,
)
from dstack._internal.core.errors import BackendInvalidCredentialsError


class TestVerdaConfigurator:
    def test_validate_config_valid(self):
        config = VerdaBackendConfigWithCreds(
            type="verda",
            creds=VerdaCreds(client_id="valid", client_secret="valid"),
            regions=["FIN-01"],
        )
        with patch("dstack._internal.core.backends.verda.configurator.VerdaClient"):
            VerdaConfigurator().validate_config(config, default_creds_enabled=True)

    def test_validate_config_invalid_creds(self):
        config = VerdaBackendConfigWithCreds(
            type="verda",
            creds=VerdaCreds(client_id="invalid", client_secret="invalid"),
            regions=["FIN-01"],
        )
        with (
            patch(
                "dstack._internal.core.backends.verda.configurator.VerdaClient",
                side_effect=APIException("unauthorized_request", "Invalid client credentials"),
            ),
            pytest.raises(BackendInvalidCredentialsError) as exc_info,
        ):
            VerdaConfigurator().validate_config(config, default_creds_enabled=True)
        assert exc_info.value.fields == [["creds", "client_id"], ["creds", "client_secret"]]
