# Direct-Origin Endpoint Controller — Ops Runbook (P0)

## Architecture

```text
Client → Cloudflare (exact A/AAAA per ep-*) → VM:443 Host Caddy → container
```

Control plane: dstack server + PostgreSQL. Data path does **not** include the laptop/server.

## Prerequisites

1. PostgreSQL 16 (laptop Docker):

```bash
docker compose -f docker-compose.direct-origin-dev.yml up -d
```

2. `.env` (see `.env.example`):

```bash
DSTACK_DATABASE_URL=postgresql+asyncpg://dstack:dstack@127.0.0.1:5432/dstack
DSTACK_DIRECT_ORIGINS_ENABLED=1
DSTACK_DIRECT_ORIGIN_DOMAIN=winsli.com
DSTACK_CF_ZONE_ID=...
DSTACK_CF_API_TOKEN=...   # Zone DNS Edit
# DSTACK_DIRECT_ORIGIN_DNS_SOFT_LIMIT=150
```

3. SQLite is **rejected** for allocate/bind Direct-Origin APIs.

## Host prep (E2E)

```bash
../e2e/prepare_node.sh   # Docker, Caddy dirs, Origin CA note, whoami image
```

Install Cloudflare **Origin CA** cert/key on the VM:

```text
/etc/caddy/certs/origin.pem
/etc/caddy/certs/origin.key
```

Cloudflare SSL/TLS mode: **Full (strict)**.

Start host agent (after `uv sync` / package available on host, or copy module):

```bash
sudo systemctl enable --now dstack-host-agent
# listens on 127.0.0.1:7420 only
```

SSH fleets: when `DSTACK_DIRECT_ORIGINS_ENABLED` is set on the server, deploy installs the agent unit alongside shim. Cloud user-data (AWS/Azure/GCP) includes the same install commands when that env is present at provision time.

## Service YAML

```yaml
type: service
gateway: false
direct_endpoints:
  enabled: true
  mode: per-replica
  domain: winsli.com
  auth:
    mode: application
```

Do **not** set both `endpoints:` and `direct_endpoints:`. Regenerate E2E configs with `e2e/generate_configs.sh` (emits `direct_endpoints` only).

## Activation order

1. Bind private target + host route via agent  
2. Create/update exact Cloudflare A record (store `cloudflare_record_id`)  
3. Public HTTPS verify  
4. State → `ACTIVE`

## Offline traffic (FR-030)

With routes + DNS already active, **stop the dstack server**. `curl https://ep-….winsli.com/` must still succeed (CF → Caddy → container).

## Security checklist

- Host agent binds **127.0.0.1** only; optional `DSTACK_HOST_AGENT_TOKEN`
- Caddy admin on `127.0.0.1:2019`
- Cloudflare API token stays on the **server**, never on hosts
- Agent rejects non-private upstreams when owned-container labels are present
- Generation + `route_revision` fencing on route ACK / DNS mutate

## Health / recovery

| Check | Default interval |
|-------|------------------|
| Local via agent | 30s |
| Public HTTPS | 60s |
| Failure threshold → `RECOVERING` | 3 |

Recovery **never releases** hostname ownership. History retained 7 days (`direct_endpoint_health_history`).

## APIs

Project-scoped under `/api/project/{project}/direct_endpoints/`:

`allocate`, `bind`, `get`, `list`, `release`, `force_release`, `reconcile`, `health/current`, `health/history`, `transfer`

## Acceptance (HTTP subset)

See `docs/DIRECT_ORIGIN_ACCEPTANCE.md`.
