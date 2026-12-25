import base64
import binascii
import hashlib
import uuid
from typing import Any, Optional, TypeVar
from urllib.parse import quote

import httpx2
from pydantic import AwareDatetime, ValidationError

from dstack._internal.core.errors import (
    BackendInvalidCredentialsError,
    ComputeError,
    ComputeResourceNotFoundError,
)
from dstack._internal.core.models.common import CoreModel, validate_json_extra_ignore
from dstack._internal.utils.http import HTTPClient
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)

API_URL = "https://www.runcrate.ai/api/v1"
DEFAULT_TIMEOUT = 30
STATUS_TIMEOUT = 60
CREATE_TIMEOUT = 120
DELETE_TIMEOUT = 120

_CAPACITY_ERROR_CODES = frozenset(
    {
        "no_capacity",
        "offer_gone",
        "option_unavailable",
        "out_of_stock",
        "price_changed",
    }
)

_T = TypeVar("_T", bound=CoreModel)


class RuncrateAPIError(ComputeError):
    def __init__(
        self,
        message: str,
        *,
        code: Optional[str] = None,
        status_code: Optional[int] = None,
        details: Optional[dict[str, Any]] = None,
    ):
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.details = details


class RuncrateCapacityError(RuncrateAPIError):
    """The selected offer is no longer available, out of capacity, or changed in price."""


class RuncrateSSHKey(CoreModel):
    id: str
    name: str
    fingerprint: Optional[str] = None


class RuncrateInstance(CoreModel):
    id: str
    name: str
    status: str
    region: Optional[str] = None
    ip: Optional[str] = None
    ssh_host: Optional[str] = None
    ssh_port: Optional[int] = None
    created_at: Optional[AwareDatetime] = None


class RuncrateInstanceStatus(CoreModel):
    id: str
    status: str
    ip: Optional[str] = None


class _SSHKeysResponse(CoreModel):
    data: list[RuncrateSSHKey]


class _SSHKeyResponse(CoreModel):
    data: RuncrateSSHKey


class _InstancesResponse(CoreModel):
    data: list[RuncrateInstance]


class _InstanceResponse(CoreModel):
    data: RuncrateInstance


class _InstanceStatusResponse(CoreModel):
    data: RuncrateInstanceStatus


class _DeleteAcceptedData(CoreModel):
    id: Optional[str] = None
    ended: Optional[bool] = None
    ends_at: Optional[str] = None
    message: Optional[str] = None


class _DeleteAcceptedResponse(CoreModel):
    data: _DeleteAcceptedData


class RuncrateAPIClient:
    def __init__(self, api_key: str, api_url: str = API_URL):
        self._client = HTTPClient(
            base_url=api_url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=DEFAULT_TIMEOUT,
            follow_redirects=False,
        )

    def close(self) -> None:
        self._client.close()

    def validate_api_key(self) -> bool:
        """
        Return `False` when the API key is rejected (401/403).
        Propagate transport and server errors so transient outages are not reported as bad creds.
        """
        try:
            self._request("GET", "/billing/balance")
        except BackendInvalidCredentialsError:
            return False
        return True

    def list_ssh_keys(self) -> list[RuncrateSSHKey]:
        response = self._request("GET", "/ssh-keys")
        return _parse_response(_SSHKeysResponse, response).data

    def ensure_ssh_key(self, public_key: str) -> str:
        """
        Return the ID of the workspace SSH key matching `public_key`, registering it if needed.

        Runcrate enforces unique SSH key fingerprints per workspace (returning HTTP 409 on
        duplicate fingerprints), so the project key is registered once and reused across
        instances rather than created and deleted per instance.
        """
        canonical_key, key_type, fingerprint = _parse_ssh_public_key(public_key)
        existing_id = self._find_ssh_key_by_fingerprint(fingerprint)
        if existing_id is not None:
            return existing_id

        digest = hashlib.sha256(canonical_key.encode("utf-8")).hexdigest()[:12]
        payload = {
            "name": f"dstack-{digest}",
            "public_key": canonical_key,
            "type": key_type,
        }
        try:
            response = self._request("POST", "/ssh-keys", json=payload)
        except RuncrateAPIError as e:
            if e.status_code == 409:
                # Another concurrent launch in the same workspace registered this key first.
                existing_id = self._find_ssh_key_by_fingerprint(fingerprint)
                if existing_id is not None:
                    return existing_id
            raise
        return _parse_response(_SSHKeyResponse, response).data.id

    def create_instance(
        self,
        *,
        name: str,
        instance_type_id: str,
        ssh_key_id: str,
        launch_script: str,
        expected_hourly_rate: float,
        region: Optional[str] = None,
        template: str = "ubuntu-devbox",
        idempotency_key: Optional[str] = None,
    ) -> RuncrateInstance:
        """
        Launch an on-demand VM by its `instance_type_id` slug from `/api/v1/instances/types`.

        If the HTTP response is lost to a transport error after sending, reconcile by looking up
        the unique instance name before propagating the error so created VMs are not leaked.
        """
        payload: dict[str, Any] = {
            "name": name,
            "instance_type_id": instance_type_id,
            "ssh_key_id": ssh_key_id,
            "template": template,
            "launch_script": launch_script,
            "expected_hourly_rate": expected_hourly_rate,
        }
        if region is not None and region.strip() and region.strip().lower() != "global":
            payload["region"] = region.strip()
        headers = {"Idempotency-Key": idempotency_key or uuid.uuid4().hex}
        try:
            response = self._request(
                "POST",
                "/instances",
                json=payload,
                headers=headers,
                timeout=CREATE_TIMEOUT,
                capacity_errors=True,
            )
            return _parse_response(_InstanceResponse, response).data
        except RuncrateAPIError as e:
            if e.status_code is not None:
                raise
            # Transport failure (e.g. ReadTimeout): check whether the instance was created.
            try:
                matches = [inst for inst in self.list_instances(search=name) if inst.name == name]
            except Exception:
                raise e from None
            if len(matches) == 1:
                return matches[0]
            raise

    def list_instances(self, search: Optional[str] = None) -> list[RuncrateInstance]:
        params = {"search": search} if search is not None else None
        response = self._request("GET", "/instances", params=params)
        return _parse_response(_InstancesResponse, response).data

    def get_instance(self, instance_id: str) -> Optional[RuncrateInstance]:
        try:
            response = self._request("GET", f"/instances/{quote(instance_id, safe='')}")
        except ComputeResourceNotFoundError:
            return None
        return _parse_response(_InstanceResponse, response).data

    def get_instance_status(self, instance_id: str) -> Optional[RuncrateInstanceStatus]:
        try:
            response = self._request(
                "GET",
                f"/instances/{quote(instance_id, safe='')}/status",
                timeout=STATUS_TIMEOUT,
            )
        except ComputeResourceNotFoundError:
            return None
        return _parse_response(_InstanceStatusResponse, response).data

    def delete_instance(self, instance_id: str) -> None:
        try:
            response = self._request(
                "DELETE",
                f"/instances/{quote(instance_id, safe='')}",
                timeout=DELETE_TIMEOUT,
            )
        except ComputeResourceNotFoundError:
            return
        if response.status_code == 202:
            try:
                accepted = validate_json_extra_ignore(_DeleteAcceptedResponse, response.content)
            except ValidationError:
                return
            if accepted.data.ended is False:
                logger.info(
                    "Runcrate instance %s is within its minimum paid window and scheduled to end at %s",
                    instance_id,
                    accepted.data.ends_at or "window close",
                )

    def _find_ssh_key_by_fingerprint(self, fingerprint: str) -> Optional[str]:
        for key in self.list_ssh_keys():
            if key.fingerprint == fingerprint:
                return key.id
        return None

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict[str, str]] = None,
        json: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
        timeout: Optional[float] = None,
        capacity_errors: bool = False,
    ) -> httpx2.Response:
        kwargs: dict[str, Any] = {}
        if params is not None:
            kwargs["params"] = params
        if json is not None:
            kwargs["json"] = json
        if headers is not None:
            kwargs["headers"] = headers
        if timeout is not None:
            kwargs["timeout"] = timeout
        try:
            response = self._client.request(method, path, **kwargs)
        except httpx2.HTTPError as e:
            raise RuncrateAPIError(
                f"Runcrate {method} {path} failed: {type(e).__name__}: {e}"
            ) from e

        if response.is_success:
            return response

        code, message, details = _parse_error(response)
        if response.status_code in (401, 403):
            raise BackendInvalidCredentialsError(message)
        if capacity_errors and _is_capacity_error(response.status_code, code, message, details):
            raise RuncrateCapacityError(
                message,
                code=code,
                status_code=response.status_code,
                details=details,
            )
        if response.status_code == 404:
            raise ComputeResourceNotFoundError(message)
        raise RuncrateAPIError(
            message,
            code=code,
            status_code=response.status_code,
            details=details,
        )


def _parse_response(model: type[_T], response: httpx2.Response) -> _T:
    try:
        return validate_json_extra_ignore(model, response.content)
    except ValidationError as e:
        raise RuncrateAPIError(f"Unexpected response from Runcrate API: {e}") from None


def _parse_error(
    response: httpx2.Response,
) -> tuple[Optional[str], str, Optional[dict[str, Any]]]:
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            code = error.get("code")
            raw_msg = error.get("message")
            raw_details = error.get("details")
            code_str = str(code) if isinstance(code, str) and code else None
            msg_str = str(raw_msg) if isinstance(raw_msg, str) and raw_msg else ""
            details = raw_details if isinstance(raw_details, dict) else None
            if code_str and msg_str:
                return code_str, f"{code_str}: {msg_str}", details
            if msg_str:
                return code_str, msg_str, details
            if code_str:
                return code_str, code_str, details
        elif isinstance(error, str) and error:
            return None, error, None
    snippet = response.text.strip()[:200]
    return (
        None,
        f"HTTP {response.status_code}: {snippet}" if snippet else f"HTTP {response.status_code}",
        None,
    )


def _is_capacity_error(
    status_code: int,
    code: Optional[str],
    message: str,
    details: Optional[dict[str, Any]],
) -> bool:
    if status_code == 503:
        return True
    normalized_code = code.lower() if code else ""
    if normalized_code in _CAPACITY_ERROR_CODES:
        return True
    reason = str(details.get("reason", "")).lower() if details else ""
    if status_code == 409 and reason in _CAPACITY_ERROR_CODES:
        return True
    if status_code == 400 and "no longer available" in message.lower():
        return True
    return False


def _parse_ssh_public_key(public_key: str) -> tuple[str, str, str]:
    """
    Validate a single-line OpenSSH public key and return `(canonical_key, key_type, fingerprint)`.
    The SHA-256 fingerprint matches `ssh-keygen -lf` and Runcrate's server-side computation.
    """
    stripped = public_key.strip()
    if "\n" in stripped or "\r" in stripped:
        raise ComputeError("SSH public key must be a single line")
    parts = stripped.split()
    if len(parts) < 2:
        raise ComputeError("Invalid SSH public key")
    algo, blob_b64 = parts[0], parts[1]
    if not (algo.startswith("ssh-") or algo.startswith("ecdsa-") or algo.startswith("sk-")):
        raise ComputeError(f"Unsupported SSH key algorithm: {algo}")
    try:
        blob = base64.b64decode(blob_b64, validate=True)
    except (binascii.Error, ValueError) as e:
        raise ComputeError("Invalid SSH public key encoding") from e
    if not blob:
        raise ComputeError("Invalid SSH public key")
    digest = base64.b64encode(hashlib.sha256(blob).digest()).decode("ascii").rstrip("=")
    canonical = f"{algo} {blob_b64}"
    if algo == "ssh-ed25519" or algo.startswith("sk-ssh-ed25519"):
        key_type = "ED25519"
    elif algo.startswith("ecdsa-") or algo.startswith("sk-ecdsa-"):
        key_type = "ECDSA"
    else:
        key_type = "RSA"
    return canonical, key_type, f"SHA256:{digest}"
