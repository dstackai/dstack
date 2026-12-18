import json
from contextlib import closing

from dstack._internal.core.backends.base.configurator import (
    BackendRecord,
    Configurator,
    raise_invalid_credentials_error,
)
from dstack._internal.core.backends.crusoe.backend import CrusoeBackend
from dstack._internal.core.backends.crusoe.models import (
    CrusoeBackendConfig,
    CrusoeBackendConfigWithCreds,
    CrusoeConfig,
    CrusoeCreds,
    CrusoeStoredConfig,
)
from dstack._internal.core.backends.crusoe.resources import CrusoeClient
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.common import validate_extra_ignore, validate_json_extra_ignore


class CrusoeConfigurator(
    Configurator[
        CrusoeBackendConfig,
        CrusoeBackendConfigWithCreds,
    ]
):
    TYPE = BackendType.CRUSOE
    BACKEND_CLASS = CrusoeBackend

    def validate_config(self, config: CrusoeBackendConfigWithCreds, default_creds_enabled: bool):
        with closing(CrusoeClient(config.creds, config.project_id)) as client:
            self._validate_config(client, config)

    def create_backend(
        self, project_name: str, config: CrusoeBackendConfigWithCreds
    ) -> BackendRecord:
        return BackendRecord(
            config=CrusoeStoredConfig(
                **validate_extra_ignore(CrusoeBackendConfig, config).model_dump()
            ).model_dump_json(),
            auth=CrusoeCreds.model_validate(config.creds).model_dump_json(),
        )

    def get_backend_config_with_creds(self, record: BackendRecord) -> CrusoeBackendConfigWithCreds:
        config = self._get_config(record)
        return validate_extra_ignore(CrusoeBackendConfigWithCreds, config)

    def get_backend_config_without_creds(self, record: BackendRecord) -> CrusoeBackendConfig:
        config = self._get_config(record)
        return validate_extra_ignore(CrusoeBackendConfig, config)

    def get_backend(self, record: BackendRecord) -> CrusoeBackend:
        config = self._get_config(record)
        return CrusoeBackend(config=config)

    def _get_config(self, record: BackendRecord) -> CrusoeConfig:
        return validate_extra_ignore(
            CrusoeConfig,
            {
                **json.loads(record.config),
                "creds": validate_json_extra_ignore(CrusoeCreds, record.auth),
            },
        )

    def _validate_config(self, client: CrusoeClient, config: CrusoeBackendConfigWithCreds):
        try:
            client.list_quotas()
        except Exception as e:
            raise_invalid_credentials_error(
                fields=[["creds"]],
                details=str(e),
            )
        if config.regions:
            try:
                available = set(client.list_locations())
            except Exception:
                return
            invalid = set(config.regions) - available
            if invalid:
                raise_invalid_credentials_error(
                    fields=[["regions"]],
                    details=(
                        f"Unknown regions: {sorted(invalid)}. Valid regions: {sorted(available)}"
                    ),
                )
