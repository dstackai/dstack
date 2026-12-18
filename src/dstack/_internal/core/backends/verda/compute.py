from collections.abc import Container
from functools import partial
from typing import Dict, List, Optional

from verda import VerdaClient
from verda.exceptions import APIException
from verda.instances import Instance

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
from dstack._internal.core.backends.base.profile_options import get_backend_profile_options
from dstack._internal.core.backends.verda.api_client import VerdaVolumeClient
from dstack._internal.core.backends.verda.boot_volume import VerdaBootVolumeSupport
from dstack._internal.core.backends.verda.models import VerdaConfig, VerdaInstanceBackendData
from dstack._internal.core.backends.verda.profile_options import VerdaProfileOptions
from dstack._internal.core.backends.verda.shared_filesystem import VerdaSharedFilesystemSupport
from dstack._internal.core.errors import (
    BackendError,
    NoCapacityError,
    NotYetTerminated,
    ProvisioningError,
)
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.instances import (
    InstanceAvailability,
    InstanceConfiguration,
    InstanceOffer,
    InstanceOfferWithAvailability,
)
from dstack._internal.core.models.placement import PlacementGroup
from dstack._internal.core.models.resources import Memory, Range
from dstack._internal.core.models.runs import JobProvisioningData, Requirements
from dstack._internal.utils.logging import get_logger

logger = get_logger("verda.compute")

MAX_INSTANCE_NAME_LEN = 60

IMAGE_SIZE = Memory.parse("50GB")

CONFIGURABLE_DISK_SIZE = Range[Memory](min=IMAGE_SIZE, max=None)


class VerdaCompute(
    ComputeWithAllOffersCached,
    ComputeWithCreateInstanceSupport,
    ComputeWithPrivilegedSupport,
    ComputeWithInstanceVolumesSupport,
    VerdaBootVolumeSupport,
    VerdaSharedFilesystemSupport,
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
        self.storage = VerdaVolumeClient(self.client)

    def get_offers_modifiers(self, requirements: Requirements, full_offers: bool):
        options = get_backend_profile_options(requirements.backend_options, VerdaProfileOptions)
        if not options or not options.boot_volume:
            return []

        name = options.boot_volume
        donor = self.get_donor(name)

        def select_donor(offer: InstanceOfferWithAvailability):
            if offer.region != donor.location:
                return None
            return offer.model_copy(
                update={
                    "backend_data": {
                        **offer.backend_data,
                        "boot_volume": name,
                        "donor_id": donor.id,
                        "donor_size": donor.size,
                    }
                }
            )

        return [select_donor]

    def get_all_offers_with_availability(
        self, unallocated_resources: bool
    ) -> List[InstanceOfferWithAvailability]:
        offers = get_catalog_offers(
            backend=self.backend_type,
            locations=self.config.regions,
            extra_filter=partial(
                _supported_instances,
                experimental_instance_types=set(self.config.experimental_instance_types or []),
            ),
        )
        offers_with_availability = self._get_offers_with_availability(offers)
        return offers_with_availability

    def get_offer_disk_size_range(
        self, offer: InstanceOfferWithAvailability
    ) -> Optional[Range[Memory]]:
        if "donor_size" in offer.backend_data:
            size = Memory.parse(f"{offer.backend_data['donor_size']}GB")
            return Range[Memory](min=size, max=size)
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
        donor_name = instance_offer.backend_data.get("boot_volume")
        if donor_name and not instance_config.provider_ref:
            raise BackendError("A Verda clone requires a provider reference")

        instance_name = generate_unique_instance_name(
            instance_config,
            max_length=MAX_INSTANCE_NAME_LEN - 5 if donor_name else MAX_INSTANCE_NAME_LEN,
            with_provider_ref=bool(donor_name),
        )
        public_keys = instance_config.get_public_keys()
        ssh_ids: List[str] = []
        startup_script_id: Optional[str] = None
        clone_id = None
        disk_size = round(instance_offer.instance.resources.disk.size_mib / 1024)

        try:
            if donor_name:
                donor = (self.config.boot_volumes or {}).get(donor_name)
                if (
                    donor is None
                    or donor.volume_id.lower() != instance_offer.backend_data["donor_id"].lower()
                ):
                    raise BackendError("Verda donor changed after offer selection")
                clone_id = self.clone_boot_volume(
                    donor_name, instance_name, instance_offer.region, disk_size, public_keys
                )
            else:
                for idx, ssh_public_key in enumerate(public_keys):
                    ssh_ids.append(
                        _create_ssh_key(
                            client=self.client,
                            name=f"{instance_name}-{idx}.key",
                            public_key=ssh_public_key,
                        )
                    )

                commands = get_shim_commands()
                startup_script = " ".join([" && ".join(commands)])
                script_name = f"{instance_name}.sh"
                startup_script_id = _create_startup_script(
                    client=self.client,
                    name=script_name,
                    script=startup_script,
                )

            image_id = clone_id or _get_vm_image_id(instance_offer)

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
                use_existing_disk=clone_id is not None,
            )
        except Exception:
            # startup_script_id and ssh_key_ids are per-instance. Ensure no leaks on failures.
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
                boot_volume=donor_name,
                donor_id=instance_offer.backend_data.get("donor_id"),
                clone_id=clone_id,
                startup_script_id=startup_script_id,
                ssh_key_ids=ssh_ids,
            ).model_dump_json(),
        )

    def terminate_instance(
        self, instance_id: str, region: str, backend_data: Optional[str] = None
    ):
        backend_data_parsed = VerdaInstanceBackendData.load(backend_data)
        clone_id = backend_data_parsed.clone_id
        if clone_id and (
            clone_id == backend_data_parsed.donor_id or self.config.is_donor(clone_id)
        ):
            raise BackendError("Refusing to delete an unverified Verda boot disk")

        try:
            self.client.instances.action(
                volume_ids=[clone_id] if clone_id else None,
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


def _supported_instances(
    offer: InstanceOffer, experimental_instance_types: Container[str]
) -> bool:
    if offer.instance.name in experimental_instance_types:
        return True
    # `CPU.*` types have the same shapes and prices as the newer `CPU-TURIN.*` types
    return not offer.instance.name.startswith("CPU.")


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
    startup_script_id: Optional[str],
    disk_size: int,
    is_spot: bool,
    location: str,
    use_existing_disk: bool = False,
) -> Instance:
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
            os_volume=None if use_existing_disk else {"name": "OS volume", "size": disk_size},
            wait_for_status=None,  # return asap
        )
    except APIException as e:
        # FIXME: Catch only no capacity errors
        raise NoCapacityError(f"Verda API error: {e.message}")

    return instance
