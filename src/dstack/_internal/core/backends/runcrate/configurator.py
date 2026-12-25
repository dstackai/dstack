import json
from contextlib import closing
from typing import List, Optional

from dstack._internal.core.backends.base.configurator import (
    BackendRecord,
    Configurator,
    raise_invalid_credentials_error,
)
from dstack._internal.core.backends.runcrate.api_client import RuncrateAPIClient
from dstack._internal.core.backends.runcrate.backend import RuncrateBackend
from dstack._internal.core.backends.runcrate.models import (
    AnyRuncrateCreds,
    RuncrateBackendConfig,
    RuncrateBackendConfigWithCreds,
    RuncrateConfig,
    RuncrateCreds,
    RuncrateStoredConfig,
)
from dstack._internal.core.errors import ServerClientError
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.common import validate_extra_ignore, validate_json_extra_ignore


class RuncrateConfigurator(
    Configurator[
        RuncrateBackendConfig,
        RuncrateBackendConfigWithCreds,
    ]
):
    TYPE = BackendType.RUNCRATE
    BACKEND_CLASS = RuncrateBackend

    def validate_config(
        self, config: RuncrateBackendConfigWithCreds, default_creds_enabled: bool
    ) -> None:
        self._validate_regions(config.regions)
        self._validate_creds(config.creds)

    def create_backend(
        self, project_name: str, config: RuncrateBackendConfigWithCreds
    ) -> BackendRecord:
        return BackendRecord(
            config=RuncrateStoredConfig(
                **validate_extra_ignore(RuncrateBackendConfig, config).model_dump()
            ).model_dump_json(),
            auth=RuncrateCreds.model_validate(config.creds).model_dump_json(),
        )

    def get_backend_config_with_creds(
        self, record: BackendRecord
    ) -> RuncrateBackendConfigWithCreds:
        config = self._get_config(record)
        return validate_extra_ignore(RuncrateBackendConfigWithCreds, config)

    def get_backend_config_without_creds(self, record: BackendRecord) -> RuncrateBackendConfig:
        config = self._get_config(record)
        return validate_extra_ignore(RuncrateBackendConfig, config)

    def get_backend(self, record: BackendRecord) -> RuncrateBackend:
        config = self._get_config(record)
        return RuncrateBackend(config=config)

    def _get_config(self, record: BackendRecord) -> RuncrateConfig:
        return validate_extra_ignore(
            RuncrateConfig,
            {
                **json.loads(record.config),
                "creds": validate_json_extra_ignore(RuncrateCreds, record.auth),
            },
        )

    def _validate_regions(self, regions: Optional[List[str]]) -> None:
        if not regions:
            return
        if any(not region.strip() for region in regions):
            raise ServerClientError(
                msg="Runcrate region names must not be empty",
                fields=[["regions"]],
            )

    def _validate_creds(self, creds: AnyRuncrateCreds) -> None:
        if not isinstance(creds, RuncrateCreds):
            raise_invalid_credentials_error(fields=[["creds"]])
        with closing(RuncrateAPIClient(creds.api_key)) as client:
            is_valid = client.validate_api_key()
        if not is_valid:
            raise_invalid_credentials_error(fields=[["creds", "api_key"]])
