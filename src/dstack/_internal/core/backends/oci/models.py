from typing import Annotated, Dict, List, Literal, Optional, Self, Union

from pydantic import Field, RootModel, model_validator

from dstack._internal.core.models.common import CoreModel


class OCIClientCreds(CoreModel):
    type: Annotated[Literal["client"], Field(description="The type of credentials")] = "client"
    user: Annotated[str, Field(description="User OCID")]
    tenancy: Annotated[str, Field(description="Tenancy OCID")]
    key_file: Annotated[
        Optional[str],
        Field(
            description="Path to the user's private PEM key. Either this or `key_content` should be set"
        ),
    ] = None
    key_content: Annotated[
        Optional[str],
        Field(
            description="Content of the user's private PEM key. Either this or `key_file` should be set"
        ),
    ] = None
    pass_phrase: Annotated[
        Optional[str], Field(description="Passphrase for the private PEM key if it is encrypted")
    ] = None
    fingerprint: Annotated[str, Field(description="User's public key fingerprint")]
    region: Annotated[
        str, Field(description="Name or key of any region the tenancy is subscribed to")
    ]

    @model_validator(mode="after")
    def key_file_xor_key_content(self) -> Self:
        key_file, key_content = self.key_file, self.key_content
        if key_file and key_content:
            raise ValueError("key_file and key_content are mutually exclusive")
        if not key_file and not key_content:
            raise ValueError("Either key_file or key_content should be set")
        return self


class OCIDefaultCreds(CoreModel):
    type: Annotated[Literal["default"], Field(description="The type of credentials")] = "default"
    file: Annotated[str, Field(description="Path to the OCI CLI-compatible config file")] = (
        "~/.oci/config"
    )
    profile: Annotated[str, Field(description="Profile to load from the config file")] = "DEFAULT"


AnyOCICreds = Union[OCIClientCreds, OCIDefaultCreds]


class OCICreds(RootModel[Annotated[AnyOCICreds, Field(discriminator="type")]]):
    pass


class OCIBackendConfig(CoreModel):
    type: Annotated[Literal["oci"], Field(description="The type of backend")] = "oci"
    regions: Annotated[
        Optional[List[str]],
        Field(description="The list of OCI regions. Omit to use all regions"),
    ] = None
    compartment_id: Annotated[
        Optional[str],
        Field(
            description=(
                "Compartment where `dstack` will create all resources."
                " Omit to instruct `dstack` to create a new compartment"
            )
        ),
    ] = None
    experimental_instance_types: Annotated[
        Optional[List[str]],
        Field(
            description=(
                "The list of shape names to allow provisioning in addition to"
                " the standard supported shape families. Only works for shapes"
                " included in `dstack`'s pricing catalog (`gpuhunt`)"
            )
        ),
    ] = None


class OCIBackendConfigWithCreds(OCIBackendConfig):
    creds: Annotated[AnyOCICreds, Field(description="The credentials", discriminator="type")]


AnyOCIBackendConfig = Union[OCIBackendConfig, OCIBackendConfigWithCreds]


class OCIStoredConfig(OCIBackendConfig):
    # Stored configs always have a compartment: one is created if the user config omits it.
    compartment_id: str  # ty: ignore[incompatible-mutable-override]
    subnet_ids_per_region: Dict[str, str]


class OCIConfig(OCIStoredConfig):
    creds: Annotated[AnyOCICreds, Field(discriminator="type")]
