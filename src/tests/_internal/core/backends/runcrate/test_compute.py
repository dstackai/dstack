from datetime import datetime, timezone
from typing import Optional

import gpuhunt
import pytest
from gpuhunt.providers.runcrate import INSTANCE_TYPES_URL

from dstack._internal.core.backends.base.compute import parse_provider_ref_from_name
from dstack._internal.core.backends.runcrate.api_client import (
    API_URL,
    RuncrateAPIError,
    _parse_ssh_public_key,
)
from dstack._internal.core.backends.runcrate.compute import (
    MAX_INSTANCE_NAME_LEN,
    RuncrateCompute,
    RuncrateInstanceBackendData,
)
from dstack._internal.core.backends.runcrate.models import (
    RuncrateAPIKeyCreds,
    RuncrateConfig,
)
from dstack._internal.core.errors import NoCapacityError, ProvisioningError
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.backends.orphans import ListedResourceGroup, OwnerType
from dstack._internal.core.models.instances import (
    Disk,
    Gpu,
    InstanceAvailability,
    InstanceOfferWithAvailability,
    InstanceType,
    Resources,
    SSHKey,
)
from dstack._internal.core.models.runs import JobProvisioningData
from dstack._internal.server.testing.common import get_instance_configuration

PROJECT_KEY = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAINOmx0T+hBRaJ6jCi21ZYe2NW3EZS8e0Mdwl+yZJt+kD project"
)
USER_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIJL6r7w8x9y0z1a2b3c4d5e6f7g8h9i0j1k2l3m4n5o6 user"
_, _, PROJECT_KEY_FINGERPRINT = _parse_ssh_public_key(PROJECT_KEY)

LIVE_TYPES_RESPONSE = {
    "data": [
        {
            "id": "offer-cpu-1",
            "gpu_type": "CPU",
            "gpu_count": 0,
            "cpu_cores": 4,
            "memory_gb": 16,
            "storage_gb": 250,
            "region": "helsinki-finland-5",
            "deployment_type": "vm",
            "term_only": False,
            "port_mapped": False,
            "hourly_rate": 0.16,
        },
        {
            "id": "offer-a6000-1",
            "gpu_type": "A6000",
            "gpu_count": 1,
            "cpu_cores": 6,
            "memory_gb": 48,
            "storage_gb": 256,
            "region": "desmoines-usa-1",
            "deployment_type": "vm",
            "term_only": False,
            "port_mapped": False,
            "hourly_rate": 0.74,
        },
        {
            "id": "offer-gh200-1",
            "gpu_type": "GH200",
            "gpu_count": 1,
            "cpu_cores": 64,
            "memory_gb": 432,
            "storage_gb": 4096,
            "region": "de/fra/2",
            "deployment_type": "vm",
            "term_only": False,
            "port_mapped": False,
            "hourly_rate": 2.98,
        },
        {
            "id": "offer-h200-global",
            "gpu_type": "H200_nvl",
            "gpu_count": 1,
            "cpu_cores": 16,
            "memory_gb": 256,
            "storage_gb": 1000,
            "region": "global",
            "deployment_type": "vm",
            "term_only": False,
            "port_mapped": False,
            "hourly_rate": 4.49,
        },
        # Filtered out by gpuhunt's RuncrateProvider (non-VM, port-mapped, term-only)
        {
            "id": "offer-container-skip",
            "gpu_type": "A6000",
            "gpu_count": 1,
            "cpu_cores": 6,
            "memory_gb": 48,
            "storage_gb": 256,
            "region": "desmoines-usa-1",
            "deployment_type": "container",
            "term_only": False,
            "port_mapped": False,
            "hourly_rate": 0.5,
        },
        {
            "id": "offer-portmapped-skip",
            "gpu_type": "A6000",
            "gpu_count": 1,
            "cpu_cores": 6,
            "memory_gb": 48,
            "storage_gb": 256,
            "region": "desmoines-usa-1",
            "deployment_type": "vm",
            "term_only": False,
            "port_mapped": True,
            "hourly_rate": 0.55,
        },
        {
            "id": "offer-termonly-skip",
            "gpu_type": "H100",
            "gpu_count": 8,
            "cpu_cores": 128,
            "memory_gb": 1024,
            "storage_gb": 8000,
            "region": "desmoines-usa-1",
            "deployment_type": "vm",
            "term_only": True,
            "port_mapped": False,
            "hourly_rate": 20.0,
        },
    ],
    "meta": {"total": 7},
}


def _make_compute(regions: Optional[list[str]] = None) -> RuncrateCompute:
    return RuncrateCompute(
        RuncrateConfig(
            creds=RuncrateAPIKeyCreds(api_key="rc_live_test"),
            regions=regions,
        )
    )


def _make_offer(
    *,
    name: str = "offer-a6000-1",
    region: str = "desmoines-usa-1",
    price: float = 0.74,
    gpu_name: Optional[str] = "A6000",
    gpu_memory_gib: int = 48,
    gpu_type: str = "A6000",
    cpu_arch: gpuhunt.CPUArchitecture = gpuhunt.CPUArchitecture.X86,
) -> InstanceOfferWithAvailability:
    gpus = [Gpu(name=gpu_name, memory_mib=gpu_memory_gib * 1024)] if gpu_name else []
    return InstanceOfferWithAvailability(
        backend=BackendType.RUNCRATE,
        instance=InstanceType(
            name=name,
            resources=Resources(
                cpus=6,
                memory_mib=48 * 1024,
                gpus=gpus,
                spot=False,
                disk=Disk(size_mib=256 * 1024),
                cpu_arch=cpu_arch,
            ),
        ),
        region=region,
        price=price,
        availability=InstanceAvailability.AVAILABLE,
        backend_data={"gpu_type": gpu_type},
    )


def _instance_config(*, include_user_key: bool = False):
    config = get_instance_configuration()
    config.ssh_keys = [SSHKey(public=PROJECT_KEY)]
    if include_user_key:
        config.ssh_keys.append(SSHKey(public=USER_KEY))
    config.provider_ref = "abcdefgh1234"
    return config


class TestGetOffers:
    def test_loads_direct_ssh_vm_offers_from_gpuhunt_provider(self, http_mock):
        http_mock.get(INSTANCE_TYPES_URL, json=LIVE_TYPES_RESPONSE)
        compute = _make_compute()

        offers = compute.get_all_offers_with_availability(unallocated_resources=False)
        compute.close()

        assert [o.instance.name for o in offers] == [
            "offer-cpu-1",
            "offer-a6000-1",
            "offer-gh200-1",
            "offer-h200-global",
        ]
        assert all(o.availability == InstanceAvailability.AVAILABLE for o in offers)
        by_id = {o.instance.name: o for o in offers}
        assert by_id["offer-a6000-1"].backend_data == {"gpu_type": "A6000"}
        assert by_id["offer-gh200-1"].instance.resources.cpu_arch == gpuhunt.CPUArchitecture.ARM
        assert by_id["offer-h200-global"].region == "global"
        assert by_id["offer-h200-global"].backend_data == {"gpu_type": "H200_nvl"}

    def test_filters_by_configured_regions_including_global(self, http_mock):
        http_mock.get(INSTANCE_TYPES_URL, json=LIVE_TYPES_RESPONSE)
        compute = _make_compute(regions=["Global", "de/fra/2"])

        offers = compute.get_all_offers_with_availability(unallocated_resources=False)
        compute.close()

        assert [(o.instance.name, o.region) for o in offers] == [
            ("offer-gh200-1", "de/fra/2"),
            ("offer-h200-global", "global"),
        ]


class TestCreateInstance:
    def test_creates_vm_with_shim_script_ssh_key_and_provider_ref(self, http_mock):
        http_mock.get(f"{API_URL}/ssh-keys", json={"data": []})
        http_mock.post(
            f"{API_URL}/ssh-keys",
            status_code=201,
            json={
                "data": {
                    "id": "key-1",
                    "name": "dstack-key",
                    "fingerprint": PROJECT_KEY_FINGERPRINT,
                }
            },
        )
        http_mock.post(
            f"{API_URL}/instances",
            status_code=201,
            json={"data": {"id": "inst-123", "name": "dstack-inst", "status": "deploying"}},
        )
        compute = _make_compute()

        jpd = compute.create_instance(
            _make_offer(), _instance_config(include_user_key=True), placement_group=None
        )
        compute.close()

        launch_body = http_mock.last_request.json()
        assert parse_provider_ref_from_name(launch_body["name"]) == "abcdefgh1234"
        assert len(launch_body["name"]) <= MAX_INSTANCE_NAME_LEN
        assert launch_body["instance_type_id"] == "offer-a6000-1"
        assert launch_body["ssh_key_id"] == "key-1"
        assert launch_body["template"] == "ubuntu-devbox"
        assert launch_body["region"] == "desmoines-usa-1"
        assert launch_body["expected_hourly_rate"] == 0.74
        script = launch_body["launch_script"]
        assert PROJECT_KEY.split()[1] in script
        assert USER_KEY.split()[1] in script
        assert "# added by dstack" in script
        assert "dstack-shim-linux-amd64" in script
        assert "dstack-shim.service" in script
        assert "ufw --force reset" not in script

        assert jpd.backend == BackendType.RUNCRATE
        assert jpd.instance_id == "inst-123"
        assert jpd.hostname is None
        assert jpd.username == "root"
        assert jpd.ssh_port == 22
        assert jpd.dockerized is True
        assert RuncrateInstanceBackendData.load(jpd.backend_data).ssh_key_id == "key-1"

    def test_arm_superchip_uses_arm64_shim_and_global_omits_region(self, http_mock):
        http_mock.get(
            f"{API_URL}/ssh-keys",
            json={
                "data": [
                    {
                        "id": "key-existing",
                        "name": "dstack-key",
                        "fingerprint": PROJECT_KEY_FINGERPRINT,
                    }
                ]
            },
        )
        http_mock.post(
            f"{API_URL}/instances",
            status_code=201,
            json={"data": {"id": "inst-arm", "name": "n", "status": "deploying"}},
        )
        offer = _make_offer(
            name="offer-gh200-global",
            region="global",
            price=2.98,
            gpu_name="GH200",
            gpu_memory_gib=96,
            gpu_type="GH200",
            cpu_arch=gpuhunt.CPUArchitecture.ARM,
        )
        compute = _make_compute()

        compute.create_instance(offer, _instance_config(), placement_group=None)
        compute.close()

        launch_body = http_mock.last_request.json()
        assert "region" not in launch_body
        assert "dstack-shim-linux-arm64" in launch_body["launch_script"]

    @pytest.mark.parametrize(
        ("status_code", "error"),
        [
            (503, {"code": "service_unavailable", "message": "No capacity"}),
            (
                409,
                {
                    "code": "conflict",
                    "message": "The price changed",
                    "details": {"reason": "price_changed"},
                },
            ),
            (
                400,
                {
                    "code": "bad_request",
                    "message": 'Selected instance type "offer-a6000-1" is no longer available.',
                },
            ),
        ],
    )
    def test_capacity_errors_become_no_capacity_error(self, http_mock, status_code, error):
        http_mock.get(
            f"{API_URL}/ssh-keys",
            json={"data": [{"id": "key-1", "name": "k", "fingerprint": PROJECT_KEY_FINGERPRINT}]},
        )
        http_mock.post(f"{API_URL}/instances", status_code=status_code, json={"error": error})
        compute = _make_compute()

        with pytest.raises(NoCapacityError):
            compute.create_instance(_make_offer(), _instance_config(), placement_group=None)
        compute.close()

    def test_insufficient_balance_is_not_no_capacity(self, http_mock):
        http_mock.get(
            f"{API_URL}/ssh-keys",
            json={"data": [{"id": "key-1", "name": "k", "fingerprint": PROJECT_KEY_FINGERPRINT}]},
        )
        http_mock.post(
            f"{API_URL}/instances",
            status_code=402,
            json={"error": {"code": "insufficient_credits", "message": "Minimum $10 required"}},
        )
        compute = _make_compute()

        with pytest.raises(RuncrateAPIError) as exc_info:
            compute.create_instance(_make_offer(), _instance_config(), placement_group=None)
        compute.close()
        assert not isinstance(exc_info.value, NoCapacityError)


class TestUpdateProvisioningData:
    def _jpd(self) -> JobProvisioningData:
        return JobProvisioningData(
            backend=BackendType.RUNCRATE,
            instance_type=_make_offer().instance,
            instance_id="inst-123",
            hostname=None,
            internal_ip=None,
            region="desmoines-usa-1",
            price=0.74,
            username="root",
            ssh_port=22,
            dockerized=True,
            backend_data=RuncrateInstanceBackendData(ssh_key_id="key-1").model_dump_json(),
        )

    @pytest.mark.parametrize("status", ["starting", "deploying"])
    def test_waits_while_booting(self, http_mock, status):
        http_mock.get(
            f"{API_URL}/instances/inst-123/status",
            json={"data": {"id": "inst-123", "status": status, "ip": None}},
        )
        compute = _make_compute()
        jpd = self._jpd()

        compute.update_provisioning_data(jpd, PROJECT_KEY, "priv")
        compute.close()

        assert jpd.hostname is None
        assert http_mock.call_count == 1

    def test_sets_ssh_host_and_port_when_running(self, http_mock):
        http_mock.get(
            f"{API_URL}/instances/inst-123/status",
            json={"data": {"id": "inst-123", "status": "running", "ip": "203.0.113.10"}},
        )
        http_mock.get(
            f"{API_URL}/instances/inst-123",
            json={
                "data": {
                    "id": "inst-123",
                    "name": "dstack-inst",
                    "status": "running",
                    "ip": "203.0.113.10",
                    "ssh_host": "203.0.113.10",
                    "ssh_port": 2222,
                }
            },
        )
        compute = _make_compute()
        jpd = self._jpd()

        compute.update_provisioning_data(jpd, PROJECT_KEY, "priv")
        compute.close()

        assert jpd.hostname == "203.0.113.10"
        assert jpd.ssh_port == 2222
        assert jpd.username == "root"

    def test_falls_back_to_ip_and_port_22(self, http_mock):
        http_mock.get(
            f"{API_URL}/instances/inst-123/status",
            json={"data": {"id": "inst-123", "status": "running", "ip": "203.0.113.20"}},
        )
        http_mock.get(
            f"{API_URL}/instances/inst-123",
            json={
                "data": {
                    "id": "inst-123",
                    "name": "dstack-inst",
                    "status": "running",
                    "ip": "203.0.113.20",
                    "ssh_host": None,
                    "ssh_port": None,
                }
            },
        )
        compute = _make_compute()
        jpd = self._jpd()

        compute.update_provisioning_data(jpd, PROJECT_KEY, "priv")
        compute.close()

        assert jpd.hostname == "203.0.113.20"
        assert jpd.ssh_port == 22

    @pytest.mark.parametrize("status", ["error", "terminated"])
    def test_terminal_status_raises_provisioning_error(self, http_mock, status):
        http_mock.get(
            f"{API_URL}/instances/inst-123/status",
            json={"data": {"id": "inst-123", "status": status, "ip": None}},
        )
        compute = _make_compute()

        with pytest.raises(ProvisioningError, match=status):
            compute.update_provisioning_data(self._jpd(), PROJECT_KEY, "priv")
        compute.close()

    def test_missing_instance_raises_provisioning_error(self, http_mock):
        http_mock.get(
            f"{API_URL}/instances/inst-123/status",
            status_code=404,
            json={"error": {"code": "not_found", "message": "Instance not found"}},
        )
        compute = _make_compute()

        with pytest.raises(ProvisioningError, match="not found"):
            compute.update_provisioning_data(self._jpd(), PROJECT_KEY, "priv")
        compute.close()


class TestTerminateAndResourceGroups:
    def test_terminate_deletes_instance_without_deleting_shared_ssh_key(self, http_mock):
        http_mock.delete(f"{API_URL}/instances/inst-123", status_code=204)
        compute = _make_compute()
        backend_data = RuncrateInstanceBackendData(ssh_key_id="key-1").model_dump_json()

        compute.terminate_instance("inst-123", "desmoines-usa-1", backend_data)
        compute.close()

        assert [(r.method, r.url.path) for r in http_mock.request_history] == [
            ("DELETE", "/api/v1/instances/inst-123")
        ]

    def test_lists_active_instances_with_provider_ref(self, http_mock):
        http_mock.get(
            f"{API_URL}/instances",
            json={
                "data": [
                    {
                        "id": "inst-1",
                        "name": "dstack-main-gpu-abcdefgh1234wxyz",
                        "status": "running",
                        "region": "Des Moines, IA, United States",
                        "created_at": "2026-12-24T12:00:00Z",
                    },
                    {
                        "id": "inst-manual",
                        "name": "dstack-manual-box",
                        "status": "running",
                        "region": "Global",
                    },
                    {
                        "id": "inst-dead",
                        "name": "dstack-main-gpu-hgfedcba4321wxyz",
                        "status": "terminated",
                        "region": "Global",
                    },
                ]
            },
        )
        compute = _make_compute()

        listing = compute.list_resource_groups()
        compute.close()

        assert http_mock.last_request.qs == {"search": ["dstack-"]}
        assert listing.resource_groups == [
            ListedResourceGroup(
                backend=BackendType.RUNCRATE,
                owner_type=OwnerType.INSTANCE,
                provider_ref="abcdefgh1234",
                primary_id="inst-1",
                region="Des Moines, IA, United States",
                created_at=datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc),
                description="dstack-main-gpu-abcdefgh1234wxyz",
                backend_data=None,
            )
        ]

    def test_delete_resource_group_deletes_instance(self, http_mock):
        http_mock.delete(f"{API_URL}/instances/inst-1", status_code=204)
        compute = _make_compute()
        group = ListedResourceGroup(
            backend=BackendType.RUNCRATE,
            owner_type=OwnerType.INSTANCE,
            provider_ref="abcdefgh1234",
            primary_id="inst-1",
            region="Des Moines, IA, United States",
            created_at=None,
            description="dstack-main-gpu-abcdefgh1234wxyz",
            backend_data=None,
        )

        compute.delete_resource_group(group)
        compute.close()

        assert [(r.method, r.url.path) for r in http_mock.request_history] == [
            ("DELETE", "/api/v1/instances/inst-1")
        ]
