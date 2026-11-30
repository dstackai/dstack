import hashlib
import os
import pprint
import ssl
import time
import urllib.parse
from typing import Dict, Optional, Self, Tuple, Type, Union

import httpx2

from dstack import version
from dstack._internal.core.errors import (
    ClientError,
    MethodNotAllowedError,
    ServerClientError,
    URLNotFoundError,
)
from dstack._internal.utils.http import HTTPClient, make_uds_transport
from dstack._internal.utils.logging import get_logger
from dstack.api.server._auth import AuthAPIClient
from dstack.api.server._backends import BackendsAPIClient
from dstack.api.server._events import EventsAPIClient
from dstack.api.server._exports import ExportsAPIClient
from dstack.api.server._files import FilesAPIClient
from dstack.api.server._fleets import FleetsAPIClient
from dstack.api.server._gateways import GatewaysAPIClient
from dstack.api.server._gpus import GpusAPIClient
from dstack.api.server._imports import ImportsAPIClient
from dstack.api.server._logs import LogsAPIClient
from dstack.api.server._metrics import MetricsAPIClient
from dstack.api.server._presets import PresetsAPIClient
from dstack.api.server._projects import ProjectsAPIClient
from dstack.api.server._repos import ReposAPIClient
from dstack.api.server._runs import RunsAPIClient
from dstack.api.server._secrets import SecretsAPIClient
from dstack.api.server._users import UsersAPIClient
from dstack.api.server._volumes import VolumesAPIClient

_MAX_RETRIES = 3
_RETRY_INTERVAL = 1
_TIMEOUT = httpx2.Timeout(60, connect=15)


class APIClient:
    """
    Low-level API client for interacting with the `dstack` server.
    Supports all HTTP API endpoints.

    Attributes:
        users: operations with users
        projects: operations with projects
        backends: operations with backends
        fleets: operations with fleets
        runs: operations with runs
        gpus: operations with GPUs
        metrics: operations with metrics
        logs: operations with logs
        gateways: operations with gateways
        volumes: operations with volumes
        presets: operations with registry presets
        exports: operations with exports
        files: operations with files
    """

    def __init__(self, base_url: str, token: Optional[str] = None):
        """
        Args:
            base_url: The API endpoints prefix, e.g. `http://127.0.0.1:3000/`.
            token: The API token.
        """
        self._base_url = base_url.rstrip("/")
        self._request_base_url, socket_path = _parse_base_url(self._base_url)
        headers = {}
        self._token = None
        if token is not None:
            self._token = token
            headers["Authorization"] = f"Bearer {token}"
        client_api_version = os.getenv("DSTACK_CLIENT_API_VERSION", version.__version__)
        if client_api_version is not None:
            headers["X-API-VERSION"] = client_api_version
        self._client = HTTPClient(
            headers=headers,
            timeout=_TIMEOUT,
            follow_redirects=True,
            transport=make_uds_transport(socket_path) if socket_path is not None else None,
        )
        self._logger = get_logger(__name__)

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def auth(self) -> AuthAPIClient:
        return AuthAPIClient(self._request, self._logger)

    @property
    def users(self) -> UsersAPIClient:
        return UsersAPIClient(self._request, self._logger)

    @property
    def projects(self) -> ProjectsAPIClient:
        return ProjectsAPIClient(self._request, self._logger)

    @property
    def backends(self) -> BackendsAPIClient:
        return BackendsAPIClient(self._request, self._logger)

    @property
    def fleets(self) -> FleetsAPIClient:
        return FleetsAPIClient(self._request, self._logger)

    @property
    def repos(self) -> ReposAPIClient:
        return ReposAPIClient(self._request, self._logger)

    @property
    def runs(self) -> RunsAPIClient:
        return RunsAPIClient(self._request, self._logger)

    @property
    def gpus(self) -> GpusAPIClient:
        return GpusAPIClient(self._request, self._logger)

    @property
    def metrics(self) -> MetricsAPIClient:
        return MetricsAPIClient(self._request, self._logger)

    @property
    def logs(self) -> LogsAPIClient:
        return LogsAPIClient(self._request, self._logger)

    @property
    def secrets(self) -> SecretsAPIClient:
        return SecretsAPIClient(self._request, self._logger)

    @property
    def gateways(self) -> GatewaysAPIClient:
        return GatewaysAPIClient(self._request, self._logger)

    @property
    def volumes(self) -> VolumesAPIClient:
        return VolumesAPIClient(self._request, self._logger)

    @property
    def presets(self) -> PresetsAPIClient:
        return PresetsAPIClient(self._request, self._logger)

    @property
    def exports(self) -> ExportsAPIClient:
        return ExportsAPIClient(self._request, self._logger)

    @property
    def imports(self) -> ImportsAPIClient:
        return ImportsAPIClient(self._request, self._logger)

    @property
    def files(self) -> FilesAPIClient:
        return FilesAPIClient(self._request, self._logger)

    @property
    def events(self) -> EventsAPIClient:
        return EventsAPIClient(self._request, self._logger)

    @property
    def token(self) -> Optional[str]:
        return self._token

    def close(self) -> None:
        """
        Closes the connections to the server. The client must not be used after that.
        """
        self._client.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def get_token_hash(self) -> str:
        if self._token is None:
            raise ValueError("Token not set")
        return hashlib.sha1(self._token.encode()).hexdigest()[:8]

    def _request(
        self,
        path: str,
        body: Optional[Union[str, bytes]] = None,
        raise_for_status: bool = True,
        method: str = "POST",
        stream: bool = False,
        **kwargs,
    ) -> httpx2.Response:
        """
        With `stream=True`, the caller reads the response body,
        e.g. with `iter_bytes()`, and handles `httpx2.RequestError` while reading it.
        """
        path = path.lstrip("/")
        if body is not None:
            kwargs.setdefault("headers", {})["Content-Type"] = "application/json"
            kwargs["content"] = body

        self._logger.debug("%s /%s", method, path)
        try:
            request = self._client.build_request(
                method, f"{self._request_base_url}/{path}", **kwargs
            )
        except httpx2.InvalidURL as e:
            raise ClientError(f"Invalid dstack server URL {self._base_url}: {e}") from e
        for _ in range(_MAX_RETRIES):
            try:
                resp = self._client.send(request, stream=stream)
                break
            except (httpx2.ConnectError, httpx2.ConnectTimeout) as e:
                self._logger.debug("Could not connect to server: %s", e)
                time.sleep(_RETRY_INTERVAL)
            except (httpx2.RequestError, ssl.SSLError) as e:
                raise ClientError(f"Failed to request {self._base_url}/{path}: {e!r}") from e
        else:
            raise ClientError(f"Failed to connect to dstack server {self._base_url}")

        if 400 <= resp.status_code < 600:
            try:
                resp.read()
            except httpx2.RequestError as e:
                raise ClientError(f"Failed to request {self._base_url}/{path}: {e!r}") from e
            self._logger.debug(
                "Error requesting %s. Status: %s. Headers: %s. Body: %s",
                resp.request.url,
                resp.status_code,
                resp.headers,
                resp.content,
            )

        if raise_for_status:
            if resp.status_code == 400:
                error = _get_server_client_error(resp)
                if error is not None:
                    raise error
            if resp.status_code == 422:
                try:
                    formatted_error = pprint.pformat(resp.json())
                except ValueError:
                    formatted_error = resp.text
                raise ClientError(f"Server validation error: \n{formatted_error}")
            if resp.status_code == 403:
                raise ClientError(
                    f"Access to {resp.request.url} is denied. Please check your access token"
                )
            if resp.status_code == 404:
                raise URLNotFoundError(f"Status code 404 when requesting {resp.request.url}")
            if resp.status_code == 405:
                raise MethodNotAllowedError(f"Status code 405 when requesting {resp.request.url}")
            if 400 <= resp.status_code < 600:
                raise ClientError(
                    f"Unexpected error: status code {resp.status_code}"
                    f" when requesting {resp.request.url}."
                    " Check the server logs for backend issues, and the CLI logs at (~/.dstack/logs/cli/latest.log) local CLI output"
                )
        return resp


_server_client_errors: Dict[str, Type[ServerClientError]] = {
    cls.code: cls for cls in ServerClientError.__subclasses__()
}
_server_client_errors[ServerClientError.code] = ServerClientError


def _get_server_client_error(resp: httpx2.Response) -> Optional[ServerClientError]:
    """
    Returns the error from a 400 response in the server's `{"detail": [{"code": ...}]}` format,
    or `None` for other bodies, e.g. from a proxy in front of the server.
    """
    try:
        body = resp.json()
    except ValueError:
        return None
    detail = body.get("detail") if isinstance(body, dict) else None
    if not isinstance(detail, list) or len(detail) != 1 or not isinstance(detail[0], dict):
        return None
    kwargs = dict(detail[0])
    error_cls = _server_client_errors.get(kwargs.pop("code", None))
    if error_cls is None:
        return None
    return error_cls(**kwargs)


def _parse_base_url(base_url: str) -> Tuple[str, Optional[str]]:
    """
    Returns the URL to send requests to and, for `http+unix://<quoted socket path>[/<prefix>]`
    URLs, the Unix socket path.
    """
    if not base_url.startswith("http+unix://"):
        return base_url, None
    quoted_socket_path, _, prefix = base_url[len("http+unix://") :].partition("/")
    url = "http://localhost"
    if prefix:
        url += f"/{prefix}"
    return url, urllib.parse.unquote(quoted_socket_path)
