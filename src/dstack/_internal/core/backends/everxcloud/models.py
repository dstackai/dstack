from typing import Annotated, List, Literal, Optional, Union

from pydantic import Field

from dstack._internal.core.models.common import CoreModel


class EverXCloudAPIKeyCreds(CoreModel):
    type: Annotated[Literal["api_key"], Field(description="The type of credentials")] = "api_key"
    api_key: Annotated[str, Field(description="The API key")]


AnyEverXCloudCreds = EverXCloudAPIKeyCreds
EverXCloudCreds = AnyEverXCloudCreds


class EverXCloudBackendConfig(CoreModel):
    type: Annotated[Literal["everxcloud"], Field(description="The type of backend")] = "everxcloud"
    regions: Annotated[
        Optional[List[str]],
        Field(description="The list of EverXCloud regions. Omit to use all regions"),
    ] = None


class EverXCloudBackendConfigWithCreds(EverXCloudBackendConfig):
    creds: Annotated[AnyEverXCloudCreds, Field(description="The credentials")]


AnyEverXCloudBackendConfig = Union[EverXCloudBackendConfig, EverXCloudBackendConfigWithCreds]


class EverXCloudStoredConfig(EverXCloudBackendConfig):
    pass


class EverXCloudConfig(EverXCloudStoredConfig):
    creds: AnyEverXCloudCreds
