import logging
import re
from collections import defaultdict
from collections.abc import Callable, Generator, Iterable, Sequence
from collections.abc import Container as ContainerT
from contextlib import contextmanager
from datetime import datetime, timedelta
from tempfile import NamedTemporaryFile
from typing import Any, Dict, Optional

from grpc import StatusCode
from nebius.aio.operation import Operation as SDKOperation
from nebius.aio.request import Request
from nebius.aio.service_error import RequestError
from nebius.aio.token.options import OPTION_RENEW_REQUEST_TIMEOUT, OPTION_RENEW_SYNCHRONOUS
from nebius.api.nebius.billing.v1 import (
    ComputeInstanceSpec,
    ComputeInstanceSpecV1,
    CreatePricingPolicyRequest,
    DeletePricingPolicyRequest,
    GetPricingPolicyRequest,
    ListPricingPoliciesRequest,
    MaxPriceV1,
    PricingMethod,
    PricingPolicy,
    PricingPolicyServiceClient,
    PricingPolicySpec,
)
from nebius.api.nebius.billing.v1alpha1 import (
    ListSpotPriceSeriesRequest,
    SpotPriceSeries,
    SpotPriceServiceClient,
)
from nebius.api.nebius.capacity.v1 import (
    ListResourceAdviceRequest,
    ResourceAdvice,
    ResourceAdviceServiceClient,
)
from nebius.api.nebius.common.v1 import (
    GetByNameRequest,
    GetOperationRequest,
    Operation,
    ResourceMetadata,
)
from nebius.api.nebius.compute.v1 import (
    AttachedDiskSpec,
    CreateGpuClusterRequest,
    CreateInstanceRequest,
    DeleteDiskRequest,
    DeleteGpuClusterRequest,
    DeleteInstanceRequest,
    Disk,
    DiskServiceClient,
    DiskSpec,
    FollowsSpotPriceSpec,
    GetDiskRequest,
    GetInstanceRequest,
    GpuClusterServiceClient,
    GpuClusterSpec,
    Instance,
    InstanceGpuClusterSpec,
    InstanceRecoveryPolicy,
    InstanceServiceClient,
    InstanceSpec,
    IPAddress,
    ListDisksRequest,
    ListInstancesRequest,
    ManagedDisk,
    NetworkInterfaceSpec,
    PreemptibleSpec,
    PublicIPAddress,
    ResourcesSpec,
    SourceImageFamily,
    SpotPricingPolicySpec,
)
from nebius.api.nebius.iam.v1 import (
    Container,
    ListProjectsRequest,
    ListTenantsRequest,
    ProjectServiceClient,
    TenantServiceClient,
)
from nebius.api.nebius.vpc.v1 import ListSubnetsRequest, Subnet, SubnetServiceClient
from nebius.sdk import SDK

from dstack._internal.core.backends.base.configurator import raise_invalid_credentials_error
from dstack._internal.core.backends.base.offers import get_catalog_offers
from dstack._internal.core.backends.nebius.models import (
    DEFAULT_PROJECT_NAME_PREFIX,
    NebiusOfferBackendData,
    NebiusServiceAccountCreds,
)
from dstack._internal.core.errors import BackendError, NoCapacityError
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.common import validate_extra_ignore
from dstack._internal.utils.common import get_or_error
from dstack._internal.utils.logging import get_logger
from dstack.version import __version__

#
# Guidelines on using the Nebius SDK:
#
# Use sync methods such as Request.wait() and Operation.sync_update(). The SDK runs requests
# on its own event loop thread, and its sync methods raise LoopError if called from a thread
# with a running event loop, so call them only from sync code, e.g. via run_async().
# Pass a timeout to all methods to avoid infinite waiting
REQUEST_TIMEOUT = 10
# Pass REQUEST_AUTH_OPTIONS to all methods to avoid infinite retries in case of invalid credentials
REQUEST_AUTH_OPTIONS = {
    OPTION_RENEW_SYNCHRONOUS: "true",
    OPTION_RENEW_REQUEST_TIMEOUT: "5",
}
LIST_PAGE_SIZE = 100
# The smallest step of the spot price history
SPOT_PRICE_STEP = timedelta(minutes=15)
# The longest period of the spot price history that one request can return
SPOT_PRICE_REQUEST_PERIOD = timedelta(days=7)
# Close every SDK created with make_sdk() using close_sdk(). An SDK runs an event loop thread
# that keeps it alive, so an SDK that is not closed is never garbage collected.
SDK_CLOSE_TIMEOUT = 10
# The SDK's own `Operation` does not satisfy the `OperationMessage` bound of `SDKOperation`:
# the protocol declares a mutable `id: str`, while the `Operation` setter accepts `str | None`
NebiusOperation = SDKOperation[Operation]

# disables log messages about errors such as invalid creds or expired timeouts
logging.getLogger("nebius").setLevel(logging.CRITICAL)
logger = get_logger(__name__)


@contextmanager
def wrap_capacity_errors() -> Generator[None, None, None]:
    try:
        yield
    except RequestError as e:
        if e.status.code == StatusCode.RESOURCE_EXHAUSTED or "Quota limit exceeded" in str(e):
            raise NoCapacityError(e)
        raise


@contextmanager
def ignore_errors(status_codes: ContainerT[StatusCode]) -> Generator[None, None, None]:
    try:
        yield
    except RequestError as e:
        if e.status.code not in status_codes:
            raise


def make_sdk(creds: NebiusServiceAccountCreds) -> SDK:
    with NamedTemporaryFile("w") as f:
        f.write(creds.private_key_content)
        f.flush()
        return SDK(
            service_account_private_key_file_name=f.name,
            service_account_public_key_id=creds.public_key_id,
            service_account_id=creds.service_account_id,
            user_agent_prefix=f"dstack/{__version__}",
        )


def close_sdk(sdk: SDK) -> None:
    try:
        sdk.sync_close(timeout=SDK_CLOSE_TIMEOUT)
    except Exception:
        logger.warning("Failed to close Nebius SDK", exc_info=True)


def get_operation_error(op: NebiusOperation) -> str:
    # The reason is in the status' service errors. Its message is usually empty
    return str(get_or_error(op.status()))


def get_region_to_project_id_map(
    sdk: SDK,
    configured_regions: Optional[list[str]],
    configured_project_ids: Optional[list[str]],
    tenant_id: Optional[str] = None,
) -> dict[str, str]:
    """Select one project per region for NebiusConfigurator and NebiusCompute.

    Use configured projects when supplied, otherwise per-region defaults.
    """

    projects = list_tenant_projects(sdk, tenant_id=tenant_id)
    if configured_regions:
        validate_regions(
            configured=set(configured_regions), available={p.status.region for p in projects}
        )
    if configured_project_ids is not None:
        return _get_region_to_configured_project_id_map(
            projects, configured_project_ids, configured_regions
        )
    else:
        return _get_region_to_default_project_id_map(projects, configured_regions)


def validate_regions(configured: set[str], available: set[str]) -> None:
    if invalid := set(configured) - available:
        raise_invalid_credentials_error(
            fields=[["regions"]],
            details=(
                f"Configured regions {invalid} do not exist in this Nebius tenancy."
                " Omit `regions` to use all regions or select some of the available regions:"
                f" {available}"
            ),
        )


def get_tenant_id(sdk: SDK) -> str:
    """Require one visible tenant; used by project selection and Capacity Advisor."""
    tenants = (
        TenantServiceClient(sdk)
        .list(
            ListTenantsRequest(),
            per_retry_timeout=REQUEST_TIMEOUT,
            auth_options=REQUEST_AUTH_OPTIONS,
        )
        .wait()
    )
    if len(tenants.items) != 1:
        raise ValueError(f"Expected to find 1 tenant, found {(len(tenants.items))}")
    return tenants.items[0].metadata.id


def list_tenant_projects(sdk: SDK, tenant_id: Optional[str] = None) -> Sequence[Container]:
    """Return projects for get_region_to_project_id_map() to validate and select.

    Without tenant_id, require exactly one visible tenant.
    """
    if tenant_id is None:
        tenant_id = get_tenant_id(sdk)
    projects = (
        ProjectServiceClient(sdk)
        .list(
            ListProjectsRequest(parent_id=tenant_id, page_size=999),
            per_retry_timeout=REQUEST_TIMEOUT,
            auth_options=REQUEST_AUTH_OPTIONS,
        )
        .wait()
    )
    return projects.items


def list_resource_advice(sdk: SDK, tenant_id: str) -> list[ResourceAdvice]:
    """Fetch every advice page for NebiusCompute's cache; raise if any page fails."""
    client = ResourceAdviceServiceClient(sdk)
    return _list_all_pages(
        lambda page_token: client.list(
            ListResourceAdviceRequest(
                parent_id=tenant_id, page_size=LIST_PAGE_SIZE, page_token=page_token
            ),
            timeout=REQUEST_TIMEOUT,
            auth_options=REQUEST_AUTH_OPTIONS,
        )
    )


def list_spot_price_series(
    sdk: SDK, start_time: datetime, end_time: datetime
) -> list[SpotPriceSeries]:
    """
    Returns the spot prices per GPU hour of all platforms in all regions
    at each quarter of an hour from `start_time` to `end_time`.
    """
    aggregation = ListSpotPriceSeriesRequest.Aggregation
    client = SpotPriceServiceClient(sdk)
    series: list[SpotPriceSeries] = []
    # A point has the last price before its timestamp, starting one step after the request's start
    request_start_time = start_time - SPOT_PRICE_STEP
    while request_start_time < end_time:
        request_end_time = min(request_start_time + SPOT_PRICE_REQUEST_PERIOD, end_time)
        filters = ListSpotPriceSeriesRequest.Filters(
            start_time=request_start_time, end_time=request_end_time
        )
        series += _list_all_pages(
            lambda page_token: client.list_series(
                ListSpotPriceSeriesRequest(
                    filters=filters,
                    aggregation=aggregation(
                        granularity=aggregation.Granularity.GRANULARITY_MINUTE_15,
                        method=aggregation.Method.METHOD_LAST_PRICE,
                    ),
                    page_size=LIST_PAGE_SIZE,
                    page_token=page_token,
                ),
                timeout=REQUEST_TIMEOUT,
                auth_options=REQUEST_AUTH_OPTIONS,
            )
        )
        request_start_time = request_end_time
    return series


def _get_region_to_default_project_id_map(
    all_tenant_projects: Iterable[Container], configured_regions: Optional[list[str]]
) -> dict[str, str]:
    region_to_projects: defaultdict[str, list[Container]] = defaultdict(list)
    for project in all_tenant_projects:
        region_to_projects[project.status.region].append(project)
    region_to_project_id = {}
    for region, region_projects in region_to_projects.items():
        if configured_regions and region not in configured_regions:
            continue
        if len(region_projects) != 1:
            region_projects = [
                p
                for p in region_projects
                if p.metadata.name.startswith(DEFAULT_PROJECT_NAME_PREFIX)
            ]
            if len(region_projects) != 1:
                raise_invalid_credentials_error(
                    [["regions"]],
                    (
                        f"Could not find the default project in region {region}."
                        " Consider setting the `projects` property in backend settings"
                    ),
                )
        region_to_project_id[region] = region_projects[0].metadata.id
    return region_to_project_id


def _get_region_to_configured_project_id_map(
    all_tenant_projects: Iterable[Container],
    configured_project_ids: list[str],
    configured_regions: Optional[list[str]],
) -> dict[str, str]:
    project_id_to_project = {p.metadata.id: p for p in all_tenant_projects}
    region_to_project_id = {}
    for project_id in configured_project_ids:
        project = project_id_to_project.get(project_id)
        if project is None:
            raise_invalid_credentials_error(
                [["projects"]],
                f"Configured project ID {project_id!r} not found in this Nebius tenancy",
            )
        duplicate_project_id = region_to_project_id.get(project.status.region)
        if duplicate_project_id:
            raise_invalid_credentials_error(
                [["projects"]],
                (
                    f"Configured projects {project_id} and {duplicate_project_id}"
                    f" both belong to the same region {project.status.region}."
                    " Only one project per region is allowed"
                ),
            )
        region_to_project_id[project.status.region] = project_id
    if configured_regions:
        # only filter by region after validating all project IDs
        return {
            region: project_id
            for region, project_id in region_to_project_id.items()
            if region in configured_regions
        }
    return region_to_project_id


def get_default_subnet(sdk: SDK, project_id: str) -> Subnet:
    subnets = (
        SubnetServiceClient(sdk)
        .list(
            ListSubnetsRequest(parent_id=project_id, page_size=999),
            per_retry_timeout=REQUEST_TIMEOUT,
            auth_options=REQUEST_AUTH_OPTIONS,
        )
        .wait()
    )
    for subnet in subnets.items:
        if subnet.metadata.name.startswith("default-subnet"):
            return subnet
    raise BackendError(f"Could not find default subnet in project {project_id}")


def get_all_infiniband_fabrics() -> set[str]:
    offers = get_catalog_offers(backend=BackendType.NEBIUS)
    result = set()
    for offer in offers:
        backend_data = validate_extra_ignore(NebiusOfferBackendData, offer.backend_data)
        result |= backend_data.fabrics
    return result


def get_disk(sdk: SDK, disk_id: str) -> Disk:
    return (
        DiskServiceClient(sdk)
        .get(
            GetDiskRequest(id=disk_id),
            per_retry_timeout=REQUEST_TIMEOUT,
            auth_options=REQUEST_AUTH_OPTIONS,
        )
        .wait()
    )


def delete_disk(sdk: SDK, disk_id: str) -> None:
    DiskServiceClient(sdk).delete(
        DeleteDiskRequest(id=disk_id),
        per_retry_timeout=REQUEST_TIMEOUT,
        auth_options=REQUEST_AUTH_OPTIONS,
    ).wait()


def list_disks(sdk: SDK, project_id: str) -> list[Disk]:
    client = DiskServiceClient(sdk)
    return _list_all_pages(
        lambda page_token: client.list(
            ListDisksRequest(
                parent_id=project_id, page_size=LIST_PAGE_SIZE, page_token=page_token
            ),
            per_retry_timeout=REQUEST_TIMEOUT,
            auth_options=REQUEST_AUTH_OPTIONS,
        )
    )


def create_pricing_policy(
    sdk: SDK, name: str, project_id: str, platform: str, max_price: str
) -> NebiusOperation:
    client = PricingPolicyServiceClient(sdk)
    request = CreatePricingPolicyRequest(
        metadata=ResourceMetadata(name=name, parent_id=project_id),
        spec=PricingPolicySpec(
            compute_instance_spec=ComputeInstanceSpec(v1=ComputeInstanceSpecV1(platform=platform)),
            pricing=PricingMethod(max_price_v1=MaxPriceV1(max_price=max_price)),
        ),
    )
    return client.create(
        request, per_retry_timeout=REQUEST_TIMEOUT, auth_options=REQUEST_AUTH_OPTIONS
    ).wait()


def get_pricing_policy(sdk: SDK, pricing_policy_id: str) -> PricingPolicy:
    return (
        PricingPolicyServiceClient(sdk)
        .get(
            GetPricingPolicyRequest(id=pricing_policy_id),
            per_retry_timeout=REQUEST_TIMEOUT,
            auth_options=REQUEST_AUTH_OPTIONS,
        )
        .wait()
    )


def get_pricing_policy_by_name(sdk: SDK, project_id: str, name: str) -> PricingPolicy:
    return (
        PricingPolicyServiceClient(sdk)
        .get_by_name(
            GetByNameRequest(parent_id=project_id, name=name),
            per_retry_timeout=REQUEST_TIMEOUT,
            auth_options=REQUEST_AUTH_OPTIONS,
        )
        .wait()
    )


def delete_pricing_policy(sdk: SDK, pricing_policy_id: str) -> None:
    PricingPolicyServiceClient(sdk).delete(
        DeletePricingPolicyRequest(id=pricing_policy_id),
        per_retry_timeout=REQUEST_TIMEOUT,
        auth_options=REQUEST_AUTH_OPTIONS,
    ).wait()


def list_pricing_policies(sdk: SDK, project_id: str) -> list[PricingPolicy]:
    client = PricingPolicyServiceClient(sdk)
    return _list_all_pages(
        lambda page_token: client.list(
            ListPricingPoliciesRequest(
                parent_id=project_id, page_size=LIST_PAGE_SIZE, page_token=page_token
            ),
            per_retry_timeout=REQUEST_TIMEOUT,
            auth_options=REQUEST_AUTH_OPTIONS,
        )
    )


def create_instance(
    sdk: SDK,
    name: str,
    project_id: str,
    user_data: str,
    platform: str,
    preset: str,
    cluster_id: Optional[str],
    disk_size_mib: int,
    image_family: str,
    subnet_id: str,
    preemptible: bool,
    pricing_policy_id: Optional[str],
    labels: Dict[str, str],
) -> NebiusOperation:
    client = InstanceServiceClient(sdk)
    request = CreateInstanceRequest(
        metadata=ResourceMetadata(
            name=name,
            parent_id=project_id,
            labels=labels,
        ),
        spec=InstanceSpec(
            cloud_init_user_data=user_data,
            resources=ResourcesSpec(platform=platform, preset=preset),
            gpu_cluster=InstanceGpuClusterSpec(id=cluster_id) if cluster_id is not None else None,
            # Nebius creates a managed disk with the instance and deletes it with the instance
            boot_disk=AttachedDiskSpec(
                attach_mode=AttachedDiskSpec.AttachMode.READ_WRITE,
                managed_disk=ManagedDisk(
                    name=name,
                    labels=labels,
                    spec=DiskSpec(
                        size_mebibytes=disk_size_mib,
                        type=DiskSpec.DiskType.NETWORK_SSD,
                        source_image_family=SourceImageFamily(image_family=image_family),
                    ),
                ),
            ),
            network_interfaces=[
                NetworkInterfaceSpec(
                    name="dstack-default-interface",
                    subnet_id=subnet_id,
                    ip_address=IPAddress(),
                    public_ip_address=PublicIPAddress(static=True),
                )
            ],
            preemptible=PreemptibleSpec(
                priority=1, on_preemption=PreemptibleSpec.PreemptionPolicy.STOP
            )
            if preemptible
            else None,
            recovery_policy=InstanceRecoveryPolicy.FAIL if preemptible else None,
            spot_pricing_policy=(
                SpotPricingPolicySpec(id=pricing_policy_id)
                if pricing_policy_id is not None
                else None
            ),
            follows_spot_price=(
                FollowsSpotPriceSpec() if preemptible and pricing_policy_id is None else None
            ),
        ),
    )
    with wrap_capacity_errors():
        return client.create(
            request, per_retry_timeout=REQUEST_TIMEOUT, auth_options=REQUEST_AUTH_OPTIONS
        ).wait()


def get_instance(sdk: SDK, instance_id: str) -> Instance:
    return (
        InstanceServiceClient(sdk)
        .get(
            GetInstanceRequest(id=instance_id),
            per_retry_timeout=REQUEST_TIMEOUT,
            auth_options=REQUEST_AUTH_OPTIONS,
        )
        .wait()
    )


def get_instance_operation(sdk: SDK, operation_id: str) -> NebiusOperation:
    op = (
        InstanceServiceClient(sdk)
        .operation_service()
        .get(
            GetOperationRequest(id=operation_id),
            per_retry_timeout=REQUEST_TIMEOUT,
            auth_options=REQUEST_AUTH_OPTIONS,
        )
        .wait()
    )
    # The SDK declares the result as the `Operation` message but returns it wrapped
    assert isinstance(op, SDKOperation)
    return op


def delete_instance(sdk: SDK, instance_id: str) -> NebiusOperation:
    return (
        InstanceServiceClient(sdk)
        .delete(
            DeleteInstanceRequest(id=instance_id),
            per_retry_timeout=REQUEST_TIMEOUT,
            auth_options=REQUEST_AUTH_OPTIONS,
        )
        .wait()
    )


def list_instances(sdk: SDK, project_id: str) -> list[Instance]:
    client = InstanceServiceClient(sdk)
    return _list_all_pages(
        lambda page_token: client.list(
            ListInstancesRequest(
                parent_id=project_id, page_size=LIST_PAGE_SIZE, page_token=page_token
            ),
            per_retry_timeout=REQUEST_TIMEOUT,
            auth_options=REQUEST_AUTH_OPTIONS,
        )
    )


def create_cluster(sdk: SDK, name: str, project_id: str, fabric: str) -> NebiusOperation:
    with wrap_capacity_errors():
        return (
            GpuClusterServiceClient(sdk)
            .create(
                CreateGpuClusterRequest(
                    metadata=ResourceMetadata(name=name, parent_id=project_id),
                    spec=GpuClusterSpec(infiniband_fabric=fabric),
                ),
                per_retry_timeout=REQUEST_TIMEOUT,
                auth_options=REQUEST_AUTH_OPTIONS,
            )
            .wait()
        )


def delete_cluster(sdk: SDK, cluster_id: str) -> None:
    GpuClusterServiceClient(sdk).delete(
        DeleteGpuClusterRequest(id=cluster_id),
        per_retry_timeout=REQUEST_TIMEOUT,
        auth_options=REQUEST_AUTH_OPTIONS,
    ).wait()


def filter_invalid_labels(labels: Dict[str, str]) -> Dict[str, str]:
    filtered_labels = {}
    for k, v in labels.items():
        if not _is_valid_label(k, v):
            logger.warning("Skipping invalid label '%s: %s'", k, v)
            continue
        filtered_labels[k] = v
    return filtered_labels


def validate_labels(labels: Dict[str, str]):
    for k, v in labels.items():
        if not _is_valid_label(k, v):
            raise BackendError("Invalid resource labels")


def _is_valid_label(key: str, value: str) -> bool:
    # TODO: [Nebius] current validation logic reuses GCP's approach.
    #   There is no public information on Nebius labels restrictions.
    return is_valid_resource_name(key) and is_valid_label_value(value)


MAX_RESOURCE_NAME_LEN = 63
NAME_PATTERN = re.compile(r"^[a-z][_\-a-z0-9]{0,62}$")
LABEL_VALUE_PATTERN = re.compile(r"^[_\-a-z0-9]{0,63}$")


def is_valid_resource_name(name: str) -> bool:
    if len(name) < 1 or len(name) > MAX_RESOURCE_NAME_LEN:
        return False
    match = re.match(NAME_PATTERN, name)
    return match is not None


def is_valid_label_value(value: str) -> bool:
    match = re.match(LABEL_VALUE_PATTERN, value)
    return match is not None


def _list_all_pages(list_page: Callable[[str], Request[Any, Any]]) -> list:
    """
    Calls `list_page` with the next page token until all pages are fetched.
    """
    items = []
    page_token = ""
    while True:
        response = list_page(page_token).wait()
        items.extend(response.items)
        page_token = response.next_page_token
        if not page_token:
            return items
