from typing import Annotated, List, Literal, Optional, Union

from pydantic import Field

from dstack._internal.core.models.common import CoreModel, validate_json_extra_ignore


class VerdaAPIKeyCreds(CoreModel):
    type: Annotated[Literal["api_key"], Field(description="The type of credentials")] = "api_key"
    client_id: Annotated[str, Field(description="The client ID")]
    client_secret: Annotated[str, Field(description="The client secret")]


AnyVerdaCreds = VerdaAPIKeyCreds
VerdaCreds = AnyVerdaCreds


class VerdaBootVolume(CoreModel):
    volume_id: str = Field(pattern=r"^[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}$")
    region: str = Field(min_length=1)
    ssh_fingerprint: str = Field(pattern=r"^SHA256:[A-Za-z0-9+/]{43}$")


class VerdaSharedFilesystem(CoreModel):
    enabled: bool = False


class VerdaBackendConfig(CoreModel):
    type: Annotated[Literal["verda", "datacrunch"], Field(description="The type of backend")]
    regions: Annotated[
        Optional[List[str]],
        Field(description="The list of Verda regions. Omit to use all regions"),
    ] = None
    boot_volumes: dict[str, VerdaBootVolume] | None = None
    shared_filesystem: VerdaSharedFilesystem | None = None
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

    @property
    def sfs_enabled(self) -> bool:
        return self.shared_filesystem is not None and self.shared_filesystem.enabled

    def is_donor(self, volume_id: str) -> bool:
        return any(
            volume_id.lower() == donor.volume_id.lower()
            for donor in (self.boot_volumes or {}).values()
        )


class VerdaBackendConfigWithCreds(VerdaBackendConfig):
    creds: Annotated[AnyVerdaCreds, Field(description="The credentials")]


AnyVerdaBackendConfig = Union[VerdaBackendConfig, VerdaBackendConfigWithCreds]


class VerdaStoredConfig(VerdaBackendConfig):
    pass


class VerdaConfig(VerdaStoredConfig):
    creds: AnyVerdaCreds


class VerdaInstanceBackendData(CoreModel):
    boot_volume: str | None = None
    donor_id: str | None = None
    clone_id: str | None = None
    startup_script_id: Optional[str] = None
    ssh_key_ids: Optional[List[str]] = None

    @classmethod
    def load(cls, raw: Optional[str]) -> "VerdaInstanceBackendData":
        if raw is None:
            return cls()
        return validate_json_extra_ignore(cls, raw)

    def matches_boot_volume(self, name: str | None, config: VerdaStoredConfig | None) -> bool:
        if name is None:
            return self.boot_volume is None and self.donor_id is None
        if config is None or self.boot_volume != name or self.donor_id is None:
            return False

        donor = (config.boot_volumes or {}).get(name)
        if donor is None or (config.regions and donor.region not in config.regions):
            return False

        return donor.volume_id.lower() == self.donor_id.lower()
