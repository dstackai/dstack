import shlex
import time
from typing import Dict, List, Optional

from verda import VerdaClient
from verda.exceptions import APIException
from verda.instances import Instance

from dstack._internal.core.backends.base.authorized_keys import get_add_authorized_keys_script
from dstack._internal.core.backends.base.backend import Compute
from dstack._internal.core.backends.base.compute import (
    ComputeWithAllOffersCached,
    ComputeWithCreateInstanceSupport,
    ComputeWithInstanceVolumesSupport,
    ComputeWithPrivilegedSupport,
    generate_unique_instance_name,
    get_shim_commands,
)
from dstack._internal.core.backends.base.offers import get_catalog_offers
from dstack._internal.core.backends.verda.models import VerdaConfig
from dstack._internal.core.errors import (
    BackendError,
    NoCapacityError,
    NotYetTerminated,
    ProvisioningError,
)
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.common import CoreModel, validate_json_extra_ignore
from dstack._internal.core.models.instances import (
    Disk,
    InstanceAvailability,
    InstanceConfiguration,
    InstanceOffer,
    InstanceOfferWithAvailability,
)
from dstack._internal.core.models.placement import PlacementGroup
from dstack._internal.core.models.resources import Memory, Range
from dstack._internal.core.models.runs import JobProvisioningData
from dstack._internal.utils.logging import get_logger

logger = get_logger("verda.compute")

MAX_INSTANCE_NAME_LEN = 60

IMAGE_SIZE = Memory.parse("50GB")

CONFIGURABLE_DISK_SIZE = Range[Memory](min=IMAGE_SIZE, max=None)

OS_VOLUME_CLONE_TIMEOUT_SECONDS = 120


class VerdaCompute(
    ComputeWithAllOffersCached,
    ComputeWithCreateInstanceSupport,
    ComputeWithPrivilegedSupport,
    ComputeWithInstanceVolumesSupport,
    Compute,
):
    def __init__(self, config: VerdaConfig, backend_type: BackendType):
        super().__init__()
        self.config = config
        self.client = VerdaClient(
            client_id=self.config.creds.client_id,
            client_secret=self.config.creds.client_secret,
        )
        self.backend_type = backend_type

    def get_all_offers_with_availability(
        self, unallocated_resources: bool
    ) -> List[InstanceOfferWithAvailability]:
        offers = get_catalog_offers(
            backend=self.backend_type,
            locations=self.config.regions,
        )
        if self.config.os_volume_ids is not None:
            offers = _get_os_volume_offers(self.client, offers, self.config.os_volume_ids)
        offers_with_availability = self._get_offers_with_availability(offers)
        return offers_with_availability

    def get_offer_disk_size_range(
        self, offer: InstanceOfferWithAvailability
    ) -> Optional[Range[Memory]]:
        if self.config.os_volume_ids is not None:
            # The instance disk is a clone of the OS volume.
            return None
        return CONFIGURABLE_DISK_SIZE

    def _get_offers_with_availability(
        self, offers: List[InstanceOffer]
    ) -> List[InstanceOfferWithAvailability]:
        region_availabilities = {}
        for is_spot in (False, True):
            raw_availabilities: List[Dict] = self.client.instances.get_availabilities(
                is_spot=is_spot
            )
            for location in raw_availabilities:
                location_code = location["location_code"]
                availabilities = location["availabilities"]
                for name in availabilities:
                    key = (name, location_code, is_spot)
                    region_availabilities[key] = InstanceAvailability.AVAILABLE

        availability_offers = []
        for offer in offers:
            key = (offer.instance.name, offer.region, offer.instance.resources.spot)
            availability = region_availabilities.get(key, InstanceAvailability.NOT_AVAILABLE)
            availability_offers.append(offer.with_availability(availability=availability))

        return availability_offers

    def create_instance(
        self,
        instance_offer: InstanceOfferWithAvailability,
        instance_config: InstanceConfiguration,
        placement_group: Optional[PlacementGroup],
    ) -> JobProvisioningData:
        """
        If `os_volume_ids` is set, waits for the clone of the OS volume before creating
        the instance, up to `OS_VOLUME_CLONE_TIMEOUT_SECONDS`. Otherwise, does not wait.
        """
        instance_name = generate_unique_instance_name(
            instance_config, max_length=MAX_INSTANCE_NAME_LEN
        )
        public_keys = instance_config.get_public_keys()
        os_volume_id: Optional[str] = None
        if self.config.os_volume_ids is not None:
            os_volume_id = self.config.os_volume_ids.get(instance_offer.region)
            if os_volume_id is None:
                raise BackendError(f"No OS volume in Verda region {instance_offer.region}")
        ssh_ids: List[str] = []
        startup_script_id: Optional[str] = None
        os_volume_clone_id: Optional[str] = None
        try:
            if os_volume_id is None:
                for idx, ssh_public_key in enumerate(public_keys):
                    ssh_ids.append(
                        _create_ssh_key(
                            client=self.client,
                            name=f"{instance_name}-{idx}.key",
                            public_key=ssh_public_key,
                        )
                    )

            commands = get_shim_commands()
            if os_volume_id is not None:
                # Verda rejects new SSH keys for instances created from existing OS volumes.
                commands = [_get_add_ssh_keys_command(public_keys)] + commands
            startup_script = " ".join([" && ".join(commands)])
            script_name = f"{instance_name}.sh"
            startup_script_id = _create_startup_script(
                client=self.client,
                name=script_name,
                script=startup_script,
            )

            if os_volume_id is None:
                image_id = _get_vm_image_id(instance_offer)
                disk_size = round(instance_offer.instance.resources.disk.size_mib / 1024)
            else:
                os_volume_clone_id = _clone_os_volume(
                    client=self.client,
                    os_volume_id=os_volume_id,
                    name=instance_name,
                )
                _wait_for_os_volume_clone(self.client, os_volume_clone_id)
                image_id = os_volume_clone_id
                # The clone keeps the size of the OS volume.
                disk_size = None

            logger.debug(
                "Deploying Verda instance",
                {
                    "instance_type": instance_offer.instance.name,
                    "ssh_key_ids": ssh_ids,
                    "startup_script_id": startup_script_id,
                    "hostname": instance_name,
                    "description": instance_name,
                    "image": image_id,
                    "disk_size": disk_size,
                    "location": instance_offer.region,
                },
            )
            instance = _deploy_instance(
                client=self.client,
                instance_type=instance_offer.instance.name,
                ssh_key_ids=ssh_ids,
                startup_script_id=startup_script_id,
                hostname=instance_name,
                description=instance_name,
                image=image_id,
                disk_size=disk_size,
                is_spot=instance_offer.instance.resources.spot,
                location=instance_offer.region,
            )
        except Exception:
            # startup_script_id, ssh_key_ids, and the OS volume clone are per-instance.
            # Ensure no leaks on failures.
            try:
                _delete_startup_script(self.client, startup_script_id)
            except Exception:
                logger.exception(
                    "Failed to cleanup startup script %s after provisioning failure.",
                    startup_script_id,
                )
            try:
                _delete_ssh_keys(self.client, ssh_ids)
            except Exception:
                logger.exception(
                    "Failed to cleanup ssh keys %s after provisioning failure.",
                    ssh_ids,
                )
            try:
                _delete_os_volume_clone(self.client, os_volume_clone_id)
            except Exception:
                logger.exception(
                    "Failed to cleanup OS volume clone %s after provisioning failure.",
                    os_volume_clone_id,
                )
            raise
        return JobProvisioningData(
            backend=instance_offer.backend,
            instance_type=instance_offer.instance,
            instance_id=instance.id,
            hostname=None,
            internal_ip=None,
            region=instance.location,
            price=instance_offer.price,
            username="root",
            ssh_port=22,
            dockerized=True,
            ssh_proxy=None,
            backend_data=VerdaInstanceBackendData(
                startup_script_id=startup_script_id,
                ssh_key_ids=ssh_ids,
            ).model_dump_json(),
        )

    def terminate_instance(
        self, instance_id: str, region: str, backend_data: Optional[str] = None
    ):
        backend_data_parsed = VerdaInstanceBackendData.load(backend_data)
        try:
            self.client.instances.action(
                id_list=[instance_id],
                action="delete",
                delete_permanently=True,
            )
        except APIException as e:
            if e.message in [
                "Invalid instance id",
                "Can't discontinue a discontinued instance",
            ]:
                logger.debug("Skipping instance %s termination. Instance not found.", instance_id)
            elif e.message == "Can't discontinue a provisioning instance":
                raise NotYetTerminated(
                    "Waiting for Verda instance to leave provisioning state."
                    " Verda forbids terminating provisioning instances"
                ) from e
            else:
                raise
        _delete_startup_script(self.client, backend_data_parsed.startup_script_id)
        _delete_ssh_keys(self.client, backend_data_parsed.ssh_key_ids)

    def update_provisioning_data(
        self,
        provisioning_data: JobProvisioningData,
        project_ssh_public_key: str,
        project_ssh_private_key: str,
    ):
        instance = _get_instance_by_id(self.client, provisioning_data.instance_id)
        if instance is None:
            raise ProvisioningError("Verda instance not found")
        if instance.status not in ("ordered", "provisioning", "running"):
            raise ProvisioningError(f"Unexpected Verda instance status: {instance.status!r}")
        if instance.status == "running":
            provisioning_data.hostname = instance.ip


def _get_os_volume_offers(
    client: VerdaClient, offers: List[InstanceOffer], os_volume_ids: Dict[str, str]
) -> List[InstanceOffer]:
    region_disks: Dict[str, Disk] = {}
    for region, os_volume_id in os_volume_ids.items():
        try:
            os_volume = client.volumes.get_by_id(os_volume_id)
        except APIException as e:
            raise BackendError(f"Verda API error while getting OS volume: {e.message}")
        region_disks[region] = Disk(size_mib=os_volume.size * 1024)
    os_volume_offers = [offer for offer in offers if offer.region in region_disks]
    for offer in os_volume_offers:
        offer.instance.resources.disk = region_disks[offer.region]
    return os_volume_offers


def _get_vm_image_id(instance_offer: InstanceOfferWithAvailability) -> str:
    # https://api.datacrunch.io/v1/docs#tag/images/GET/v1/images
    gpus = instance_offer.instance.resources.gpus
    if len(gpus) > 0 and gpus[0].name == "V100":
        # V100: Verda lists only this image as supported
        # Ubuntu 24.04 + CUDA 12.9 (V100, proprietary driver 570) + Docker
        return "cf310c99-b3f8-4227-baa4-d473c16f9ae1"
    # Ubuntu 24.04 + CUDA 13.0 Open + Docker
    return "59cd1ccb-499e-4053-9690-3ca4c898351b"


def _create_ssh_key(client: VerdaClient, name: str, public_key: str) -> str:
    try:
        key = client.ssh_keys.create(name, public_key)
        return key.id
    except APIException as e:
        raise BackendError(f"Verda API error while creating SSH key: {e.message}")


def _get_add_ssh_keys_command(public_keys: List[str]) -> str:
    script = get_add_authorized_keys_script(public_keys)
    # `~` in the script must resolve to the home directory of `root`, the SSH user.
    return shlex.join(["env", "HOME=/root", "sh", "-c", script])


def _create_startup_script(client: VerdaClient, name: str, script: str) -> str:
    try:
        startup_script = client.startup_scripts.create(name, script)
        return startup_script.id
    except APIException as e:
        raise BackendError(f"Verda API error while creating startup script: {e.message}")


def _delete_startup_script(client: VerdaClient, startup_script_id: Optional[str]) -> None:
    if startup_script_id is None:
        return
    client.startup_scripts.delete_by_id(startup_script_id)


def _delete_ssh_keys(client: VerdaClient, ssh_key_ids: Optional[List[str]]) -> None:
    if not ssh_key_ids:
        return
    client.ssh_keys.delete(ssh_key_ids)


def _clone_os_volume(client: VerdaClient, os_volume_id: str, name: str) -> str:
    try:
        clone = client.volumes.clone(os_volume_id, name=name)
    except APIException as e:
        raise BackendError(f"Verda API error while cloning OS volume: {e.message}")
    return clone.id


def _wait_for_os_volume_clone(client: VerdaClient, clone_id: str) -> None:
    deadline = time.monotonic() + OS_VOLUME_CLONE_TIMEOUT_SECONDS
    while True:
        try:
            clone = client.volumes.get_by_id(clone_id)
        except APIException as e:
            raise BackendError(f"Verda API error while getting OS volume clone: {e.message}")
        if clone.status == "detached":
            return
        if time.monotonic() >= deadline:
            raise BackendError(f"Timed out waiting for Verda OS volume clone {clone_id}")
        time.sleep(2)


def _delete_os_volume_clone(client: VerdaClient, clone_id: Optional[str]) -> None:
    if clone_id is None:
        return
    client.volumes.delete(clone_id, is_permanent=True)


def _get_instance_by_id(
    client: VerdaClient,
    instance_id: str,
) -> Optional[Instance]:
    try:
        return client.instances.get_by_id(instance_id)
    except APIException as e:
        if e.message == "Invalid instance id":
            return None
        raise


def _deploy_instance(
    client: VerdaClient,
    instance_type: str,
    image: str,
    ssh_key_ids: List[str],
    hostname: str,
    description: str,
    startup_script_id: str,
    disk_size: Optional[int],
    is_spot: bool,
    location: str,
) -> Instance:
    """
    `disk_size` is the size of the new OS volume in GB,
    or `None` if `image` is an existing OS volume.
    """
    try:
        instance = client.instances.create(
            instance_type=instance_type,
            image=image,
            ssh_key_ids=ssh_key_ids,
            hostname=hostname,
            description=description,
            startup_script_id=startup_script_id,
            pricing="FIXED_PRICE",
            is_spot=is_spot,
            location=location,
            os_volume=(
                {"name": "OS volume", "size": disk_size} if disk_size is not None else None
            ),
            wait_for_status=None,  # return asap
        )
    except APIException as e:
        # FIXME: Catch only no capacity errors
        raise NoCapacityError(f"Verda API error: {e.message}")

    return instance


class VerdaInstanceBackendData(CoreModel):
    startup_script_id: Optional[str] = None
    ssh_key_ids: Optional[List[str]] = None

    @classmethod
    def load(cls, raw: Optional[str]) -> "VerdaInstanceBackendData":
        if raw is None:
            return cls()
        return validate_json_extra_ignore(cls, raw)
