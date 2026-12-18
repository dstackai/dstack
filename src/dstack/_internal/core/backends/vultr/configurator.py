import json
from contextlib import closing

from dstack._internal.core.backends.base.configurator import (
    BackendRecord,
    Configurator,
    raise_invalid_credentials_error,
)
from dstack._internal.core.backends.models import (
    VultrBackendConfigWithCreds,
)
from dstack._internal.core.backends.vultr import api_client
from dstack._internal.core.backends.vultr.backend import VultrBackend
from dstack._internal.core.backends.vultr.models import (
    VultrBackendConfig,
    VultrConfig,
    VultrCreds,
    VultrStoredConfig,
)
from dstack._internal.core.models.backends.base import (
    BackendType,
)
from dstack._internal.core.models.common import validate_extra_ignore, validate_json_extra_ignore

REGIONS = []


class VultrConfigurator(
    Configurator[
        VultrBackendConfig,
        VultrBackendConfigWithCreds,
    ]
):
    TYPE = BackendType.VULTR
    BACKEND_CLASS = VultrBackend

    def validate_config(self, config: VultrBackendConfigWithCreds, default_creds_enabled: bool):
        self._validate_vultr_api_key(config.creds.api_key)

    def create_backend(
        self, project_name: str, config: VultrBackendConfigWithCreds
    ) -> BackendRecord:
        if config.regions is None:
            config.regions = REGIONS
        return BackendRecord(
            config=VultrStoredConfig(
                **validate_extra_ignore(VultrBackendConfig, config).model_dump()
            ).model_dump_json(),
            auth=VultrCreds.model_validate(config.creds).model_dump_json(),
        )

    def get_backend_config_with_creds(self, record: BackendRecord) -> VultrBackendConfigWithCreds:
        config = self._get_config(record)
        return validate_extra_ignore(VultrBackendConfigWithCreds, config)

    def get_backend_config_without_creds(self, record: BackendRecord) -> VultrBackendConfig:
        config = self._get_config(record)
        return validate_extra_ignore(VultrBackendConfig, config)

    def get_backend(self, record: BackendRecord) -> VultrBackend:
        config = self._get_config(record)
        return VultrBackend(config=config)

    def _get_config(self, record: BackendRecord) -> VultrConfig:
        return validate_extra_ignore(
            VultrConfig,
            {
                **json.loads(record.config),
                "creds": validate_json_extra_ignore(VultrCreds, record.auth),
            },
        )

    def _validate_vultr_api_key(self, api_key: str):
        with closing(api_client.VultrApiClient(api_key=api_key)) as client:
            is_valid = client.validate_api_key()
        if not is_valid:
            raise_invalid_credentials_error(fields=[["creds", "api_key"]])
