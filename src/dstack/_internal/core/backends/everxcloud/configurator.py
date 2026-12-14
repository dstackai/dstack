import json
from contextlib import closing

from dstack._internal.core.backends.base.configurator import (
    BackendRecord,
    Configurator,
    raise_invalid_credentials_error,
)
from dstack._internal.core.backends.everxcloud.api_client import EverXCloudApiClient
from dstack._internal.core.backends.everxcloud.backend import EverXCloudBackend
from dstack._internal.core.backends.everxcloud.models import (
    AnyEverXCloudCreds,
    EverXCloudBackendConfig,
    EverXCloudBackendConfigWithCreds,
    EverXCloudConfig,
    EverXCloudCreds,
    EverXCloudStoredConfig,
)
from dstack._internal.core.models.backends.base import (
    BackendType,
)
from dstack._internal.core.models.common import validate_extra_ignore, validate_json_extra_ignore


class EverXCloudConfigurator(
    Configurator[
        EverXCloudBackendConfig,
        EverXCloudBackendConfigWithCreds,
    ]
):
    TYPE = BackendType.EVERXCLOUD
    BACKEND_CLASS = EverXCloudBackend

    def validate_config(
        self, config: EverXCloudBackendConfigWithCreds, default_creds_enabled: bool
    ):
        self._validate_creds(config.creds)

    def create_backend(
        self, project_name: str, config: EverXCloudBackendConfigWithCreds
    ) -> BackendRecord:
        return BackendRecord(
            config=EverXCloudStoredConfig(
                **validate_extra_ignore(EverXCloudBackendConfig, config).model_dump()
            ).model_dump_json(),
            auth=EverXCloudCreds.model_validate(config.creds).model_dump_json(),
        )

    def get_backend_config_with_creds(
        self, record: BackendRecord
    ) -> EverXCloudBackendConfigWithCreds:
        config = self._get_config(record)
        return validate_extra_ignore(EverXCloudBackendConfigWithCreds, config)

    def get_backend_config_without_creds(self, record: BackendRecord) -> EverXCloudBackendConfig:
        config = self._get_config(record)
        return validate_extra_ignore(EverXCloudBackendConfig, config)

    def get_backend(self, record: BackendRecord) -> EverXCloudBackend:
        config = self._get_config(record)
        return EverXCloudBackend(config=config)

    def _get_config(self, record: BackendRecord) -> EverXCloudConfig:
        return validate_extra_ignore(
            EverXCloudConfig,
            {
                **json.loads(record.config),
                "creds": validate_json_extra_ignore(EverXCloudCreds, record.auth),
            },
        )

    def _validate_creds(self, creds: AnyEverXCloudCreds):
        if not isinstance(creds, EverXCloudCreds):
            raise_invalid_credentials_error(fields=[["creds"]])
        with closing(EverXCloudApiClient(creds.api_key)) as client:
            is_valid = client.validate_api_key()
        if not is_valid:
            raise_invalid_credentials_error(fields=[["creds", "api_key"]])
