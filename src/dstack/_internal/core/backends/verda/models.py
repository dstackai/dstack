from typing import Annotated, Dict, List, Literal, Optional, Union

from pydantic import Field

from dstack._internal.core.models.common import CoreModel


class VerdaAPIKeyCreds(CoreModel):
    type: Annotated[Literal["api_key"], Field(description="The type of credentials")] = "api_key"
    client_id: Annotated[str, Field(description="The client ID")]
    client_secret: Annotated[str, Field(description="The client secret")]


AnyVerdaCreds = VerdaAPIKeyCreds
VerdaCreds = AnyVerdaCreds


class VerdaBackendConfig(CoreModel):
    type: Annotated[Literal["verda", "datacrunch"], Field(description="The type of backend")]
    regions: Annotated[
        Optional[List[str]],
        Field(description="The list of Verda regions. Omit to use all regions"),
    ] = None
    os_volume_ids: Annotated[
        Optional[Dict[str, str]],
        Field(
            description=(
                "The mapping from Verda regions to the IDs of detached OS volumes"
                " to boot instances from."
                " Each instance boots from its own clone of the volume in its region."
                " If set, instances are provisioned only in the regions with an OS volume"
            )
        ),
    ] = None
    experimental_instance_types: Annotated[
        Optional[List[str]],
        Field(
            description=(
                "The list of instance type names to allow provisioning in addition to"
                " the standard supported instance families. Only works for instance types"
                " included in `dstack`'s pricing catalog (`gpuhunt`)"
            )
        ),
    ] = None


class VerdaBackendConfigWithCreds(VerdaBackendConfig):
    creds: Annotated[AnyVerdaCreds, Field(description="The credentials")]


AnyVerdaBackendConfig = Union[VerdaBackendConfig, VerdaBackendConfigWithCreds]


class VerdaStoredConfig(VerdaBackendConfig):
    pass


class VerdaConfig(VerdaStoredConfig):
    creds: AnyVerdaCreds
