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
from dstack._internal.core.backends.digitalocean_base.api_client import (
    DigitalOceanAPIClient,
    MissingTagPermissionError,
)
from dstack._internal.core.backends.digitalocean_base.models import BaseDigitalOceanConfig
from dstack._internal.core.errors import BackendError
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.backends.orphans import (
    ListedResourceGroup,
    OwnerType,
    ResourceListing,
)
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

# DigitalOcean tags are plain names, so the tag is `<key>:<provider_ref>`. Tags are never deleted:
# a `provider_ref` can be shared by several droplets (e.g. retries after a failed create), and
# deleting a tag untags every droplet that carries it.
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

        try:
            droplet = self.api_client.create_droplet(droplet_config)
        except MissingTagPermissionError:
            if not tags:
                raise
            # Tokens created before orphan cleanup may lack the `tag` scope.
            logger.warning(
                "The %s API token lacks the tag:create scope, so droplet %s is created untagged"
                " and is not covered by orphan cleanup. Add the tag create and read scopes"
                " to the token to enable it.",
                self.BACKEND_TYPE.value,
                instance_name,
            )
            droplet = self.api_client.create_droplet({**droplet_config, "tags": []})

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
            backend_data=None,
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
        self.api_client.delete_droplet(instance_id)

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
        self.api_client.delete_droplet(group.primary_id)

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
