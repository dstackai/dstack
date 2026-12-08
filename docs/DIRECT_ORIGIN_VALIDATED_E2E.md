# Direct-Origin — Validated E2E (2026-12-08)

## Share URL (you + friend)

```text
https://ep-9a72b564269f527b4ccc024f.winsli.com/
```

### One Cloudflare click required for public curl to return 200

Right now the **origin path is healthy** (Caddy → whoami on the E2E VM).  
Public Cloudflare returns **525** because the zone is **Full (strict)** and the host currently uses a **self-signed** origin cert.

**Do this once in Cloudflare Dashboard:**

1. Open [winsli.com SSL/TLS](https://dash.cloudflare.com/) → select zone **winsli.com**
2. **SSL/TLS** → overview → set encryption mode to **Full** (not **Full (strict)**)
3. Wait ~30s, then both of you run:

```bash
curl -fsS https://ep-9a72b564269f527b4ccc024f.winsli.com/ | head
```

Expected: whoami headers (`Hostname: e2e-61-199`, etc.).

> Longer-term (production): install a **Cloudflare Origin CA** cert at `/etc/caddy/certs/origin.{pem,key}` and switch back to **Full (strict)**.

### Prove origin works without waiting (laptop / SSH)

```bash
curl -sk --resolve ep-9a72b564269f527b4ccc024f.winsli.com:443:164.52.193.199 \
  https://ep-9a72b564269f527b4ccc024f.winsli.com/ | head
```

This already returns **200** (validated).

---

## What was set up and verified

| Component | Status |
|-----------|--------|
| Postgres 16 Docker | Up (`docker-compose.direct-origin-dev.yml`) |
| dstack server on `:3000` | Postgres-backed; Direct-Origin tables migrated |
| Admin token | `cee44db1-a671-4a86-8f38-cceb9bdff528` (also in `.env`) |
| Fleet `e2e-ssh-fleet` | Idle / healthy |
| Service `whoami-e2e` | **running** (host networking, port 80) |
| `dstack-host-agent` on VM | Active on `127.0.0.1:7420` |
| Host route | Installed for `ep-9a72b564269f527b4ccc024f.winsli.com` → `127.0.0.1:80` |
| Caddy `:443` | Serving whoami via Host header |
| DNS name | Resolves via existing `*.winsli.com` Cloudflare proxy |
| Exact DNS API create | **Blocked**: current `DSTACK_CF_API_TOKEN` verifies but lacks **Zone.DNS Edit** |
| Public HTTPS via CF | **525** until SSL mode = Full (or Origin CA installed) |

---

## Bugs found and fixed during this run

1. **FK flush order** — inserting `direct_endpoints.machine_id` before `direct_origin_machines` row → `IntegrityError`. Fixed with `await session.flush()` after machine insert.
2. **SSH `instance_id="instance_id"` placeholder** — used as machine PK → FK failures. Fixed to use `host-<hostname>` when placeholder detected.
3. **Bind only on newly-registered tick** — already-registered jobs never retried Direct-Origin bind. Fixed to retry until ACTIVE.
4. **Caddy `:80` clash** with host-network whoami — Caddy auto HTTP→HTTPS bind failed. Fixed Caddyfile `auto_https disable_redirects` + `https://` site blocks in host-agent.
5. **Caddy cannot read `origin.key`** (mode 600 root) when running as user `caddy`. Fixed ownership/permissions on VM; host-agent now chmods certs.
6. **DNS upsert hard-fail** blocked activation even when wildcard already resolves. Activate now continues to public verify after DNS errors.

Unit tests: `21 passed` (`uv run pytest src/tests/direct_endpoints/ -q`).

---

## Validated command sequence (repeatable)

### Terminal A — Postgres + server

```bash
cd /Users/shubham/Desktop/global_orc/dstack
docker compose -f docker-compose.direct-origin-dev.yml up -d
set -a && source .env && set +a
uv run dstack server --port 3000 -d -y --token "$DSTACK_TOKEN"
# leave running
```

### Terminal B — host-agent tunnel

```bash
ssh -i /Users/shubham/Desktop/global_orc/e2e/e2e.pem \
  -N -L 7420:127.0.0.1:7420 root@164.52.193.199
# leave running; verify:
# curl -sS http://127.0.0.1:7420/v1/heartbeat
```

### Terminal C — apply (already done once)

```bash
cd /Users/shubham/Desktop/global_orc/dstack
set -a && source .env && set +a
uv run dstack apply -f /Users/shubham/Desktop/global_orc/e2e/fleet-e2e-ssh.dstack.yml -y
uv run dstack apply -f /Users/shubham/Desktop/global_orc/e2e/service-whoami-e2e.dstack.yml -y
# Prefer: add --detach if your CLI supports it so apply does not attach forever

uv run dstack ps
curl -sS -X POST http://127.0.0.1:3000/api/project/main/direct_endpoints/list \
  -H "Authorization: Bearer $DSTACK_TOKEN" -H "Content-Type: application/json" -d '{}' \
  | python3 -m json.tool
```

### After CF SSL → Full

```bash
curl -fsS https://ep-9a72b564269f527b4ccc024f.winsli.com/ | head
```

### Offline control plane (FR-030)

Stop Terminal A server, then:

```bash
curl -fsS https://ep-9a72b564269f527b4ccc024f.winsli.com/ | head
```

Must still work (CF → VM Caddy → whoami).

---

## Follow-ups you should do in Cloudflare

1. **SSL/TLS = Full** (immediate public 200 with current self-signed origin cert).
2. Create API token with **Zone → DNS → Edit** on `winsli.com` and put it in `.env` as `DSTACK_CF_API_TOKEN` (exact A/AAAA create/update).
3. (Optional) Create **Origin CA** cert for `*.winsli.com`, install on VM, then set SSL back to **Full (strict)**.

---

## Current `.env` notes

- `DSTACK_DATABASE_URL=postgresql+asyncpg://dstack:dstack@127.0.0.1:5432/dstack`
- `DSTACK_DIRECT_ORIGINS_ENABLED=1`
- `DSTACK_TOKEN=cee44db1-a671-4a86-8f38-cceb9bdff528` (fresh Postgres admin)
- Legacy `DSTACK_SERVER_ENDPOINTS_ENABLED` left empty for this test
