import base64
import enum
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List, Optional, Tuple

from azure.core.credentials import TokenCredential
from azure.core.exceptions import (
    AzureError,
    HttpResponseError,
    ResourceExistsError,
    ResourceNotFoundError,
)
from azure.mgmt import compute as compute_mgmt
from azure.mgmt import network as network_mgmt
from azure.mgmt.compute.models import (
    DiskCreateOptionTypes,
    HardwareProfile,
    ImageReference,
    LinuxConfiguration,
    ManagedDiskParameters,
    NetworkProfile,
    OSDisk,
    OSProfile,
    ResourceIdentityType,
    ResourceSku,
    SshConfiguration,
    SshPublicKey,
    StorageAccountTypes,
    StorageProfile,
    SubResource,
    UserAssignedIdentitiesValue,
    VirtualMachine,
    VirtualMachineIdentity,
    VirtualMachineNetworkInterfaceConfiguration,
    VirtualMachineNetworkInterfaceIPConfiguration,
    VirtualMachinePublicIPAddressConfiguration,
)

from dstack._internal import settings
from dstack._internal.core.backends.azure import resources as azure_resources
from dstack._internal.core.backends.azure import utils as azure_utils
from dstack._internal.core.backends.azure.models import AzureConfig
from dstack._internal.core.backends.base.compute import (
    PROVIDER_REF_TAG_KEY,
    Compute,
    ComputeWithAllOffersCached,
    ComputeWithCreateInstanceSupport,
    ComputeWithGatewaySupport,
    ComputeWithInstanceVolumesSupport,
    ComputeWithMultinodeSupport,
    ComputeWithPrivilegedSupport,
    ComputeWithResourceListingSupport,
    generate_unique_gateway_instance_name,
    generate_unique_instance_name,
    get_gateway_user_data,
    get_user_data,
    is_valid_provider_ref,
    merge_tags,
    requires_nvidia_proprietary_kernel_modules,
)
from dstack._internal.core.backends.base.offers import get_catalog_offers
from dstack._internal.core.consts import DSTACK_OS_IMAGE_WITH_PROPRIETARY_NVIDIA_KERNEL_MODULES
from dstack._internal.core.errors import ComputeError, NoCapacityError
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.backends.orphans import (
    ListedResourceGroup,
    OwnerType,
    ResourceListing,
)
from dstack._internal.core.models.gateways import (
    GatewayReplicaConfiguration,
    GatewayReplicaProvisioningData,
)
from dstack._internal.core.models.instances import (
    InstanceAvailability,
    InstanceConfiguration,
    InstanceOffer,
    InstanceOfferWithAvailability,
    InstanceType,
)
from dstack._internal.core.models.placement import PlacementGroup
from dstack._internal.core.models.resources import Memory, Range
from dstack._internal.core.models.runs import JobProvisioningData
from dstack._internal.utils.common import get_or_error
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)
# OS disks can be 1GB-4095GB, dstack images are 30GB
CONFIGURABLE_DISK_SIZE = Range[Memory](min=Memory.parse("30GB"), max=Memory.parse("4095GB"))
DEFAULT_GATEWAY_INSTANCE_TYPE = "Standard_B1ms"


class AzureCompute(
    ComputeWithAllOffersCached,
    ComputeWithCreateInstanceSupport,
    ComputeWithPrivilegedSupport,
    ComputeWithInstanceVolumesSupport,
    ComputeWithMultinodeSupport,
    ComputeWithGatewaySupport,
    ComputeWithResourceListingSupport,
    Compute,
):
    def __init__(self, config: AzureConfig, credential: TokenCredential):
        super().__init__()
        self.config = config
        self.credential = credential
        self._compute_client = compute_mgmt.ComputeManagementClient(
            credential=credential, subscription_id=config.subscription_id
        )
        self._network_client = network_mgmt.NetworkManagementClient(
            credential=credential, subscription_id=config.subscription_id
        )

    def get_all_offers_with_availability(
        self, unallocated_resources: bool
    ) -> List[InstanceOfferWithAvailability]:
        offers = get_catalog_offers(
            backend=BackendType.AZURE,
            locations=self.config.regions,
            extra_filter=_supported_instances,
        )
        offers_with_availability = _get_offers_with_availability(
            compute_client=self._compute_client,
            config_locations=self.config.regions,
            offers=offers,
        )
        return offers_with_availability

    def get_offer_disk_size_range(
        self, offer: InstanceOfferWithAvailability
    ) -> Optional[Range[Memory]]:
        return CONFIGURABLE_DISK_SIZE

    def create_instance(
        self,
        instance_offer: InstanceOfferWithAvailability,
        instance_config: InstanceConfiguration,
        placement_group: Optional[PlacementGroup],
    ) -> JobProvisioningData:
        instance_name = generate_unique_instance_name(
            instance_config, max_length=azure_resources.MAX_RESOURCE_NAME_LEN
        )
        location = instance_offer.region
        logger.info(
            "Requesting %s %s instance in %s...",
            instance_offer.instance.name,
            "spot" if instance_offer.instance.resources.spot else "",
            location,
        )
        ssh_pub_keys = instance_config.get_public_keys()
        disk_size = round(instance_offer.instance.resources.disk.size_mib / 1024)

        allocate_public_ip = self.config.allocate_public_ips
        network_resource_group, network, subnet = get_resource_group_network_subnet_or_error(
            network_client=self._network_client,
            resource_group=self.config.get_resource_group(),
            vpc_ids=self.config.vpc_ids,
            subnet_ids=self.config.subnet_ids,
            location=location,
            allocate_public_ip=allocate_public_ip,
        )
        network_security_group = azure_utils.get_default_network_security_group_name(
            resource_group=self.config.get_resource_group(),
            location=location,
        )

        managed_identity_resource_group, managed_identity_name = parse_vm_managed_identity(
            self.config.vm_managed_identity
        )

        base_tags = {
            "owner": "dstack",
            "dstack_project": instance_config.project_name,
            "dstack_name": instance_config.instance_name,
            "dstack_user": instance_config.user,
        }
        if instance_config.provider_ref is not None:
            base_tags[PROVIDER_REF_TAG_KEY] = instance_config.provider_ref
        tags = merge_tags(
            base_tags=base_tags,
            backend_tags=self.config.tags,
            resource_tags=instance_config.tags,
        )
        tags = azure_resources.filter_invalid_tags(tags)

        # TODO: Support custom availability_zones.
        # Currently, VMs are regional, which means they don't have zone info.
        vm = _create_instance_and_wait(
            compute_client=self._compute_client,
            subscription_id=self.config.subscription_id,
            location=location,
            resource_group=self.config.get_resource_group(),
            network_security_group=network_security_group,
            network=network,
            subnet=subnet,
            managed_identity_name=managed_identity_name,
            managed_identity_resource_group=managed_identity_resource_group,
            image_reference=_get_image_ref(
                compute_client=self._compute_client,
                variant=VMImageVariant.from_instance_type(instance_offer.instance),
            ),
            vm_size=instance_offer.instance.name,
            instance_name=instance_name,
            user_data=get_user_data(authorized_keys=ssh_pub_keys),
            ssh_pub_keys=ssh_pub_keys,
            spot=instance_offer.instance.resources.spot,
            disk_size=disk_size,
            computer_name="runnervm",
            allocate_public_ip=allocate_public_ip,
            network_resource_group=network_resource_group,
            tags=tags,
        )
        logger.info("Request succeeded")
        public_ip, private_ip = _get_vm_public_private_ips(
            network_client=self._network_client,
            resource_group=self.config.get_resource_group(),
            vm=vm,
        )
        hostname = public_ip
        if not allocate_public_ip:
            hostname = private_ip
        return JobProvisioningData(
            backend=instance_offer.backend,
            instance_type=instance_offer.instance,
            instance_id=get_or_error(vm.name),
            hostname=hostname,
            internal_ip=private_ip,
            region=location,
            price=instance_offer.price,
            username="ubuntu",
            ssh_port=22,
            dockerized=True,
            ssh_proxy=None,
            backend_data=None,
        )

    def terminate_instance(
        self, instance_id: str, region: str, backend_data: Optional[str] = None
    ):
        _terminate_instance(
            compute_client=self._compute_client,
            resource_group=self.config.get_resource_group(),
            instance_name=instance_id,
        )

    def list_resource_groups(self) -> ResourceListing:
        """
        Lists dstack resource groups (`ListedResourceGroup`) for orphan cleanup.
        Not related to Azure resource groups.

        Each group is a VM tagged with `provider_ref`, listed across all locations of the
        configured Azure resource group. Groups contain only VMs since Azure deletes the OS disk,
        NIC, and public IP created with a VM together with the VM.
        """
        try:
            vms = list(
                self._compute_client.virtual_machines.list(
                    resource_group_name=self.config.get_resource_group()
                )
            )
        except AzureError as e:
            raise ComputeError(f"Failed to list VMs: {e}") from e
        resource_groups = []
        for vm in vms:
            provider_ref = _get_vm_provider_ref(vm)
            if provider_ref is None:
                continue
            if (vm.provisioning_state or "").lower() == "deleting":
                continue
            resource_groups.append(
                ListedResourceGroup(
                    backend=BackendType.AZURE,
                    owner_type=OwnerType.INSTANCE,
                    provider_ref=provider_ref,
                    primary_id=vm.name,
                    region=vm.location,
                    created_at=vm.time_created,
                    description=f"VM {vm.name} ({_get_vm_size(vm)}, {vm.provisioning_state})",
                    backend_data=None,
                )
            )
        return ResourceListing(resource_groups=resource_groups)

    def delete_resource_group(self, group: ListedResourceGroup) -> None:
        """
        Deletes the VM of a dstack resource group (`ListedResourceGroup`).
        Not related to Azure resource groups.
        """
        try:
            _terminate_instance(
                compute_client=self._compute_client,
                resource_group=self.config.get_resource_group(),
                instance_name=get_or_error(group.primary_id),
            )
        except ResourceNotFoundError:
            pass
        except AzureError as e:
            raise ComputeError(f"Failed to delete resource group {group.provider_ref}: {e}") from e

    def create_gateway_replica(
        self,
        configuration: GatewayReplicaConfiguration,
        gateway_backend_data: Optional[str] = None,
    ) -> GatewayReplicaProvisioningData:
        if configuration.instance_type is not None:
            # TODO: support instance_type. Requires selecting a VM image to avoid errors like this:
            # > The selected VM size 'Standard_E4s_v6' cannot boot Hypervisor Generation '1'
            raise ComputeError(
                "The `azure` backend does not support the `instance_type`"
                " gateway configuration property"
            )
        logger.info(
            "Launching %s gateway instance in %s...",
            configuration.instance_name,
            configuration.region,
        )
        instance_name = generate_unique_gateway_instance_name(
            configuration, max_length=azure_resources.MAX_RESOURCE_NAME_LEN
        )
        network_resource_group, network, subnet = get_resource_group_network_subnet_or_error(
            network_client=self._network_client,
            resource_group=self.config.get_resource_group(),
            vpc_ids=self.config.vpc_ids,
            subnet_ids=self.config.subnet_ids,
            location=configuration.region,
            allocate_public_ip=True,
        )
        network_security_group = azure_utils.get_default_network_security_group_name(
            resource_group=self.config.get_resource_group(),
            location=configuration.region,
        )

        base_tags = {
            "owner": "dstack",
            "dstack_project": configuration.project_name,
            "dstack_name": configuration.instance_name,
        }
        if settings.DSTACK_VERSION is not None:
            base_tags["dstack_version"] = settings.DSTACK_VERSION
        tags = merge_tags(
            base_tags=base_tags,
            backend_tags=self.config.tags,
            resource_tags=configuration.tags,
        )
        tags = azure_resources.filter_invalid_tags(tags)

        vm = _create_instance_and_wait(
            compute_client=self._compute_client,
            subscription_id=self.config.subscription_id,
            location=configuration.region,
            resource_group=self.config.get_resource_group(),
            network_security_group=network_security_group,
            network=network,
            subnet=subnet,
            managed_identity_name=None,
            managed_identity_resource_group=None,
            image_reference=_get_gateway_image_ref(),
            vm_size=DEFAULT_GATEWAY_INSTANCE_TYPE,
            instance_name=instance_name,
            user_data=get_gateway_user_data(configuration.ssh_key_pub),
            ssh_pub_keys=[configuration.ssh_key_pub],
            spot=False,
            disk_size=30,
            computer_name="gatewayvm",
            network_resource_group=network_resource_group,
            tags=tags,
        )
        logger.info("Request succeeded")
        public_ip, _ = _get_vm_public_private_ips(
            network_client=self._network_client,
            resource_group=self.config.get_resource_group(),
            vm=vm,
        )
        return GatewayReplicaProvisioningData(
            instance_id=get_or_error(vm.name),
            ip_address=get_or_error(public_ip),
            region=configuration.region,
        )

    def terminate_gateway_replica(
        self,
        instance_id: str,
        configuration: GatewayReplicaConfiguration,
        backend_data: Optional[str] = None,
    ):
        self.terminate_instance(
            instance_id=instance_id,
            region=configuration.region,
            backend_data=backend_data,
        )


def get_resource_group_network_subnet_or_error(
    network_client: network_mgmt.NetworkManagementClient,
    resource_group: Optional[str],
    vpc_ids: Optional[Dict[str, str]],
    subnet_ids: Optional[Dict[str, str]],
    location: str,
    allocate_public_ip: bool,
) -> Tuple[str, str, str]:
    if subnet_ids is not None and location in subnet_ids:
        subnet_id = subnet_ids[location]
        try:
            net_resource_group, network_name, subnet_name = _parse_config_subnet_id(subnet_id)
        except Exception:
            raise ComputeError(
                "Subnet specified in incorrect format."
                " Supported format for `subnet_ids` values: 'networkResourceGroupName/networkName/subnetName'"
            )
        try:
            subnet = network_client.subnets.get(net_resource_group, network_name, subnet_name)
        except ResourceNotFoundError:
            raise ComputeError(
                f"Subnet {subnet_name} not found in network {network_name}"
                f" in resource group {net_resource_group}"
            )
        if not allocate_public_ip and not azure_resources.is_eligible_private_subnet(
            network_client=network_client,
            resource_group=net_resource_group,
            network_name=network_name,
            subnet=subnet,
        ):
            raise ComputeError(
                f"Subnet {subnet_name} in network {network_name} does not have outbound internet connectivity."
                " Ensure a NAT Gateway is attached or VNet peering is configured."
            )
        return net_resource_group, network_name, subnet_name

    if vpc_ids is not None:
        vpc_id = vpc_ids.get(location)
        if vpc_id is None:
            raise ComputeError(f"Network not configured for location {location}")
        try:
            resource_group, network_name = _parse_config_vpc_id(vpc_id)
        except Exception:
            raise ComputeError(
                "Network specified in incorrect format."
                " Supported format for `vpc_ids` values: 'networkResourceGroupName/networkName'"
            )
    elif resource_group is not None:
        network_name = azure_utils.get_default_network_name(resource_group, location)
    else:
        raise ComputeError("`resource_group` or `vpc_ids` must be specified")

    try:
        subnets = azure_resources.get_network_subnets(
            network_client=network_client,
            resource_group=resource_group,
            network_name=network_name,
            private=not allocate_public_ip,
        )
    except ResourceNotFoundError:
        raise ComputeError(
            f"Network {network_name} not found in location {location} in resource group {resource_group}"
        )

    if len(subnets) == 0:
        if not allocate_public_ip:
            raise ComputeError(
                f"Failed to find private subnets with outbound internet connectivity in network {network_name}"
            )
        raise ComputeError(f"Failed to find subnets in network {network_name}")

    subnet_name = subnets[0]
    return resource_group, network_name, subnet_name


def parse_vm_managed_identity(
    vm_managed_identity: Optional[str],
) -> Tuple[Optional[str], Optional[str]]:
    if vm_managed_identity is None:
        return None, None
    try:
        resource_group, managed_identity = vm_managed_identity.split("/")
        return resource_group, managed_identity
    except Exception:
        raise ComputeError(
            "`vm_managed_identity` specified in incorrect format."
            " Supported format: 'managedIdentityResourceGroup/managedIdentityName'"
        )


def _parse_config_vpc_id(vpc_id: str) -> Tuple[str, str]:
    resource_group, network_name = vpc_id.split("/")
    return resource_group, network_name


def _parse_config_subnet_id(subnet_id: str) -> Tuple[str, str, str]:
    resource_group, network_name, subnet_name = subnet_id.split("/")
    return resource_group, network_name, subnet_name


class VMImageVariant(enum.Enum):
    GRID = enum.auto()
    CUDA = enum.auto()
    CUDA_WITH_PROPRIETARY_KERNEL_MODULES = enum.auto()
    STANDARD = enum.auto()

    @classmethod
    def from_instance_type(cls, instance: InstanceType) -> "VMImageVariant":
        if "_A10_v5" in instance.name:
            return cls.GRID
        elif len(instance.resources.gpus) > 0:
            if not requires_nvidia_proprietary_kernel_modules(instance.resources.gpus[0].name):
                return cls.CUDA
            else:
                return cls.CUDA_WITH_PROPRIETARY_KERNEL_MODULES
        else:
            return cls.STANDARD

    def get_image_name(self) -> str:
        prefix = settings.DSTACK_VM_BASE_IMAGE_PREFIX
        if self is self.GRID:
            return f"{prefix}dstack-grid-{settings.DSTACK_VM_BASE_IMAGE_VERSION}"
        elif self is self.CUDA:
            return f"{prefix}dstack-cuda-{settings.DSTACK_VM_BASE_IMAGE_VERSION}"
        elif self is self.CUDA_WITH_PROPRIETARY_KERNEL_MODULES:
            return f"dstack-cuda-{DSTACK_OS_IMAGE_WITH_PROPRIETARY_NVIDIA_KERNEL_MODULES}"
        elif self is self.STANDARD:
            return f"{prefix}dstack-{settings.DSTACK_VM_BASE_IMAGE_VERSION}"
        else:
            raise ValueError(f"Unexpected image variant {self!r}")


_SUPPORTED_VM_SERIES_PATTERNS = [
    r"D(\d+)s_v6",  # Dsv6-series (general purpose)
    r"E(\d+)i?s_v6",  # Esv6-series (memory optimized)
    r"F(\d+)s_v2",  # Fsv2-series (compute optimized)
    r"NC(\d+)s_v3",  # NCv3-series [V100 16GB]
    r"NC(\d+)as_T4_v3",  # NCasT4_v3-series [T4]
    r"ND(\d+)rs_v2",  # NDv2-series [8xV100 32GB]
    r"NV(\d+)adm?s_A10_v5",  # NVadsA10 v5-series [A10]
    r"NC(\d+)ads_A100_v4",  # NC A100 v4-series [A100 80GB]
    r"NC(\d+)adi?s_H100_v5",  # NC H100 v5-series [H100 NVL 94GB]
    r"ND(\d+)asr_v4",  # ND A100 v4-series [8xA100 40GB]
    r"ND(\d+)amsr_A100_v4",  # NDm A100 v4-series [8xA100 80GB]
    r"ND(\d+)isr_H200_v5",  # ND H200 v5-series [8xH200 141GB]
]
_SUPPORTED_VM_SERIES_PATTERN = (
    "^Standard_(" + "|".join(f"({s})" for s in _SUPPORTED_VM_SERIES_PATTERNS) + ")$"
)


def _supported_instances(offer: InstanceOffer) -> bool:
    m = re.match(_SUPPORTED_VM_SERIES_PATTERN, offer.instance.name)
    return m is not None


def _get_offers_with_availability(
    compute_client: compute_mgmt.ComputeManagementClient,
    config_locations: Optional[List[str]],
    offers: List[InstanceOffer],
) -> List[InstanceOfferWithAvailability]:
    if config_locations is not None:
        offers = [offer for offer in offers if offer.region in config_locations]
    locations = set(offer.region for offer in offers)

    def get_location_quotas(location: str) -> List[Tuple[Optional[str], str]]:
        quotas = []
        resources = compute_client.resource_skus.list(filter=f"location eq '{location}'")
        for resource in resources:
            if resource.resource_type != "virtualMachines" or not _vm_type_available(resource):
                continue
            quotas.append((resource.name, location))
        return quotas

    has_quota = set()
    with ThreadPoolExecutor(max_workers=8) as executor:
        futures = []
        for location in locations:
            futures.append(executor.submit(get_location_quotas, location))
        for future in as_completed(futures):
            has_quota.update(future.result())

    offers_with_availability = []
    for offer in offers:
        availability = InstanceAvailability.NO_QUOTA
        if (offer.instance.name, offer.region) in has_quota:
            availability = InstanceAvailability.UNKNOWN
        offers_with_availability.append(offer.with_availability(availability=availability))

    return offers_with_availability


def _vm_type_available(vm_resource: ResourceSku) -> bool:
    restrictions = vm_resource.restrictions
    if not restrictions:
        return True
    # If a VM type is restricted in "Zone", it is still available in other zone.
    # Otherwise the restriction type is "Location"
    if restrictions[0].type == "Zone":
        return True
    return False


# Public name Azure assigned to the gallery that scripts/publish_azure_image.sh publishes to
_COMMUNITY_GALLERY_NAME = "dstack-ebac134d-04b9-4c2b-8b6c-ad3e73904aa7"  # Gen2


def _get_image_ref(
    compute_client: compute_mgmt.ComputeManagementClient,
    variant: VMImageVariant,
) -> ImageReference:
    if settings.DSTACK_VM_BASE_IMAGE_PREFIX:
        # Staging images are not published to the community gallery, so reference directly.
        image = compute_client.images.get(
            resource_group_name="dstack-resources-westeurope",
            image_name=variant.get_image_name(),
        )
        return ImageReference(id=image.id)
    # Not looked up: the lookup fails with azure-mgmt-compute>=38.2.0 (#4333)
    return ImageReference(
        community_gallery_image_id=(
            f"/CommunityGalleries/{_COMMUNITY_GALLERY_NAME}/Images/{variant.get_image_name()}"
        )
    )


def _get_gateway_image_ref() -> ImageReference:
    return ImageReference(
        publisher="canonical",
        offer="0001-com-ubuntu-server-jammy",
        sku="22_04-lts",
        version="latest",
    )


def _begin_create_instance(
    compute_client: compute_mgmt.ComputeManagementClient,
    subscription_id: str,
    location: str,
    resource_group: str,
    network_security_group: str,
    network: str,
    subnet: str,
    managed_identity_name: Optional[str],
    managed_identity_resource_group: Optional[str],
    image_reference: ImageReference,
    vm_size: str,
    instance_name: str,
    user_data: str,
    ssh_pub_keys: List[str],
    spot: bool,
    disk_size: int,
    computer_name: str,
    allocate_public_ip: bool = True,
    network_resource_group: Optional[str] = None,
    tags: Optional[Dict[str, str]] = None,
):
    """Starts VM creation and returns immediately. The VM is created asynchronously."""
    if tags is None:
        tags = {}
    if network_resource_group is None:
        network_resource_group = resource_group
    public_ip_address_configuration = None
    if allocate_public_ip:
        public_ip_address_configuration = VirtualMachinePublicIPAddressConfiguration(
            name="public_ip_config",
        )
    managed_identity = None
    if managed_identity_name is not None:
        if managed_identity_resource_group is None:
            managed_identity_resource_group = resource_group
        managed_identity = VirtualMachineIdentity(
            type=ResourceIdentityType.USER_ASSIGNED,
            user_assigned_identities={
                azure_utils.get_managed_identity_id(
                    subscription_id,
                    managed_identity_resource_group,
                    managed_identity_name,
                ): UserAssignedIdentitiesValue(),
            },
        )
    try:
        # The typed overloads of the TypeSpec-generated models (azure-mgmt-compute 38+) only
        # accept nested `properties`. The flattened kwargs used here are supported at runtime
        # and are the only form accepted by older SDK versions.
        poller = compute_client.virtual_machines.begin_create_or_update(
            resource_group,
            instance_name,
            VirtualMachine(  # pyright: ignore[reportCallIssue]  # ty: ignore[no-matching-overload]
                location=location,
                hardware_profile=HardwareProfile(vm_size=vm_size),
                storage_profile=StorageProfile(
                    image_reference=image_reference,
                    os_disk=OSDisk(
                        create_option=DiskCreateOptionTypes.FROM_IMAGE,
                        managed_disk=ManagedDiskParameters(
                            storage_account_type=StorageAccountTypes.STANDARD_SSD_LRS
                        ),
                        disk_size_gb=disk_size,
                        delete_option="Delete",
                    ),
                ),
                os_profile=OSProfile(
                    computer_name=computer_name,
                    admin_username="ubuntu",
                    linux_configuration=LinuxConfiguration(
                        ssh=SshConfiguration(
                            public_keys=[
                                SshPublicKey(
                                    path="/home/ubuntu/.ssh/authorized_keys",
                                    key_data=ssh_pub_key,
                                )
                                for ssh_pub_key in ssh_pub_keys
                            ]
                        )
                    ),
                ),
                network_profile=NetworkProfile(
                    network_api_version=network_mgmt.NetworkManagementClient.DEFAULT_API_VERSION,
                    # Azure deletes the NIC and public IP created from these configurations
                    # together with the VM.
                    network_interface_configurations=[
                        VirtualMachineNetworkInterfaceConfiguration(  # pyright: ignore[reportCallIssue]  # ty: ignore[no-matching-overload]
                            name="nic_config",
                            network_security_group=SubResource(
                                id=azure_utils.get_network_security_group_id(
                                    subscription_id,
                                    resource_group,
                                    network_security_group,
                                )
                            ),
                            ip_configurations=[
                                VirtualMachineNetworkInterfaceIPConfiguration(  # pyright: ignore[reportCallIssue]  # ty: ignore[no-matching-overload]
                                    name="ip_config",
                                    subnet=SubResource(
                                        id=azure_utils.get_subnet_id(
                                            subscription_id,
                                            network_resource_group,
                                            network,
                                            subnet,
                                        )
                                    ),
                                    public_ip_address_configuration=public_ip_address_configuration,
                                )
                            ],
                        )
                    ],
                ),
                priority="Spot" if spot else "Regular",
                eviction_policy="Delete" if spot else None,
                identity=managed_identity,
                user_data=base64.b64encode(user_data.encode()).decode(),
                tags=tags,
            ),
        )
    except ResourceExistsError as e:
        # May occur if no quota or quota exceeded
        if e.error is not None and e.error.code in ["SkuNotAvailable", "OperationNotAllowed"]:
            message = e.error.message if e.error.message is not None else ""
            raise NoCapacityError(message)
        raise e
    except ResourceNotFoundError as e:
        # The image is not replicated to the location or does not exist
        if e.error is not None and e.error.code == "GalleryImageNotFound":
            image_id = image_reference.community_gallery_image_id or image_reference.id
            raise ComputeError(f"VM image {image_id} is not available in {location}")
        raise e
    return poller


def _create_instance_and_wait(
    compute_client: compute_mgmt.ComputeManagementClient,
    subscription_id: str,
    location: str,
    resource_group: str,
    network_security_group: str,
    network: str,
    subnet: str,
    managed_identity_name: Optional[str],
    managed_identity_resource_group: Optional[str],
    image_reference: ImageReference,
    vm_size: str,
    instance_name: str,
    user_data: str,
    ssh_pub_keys: List[str],
    spot: bool,
    disk_size: int,
    computer_name: str,
    allocate_public_ip: bool = True,
    network_resource_group: Optional[str] = None,
    tags: Optional[Dict[str, str]] = None,
) -> VirtualMachine:
    """Blocking version used for gateway provisioning where IP is needed immediately."""
    poller = _begin_create_instance(
        compute_client=compute_client,
        subscription_id=subscription_id,
        location=location,
        resource_group=resource_group,
        network_security_group=network_security_group,
        network=network,
        subnet=subnet,
        managed_identity_name=managed_identity_name,
        managed_identity_resource_group=managed_identity_resource_group,
        image_reference=image_reference,
        vm_size=vm_size,
        instance_name=instance_name,
        user_data=user_data,
        ssh_pub_keys=ssh_pub_keys,
        spot=spot,
        disk_size=disk_size,
        computer_name=computer_name,
        allocate_public_ip=allocate_public_ip,
        network_resource_group=network_resource_group,
        tags=tags,
    )
    try:
        vm = poller.result(timeout=600)
    except HttpResponseError as e:
        # Azure may create a VM resource even when provisioning fails (e.g., AllocationFailed).
        # Clean it up to avoid orphan VMs.
        logger.warning(
            "Instance %s provisioning failed: %s. Cleaning up.",
            instance_name,
            repr(e),
        )
        _terminate_instance(
            compute_client=compute_client,
            resource_group=resource_group,
            instance_name=instance_name,
        )
        if e.error is not None and e.error.code in (
            "AllocationFailed",
            "OverconstrainedAllocationRequest",
        ):
            raise NoCapacityError(e.error.message or str(e))
        raise
    if not poller.done():
        logger.error(
            "Timed out waiting for instance %s launch. The instance will be terminated.",
            instance_name,
        )
        _terminate_instance(
            compute_client=compute_client,
            resource_group=resource_group,
            instance_name=instance_name,
        )
        raise ComputeError(f"Timed out waiting for instance {instance_name} launch")
    if (vm.provisioning_state or "").lower() == "failed":
        _terminate_instance(
            compute_client=compute_client,
            resource_group=resource_group,
            instance_name=instance_name,
        )
        raise NoCapacityError(f"VM {instance_name} provisioning failed")
    return vm


def _get_vm_public_private_ips(
    network_client: network_mgmt.NetworkManagementClient,
    resource_group: str,
    vm: VirtualMachine,
) -> Tuple[Optional[str], str]:
    nic_id = vm.network_profile.network_interfaces[0].id
    nic_name = azure_utils.get_resource_name_from_resource_id(nic_id)
    nic = network_client.network_interfaces.get(
        resource_group_name=resource_group,
        network_interface_name=nic_name,
    )

    ip_configuration = get_or_error(nic.ip_configurations)[0]
    private_ip = get_or_error(ip_configuration.private_ip_address)
    if ip_configuration.public_ip_address is None:
        return None, private_ip

    public_ip_id = get_or_error(ip_configuration.public_ip_address.id)
    public_ip_name = azure_utils.get_resource_name_from_resource_id(public_ip_id)
    public_ip = network_client.public_ip_addresses.get(resource_group, public_ip_name)
    return public_ip.ip_address, private_ip


def _get_vm_provider_ref(vm: VirtualMachine) -> Optional[str]:
    provider_ref = (vm.tags or {}).get(PROVIDER_REF_TAG_KEY)
    if provider_ref is None:
        return None
    if not is_valid_provider_ref(provider_ref):
        logger.warning(
            "Skipping Azure VM %s with invalid %s tag value %r",
            vm.id,
            PROVIDER_REF_TAG_KEY,
            provider_ref,
        )
        return None
    return provider_ref


def _get_vm_size(vm: VirtualMachine) -> Optional[str]:
    if vm.hardware_profile is None:
        return None
    vm_size = vm.hardware_profile.vm_size
    # Sizes known to the SDK are `VirtualMachineSizeTypes`, which format as enum names
    if isinstance(vm_size, enum.Enum):
        return vm_size.value
    return vm_size


def _terminate_instance(
    compute_client: compute_mgmt.ComputeManagementClient,
    resource_group: str,
    instance_name: str,
):
    compute_client.virtual_machines.begin_delete(
        resource_group_name=resource_group,
        vm_name=instance_name,
    )
