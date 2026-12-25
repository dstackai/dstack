import httpx2
import pytest

from dstack._internal.core.backends.runcrate.api_client import (
    API_URL,
    CREATE_TIMEOUT,
    RuncrateAPIClient,
    RuncrateAPIError,
    RuncrateCapacityError,
    _parse_ssh_public_key,
)
from dstack._internal.core.errors import BackendInvalidCredentialsError, ComputeError

PROJECT_KEY = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAINOmx0T+hBRaJ6jCi21ZYe2NW3EZS8e0Mdwl+yZJt+kD project"
)
_, _, PROJECT_KEY_FINGERPRINT = _parse_ssh_public_key(PROJECT_KEY)


def _ok(data):
    return {"data": data}


def _err(code: str, message: str = "error", details=None):
    error = {"code": code, "message": message}
    if details is not None:
        error["details"] = details
    return {"error": error}


class TestValidateApiKey:
    def test_valid_key_sends_auth_and_user_agent(self, http_mock):
        http_mock.get(
            f"{API_URL}/billing/balance",
            json=_ok({"creditsBalance": 50.0, "activeUsageCost": 0.0}),
        )

        assert RuncrateAPIClient("rc_live_secret").validate_api_key() is True
        assert http_mock.last_request.headers["Authorization"] == "Bearer rc_live_secret"
        assert http_mock.last_request.headers["User-Agent"].startswith("dstack/")

    @pytest.mark.parametrize(
        ("status_code", "code"),
        [(401, "unauthorized"), (403, "forbidden")],
    )
    def test_rejected_key_returns_false(self, http_mock, status_code, code):
        http_mock.get(
            f"{API_URL}/billing/balance",
            status_code=status_code,
            json=_err(code, "Key rejected"),
        )
        http_mock.get(
            f"{API_URL}/instances",
            status_code=status_code,
            json=_err(code, "Key rejected"),
        )

        assert RuncrateAPIClient("rc_live_bad").validate_api_key() is False
        with pytest.raises(BackendInvalidCredentialsError, match="Key rejected"):
            RuncrateAPIClient("rc_live_bad").list_instances()

    def test_transient_server_error_propagates(self, http_mock):
        http_mock.get(
            f"{API_URL}/billing/balance",
            status_code=503,
            json=_err("service_unavailable", "Temporary outage"),
        )

        with pytest.raises(RuncrateAPIError, match="Temporary outage"):
            RuncrateAPIClient("rc_live_secret").validate_api_key()


class TestEnsureSshKey:
    def test_reuses_existing_key_matched_by_fingerprint(self, http_mock):
        http_mock.get(
            f"{API_URL}/ssh-keys",
            json=_ok(
                [
                    {
                        "id": "key-existing",
                        "name": "other-name",
                        "fingerprint": PROJECT_KEY_FINGERPRINT,
                        "type": "ED25519",
                    }
                ]
            ),
        )

        key_id = RuncrateAPIClient("k").ensure_ssh_key(PROJECT_KEY + "-different-comment")

        assert key_id == "key-existing"
        assert http_mock.call_count == 1

    def test_registers_new_key_when_missing(self, http_mock):
        http_mock.get(f"{API_URL}/ssh-keys", json=_ok([]))
        http_mock.post(
            f"{API_URL}/ssh-keys",
            status_code=201,
            json=_ok(
                {
                    "id": "key-new",
                    "name": "dstack-123",
                    "fingerprint": PROJECT_KEY_FINGERPRINT,
                }
            ),
        )

        key_id = RuncrateAPIClient("k").ensure_ssh_key(PROJECT_KEY)

        assert key_id == "key-new"
        body = http_mock.last_request.json()
        assert body["name"].startswith("dstack-")
        assert body["public_key"] == " ".join(PROJECT_KEY.split()[:2])
        assert body["type"] == "ED25519"

    def test_reuses_key_after_concurrent_409_conflict(self, http_mock):
        http_mock.get(
            f"{API_URL}/ssh-keys",
            [
                {"json": _ok([])},
                {
                    "json": _ok(
                        [
                            {
                                "id": "key-raced",
                                "name": "dstack-raced",
                                "fingerprint": PROJECT_KEY_FINGERPRINT,
                            }
                        ]
                    )
                },
            ],
        )
        http_mock.post(
            f"{API_URL}/ssh-keys",
            status_code=409,
            json=_err("conflict", "An SSH key with this name or fingerprint already exists"),
        )

        assert RuncrateAPIClient("k").ensure_ssh_key(PROJECT_KEY) == "key-raced"
        assert [r.method for r in http_mock.request_history] == ["GET", "POST", "GET"]

    @pytest.mark.parametrize(
        "bad_key",
        [
            "",
            "ssh-ed25519",
            "not-a-key AAAA",
            "ssh-ed25519 !!!not-base64!!!",
            f"{PROJECT_KEY}\n{PROJECT_KEY}",
        ],
    )
    def test_rejects_invalid_public_key_before_network_call(self, http_mock, bad_key):
        with pytest.raises(ComputeError):
            RuncrateAPIClient("k").ensure_ssh_key(bad_key)
        assert not http_mock.called


class TestCreateInstance:
    def test_sends_offer_payload_idempotency_key_and_timeout(self, http_mock):
        http_mock.post(
            f"{API_URL}/instances",
            status_code=201,
            json=_ok({"id": "inst-1", "name": "dstack-job", "status": "deploying"}),
        )

        instance = RuncrateAPIClient("k").create_instance(
            name="dstack-job",
            instance_type_id="offer-a6000-1",
            ssh_key_id="key-1",
            launch_script="#!/bin/bash\necho ok\n",
            expected_hourly_rate=0.74,
            region="desmoines-usa-1",
        )

        assert instance.id == "inst-1"
        assert instance.status == "deploying"
        assert http_mock.last_request.json() == {
            "name": "dstack-job",
            "instance_type_id": "offer-a6000-1",
            "ssh_key_id": "key-1",
            "template": "ubuntu-devbox",
            "launch_script": "#!/bin/bash\necho ok\n",
            "expected_hourly_rate": 0.74,
            "region": "desmoines-usa-1",
        }
        assert http_mock.last_request.headers["Idempotency-Key"]
        assert set(http_mock.last_request.timeout.values()) == {CREATE_TIMEOUT}

    @pytest.mark.parametrize("region", [None, "global", "Global"])
    def test_omits_region_for_global_or_unset(self, http_mock, region):
        http_mock.post(
            f"{API_URL}/instances",
            status_code=201,
            json=_ok({"id": "inst-1", "name": "n", "status": "deploying"}),
        )

        RuncrateAPIClient("k").create_instance(
            name="n",
            instance_type_id="offer-1",
            ssh_key_id="key-1",
            launch_script="true",
            expected_hourly_rate=1.0,
            region=region,
        )

        assert "region" not in http_mock.last_request.json()

    @pytest.mark.parametrize(
        ("status_code", "body"),
        [
            (503, _err("service_unavailable", "No availability found")),
            (
                409,
                _err(
                    "conflict",
                    "The price changed",
                    details={"reason": "price_changed", "hourly_rate_usd": 1.2},
                ),
            ),
            (
                400,
                _err(
                    "bad_request",
                    'Selected instance type "offer-1" is no longer available.',
                ),
            ),
        ],
    )
    def test_maps_capacity_and_stale_offer_errors(self, http_mock, status_code, body):
        http_mock.post(f"{API_URL}/instances", status_code=status_code, json=body)

        with pytest.raises(RuncrateCapacityError):
            RuncrateAPIClient("k").create_instance(
                name="n",
                instance_type_id="offer-1",
                ssh_key_id="key-1",
                launch_script="true",
                expected_hourly_rate=1.0,
            )

    def test_insufficient_credits_is_not_capacity_error(self, http_mock):
        http_mock.post(
            f"{API_URL}/instances",
            status_code=402,
            json=_err("insufficient_credits", "Insufficient balance ($2.00)."),
        )

        with pytest.raises(RuncrateAPIError) as exc_info:
            RuncrateAPIClient("k").create_instance(
                name="n",
                instance_type_id="offer-1",
                ssh_key_id="key-1",
                launch_script="true",
                expected_hourly_rate=1.0,
            )
        assert not isinstance(exc_info.value, RuncrateCapacityError)
        assert exc_info.value.status_code == 402
        assert exc_info.value.code == "insufficient_credits"

    @pytest.mark.parametrize("visible", [True, False])
    def test_lost_response_reconciles_by_unique_name(self, http_mock, visible):
        name = "dstack-main-gpu-abcdefgh12345678"
        instances = [{"id": "other-id", "name": "other", "status": "running"}]
        if visible:
            instances.append({"id": "inst-recovered", "name": name, "status": "deploying"})
        http_mock.post(f"{API_URL}/instances", exc=httpx2.ReadTimeout)
        http_mock.get(f"{API_URL}/instances", json=_ok(instances))

        if visible:
            instance = RuncrateAPIClient("k").create_instance(
                name=name,
                instance_type_id="offer-1",
                ssh_key_id="key-1",
                launch_script="true",
                expected_hourly_rate=1.0,
            )
            assert instance.id == "inst-recovered"
        else:
            with pytest.raises(RuncrateAPIError, match="ReadTimeout"):
                RuncrateAPIClient("k").create_instance(
                    name=name,
                    instance_type_id="offer-1",
                    ssh_key_id="key-1",
                    launch_script="true",
                    expected_hourly_rate=1.0,
                )
        assert [r.method for r in http_mock.request_history] == ["POST", "GET"]
        assert http_mock.request_history[1].qs == {"search": [name]}


class TestInstancesLifecycle:
    def test_get_instance_and_status_return_none_on_404(self, http_mock):
        http_mock.get(f"{API_URL}/instances/missing", status_code=404, json=_err("not_found"))
        http_mock.get(
            f"{API_URL}/instances/missing/status", status_code=404, json=_err("not_found")
        )

        client = RuncrateAPIClient("k")
        assert client.get_instance("missing") is None
        assert client.get_instance_status("missing") is None

    def test_delete_instance_accepts_204_404_and_202_paid_window(self, http_mock):
        http_mock.delete(
            f"{API_URL}/instances/inst-1",
            [
                {"status_code": 204},
                {"status_code": 404, "json": _err("not_found")},
                {
                    "status_code": 202,
                    "json": _ok(
                        {
                            "id": "inst-1",
                            "ended": False,
                            "code": "PAID_WINDOW",
                            "ends_at": "2026-12-25T10:00:00Z",
                            "message": "Kept until paid time ends",
                        }
                    ),
                },
            ],
        )

        client = RuncrateAPIClient("k")
        client.delete_instance("inst-1")
        client.delete_instance("inst-1")
        client.delete_instance("inst-1")

        assert http_mock.call_count == 3

    def test_unexpected_response_shape_raises_api_error(self, http_mock):
        http_mock.get(f"{API_URL}/instances/inst-1", json={"unexpected": True})

        with pytest.raises(RuncrateAPIError, match="Unexpected response"):
            RuncrateAPIClient("k").get_instance("inst-1")
