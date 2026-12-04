# Endpoint hostname routing PoC (Traefik)

Local dual-container Host-header routing demo. Traefik is used **only** for this PoC;
production routing uses the extended native dstack gateway + Cloudflare wildcard DNS.

## Prerequisites

- Docker Engine / Desktop
- Docker Compose
- curl

## Start

```bash
cd docs/endpoint-poc
docker compose up -d
docker compose ps
```

## Test distinct hostnames

```bash
curl -sH 'Host: server-1.mydomain.com' http://127.0.0.1:8080/
# expect: container-A

curl -sH 'Host: server-2.mydomain.com' http://127.0.0.1:8080/
# expect: container-B
```

## Hostname reassignment demo

Edit `dynamic/routes.yml` so `endpoint-a` points at `container-b` (and vice versa),
save, wait a second for Traefik file-provider reload, then re-run the curls.
No DNS changes are required — only Host → backend remapping.

## Optional: Cloudflare Tunnel (public HTTPS smoke)

1. Install `cloudflared` and authenticate.
2. Create a tunnel pointed at `http://127.0.0.1:8080`.
3. Route `*.yourdomain.com` (or specific hostnames) to the tunnel.
4. Curl `https://server-1.yourdomain.com/` and `https://server-2.yourdomain.com/`.

See also `../CLOUDFLARE_ENDPOINT_OPS.md` for Full (strict) TLS / Access / origin protection.

## Teardown

```bash
docker compose down
```
