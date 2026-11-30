# HTTP requests

`dstack` makes HTTP requests with [httpx2](https://github.com/pydantic/httpx2), Pydantic's maintained fork of httpx with the same API: the Python API and the CLI call the server, the server calls runners and shims, backend APIs, gateways, and service replicas, and the gateway calls the server. `requests` remains only as a dependency of third-party libraries, e.g. python-dxf for Docker registries.

## Clients

Create clients with `HTTPClient` or `AsyncHTTPClient` from `dstack._internal.utils.http`, or subclass them, rather than with `httpx2.Client` and `httpx2.AsyncClient`. They add dstack defaults:

- `timeout` is required. See [Timeouts](#timeouts).
- `verify=True` trusts the system CA certificates, or the certifi bundle on systems without them (`get_default_ssl_context()`). `SSL_CERT_FILE` and `SSL_CERT_DIR` override the system store. `REQUESTS_CA_BUNDLE` and `CURL_CA_BUNDLE` don't apply.
- Requests send `User-Agent: dstack/<version>`.
- Redirects are not followed, as in httpx2. Pass `follow_redirects=True` for external APIs that may redirect, as `requests` did. Never follow redirects in clients that proxy responses: the redirect belongs to the downstream client. Some backend clients don't follow redirects on purpose, e.g. so that a redirect cannot replay a request that launches an instance.

Building a client with `verify=True` loads the CA certificates, which takes a few milliseconds on Linux. Clients that only talk plain HTTP don't need them:

- For Unix sockets, use `make_uds_transport()` or `make_async_uds_transport()`, which build no SSL context. A client given a transport ignores its own `verify`.
- For plain `http://` URLs without a custom transport, pass `verify=False`.

## Timeouts

A number passed as `timeout` sets four httpx2 timeouts: connect (including the TLS handshake), read, write, and pool (waiting for a free connection from the client's pool). Each limits one wait, not the whole request: the read timeout limits the time to the first response bytes and every gap between chunks after that. A streamed response that keeps sending data never times out.

Choose the timeout from the slowest legitimate wait of the endpoints the client calls. Use `httpx2.Timeout(..., connect=...)` to fail fast on unreachable hosts while allowing slow responses, and pass `timeout=` per request where one endpoint needs longer than the client's default.

## Lifecycle

An object that makes repeated requests owns one client, reuses its connection pool, and closes it when it's done:

- Backend API clients create their client once and have a `close()`, which `Compute.close()` calls. Configurators close the API clients they create for credentials validation.
- Gateway connections close their clients when they are closed.

One-off requests use a short-lived client: `with HTTPClient(...) as client:`.

Async clients are bound to the event loop that first uses them. Don't share them across event loops, and don't create them at module level.

## Async code

In async code, use `AsyncHTTPClient`. A sync request blocks the event loop and everything else the server or gateway does meanwhile. Code that has to use a sync client or SDK runs it with `run_async()`.

As with any network call, never make HTTP requests inside a DB session or transaction (see [DATABASE.md](DATABASE.md)).

## Errors and retries

- `httpx2.HTTPError` covers every failure: transport errors (`httpx2.RequestError`) and the `httpx2.HTTPStatusError` that `raise_for_status()` raises. `raise_for_status()` also raises on 1xx and 3xx responses.
- `httpx2.RequestError` covers requests that got no response: connect errors and timeouts, read and write errors, and `RemoteProtocolError` when the server closes the connection without a response.
- A `ConnectTimeout` is a `TimeoutException`, not a `ConnectError`. Catch both when handling "could not connect".
- `httpx2.InvalidURL` is not an `HTTPError`.
- `Response.json()` raises `ValueError`: `json.JSONDecodeError`, or `UnicodeDecodeError` for bodies that are not UTF-8.

Retry a request that changes state only if it can't have reached the server: on `ConnectError` and `ConnectTimeout`. After other errors, e.g. `RemoteProtocolError` or `ReadTimeout`, the server may have processed it.

## Tests

Tests mock HTTP responses with the `http_mock` fixture (`src/tests/http_mock.py`). It patches the httpx2 transports, including Unix socket ones, so code under test needs no changes. Requests that match no registered URL fail the test.
