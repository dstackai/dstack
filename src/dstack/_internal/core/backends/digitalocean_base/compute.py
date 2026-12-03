from datetime import datetime
from typing import Any, Dict, List, NamedTuple, Optional

import gpuhunt
from gpuhunt.providers.digitalocean import DigitalOceanProvider

from dstack._internal.core.backends.base.backend import Compute
from dstack._internal.core.backends.base.compute import (
    ComputeWithAllOffersCached,
    ComputeWithCreateInstanceSupport,
    ComputeWithInstanceVolumesSupport,
    ComputeWithPrivilegedSupport,
    ComputeWithResourceListingSupport,
    generate_unique_instance_name,
    get_user_data,
    is_valid_provider_ref,
)
from dstack._internal.core.backends.base.offers import get_catalog_offers
from dstack._internal.core.backends.digitalocean_base.api_client import DigitalOceanAPIClient
from dstack._internal.core.backends.digitalocean_base.models import BaseDigitalOceanConfig
from dstack._internal.core.errors import BackendError, NotYetTerminated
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
from dstack._internal.utils.common import parse_datetime
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)

MAX_INSTANCE_NAME_LEN = 60

# DigitalOcean tags are plain names, so the tag is `<key>:<provider_ref>`
PROVIDER_REF_TAG_PREFIX = "dstack_provider_ref:"


class _Image(NamedTuple):
    slug: str
    ships_docker: bool


DOCKER_INSTALL_COMMANDS = [
    "export DEBIAN_FRONTEND=noninteractive",
    "mkdir -p /etc/apt/keyrings",
    "curl --max-time 60 -fsSL https://download.docker.com/linux/ubuntu/gpg | gpg --dearmor -o /etc/apt/keyrings/docker.gpg",
    'echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu $(lsb_release -cs) stable" | tee /etc/apt/sources.list.d/docker.list > /dev/null',
    "apt-get update",
    "apt-get --assume-yes install docker-ce docker-ce-cli containerd.io docker-compose-plugin",
]


class BaseDigitalOceanCompute(
    ComputeWithAllOffersCached,
    ComputeWithCreateInstanceSupport,
    ComputeWithPrivilegedSupport,
    ComputeWithInstanceVolumesSupport,
    ComputeWithResourceListingSupport,
    Compute,
):
    def __init__(self, config: BaseDigitalOceanConfig, api_url: str, type: BackendType):
        super().__init__()
        self.config = config
        self.api_client = DigitalOceanAPIClient(config.creds.api_key, api_url)
        self.catalog = gpuhunt.Catalog(balance_resources=False, auto_reload=False)
        self.BACKEND_TYPE = type
        self.catalog.add_provider(
            DigitalOceanProvider(api_key=config.creds.api_key, api_url=api_url)
        )

    def close(self) -> None:
        self.api_client.close()

    def get_all_offers_with_availability(
        self, unallocated_resources: bool
    ) -> List[InstanceOfferWithAvailability]:
        offers = get_catalog_offers(
            backend=self.BACKEND_TYPE,
            locations=self.config.regions,
            catalog=self.catalog,
        )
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
        instance_name = generate_unique_instance_name(
            instance_config, max_length=MAX_INSTANCE_NAME_LEN
        )

        project_ssh_key = instance_config.ssh_keys[0]
        ssh_key_id = self.api_client.get_or_create_ssh_key(
            name=f"dstack-{instance_config.project_name}",
            public_key=project_ssh_key.public,
        )
        size_slug = instance_offer.instance.name

        image = self._get_image_for_instance(instance_offer)
        backend_specific_commands = None if image.ships_docker else DOCKER_INSTALL_COMMANDS

        project_id = None
        if self.config.project_name:
            project_id = self.api_client.get_project_id(self.config.project_name)
            if project_id is None:
                raise BackendError(f"Project {self.config.project_name} does not exist")
        tags = []
        if instance_config.provider_ref is not None:
            tags.append(_get_provider_ref_tag(instance_config.provider_ref))
        droplet_config = {
            "name": instance_name,
            "region": instance_offer.region,
            "size": size_slug,
            "image": image.slug,
            "ssh_keys": [ssh_key_id],
            "backups": False,
            "ipv6": False,
            "monitoring": False,
            "tags": tags,
            "user_data": get_user_data(
                authorized_keys=instance_config.get_public_keys(),
                backend_specific_commands=backend_specific_commands,
            ),
            **({"project_id": project_id} if project_id is not None else {}),
        }

        droplet = self.api_client.create_droplet(droplet_config)

        return JobProvisioningData(
            backend=instance_offer.backend,
            instance_type=instance_offer.instance,
            instance_id=str(droplet["id"]),
            hostname=None,
            internal_ip=None,
            region=instance_offer.region,
            price=instance_offer.price,
            username="root",
            ssh_port=22,
            dockerized=True,
            ssh_proxy=None,
            backend_data=DigitalOceanInstanceBackendData(
                provider_ref_tag=tags[0] if tags else None
            ).model_dump_json(),
        )

    def update_provisioning_data(
        self,
        provisioning_data: JobProvisioningData,
        project_ssh_public_key: str,
        project_ssh_private_key: str,
    ):
        droplet = self.api_client.get_droplet(provisioning_data.instance_id)
        if droplet["status"] == "active":
            for network in droplet["networks"]["v4"]:
                if network["type"] == "public":
                    provisioning_data.hostname = network["ip_address"]
                    break

    def terminate_instance(
        self, instance_id: str, region: str, backend_data: Optional[str] = None
    ):
        backend_data_parsed = DigitalOceanInstanceBackendData.load(backend_data)
        _delete_droplet_and_tag(self.api_client, instance_id, backend_data_parsed.provider_ref_tag)

    def list_resource_groups(self) -> ResourceListing:
        resource_groups = []
        for droplet in self.api_client.list_droplets():
            provider_ref = _get_provider_ref(droplet)
            if provider_ref is None:
                continue
            resource_groups.append(
                ListedResourceGroup(
                    backend=self.BACKEND_TYPE,
                    owner_type=OwnerType.INSTANCE,
                    provider_ref=provider_ref,
                    primary_id=str(droplet["id"]),
                    region=(droplet.get("region") or {}).get("slug"),
                    created_at=_parse_droplet_created_at(droplet),
                    description=f"droplet {droplet['id']}",
                    backend_data=None,
                )
            )
        return ResourceListing(resource_groups=resource_groups)

    def delete_resource_group(self, group: ListedResourceGroup) -> None:
        if group.primary_id is None:
            return
        _delete_droplet_and_tag(
            self.api_client, group.primary_id, _get_provider_ref_tag(group.provider_ref)
        )

    def _get_image_for_instance(self, instance_offer: InstanceOfferWithAvailability) -> _Image:
        if not instance_offer.instance.resources.gpus:
            return _Image("ubuntu-24-04-x64", ships_docker=False)

        gpu_count = len(instance_offer.instance.resources.gpus)
        gpu_vendor = instance_offer.instance.resources.gpus[0].vendor

        if gpu_vendor == gpuhunt.AcceleratorVendor.AMD:
            # Ubuntu 24.04, ROCm 7.14 (amdgpu 6.19.14).
            return _Image("gpu-amd-base", ships_docker=False)
        else:
            # NVIDIA GPUs - DO only supports 1 and 8 GPU configurations.
            # DO says for single GPU plans using GPUs other than H100s use "gpu-h100x1-base". DO does not provide guidance for x8 GPUs so assuming the same applies.
            # See (https://docs.digitalocean.com/products/droplets/getting-started/recommended-gpu-setup/#aiml-ready-image)
            if gpu_count == 8:
                return _Image("gpu-h100x8-base", ships_docker=True)
            elif gpu_count == 1:
                return _Image("gpu-h100x1-base", ships_docker=True)
            else:
                # For Unsupported GPU count - use single GPU image and log warning
                logger.warning(
                    f"Unsupported NVIDIA GPU count: {gpu_count}, using single GPU image"
                )
                return _Image("gpu-h100x1-base", ships_docker=True)


class DigitalOceanInstanceBackendData(CoreModel):
    provider_ref_tag: Optional[str] = None
    """The tag that carries `provider_ref`. Deleted after the droplet."""

    @classmethod
    def load(cls, raw: Optional[str]) -> "DigitalOceanInstanceBackendData":
        if raw is None:
            return cls()
        return validate_json_extra_ignore(cls, raw)


def _get_provider_ref_tag(provider_ref: str) -> str:
    return f"{PROVIDER_REF_TAG_PREFIX}{provider_ref}"


def _get_provider_ref(droplet: Dict[str, Any]) -> Optional[str]:
    for tag in droplet.get("tags") or []:
        if not tag.startswith(PROVIDER_REF_TAG_PREFIX):
            continue
        provider_ref = tag[len(PROVIDER_REF_TAG_PREFIX) :]
        if is_valid_provider_ref(provider_ref):
            return provider_ref
        logger.warning("Droplet %s has an unparsable provider_ref tag %r", droplet["id"], tag)
    return None


def _parse_droplet_created_at(droplet: Dict[str, Any]) -> Optional[datetime]:
    try:
        return parse_datetime(droplet["created_at"])
    except (KeyError, TypeError, ValueError):
        logger.warning(
            "Failed to parse created_at %r of droplet %s", droplet.get("created_at"), droplet["id"]
        )
        return None


def _delete_droplet_and_tag(
    api_client: DigitalOceanAPIClient, droplet_id: str, tag: Optional[str]
) -> None:
    # Deleting a tag untags the resources that still carry it, so the tag is deleted only
    # after the droplet is gone. Otherwise a droplet whose deletion fails could lose its
    # provider_ref and never be cleaned up.
    if api_client.delete_droplet(droplet_id):
        if tag is not None:
            raise NotYetTerminated("Waiting for the droplet to be deleted to delete its tag")
        return
    if tag is not None:
        api_client.delete_tag(tag)
