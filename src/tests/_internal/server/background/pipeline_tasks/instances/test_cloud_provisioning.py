from collections.abc import Container
from typing import Optional, cast
from unittest.mock import Mock, patch

import gpuhunt
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.errors import (
    NoCapacityAtPriceError,
    NoCapacityError,
    ProvisioningError,
    SkipOffer,
)
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.fleets import FleetNodesSpec, InstanceGroupPlacement
from dstack._internal.core.models.instances import (
    Gpu,
    InstanceAvailability,
    InstanceOffer,
    InstanceOfferWithAvailability,
    InstanceStatus,
    InstanceTerminationReason,
    InstanceType,
    Resources,
)
from dstack._internal.core.models.placement import PlacementGroup, PlacementGroupProvisioningData
from dstack._internal.core.models.runs import JobProvisioningData
from dstack._internal.server.background.pipeline_tasks.instances import InstanceWorker
from dstack._internal.server.models import FleetModel, InstanceModel, PlacementGroupModel
from dstack._internal.server.services.instances import get_instance_provisioning_data
from dstack._internal.server.testing.common import (
    ComputeMockSpec,
    create_fleet,
    create_instance,
    create_placement_group,
    create_project,
    get_fleet_configuration,
    get_fleet_spec,
    get_instance_configuration,
    get_instance_offer_with_availability,
    get_job_provisioning_data,
    get_placement_group_provisioning_data,
    mock_lease,
)
from tests._internal.server.background.pipeline_tasks.instances.helpers import (
    instance_to_pipeline_item,
    lock_instance,
    process_instance,
)


async def _set_current_master_instance(
    session: AsyncSession, fleet: FleetModel, instance: InstanceModel
) -> None:
    fleet.current_master_instance_id = None if instance is None else instance.id
    await session.commit()


def _get_backend_mock_with_prices(
    next_prices: dict[tuple[str, float], float],
    with_capacity: Container[tuple[str, float]] = (),
    skipped_regions: Container[str] = (),
) -> Mock:
    """
    Returns a backend with two offers, us-west-2 for $1 and us-east-1 for $2, that has capacity
    only for the offers `with_capacity`, given as (region, price). For the others,
    `create_instance()` raises `NoCapacityAtPriceError` with the offer's next price
    from `next_prices`, or `NoCapacityError` if it has none.
    """

    def create_instance(instance_offer, instance_config, placement_group):
        if instance_offer.region in skipped_regions:
            raise SkipOffer("region is skipped")
        key = (instance_offer.region, instance_offer.price)
        if key in with_capacity:
            return get_job_provisioning_data(
                backend=instance_offer.backend,
                region=instance_offer.region,
                price=instance_offer.price,
            )
        if key in next_prices:
            raise NoCapacityAtPriceError(next_prices[key])
        raise NoCapacityError()

    backend_mock = Mock()
    backend_mock.TYPE = BackendType.AWS
    backend_mock.compute.return_value = Mock(spec=ComputeMockSpec)
    backend_mock.compute.return_value.get_offers.return_value = [
        get_instance_offer_with_availability(
            backend=BackendType.AWS,
            region="us-west-2",
            price=1.0,
            availability_zones=["us-west-2a", "us-west-2b"],
        ),
        get_instance_offer_with_availability(
            backend=BackendType.AWS,
            region="us-east-1",
            price=2.0,
            availability_zones=["us-east-1a"],
        ),
    ]
    backend_mock.compute.return_value.create_instance.side_effect = create_instance
    return backend_mock


def _get_attempts(backend_mock: Mock) -> list[tuple[str, float]]:
    """
    Returns the region and the price of the offer in every `create_instance()` call.
    """
    calls = backend_mock.compute.return_value.create_instance.call_args_list
    return [(c.args[0].region, c.args[0].price) for c in calls]


@pytest.mark.asyncio
@pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
class TestCloudProvisioning:
    @pytest.mark.parametrize(
        ["cpus", "gpus", "requested_blocks", "expected_blocks"],
        [
            pytest.param(32, 8, 1, 1, id="gpu-instance-no-blocks"),
            pytest.param(32, 8, 2, 2, id="gpu-instance-four-gpu-per-block"),
            pytest.param(32, 8, 4, 4, id="gpu-instance-two-gpus-per-block"),
            pytest.param(32, 8, None, 8, id="gpu-instance-auto-max-gpu"),
            pytest.param(4, 8, None, 4, id="gpu-instance-auto-max-cpu"),
            pytest.param(8, 8, None, 8, id="gpu-instance-auto-max-cpu-and-gpu"),
            pytest.param(32, 0, 1, 1, id="cpu-instance-no-blocks"),
            pytest.param(32, 0, 2, 2, id="cpu-instance-four-cpu-per-block"),
            pytest.param(32, 0, 4, 4, id="cpu-instance-two-cpus-per-block"),
            pytest.param(32, 0, None, 32, id="cpu-instance-auto-max-cpu"),
        ],
    )
    async def test_creates_instance(
        self,
        test_db,
        session: AsyncSession,
        worker: InstanceWorker,
        cpus: int,
        gpus: int,
        requested_blocks: Optional[int],
        expected_blocks: int,
    ):
        project = await create_project(session=session)
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.PENDING,
            total_blocks=requested_blocks,
            busy_blocks=0,
        )
        backend_mock = Mock()
        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease([backend_mock]),
        ):
            backend_mock.TYPE = BackendType.AWS
            gpu = Gpu(name="T4", memory_mib=16384, vendor=gpuhunt.AcceleratorVendor.NVIDIA)
            offer = InstanceOfferWithAvailability(
                backend=BackendType.AWS,
                instance=InstanceType(
                    name="instance",
                    resources=Resources(
                        cpus=cpus,
                        memory_mib=131072,
                        spot=False,
                        gpus=[gpu] * gpus,
                    ),
                ),
                region="us",
                price=1.0,
                availability=InstanceAvailability.AVAILABLE,
                total_blocks=expected_blocks,
            )
            backend_mock.compute.return_value = Mock(spec=ComputeMockSpec)
            backend_mock.compute.return_value.get_offers.return_value = [offer]
            backend_mock.compute.return_value.create_instance.return_value = JobProvisioningData(
                backend=offer.backend,
                instance_type=offer.instance,
                instance_id="instance_id",
                hostname="1.1.1.1",
                internal_ip=None,
                region=offer.region,
                price=offer.price,
                username="ubuntu",
                ssh_port=22,
                ssh_proxy=None,
                dockerized=True,
                backend_data=None,
            )

            await process_instance(session, worker, instance)

        await session.refresh(instance)
        assert instance.status == InstanceStatus.PROVISIONING
        assert instance.total_blocks == expected_blocks
        assert instance.busy_blocks == 0

    @pytest.mark.parametrize("err", [RuntimeError("Unexpected"), ProvisioningError("Expected")])
    async def test_tries_second_offer_if_first_fails(
        self,
        test_db,
        session: AsyncSession,
        worker: InstanceWorker,
        err: Exception,
    ):
        project = await create_project(session=session)
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.PENDING,
        )
        aws_mock = Mock()
        aws_mock.TYPE = BackendType.AWS
        offer = get_instance_offer_with_availability(backend=BackendType.AWS, price=1.0)
        aws_mock.compute.return_value = Mock(spec=ComputeMockSpec)
        aws_mock.compute.return_value.get_offers.return_value = [offer]
        aws_mock.compute.return_value.create_instance.side_effect = err
        gcp_mock = Mock()
        gcp_mock.TYPE = BackendType.GCP
        offer = get_instance_offer_with_availability(backend=BackendType.GCP, price=2.0)
        gcp_mock.compute.return_value = Mock(spec=ComputeMockSpec)
        gcp_mock.compute.return_value.get_offers.return_value = [offer]
        gcp_mock.compute.return_value.create_instance.return_value = get_job_provisioning_data(
            backend=offer.backend,
            region=offer.region,
            price=offer.price,
        )
        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease([aws_mock, gcp_mock]),
        ):
            await process_instance(session, worker, instance)

        await session.refresh(instance)
        assert instance.status == InstanceStatus.PROVISIONING
        aws_mock.compute.return_value.create_instance.assert_called_once()
        assert instance.backend == BackendType.GCP

    @pytest.mark.parametrize("err", [RuntimeError("Unexpected"), ProvisioningError("Expected")])
    async def test_fails_if_all_offers_fail(
        self,
        test_db,
        session: AsyncSession,
        worker: InstanceWorker,
        err: Exception,
    ):
        project = await create_project(session=session)
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.PENDING,
        )
        aws_mock = Mock()
        aws_mock.TYPE = BackendType.AWS
        offer = get_instance_offer_with_availability(backend=BackendType.AWS, price=1.0)
        aws_mock.compute.return_value = Mock(spec=ComputeMockSpec)
        aws_mock.compute.return_value.get_offers.return_value = [offer]
        aws_mock.compute.return_value.create_instance.side_effect = err
        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease([aws_mock]),
        ):
            await process_instance(session, worker, instance)

        await session.refresh(instance)
        assert instance.status == InstanceStatus.TERMINATED
        assert instance.termination_reason == InstanceTerminationReason.NO_OFFERS

    @pytest.mark.parametrize(
        ["max_offers_tried", "expected_attempts"],
        [
            pytest.param(
                25,
                [("us-west-2", 1.0), ("us-east-1", 2.0), ("us-west-2", 4.0)],
                id="all-offers",
            ),
            # The us-west-2 offer counts once and is tried at both its prices.
            pytest.param(1, [("us-west-2", 1.0), ("us-west-2", 4.0)], id="attempt-limit"),
        ],
    )
    async def test_tries_offer_again_at_next_price_once_no_cheaper_offer_is_left(
        self,
        test_db,
        session: AsyncSession,
        worker: InstanceWorker,
        max_offers_tried: int,
        expected_attempts: list[tuple[str, float]],
    ):
        project = await create_project(session=session)
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.PENDING,
        )
        backend_mock = _get_backend_mock_with_prices(
            next_prices={("us-west-2", 1.0): 4.0}, with_capacity=[("us-west-2", 4.0)]
        )
        with (
            patch(
                "dstack._internal.server.services.backends.cache.lease_project_backends",
                mock_lease([backend_mock]),
            ),
            patch("dstack._internal.server.settings.MAX_OFFERS_TRIED", max_offers_tried),
        ):
            await process_instance(session, worker, instance)

        await session.refresh(instance)
        assert _get_attempts(backend_mock) == expected_attempts
        assert instance.status == InstanceStatus.PROVISIONING
        assert instance.price == 4.0
        jpd = get_instance_provisioning_data(instance)
        assert jpd is not None
        assert jpd.price == 4.0

    async def test_skipped_offer_does_not_count_against_attempt_limit(
        self,
        test_db,
        session: AsyncSession,
        worker: InstanceWorker,
    ):
        project = await create_project(session=session)
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.PENDING,
        )
        backend_mock = _get_backend_mock_with_prices(
            next_prices={}, with_capacity=[("us-east-1", 2.0)], skipped_regions=["us-west-2"]
        )
        with (
            patch(
                "dstack._internal.server.services.backends.cache.lease_project_backends",
                mock_lease([backend_mock]),
            ),
            patch("dstack._internal.server.settings.MAX_OFFERS_TRIED", 1),
        ):
            await process_instance(session, worker, instance)

        await session.refresh(instance)
        assert _get_attempts(backend_mock) == [("us-west-2", 1.0), ("us-east-1", 2.0)]
        assert instance.status == InstanceStatus.PROVISIONING
        assert instance.price == 2.0

    async def test_fails_if_next_price_is_not_above_offer_price(
        self,
        test_db,
        session: AsyncSession,
        worker: InstanceWorker,
    ):
        project = await create_project(session=session)
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.PENDING,
        )
        backend_mock = _get_backend_mock_with_prices(
            next_prices={("us-west-2", 1.0): 1.0, ("us-east-1", 2.0): 1.5}
        )
        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease([backend_mock]),
        ):
            await process_instance(session, worker, instance)

        await session.refresh(instance)
        assert _get_attempts(backend_mock) == [("us-west-2", 1.0), ("us-east-1", 2.0)]
        assert instance.status == InstanceStatus.TERMINATED
        assert instance.termination_reason == InstanceTerminationReason.NO_OFFERS

    async def test_fails_if_no_offers(
        self,
        test_db,
        session: AsyncSession,
        worker: InstanceWorker,
    ):
        project = await create_project(session=session)
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.PENDING,
        )
        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease([]),
        ):
            await process_instance(session, worker, instance)

        await session.refresh(instance)
        assert instance.status == InstanceStatus.TERMINATED
        assert instance.termination_reason == InstanceTerminationReason.NO_OFFERS

    async def test_waits_when_fleet_has_no_current_master(
        self,
        test_db,
        session: AsyncSession,
        worker: InstanceWorker,
    ):
        project = await create_project(session=session)
        fleet = await create_fleet(
            session,
            project,
            spec=get_fleet_spec(
                conf=get_fleet_configuration(
                    placement=InstanceGroupPlacement.CLUSTER,
                    nodes=FleetNodesSpec(min=2, target=2, max=2),
                )
            ),
        )
        instance = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            status=InstanceStatus.PENDING,
            offer=None,
            job_provisioning_data=None,
            instance_num=0,
        )

        backend_mock = Mock()
        backend_mock.TYPE = BackendType.AWS
        backend_mock.compute.return_value = Mock(spec=ComputeMockSpec)
        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease([backend_mock]),
        ):
            await process_instance(session, worker, instance)

        await session.refresh(instance)
        await session.refresh(fleet)
        assert instance.status == InstanceStatus.PENDING
        assert backend_mock.compute.return_value.create_instance.call_count == 0
        assert fleet.skip_min_processing_interval
        cast(Mock, worker._pipeline_hinter.hint_fetch).assert_called_with(FleetModel.__name__)

    async def test_waits_for_current_master_to_determine_cluster_placement(
        self,
        test_db,
        session: AsyncSession,
        worker: InstanceWorker,
    ):
        project = await create_project(session=session)
        fleet = await create_fleet(
            session,
            project,
            spec=get_fleet_spec(
                conf=get_fleet_configuration(
                    placement=InstanceGroupPlacement.CLUSTER,
                    nodes=FleetNodesSpec(min=2, target=2, max=2),
                )
            ),
        )
        master_instance = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            status=InstanceStatus.PENDING,
            offer=None,
            job_provisioning_data=None,
            instance_num=0,
        )
        sibling_instance = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            status=InstanceStatus.PENDING,
            offer=None,
            job_provisioning_data=None,
            instance_num=1,
        )
        await _set_current_master_instance(session, fleet, master_instance)

        backend_mock = Mock()
        backend_mock.TYPE = BackendType.AWS
        backend_mock.compute.return_value = Mock(spec=ComputeMockSpec)
        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease([backend_mock]),
        ):
            await process_instance(session, worker, sibling_instance)

        await session.refresh(master_instance)
        await session.refresh(sibling_instance)
        await session.refresh(fleet)
        assert master_instance.status == InstanceStatus.PENDING
        assert sibling_instance.status == InstanceStatus.PENDING
        assert backend_mock.compute.return_value.create_instance.call_count == 0
        # Only the master's provisioning can unblock the sibling, not the fleet pipeline.
        assert not fleet.skip_min_processing_interval

    async def test_waits_for_fleet_to_replace_terminating_master(
        self,
        test_db,
        session: AsyncSession,
        worker: InstanceWorker,
    ):
        project = await create_project(session=session)
        fleet = await create_fleet(
            session,
            project,
            spec=get_fleet_spec(
                conf=get_fleet_configuration(
                    placement=InstanceGroupPlacement.CLUSTER,
                    nodes=FleetNodesSpec(min=2, target=2, max=2),
                )
            ),
        )
        master_instance = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            status=InstanceStatus.TERMINATING,
            instance_num=0,
        )
        sibling_instance = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            status=InstanceStatus.PENDING,
            offer=None,
            job_provisioning_data=None,
            instance_num=1,
        )
        await _set_current_master_instance(session, fleet, master_instance)

        backend_mock = Mock()
        backend_mock.TYPE = BackendType.AWS
        backend_mock.compute.return_value = Mock(spec=ComputeMockSpec)
        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease([backend_mock]),
        ):
            await process_instance(session, worker, sibling_instance)

        await session.refresh(sibling_instance)
        await session.refresh(fleet)
        assert sibling_instance.status == InstanceStatus.PENDING
        assert backend_mock.compute.return_value.create_instance.call_count == 0
        assert fleet.skip_min_processing_interval
        cast(Mock, worker._pipeline_hinter.hint_fetch).assert_called_with(FleetModel.__name__)

    async def test_failed_master_does_not_provision_stale_sibling_until_fleet_reassigns_it(
        self,
        test_db,
        session: AsyncSession,
        worker: InstanceWorker,
    ):
        project = await create_project(session=session)
        fleet = await create_fleet(
            session,
            project,
            spec=get_fleet_spec(
                conf=get_fleet_configuration(
                    placement=InstanceGroupPlacement.CLUSTER,
                    nodes=FleetNodesSpec(min=2, target=2, max=2),
                )
            ),
        )
        master_instance = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            status=InstanceStatus.PENDING,
            offer=None,
            job_provisioning_data=None,
            instance_num=0,
        )
        sibling_instance = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            status=InstanceStatus.PENDING,
            offer=None,
            job_provisioning_data=None,
            instance_num=1,
        )
        await _set_current_master_instance(session, fleet, master_instance)

        lock_instance(master_instance)
        lock_instance(sibling_instance)
        await session.commit()
        master_item = instance_to_pipeline_item(master_instance)
        sibling_item = instance_to_pipeline_item(sibling_instance)

        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease([]),
        ):
            await worker.process(master_item)

        await session.refresh(master_instance)
        await session.refresh(sibling_instance)
        assert master_instance.status == InstanceStatus.TERMINATED
        assert master_instance.termination_reason == InstanceTerminationReason.NO_OFFERS
        assert sibling_instance.status == InstanceStatus.PENDING

        gcp_mock = Mock()
        gcp_mock.TYPE = BackendType.GCP
        gcp_mock.compute.return_value = Mock(spec=ComputeMockSpec)
        gcp_mock.compute.return_value.get_offers.return_value = [
            get_instance_offer_with_availability(backend=BackendType.GCP, region="us-central1")
        ]
        gcp_mock.compute.return_value.create_instance.return_value = get_job_provisioning_data(
            backend=BackendType.GCP,
            region="us-central1",
        )
        aws_mock = Mock()
        aws_mock.TYPE = BackendType.AWS
        aws_mock.compute.return_value = Mock(spec=ComputeMockSpec)
        aws_mock.compute.return_value.get_offers.return_value = [
            get_instance_offer_with_availability(backend=BackendType.AWS, region="us-east-1")
        ]
        aws_mock.compute.return_value.create_placement_group.return_value = (
            get_placement_group_provisioning_data()
        )
        aws_mock.compute.return_value.create_instance.return_value = get_job_provisioning_data(
            backend=BackendType.AWS,
            region="us-east-1",
        )

        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease([gcp_mock, aws_mock]),
        ):
            await worker.process(sibling_item)

        await session.refresh(sibling_instance)
        await session.refresh(fleet)
        assert sibling_instance.status == InstanceStatus.PENDING
        assert fleet.skip_min_processing_interval
        assert gcp_mock.compute.return_value.get_offers.call_count == 0
        assert gcp_mock.compute.return_value.create_instance.call_count == 0
        assert aws_mock.compute.return_value.create_instance.call_count == 0

        await _set_current_master_instance(session, fleet, sibling_instance)
        promoted_backend_mock = Mock()
        promoted_backend_mock.TYPE = BackendType.AWS
        promoted_backend_mock.compute.return_value = Mock(spec=ComputeMockSpec)
        promoted_backend_mock.compute.return_value.get_offers.return_value = [
            get_instance_offer_with_availability(backend=BackendType.AWS, region="us-east-1")
        ]
        promoted_backend_mock.compute.return_value.create_placement_group.return_value = (
            get_placement_group_provisioning_data()
        )
        promoted_backend_mock.compute.return_value.create_instance.return_value = (
            get_job_provisioning_data(
                backend=BackendType.AWS,
                region="us-east-1",
            )
        )
        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease([promoted_backend_mock]),
        ):
            await process_instance(session, worker, sibling_instance)

        await session.refresh(sibling_instance)
        assert sibling_instance.status == InstanceStatus.PROVISIONING
        assert sibling_instance.backend == BackendType.AWS
        assert sibling_instance.region == "us-east-1"
        assert promoted_backend_mock.compute.return_value.create_instance.call_count == 1

    async def test_follows_current_master_backend_and_region_constraints(
        self,
        test_db,
        session: AsyncSession,
        worker: InstanceWorker,
    ):
        project = await create_project(session=session)
        fleet = await create_fleet(
            session,
            project,
            spec=get_fleet_spec(
                conf=get_fleet_configuration(
                    placement=InstanceGroupPlacement.CLUSTER,
                    nodes=FleetNodesSpec(min=2, target=2, max=2),
                )
            ),
        )
        master_instance = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            status=InstanceStatus.IDLE,
            job_provisioning_data=get_job_provisioning_data(
                backend=BackendType.AWS,
                region="us-east-1",
            ),
            instance_num=0,
        )
        sibling_instance = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            status=InstanceStatus.PENDING,
            offer=None,
            job_provisioning_data=None,
            instance_num=1,
        )
        await _set_current_master_instance(session, fleet, master_instance)

        gcp_mock = Mock()
        gcp_mock.TYPE = BackendType.GCP
        gcp_mock.compute.return_value = Mock(spec=ComputeMockSpec)
        gcp_mock.compute.return_value.get_offers.return_value = [
            get_instance_offer_with_availability(backend=BackendType.GCP, region="us-central1")
        ]
        gcp_mock.compute.return_value.create_instance.return_value = get_job_provisioning_data(
            backend=BackendType.GCP,
            region="us-central1",
        )
        aws_mock = Mock()
        aws_mock.TYPE = BackendType.AWS
        aws_mock.compute.return_value = Mock(spec=ComputeMockSpec)
        aws_mock.compute.return_value.get_offers.return_value = [
            get_instance_offer_with_availability(backend=BackendType.AWS, region="us-east-1")
        ]
        aws_mock.compute.return_value.create_instance.return_value = get_job_provisioning_data(
            backend=BackendType.AWS,
            region="us-east-1",
        )
        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease([gcp_mock, aws_mock]),
        ):
            await process_instance(session, worker, sibling_instance)

        await session.refresh(sibling_instance)
        assert sibling_instance.status == InstanceStatus.PROVISIONING
        assert sibling_instance.backend == BackendType.AWS
        assert sibling_instance.region == "us-east-1"
        assert gcp_mock.compute.return_value.get_offers.call_count == 0
        assert gcp_mock.compute.return_value.create_instance.call_count == 0
        assert aws_mock.compute.return_value.create_instance.call_count == 1

    async def test_non_master_stays_in_master_zone_when_offer_is_tried_at_next_price(
        self,
        test_db,
        session: AsyncSession,
        worker: InstanceWorker,
    ):
        project = await create_project(session=session)
        fleet = await create_fleet(
            session,
            project,
            spec=get_fleet_spec(
                conf=get_fleet_configuration(
                    placement=InstanceGroupPlacement.CLUSTER,
                    nodes=FleetNodesSpec(min=2, target=2, max=2),
                )
            ),
        )
        master_instance = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            status=InstanceStatus.IDLE,
            job_provisioning_data=get_job_provisioning_data(
                backend=BackendType.AWS,
                region="us-west-2",
                availability_zone="us-west-2b",
            ),
            instance_num=0,
        )
        sibling_instance = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            status=InstanceStatus.PENDING,
            offer=None,
            job_provisioning_data=None,
            instance_num=1,
        )
        await _set_current_master_instance(session, fleet, master_instance)
        backend_mock = _get_backend_mock_with_prices(
            next_prices={("us-west-2", 1.0): 4.0}, with_capacity=[("us-west-2", 4.0)]
        )
        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease([backend_mock]),
        ):
            await process_instance(session, worker, sibling_instance)

        await session.refresh(sibling_instance)
        # Only the master's region is tried, and only the master's zone at both prices.
        assert _get_attempts(backend_mock) == [("us-west-2", 1.0), ("us-west-2", 4.0)]
        calls = backend_mock.compute.return_value.create_instance.call_args_list
        assert [c.args[0].availability_zones for c in calls] == [["us-west-2b"], ["us-west-2b"]]
        assert sibling_instance.status == InstanceStatus.PROVISIONING
        assert sibling_instance.price == 4.0

    async def test_master_reuses_placement_group_when_offer_is_tried_at_next_price(
        self,
        test_db,
        session: AsyncSession,
        worker: InstanceWorker,
    ):
        project = await create_project(session=session)
        fleet = await create_fleet(
            session,
            project,
            spec=get_fleet_spec(
                conf=get_fleet_configuration(
                    placement=InstanceGroupPlacement.CLUSTER,
                    nodes=FleetNodesSpec(min=1, target=1, max=1),
                )
            ),
        )
        instance = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            status=InstanceStatus.PENDING,
            offer=None,
            job_provisioning_data=None,
        )
        await _set_current_master_instance(session, fleet, instance)
        backend_mock = _get_backend_mock_with_prices(
            next_prices={("us-west-2", 1.0): 4.0}, with_capacity=[("us-west-2", 4.0)]
        )
        compute_mock = backend_mock.compute.return_value
        compute_mock.create_placement_group.return_value = get_placement_group_provisioning_data()
        compute_mock.is_suitable_placement_group.side_effect = lambda placement_group, offer: (
            placement_group.configuration.region == offer.region
        )
        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease([backend_mock]),
        ):
            await process_instance(session, worker, instance)

        await session.refresh(instance)
        assert _get_attempts(backend_mock) == [
            ("us-west-2", 1.0),
            ("us-east-1", 2.0),
            ("us-west-2", 4.0),
        ]
        assert instance.status == InstanceStatus.PROVISIONING
        # One placement group per region, not one per attempt
        assert compute_mock.create_placement_group.call_count == 2
        placement_groups = [c.args[2] for c in compute_mock.create_instance.call_args_list]
        assert [pg.configuration.region for pg in placement_groups] == [
            "us-west-2",
            "us-east-1",
            "us-west-2",
        ]
        assert placement_groups[0].name == placement_groups[2].name

    async def test_non_master_does_not_create_new_placement_group_without_master_pg(
        self,
        test_db,
        session: AsyncSession,
        worker: InstanceWorker,
    ):
        project = await create_project(session=session)
        fleet = await create_fleet(
            session,
            project,
            spec=get_fleet_spec(
                conf=get_fleet_configuration(
                    placement=InstanceGroupPlacement.CLUSTER,
                    nodes=FleetNodesSpec(min=2, target=2, max=2),
                )
            ),
        )
        master_instance = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            status=InstanceStatus.IDLE,
            job_provisioning_data=get_job_provisioning_data(
                backend=BackendType.AWS,
                region="us-east-1",
            ),
            instance_num=0,
        )
        sibling_instance = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            status=InstanceStatus.PENDING,
            offer=None,
            job_provisioning_data=None,
            instance_num=1,
        )
        await _set_current_master_instance(session, fleet, master_instance)

        backend_mock = Mock()
        backend_mock.TYPE = BackendType.AWS
        backend_mock.compute.return_value = Mock(spec=ComputeMockSpec)
        backend_mock.compute.return_value.get_offers.return_value = [
            get_instance_offer_with_availability(backend=BackendType.AWS, region="us-east-1")
        ]
        backend_mock.compute.return_value.is_suitable_placement_group.return_value = True
        backend_mock.compute.return_value.create_instance.return_value = get_job_provisioning_data(
            backend=BackendType.AWS,
            region="us-east-1",
        )
        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease([backend_mock]),
        ):
            await process_instance(session, worker, sibling_instance)

        await session.refresh(sibling_instance)
        assert sibling_instance.status == InstanceStatus.PROVISIONING
        assert backend_mock.compute.return_value.create_placement_group.call_count == 0
        placement_groups = (await session.execute(select(PlacementGroupModel))).scalars().all()
        assert len(placement_groups) == 0

    async def test_non_master_reuses_existing_current_master_placement_group(
        self,
        test_db,
        session: AsyncSession,
        worker: InstanceWorker,
    ):
        project = await create_project(session=session)
        fleet = await create_fleet(
            session,
            project,
            spec=get_fleet_spec(
                conf=get_fleet_configuration(
                    placement=InstanceGroupPlacement.CLUSTER,
                    nodes=FleetNodesSpec(min=3, target=3, max=3),
                )
            ),
        )
        master_instance = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            status=InstanceStatus.IDLE,
            job_provisioning_data=get_job_provisioning_data(
                backend=BackendType.AWS,
                region="us-east-1",
            ),
            instance_num=0,
        )
        current_master_pg = await create_placement_group(
            session=session,
            project=project,
            fleet=fleet,
        )
        sibling_instance = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            status=InstanceStatus.PENDING,
            offer=None,
            job_provisioning_data=None,
            instance_num=1,
        )
        await _set_current_master_instance(session, fleet, master_instance)

        backend_mock = Mock()
        backend_mock.TYPE = BackendType.AWS
        backend_mock.compute.return_value = Mock(spec=ComputeMockSpec)
        backend_mock.compute.return_value.get_offers.return_value = [
            get_instance_offer_with_availability(backend=BackendType.AWS, region="us-east-1")
        ]
        backend_mock.compute.return_value.is_suitable_placement_group.return_value = True
        backend_mock.compute.return_value.create_instance.return_value = get_job_provisioning_data(
            backend=BackendType.AWS,
            region="us-east-1",
        )
        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease([backend_mock]),
        ):
            await process_instance(session, worker, sibling_instance)

        await session.refresh(sibling_instance)
        assert sibling_instance.status == InstanceStatus.PROVISIONING
        assert backend_mock.compute.return_value.create_placement_group.call_count == 0
        create_call = backend_mock.compute.return_value.create_instance.call_args
        assert create_call is not None
        assert create_call.args[2] is not None
        assert create_call.args[2].name == current_master_pg.name
        placement_groups = (await session.execute(select(PlacementGroupModel))).scalars().all()
        assert len(placement_groups) == 1

    async def test_allows_parallel_processing_after_master_is_provisioned(
        self,
        test_db,
        session: AsyncSession,
        worker: InstanceWorker,
    ):
        project = await create_project(session=session)
        fleet = await create_fleet(
            session,
            project,
            spec=get_fleet_spec(
                conf=get_fleet_configuration(
                    placement=InstanceGroupPlacement.CLUSTER,
                    nodes=FleetNodesSpec(min=3, target=3, max=3),
                )
            ),
        )
        master_instance = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            status=InstanceStatus.IDLE,
            job_provisioning_data=get_job_provisioning_data(
                backend=BackendType.AWS,
                region="us-east-1",
            ),
            instance_num=0,
        )
        later_instance = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            status=InstanceStatus.PENDING,
            offer=None,
            job_provisioning_data=None,
            instance_num=2,
        )
        earlier_instance = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            status=InstanceStatus.PENDING,
            offer=None,
            job_provisioning_data=None,
            instance_num=1,
        )
        await _set_current_master_instance(session, fleet, master_instance)

        backend_mock = Mock()
        backend_mock.TYPE = BackendType.AWS
        backend_mock.compute.return_value = Mock(spec=ComputeMockSpec)
        backend_mock.compute.return_value.get_offers.return_value = [
            get_instance_offer_with_availability(backend=BackendType.AWS, region="us-east-1")
        ]
        backend_mock.compute.return_value.create_instance.return_value = get_job_provisioning_data(
            backend=BackendType.AWS,
            region="us-east-1",
        )
        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease([backend_mock]),
        ):
            await process_instance(session, worker, later_instance)
            assert backend_mock.compute.return_value.create_instance.call_count == 1
            await process_instance(session, worker, earlier_instance)

        await session.refresh(later_instance)
        await session.refresh(earlier_instance)
        assert later_instance.status == InstanceStatus.PROVISIONING
        assert earlier_instance.status == InstanceStatus.PROVISIONING
        assert backend_mock.compute.return_value.create_instance.call_count == 2

    @pytest.mark.parametrize(
        ("placement", "should_create"),
        [
            pytest.param(InstanceGroupPlacement.CLUSTER, True, id="placement-cluster"),
            pytest.param(None, False, id="no-placement"),
        ],
    )
    async def test_create_placement_group_if_placement_cluster(
        self,
        test_db,
        session: AsyncSession,
        worker: InstanceWorker,
        placement: Optional[InstanceGroupPlacement],
        should_create: bool,
    ) -> None:
        project = await create_project(session=session)
        fleet = await create_fleet(
            session,
            project,
            spec=get_fleet_spec(
                conf=get_fleet_configuration(
                    placement=placement, nodes=FleetNodesSpec(min=1, target=1, max=1)
                )
            ),
        )
        instance = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            status=InstanceStatus.PENDING,
            offer=None,
            job_provisioning_data=None,
        )
        if placement == InstanceGroupPlacement.CLUSTER:
            await _set_current_master_instance(session, fleet, instance)
        backend_mock = Mock()
        backend_mock.TYPE = BackendType.AWS
        backend_mock.compute.return_value = Mock(spec=ComputeMockSpec)
        backend_mock.compute.return_value.get_offers.return_value = [
            get_instance_offer_with_availability()
        ]
        backend_mock.compute.return_value.create_instance.return_value = (
            get_job_provisioning_data()
        )
        backend_mock.compute.return_value.create_placement_group.return_value = (
            get_placement_group_provisioning_data()
        )
        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease([backend_mock]),
        ):
            await process_instance(session, worker, instance)

        await session.refresh(instance)
        assert instance.status == InstanceStatus.PROVISIONING
        placement_groups = (await session.execute(select(PlacementGroupModel))).scalars().all()
        if should_create:
            assert backend_mock.compute.return_value.create_placement_group.call_count == 1
            assert len(placement_groups) == 1
        else:
            assert backend_mock.compute.return_value.create_placement_group.call_count == 0
            assert len(placement_groups) == 0

    @pytest.mark.parametrize("compatible", [True, False])
    async def test_creates_placement_group_in_reservation_only_if_compatible(
        self,
        test_db,
        session: AsyncSession,
        worker: InstanceWorker,
        compatible: bool,
    ) -> None:
        project = await create_project(session=session)
        fleet = await create_fleet(
            session,
            project,
            spec=get_fleet_spec(
                conf=get_fleet_configuration(
                    placement=InstanceGroupPlacement.CLUSTER,
                    nodes=FleetNodesSpec(min=1, target=1, max=1),
                )
            ),
        )
        instance_configuration = get_instance_configuration()
        instance_configuration.reservation = "test-reservation"
        instance = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            status=InstanceStatus.PENDING,
            offer=None,
            job_provisioning_data=None,
            instance_configuration=instance_configuration,
        )
        await _set_current_master_instance(session, fleet, instance)
        offer = get_instance_offer_with_availability()
        backend_mock = Mock()
        backend_mock.TYPE = BackendType.AWS
        compute_mock = Mock(spec=ComputeMockSpec)
        backend_mock.compute.return_value = compute_mock
        compute_mock.get_offers.return_value = [offer]
        compute_mock.are_placement_groups_compatible_with_reservation.return_value = compatible
        compute_mock.create_instance.return_value = get_job_provisioning_data()
        compute_mock.create_placement_group.return_value = get_placement_group_provisioning_data()
        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease([backend_mock]),
        ):
            await process_instance(session, worker, instance)

        await session.refresh(instance)
        assert instance.status == InstanceStatus.PROVISIONING
        compute_mock.are_placement_groups_compatible_with_reservation.assert_called_once_with(
            offer, "test-reservation"
        )
        placement_groups = (await session.execute(select(PlacementGroupModel))).scalars().all()
        created_placement_group = compute_mock.create_instance.call_args[0][2]
        if compatible:
            assert compute_mock.create_placement_group.call_count == 1
            assert len(placement_groups) == 1
            assert isinstance(created_placement_group, PlacementGroup)
        else:
            assert compute_mock.create_placement_group.call_count == 0
            assert len(placement_groups) == 0
            assert created_placement_group is None

    @pytest.mark.parametrize("can_reuse", [True, False])
    async def test_reuses_placement_group_between_offers_if_the_group_is_suitable(
        self,
        test_db,
        session: AsyncSession,
        worker: InstanceWorker,
        can_reuse: bool,
    ) -> None:
        project = await create_project(session=session)
        fleet = await create_fleet(
            session,
            project,
            spec=get_fleet_spec(
                conf=get_fleet_configuration(
                    placement=InstanceGroupPlacement.CLUSTER,
                    nodes=FleetNodesSpec(min=1, target=1, max=1),
                )
            ),
        )
        instance = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            status=InstanceStatus.PENDING,
            offer=None,
            job_provisioning_data=None,
        )
        await _set_current_master_instance(session, fleet, instance)
        backend_mock = Mock()
        backend_mock.TYPE = BackendType.AWS
        backend_mock.compute.return_value = Mock(spec=ComputeMockSpec)
        backend_mock.compute.return_value.get_offers.return_value = [
            get_instance_offer_with_availability(instance_type="bad-offer-1"),
            get_instance_offer_with_availability(instance_type="bad-offer-2"),
            get_instance_offer_with_availability(instance_type="good-offer"),
        ]

        def create_instance_method(
            instance_offer: InstanceOfferWithAvailability, *args, **kwargs
        ) -> JobProvisioningData:
            if instance_offer.instance.name == "good-offer":
                return get_job_provisioning_data()
            raise NoCapacityError()

        backend_mock.compute.return_value.create_instance = create_instance_method
        backend_mock.compute.return_value.create_placement_group.return_value = (
            get_placement_group_provisioning_data()
        )
        backend_mock.compute.return_value.is_suitable_placement_group.return_value = can_reuse
        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease([backend_mock]),
        ):
            await process_instance(session, worker, instance)

        await session.refresh(instance)
        assert instance.status == InstanceStatus.PROVISIONING
        placement_groups = (await session.execute(select(PlacementGroupModel))).scalars().all()
        if can_reuse:
            assert backend_mock.compute.return_value.create_placement_group.call_count == 1
            assert len(placement_groups) == 1
        else:
            assert backend_mock.compute.return_value.create_placement_group.call_count == 3
            assert len(placement_groups) == 3
            to_be_deleted_count = sum(pg.fleet_deleted for pg in placement_groups)
            assert to_be_deleted_count == 2

    async def test_master_reuses_existing_placement_group(
        self,
        test_db,
        session: AsyncSession,
        worker: InstanceWorker,
    ) -> None:
        # Regression test for https://github.com/dstackai/dstack/issues/3904
        project = await create_project(session=session)
        fleet = await create_fleet(
            session,
            project,
            spec=get_fleet_spec(
                conf=get_fleet_configuration(
                    placement=InstanceGroupPlacement.CLUSTER,
                    nodes=FleetNodesSpec(min=1, target=1, max=1),
                )
            ),
        )
        master_instance = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            status=InstanceStatus.PENDING,
            offer=None,
            job_provisioning_data=None,
        )
        await _set_current_master_instance(session, fleet, master_instance)
        preexisting_pg = await create_placement_group(
            session=session,
            project=project,
            fleet=fleet,
        )

        backend_mock = Mock()
        backend_mock.TYPE = BackendType.AWS
        backend_mock.compute.return_value = Mock(spec=ComputeMockSpec)
        backend_mock.compute.return_value.get_offers.return_value = [
            get_instance_offer_with_availability()
        ]
        backend_mock.compute.return_value.is_suitable_placement_group.return_value = True
        backend_mock.compute.return_value.create_instance.return_value = (
            get_job_provisioning_data()
        )
        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease([backend_mock]),
        ):
            await process_instance(session, worker, master_instance)

        await session.refresh(master_instance)
        assert master_instance.status == InstanceStatus.PROVISIONING
        assert backend_mock.compute.return_value.create_placement_group.call_count == 0
        create_call = backend_mock.compute.return_value.create_instance.call_args
        assert create_call is not None
        assert create_call.args[2] is not None
        assert create_call.args[2].name == preexisting_pg.name
        placement_groups = (await session.execute(select(PlacementGroupModel))).scalars().all()
        assert len(placement_groups) == 1

    @pytest.mark.parametrize("err", [NoCapacityError(), RuntimeError()])
    async def test_handles_create_placement_group_errors(
        self,
        test_db,
        session: AsyncSession,
        worker: InstanceWorker,
        err: Exception,
    ) -> None:
        project = await create_project(session=session)
        fleet = await create_fleet(
            session,
            project,
            spec=get_fleet_spec(
                conf=get_fleet_configuration(
                    placement=InstanceGroupPlacement.CLUSTER,
                    nodes=FleetNodesSpec(min=1, target=1, max=1),
                )
            ),
        )
        instance = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            status=InstanceStatus.PENDING,
            offer=None,
            job_provisioning_data=None,
        )
        await _set_current_master_instance(session, fleet, instance)
        backend_mock = Mock()
        backend_mock.TYPE = BackendType.AWS
        backend_mock.compute.return_value = Mock(spec=ComputeMockSpec)
        backend_mock.compute.return_value.get_offers.return_value = [
            get_instance_offer_with_availability(instance_type="bad-offer"),
            get_instance_offer_with_availability(instance_type="good-offer"),
        ]
        backend_mock.compute.return_value.create_instance.return_value = (
            get_job_provisioning_data()
        )

        def create_placement_group_method(
            placement_group: PlacementGroup, master_instance_offer: InstanceOffer
        ) -> PlacementGroupProvisioningData:
            if master_instance_offer.instance.name == "good-offer":
                return get_placement_group_provisioning_data()
            raise err

        backend_mock.compute.return_value.create_placement_group = create_placement_group_method
        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease([backend_mock]),
        ):
            await process_instance(session, worker, instance)

        await session.refresh(instance)
        assert instance.status == InstanceStatus.PROVISIONING
        assert instance.offer
        assert "good-offer" in instance.offer
        assert "bad-offer" not in instance.offer
        placement_groups = (await session.execute(select(PlacementGroupModel))).scalars().all()
        assert len(placement_groups) == 1
