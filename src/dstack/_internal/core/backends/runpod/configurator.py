import json
from contextlib import closing

from dstack._internal.core.backends.base.configurator import (
    BackendRecord,
    Configurator,
    raise_invalid_credentials_error,
)
from dstack._internal.core.backends.runpod import api_client
from dstack._internal.core.backends.runpod.backend import RunpodBackend
from dstack._internal.core.backends.runpod.models import (
    RunpodBackendConfig,
    RunpodBackendConfigWithCreds,
    RunpodConfig,
    RunpodCreds,
    RunpodStoredConfig,
)
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.common import validate_extra_ignore, validate_json_extra_ignore


class RunpodConfigurator(
    Configurator[
        RunpodBackendConfig,
        RunpodBackendConfigWithCreds,
    ]
):
    TYPE = BackendType.RUNPOD
    BACKEND_CLASS = RunpodBackend

    def validate_config(self, config: RunpodBackendConfigWithCreds, default_creds_enabled: bool):
        self._validate_runpod_api_key(config.creds.api_key)

    def create_backend(
        self, project_name: str, config: RunpodBackendConfigWithCreds
    ) -> BackendRecord:
        return BackendRecord(
            config=RunpodStoredConfig(
                **validate_extra_ignore(RunpodBackendConfig, config).model_dump()
            ).model_dump_json(),
            auth=RunpodCreds.model_validate(config.creds).model_dump_json(),
        )

    def get_backend_config_with_creds(self, record: BackendRecord) -> RunpodBackendConfigWithCreds:
        config = self._get_config(record)
        return validate_extra_ignore(RunpodBackendConfigWithCreds, config)

    def get_backend_config_without_creds(self, record: BackendRecord) -> RunpodBackendConfig:
        config = self._get_config(record)
        return validate_extra_ignore(RunpodBackendConfig, config)

    def get_backend(self, record: BackendRecord) -> RunpodBackend:
        config = self._get_config(record)
        return RunpodBackend(config=config)

    def _get_config(self, record: BackendRecord) -> RunpodConfig:
        return validate_extra_ignore(
            RunpodConfig,
            {
                **json.loads(record.config),
                "creds": validate_json_extra_ignore(RunpodCreds, record.auth),
            },
        )

    def _validate_runpod_api_key(self, api_key: str):
        with closing(api_client.RunpodApiClient(api_key=api_key)) as client:
            is_valid = client.validate_api_key()
        if not is_valid:
            raise_invalid_credentials_error(fields=[["creds", "api_key"]])
