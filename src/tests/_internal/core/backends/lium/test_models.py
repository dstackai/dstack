from typing import Annotated

import pytest
from pydantic import Field, TypeAdapter, ValidationError

from dstack._internal.core.backends.lium.models import LiumBackendConfigWithCreds
from dstack._internal.core.backends.models import (
    AnyBackendFileConfigWithCreds,
    BackendConfigWithCreds,
)
from dstack._internal.core.models.volumes import VolumeConfiguration


class TestLiumBackendConfig:
    def test_api_and_server_file_configs_accept_lium(self):
        data = {
            "type": "lium",
            "regions": ["us-ia", "de-he"],
            "creds": {"type": "api_key", "api_key": "test-key"},
        }
        api_config = BackendConfigWithCreds.model_validate(data).root
        file_config = TypeAdapter(
            Annotated[AnyBackendFileConfigWithCreds, Field(discriminator="type")]
        ).validate_python(data)

        assert isinstance(api_config, LiumBackendConfigWithCreds)
        assert api_config == file_config


class TestLiumVolumeConfiguration:
    @pytest.mark.parametrize("field,value", [("size", "100GB"), ("region", "us-ia")])
    def test_rejects_unsupported_size_and_region(self, field, value):
        with pytest.raises(ValidationError):
            VolumeConfiguration.model_validate({"backend": "lium", field: value})
