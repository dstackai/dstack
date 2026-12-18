import json

from verda import VerdaClient
from verda.exceptions import APIException

from dstack._internal.core.backends.base.configurator import (
    BackendRecord,
    Configurator,
    raise_invalid_credentials_error,
)
from dstack._internal.core.backends.verda.backend import VerdaBackend
from dstack._internal.core.backends.verda.models import (
    VerdaBackendConfig,
    VerdaBackendConfigWithCreds,
    VerdaConfig,
    VerdaCreds,
    VerdaStoredConfig,
)
from dstack._internal.core.errors import ServerClientError
from dstack._internal.core.models.backends.base import (
    BackendType,
)
from dstack._internal.core.models.common import validate_extra_ignore, validate_json_extra_ignore


class VerdaConfigurator(
    Configurator[
        VerdaBackendConfig,
        VerdaBackendConfigWithCreds,
    ]
):
    TYPE = BackendType.VERDA
    BACKEND_CLASS = VerdaBackend

    def validate_config(self, config: VerdaBackendConfigWithCreds, default_creds_enabled: bool):
        client = self._validate_creds(config.creds)
        self._check_config_os_volume(client, config)

    def create_backend(
        self, project_name: str, config: VerdaBackendConfigWithCreds
    ) -> BackendRecord:
        return BackendRecord(
            config=VerdaStoredConfig(
                **validate_extra_ignore(VerdaBackendConfig, config).model_dump()
            ).model_dump_json(),
            auth=VerdaCreds.model_validate(config.creds).model_dump_json(),
        )

    def get_backend_config_with_creds(self, record: BackendRecord) -> VerdaBackendConfigWithCreds:
        config = self._get_config(record)
        return validate_extra_ignore(VerdaBackendConfigWithCreds, config)

    def get_backend_config_without_creds(self, record: BackendRecord) -> VerdaBackendConfig:
        config = self._get_config(record)
        return validate_extra_ignore(VerdaBackendConfig, config)

    def get_backend(self, record: BackendRecord) -> VerdaBackend:
        config = self._get_config(record)
        return VerdaBackend(config=config)

    def _get_config(self, record: BackendRecord) -> VerdaConfig:
        return validate_extra_ignore(
            VerdaConfig,
            {
                **json.loads(record.config),
                "creds": validate_json_extra_ignore(VerdaCreds, record.auth),
            },
        )

    def _validate_creds(self, creds: VerdaCreds) -> VerdaClient:
        try:
            return VerdaClient(
                client_id=creds.client_id,
                client_secret=creds.client_secret,
            )
        except APIException as e:
            if e.code == "unauthorized_request":
                raise_invalid_credentials_error(
                    fields=[["creds", "client_id"], ["creds", "client_secret"]]
                )
            raise

    def _check_config_os_volume(self, client: VerdaClient, config: VerdaBackendConfigWithCreds):
        if config.os_volume_id is None:
            return
        try:
            volume = client.volumes.get_by_id(config.os_volume_id)
        except APIException as e:
            raise ServerClientError(
                f"Failed to get OS volume {config.os_volume_id}: {e.message}",
                fields=[["os_volume_id"]],
            )
        if not volume.is_os_volume:
            raise ServerClientError(
                f"Volume {config.os_volume_id} is not an OS volume",
                fields=[["os_volume_id"]],
            )
        if volume.status != "detached":
            raise ServerClientError(
                f"Volume {config.os_volume_id} is not detached",
                fields=[["os_volume_id"]],
            )
