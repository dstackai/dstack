# Cloudflare ops for Endpoint Controller

Wildcard DNS + TLS in front of the extended native dstack gateway.
**DNS writes happen only on gateway/domain bootstrap** (`ensure_wildcard`).
Allocate / bind / release / recover never call the Cloudflare API.

## Required secrets / env

Fill keys in [`dstack/.env`](../.env) (template: [`dstack/.env.example`](../.env.example)).

| Variable | Purpose |
|----------|---------|
| `DSTACK_SERVER_ENDPOINTS_ENABLED` | Feature flag (any value enables) |
| `DSTACK_ENDPOINT_DOMAIN` | Apex domain for hostnames (e.g. `mydomain.com`) |
| `DSTACK_CF_ZONE_ID` | Cloudflare zone ID |
| `DSTACK_CF_API_TOKEN` | API token with **Zone → DNS → Edit** |
| `DSTACK_ENDPOINT_QUARANTINE_SECONDS` | Reuse delay (default 600) |
| `DSTACK_ENDPOINT_RESERVATION_SECONDS` | Allocate hold (default 600) |
| `DSTACK_ENDPOINT_RECOVERY_GRACE_SECONDS` | Restart grace (default 180) |

## Bootstrap (once per domain)

On gateway domain create/update with endpoints enabled, the server calls:

```text
ensure_wildcard(domain=ENDPOINT_DOMAIN, target=<gateway host>, type=CNAME, proxied=true)
```

Resulting record: `*.mydomain.com` → gateway hostname (orange-cloud / proxied).

Manual equivalent:

```bash
# Zone DNS Edit token
curl -X POST "https://api.cloudflare.com/client/v4/zones/$CF_ZONE_ID/dns_records" \
  -H "Authorization: Bearer $CF_API_TOKEN" \
  -H "Content-Type: application/json" \
  --data '{"type":"CNAME","name":"*.mydomain.com","content":"gw.mydomain.com","proxied":true,"ttl":1}'
```

## TLS

1. **SSL/TLS mode:** Full (strict).
2. **Origin certificate:** Cloudflare Origin CA cert installed on the gateway (or tunnel).
3. Optional: **Authenticated Origin Pulls** so only Cloudflare can hit origin.
4. Optional: **Cloudflare Access** wildcard application for `*.mydomain.com`.

## Cloudflare Tunnel (local / laptop smoke)

Use when the gateway is not publicly reachable (dev laptop):

```yaml
# ~/.cloudflared/config.yml
tunnel: YOUR_TUNNEL_UUID
credentials-file: /absolute/path/to/TUNNEL_UUID.json
ingress:
  - hostname: "*.mydomain.com"
    service: http://127.0.0.1:8080
  - service: http_status:404
```

```bash
cloudflared tunnel route dns dstack-gateway "*.mydomain.com"
cloudflared tunnel run dstack-gateway
```

See also `docs/endpoint-poc/README.md` for Traefik Host-routing PoC (local only).

## Networking note

Cloudflare terminates public HTTPS/WSS and forwards to the gateway.
Cross-cloud private mesh (AWS ↔ Azure ↔ E2E) is **not** provided by Cloudflare;
gateway → workload uses existing dstack SSH/gateway transport. Do not open
application ports publicly on fleets.
