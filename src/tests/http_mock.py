import json
from typing import Any, Optional, Union
from urllib.parse import parse_qs

import httpx2
import pytest

ResponseSpec = dict[str, Any]
"""
`HTTPMock.register()` keyword arguments for one response: `status_code` (200 if not set),
`json`, `text`, `content`, `headers`, or `exc` to raise an exception instead of responding.
"""


class RecordedRequest:
    """A request that a mocked transport received."""

    def __init__(self, request: httpx2.Request) -> None:
        request.read()
        self.request = request

    @property
    def method(self) -> str:
        return self.request.method

    @property
    def url(self) -> httpx2.URL:
        return self.request.url

    @property
    def headers(self) -> httpx2.Headers:
        return self.request.headers

    @property
    def content(self) -> bytes:
        return self.request.content

    @property
    def qs(self) -> dict[str, list[str]]:
        return parse_qs(self.request.url.query.decode())

    @property
    def timeout(self) -> dict[str, Optional[float]]:
        """The `connect`, `read`, `write`, and `pool` timeouts."""
        return self.request.extensions["timeout"]

    def json(self) -> Any:
        return json.loads(self.request.content)


class HTTPMock:
    """
    Mocks the responses of all httpx2 clients that use the default transports, including
    Unix socket transports. Requests that match no registered URL fail the test.

    A registered URL matches requests with the same method, scheme, host, port, and path
    (any path if the registered URL has none), and with at least the registered query
    parameters. Later registrations take precedence over earlier ones.
    """

    def __init__(self) -> None:
        self._routes: list[_Route] = []
        self.request_history: list[RecordedRequest] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        mock = self

        def handle_request(self: httpx2.HTTPTransport, request: httpx2.Request) -> httpx2.Response:
            return mock.handle(request)

        async def handle_async_request(
            self: httpx2.AsyncHTTPTransport, request: httpx2.Request
        ) -> httpx2.Response:
            return mock.handle(request)

        monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", handle_request)
        monkeypatch.setattr(
            httpx2.AsyncHTTPTransport, "handle_async_request", handle_async_request
        )

    def register(
        self,
        method: str,
        url: str,
        response_list: Optional[list[ResponseSpec]] = None,
        **response: Any,
    ) -> None:
        """
        Responds to matching requests with `response`, or with the responses from
        `response_list` in turn, repeating the last one when they run out.
        """
        if response_list is not None and response:
            raise ValueError("Pass either response_list or response arguments, not both")
        self._routes.append(_Route(method, httpx2.URL(url), response_list or [response]))

    def get(self, url: str, response_list: Optional[list[ResponseSpec]] = None, **response: Any):
        self.register("GET", url, response_list, **response)

    def post(self, url: str, response_list: Optional[list[ResponseSpec]] = None, **response: Any):
        self.register("POST", url, response_list, **response)

    def put(self, url: str, response_list: Optional[list[ResponseSpec]] = None, **response: Any):
        self.register("PUT", url, response_list, **response)

    def patch(self, url: str, response_list: Optional[list[ResponseSpec]] = None, **response: Any):
        self.register("PATCH", url, response_list, **response)

    def delete(
        self, url: str, response_list: Optional[list[ResponseSpec]] = None, **response: Any
    ):
        self.register("DELETE", url, response_list, **response)

    @property
    def call_count(self) -> int:
        return len(self.request_history)

    @property
    def called(self) -> bool:
        return bool(self.request_history)

    @property
    def last_request(self) -> RecordedRequest:
        return self.request_history[-1]

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.request_history.append(RecordedRequest(request))
        for route in reversed(self._routes):
            if route.matches(request):
                return route.respond(request)
        raise AssertionError(f"No mocked response for {request.method} {request.url}")


class _Route:
    def __init__(self, method: str, url: httpx2.URL, responses: list[ResponseSpec]) -> None:
        self._method = method
        self._url = url
        self._query = parse_qs(url.query.decode())
        self._responses = responses
        self._calls = 0

    def matches(self, request: httpx2.Request) -> bool:
        url = request.url
        if (
            request.method != self._method
            or url.scheme != self._url.scheme
            or url.host != self._url.host
            or url.port != self._url.port
        ):
            return False
        if self._url.path not in ("", "/") and url.path != self._url.path:
            return False
        query = parse_qs(url.query.decode())
        return all(query.get(name) == values for name, values in self._query.items())

    def respond(self, request: httpx2.Request) -> httpx2.Response:
        spec = dict(self._responses[min(self._calls, len(self._responses) - 1)])
        self._calls += 1
        exc: Union[Exception, type[Exception], None] = spec.pop("exc", None)
        if isinstance(exc, type):
            exc = exc("Mocked error")
        if exc is not None:
            raise exc
        return httpx2.Response(spec.pop("status_code", 200), request=request, **spec)
