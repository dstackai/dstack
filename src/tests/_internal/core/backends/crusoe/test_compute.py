import pytest

from dstack._internal.core.backends.crusoe.compute import CrusoeCompute, CrusoeInstanceBackendData
from dstack._internal.core.backends.crusoe.models import CrusoeAccessKeyCreds, CrusoeConfig
from dstack._internal.core.backends.crusoe.resources import API_URL, API_VERSION
from dstack._internal.core.errors import BackendError, NotYetTerminated

PROJECT_URL = f"{API_URL}{API_VERSION}/projects/project"
VM_URL = f"{PROJECT_URL}/compute/vms/instances/vm"
DISK_URL = f"{PROJECT_URL}/storage/disks/disk"
BACKEND_DATA = CrusoeInstanceBackendData(data_disk_id="disk").model_dump_json()


@pytest.fixture
def compute() -> CrusoeCompute:
    creds = CrusoeAccessKeyCreds(access_key="test", secret_key="test")
    return CrusoeCompute(CrusoeConfig(project_id="project", creds=creds))


class TestTerminateInstance:
    def test_api_error_is_not_treated_as_terminated(self, http_mock, compute):
        http_mock.get(VM_URL, status_code=500, json={"message": "internal"})
        with pytest.raises(BackendError, match="500"):
            compute.terminate_instance("vm", "us-east1-a", BACKEND_DATA)

    def test_waits_until_vm_and_data_disk_are_deleted(self, http_mock, compute):
        http_mock.get(VM_URL, json={"state": "STATE_RUNNING"})
        http_mock.delete(VM_URL, json={"operation": {}})
        with pytest.raises(NotYetTerminated):
            compute.terminate_instance("vm", "us-east1-a", BACKEND_DATA)

        http_mock.get(VM_URL, status_code=404, json={"code": "not_found"})
        http_mock.delete(DISK_URL, json={"operation": {}})
        with pytest.raises(NotYetTerminated):
            compute.terminate_instance("vm", "us-east1-a", BACKEND_DATA)

        http_mock.delete(DISK_URL, status_code=404, json={"code": "not_found"})
        compute.terminate_instance("vm", "us-east1-a", BACKEND_DATA)
