import json
from contextlib import closing

from dstack._internal.core.backends.base.configurator import (
    BackendRecord,
    Configurator,
    raise_invalid_credentials_error,
)
from dstack._internal.core.backends.cloudrift.api_client import RiftClient
from dstack._internal.core.backends.cloudrift.backend import CloudRiftBackend
from dstack._internal.core.backends.cloudrift.models import (
    AnyCloudRiftCreds,
    CloudRiftBackendConfig,
    CloudRiftBackendConfigWithCreds,
    CloudRiftConfig,
    CloudRiftCreds,
    CloudRiftStoredConfig,
)
from dstack._internal.core.models.backends.base import (
    BackendType,
)
from dstack._internal.core.models.common import validate_extra_ignore, validate_json_extra_ignore


class CloudRiftConfigurator(
    Configurator[
        CloudRiftBackendConfig,
        CloudRiftBackendConfigWithCreds,
    ]
):
    TYPE = BackendType.CLOUDRIFT
    BACKEND_CLASS = CloudRiftBackend

    def validate_config(
        self, config: CloudRiftBackendConfigWithCreds, default_creds_enabled: bool
    ):
        self._validate_creds(config.creds)

    def create_backend(
        self, project_name: str, config: CloudRiftBackendConfigWithCreds
    ) -> BackendRecord:
        return BackendRecord(
            config=CloudRiftStoredConfig(
                **validate_extra_ignore(CloudRiftBackendConfig, config).model_dump()
            ).model_dump_json(),
            auth=CloudRiftCreds.model_validate(config.creds).model_dump_json(),
        )

    def get_backend_config_with_creds(
        self, record: BackendRecord
    ) -> CloudRiftBackendConfigWithCreds:
        config = self._get_config(record)
        return validate_extra_ignore(CloudRiftBackendConfigWithCreds, config)

    def get_backend_config_without_creds(self, record: BackendRecord) -> CloudRiftBackendConfig:
        config = self._get_config(record)
        return validate_extra_ignore(CloudRiftBackendConfig, config)

    def get_backend(self, record: BackendRecord) -> CloudRiftBackend:
        config = self._get_config(record)
        return CloudRiftBackend(config=config)

    def _get_config(self, record: BackendRecord) -> CloudRiftConfig:
        return validate_extra_ignore(
            CloudRiftConfig,
            {
                **json.loads(record.config),
                "creds": validate_json_extra_ignore(CloudRiftCreds, record.auth),
            },
        )

    def _validate_creds(self, creds: AnyCloudRiftCreds):
        if not isinstance(creds, CloudRiftCreds):
            raise_invalid_credentials_error(fields=[["creds"]])
        with closing(RiftClient(creds.api_key)) as client:
            is_valid = client.validate_api_key()
        if not is_valid:
            raise_invalid_credentials_error(fields=[["creds", "api_key"]])
