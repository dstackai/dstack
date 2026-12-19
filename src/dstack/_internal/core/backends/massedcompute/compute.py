import shlex
from typing import Optional

import gpuhunt
from gpuhunt.providers.massedcompute import MassedComputeProvider

from dstack._internal.core.backends.base.authorized_keys import get_add_authorized_keys_script
from dstack._internal.core.backends.base.compute import (
    Compute,
    ComputeWithAllOffersCached,
    ComputeWithCreateInstanceSupport,
    ComputeWithInstanceVolumesSupport,
    ComputeWithPrivilegedSupport,
    ComputeWithResourceListingSupport,
    generate_unique_instance_name,
    get_shim_commands,
    parse_provider_ref_from_name,
)
from dstack._internal.core.backends.base.offers import get_catalog_offers
from dstack._internal.core.backends.massedcompute.api_client import (
    MassedComputeAPIClient,
    MassedComputeInstance,
)
from dstack._internal.core.backends.massedcompute.models import MassedComputeConfig
from dstack._internal.core.errors import NotYetTerminated, ProvisioningError
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.backends.orphans import (
    ListedResourceGroup,
    OwnerType,
    ResourceListing,
)
from dstack._internal.core.models.common import CoreModel, validate_json_extra_ignore
from dstack._internal.core.models.instances import (
    InstanceAvailability,
    InstanceConfiguration,
    InstanceOfferWithAvailability,
)
from dstack._internal.core.models.placement import PlacementGroup
from dstack._internal.core.models.runs import JobProvisioningData
from dstack._internal.utils.common import get_or_error
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)


class MassedComputeCompute(
    ComputeWithAllOffersCached,
    ComputeWithCreateInstanceSupport,
    ComputeWithInstanceVolumesSupport,
    ComputeWithPrivilegedSupport,
    ComputeWithResourceListingSupport,
    Compute,
):
    def __init__(self, config: MassedComputeConfig):
        super().__init__()
        self.api_client = MassedComputeAPIClient(config.creds.api_key)
        self.catalog = gpuhunt.Catalog(balance_resources=False, auto_reload=False)
        self.catalog.add_provider(MassedComputeProvider(config.creds.api_key))

    def close(self) -> None:
        self.api_client.close()

    def get_all_offers_with_availability(
        self, unallocated_resources: bool
    ) -> list[InstanceOfferWithAvailability]:
        offers = get_catalog_offers(backend=BackendType.MASSEDCOMPUTE, catalog=self.catalog)
        return [
            offer.with_availability(availability=InstanceAvailability.AVAILABLE)
            for offer in offers
        ]

    def create_instance(
        self,
        instance_offer: InstanceOfferWithAvailability,
        instance_config: InstanceConfiguration,
        placement_group: Optional[PlacementGroup],
    ) -> JobProvisioningData:
        name = generate_unique_instance_name(instance_config, with_provider_ref=True)
        # The image's SSH user is case-sensitive. The startup command runs as root.
        key_script = get_add_authorized_keys_script(instance_config.get_public_keys())
        install_keys = shlex.join(["sudo", "-H", "-u", "Ubuntu", "sh", "-c", key_script])
        command = " && ".join(
            [install_keys, *get_shim_commands(arch=instance_offer.instance.resources.cpu_arch)]
        )
        # MassedCompute launches a VM only with an SSH key of the account.
        ssh_key_name = _get_ssh_key_name(name)
        ssh_key_id = self.api_client.add_ssh_key(ssh_key_name, instance_config.ssh_keys[0].public)
        try:
            instance_id = self.api_client.launch(
                name, instance_offer.instance.name, command, ssh_key_name
            )
        except Exception:
            # The SSH key is per-instance. Ensure no leaks on failures.
            try:
                self.api_client.delete_ssh_key(ssh_key_id)
            except Exception:
                logger.exception(
                    "Failed to delete MassedCompute SSH key %s after a failed launch", ssh_key_id
                )
            raise
        return JobProvisioningData(
            backend=instance_offer.backend,
            instance_type=instance_offer.instance,
            instance_id=instance_id,
            hostname=None,
            internal_ip=None,
            region=instance_offer.region,
            price=instance_offer.price,
            username="Ubuntu",
            ssh_port=22,
            dockerized=True,
            ssh_proxy=None,
            backend_data=MassedComputeInstanceBackendData(ssh_key_id=ssh_key_id).model_dump_json(),
        )

    def update_provisioning_data(
        self,
        provisioning_data: JobProvisioningData,
        project_ssh_public_key: str,
        project_ssh_private_key: str,
    ) -> None:
        instance = self.api_client.get_instance(provisioning_data.instance_id)
        if instance is None:
            return
        if instance.status.lower() == "stopped":
            raise ProvisioningError("MassedCompute instance stopped during provisioning")
        if instance.os_booted and instance.ip and instance.username:
            provisioning_data.hostname = instance.ip
            provisioning_data.username = instance.username

    def terminate_instance(
        self, instance_id: str, region: str, backend_data: Optional[str] = None
    ) -> None:
        backend_data_parsed = MassedComputeInstanceBackendData.load(backend_data)
        _delete_resources(self.api_client, instance_id, backend_data_parsed.ssh_key_id)

    def list_resource_groups(self) -> ResourceListing:
        # SSH keys are listed first, so that the key of an instance launched in between
        # is not listed without the instance.
        ssh_keys = {ssh_key.name: ssh_key for ssh_key in self.api_client.list_ssh_keys()}
        groups = []
        for instance in self.api_client.list_instances():
            provider_ref = parse_provider_ref_from_name(instance.name)
            if provider_ref is None:
                continue
            ssh_key = ssh_keys.pop(_get_ssh_key_name(instance.name), None)
            is_terminating = _is_terminating(instance)
            if is_terminating and ssh_key is None:
                continue
            groups.append(
                ListedResourceGroup(
                    backend=BackendType.MASSEDCOMPUTE,
                    owner_type=OwnerType.INSTANCE,
                    provider_ref=provider_ref,
                    primary_id=None if is_terminating else instance.uuid,
                    region="any",
                    created_at=instance.created,
                    description=instance.name,
                    backend_data=MassedComputeResourceGroupBackendData(
                        instance_id=instance.uuid,
                        ssh_key_id=ssh_key.id if ssh_key is not None else None,
                    ).model_dump_json(),
                )
            )
        for ssh_key in ssh_keys.values():
            provider_ref = parse_provider_ref_from_name(_get_instance_name(ssh_key.name))
            if provider_ref is None:
                continue
            groups.append(
                ListedResourceGroup(
                    backend=BackendType.MASSEDCOMPUTE,
                    owner_type=OwnerType.INSTANCE,
                    provider_ref=provider_ref,
                    primary_id=None,
                    region="any",
                    created_at=None,
                    description=f"SSH key {ssh_key.name}",
                    backend_data=MassedComputeResourceGroupBackendData(
                        ssh_key_id=ssh_key.id
                    ).model_dump_json(),
                )
            )
        return ResourceListing(resource_groups=groups)

    def delete_resource_group(self, group: ListedResourceGroup) -> None:
        backend_data = validate_json_extra_ignore(
            MassedComputeResourceGroupBackendData, get_or_error(group.backend_data)
        )
        _delete_resources(self.api_client, backend_data.instance_id, backend_data.ssh_key_id)


class MassedComputeInstanceBackendData(CoreModel):
    ssh_key_id: Optional[str] = None

    @classmethod
    def load(cls, raw: Optional[str]) -> "MassedComputeInstanceBackendData":
        if raw is None:
            return cls()
        return validate_json_extra_ignore(cls, raw)


class MassedComputeResourceGroupBackendData(CoreModel):
    instance_id: Optional[str] = None
    """The group's instance. It's set without `ListedResourceGroup.primary_id`
    if the instance is being terminated."""
    ssh_key_id: Optional[str] = None


def _delete_resources(
    api_client: MassedComputeAPIClient, instance_id: Optional[str], ssh_key_id: Optional[str]
) -> None:
    """
    Terminates the instance, then deletes its SSH key.
    Raises `NotYetTerminated` until the instance is gone.
    """
    if instance_id is not None:
        instance = api_client.get_instance(instance_id)
        if instance is not None:
            if not _is_terminating(instance):
                api_client.terminate(instance_id)
            raise NotYetTerminated(
                f"Waiting for MassedCompute instance {instance_id} to terminate"
            )
    if ssh_key_id is not None:
        api_client.delete_ssh_key(ssh_key_id)


def _is_terminating(instance: MassedComputeInstance) -> bool:
    return instance.status.lower() in {"terminating", "deleting"}


def _get_ssh_key_name(instance_name: str) -> str:
    # MassedCompute allows only letters, digits and spaces in SSH key names.
    return instance_name.replace("-", " ")


def _get_instance_name(ssh_key_name: str) -> str:
    return ssh_key_name.replace(" ", "-")
