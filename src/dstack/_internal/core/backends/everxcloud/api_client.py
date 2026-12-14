import hashlib
import uuid
from typing import Any, Dict, List, Optional

import httpx2

from dstack._internal.core.errors import BackendError, BackendInvalidCredentialsError
from dstack._internal.utils.http import HTTPClient

EVERXCLOUD_API_URL = "https://api.everxcloud.ai"
LIST_PAGE_LIMIT = 100
LIST_MAX_PAGES = 50


class EverXCloudApiError(BackendError):
    def __init__(
        self, message: str, code: Optional[str] = None, status_code: Optional[int] = None
    ):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


class EverXCloudCapacityError(EverXCloudApiError):
    """The offer is gone or its price changed since it was listed."""


class EverXCloudApiClient:
    def __init__(self, api_key: str, api_url: str = EVERXCLOUD_API_URL):
        self._client = HTTPClient(
            base_url=api_url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=30,
        )

    def close(self) -> None:
        self._client.close()

    def validate_api_key(self) -> bool:
        """
        Returns `False` if the API key is rejected. Raises on other errors, e.g., network errors.
        """
        try:
            self.list_instances_page(limit=1)
        except BackendInvalidCredentialsError:
            return False
        return True

    def ensure_ssh_key(self, public_key: str) -> str:
        """
        Returns the id of the account SSH key equal to `public_key`, registering it if needed.
        Keys are never deleted: the same project key is reused by all instances.
        """
        wanted = _key_identity(public_key)
        for key in self._get("/v1/ssh-keys"):
            if _key_identity(key["public_key"]) == wanted:
                return key["id"]
        digest = hashlib.sha256(wanted.encode()).hexdigest()[:12]
        created = self._request(
            "POST", "/v1/ssh-keys", json={"name": f"dstack-{digest}", "public_key": public_key}
        )
        return created["data"]["id"]

    def create_instance(
        self,
        offer_id: str,
        price_micro: int,
        ssh_key_id: str,
        name: str,
        template_id: Optional[str] = None,
        custom_image: Optional[str] = None,
        startup_script: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
        interruptible: bool = False,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "offer_id": offer_id,
            "expected_hourly_price_micro": price_micro,
            "currency": "USD",
            "ssh_key_id": ssh_key_id,
            "name": name,
        }
        if custom_image is not None:
            body["custom_image"] = custom_image
        else:
            body["template_id"] = template_id
        if startup_script is not None:
            body["startup_script"] = startup_script
        if env:
            body["env"] = env
        if interruptible:
            body["mode"] = "interruptible"
        return self._get_data(self._request("POST", "/v1/instances", json=body))

    def add_instance_ssh_key(self, instance_id: str, ssh_key_id: str) -> str:
        """
        Appends an account SSH key to a running instance. Returns `added`, or `pending` if the
        platform applies it asynchronously (retrying is harmless).
        """
        resp = self._request(
            "POST", f"/v1/instances/{instance_id}/ssh-keys", json={"ssh_key_id": ssh_key_id}
        )
        return resp["data"]["status"]

    def get_instance(self, instance_id: str) -> Optional[Dict[str, Any]]:
        try:
            return self._get(f"/v1/instances/{instance_id}")
        except EverXCloudApiError as e:
            if e.status_code == 404:
                return None
            raise

    def delete_instance(self, instance_id: str) -> None:
        try:
            self._request("DELETE", f"/v1/instances/{instance_id}")
        except EverXCloudApiError as e:
            if e.status_code != 404:
                raise

    def list_instances(self, name_prefix: Optional[str] = None) -> List[Dict[str, Any]]:
        instances: List[Dict[str, Any]] = []
        cursor = None
        for _ in range(LIST_MAX_PAGES):
            body = self.list_instances_page(
                limit=LIST_PAGE_LIMIT, cursor=cursor, name_prefix=name_prefix
            )
            instances.extend(body["data"])
            cursor = (body.get("meta") or {}).get("next_cursor")
            if not cursor:
                break
        else:
            raise BackendError(f"EverXCloud instances listing exceeded {LIST_MAX_PAGES} pages")
        if name_prefix is not None:
            # Older API servers ignore `name_prefix`
            instances = [i for i in instances if i["name"].startswith(name_prefix)]
        return instances

    def list_instances_page(
        self, limit: int, cursor: Optional[str] = None, name_prefix: Optional[str] = None
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {"limit": limit}
        if cursor is not None:
            params["cursor"] = cursor
        if name_prefix is not None:
            params["name_prefix"] = name_prefix
        return self._request("GET", "/v1/instances", params=params)

    def _get(self, path: str) -> Any:
        return self._get_data(self._request("GET", path))

    @staticmethod
    def _get_data(body: Dict[str, Any]) -> Any:
        return body["data"]

    def _request(self, method: str, path: str, **kwargs: Any) -> Dict[str, Any]:
        headers = {}
        if method in ("POST", "DELETE"):
            headers["Idempotency-Key"] = uuid.uuid4().hex
        try:
            resp = self._client.request(method, path, headers=headers, **kwargs)
        except httpx2.HTTPError as e:
            raise BackendError(f"EverXCloud API request failed: {e!r}") from e
        if resp.is_success:
            return resp.json()
        code, message = _parse_error(resp)
        if resp.status_code in (401, 403) and code in (
            "invalid_api_key",
            "unauthorized",
            "forbidden",
            "insufficient_scope",
            None,
        ):
            raise BackendInvalidCredentialsError(message)
        error_class = EverXCloudCapacityError if resp.status_code == 409 else EverXCloudApiError
        raise error_class(message, code=code, status_code=resp.status_code)


def _parse_error(resp: httpx2.Response) -> tuple[Optional[str], str]:
    try:
        error = resp.json()["error"]
        return error.get("code"), f"{error.get('code')}: {error.get('message')}"
    except Exception:
        return None, f"HTTP {resp.status_code}: {resp.text[:200]}"


def _key_identity(public_key: str) -> str:
    """Key type and key material, without the comment."""
    return " ".join(public_key.split()[:2])
