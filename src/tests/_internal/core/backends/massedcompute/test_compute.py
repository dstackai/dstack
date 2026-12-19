from datetime import datetime, timezone

import pytest

from dstack._internal.core.backends.massedcompute.api_client import API_URL
from dstack._internal.core.backends.massedcompute.compute import (
    MassedComputeCompute,
    MassedComputeInstanceBackendData,
    MassedComputeResourceGroupBackendData,
)
from dstack._internal.core.backends.massedcompute.models import (
    MassedComputeConfig,
    MassedComputeCreds,
)
from dstack._internal.core.errors import ComputeError, NotYetTerminated
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.backends.orphans import ListedResourceGroup, OwnerType
from dstack._internal.core.models.instances import SSHKey
from dstack._internal.server.testing.common import (
    get_instance_configuration,
    get_instance_offer_with_availability,
)

PROJECT_KEY = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAINOmx0T+hBRaJ6jCi21ZYe2NW3EZS8e0Mdwl+yZJt+kD project"
)


@pytest.fixture
def compute() -> MassedComputeCompute:
    return MassedComputeCompute(MassedComputeConfig(creds=MassedComputeCreds(api_key="test")))


class TestCreateInstance:
    def test_launches_with_a_per_instance_ssh_key(self, http_mock, compute):
        http_mock.post(
            f"{API_URL}/ssh-keys", status_code=201, json={"sshKey": {"id": "key-id", "name": "n"}}
        )
        http_mock.post(
            f"{API_URL}/instance/launch",
            status_code=202,
            json={"response": "465e97cc-77cc-47dd-bb7c-1835ee127f9f"},
        )

        provisioning_data = compute.create_instance(
            get_instance_offer_with_availability(backend=BackendType.MASSEDCOMPUTE),
            _instance_configuration(),
            None,
        )

        add, launch = [r.json() for r in http_mock.request_history]
        assert add == {
            "name": launch["instanceName"].replace("-", " "),
            "publicKey": PROJECT_KEY,
        }
        assert launch["sshKeys"] == [add["name"]]
        backend_data = MassedComputeInstanceBackendData.load(provisioning_data.backend_data)
        assert backend_data.ssh_key_id == "key-id"

    def test_deletes_the_ssh_key_if_the_launch_fails(self, http_mock, compute):
        http_mock.post(
            f"{API_URL}/ssh-keys", status_code=201, json={"sshKey": {"id": "key-id", "name": "n"}}
        )
        http_mock.post(f"{API_URL}/instance/launch", status_code=503)
        http_mock.get(f"{API_URL}/instance", json={"runningInstances": []})
        http_mock.delete(f"{API_URL}/ssh-keys/key-id", json={"result": {}})

        with pytest.raises(ComputeError):
            compute.create_instance(
                get_instance_offer_with_availability(backend=BackendType.MASSEDCOMPUTE),
                _instance_configuration(),
                None,
            )

        assert http_mock.last_request.method == "DELETE"


class TestTerminateInstance:
    def test_waits_for_disappearance_and_accepts_repeated_calls(self, http_mock, compute):
        vm = {"uuid": "vm-id", "name": "vm", "status": "Stopped"}
        http_mock.get(
            f"{API_URL}/instance/vm-id",
            [
                {"json": {"runningInstances": [vm]}},
                {"json": {"runningInstances": []}},
            ],
        )
        http_mock.post(f"{API_URL}/instance/terminate", status_code=202)
        http_mock.delete(
            f"{API_URL}/ssh-keys/key-id", [{"json": {"result": {}}}, {"status_code": 404}]
        )
        backend_data = MassedComputeInstanceBackendData(ssh_key_id="key-id").model_dump_json()

        # A stopped VM on MassedCompute is still billable.
        with pytest.raises(NotYetTerminated):
            compute.terminate_instance("vm-id", "any", backend_data)
        # The SSH key is deleted only when the VM is gone.
        assert http_mock.last_request.method == "POST"
        compute.terminate_instance("vm-id", "any", backend_data)
        compute.terminate_instance("vm-id", "any", backend_data)

        (terminate,) = [r for r in http_mock.request_history if r.method == "POST"]
        assert terminate.json() == {"instanceUuids": ["vm-id"]}
        assert [r.method for r in http_mock.request_history].count("DELETE") == 2


class TestListResourceGroups:
    def test_lists_instances_and_ssh_keys_with_a_provider_ref(self, http_mock, compute):
        vm = {
            "uuid": "vm-id",
            "name": "dstack-main-gpu-abcdefgh12345678",
            "status": "Running",
            "created": "2026-11-25T14:48:48.000Z",
        }
        terminating_vm = {
            "uuid": "terminating-vm",
            "name": "dstack-main-gpu-hgfedcba87654321",
            "status": "Terminating",
        }
        http_mock.get(
            f"{API_URL}/instance",
            json={
                "runningInstances": [
                    vm,
                    terminating_vm,
                    {**vm, "name": "manual", "uuid": "another-vm"},
                ]
            },
        )
        http_mock.get(
            f"{API_URL}/ssh-keys",
            json={
                "sshKeys": [
                    {"id": "vm-key", "name": "dstack main gpu abcdefgh12345678"},
                    {"id": "terminating-vm-key", "name": "dstack main gpu hgfedcba87654321"},
                    {"id": "left-key", "name": "dstack main cpu ijklmnop12345678"},
                    {"id": "manual-key", "name": "manual"},
                ]
            },
        )

        owned, terminating, left = compute.list_resource_groups().resource_groups

        assert owned.owner_type == OwnerType.INSTANCE
        assert owned.provider_ref == "abcdefgh1234"
        assert owned.primary_id == "vm-id"
        assert owned.created_at == datetime(2026, 11, 25, 14, 48, 48, tzinfo=timezone.utc)
        assert _group_backend_data(owned) == MassedComputeResourceGroupBackendData(
            instance_id="vm-id", ssh_key_id="vm-key"
        )
        assert terminating.primary_id is None
        assert _group_backend_data(terminating) == MassedComputeResourceGroupBackendData(
            instance_id="terminating-vm", ssh_key_id="terminating-vm-key"
        )
        assert left.provider_ref == "ijklmnop1234"
        assert left.primary_id is None
        assert _group_backend_data(left) == MassedComputeResourceGroupBackendData(
            ssh_key_id="left-key"
        )


class TestDeleteResourceGroup:
    def test_deletes_the_ssh_key_left_without_an_instance(self, http_mock, compute):
        http_mock.delete(f"{API_URL}/ssh-keys/left-key", json={"result": {}})
        group = ListedResourceGroup(
            backend=BackendType.MASSEDCOMPUTE,
            owner_type=OwnerType.INSTANCE,
            provider_ref="ijklmnop1234",
            primary_id=None,
            region="any",
            created_at=None,
            description="SSH key dstack main cpu ijklmnop12345678",
            backend_data=MassedComputeResourceGroupBackendData(
                ssh_key_id="left-key"
            ).model_dump_json(),
        )

        compute.delete_resource_group(group)

        assert http_mock.last_request.method == "DELETE"


def _instance_configuration():
    instance_config = get_instance_configuration()
    instance_config.ssh_keys = [SSHKey(public=PROJECT_KEY)]
    instance_config.provider_ref = "abcdefgh1234"
    return instance_config


def _group_backend_data(group: ListedResourceGroup) -> MassedComputeResourceGroupBackendData:
    assert group.backend_data is not None
    return MassedComputeResourceGroupBackendData.model_validate_json(group.backend_data)
