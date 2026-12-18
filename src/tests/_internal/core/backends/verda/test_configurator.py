from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from verda.exceptions import APIException

from dstack._internal.core.backends.verda.configurator import (
    VerdaConfigurator,
)
from dstack._internal.core.backends.verda.models import (
    VerdaBackendConfigWithCreds,
    VerdaCreds,
)
from dstack._internal.core.errors import BackendInvalidCredentialsError, ServerClientError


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

    @pytest.mark.parametrize(
        "get_volume_by_id",
        [
            pytest.param(
                Mock(side_effect=APIException("invalid_request", "Invalid volume id")),
                id="volume-not-found",
            ),
            pytest.param(
                Mock(return_value=SimpleNamespace(is_os_volume=False)),
                id="not-an-os-volume",
            ),
            pytest.param(
                Mock(
                    return_value=SimpleNamespace(
                        is_os_volume=True, location="FIN-03", status="detached"
                    )
                ),
                id="volume-in-another-region",
            ),
            pytest.param(
                Mock(
                    return_value=SimpleNamespace(
                        is_os_volume=True, location="FIN-01", status="attached"
                    )
                ),
                id="volume-not-detached",
            ),
        ],
    )
    def test_validate_config_invalid_os_volume(self, get_volume_by_id):
        config = VerdaBackendConfigWithCreds(
            type="verda",
            creds=VerdaCreds(client_id="valid", client_secret="valid"),
            os_volume_ids={"FIN-01": "volume-id"},
        )
        with (
            patch("dstack._internal.core.backends.verda.configurator.VerdaClient") as client_cls,
            pytest.raises(ServerClientError) as exc_info,
        ):
            client_cls.return_value.volumes.get_by_id = get_volume_by_id
            VerdaConfigurator().validate_config(config, default_creds_enabled=True)
        assert exc_info.value.fields == [["os_volume_ids"]]
