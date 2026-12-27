from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from nebius.api.nebius.billing.v1alpha1 import ListSpotPriceSeriesResponse, SpotPriceSeries
from nebius.api.nebius.capacity.v1 import ListResourceAdviceResponse, ResourceAdvice
from nebius.api.nebius.common.v1 import ResourceMetadata

from dstack._internal.core.backends.nebius import resources
from dstack._internal.core.backends.nebius.models import NebiusServiceAccountCreds


def test_make_sdk_sets_user_agent_prefix(mocker):
    sdk_cls = mocker.patch.object(resources, "SDK")
    mocker.patch.object(resources, "__version__", "1.2.3")
    creds = NebiusServiceAccountCreds(
        service_account_id="service-account-id",
        public_key_id="public-key-id",
        private_key_content="private-key",
    )

    resources.make_sdk(creds)

    assert sdk_cls.call_args.kwargs["user_agent_prefix"] == "dstack/1.2.3"


class TestListResourceAdvice:
    def test_lists_all_pages(self, mocker):
        sdk = Mock()
        client_cls = mocker.patch.object(resources, "ResourceAdviceServiceClient")
        first = ResourceAdvice(metadata=ResourceMetadata(id="advice-1"))
        second = ResourceAdvice(metadata=ResourceMetadata(id="advice-2"))
        client_cls.return_value.list.side_effect = [
            Mock(
                wait=Mock(
                    return_value=ListResourceAdviceResponse(
                        items=[first], next_page_token="page-2"
                    )
                )
            ),
            Mock(wait=Mock(return_value=ListResourceAdviceResponse(items=[second]))),
        ]

        advice = resources.list_resource_advice(sdk, "tenant-id")

        assert [item.metadata.id for item in advice] == ["advice-1", "advice-2"]
        client_cls.assert_called_once_with(sdk)
        calls = client_cls.return_value.list.call_args_list
        assert [call.args[0].page_token for call in calls] == ["", "page-2"]
        for call in calls:
            assert call.args[0].parent_id == "tenant-id"
            assert call.args[0].page_size == resources.LIST_PAGE_SIZE
            assert call.kwargs == {
                "timeout": resources.REQUEST_TIMEOUT,
                "auth_options": resources.REQUEST_AUTH_OPTIONS,
            }

    def test_does_not_return_partial_advice_on_failure(self, mocker):
        client = mocker.patch.object(resources, "ResourceAdviceServiceClient").return_value
        client.list.side_effect = [
            Mock(
                wait=Mock(
                    return_value=ListResourceAdviceResponse(
                        items=[ResourceAdvice()], next_page_token="page-2"
                    )
                )
            ),
            Mock(wait=Mock(side_effect=TimeoutError("capacity request timed out"))),
        ]

        with pytest.raises(TimeoutError):
            resources.list_resource_advice(Mock(), "tenant-id")


class TestListSpotPriceSeries:
    def test_requests_a_long_period_in_parts(self, mocker):
        client = mocker.patch.object(resources, "SpotPriceServiceClient").return_value
        client.list_series.return_value.wait.return_value = ListSpotPriceSeriesResponse(
            items=[SpotPriceSeries()]
        )
        start_time = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        end_time = start_time + timedelta(days=8)

        series = resources.list_spot_price_series(Mock(), start_time, end_time)

        assert len(series) == 2
        requests = [call.args[0] for call in client.list_series.call_args_list]
        # The first point of a response is one step after the start time of the request
        second_start_time = start_time + timedelta(days=7) - resources.SPOT_PRICE_STEP
        assert [(r.filters.start_time, r.filters.end_time) for r in requests] == [
            (start_time - resources.SPOT_PRICE_STEP, second_start_time),
            (second_start_time, end_time),
        ]


class TestCreateInstance:
    def test_requests_managed_boot_disk(self, mocker):
        client = mocker.patch.object(resources, "InstanceServiceClient").return_value

        resources.create_instance(
            sdk=Mock(),
            name="dstack-main-fleet-0",
            project_id="project-id",
            user_data="",
            platform="gpu-h100-sxm",
            preset="1gpu-16vcpu-200gb",
            cluster_id=None,
            disk_size_mib=100 * 1024,
            image_family="ubuntu24.04-cuda13.0",
            subnet_id="subnet-1",
            preemptible=False,
            pricing_policy_id=None,
            labels={"owner": "dstack"},
        )

        # Nebius deletes a managed disk with its instance
        boot_disk = client.create.call_args.args[0].spec.boot_disk
        assert boot_disk.existing_disk is None
        assert boot_disk.managed_disk.name == "dstack-main-fleet-0"
        assert boot_disk.managed_disk.labels == {"owner": "dstack"}
        assert boot_disk.managed_disk.spec.size_mebibytes == 100 * 1024
        assert boot_disk.managed_disk.spec.source_image_family.image_family == (
            "ubuntu24.04-cuda13.0"
        )
