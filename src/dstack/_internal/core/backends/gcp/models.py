from typing import Annotated, Dict, List, Literal, Optional, Self, Union

from pydantic import Field, RootModel, model_validator

from dstack._internal.core.backends.base.models import fill_data
from dstack._internal.core.models.common import CoreModel

GCP_TPU_DEFAULT = False


class GCPServiceAccountCreds(CoreModel):
    type: Annotated[Literal["service_account"], Field(description="The type of credentials")] = (
        "service_account"
    )
    filename: Annotated[
        Optional[str], Field(description="The path to the service account file")
    ] = ""
    data: Annotated[str, Field(description="The contents of the service account file")]


class GCPDefaultCreds(CoreModel):
    type: Literal["default"] = "default"


AnyGCPCreds = Union[GCPServiceAccountCreds, GCPDefaultCreds]


class GCPCreds(RootModel[Annotated[AnyGCPCreds, Field(discriminator="type")]]):
    pass


class GCPBackendConfig(CoreModel):
    type: Annotated[Literal["gcp"], Field(description="The type of backend")] = "gcp"
    project_id: Annotated[str, Field(description="The project ID")]
    regions: Annotated[
        Optional[List[str]],
        Field(
            description=(
                "The list of GCP regions. Omit to use all regions except those without GPUs:"
                " `europe-southwest1`, `southamerica-west1`, and `asia-northeast2`"
            )
        ),
    ] = None
    tpu: Annotated[
        Optional[bool],
        Field(
            description=(
                "Whether TPU offers can be suggested in addition to CPU and GPU VMs (experimental)."
                f" Defaults to `{str(GCP_TPU_DEFAULT).lower()}`"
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
    vpc_name: Annotated[
        Optional[str],
        Field(description="The name of a custom VPC. If not specified, the default VPC is used"),
    ] = None
    subnetworks: Annotated[
        Optional[Dict[str, str]],
        Field(
            description=(
                "The mapping from regions to names of subnetworks in the VPC specified by `vpc_name`."
                " `dstack` provisions instances in the specified subnetwork in mapped regions"
                " and in any usable subnetwork of the VPC in other regions."
                " Requires `vpc_name` to be set"
            )
        ),
    ] = None
    extra_vpcs: Annotated[
        Optional[List[str]],
        Field(
            description=(
                "The names of additional VPCs used for multi-NIC instances, such as those that support GPUDirect."
                " Specify eight VPCs to maximize bandwidth in clusters with eight-GPU instances."
                " Each VPC must have a subnet and a firewall rule allowing internal traffic across all subnets"
            )
        ),
    ] = None
    roce_vpcs: Annotated[
        Optional[List[str]],
        Field(
            description=(
                "The names of additional VPCs with the RoCE network profile."
                " Used for RDMA on GPU instances that support the MRDMA interface type."
                " A VPC should have eight subnets to maximize the bandwidth in clusters"
                " with eight-GPU instances."
            ),
            max_length=1,  # The currently supported instance types only need one VPC with eight subnets.
        ),
    ] = None
    vpc_project_id: Annotated[
        Optional[str],
        Field(description="The shared VPC hosted project ID. Required for shared VPC only"),
    ] = None
    public_ips: Annotated[
        Optional[bool],
        Field(
            description="A flag to enable/disable public IP assigning on instances. Defaults to `true`"
        ),
    ] = None
    nat_check: Annotated[
        Optional[bool],
        Field(
            description=(
                "A flag to enable/disable a check that Cloud NAT is configured for the VPC."
                " This should be set to `false` when `public_ips: false` and outbound internet connectivity"
                " is provided by a mechanism other than Cloud NAT such as a third-party NAT appliance."
                " Defaults to `true`"
            )
        ),
    ] = None
    vm_service_account: Annotated[
        Optional[str], Field(description="The service account to associate with provisioned VMs")
    ] = None
    tags: Annotated[
        Optional[Dict[str, str]],
        Field(
            description="The tags (labels) that will be assigned to resources created by `dstack`"
        ),
    ] = None
    preview_features: Annotated[
        Optional[List[Literal["g4"]]],
        Field(
            description=(
                "The list of preview GCP features to enable."
                " There are currently no preview features"
            ),
            max_length=1,
        ),
    ] = None


class GCPBackendConfigWithCreds(GCPBackendConfig):
    creds: AnyGCPCreds = Field(..., description="The credentials", discriminator="type")


class GCPServiceAccountFileCreds(CoreModel):
    type: Annotated[Literal["service_account"], Field(description="The type of credentials")] = (
        "service_account"
    )
    filename: Annotated[str, Field(description="The path to the service account file")]
    data: Annotated[
        Optional[str],
        Field(
            description=(
                "The contents of the service account file."
                " When configuring via `server/config.yml`, it's automatically filled from `filename`."
                " When configuring via UI, it has to be specified explicitly"
            )
        ),
    ] = None

    @model_validator(mode="after")
    def fill_data(self) -> Self:
        return fill_data(self)


AnyGCPFileCreds = Union[GCPServiceAccountFileCreds, GCPDefaultCreds]


class GCPBackendFileConfigWithCreds(GCPBackendConfig):
    creds: AnyGCPFileCreds = Field(..., description="The credentials", discriminator="type")


AnyGCPBackendConfig = Union[GCPBackendConfig, GCPBackendConfigWithCreds]


class GCPStoredConfig(GCPBackendConfig):
    pass


class GCPConfig(GCPStoredConfig):
    creds: Annotated[AnyGCPCreds, Field(discriminator="type")]

    @property
    def allow_tpu(self) -> bool:
        if self.tpu is not None:
            return self.tpu
        return GCP_TPU_DEFAULT

    @property
    def allocate_public_ips(self) -> bool:
        if self.public_ips is not None:
            return self.public_ips
        return True

    @property
    def vpc_resource_name(self) -> str:
        vpc_name = self.vpc_name
        if vpc_name is None:
            vpc_name = "default"
        project_id = self.project_id
        if self.vpc_project_id is not None:
            project_id = self.vpc_project_id
        return f"projects/{project_id}/global/networks/{vpc_name}"
