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
from dstack._internal.core.models.instances import InstanceOffer
from dstack._internal.core.models.resources import ResourcesSpec
from dstack._internal.core.models.runs import JobProvisioningData, Requirements
from dstack._internal.server.testing.common import (
    get_instance_configuration,
    get_instance_offer_with_availability,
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

    def _get_offers(
        self, compute: AWSCompute, max_price: Optional[float], reservation: Optional[str] = None
    ):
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
                    Requirements(
                        resources=ResourcesSpec(), max_price=max_price, reservation=reservation
                    ),
                    full_offers=False,
                    unallocated_resources=False,
                )
            )

    def test_spot_offer_has_all_zones_without_max_price(self, compute: AWSCompute):
        spot_offer, on_demand_offer = self._get_offers(compute, max_price=None)

        assert spot_offer.price == 1.0
        assert spot_offer.availability_zones == ["us-east-1a", "us-east-1b", "us-east-1c"]
        assert on_demand_offer.price == 1.5

    def test_spot_offer_has_only_zones_within_max_price(self, compute: AWSCompute):
        spot_offer, on_demand_offer = self._get_offers(compute, max_price=2.5)

        assert spot_offer.price == 1.0
        assert spot_offer.availability_zones == ["us-east-1b", "us-east-1c"]
        assert spot_offer.availability_zone_prices == {"us-east-1b": 1.0, "us-east-1c": 2.0}
        assert on_demand_offer.availability_zones == ["us-east-1a", "us-east-1b", "us-east-1c"]
        # The cached offer is not changed
        spot_offer, _ = self._get_offers(compute, max_price=None)
        assert spot_offer.availability_zones == ["us-east-1a", "us-east-1b", "us-east-1c"]

    def test_excludes_spot_offer_with_no_zone_within_max_price(self, compute: AWSCompute):
        offers = self._get_offers(compute, max_price=0.5)

        assert offers == []

    def test_returns_only_on_demand_offer_with_reservation(self, compute: AWSCompute):
        with patch(
            "dstack._internal.core.backends.aws.resources.get_reservation",
            return_value={"InstanceType": "instance"},
        ):
            offers = self._get_offers(compute, max_price=None, reservation="cr-1")

        assert [(o.instance.resources.spot, o.price) for o in offers] == [(False, 1.5)]
        assert offers[0].availability_zones == ["us-east-1a", "us-east-1b", "us-east-1c"]
        assert offers[0].availability_zone_prices is None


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
        reservation: Optional[str] = None,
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
        self.subnets_tried: list[str] = []

        def get_vpc_id_subnets_ids(availability_zones=None, **kwargs):
            subnets_ids = [
                subnet_id
                for subnet_id, zone in self.VPC_SUBNETS.items()
                if availability_zones is None or zone in availability_zones
            ]
            if len(subnets_ids) == 0:
                raise ComputeError("Failed to find public subnets")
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
            instance_config = get_instance_configuration()
            instance_config.reservation = reservation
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

    def test_reports_no_capacity_for_offer_without_zone_prices(self, compute: AWSCompute):
        with pytest.raises(NoCapacityError) as exc_info:
            self._create_instance(compute, zones=["us-east-1a", "us-east-1c"], price=2.0)

        assert type(exc_info.value) is NoCapacityError
        assert self.subnets_tried == ["subnet-a", "subnet-c"]

    def test_tries_only_reservation_zone_of_on_demand_offer(self, compute: AWSCompute):
        with patch(
            "dstack._internal.core.backends.aws.resources.get_reservation",
            return_value={"AvailabilityZone": "us-east-1b", "Tenancy": "default"},
        ):
            jpd = self._create_instance(
                compute,
                zones=["us-east-1a", "us-east-1b"],
                price=5.0,
                zones_with_capacity=("us-east-1a", "us-east-1b"),
                reservation="cr-1",
            )

        assert self.subnets_tried == ["subnet-b"]
        assert jpd.availability_zone == "us-east-1b"
        assert jpd.price == 5.0

    def test_reports_no_capacity_for_on_demand_offer_with_reservation(self, compute: AWSCompute):
        with (
            patch(
                "dstack._internal.core.backends.aws.resources.get_reservation",
                return_value={"AvailabilityZone": "us-east-1b", "Tenancy": "default"},
            ),
            pytest.raises(NoCapacityError) as exc_info,
        ):
            self._create_instance(
                compute, zones=["us-east-1a", "us-east-1b"], price=5.0, reservation="cr-1"
            )

        assert type(exc_info.value) is NoCapacityError
        assert self.subnets_tried == ["subnet-b"]

    @pytest.mark.parametrize("zone_prices", [None, {"us-east-1d": 1.0}])
    def test_error_if_vpc_has_no_subnets_in_zones_of_offer(
        self, compute: AWSCompute, zone_prices: Optional[dict[str, float]]
    ):
        with pytest.raises(ComputeError, match="Failed to find public subnets"):
            self._create_instance(
                compute, zones=["us-east-1d"], price=1.0, zone_prices=zone_prices
            )
