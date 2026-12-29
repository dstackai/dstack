# `dstack-proxy`

`dstack-proxy` is a set of `dstack` components responsible for exposing [services](https://dstack.ai/docs/concepts/services/).

- By default, services are published at `dstack` server URL subpaths. The component that handles traffic to such services is called **in-server proxy**. It runs as part of the `dstack` server. It is implemented in `dstack._internal.server.services.proxy`.
- Users can optionally deploy a **gateway** to handle traffic to their services. The gateway app runs on a dedicated instance. Although it requires additional configuration, it provides higher performance and supports more features than the in-server proxy. It is implemented in `dstack._internal.proxy.gateway`.
- The in-server proxy and the gateway share some business logic, such as the OpenAI-compatible API and the connection pool implementation. The common details are implemented in `dstack._internal.proxy.lib`.

## Proxy functions and modules

### Reverse proxy

`dstack-proxy` acts as a reverse proxy and load balancer for services.

The in-server proxy uses a custom reverse proxy implementation based on FastAPI and httpx2. It routes requests based on the `/proxy/services/<project>/<service>` path. It performs load balancing by selecting a random service replica for each forwarded request.

The gateway uses Nginx. It automatically maintains Nginx configs for each service in `/etc/nginx/sites-enabled/*`. Each service is published at a subdomain. Nginx performs load balancing using the round-robin method. Nginx forwards requests directly to service replicas, so traffic does not go through the gateway app.

### HTTPS

The in-server proxy is part of the `dstack` server, so services are only available over HTTPS if the `dstack` server is deployed with HTTPS.

The gateway can enforce HTTPS in the Nginx config. It uses Certbot to obtain TLS certificates from Let's Encrypt or another configured CA when the service is registered, unless the service configuration specifies `https: false`.

### Auth

Unless the service configuration specifies `auth: false`, `dstack-proxy` checks the authorization of incoming requests based on `dstack` user tokens from the `Authorization` header.

The in-server proxy validates the tokens by querying the correct token from the database.

On gateways, Nginx makes a headers-only subrequest to the gateway app to check authorization for each incoming request. The gateway app then makes a request to the `dstack` server to validate the token. Responses from the `dstack` server are cached for 60 seconds. If the `dstack` server does not respond, the incoming request is denied.

For requests to models, the gateway app also requests the token's user from the `dstack` server, to meter tokens per user, and caches it for an hour.

### OpenAI-compatible API

The OpenAI interface emulates the real OpenAI API for chat completion models. It can list running models in the project, convert between OpenAI and TGI request formats, and forward requests to the correct service. Requests to models with the `openai` format and their responses are forwarded without conversion.

Only members of the project and global admins can use the interface.

On gateways, the models of a project include the models it imports through exports. `GatewayReplicaPipeline` registers an import on the gateway for each exported model and importer project, and the gateway app finds the model in the exporter project by its name when a request arrives. A model of a global export is registered once, as a global import, which every project has.

The in-server proxy forwards requests directly to service replicas.

```mermaid
sequenceDiagram
    User->>dstack server: http(s)://<server>/proxy/models/<project>/
    dstack server->>Service replica: http+unix:///path/to/ssh/socket
```

The gateway uses Nginx to forward requests so they are included in access logs and service stats. The project is part of the URL path, so one domain serves the models of every project on the gateway. The gateway app reads, parses, and forwards requests over 1 MiB one at a time, so its memory doesn't grow with the number of requests in flight. A waiting request stays buffered in Nginx.

```mermaid
sequenceDiagram
    User->>Nginx: http(s)://gateway.<gateway>/<project>/
    Nginx->>Gateway app: http://localhost:8000/api/models/<project>/
    Gateway app->>Nginx: http://<service>.<gateway>/
    Nginx->>Service replica: http+unix:///path/to/ssh/socket
```

### Token metering

`dstack-proxy` meters the requests to models with the `openai` format and their tokens: the requests that it forwards and their input, cached input, and output tokens per hour, project, user, service, export, and model name. It reads the tokens from `usage` in the model's responses. For streaming requests, it asks the model for `usage` on every chunk (`stream_options.include_usage` and `stream_options.continuous_usage_stats`), so a stream stopped by the client is metered up to its last chunk, and removes the `usage` that the client did not ask for.

Metering is only supported on gateways. The gateway app writes the counts every 5 seconds to batch files in `~/dstack/metering/` and returns them from `POST /api/metering/collect`, deleting the batches that the caller has saved. Batches that nobody collects are deleted after 7 days. The open-source `dstack` server does not collect them. A server extension can collect them in a hook registered with `register_process_running_gateway_replica_hook`. `GatewayReplicaPipeline` calls the hook each time it processes a replica that is running or being provisioned, if the replica responds.

### Quotas on imported models

Before forwarding a request to an imported model, the gateway app checks it against what the server has set with `POST /api/registry/imports/quotas/set`: the quotas of each import on requests and tokens, and the project owners who have a balance. It counts requests and tokens (input tokens that are not cached, plus output tokens) per importer project and responds with 429 and `Retry-After` over a quota. Cached tokens that a service reports later in a stream than the input tokens are counted by the replica that serves the request, but not in the server's totals. For an import with prices, it responds with 402 if the project's owner is not among the owners with a balance, and with 400 to a streaming request with `n` above 1, since its tokens cannot be metered reliably.

A gateway can run several replicas, and each replica counts only the requests that it serves. So the server can send, with the quotas, what the whole gateway has metered today for each importer project and imported model: the tokens of the hour and of the day, the requests of the day, and the number of the replica's last metering batch that these totals include. The replica then checks the hour and day quotas against the totals plus its own tokens in later batches, and takes out of the per-minute buckets what the totals rose by since the previous sync, less its own batches in between, which is what the other replicas have served.

The gateway app keeps the counts in memory, and the last sync also in `~/dstack/import-quotas.json`, so a restarted app has the quotas, the owners, and the gateway's totals at once. The open-source `dstack` server does not set quotas. A server extension can set them in a hook registered with `register_process_running_gateway_replica_hook`. For a replica that is being provisioned, the hook is called before the replica's services and imports are registered, so a new replica has the quotas before it serves imported models.

### Stats collector

`dstack-proxy` collects service usage stats that are then used by the `dstack` server for autoscaling. Stats collection is only supported on gateways and is implemented by reading `/var/log/nginx/dstack.access.log`

### Service connection pool

`dstack-proxy` connects to service replicas via SSH and forwards their service port to a local Unix socket, which is then used by the reverse proxy. All SSH connections are added to a pool and reused between requests.

The in-server proxy opens an SSH connection when it needs to forward the first request to it, so there may be a delay when forwarding the first request.

The gateway opens SSH connections when each replica is registered.

When a replica is unregistered, the gateway first reloads Nginx so that new requests stop going to the replica, and only then closes its SSH connection. `systemctl reload` returns as soon as it has signaled the Nginx master, and the old workers keep accepting requests until the master has started new ones and told the old ones to shut down, about 100 ms later. So the gateway waits until each old worker has exited or has changed its process title to `worker process is shutting down`. The connection is closed in the background so that requests already sent through it can finish: after a short grace period for requests that old Nginx workers accepted before the reload, once nothing is connected to the replica's socket (as listed in `/proc/net/unix`), or after 5 minutes at most. The `dstack` server asks the replica to stop gracefully only after all running gateway replicas have unregistered it, or after a minute at most, and kills it after its `stop_duration`. It does not wait for the drain, so requests that outlive the replica are still cut.

### Communication with the `dstack` server

The in-server proxy is part of the `dstack` server, so no network communication takes place between them.

Gateway-to-server communication happens over an SSH connection that is established by the `dstack` server when it creates a new gateway or starts. The SSH connection includes bidirectional port forwarding, enabling the gateway and the `dstack` server to call each other's APIs:

- The server calls the gateway to register services, fetch stats, etc.
- The gateway calls the server to validate user tokens.

### Storage

`dstack-proxy` has a set of stored models and a common storage repo interface.

The in-server proxy repo implementation fetches the models from the database. It doesn't write to the database, as all the details about services and replicas are written by the `dstack` server.

The gateway maintains its own in-memory storage repo. A copy of the repo is also stored in `~/dstack/state-v2.json`. The copy is updated on every write operation and is used for data recovery after restarts. The repo is populated when new services, replicas, and imports are registered.

## Dependency injection

When a module has to be implemented differently for the in-server proxy and the gateway, `dstack-proxy` uses interfaces with multiple implementations. For example, there are common interfaces for the storage repo, for auth checks, for token metering, and for quotas on imported models. The in-server proxy and the gateway provide their own implementations for these interfaces.

```mermaid
classDiagram
    class BaseProxyRepo {
        <<abstract>>
    }
    BaseProxyRepo <|-- ServerProxyRepo
    BaseProxyRepo <|-- GatewayProxyRepo

    class BaseProxyAuthProvider {
        <<abstract>>
    }
    BaseProxyAuthProvider <|-- ServerProxyAuthProvider
    BaseProxyAuthProvider <|-- GatewayProxyAuthProvider

    class BaseProxyMeter {
        <<abstract>>
    }
    BaseProxyMeter <|-- ServerProxyMeter
    BaseProxyMeter <|-- GatewayProxyMeter

    class BaseProxyQuotas {
        <<abstract>>
    }
    BaseProxyQuotas <|-- ServerProxyQuotas
    BaseProxyQuotas <|-- GatewayProxyQuotas
```

`dstack-proxy` then uses dependency injection to select the relevant implementation. Both the in-server proxy and the gateway provide an "injector" class that is used to obtain concrete interface implementations.

```mermaid
classDiagram
    class ProxyDependencyInjector {
        <<abstract>>
        +get_repo() BaseProxyRepo
        +get_auth_provider() BaseProxyAuthProvider
        +get_meter() BaseProxyMeter
        +get_quotas() BaseProxyQuotas
    }
    class ServerProxyDependencyInjector {
        +get_repo() ServerProxyRepo
        +get_auth_provider() ServerProxyAuthProvider
        +get_meter() ServerProxyMeter
        +get_quotas() ServerProxyQuotas
    }
    class GatewayDependencyInjector {
        +get_repo() GatewayProxyRepo
        +get_auth_provider() GatewayProxyAuthProvider
        +get_meter() GatewayProxyMeter
        +get_quotas() GatewayProxyQuotas
    }
    ProxyDependencyInjector <|-- ServerProxyDependencyInjector
    ProxyDependencyInjector <|-- GatewayDependencyInjector
```

An instance of the relevant injector class is stored in the FastAPI global app state and can be accessed from FastAPI path operations. There are helper functions that can be used as FastAPI path operation dependencies to obtain the injector or a module implementation: `get_injector`, `get_proxy_repo`, `get_proxy_auth_provider`, `get_proxy_meter`, `get_proxy_quotas`, etc.

There are also similar gateway-specific helper functions to obtain gateway-specific module implementations: `get_gateway_proxy_repo` (guaranteed to return the gateway repo, which has more methods than the base repo interface), `get_nginx`, `get_stats_collector`, `get_gateway_proxy_meter`, `get_gateway_proxy_quotas`, etc.

## Gateway operations

Gateway instances are managed by the `dstack` server. A gateway is associated with a project and some backend in the project. Gateways can be shared between projects using Exports.

### Creation

Users can create a gateway using the `dstack apply` command. The gateway YAML configuration must specify the gateway's wildcard domain - all direct subdomains should resolve to the gateway IP address. Since the IP address is unknown during provisioning, `dstack` doesn't check DNS records.

Provisioning happens as follows:
1. Launch a non-GPU instance (usually the smallest) with all ports exposed.
2. Install Nginx, Certbot, and patch configs.
3. Run the gateway install script (`core/backends/base/resources/gateway_install.sh`), which installs uv, Python, and the `dstack[gateway]` package and runs the systemd service `dstack.gateway.service`. The same script is used for updates, see below.

### Update

The gateway has a "blue-green deployment"-like configuration: the app runs from one of two virtual environments, `blue` or `green`, as recorded in `~/dstack/version`. The systemd service uses the newly installed package after a restart.

On startup, the `dstack` server runs the install script on every gateway over SSH. The script:
1. Exits if the active venv already has the target `dstack` version on the script's `python_version`. Unversioned packages (master builds, `DSTACK_GATEWAY_PACKAGE_URL`) are always reinstalled.
2. Installs uv (`uv_version`) and Python (`python_version`) if missing. Both are pinned in the script.
3. Recreates the unused venv and installs the new package into it.
4. Updates scripts and systemd service config.
5. Swaps the active venv name in `~/dstack/version`.
6. Restarts the systemd service.

Changing `python_version` migrates existing gateways to the new Python on their next update. The venvs are created with pip (`uv venv --seed`) because update scripts of older servers call pip directly, e.g. after a server downgrade.

## Gateway development

The gateway app needs to interact with Nginx and certbot, so running it locally can be challenging. You can test your development version by deploying it to a live gateway.

For example, push your version to GitHub and run `dstack server` with the `DSTACK_GATEWAY_PACKAGE_URL` environment variable, which will instruct `dstack` to deploy that version to all gateways.

```shell
DSTACK_GATEWAY_PACKAGE_URL=https://github.com/dstackai/dstack/archive/refs/heads/my_development_branch.zip dstack server
```

To access logs or troubleshoot, extract the gateway's private key from the database and connect to it via SSH. Logs are available in `journalctl`.

```shell
sqlite3 ~/.dstack/server/data/sqlite.db "SELECT ssh_private_key FROM gateway_computes WHERE deleted = 0 AND ip_address = '$GATEWAY_IP_ADDR'" > /tmp/gateway.key
chmod 600 /tmp/gateway.key
ssh -i /tmp/gateway.key ubuntu@$GATEWAY_IP_ADDR sudo journalctl -u dstack.gateway.service
```
