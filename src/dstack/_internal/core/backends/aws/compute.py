import threading
from collections import defaultdict
from collections.abc import Container, Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from typing import Any, Callable, Dict, List, Optional, Tuple

import boto3
import botocore.client
import botocore.exceptions
from cachetools import Cache, TTLCache, cachedmethod
from cachetools.keys import hashkey
from pydantic import ValidationError

import dstack._internal.core.backends.aws.resources as aws_resources
from dstack._internal import settings
from dstack._internal.core.backends.aws.models import (
    AWSAccessKeyCreds,
    AWSConfig,
    AWSOSImageConfig,
)
from dstack._internal.core.backends.base.compute import (
    PROVIDER_REF_TAG_KEY,
    Compute,
    ComputeCache,
    ComputeTTLCache,
    ComputeWithAllOffersCached,
    ComputeWithCreateInstanceSupport,
    ComputeWithGatewayLoadBalancerSupport,
    ComputeWithGatewaySupport,
    ComputeWithInstanceVolumesSupport,
    ComputeWithMultinodeSupport,
    ComputeWithPlacementGroupSupport,
    ComputeWithPrivateGatewaySupport,
    ComputeWithPrivilegedSupport,
    ComputeWithReservationSupport,
    ComputeWithResourceListingSupport,
    ComputeWithSpotPriceHistorySupport,
    ComputeWithVolumeSupport,
    generate_unique_gateway_instance_name,
    generate_unique_instance_name,
    generate_unique_short_backend_name,
    generate_unique_volume_name,
    get_gateway_user_data,
    get_user_data,
    is_valid_provider_ref,
    merge_tags,
)
from dstack._internal.core.backends.base.offers import OfferModifier, get_catalog_offers
from dstack._internal.core.errors import (
    ComputeError,
    NoCapacityAtPriceError,
    NoCapacityError,
    PlacementGroupInUseError,
    PlacementGroupNotSupportedError,
    ProvisioningError,
)
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.backends.orphans import (
    ListedResourceGroup,
    OwnerType,
    ResourceListing,
    ResourceListingFailure,
)
from dstack._internal.core.models.backends.spot_prices import SpotInstancePeriod, SpotPrice
from dstack._internal.core.models.common import CoreModel, validate_json_extra_ignore
from dstack._internal.core.models.gateways import (
    GatewayLoadBalancerConfiguration,
    GatewayLoadBalancerData,
    GatewayReplicaConfiguration,
    GatewayReplicaProvisioningData,
)
from dstack._internal.core.models.instances import (
    InstanceAvailability,
    InstanceConfiguration,
    InstanceOffer,
    InstanceOfferWithAvailability,
)
from dstack._internal.core.models.placement import (
    PlacementGroup,
    PlacementGroupProvisioningData,
    PlacementStrategy,
)
from dstack._internal.core.models.resources import Memory, Range
from dstack._internal.core.models.runs import JobProvisioningData, Requirements
from dstack._internal.core.models.volumes import (
    AWSVolumeConfiguration,
    Volume,
    VolumeAttachmentData,
    VolumeProvisioningData,
)
from dstack._internal.utils.common import get_current_datetime, get_or_error
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)
# gp2 volumes can be 1GB-16TB, dstack AMIs are 100GB
CONFIGURABLE_DISK_SIZE = Range[Memory](min=Memory.parse("100GB"), max=Memory.parse("16TB"))
DEFAULT_GATEWAY_INSTANCE_TYPE = "t3.micro"
# How far back AWS keeps the spot price history
SPOT_PRICE_HISTORY_PERIOD = timedelta(days=90)


class AWSGatewayBackendData(CoreModel):
    lb_arn: str
    tg_arn: str
    listener_arn: str
    """Primary listener"""
    http_listener_arn: Optional[str] = None
    """Listener for the HTTP->HTTPS redirection.
    `None` for `certificate: null` gateways and for pre-0.20.17 gateways that have no redirection
    """


class AWSVolumeBackendData(CoreModel):
    volume_type: str
    iops: int


class AWSInstanceBackendData(CoreModel):
    eip_allocation_id: Optional[str] = None
    """Elastic IP allocated for multi-ENI instances launched with `public_ips: true`.
    """


class AWSResourceGroupBackendData(CoreModel):
    instance_id: Optional[str] = None
    eip_allocation_ids: List[str] = []


def _ec2client_cache_methodkey(self, ec2_client, *args, **kwargs):
    return hashkey(*args, **kwargs)


@dataclass
class AWSQuotasCache(ComputeTTLCache):
    execution_lock: threading.Lock = field(default_factory=threading.Lock)


class AWSCompute(
    ComputeWithAllOffersCached,
    ComputeWithCreateInstanceSupport,
    ComputeWithPrivilegedSupport,
    ComputeWithInstanceVolumesSupport,
    ComputeWithMultinodeSupport,
    ComputeWithReservationSupport,
    ComputeWithPlacementGroupSupport,
    ComputeWithGatewaySupport,
    ComputeWithGatewayLoadBalancerSupport,
    ComputeWithPrivateGatewaySupport,
    ComputeWithVolumeSupport,
    ComputeWithResourceListingSupport,
    ComputeWithSpotPriceHistorySupport,
    Compute,
):
    def __init__(
        self,
        config: AWSConfig,
        quotas_cache: Optional[ComputeTTLCache] = None,
        zones_cache: Optional[ComputeCache] = None,
    ):
        super().__init__()
        self.config = config
        if isinstance(config.creds, AWSAccessKeyCreds):
            self.session = boto3.Session(
                aws_access_key_id=config.creds.access_key,
                aws_secret_access_key=config.creds.secret_key,
            )
        else:  # default creds
            self.session = boto3.Session()
        self._supported_instances = partial(
            _supported_instances,
            experimental_instance_types=set(self.config.experimental_instance_types or []),
        )
        # Caches to avoid redundant API calls when provisioning many instances
        # get_offers is already cached but we still cache its sub-functions
        # with more aggressive/longer caches.
        self._offers_post_filter_cache = ComputeTTLCache(cache=TTLCache(maxsize=10, ttl=180))
        if quotas_cache is None:
            quotas_cache = ComputeTTLCache(cache=TTLCache(maxsize=10, ttl=600))
        self._regions_to_quotas_cache = quotas_cache
        if zones_cache is None:
            zones_cache = ComputeCache(cache=Cache(maxsize=10))
        self._regions_to_zones_cache = zones_cache
        self._vpc_id_subnets_ids_cache = ComputeTTLCache(cache=TTLCache(maxsize=100, ttl=600))
        self._maximum_efa_interfaces_cache = ComputeCache(cache=Cache(maxsize=100))
        self._subnets_availability_zones_cache = ComputeCache(cache=Cache(maxsize=100))
        self._security_group_cache = ComputeTTLCache(cache=TTLCache(maxsize=100, ttl=600))
        self._image_id_and_username_cache = ComputeTTLCache(cache=TTLCache(maxsize=100, ttl=600))

    def get_all_offers_with_availability(
        self, unallocated_resources: bool
    ) -> List[InstanceOfferWithAvailability]:
        offers = get_catalog_offers(
            backend=BackendType.AWS,
            locations=self.config.regions,
            extra_filter=self._supported_instances,
        )
        regions = list(set(i.region for i in offers))
        regions_to_quotas = self._get_regions_to_quotas(self.session, regions)
        regions_to_zones = self._get_regions_to_zones(self.session, regions)

        availability_offers = []
        for offer in offers:
            availability = InstanceAvailability.UNKNOWN
            quota = _has_quota(regions_to_quotas[offer.region], offer.instance.name)
            if quota is not None and not quota:
                availability = InstanceAvailability.NO_QUOTA
            zone_ids_to_names = regions_to_zones[offer.region]
            zone_prices = _get_zone_prices(offer, zone_ids_to_names)
            if zone_prices is None:
                availability_offers.append(
                    offer.with_availability(
                        availability=availability,
                        availability_zones=list(zone_ids_to_names.values()),
                    )
                )
                continue
            if len(zone_prices) == 0:
                # No spot price in the account's zones, so no offer.
                continue
            # The spot price is set per zone: the offer costs `price` in its cheapest zone.
            availability_offers.append(
                offer.with_availability(
                    availability=availability,
                    availability_zones=list(zone_prices),
                    availability_zone_prices=zone_prices,
                    price=min(zone_prices.values()),
                )
            )
        # The catalog is sorted by price, and the lowest price among the account's zones
        # may differ from the catalog's.
        availability_offers.sort(key=lambda o: o.price)
        return availability_offers

    def get_offers_modifiers(
        self, requirements: Requirements, full_offers: bool
    ) -> Iterable[OfferModifier]:
        if requirements.max_price is None:
            return []
        return [partial(_restrict_offer_zones_to_max_price, max_price=requirements.max_price)]

    def get_offer_disk_size_range(
        self, offer: InstanceOfferWithAvailability
    ) -> Optional[Range[Memory]]:
        return CONFIGURABLE_DISK_SIZE

    def get_offers_post_filter(
        self, requirements: Requirements
    ) -> Optional[Callable[[InstanceOfferWithAvailability], bool]]:
        return self._get_offers_post_filter_cached(requirements)

    def _get_offers_post_filter_cached_key(self, requirements: Requirements) -> int:
        # Requirements is not hashable, so we use a hack to get arguments hash
        return hash(requirements.model_dump_json())

    @cachedmethod(
        cache=lambda self: self._offers_post_filter_cache.cache,
        key=_get_offers_post_filter_cached_key,
        lock=lambda self: self._offers_post_filter_cache.lock,
    )
    def _get_offers_post_filter_cached(
        self, requirements: Requirements
    ) -> Optional[Callable[[InstanceOfferWithAvailability], bool]]:
        if requirements.reservation:
            region_to_reservation = {}
            for region in get_or_error(self.config.regions):
                reservation = aws_resources.get_reservation(
                    ec2_client=self.session.client("ec2", region_name=region),
                    reservation_id=requirements.reservation,
                    instance_count=1,
                )
                if reservation is not None:
                    region_to_reservation[region] = reservation

            def reservation_filter(offer: InstanceOfferWithAvailability) -> bool:
                # Filter: Spot instances can't be used with reservations
                if offer.instance.resources.spot:
                    return False
                region = offer.region
                reservation = region_to_reservation.get(region)
                # Filter: only instance types matching the capacity reservation
                if not bool(reservation and offer.instance.name == reservation["InstanceType"]):
                    return False
                return True

            return reservation_filter

        return None

    def terminate_instance(
        self, instance_id: str, region: str, backend_data: Optional[str] = None
    ) -> None:
        ec2_client = self.session.client("ec2", region_name=region)
        try:
            ec2_client.terminate_instances(InstanceIds=[instance_id])
        except botocore.exceptions.ClientError as e:
            if e.response["Error"]["Code"] == "InvalidInstanceID.NotFound":
                logger.debug("Skipping instance %s termination. Instance not found.", instance_id)
            else:
                raise e
        instance_backend_data = _parse_instance_backend_data(backend_data)
        if instance_backend_data.eip_allocation_id is not None:
            aws_resources.release_eip(
                ec2_client=ec2_client,
                allocation_id=instance_backend_data.eip_allocation_id,
            )

    def list_resource_groups(self) -> ResourceListing:
        regions = get_or_error(self.config.regions)
        listing = ResourceListing(resource_groups=[])
        for region in regions:
            ec2_client = self.session.client("ec2", region_name=region)
            try:
                listing.resource_groups.extend(_list_resource_groups(ec2_client, region))
            except (botocore.exceptions.ClientError, botocore.exceptions.BotoCoreError) as e:
                listing.failures.append(
                    ResourceListingFailure(backend=BackendType.AWS, region=region, message=str(e))
                )
        if len(listing.failures) == len(regions):
            raise ComputeError(f"Failed to list resources in all regions: {listing.failures}")
        return listing

    def delete_resource_group(self, group: ListedResourceGroup) -> None:
        backend_data = validate_json_extra_ignore(
            AWSResourceGroupBackendData, get_or_error(group.backend_data)
        )
        region = get_or_error(group.region)
        try:
            if backend_data.instance_id is not None:
                self.terminate_instance(instance_id=backend_data.instance_id, region=region)
            ec2_client = self.session.client("ec2", region_name=region)
            for allocation_id in backend_data.eip_allocation_ids:
                aws_resources.release_eip(ec2_client=ec2_client, allocation_id=allocation_id)
        except (botocore.exceptions.ClientError, botocore.exceptions.BotoCoreError) as e:
            raise ComputeError(f"Failed to delete resource group {group.provider_ref}: {e}") from e

    def get_spot_price_history(
        self, periods: list[SpotInstancePeriod]
    ) -> list[Optional[list[SpotPrice]]]:
        history: list[Optional[list[SpotPrice]]] = [[] for _ in periods]
        # AWS takes one availability zone per request
        zone_period_nums: dict[tuple[str, str], list[int]] = defaultdict(list)
        for num, period in enumerate(periods):
            provisioning_data = period.provisioning_data
            if provisioning_data.availability_zone is not None:
                zone = (provisioning_data.region, provisioning_data.availability_zone)
                zone_period_nums[zone].append(num)
        for (region, availability_zone), period_nums in zone_period_nums.items():
            zone_history = _get_zone_spot_price_history(
                ec2_client=self.session.client("ec2", region_name=region),
                availability_zone=availability_zone,
                periods=[periods[num] for num in period_nums],
            )
            for num, instance_spot_prices in zip(period_nums, zone_history):
                history[num] = instance_spot_prices
        return history

    def create_instance(
        self,
        instance_offer: InstanceOfferWithAvailability,
        instance_config: InstanceConfiguration,
        placement_group: Optional[PlacementGroup],
    ) -> JobProvisioningData:
        project_name = instance_config.project_name
        ec2_resource = self.session.resource("ec2", region_name=instance_offer.region)
        ec2_client = self.session.client("ec2", region_name=instance_offer.region)
        allocate_public_ip = self.config.allocate_public_ips
        zones = instance_offer.availability_zones
        if zones is not None and len(zones) == 0:
            raise NoCapacityError("No eligible availability zones")

        instance_name = generate_unique_instance_name(instance_config)
        base_tags = {
            "Name": instance_name,
            "owner": "dstack",
            "dstack_project": project_name,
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
        tags = aws_resources.filter_invalid_tags(tags)

        disk_size = round(instance_offer.instance.resources.disk.size_mib / 1024)
        max_efa_interfaces = self._get_maximum_efa_interfaces(
            ec2_client=ec2_client,
            region=instance_offer.region,
            instance_type=instance_offer.instance.name,
        )
        enable_efa = max_efa_interfaces > 0
        is_capacity_block = False
        reservation_tenancy = None
        try:
            vpc_id, subnets_ids = self._get_vpc_id_subnets_ids_or_error(
                ec2_client=ec2_client,
                config=self.config,
                region=instance_offer.region,
                allocate_public_ip=allocate_public_ip,
                availability_zones=zones,
            )
            subnet_id_to_az_map = self._get_subnets_availability_zones(
                ec2_client=ec2_client,
                region=instance_offer.region,
                subnets_ids=subnets_ids,
            )
            if instance_config.reservation:
                reservation = aws_resources.get_reservation(
                    ec2_client=ec2_client,
                    reservation_id=instance_config.reservation,
                    instance_count=1,
                )
                if reservation is not None:
                    reservation_tenancy = reservation.get("Tenancy")
                    # Filter out az different from capacity reservation
                    subnet_id_to_az_map = {
                        k: v
                        for k, v in subnet_id_to_az_map.items()
                        if v == reservation["AvailabilityZone"]
                    }
                    if reservation.get("ReservationType") == "capacity-block":
                        is_capacity_block = True
        except botocore.exceptions.ClientError as e:
            logger.warning("Got botocore.exceptions.ClientError: %s", e)
            raise NoCapacityError()

        next_price = None
        zone_prices = instance_offer.availability_zone_prices
        if zone_prices is not None:
            # The spot price is set per zone. Only the zones that cost the offer's price are
            # tried: if they have no capacity, the server passes the offer again
            # with its next price, see `NoCapacityAtPriceError`.
            usable_prices = {
                zone_prices[az] for az in subnet_id_to_az_map.values() if az in zone_prices
            }
            next_price = min((p for p in usable_prices if p > instance_offer.price), default=None)
            subnet_id_to_az_map = {
                k: v
                for k, v in subnet_id_to_az_map.items()
                if zone_prices.get(v) == instance_offer.price
            }

        tried_zones = set()
        for subnet_id, az in subnet_id_to_az_map.items():
            if az in tried_zones:
                continue
            tried_zones.add(az)
            logger.debug("Trying provisioning %s in %s", instance_offer.instance.name, az)
            image_id, username = self._get_image_id_and_username(
                ec2_client=ec2_client,
                region=instance_offer.region,
                gpu_name=(
                    instance_offer.instance.resources.gpus[0].name
                    if len(instance_offer.instance.resources.gpus) > 0
                    else None
                ),
                instance_type=instance_offer.instance.name,
                image_config=self.config.os_images,
            )
            security_group_id = self._create_security_group(
                ec2_client=ec2_client,
                region=instance_offer.region,
                project_id=project_name,
                vpc_id=vpc_id,
            )
            try:
                response = ec2_resource.create_instances(
                    **aws_resources.create_instances_struct(
                        disk_size=disk_size,
                        image_id=image_id,
                        instance_type=instance_offer.instance.name,
                        iam_instance_profile=self.config.iam_instance_profile,
                        user_data=get_user_data(
                            authorized_keys=instance_config.get_public_keys(),
                            # Custom OS images may lack ufw, so don't attempt to set up the firewall.
                            # Rely on security groups and the image's built-in firewall rules instead.
                            skip_firewall_setup=self.config.os_images is not None,
                        ),
                        tags=aws_resources.make_tags(tags),
                        security_group_id=security_group_id,
                        spot=instance_offer.instance.resources.spot,
                        subnet_id=subnet_id,
                        allocate_public_ip=allocate_public_ip,
                        placement_group_name=placement_group.name if placement_group else None,
                        enable_efa=enable_efa,
                        max_efa_interfaces=max_efa_interfaces,
                        reservation_id=instance_config.reservation,
                        is_capacity_block=is_capacity_block,
                        tenancy=reservation_tenancy,
                        max_price=instance_config.max_price,
                    )
                )
            except botocore.exceptions.ClientError as e:
                logger.warning("Got botocore.exceptions.ClientError: %s", e)
                if e.response["Error"]["Code"] == "InvalidParameterValue":
                    msg = e.response["Error"].get("Message", "")
                    raise ComputeError(f"Invalid AWS request: {msg}")
                continue
            instance = response[0]
            # wait_until_running() is only needed so that instance is immediately ready for volume attach.
            # TODO: Drop wait_until_running() once attach readiness is checked outside.
            instance.wait_until_running()
            if instance_offer.instance.resources.spot:
                # it will not terminate the instance
                try:
                    ec2_client.cancel_spot_instance_requests(
                        SpotInstanceRequestIds=[instance.spot_instance_request_id]
                    )
                except Exception:
                    logger.exception(
                        "Failed to cancel spot instance request. The instance will be terminated."
                    )
                    self.terminate_instance(
                        instance_id=instance.instance_id, region=instance_offer.region
                    )
                    raise NoCapacityError()
            return JobProvisioningData(
                backend=instance_offer.backend,
                instance_type=instance_offer.instance,
                instance_id=instance.instance_id,
                public_ip_enabled=allocate_public_ip,
                hostname=None,
                internal_ip=None,
                region=instance_offer.region,
                availability_zone=az,
                reservation=instance.capacity_reservation_id,
                price=instance_offer.price,
                max_price=(
                    instance_config.max_price if instance_offer.instance.resources.spot else None
                ),
                username=username,
                ssh_port=None,
                dockerized=True,  # because `dstack-shim` is used
                ssh_proxy=None,
                backend_data=None,
            )
        if next_price is not None:
            raise NoCapacityAtPriceError(next_price)
        raise NoCapacityError()

    def update_provisioning_data(
        self,
        provisioning_data: JobProvisioningData,
        project_ssh_public_key: str,
        project_ssh_private_key: str,
    ):
        ec2_resource = self.session.resource("ec2", region_name=provisioning_data.region)
        ec2_client = self.session.client("ec2", region_name=provisioning_data.region)
        instance = ec2_resource.Instance(provisioning_data.instance_id)
        try:
            instance.load()
        except botocore.exceptions.ClientError as e:
            if e.response["Error"]["Code"] == "InvalidInstanceID.NotFound":
                logger.debug(
                    "Instance %s not found. Waiting for the instance to appear"
                    " or to timeout if the instance is manually deleted.",
                    provisioning_data.instance_id,
                )
                # Instance may be created but not yet visible to due AWS eventual consistency,
                # so we wait instead of failing immediately.
                return
            raise e

        state = instance.state.get("Name")
        if state == "pending":
            return
        if state in [None, "shutting-down", "terminated", "stopping", "stopped"]:
            raise ProvisioningError(
                f"Failed to get instance IP address. Instance state is {state}."
            )
        if state != "running":
            raise ProvisioningError(
                f"Failed to get instance IP address. Unknown instance state {state}."
            )

        if self.config.allocate_public_ips and instance.public_ip_address is None:
            # AWS can't auto-assign a public IPv4 to multi-ENI instances (multi-EFA instances).
            # When `public_ips: true` and no public IP is present after launch, attach an Elastic IP to the primary ENI.
            # The check relies on running instances always having IP assigned if ever.
            public_ip, allocation_id = aws_resources.allocate_and_associate_eip(
                ec2_client=ec2_client,
                instance=instance,
                project_name=aws_resources.get_tag_value(instance.tags or [], "dstack_project"),
                provider_ref=aws_resources.get_tag_value(
                    instance.tags or [], PROVIDER_REF_TAG_KEY
                ),
                backend_tags=self.config.tags,
            )
            provisioning_data.backend_data = AWSInstanceBackendData(
                eip_allocation_id=allocation_id
            ).model_dump_json()
            provisioning_data.hostname = public_ip
        else:
            provisioning_data.hostname = _get_instance_ip(
                instance, self.config.allocate_public_ips
            )
        provisioning_data.internal_ip = instance.private_ip_address
        provisioning_data.ssh_port = 22

    def create_placement_group(
        self,
        placement_group: PlacementGroup,
        master_instance_offer: InstanceOffer,
    ) -> PlacementGroupProvisioningData:
        if not _offer_supports_placement_group(master_instance_offer, placement_group):
            raise PlacementGroupNotSupportedError()
        ec2_client = self.session.client("ec2", region_name=placement_group.configuration.region)
        logger.debug("Creating placement group %s...", placement_group.name)
        ec2_client.create_placement_group(
            GroupName=placement_group.name,
            Strategy=placement_group.configuration.placement_strategy.value,
        )
        logger.debug("Created placement group %s", placement_group.name)
        return PlacementGroupProvisioningData(
            backend=BackendType.AWS,
            backend_data=None,
        )

    def delete_placement_group(
        self,
        placement_group: PlacementGroup,
    ):
        ec2_client = self.session.client("ec2", region_name=placement_group.configuration.region)
        logger.debug("Deleting placement group %s...", placement_group.name)
        try:
            ec2_client.delete_placement_group(GroupName=placement_group.name)
        except botocore.exceptions.ClientError as e:
            if e.response["Error"]["Code"] == "InvalidPlacementGroup.Unknown":
                logger.debug("Placement group %s not found", placement_group.name)
                return
            elif e.response["Error"]["Code"] == "InvalidPlacementGroup.InUse":
                logger.debug("Placement group %s is in use", placement_group.name)
                raise PlacementGroupInUseError()
            else:
                raise e
        logger.debug("Deleted placement group %s", placement_group.name)

    def is_suitable_placement_group(
        self,
        placement_group: PlacementGroup,
        instance_offer: InstanceOffer,
    ) -> bool:
        if not _offer_supports_placement_group(instance_offer, placement_group):
            return False
        return placement_group.configuration.region == instance_offer.region

    def are_placement_groups_compatible_with_reservation(
        self,
        instance_offer: InstanceOffer,
        reservation: str,
    ) -> bool:
        # AWS rejects launches into Capacity Blocks that specify a placement group.
        # Capacity Block instances are already placed close together in EC2 UltraClusters.
        try:
            capacity_block = aws_resources.get_reservation(
                ec2_client=self.session.client("ec2", region_name=instance_offer.region),
                reservation_id=reservation,
                is_capacity_block=True,
                active_only=False,
            )
        except botocore.exceptions.ClientError as e:
            logger.warning("Failed to get reservation %s: %s", reservation, e)
            return True
        return capacity_block is None

    def create_gateway_replica(
        self,
        configuration: GatewayReplicaConfiguration,
        gateway_backend_data: Optional[str] = None,
    ) -> GatewayReplicaProvisioningData:
        ec2_resource = self.session.resource("ec2", region_name=configuration.region)
        ec2_client = self.session.client("ec2", region_name=configuration.region)

        instance_name = generate_unique_gateway_instance_name(configuration)
        base_tags = {
            "Name": instance_name,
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
        tags = aws_resources.filter_invalid_tags(tags)
        tags = aws_resources.make_tags(tags)

        vpc_id, subnets_ids = self._get_vpc_id_subnets_ids_or_error(
            ec2_client=ec2_client,
            config=self.config,
            region=configuration.region,
            allocate_public_ip=configuration.public_ip,
        )
        subnet_id = subnets_ids[0]
        availability_zone = aws_resources.get_availability_zone_by_subnet_id(
            ec2_client=ec2_client,
            subnet_id=subnet_id,
        )
        security_group_id = aws_resources.create_gateway_security_group(
            ec2_client=ec2_client,
            project_id=configuration.project_name,
            vpc_id=vpc_id,
        )
        instance_struct = aws_resources.create_instances_struct(
            disk_size=10,
            image_id=aws_resources.get_gateway_image_id(ec2_client),
            instance_type=configuration.instance_type or DEFAULT_GATEWAY_INSTANCE_TYPE,
            iam_instance_profile=None,
            user_data=get_gateway_user_data(configuration.ssh_key_pub),
            tags=tags,
            security_group_id=security_group_id,
            spot=False,
            subnet_id=subnet_id,
            allocate_public_ip=configuration.public_ip,
        )
        try:
            response = ec2_resource.create_instances(**instance_struct)
        except botocore.exceptions.ClientError as e:
            msg = f"AWS Error: {e.response['Error']['Code']}"
            if e.response["Error"].get("Message"):
                msg += f": {e.response['Error']['Message']}"
            raise ComputeError(msg)
        instance = response[0]
        instance.wait_until_running()
        instance.reload()  # populate instance.public_ip_address
        ip_address = _get_instance_ip(instance, configuration.public_ip)
        return GatewayReplicaProvisioningData(
            instance_id=instance.instance_id,
            region=configuration.region,
            availability_zone=availability_zone,
            ip_address=ip_address,
        )

    def create_gateway_load_balancer(
        self,
        configuration: GatewayLoadBalancerConfiguration,
    ) -> GatewayLoadBalancerData:
        """Creates an ALB, target group, and listeners for a gateway."""
        assert configuration.certificate is None or configuration.certificate.type == "acm"

        ec2_client = self.session.client("ec2", region_name=configuration.region)
        elb_client = self.session.client("elbv2", region_name=configuration.region)

        base_tags = {
            "owner": "dstack",
            "dstack_project": configuration.project_name,
            "dstack_name": configuration.gateway_name,
        }
        if settings.DSTACK_VERSION is not None:
            base_tags["dstack_version"] = settings.DSTACK_VERSION
        tags = merge_tags(
            base_tags=base_tags,
            backend_tags=self.config.tags,
            resource_tags=configuration.tags,
        )
        tags = aws_resources.filter_invalid_tags(tags)
        tags = aws_resources.make_tags(tags)

        vpc_id, subnets_ids = self._get_vpc_id_subnets_ids_or_error(
            ec2_client=ec2_client,
            config=self.config,
            region=configuration.region,
            allocate_public_ip=configuration.public_ip,
        )
        security_group_id = aws_resources.create_gateway_security_group(
            ec2_client=ec2_client,
            project_id=configuration.project_name,
            vpc_id=vpc_id,
        )
        lb_subnets_ids = self._get_gateway_lb_subnets_ids(
            ec2_client=ec2_client, region=configuration.region, subnets_ids=subnets_ids
        )
        if len(lb_subnets_ids) < 2:
            raise ComputeError(
                "Deploying a gateway with a load balancer requires at least two subnets"
                " in different AZs"
            )

        # Using short names as LB and target groups have length limit of 32.
        resources_name_prefix = generate_unique_short_backend_name()

        logger.debug("Creating ALB for gateway %s...", configuration.gateway_name)
        response = elb_client.create_load_balancer(
            Name=f"{resources_name_prefix}-lb",
            Subnets=lb_subnets_ids,
            SecurityGroups=[security_group_id],
            Scheme="internet-facing" if configuration.public_ip else "internal",
            Tags=tags,
            Type="application",
            IpAddressType="ipv4",
        )
        lb = response["LoadBalancers"][0]
        lb_arn = lb["LoadBalancerArn"]
        lb_dns_name = lb["DNSName"]
        logger.debug("Created ALB for gateway %s.", configuration.gateway_name)

        logger.debug("Creating Target Group for gateway %s...", configuration.gateway_name)
        response = elb_client.create_target_group(
            Name=f"{resources_name_prefix}-tg",
            Protocol="HTTP",
            Port=80,
            VpcId=vpc_id,
            TargetType="instance",
        )
        tg_arn = response["TargetGroups"][0]["TargetGroupArn"]
        logger.debug("Created Target Group for gateway %s", configuration.gateway_name)

        if configuration.certificate is not None:
            logger.debug(
                "Creating HTTPS ALB listener for gateway %s...", configuration.gateway_name
            )
            response = elb_client.create_listener(
                LoadBalancerArn=lb_arn,
                Protocol="HTTPS",
                Port=443,
                SslPolicy="ELBSecurityPolicy-2016-08",
                Certificates=[
                    {"CertificateArn": configuration.certificate.arn},
                ],
                DefaultActions=[
                    {
                        "Type": "forward",
                        "TargetGroupArn": tg_arn,
                    }
                ],
            )
            listener_arn = response["Listeners"][0]["ListenerArn"]
            logger.debug("Created HTTPS ALB listener for gateway %s", configuration.gateway_name)

            logger.debug(
                "Creating HTTP ALB listener for gateway %s...", configuration.gateway_name
            )
            response = elb_client.create_listener(
                LoadBalancerArn=lb_arn,
                Protocol="HTTP",
                Port=80,
                DefaultActions=[
                    {
                        "Type": "redirect",
                        "RedirectConfig": {
                            "Protocol": "HTTPS",
                            "Port": "443",
                            "StatusCode": "HTTP_301",
                        },
                    }
                ],
            )
            http_listener_arn = response["Listeners"][0]["ListenerArn"]
            logger.debug("Created HTTP ALB listener for gateway %s", configuration.gateway_name)
        else:
            logger.debug(
                "Creating HTTP ALB listener for gateway %s...", configuration.gateway_name
            )
            response = elb_client.create_listener(
                LoadBalancerArn=lb_arn,
                Protocol="HTTP",
                Port=80,
                DefaultActions=[
                    {
                        "Type": "forward",
                        "TargetGroupArn": tg_arn,
                    }
                ],
            )
            listener_arn = response["Listeners"][0]["ListenerArn"]
            http_listener_arn = None
            logger.debug("Created HTTP ALB listener for gateway %s", configuration.gateway_name)

        return GatewayLoadBalancerData(
            hostname=lb_dns_name,
            backend_data=AWSGatewayBackendData(
                lb_arn=lb_arn,
                tg_arn=tg_arn,
                listener_arn=listener_arn,
                http_listener_arn=http_listener_arn,
            ).model_dump_json(),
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
            backend_data=None,
        )

    def terminate_gateway_load_balancer(
        self,
        configuration: GatewayLoadBalancerConfiguration,
        backend_data: Optional[str],
    ) -> None:
        if backend_data is None:
            logger.error(
                "Failed to terminate load balancer for gateway %s: backend_data is None.",
                configuration.gateway_name,
            )
            return
        try:
            backend_data_parsed = validate_json_extra_ignore(AWSGatewayBackendData, backend_data)
        except ValidationError:
            logger.exception(
                "Failed to terminate load balancer for gateway %s: backend_data parsing error.",
                configuration.gateway_name,
            )
            return

        elb_client = self.session.client("elbv2", region_name=configuration.region)

        logger.debug("Deleting ALB resources for gateway %s...", configuration.gateway_name)
        if backend_data_parsed.http_listener_arn is not None:
            elb_client.delete_listener(ListenerArn=backend_data_parsed.http_listener_arn)
        elb_client.delete_listener(ListenerArn=backend_data_parsed.listener_arn)
        elb_client.delete_target_group(TargetGroupArn=backend_data_parsed.tg_arn)
        elb_client.delete_load_balancer(LoadBalancerArn=backend_data_parsed.lb_arn)
        logger.debug("Deleted ALB resources for gateway %s.", configuration.gateway_name)

    def register_gateway_replica_with_load_balancer(
        self,
        instance_id: str,
        configuration: GatewayLoadBalancerConfiguration,
        gateway_backend_data: Optional[str],
    ) -> None:
        if gateway_backend_data is None:
            raise ComputeError(
                f"Cannot register gateway {configuration.gateway_name} replica with load balancer:"
                " gateway_backend_data is None"
            )
        try:
            gateway_backend_data_parsed = validate_json_extra_ignore(
                AWSGatewayBackendData, gateway_backend_data
            )
        except ValidationError as e:
            raise ComputeError(
                f"Cannot register gateway {configuration.gateway_name} replica with load balancer:"
                " gateway_backend_data parsing error"
            ) from e

        elb_client = self.session.client("elbv2", region_name=configuration.region)
        logger.debug(
            "Registering gateway %s replica %s with ALB target group %s...",
            configuration.gateway_name,
            instance_id,
            gateway_backend_data_parsed.tg_arn,
        )
        elb_client.register_targets(
            TargetGroupArn=gateway_backend_data_parsed.tg_arn,
            Targets=[{"Id": instance_id, "Port": 80}],
        )
        logger.debug(
            "Registered gateway %s replica %s with ALB target group.",
            configuration.gateway_name,
            instance_id,
        )

    def deregister_gateway_replica_from_load_balancer(
        self,
        instance_id: str,
        configuration: GatewayLoadBalancerConfiguration,
        gateway_backend_data: Optional[str],
    ) -> None:
        if gateway_backend_data is None:
            raise ComputeError(
                f"Cannot deregister gateway {configuration.gateway_name} replica from load balancer:"
                " gateway_backend_data is None"
            )
        try:
            gateway_backend_data_parsed = validate_json_extra_ignore(
                AWSGatewayBackendData, gateway_backend_data
            )
        except ValidationError as e:
            raise ComputeError(
                f"Cannot deregister gateway {configuration.gateway_name} replica from load balancer:"
                " gateway_backend_data parsing error",
            ) from e

        elb_client = self.session.client("elbv2", region_name=configuration.region)
        logger.debug(
            "Deregistering gateway %s replica %s from ALB target group %s...",
            configuration.gateway_name,
            instance_id,
            gateway_backend_data_parsed.tg_arn,
        )
        elb_client.deregister_targets(
            TargetGroupArn=gateway_backend_data_parsed.tg_arn,
            Targets=[{"Id": instance_id, "Port": 80}],
        )
        logger.debug(
            "Deregistered gateway %s replica %s from ALB target group.",
            configuration.gateway_name,
            instance_id,
        )

    def register_volume(self, volume: Volume) -> VolumeProvisioningData:
        assert isinstance(volume.configuration, AWSVolumeConfiguration)
        ec2_client = self.session.client("ec2", region_name=volume.configuration.region)

        logger.debug("Requesting EBS volume %s", volume.configuration.volume_id)
        try:
            response = ec2_client.describe_volumes(VolumeIds=[volume.configuration.volume_id])
        except botocore.exceptions.ClientError as e:
            if e.response["Error"]["Code"] == "InvalidParameterValue":
                raise ComputeError(f"Bad volume id: {volume.configuration.volume_id}")
            else:
                raise e
        response_volumes = response["Volumes"]
        if len(response_volumes) == 0:
            raise ComputeError(f"Volume {volume.configuration.name} not found")
        logger.debug("Found EBS volume %s", volume.configuration.volume_id)

        response_volume = response_volumes[0]
        return VolumeProvisioningData(
            volume_id=response_volume["VolumeId"],
            size_gb=response_volume["Size"],
            availability_zone=response_volume["AvailabilityZone"],
            backend_data=AWSVolumeBackendData(
                volume_type=response_volume["VolumeType"],
                iops=response_volume["Iops"],
            ).model_dump_json(),
        )

    def create_volume(self, volume: Volume) -> VolumeProvisioningData:
        assert isinstance(volume.configuration, AWSVolumeConfiguration)
        ec2_client = self.session.client("ec2", region_name=volume.configuration.region)

        volume_name = generate_unique_volume_name(volume)
        base_tags = {
            "Name": volume_name,
            "owner": "dstack",
            "dstack_project": volume.project_name,
            "dstack_name": volume.name,
            "dstack_user": volume.user,
        }
        tags = merge_tags(
            base_tags=base_tags,
            backend_tags=self.config.tags,
            resource_tags=volume.configuration.tags,
        )
        tags = aws_resources.filter_invalid_tags(tags)

        zones = aws_resources.get_availability_zones(
            ec2_client=ec2_client, region=volume.configuration.region
        )
        if volume.configuration.availability_zone is not None:
            zones = [z for z in zones if z == volume.configuration.availability_zone]
        if len(zones) == 0:
            raise ComputeError(
                f"Failed to find availability zone in region {volume.configuration.region}"
            )
        zone = zones[0]
        volume_type = "gp3"

        logger.debug("Creating EBS volume %s", volume.configuration.name)
        response = ec2_client.create_volume(
            Size=volume.configuration.size_gb,
            AvailabilityZone=zone,
            VolumeType=volume_type,
            TagSpecifications=[
                {
                    "ResourceType": "volume",
                    "Tags": aws_resources.make_tags(tags),
                }
            ],
        )
        logger.debug("Created EBS volume %s", volume.configuration.name)

        size = response["Size"]
        iops = response["Iops"]
        return VolumeProvisioningData(
            backend=BackendType.AWS,
            volume_id=response["VolumeId"],
            size_gb=size,
            availability_zone=zone,
            price=_get_volume_price(size=size, iops=iops),
            backend_data=AWSVolumeBackendData(
                volume_type=response["VolumeType"],
                iops=iops,
            ).model_dump_json(),
        )

    def delete_volume(self, volume: Volume):
        assert isinstance(volume.configuration, AWSVolumeConfiguration)
        ec2_client = self.session.client("ec2", region_name=volume.configuration.region)

        logger.debug("Deleting EBS volume %s", volume.configuration.name)
        try:
            ec2_client.delete_volume(VolumeId=volume.volume_id)
        except botocore.exceptions.ClientError as e:
            if e.response["Error"]["Code"] == "InvalidVolume.NotFound":
                pass
            else:
                raise e
        logger.debug("Deleted EBS volume %s", volume.configuration.name)

    def attach_volume(
        self, volume: Volume, provisioning_data: JobProvisioningData
    ) -> VolumeAttachmentData:
        assert isinstance(volume.configuration, AWSVolumeConfiguration)
        ec2_client = self.session.client("ec2", region_name=volume.configuration.region)

        instance_id = provisioning_data.instance_id
        device_names = aws_resources.list_available_device_names(
            ec2_client=ec2_client, instance_id=instance_id
        )

        logger.debug("Attaching EBS volume %s to instance %s", volume.volume_id, instance_id)
        for device_name in device_names:
            try:
                ec2_client.attach_volume(
                    VolumeId=volume.volume_id, InstanceId=instance_id, Device=device_name
                )
                break
            except botocore.exceptions.ClientError as e:
                if e.response["Error"]["Code"] == "VolumeInUse":
                    raise ComputeError(f"Failed to attach volume in use: {volume.volume_id}")
                if e.response["Error"]["Code"] == "InvalidVolume.ZoneMismatch":
                    raise ComputeError("Volume zone is different from instance zone")
                if e.response["Error"]["Code"] == "InvalidVolume.NotFound":
                    raise ComputeError("Volume not found")
                if (
                    e.response["Error"]["Code"] == "InvalidParameterValue"
                    and f"Invalid value '{device_name}' for unixDevice"
                    in e.response["Error"]["Message"]
                ):
                    # device name is taken but list API hasn't returned it yet
                    continue
                raise e
        else:
            raise ComputeError(f"Failed to find available device name for volume {volume.name}")

        logger.debug("Attached EBS volume %s to instance %s", volume.volume_id, instance_id)
        return VolumeAttachmentData(device_name=device_name)

    def detach_volume(
        self, volume: Volume, provisioning_data: JobProvisioningData, force: bool = False
    ):
        assert isinstance(volume.configuration, AWSVolumeConfiguration)
        ec2_client = self.session.client("ec2", region_name=volume.configuration.region)

        instance_id = provisioning_data.instance_id
        logger.debug("Detaching EBS volume %s from instance %s", volume.volume_id, instance_id)
        attachment_data = get_or_error(volume.get_attachment_data_for_instance(instance_id))
        try:
            ec2_client.detach_volume(
                VolumeId=volume.volume_id,
                InstanceId=instance_id,
                Device=attachment_data.device_name,
                Force=force,
            )
        except botocore.exceptions.ClientError as e:
            if e.response["Error"]["Code"] == "IncorrectState":
                logger.info(
                    "Skipping EBS volume %s detach since it's already detached", volume.volume_id
                )
                return
            raise e
        logger.debug("Detached EBS volume %s from instance %s", volume.volume_id, instance_id)

    def is_volume_detached(self, volume: Volume, provisioning_data: JobProvisioningData) -> bool:
        assert isinstance(volume.configuration, AWSVolumeConfiguration)
        ec2_client = self.session.client("ec2", region_name=volume.configuration.region)

        instance_id = provisioning_data.instance_id
        logger.debug("Getting EBS volume %s status", volume.volume_id)
        response = ec2_client.describe_volumes(VolumeIds=[volume.volume_id])
        volumes_infos = response.get("Volumes")
        if len(volumes_infos) == 0:
            logger.debug(
                "Failed to check EBS volume %s status. Volume not found.", volume.volume_id
            )
            return True
        volume_info = volumes_infos[0]
        for attachment in volume_info["Attachments"]:
            if attachment["InstanceId"] != instance_id:
                continue
            if attachment["State"] != "detached":
                return False
            return True
        return True

    def _get_regions_to_quotas_key(
        self,
        session: boto3.Session,
        regions: List[str],
    ) -> tuple:
        return hashkey(tuple(regions))

    @cachedmethod(
        cache=lambda self: self._regions_to_quotas_cache.cache,
        key=_get_regions_to_quotas_key,
        lock=lambda self: self._regions_to_quotas_cache.lock,
    )
    def _get_regions_to_quotas(
        self,
        session: boto3.Session,
        regions: List[str],
    ) -> Dict[str, Dict[str, int]]:
        return _get_regions_to_quotas(session=session, regions=regions)

    def _get_regions_to_zones_key(
        self,
        session: boto3.Session,
        regions: List[str],
    ) -> tuple:
        return hashkey(tuple(regions))

    @cachedmethod(
        cache=lambda self: self._regions_to_zones_cache.cache,
        key=_get_regions_to_zones_key,
        lock=lambda self: self._regions_to_zones_cache.lock,
    )
    def _get_regions_to_zones(
        self,
        session: boto3.Session,
        regions: List[str],
    ) -> Dict[str, Dict[str, str]]:
        return _get_regions_to_zones(session=session, regions=regions)

    def _get_vpc_id_subnets_ids_or_error_cache_key(
        self,
        ec2_client: botocore.client.BaseClient,
        config: AWSConfig,
        region: str,
        allocate_public_ip: bool,
        availability_zones: Optional[List[str]] = None,
    ) -> tuple:
        return hashkey(
            region, allocate_public_ip, tuple(availability_zones) if availability_zones else None
        )

    @cachedmethod(
        cache=lambda self: self._vpc_id_subnets_ids_cache.cache,
        key=_get_vpc_id_subnets_ids_or_error_cache_key,
        lock=lambda self: self._vpc_id_subnets_ids_cache.lock,
    )
    def _get_vpc_id_subnets_ids_or_error(
        self,
        ec2_client: botocore.client.BaseClient,
        config: AWSConfig,
        region: str,
        allocate_public_ip: bool,
        availability_zones: Optional[List[str]] = None,
    ) -> Tuple[str, List[str]]:
        return get_vpc_id_subnets_ids_or_error(
            ec2_client=ec2_client,
            config=config,
            region=region,
            allocate_public_ip=allocate_public_ip,
            availability_zones=availability_zones,
        )

    @cachedmethod(
        cache=lambda self: self._maximum_efa_interfaces_cache.cache,
        key=_ec2client_cache_methodkey,
        lock=lambda self: self._maximum_efa_interfaces_cache.lock,
    )
    def _get_maximum_efa_interfaces(
        self,
        ec2_client: botocore.client.BaseClient,
        region: str,
        instance_type: str,
    ) -> int:
        return _get_maximum_efa_interfaces(
            ec2_client=ec2_client,
            instance_type=instance_type,
        )

    def _get_subnets_availability_zones_key(
        self,
        ec2_client: botocore.client.BaseClient,
        region: str,
        subnets_ids: List[str],
    ) -> tuple:
        return hashkey(region, tuple(subnets_ids))

    @cachedmethod(
        cache=lambda self: self._subnets_availability_zones_cache.cache,
        key=_get_subnets_availability_zones_key,
        lock=lambda self: self._subnets_availability_zones_cache.lock,
    )
    def _get_subnets_availability_zones(
        self,
        ec2_client: botocore.client.BaseClient,
        region: str,
        subnets_ids: List[str],
    ) -> Dict[str, str]:
        return aws_resources.get_subnets_availability_zones(
            ec2_client=ec2_client,
            subnets_ids=subnets_ids,
        )

    @cachedmethod(
        cache=lambda self: self._security_group_cache.cache,
        key=_ec2client_cache_methodkey,
        lock=lambda self: self._security_group_cache.lock,
    )
    def _create_security_group(
        self,
        ec2_client: botocore.client.BaseClient,
        region: str,
        project_id: str,
        vpc_id: Optional[str],
    ) -> str:
        return aws_resources.create_security_group(
            ec2_client=ec2_client,
            project_id=project_id,
            vpc_id=vpc_id,
        )

    def _get_image_id_and_username_cache_key(
        self,
        ec2_client: botocore.client.BaseClient,
        region: str,
        gpu_name: Optional[str],
        instance_type: str,
        image_config: Optional[AWSOSImageConfig] = None,
    ) -> tuple:
        return hashkey(
            region,
            gpu_name,
            instance_type,
            image_config.model_dump_json() if image_config else None,
        )

    @cachedmethod(
        cache=lambda self: self._image_id_and_username_cache.cache,
        key=_get_image_id_and_username_cache_key,
        lock=lambda self: self._image_id_and_username_cache.lock,
    )
    def _get_image_id_and_username(
        self,
        ec2_client: botocore.client.BaseClient,
        region: str,
        gpu_name: Optional[str],
        instance_type: str,
        image_config: Optional[AWSOSImageConfig] = None,
    ) -> tuple[str, str]:
        return aws_resources.get_image_id_and_username(
            ec2_client=ec2_client,
            gpu_name=gpu_name,
            instance_type=instance_type,
            image_config=image_config,
        )

    def _get_gateway_lb_subnets_ids(
        self,
        ec2_client: botocore.client.BaseClient,
        region: str,
        subnets_ids: List[str],
    ) -> List[str]:
        """
        Returns subnet IDs to be used for gateway Load Balancer among `subnets_ids`.
        Filters out subnets from the same AZ since Load Balancer requires all subnets to be in different AZ.
        """
        subnet_id_to_az_map = self._get_subnets_availability_zones(
            ec2_client=ec2_client,
            region=region,
            subnets_ids=subnets_ids,
        )
        az_to_subnet_id_map = {az: subnet_id for subnet_id, az in subnet_id_to_az_map.items()}
        return list(az_to_subnet_id_map.values())


def get_vpc_id_subnets_ids_or_error(
    ec2_client: botocore.client.BaseClient,
    config: AWSConfig,
    region: str,
    allocate_public_ip: bool,
    availability_zones: Optional[List[str]] = None,
) -> Tuple[str, List[str]]:
    if config.vpc_ids is not None:
        vpc_id = config.vpc_ids.get(region)
        if vpc_id is not None:
            vpc = aws_resources.get_vpc_by_vpc_id(ec2_client=ec2_client, vpc_id=vpc_id)
            if vpc is None:
                raise ComputeError(f"Failed to find VPC {vpc_id} in region {region}")
            subnets_ids = aws_resources.get_subnets_ids_for_vpc(
                ec2_client=ec2_client,
                vpc_id=vpc_id,
                allocate_public_ip=allocate_public_ip,
                availability_zones=availability_zones,
            )
            if len(subnets_ids) > 0:
                return vpc_id, subnets_ids
            if allocate_public_ip:
                raise ComputeError(f"Failed to find public subnets for VPC {vpc_id}")
            raise ComputeError(
                f"Failed to find private subnets for VPC {vpc_id} with outbound internet access. "
                "Ensure you've setup NAT Gateway, Transit Gateway, or other mechanism "
                "to provide outbound internet access from private subnets."
            )
        if not config.use_default_vpcs:
            raise ComputeError(f"No VPC ID configured for region {region}")

    return _get_vpc_id_subnets_ids_by_vpc_name_or_error(
        ec2_client=ec2_client,
        vpc_name=config.vpc_name,
        region=region,
        allocate_public_ip=allocate_public_ip,
        availability_zones=availability_zones,
    )


def _get_vpc_id_subnets_ids_by_vpc_name_or_error(
    ec2_client: botocore.client.BaseClient,
    vpc_name: Optional[str],
    region: str,
    allocate_public_ip: bool,
    availability_zones: Optional[List[str]] = None,
) -> Tuple[str, List[str]]:
    if vpc_name is not None:
        vpc_id = aws_resources.get_vpc_id_by_name(
            ec2_client=ec2_client,
            vpc_name=vpc_name,
        )
        if vpc_id is None:
            raise ComputeError(f"No VPC named {vpc_name} in region {region}")
    else:
        vpc_id = aws_resources.get_default_vpc_id(ec2_client=ec2_client)
        if vpc_id is None:
            raise ComputeError(f"No default VPC in region {region}")
    subnets_ids = aws_resources.get_subnets_ids_for_vpc(
        ec2_client=ec2_client,
        vpc_id=vpc_id,
        allocate_public_ip=allocate_public_ip,
        availability_zones=availability_zones,
    )
    if len(subnets_ids) > 0:
        return vpc_id, subnets_ids
    if vpc_name is not None:
        if allocate_public_ip:
            raise ComputeError(
                f"Failed to find public subnets for VPC {vpc_name} in region {region}"
            )
        raise ComputeError(
            f"Failed to find private subnets with NAT for VPC {vpc_name} in region {region}"
        )
    if allocate_public_ip:
        raise ComputeError(f"Failed to find public subnets for default VPC in region {region}")
    raise ComputeError(
        f"Failed to find private subnets with NAT for default VPC in region {region}"
    )


_ON_DEMAND_QUOTA_CODES = {
    "L-1216C47A": "Standard/OnDemand",
    "L-417A185B": "P/OnDemand",
    "L-DB2E81BA": "G/OnDemand",
}

# `GetServiceQuota` errors that say nothing about dstack: the quota stays unknown and
# the offer availability stays `UNKNOWN`. Any other error code is reported, since it
# may mean the request is malformed.
_EXPECTED_QUOTA_ERROR_CODES = {
    "408",  # request timed out
    "TooManyRequestsException",  # rate limits
    "AccessDeniedException",  # no servicequotas:GetServiceQuota permission
    "AuthFailure",  # invalid, expired, or deactivated credentials
    "InvalidClientTokenId",
    "RequestExpired",
    "UnrecognizedClientException",
}


def _get_regions_to_quotas(
    session: boto3.Session, regions: List[str]
) -> Dict[str, Dict[str, int]]:
    def get_region_quotas(region_name: str, client: botocore.client.BaseClient) -> Dict[str, int]:
        region_quotas = {}
        for quota_code, quota_class in _ON_DEMAND_QUOTA_CODES.items():
            try:
                resp = client.get_service_quota(ServiceCode="ec2", QuotaCode=quota_code)
                region_quotas[quota_class] = resp["Quota"]["Value"]
            except botocore.exceptions.ClientError as e:
                error_code = e.response.get("Error", {}).get("Code", "")
                if error_code in _EXPECTED_QUOTA_ERROR_CODES:
                    logger.warning(
                        "Failed to get quota %s in %s: %s",
                        quota_code,
                        region_name,
                        e,
                    )
                else:
                    logger.exception("Failed to get quota %s in %s", quota_code, region_name)
        return region_quotas

    regions_to_quotas = {}
    with ThreadPoolExecutor(max_workers=12) as executor:
        future_to_region = {}
        for region in regions:
            future = executor.submit(
                get_region_quotas, region, session.client("service-quotas", region_name=region)
            )
            future_to_region[future] = region
        for future in as_completed(future_to_region):
            regions_to_quotas[future_to_region[future]] = future.result()
    return regions_to_quotas


def _has_quota(quotas: Dict[str, int], instance_name: str) -> Optional[bool]:
    quota = quotas.get("Standard/OnDemand")
    if instance_name.startswith("p"):
        quota = quotas.get("P/OnDemand")
    if instance_name.startswith("g"):
        quota = quotas.get("G/OnDemand")
    if quota is None:
        return None
    return quota > 0


def _get_spot_price_time(period: SpotInstancePeriod) -> datetime:
    """
    Returns the time whose spot price AWS charges the instance at the start of `period`.
    """
    hour_start = period.start.replace(minute=0, second=0, microsecond=0)
    return max(hour_start, period.started_at)


def _get_zone_spot_price_history(
    ec2_client: botocore.client.BaseClient,
    availability_zone: str,
    periods: list[SpotInstancePeriod],
) -> list[Optional[list[SpotPrice]]]:
    try:
        spot_prices = aws_resources.get_spot_price_history(
            ec2_client=ec2_client,
            availability_zone=availability_zone,
            instance_types={period.provisioning_data.instance_type.name for period in periods},
            start_time=min(_get_spot_price_time(period) for period in periods),
            end_time=max(period.end for period in periods),
        )
    except (botocore.exceptions.ClientError, botocore.exceptions.BotoCoreError) as e:
        logger.warning("Failed to get spot prices in %s: %s", availability_zone, e)
        return [None for _ in periods]
    return [
        _get_instance_spot_prices(
            period, spot_prices.get(period.provisioning_data.instance_type.name, [])
        )
        for period in periods
    ]


def _get_instance_spot_prices(
    period: SpotInstancePeriod, spot_prices: list[SpotPrice]
) -> Optional[list[SpotPrice]]:
    """
    Returns the prices AWS charged the instance in `period`, or `None` if `spot_prices`
    lack the price at its start. `spot_prices` are the spot prices of its instance type
    in its availability zone, ordered by `timestamp`.

    AWS charges the instance's time within each UTC hour at the spot price in effect
    at the beginning of that time: the start of the hour, or the instance's start
    in its first hour. A spot price that changes within an hour applies from the next hour.
    """
    spot_price_time = _get_spot_price_time(period)
    if (
        len(spot_prices) == 0 or spot_prices[0].timestamp > spot_price_time
    ) and spot_price_time >= get_current_datetime() - SPOT_PRICE_HISTORY_PERIOD:
        # Not expected: AWS returns the price in effect at the start time of a request
        logger.warning(
            "AWS returned no spot price of %s in %s in effect at %s",
            period.provisioning_data.instance_type.name,
            period.provisioning_data.availability_zone,
            spot_price_time,
        )
        return None
    instance_spot_prices: list[SpotPrice] = []
    spot_price: Optional[SpotPrice] = None
    next_spot_price = 0
    timestamp = period.start
    while timestamp < period.end:
        while (
            next_spot_price < len(spot_prices)
            and spot_prices[next_spot_price].timestamp <= spot_price_time
        ):
            spot_price = spot_prices[next_spot_price]
            next_spot_price += 1
        if spot_price is not None and (
            len(instance_spot_prices) == 0 or instance_spot_prices[-1].price != spot_price.price
        ):
            instance_spot_prices.append(SpotPrice(timestamp=timestamp, price=spot_price.price))
        # The next hour, at the price in effect at its start
        timestamp = timestamp.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        spot_price_time = timestamp
    return instance_spot_prices


def _get_zone_prices(
    offer: InstanceOffer, zone_ids_to_names: Dict[str, str]
) -> Optional[Dict[str, float]]:
    """
    Returns the offer's spot price in each of the account's zones, by zone name,
    or `None` if the catalog has no prices per zone for the offer.
    The catalog has them by zone ID, since zone names differ between accounts.
    """
    zone_id_prices = offer.backend_data.get("zone_prices")
    if not offer.instance.resources.spot or zone_id_prices is None:
        return None
    # In the order of `zone_ids_to_names`, so that offers of one region list their zones
    # in one order.
    return {
        zone_name: zone_id_prices[zone_id]
        for zone_id, zone_name in zone_ids_to_names.items()
        if zone_id in zone_id_prices
    }


def _restrict_offer_zones_to_max_price(
    offer: InstanceOfferWithAvailability, max_price: float
) -> Optional[InstanceOfferWithAvailability]:
    """
    Returns the offer with only the zones whose spot price is within `max_price`,
    so that the instance is never provisioned in a zone that costs more.
    """
    zone_prices = offer.availability_zone_prices
    if zone_prices is None or max(zone_prices.values()) <= max_price:
        return offer
    zone_prices = {zone: price for zone, price in zone_prices.items() if price <= max_price}
    if len(zone_prices) == 0:
        return None
    offer = offer.model_copy()
    offer.availability_zones = list(zone_prices)
    offer.availability_zone_prices = zone_prices
    return offer


def _get_regions_to_zones(session: boto3.Session, regions: List[str]) -> Dict[str, Dict[str, str]]:
    """
    Returns zone names by zone ID for each region.
    """
    regions_to_zones = {}
    with ThreadPoolExecutor(max_workers=12) as executor:
        future_to_region = {}
        for region in regions:
            future = executor.submit(
                aws_resources.get_availability_zones_by_id,
                session.client("ec2", region_name=region),
                region,
            )
            future_to_region[future] = region
        for future in as_completed(future_to_region):
            regions_to_zones[future_to_region[future]] = future.result()
    return regions_to_zones


def _supported_instances(
    offer: InstanceOffer, experimental_instance_types: Container[str]
) -> bool:
    if offer.instance.name in experimental_instance_types:
        return True
    for family in [
        "m7i.",
        "c7i.",
        "r7i.",
        "t3.",
        "t2.small",
        "p6-b300.",
        "p6-b200.",
        "p5.",
        "p5e.",
        "p5en.",
        "p4d.",
        "p4de.",
        "g7.",
        "g7e.",
        "g6.",
        "g6e.",
        "gr6.",
        "g5.",
        "g4dn.",
    ]:
        if offer.instance.name.startswith(family):
            return True
    return False


def _offer_supports_placement_group(offer: InstanceOffer, placement_group: PlacementGroup) -> bool:
    if placement_group.configuration.placement_strategy != PlacementStrategy.CLUSTER:
        return True
    for family in ["t3.", "t2."]:
        if offer.instance.name.startswith(family):
            return False
    return True


def _get_maximum_efa_interfaces(ec2_client: botocore.client.BaseClient, instance_type: str) -> int:
    try:
        response = ec2_client.describe_instance_types(
            InstanceTypes=[instance_type],
            Filters=[{"Name": "network-info.efa-supported", "Values": ["true"]}],
        )
    except botocore.exceptions.ClientError as e:
        if e.response.get("Error", {}).get("Code") == "InvalidInstanceType":
            # "The following supplied instance types do not exist: [<instance_type>]"
            return 0
        raise
    instance_types = response["InstanceTypes"]
    if not instance_types:
        return 0
    return instance_types[0]["NetworkInfo"]["EfaInfo"]["MaximumEfaInterfaces"]


def _get_instance_ip(instance: Any, public_ip: bool) -> str:
    if public_ip:
        return instance.public_ip_address
    return instance.private_ip_address


def _get_volume_price(size: int, iops: int) -> float:
    # https://aws.amazon.com/ebs/pricing/
    return size * 0.08 + (iops - 3000) * 0.005


def _parse_instance_backend_data(backend_data: Optional[str]) -> "AWSInstanceBackendData":
    if backend_data is None:
        return AWSInstanceBackendData()
    try:
        return validate_json_extra_ignore(AWSInstanceBackendData, backend_data)
    except ValidationError:
        logger.exception("Failed to parse AWS instance backend_data; treating as empty")
        return AWSInstanceBackendData()


def _list_resource_groups(
    ec2_client: botocore.client.BaseClient, region: str
) -> List[ListedResourceGroup]:
    """
    Lists instances and Elastic IPs tagged with `provider_ref`.
    An Elastic IP is grouped with its instance by the `dstack_instance` tag.
    Elastic IPs whose instance is gone form groups of their own.
    Instances in `shutting-down` are not listed since their termination is in progress
    and terminating an instance releases its Elastic IPs.
    """
    # Elastic IPs are listed before instances. An Elastic IP is allocated after its instance
    # is launched, so the instance of a listed Elastic IP is listed too unless it's gone.
    try:
        addresses = aws_resources.list_addresses_with_tag_key(ec2_client, PROVIDER_REF_TAG_KEY)
    except botocore.exceptions.ClientError as e:
        if e.response["Error"]["Code"] != "UnauthorizedOperation":
            raise
        # Elastic IP permissions are optional. They are only needed for multi-EFA instances
        # with public IPs, so without them there are no Elastic IPs to clean up.
        logger.debug("Skipping Elastic IPs in %s: not authorized to list them", region)
        addresses = []
    instances = aws_resources.list_instances_with_tag_key(ec2_client, PROVIDER_REF_TAG_KEY)

    addresses_by_instance_id: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    instance_ids = {instance["InstanceId"] for instance in instances}
    resource_groups = []
    for address in addresses:
        instance_id = aws_resources.get_tag_value(address.get("Tags", []), "dstack_instance")
        if instance_id is not None and instance_id in instance_ids:
            addresses_by_instance_id[instance_id].append(address)
            continue
        # EIP without an instance
        provider_ref = _get_resource_provider_ref(address, address["AllocationId"])
        if provider_ref is None:
            continue
        resource_groups.append(
            ListedResourceGroup(
                backend=BackendType.AWS,
                owner_type=OwnerType.INSTANCE,
                provider_ref=provider_ref,
                primary_id=None,
                region=region,
                created_at=None,
                description=_get_address_description(address),
                backend_data=AWSResourceGroupBackendData(
                    eip_allocation_ids=[address["AllocationId"]]
                ).model_dump_json(),
            )
        )
    for instance in instances:
        provider_ref = _get_resource_provider_ref(instance, instance["InstanceId"])
        if provider_ref is None:
            continue
        instance_addresses = addresses_by_instance_id[instance["InstanceId"]]
        description = (
            f"instance {instance['InstanceId']} ({instance['InstanceType']},"
            f" {instance['State']['Name']})"
        )
        for address in instance_addresses:
            description += f", {_get_address_description(address)}"
        resource_groups.append(
            ListedResourceGroup(
                backend=BackendType.AWS,
                owner_type=OwnerType.INSTANCE,
                provider_ref=provider_ref,
                primary_id=instance["InstanceId"],
                region=region,
                created_at=instance["LaunchTime"],
                description=description,
                backend_data=AWSResourceGroupBackendData(
                    instance_id=instance["InstanceId"],
                    eip_allocation_ids=[a["AllocationId"] for a in instance_addresses],
                ).model_dump_json(),
            )
        )
    return resource_groups


def _get_resource_provider_ref(resource: Dict[str, Any], resource_id: str) -> Optional[str]:
    provider_ref = aws_resources.get_tag_value(resource.get("Tags", []), PROVIDER_REF_TAG_KEY)
    if provider_ref is None:
        return None
    if not is_valid_provider_ref(provider_ref):
        logger.warning(
            "Skipping AWS resource %s with invalid %s tag value %r",
            resource_id,
            PROVIDER_REF_TAG_KEY,
            provider_ref,
        )
        return None
    return provider_ref


def _get_address_description(address: Dict[str, Any]) -> str:
    return f"Elastic IP {address['AllocationId']} ({address.get('PublicIp')})"
