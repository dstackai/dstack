import pytest

from dstack._internal.core.backends.everxcloud.api_client import (
    EVERXCLOUD_API_URL,
    EverXCloudApiClient,
    EverXCloudApiError,
    EverXCloudCapacityError,
)
from dstack._internal.core.errors import BackendInvalidCredentialsError

API = EVERXCLOUD_API_URL


def _ok(data, **meta):
    return {"success": True, "data": data, "meta": meta}


def _error(code, message="msg"):
    return {"success": False, "error": {"code": code, "message": message, "request_id": "r1"}}


class TestValidateApiKey:
    def test_valid_key(self, http_mock):
        http_mock.get(f"{API}/v1/instances", json=_ok([]))

        assert EverXCloudApiClient("sk_live_x").validate_api_key() is True
        assert http_mock.last_request.headers["Authorization"] == "Bearer sk_live_x"
        assert http_mock.last_request.headers["User-Agent"].startswith("dstack/")

    def test_invalid_key(self, http_mock):
        http_mock.get(f"{API}/v1/instances", status_code=401, json=_error("invalid_api_key"))

        assert EverXCloudApiClient("bad").validate_api_key() is False
        with pytest.raises(BackendInvalidCredentialsError):
            EverXCloudApiClient("bad").list_instances()


class TestEnsureSshKey:
    def test_reuses_registered_key(self, http_mock):
        http_mock.get(
            f"{API}/v1/ssh-keys",
            json=_ok([{"id": "k1", "name": "x", "public_key": "ssh-ed25519 AAAA comment"}]),
        )

        key_id = EverXCloudApiClient("k").ensure_ssh_key("ssh-ed25519 AAAA other-comment")

        assert key_id == "k1"
        assert http_mock.call_count == 1

    def test_registers_new_key(self, http_mock):
        http_mock.get(f"{API}/v1/ssh-keys", json=_ok([]))
        http_mock.post(f"{API}/v1/ssh-keys", status_code=201, json=_ok({"id": "k2"}))

        key_id = EverXCloudApiClient("k").ensure_ssh_key("ssh-ed25519 BBBB")

        assert key_id == "k2"
        body = http_mock.last_request.json()
        assert body["public_key"] == "ssh-ed25519 BBBB"
        assert body["name"].startswith("dstack-")
        assert http_mock.last_request.headers["Idempotency-Key"]


class TestCreateInstance:
    def test_sends_offer_and_template(self, http_mock):
        http_mock.post(f"{API}/v1/instances", status_code=202, json=_ok({"id": "i1"}))

        instance = EverXCloudApiClient("k").create_instance(
            offer_id="o1",
            price_micro=450000,
            ssh_key_id="k1",
            name="dstack-job",
            template_id="ubuntu-cuda",
            startup_script="echo hi",
            interruptible=False,
        )

        assert instance == {"id": "i1"}
        assert http_mock.last_request.json() == {
            "offer_id": "o1",
            "expected_hourly_price_micro": 450000,
            "currency": "USD",
            "template_id": "ubuntu-cuda",
            "ssh_key_id": "k1",
            "name": "dstack-job",
            "startup_script": "echo hi",
        }

    def test_interruptible_and_custom_image(self, http_mock):
        http_mock.post(f"{API}/v1/instances", status_code=202, json=_ok({"id": "i1"}))

        EverXCloudApiClient("k").create_instance(
            offer_id="o1",
            price_micro=1,
            ssh_key_id="k1",
            name="n",
            custom_image="docker.io/library/ubuntu:24.04",
            startup_script="x",
            interruptible=True,
        )

        body = http_mock.last_request.json()
        assert body["mode"] == "interruptible"
        assert body["custom_image"] == "docker.io/library/ubuntu:24.04"
        assert "template_id" not in body

    @pytest.mark.parametrize("code", ["capacity_unavailable", "price_changed"])
    def test_conflict_means_offer_is_gone(self, http_mock, code):
        http_mock.post(f"{API}/v1/instances", status_code=409, json=_error(code, "gone"))

        with pytest.raises(EverXCloudCapacityError, match="gone"):
            EverXCloudApiClient("k").create_instance(
                offer_id="o1", price_micro=1, ssh_key_id="k", name="n", template_id="t"
            )

    def test_other_errors_carry_code(self, http_mock):
        http_mock.post(f"{API}/v1/instances", status_code=402, json=_error("insufficient_funds"))

        with pytest.raises(EverXCloudApiError) as exc_info:
            EverXCloudApiClient("k").create_instance(
                offer_id="o1", price_micro=1, ssh_key_id="k", name="n", template_id="t"
            )
        assert exc_info.value.code == "insufficient_funds"


class TestInstances:
    def test_get_missing_instance(self, http_mock):
        http_mock.get(f"{API}/v1/instances/i1", status_code=404, json=_error("not_found"))

        assert EverXCloudApiClient("k").get_instance("i1") is None

    def test_delete_is_idempotent_and_ignores_missing(self, http_mock):
        http_mock.delete(f"{API}/v1/instances/i1", status_code=404, json=_error("not_found"))

        EverXCloudApiClient("k").delete_instance("i1")

        assert http_mock.last_request.headers["Idempotency-Key"]

    def test_list_instances_filters_by_prefix_and_paginates(self, http_mock):
        http_mock.get(
            f"{API}/v1/instances",
            [
                {
                    "json": _ok(
                        [{"id": "1", "name": "dstack-a"}, {"id": "2", "name": "sky-b"}],
                        next_cursor="c",
                    )
                },
                {"json": _ok([{"id": "3", "name": "dstack-c"}], next_cursor=None)},
            ],
        )

        instances = EverXCloudApiClient("k").list_instances(name_prefix="dstack-")

        assert [i["id"] for i in instances] == ["1", "3"]
        assert http_mock.request_history[0].qs["name_prefix"] == ["dstack-"]
        assert http_mock.request_history[1].qs["cursor"] == ["c"]


class TestAddInstanceSshKey:
    @pytest.mark.parametrize(["status_code", "status"], [(200, "added"), (202, "pending")])
    def test_attaches_key(self, http_mock, status_code, status):
        http_mock.post(
            f"{API}/v1/instances/i1/ssh-keys",
            status_code=status_code,
            json=_ok({"status": status}),
        )

        assert EverXCloudApiClient("k").add_instance_ssh_key("i1", "k1") == status
        assert http_mock.last_request.json() == {"ssh_key_id": "k1"}
        assert http_mock.last_request.headers["Idempotency-Key"]

    def test_unsupported_instance_raises_api_error(self, http_mock):
        http_mock.post(
            f"{API}/v1/instances/i1/ssh-keys",
            status_code=409,
            json=_error("ssh_key_unsupported"),
        )

        with pytest.raises(EverXCloudApiError) as exc_info:
            EverXCloudApiClient("k").add_instance_ssh_key("i1", "k1")
        assert exc_info.value.code == "ssh_key_unsupported"
