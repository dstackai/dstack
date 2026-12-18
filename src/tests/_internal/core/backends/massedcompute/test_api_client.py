import traceback

import httpx2
import pytest

from dstack._internal.core.backends.massedcompute.api_client import API_URL, MassedComputeAPIClient
from dstack._internal.core.errors import ComputeError


class TestLaunch:
    @pytest.mark.parametrize("visible", [True, False])
    def test_lost_response(self, http_mock, visible):
        name = "dstack-main-gpu-abcdefgh12345678"
        vm_id = "465e97cc-77cc-47dd-bb7c-1835ee127f9f"
        other = {"name": "other", "uuid": "other-id", "status": "Running"}
        instances = [other]
        if visible:
            instances.append({"name": name, "uuid": vm_id, "status": "Initializing"})
        http_mock.post(f"{API_URL}/instance/launch", exc=httpx2.ReadTimeout)
        http_mock.get(f"{API_URL}/instance", json={"runningInstances": instances})
        client = MassedComputeAPIClient("test-key")

        if visible:
            assert client.launch(name, "gpu_1x_pro_6000_blackwell", "true", "key") == vm_id
        else:
            with pytest.raises(ComputeError, match="ReadTimeout"):
                client.launch(name, "gpu_1x_pro_6000_blackwell", "true", "key")
        assert [r.method for r in http_mock.request_history].count("POST") == 1

    def test_error_has_the_api_message(self, http_mock):
        http_mock.post(
            f"{API_URL}/instance/launch",
            status_code=422,
            json={"message": "'sshKeys' is required", "code": "validation_error"},
        )
        http_mock.get(f"{API_URL}/instance", json={"runningInstances": []})

        with pytest.raises(ComputeError, match="HTTP 422: 'sshKeys' is required"):
            MassedComputeAPIClient("test-key").launch("name", "cpu_mini_amd_epyc", "true", "key")


class TestDeleteSSHKey:
    def test_accepts_a_missing_key(self, http_mock):
        http_mock.delete(
            f"{API_URL}/ssh-keys/key-id",
            status_code=404,
            json={"message": "No SSH key with id 'key-id'", "code": "not_found"},
        )

        MassedComputeAPIClient("test-key").delete_ssh_key("key-id")


class TestGetInstance:
    def test_invalid_response_keeps_password_out_of_traceback(self, http_mock):
        http_mock.get(
            f"{API_URL}/instance/vm-id",
            json={"runningInstances": [{"uuid": "vm-id", "password": "vm-login-secret"}]},
        )
        with pytest.raises(ComputeError, match="Unexpected response") as result:
            MassedComputeAPIClient("test-key").get_instance("vm-id")

        assert "vm-login-secret" not in "".join(traceback.format_exception(result.value))
