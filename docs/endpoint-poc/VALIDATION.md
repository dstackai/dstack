# Multi-cloud / E2E validation notes (Endpoint Controller)

Runtime validation may use existing fleets (E2E SSH, AWS, Azure). All
test YAMLs and notes for this feature live under `dstack/`.

## Prerequisites

1. Server built from this fork with:
   - `DSTACK_SERVER_ENDPOINTS_ENABLED=1`
   - `DSTACK_ENDPOINT_DOMAIN=…`
   - Optional CF credentials for public HTTPS (see `../CLOUDFLARE_ENDPOINT_OPS.md`)
2. PostgreSQL (required for multi-server / SKIP LOCKED allocation)
3. Gateway with wildcard domain matching `ENDPOINT_DOMAIN`
4. Fleet capacity (E2E SSH whoami image or equivalent)

## Service YAML

See `../examples/endpoint-whoami.dstack.yml`.

## Expected checks

| Check | Pass criteria |
|-------|----------------|
| Two replicas / two services | Distinct `https://ep-*.domain` URLs |
| Restart preserve | Same hostname + generation; `route_revision` bumps |
| Drain + reassign | After quarantine, hostname reusable by another run |
| DNS churn | Cloudflare DNS write count stays 0 across allocate/bind/release |
| Gateway ACK | Endpoint reaches `active` only after route install ACK |
| Transport | Gateway reaches workload via dstack SSH path; app ports not public |

## Local Traefik PoC (no cloud)

```bash
cd docs/endpoint-poc
docker compose up -d
curl -sH 'Host: server-1.mydomain.com' http://127.0.0.1:8080/   # container-A
curl -sH 'Host: server-2.mydomain.com' http://127.0.0.1:8080/   # container-B
```

## Unit / fencing tests

```bash
cd dstack
pytest src/tests/endpoint_controller -q
```

## Result log (fill in during ops validation)

```text
Date:
Server commit: (see docs/upstream-dstack-base.txt / local HEAD)
Fleet:
Endpoints:
  - hostname-1:
  - hostname-2:
DNS writes observed: 0
Reassignment OK: yes/no
Notes:
```
