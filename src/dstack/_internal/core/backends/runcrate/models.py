from typing import Annotated, List, Literal, Optional, Union

from pydantic import Field

from dstack._internal.core.models.common import CoreModel


class RuncrateAPIKeyCreds(CoreModel):
    type: Annotated[Literal["api_key"], Field(description="The type of credentials")] = "api_key"
    api_key: Annotated[str, Field(description="The Runcrate API key", min_length=1)]


AnyRuncrateCreds = RuncrateAPIKeyCreds
RuncrateCreds = AnyRuncrateCreds


class RuncrateBackendConfig(CoreModel):
    type: Annotated[Literal["runcrate"], Field(description="The type of backend")] = "runcrate"
    regions: Annotated[
        Optional[List[str]],
        Field(description="The list of Runcrate regions. Omit to use all regions"),
    ] = None


class RuncrateBackendConfigWithCreds(RuncrateBackendConfig):
    creds: Annotated[AnyRuncrateCreds, Field(description="The credentials")]


AnyRuncrateBackendConfig = Union[RuncrateBackendConfig, RuncrateBackendConfigWithCreds]


class RuncrateStoredConfig(RuncrateBackendConfig):
    pass


class RuncrateConfig(RuncrateStoredConfig):
    creds: AnyRuncrateCreds
