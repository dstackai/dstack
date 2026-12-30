import json
from datetime import datetime, timezone
from typing import Iterator, Optional, cast
from unittest.mock import Mock, patch

import boto3
import botocore.exceptions
import pytest
from botocore.stub import Stubber

from dstack._internal.core.backends.aws.compute import AWSCompute
from dstack._internal.core.backends.aws.models import AWSAccessKeyCreds, AWSConfig
from dstack._internal.core.backends.aws.resources import allocate_and_associate_eip
from dstack._internal.core.errors import ComputeError, NoCapacityAtPriceError, NoCapacityError
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.backends.orphans import ListedResourceGroup, OwnerType
from dstack._internal.core.models.backends.spot_prices import (
    SpotInstancePeriod,
    SpotPrice,
    SpotPriceHistory,
)
from dstack._internal.core.models.instances import InstanceOffer
from dstack._internal.core.models.resources import ResourcesSpec
from dstack._internal.core.models.runs import JobProvisioningData, Requirements
from dstack._internal.core.models.volumes import (
    Volume,
    VolumeAttachment,
    VolumeAttachmentData,
    VolumeInstance,
)
from dstack._internal.server.testing.common import (
    get_instance_configuration,
    get_instance_offer_with_availability,
    get_job_provisioning_data,
    get_volume,
    get_volume_configuration,
)

REGION = "us-east-1"
PROVIDER_REF = "abc123def456"
LAUNCH_TIME = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
PROVIDER_REF_FILTER = {"Name": "tag-key", "Values": ["dstack_provider_ref"]}


@pytest.fixture
def ec2_client() -> Iterator[Stubber]:
    client = boto3.client(
        "ec2",
        region_name=REGION,
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )
    with Stubber(client) as stubber:
        yield stubber
        stubber.assert_no_pending_responses()


@pytest.fixture
def compute(ec2_client: Stubber) -> AWSCompute:
    compute = AWSCompute(
        AWSConfig(
            creds=AWSAccessKeyCreds(access_key="test", secret_key="test"),
            regions=[REGION],
        )
    )
    compute.session = Mock()
    compute.session.client.return_value = ec2_client.client
    return compute


def _get_instance(instance_id: str, provider_ref: str = PROVIDER_REF) -> dict:
    return {
        "InstanceId": instance_id,
        "InstanceType": "p5.48xlarge",
        "LaunchTime": LAUNCH_TIME,
        "State": {"Code": 16, "Name": "running"},
        "Tags": [
            {"Key": "owner", "Value": "dstack"},
            {"Key": "dstack_provider_ref", "Value": provider_ref},
        ],
    }


def _get_address(allocation_id: str, instance_id: str) -> dict:
    return {
        "AllocationId": allocation_id,
        "PublicIp": "203.0.113.10",
        "Tags": [
            {"Key": "dstack_instance", "Value": instance_id},
            {"Key": "dstack_provider_ref", "Value": PROVIDER_REF},
        ],
    }


def _add_list_responses(ec2_client: Stubber, instances: list[dict], addresses: list[dict]):
    ec2_client.add_response(
        "describe_addresses",
        {"Addresses": addresses},
        {"Filters": [PROVIDER_REF_FILTER]},
    )
    ec2_client.add_response(
        "describe_instances",
        {"Reservations": [{"Instances": instances}]},
        {
            "Filters": [
                PROVIDER_REF_FILTER,
                {
                    "Name": "instance-state-name",
                    "Values": ["pending", "running", "stopping", "stopped"],
                },
            ]
        },
    )


def _get_resource_group(eip_allocation_ids: list[str]) -> ListedResourceGroup:
    return ListedResourceGroup(
        backend=BackendType.AWS,
        owner_type=OwnerType.INSTANCE,
        provider_ref=PROVIDER_REF,
        primary_id="i-1",
        region=REGION,
        created_at=LAUNCH_TIME,
        description="instance i-1",
        backend_data=json.dumps({"instance_id": "i-1", "eip_allocation_ids": eip_allocation_ids}),
    )


class TestListResourceGroups:
    def test_groups_elastic_ip_with_its_instance(self, compute: AWSCompute, ec2_client: Stubber):
        _add_list_responses(
            ec2_client,
            instances=[_get_instance("i-1")],
            addresses=[_get_address("eipalloc-1", "i-1")],
        )
        groups = compute.list_resource_groups().resource_groups
        assert len(groups) == 1
        group = groups[0]
        assert group.backend == BackendType.AWS
        assert group.owner_type == OwnerType.INSTANCE
        assert group.provider_ref == PROVIDER_REF
        assert group.primary_id == "i-1"
        assert group.region == REGION
        assert group.created_at == LAUNCH_TIME
        assert "eipalloc-1" in group.description
        assert json.loads(group.backend_data or "") == {
            "instance_id": "i-1",
            "eip_allocation_ids": ["eipalloc-1"],
        }

    def test_lists_elastic_ip_of_gone_instance_as_separate_group(
        self, compute: AWSCompute, ec2_client: Stubber
    ):
        _add_list_responses(
            ec2_client, instances=[], addresses=[_get_address("eipalloc-1", "i-gone")]
        )
        groups = compute.list_resource_groups().resource_groups
        assert len(groups) == 1
        group = groups[0]
        assert group.provider_ref == PROVIDER_REF
        assert group.primary_id is None
        assert group.created_at is None
        assert json.loads(group.backend_data or "") == {
            "instance_id": None,
            "eip_allocation_ids": ["eipalloc-1"],
        }

    def test_skips_resources_with_invalid_provider_ref(
        self, compute: AWSCompute, ec2_client: Stubber
    ):
        _add_list_responses(
            ec2_client, instances=[_get_instance("i-1", provider_ref="Invalid-Ref")], addresses=[]
        )
        assert compute.list_resource_groups().resource_groups == []

    def test_lists_instances_without_elastic_ip_permissions(
        self, compute: AWSCompute, ec2_client: Stubber
    ):
        ec2_client.add_client_error(
            "describe_addresses", service_error_code="UnauthorizedOperation"
        )
        ec2_client.add_response(
            "describe_instances",
            {"Reservations": [{"Instances": [_get_instance("i-1")]}]},
        )
        groups = compute.list_resource_groups().resource_groups
        assert [g.primary_id for g in groups] == ["i-1"]

    def test_reports_failed_region_and_lists_other_regions(self, ec2_client: Stubber):
        other_ec2_client = boto3.client(
            "ec2",
            region_name="eu-west-1",
            aws_access_key_id="test",
            aws_secret_access_key="test",
        )
        compute = AWSCompute(
            AWSConfig(
                creds=AWSAccessKeyCreds(access_key="test", secret_key="test"),
                regions=[REGION, "eu-west-1"],
            )
        )
        compute.session = Mock()
        compute.session.client.side_effect = lambda service, region_name: {
            REGION: ec2_client.client,
            "eu-west-1": other_ec2_client,
        }[region_name]
        _add_list_responses(ec2_client, instances=[_get_instance("i-1")], addresses=[])
        with Stubber(other_ec2_client) as other_stubber:
            other_stubber.add_client_error(
                "describe_addresses", service_error_code="RequestLimitExceeded"
            )
            listing = compute.list_resource_groups()
        assert [g.primary_id for g in listing.resource_groups] == ["i-1"]
        assert [(f.backend, f.region) for f in listing.failures] == [
            (BackendType.AWS, "eu-west-1")
        ]

    def test_raises_if_all_regions_fail(self, compute: AWSCompute, ec2_client: Stubber):
        ec2_client.add_client_error(
            "describe_addresses", service_error_code="RequestLimitExceeded"
        )
        with pytest.raises(ComputeError):
            compute.list_resource_groups()


class TestDeleteResourceGroup:
    def test_terminates_instance_and_releases_elastic_ip(
        self, compute: AWSCompute, ec2_client: Stubber
    ):
        group = _get_resource_group(eip_allocation_ids=["eipalloc-1"])
        ec2_client.add_response(
            "terminate_instances", {"TerminatingInstances": []}, {"InstanceIds": ["i-1"]}
        )
        ec2_client.add_response(
            "describe_addresses",
            {"Addresses": [{"AllocationId": "eipalloc-1", "AssociationId": "eipassoc-1"}]},
            {"AllocationIds": ["eipalloc-1"]},
        )
        ec2_client.add_response("disassociate_address", {}, {"AssociationId": "eipassoc-1"})
        ec2_client.add_response("release_address", {}, {"AllocationId": "eipalloc-1"})
        compute.delete_resource_group(group)

    def test_tolerates_already_terminated_instance(self, compute: AWSCompute, ec2_client: Stubber):
        group = _get_resource_group(eip_allocation_ids=[])
        ec2_client.add_client_error(
            "terminate_instances",
            service_error_code="InvalidInstanceID.NotFound",
            expected_params={"InstanceIds": ["i-1"]},
        )
        compute.delete_resource_group(group)

    def test_raises_compute_error_on_api_error(self, compute: AWSCompute, ec2_client: Stubber):
        ec2_client.add_client_error(
            "terminate_instances", service_error_code="UnauthorizedOperation"
        )
        with pytest.raises(ComputeError):
            compute.delete_resource_group(_get_resource_group(eip_allocation_ids=[]))


class TestAllocateAndAssociateEip:
    def test_tags_elastic_ip_with_provider_ref(self, ec2_client: Stubber):
        instance = Mock(
            instance_id="i-1",
            network_interfaces_attribute=[
                {"NetworkInterfaceId": "eni-1", "Attachment": {"DeviceIndex": 0}}
            ],
        )
        ec2_client.add_response(
            "allocate_address",
            {"AllocationId": "eipalloc-1", "PublicIp": "203.0.113.10"},
            {
                "Domain": "vpc",
                "TagSpecifications": [
                    {
                        "ResourceType": "elastic-ip",
                        "Tags": [
                            {"Key": "owner", "Value": "dstack"},
                            {"Key": "dstack_instance", "Value": "i-1"},
                            {"Key": "dstack_project", "Value": "main"},
                            {"Key": "dstack_provider_ref", "Value": PROVIDER_REF},
                        ],
                    }
                ],
            },
        )
        ec2_client.add_response(
            "associate_address",
            {"AssociationId": "eipassoc-1"},
            {
                "AllocationId": "eipalloc-1",
                "NetworkInterfaceId": "eni-1",
                "AllowReassociation": False,
            },
        )
        assert allocate_and_associate_eip(
            ec2_client=ec2_client.client,
            instance=instance,
            project_name="main",
            provider_ref=PROVIDER_REF,
            backend_tags=None,
        ) == ("203.0.113.10", "eipalloc-1")


def _get_catalog_offer(price: float, spot: bool, backend_data: dict) -> InstanceOffer:
    offer = get_instance_offer_with_availability(
        backend=BackendType.AWS, region=REGION, price=price, spot=spot
    )
    return InstanceOffer(
        backend=offer.backend,
        instance=offer.instance,
        region=offer.region,
        price=offer.price,
        backend_data=backend_data,
    )


class TestGetAllOffersWithAvailability:
    def _get_offers(self, compute: AWSCompute, catalog_offers: list[InstanceOffer]):
        with (
            patch(
                "dstack._internal.core.backends.aws.compute.get_catalog_offers",
                return_value=catalog_offers,
            ),
            patch.object(compute, "_get_regions_to_quotas", return_value={REGION: {}}),
            patch.object(
                compute,
                "_get_regions_to_zones",
                # The account has no access to use1-az2.
                return_value={REGION: {"use1-az1": "us-east-1a", "use1-az4": "us-east-1b"}},
            ),
        ):
            return compute.get_all_offers_with_availability(unallocated_resources=False)

    def test_spot_offer_has_price_of_each_zone_of_the_account(self, compute: AWSCompute):
        zone_prices = {"use1-az4": 2.0, "use1-az2": 1.0, "use1-az1": 3.0}
        offers = self._get_offers(
            compute,
            [
                _get_catalog_offer(
                    price=1.0, spot=True, backend_data={"zone_prices": zone_prices, "key": "v"}
                ),
                _get_catalog_offer(price=1.5, spot=False, backend_data={}),
            ],
        )

        assert [o.price for o in offers] == [1.5, 2.0]
        on_demand_offer, spot_offer = offers
        # In the order of the account's zones, as the zones of the on-demand offer
        assert spot_offer.availability_zones == ["us-east-1a", "us-east-1b"]
        assert spot_offer.availability_zone_prices == {"us-east-1a": 3.0, "us-east-1b": 2.0}
        assert spot_offer.backend_data == {"zone_prices": zone_prices, "key": "v"}
        assert on_demand_offer.availability_zones == ["us-east-1a", "us-east-1b"]
        assert on_demand_offer.availability_zone_prices is None

    def test_spot_offer_has_catalog_price_if_catalog_has_no_zone_prices(self, compute: AWSCompute):
        offers = self._get_offers(
            compute, [_get_catalog_offer(price=1.0, spot=True, backend_data={})]
        )

        assert len(offers) == 1
        assert offers[0].price == 1.0
        assert offers[0].availability_zones == ["us-east-1a", "us-east-1b"]
        assert offers[0].availability_zone_prices is None

    def test_excludes_spot_offer_with_no_zone_of_the_account(self, compute: AWSCompute):
        offers = self._get_offers(
            compute,
            [
                _get_catalog_offer(
                    price=1.0, spot=True, backend_data={"zone_prices": {"use1-az2": 1.0}}
                )
            ],
        )

        assert offers == []


class TestGetOffers:
    ZONE_PRICES = {"use1-az1": 3.0, "use1-az4": 1.0, "use1-az6": 2.0}

    def _get_offers(self, compute: AWSCompute, max_price: Optional[float]):
        catalog_offers = [
            _get_catalog_offer(
                price=1.0, spot=True, backend_data={"zone_prices": self.ZONE_PRICES}
            ),
            _get_catalog_offer(price=1.5, spot=False, backend_data={}),
        ]
        zones = {"use1-az1": "us-east-1a", "use1-az4": "us-east-1b", "use1-az6": "us-east-1c"}
        with (
            patch(
                "dstack._internal.core.backends.aws.compute.get_catalog_offers",
                return_value=catalog_offers,
            ),
            patch.object(compute, "_get_regions_to_quotas", return_value={REGION: {}}),
            patch.object(compute, "_get_regions_to_zones", return_value={REGION: zones}),
        ):
            return list(
                compute.get_offers(
                    Requirements(resources=ResourcesSpec(), max_price=max_price),
                    full_offers=False,
                    unallocated_resources=False,
                )
            )

    def test_spot_offer_has_only_zones_within_max_price(self, compute: AWSCompute):
        spot_offer, on_demand_offer = self._get_offers(compute, max_price=2.5)

        assert spot_offer.price == 1.0
        assert spot_offer.availability_zones == ["us-east-1b", "us-east-1c"]
        assert spot_offer.availability_zone_prices == {"us-east-1b": 1.0, "us-east-1c": 2.0}
        assert on_demand_offer.availability_zones == ["us-east-1a", "us-east-1b", "us-east-1c"]
        # The cached offer is not changed
        spot_offer, _ = self._get_offers(compute, max_price=None)
        assert spot_offer.availability_zones == ["us-east-1a", "us-east-1b", "us-east-1c"]


def _no_capacity_error() -> botocore.exceptions.ClientError:
    return botocore.exceptions.ClientError(
        {"Error": {"Code": "InsufficientInstanceCapacity", "Message": "No capacity"}},
        "RunInstances",
    )


class TestCreateInstance:
    # The VPC has no subnet in us-east-1d
    VPC_SUBNETS = {"subnet-a": "us-east-1a", "subnet-b": "us-east-1b", "subnet-c": "us-east-1c"}
    ZONE_PRICES = {"us-east-1a": 2.0, "us-east-1b": 1.0, "us-east-1c": 2.0, "us-east-1d": 3.0}

    def _create_instance(
        self,
        compute: AWSCompute,
        zones: list[str],
        price: float,
        zone_prices: Optional[dict[str, float]] = None,
        zones_with_capacity: tuple[str, ...] = (),
        max_price: Optional[float] = None,
    ) -> JobProvisioningData:
        """
        Calls `create_instance()` for an offer and returns the provisioning data.
        `self.subnets_tried` gets the subnets the instance launch was tried in.
        """
        offer = get_instance_offer_with_availability(
            backend=BackendType.AWS,
            region=REGION,
            availability_zones=zones,
            price=price,
            spot=zone_prices is not None,
        )
        offer.availability_zone_prices = zone_prices
        instance_config = get_instance_configuration()
        instance_config.max_price = max_price
        self.subnets_tried: list[str] = []

        def get_vpc_id_subnets_ids(availability_zones=None, **kwargs):
            subnets_ids = [
                subnet_id
                for subnet_id, zone in self.VPC_SUBNETS.items()
                if availability_zones is None or zone in availability_zones
            ]
            return "vpc-1", subnets_ids

        def create_instances(**kwargs):
            subnet_id = kwargs["NetworkInterfaces"][0]["SubnetId"]
            self.subnets_tried.append(subnet_id)
            if self.VPC_SUBNETS[subnet_id] not in zones_with_capacity:
                raise _no_capacity_error()
            return [Mock(instance_id="i-1", capacity_reservation_id=None)]

        cast(
            Mock, compute.session
        ).resource.return_value.create_instances.side_effect = create_instances
        with (
            patch.object(compute, "_get_maximum_efa_interfaces", return_value=0),
            patch(
                "dstack._internal.core.backends.aws.compute.get_vpc_id_subnets_ids_or_error",
                side_effect=get_vpc_id_subnets_ids,
            ),
            patch.object(
                compute,
                "_get_subnets_availability_zones",
                side_effect=lambda subnets_ids, **kwargs: {
                    subnet_id: self.VPC_SUBNETS[subnet_id] for subnet_id in subnets_ids
                },
            ),
            patch.object(compute, "_get_image_id_and_username", return_value=("ami-1", "ubuntu")),
            patch.object(compute, "_create_security_group", return_value="sg-1"),
            # The EC2 client is a stubbed real client: see the `compute` fixture
            patch.object(
                cast(Mock, compute.session).client.return_value, "cancel_spot_instance_requests"
            ),
        ):
            return compute.create_instance(offer, instance_config, None)

    def test_tries_only_zones_that_cost_offer_price(self, compute: AWSCompute):
        jpd = self._create_instance(
            compute,
            zones=list(self.ZONE_PRICES),
            price=2.0,
            zone_prices=self.ZONE_PRICES,
            zones_with_capacity=("us-east-1b", "us-east-1c"),
        )

        assert self.subnets_tried == ["subnet-a", "subnet-c"]
        assert jpd.availability_zone == "us-east-1c"
        assert jpd.price == 2.0

    @pytest.mark.parametrize("spot", [True, False])
    def test_limits_price_of_spot_instance_to_max_price(self, compute: AWSCompute, spot: bool):
        jpd = self._create_instance(
            compute,
            zones=["us-east-1b"],
            price=1.0,
            zone_prices={"us-east-1b": 1.0} if spot else None,
            zones_with_capacity=("us-east-1b",),
            max_price=1.5,
        )

        create_instances = cast(Mock, compute.session).resource.return_value.create_instances
        launch_request = create_instances.call_args.kwargs
        if spot:
            assert launch_request["InstanceMarketOptions"]["SpotOptions"]["MaxPrice"] == "1.500000"
            assert jpd.max_price == 1.5
        else:
            assert "InstanceMarketOptions" not in launch_request
            assert jpd.max_price is None

    def test_reports_next_price_if_no_capacity_at_offer_price(self, compute: AWSCompute):
        with pytest.raises(NoCapacityAtPriceError) as exc_info:
            self._create_instance(
                compute,
                zones=list(self.ZONE_PRICES),
                price=1.0,
                zone_prices=self.ZONE_PRICES,
                zones_with_capacity=("us-east-1a", "us-east-1c"),
            )

        assert exc_info.value.price == 2.0
        assert self.subnets_tried == ["subnet-b"]

    def test_reports_no_capacity_if_no_higher_price_is_left(self, compute: AWSCompute):
        # us-east-1d costs more, but the VPC has no subnet there
        with pytest.raises(NoCapacityError) as exc_info:
            self._create_instance(
                compute, zones=list(self.ZONE_PRICES), price=2.0, zone_prices=self.ZONE_PRICES
            )

        assert type(exc_info.value) is NoCapacityError
        assert self.subnets_tried == ["subnet-a", "subnet-c"]

    def test_reports_next_price_without_trying_if_no_zone_costs_offer_price(
        self, compute: AWSCompute
    ):
        # E.g. the offer is restricted to zones other than its cheapest one
        with pytest.raises(NoCapacityAtPriceError) as exc_info:
            self._create_instance(
                compute,
                zones=["us-east-1a", "us-east-1c"],
                price=1.0,
                zone_prices=self.ZONE_PRICES,
                zones_with_capacity=("us-east-1a", "us-east-1b", "us-east-1c"),
            )

        assert exc_info.value.price == 2.0
        assert self.subnets_tried == []

    def test_tries_all_zones_of_offer_without_zone_prices(self, compute: AWSCompute):
        jpd = self._create_instance(
            compute,
            zones=["us-east-1a", "us-east-1c", "us-east-1d"],
            price=2.0,
            zones_with_capacity=("us-east-1c",),
        )

        assert self.subnets_tried == ["subnet-a", "subnet-c"]
        assert jpd.availability_zone == "us-east-1c"
        assert jpd.price == 2.0


def _get_spot_instance_period(
    started_at: datetime,
    start: datetime,
    end: datetime,
    instance_id: str = "i-1",
    availability_zone: str = "us-east-1a",
    instance_type: str = "g6e.2xlarge",
) -> SpotInstancePeriod:
    provisioning_data = get_job_provisioning_data(
        region=REGION, availability_zone=availability_zone, spot=True
    )
    provisioning_data.instance_id = instance_id
    provisioning_data.instance_type.name = instance_type
    return SpotInstancePeriod(
        provisioning_data=provisioning_data, started_at=started_at, start=start, end=end
    )


def _get_spot_price_item(instance_type: str, timestamp: datetime, price: str) -> dict:
    return {"InstanceType": instance_type, "Timestamp": timestamp, "SpotPrice": price}


def _dt(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 1, hour, minute, tzinfo=timezone.utc)


class TestGetSpotPriceHistory:
    def test_charges_each_hour_at_the_price_in_effect_at_its_beginning(
        self, compute: AWSCompute, ec2_client: Stubber
    ):
        ec2_client.add_response(
            "describe_spot_price_history",
            {
                "SpotPriceHistory": [
                    # AWS returns the newest first
                    _get_spot_price_item("g6e.2xlarge", _dt(12), "1.2400"),
                    # Changes within an hour, so never applies
                    _get_spot_price_item("g6e.2xlarge", _dt(11, 30), "1.3000"),
                    _get_spot_price_item("g6e.2xlarge", _dt(10, 30), "1.2500"),
                    _get_spot_price_item("g6e.2xlarge", _dt(9), "1.2000"),
                ]
            },
            {
                "AvailabilityZone": "us-east-1a",
                "InstanceTypes": ["g6e.2xlarge"],
                "ProductDescriptions": ["Linux/UNIX"],
                "StartTime": _dt(10),
                "EndTime": _dt(14),
            },
        )
        period = _get_spot_instance_period(started_at=_dt(10, 40), start=_dt(10, 20), end=_dt(14))
        assert compute.get_spot_price_history([period]) == [
            SpotPriceHistory(
                instance_id="i-1",
                prices=[
                    # The price in effect at the instance's start, for its first hour
                    SpotPrice(timestamp=_dt(10, 20), price=1.25),
                    SpotPrice(timestamp=_dt(11), price=1.25),
                    SpotPrice(timestamp=_dt(12), price=1.24),
                    SpotPrice(timestamp=_dt(13), price=1.24),
                ],
            )
        ]

    def test_requests_each_availability_zone_once_and_leaves_out_a_failed_one(
        self, compute: AWSCompute, ec2_client: Stubber
    ):
        ec2_client.add_response(
            "describe_spot_price_history",
            {
                "SpotPriceHistory": [
                    _get_spot_price_item("g6e.2xlarge", _dt(9), "1.2000"),
                    _get_spot_price_item("g7e.2xlarge", _dt(9), "2.5000"),
                ]
            },
            {
                "AvailabilityZone": "us-east-1a",
                "InstanceTypes": ["g6e.2xlarge", "g7e.2xlarge"],
                "ProductDescriptions": ["Linux/UNIX"],
                "StartTime": _dt(12),
                "EndTime": _dt(14),
            },
        )
        ec2_client.add_client_error("describe_spot_price_history", "RequestLimitExceeded")
        periods = [
            _get_spot_instance_period(started_at=_dt(10), start=_dt(13), end=_dt(14)),
            _get_spot_instance_period(
                started_at=_dt(10),
                start=_dt(13),
                end=_dt(14),
                instance_id="i-2",
                availability_zone="us-east-1b",
            ),
            _get_spot_instance_period(
                started_at=_dt(10),
                start=_dt(12, 30),
                end=_dt(13),
                instance_id="i-3",
                instance_type="g7e.2xlarge",
            ),
        ]
        assert compute.get_spot_price_history(periods) == [
            SpotPriceHistory(instance_id="i-1", prices=[SpotPrice(timestamp=_dt(13), price=1.2)]),
            SpotPriceHistory(
                instance_id="i-3", prices=[SpotPrice(timestamp=_dt(12, 30), price=2.5)]
            ),
        ]

    def test_returns_the_prices_aws_still_has(self, compute: AWSCompute, ec2_client: Stubber):
        ec2_client.add_response(
            "describe_spot_price_history",
            {"SpotPriceHistory": [_get_spot_price_item("g6e.2xlarge", _dt(12), "1.2400")]},
        )
        period = _get_spot_instance_period(started_at=_dt(10), start=_dt(10), end=_dt(13))
        assert compute.get_spot_price_history([period]) == [
            SpotPriceHistory(instance_id="i-1", prices=[SpotPrice(timestamp=_dt(12), price=1.24)])
        ]


class TestIsVolumeDetached:
    def test_true_if_volume_does_not_exist(self, compute: AWSCompute, ec2_client: Stubber):
        ec2_client.add_client_error("describe_volumes", "InvalidVolume.NotFound")
        assert compute.is_volume_detached(
            volume=get_volume(
                volume_id="vol-1", configuration=get_volume_configuration(region=REGION)
            ),
            provisioning_data=get_job_provisioning_data(),
        )


class TestDetachVolume:
    @pytest.fixture
    def volume(self) -> Volume:
        return get_volume(
            volume_id="vol-1",
            configuration=get_volume_configuration(region=REGION),
            attachments=[
                VolumeAttachment(
                    instance=VolumeInstance(
                        name="instance", instance_num=0, instance_id="instance_id"
                    ),
                    attachment_data=VolumeAttachmentData(device_name="/dev/sdf"),
                )
            ],
        )

    @pytest.mark.parametrize(
        ("state", "expected_force"),
        [
            ("attached", False),
            ("detached", False),
            (None, False),
            ("attaching", True),
            ("detaching", True),
            ("busy", True),
        ],
    )
    def test_forces_only_if_volume_is_stuck(
        self,
        compute: AWSCompute,
        ec2_client: Stubber,
        volume: Volume,
        state: Optional[str],
        expected_force: bool,
    ):
        attachments = [{"InstanceId": "other_instance_id", "State": "attached"}]
        if state is not None:
            attachments.append({"InstanceId": "instance_id", "State": state})
        ec2_client.add_response("describe_volumes", {"Volumes": [{"Attachments": attachments}]})
        ec2_client.add_response(
            "detach_volume",
            {},
            {
                "VolumeId": "vol-1",
                "InstanceId": "instance_id",
                "Device": "/dev/sdf",
                "Force": expected_force,
            },
        )
        compute.detach_volume(volume, get_job_provisioning_data(), force=True)

    def test_sends_nothing_if_state_is_unknown(
        self, compute: AWSCompute, ec2_client: Stubber, volume: Volume
    ):
        ec2_client.add_client_error("describe_volumes", "RequestLimitExceeded")
        with pytest.raises(botocore.exceptions.ClientError, match="DescribeVolumes"):
            compute.detach_volume(volume, get_job_provisioning_data(), force=True)
