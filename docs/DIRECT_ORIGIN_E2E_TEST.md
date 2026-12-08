# Direct-Origin P0 — End-to-End Test Guide

This guide walks through testing Direct-Origin on your laptop + E2E SSH VM.

**Data path (must work with server stopped):**

```text
Client → Cloudflare (exact A record) → VM:443 Host Caddy → container
```

**Control path (laptop):**

```text
dstack server (Postgres) → Cloudflare API + SSH → host-agent (127.0.0.1:7420 on VM)
```

---

## What was already prepared on this machine

| Item | Status |
|------|--------|
| Postgres 16 Docker | Started (`docker-compose.direct-origin-dev.yml`, port `5432`) |
| `dstack/.env` | Direct-Origin + `DSTACK_DATABASE_URL` enabled; legacy endpoints left off |
| E2E YAML | `e2e/service-whoami-e2e.dstack.yml` has `direct_endpoints` + `gateway: false` |
| CF zone/token | Already in `.env` for `winsli.com` |

Verify Postgres anytime:

```bash
cd /Users/shubham/Desktop/global_orc/dstack
docker compose -f docker-compose.direct-origin-dev.yml ps
docker compose -f docker-compose.direct-origin-dev.yml exec -T postgres pg_isready -U dstack -d dstack
```

---

## Terminal map (keep these open)

| Terminal | Role | Working directory |
|----------|------|-------------------|
| **T1** | Postgres (optional logs) | `dstack/` |
| **T2** | dstack server | `dstack/` |
| **T3** | SSH tunnel: host-agent | anywhere |
| **T4** | CLI apply / status / curl | `e2e/` or `dstack/` |
| **T5** | E2E VM interactive SSH (host checks) | — |

---

## 0) One-time: Cloudflare SSL mode + Origin CA

### Cloudflare dashboard

1. Domain `winsli.com` → **SSL/TLS** → set mode to **Full (strict)**.
2. **SSL/TLS → Origin Server → Create certificate**
   - Hostnames: `*.winsli.com` and `winsli.com` (or exact `ep-*` later)
   - Validity: 15 years is fine for POC
   - Download **origin cert** + **private key**

### Copy certs onto the E2E VM (**T5**)

```bash
# On laptop — replace paths with your downloaded cert/key files
scp -i /Users/shubham/Desktop/global_orc/e2e/e2e.pem \
  ./origin.pem ./origin.key \
  root@164.52.193.199:/tmp/

ssh -i /Users/shubham/Desktop/global_orc/e2e/e2e.pem root@164.52.193.199 '
  sudo mkdir -p /etc/caddy/certs /etc/caddy/endpoints /var/lib/dstack-host-agent
  sudo mv /tmp/origin.pem /tmp/origin.key /etc/caddy/certs/
  sudo chmod 600 /etc/caddy/certs/origin.key
  sudo chmod 644 /etc/caddy/certs/origin.pem
  ls -la /etc/caddy/certs/
'
```

---

## 1) Terminal T1 — Postgres (if not already running)

```bash
cd /Users/shubham/Desktop/global_orc/dstack
docker compose -f docker-compose.direct-origin-dev.yml up -d
docker compose -f docker-compose.direct-origin-dev.yml logs -f postgres
# Ctrl+C to detach from logs (container keeps running)
```

Expected: `database system is ready to accept connections`.

---

## 2) Terminal T4 — Prepare E2E node + configs

```bash
cd /Users/shubham/Desktop/global_orc/e2e

# Install Docker, Caddy layout, whoami image on the VM
./prepare_node.sh

# Regenerate fleet + service YAML from deployment-examples/e2e.env
./generate_configs.sh

# Confirm Direct-Origin block (not legacy endpoints:)
grep -A20 '^direct_endpoints:' service-whoami-e2e.dstack.yml
grep -E '^(gateway|endpoints):' service-whoami-e2e.dstack.yml || true
```

Expected YAML shape:

- `gateway: false`
- `direct_endpoints.enabled: true`
- **no** top-level `endpoints:`

---

## 3) Terminal T5 — Install / start host-agent + Caddy on the VM

The server talks to the agent at `http://127.0.0.1:7420` **on the laptop** via an SSH tunnel (T3). The agent itself must listen on the **VM** loopback.

### Option A — quick POC (Python module over SSH, no package install)

On the VM, if `python3` is available and you sync/copy the package later, preferred production path is systemd (`dstack-host-agent`). For a first smoke test you can run:

```bash
ssh -i /Users/shubham/Desktop/global_orc/e2e/e2e.pem root@164.52.193.199
```

On the VM:

```bash
# Ensure Caddy binary exists (prepare_node.sh should have installed it)
command -v caddy || which caddy

# Minimal Caddyfile if missing
mkdir -p /etc/caddy/endpoints /etc/caddy/certs /var/lib/dstack-host-agent
test -f /etc/caddy/Caddyfile || cat >/etc/caddy/Caddyfile <<'EOF'
{
	admin 127.0.0.1:2019
}
import endpoints/*.caddy
EOF

# If dstack package is installed on the VM:
#   dstack-host-agent
# else run from a copied tree / venv:
#   python3 -m dstack._internal.host_agent
```

### Option B — let fleet deploy install the unit (recommended after server is up)

With `DSTACK_DIRECT_ORIGINS_ENABLED=1`, SSH fleet provisioning attempts to install `dstack-host-agent.service` alongside shim. After `dstack apply` of the fleet, on the VM:

```bash
systemctl status dstack-host-agent --no-pager
curl -sS http://127.0.0.1:7420/v1/heartbeat
# expect: {"ok": true, ...}
```

If the unit failed because `python3 -m dstack._internal.host_agent` is missing on the VM, install a venv on the VM or rsync the repo and point `ExecStart` at that interpreter. For POC you can also run the agent in a foreground screen/tmux session on the VM.

**Manual foreground agent (POC fallback on VM):**

```bash
# After copying/syncing the dstack checkout onto the VM, e.g. /opt/dstack
cd /opt/dstack   # or your path
python3 -m venv .venv && . .venv/bin/activate
pip install -e .
export DSTACK_HOST_AGENT_LISTEN=127.0.0.1:7420
export DSTACK_HOST_AGENT_STATE_DIR=/var/lib/dstack-host-agent
export DSTACK_HOST_AGENT_CADDY_DIR=/etc/caddy
dstack-host-agent
# leave this running
```

Leave **T5** open if you run the agent in the foreground.

---

## 4) Terminal T3 — SSH tunnel (laptop → VM host-agent)

**Required** so the laptop server can call the agent at `DSTACK_DIRECT_ORIGIN_HOST_AGENT_BASE_URL=http://127.0.0.1:7420`.

```bash
ssh -i /Users/shubham/Desktop/global_orc/e2e/e2e.pem \
  -N -L 7420:127.0.0.1:7420 \
  root@164.52.193.199
```

Keep this terminal open. Verify from the laptop in another shell:

```bash
curl -sS http://127.0.0.1:7420/v1/heartbeat
curl -sS http://127.0.0.1:7420/v1/capabilities
```

---

## 5) Terminal T2 — Start dstack server (Postgres-backed)

```bash
cd /Users/shubham/Desktop/global_orc/dstack

# Confirm .env has Direct-Origin + DB (already configured):
grep -E 'DATABASE_URL|DIRECT_ORIGIN|CF_' .env

# Start server (migrations run on boot)
uv run dstack server --port 3000 -d
```

Expected log signals:

- Connected to PostgreSQL (not SQLite)
- Alembic migration applies `b8d4f0a2c6e1` (Direct-Origin tables)
- Admin token printed / matches `DSTACK_TOKEN` in `.env`

Configure CLI project (same machine, once):

```bash
# In another shell if needed
cd /Users/shubham/Desktop/global_orc/dstack
uv run dstack config --url http://127.0.0.1:3000 --project main --token "$DSTACK_TOKEN"
# or export:
export DSTACK_URL=http://127.0.0.1:3000
export DSTACK_PROJECT=main
export DSTACK_TOKEN=452d9a8b-4e61-4e9d-a346-7771f5a96e18
```

Quick API smoke (allocate without a run):

```bash
TOKEN=452d9a8b-4e61-4e9d-a346-7771f5a96e18
curl -sS -X POST "http://127.0.0.1:3000/api/project/main/direct_endpoints/allocate" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{}' | python3 -m json.tool
```

Expected: JSON with `hostname` like `ep-….winsli.com`, `state` `reserved`.

List:

```bash
curl -sS -X POST "http://127.0.0.1:3000/api/project/main/direct_endpoints/list" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{}' | python3 -m json.tool
```

---

## 6) Terminal T4 — Apply fleet + service

```bash
cd /Users/shubham/Desktop/global_orc/e2e
export DSTACK_URL=http://127.0.0.1:3000
export DSTACK_PROJECT=main
export DSTACK_TOKEN=452d9a8b-4e61-4e9d-a346-7771f5a96e18

# Fleet first (SSH instance + shim; host-agent install attempted when Direct-Origin enabled)
uv run --directory /Users/shubham/Desktop/global_orc/dstack dstack apply -f fleet-e2e-ssh.dstack.yml -y

# Wait until instance is IDLE/ready
uv run --directory /Users/shubham/Desktop/global_orc/dstack dstack fleet

# Service with direct_endpoints
uv run --directory /Users/shubham/Desktop/global_orc/dstack dstack apply -f service-whoami-e2e.dstack.yml -y
```

Watch run:

```bash
uv run --directory /Users/shubham/Desktop/global_orc/dstack dstack ps
uv run --directory /Users/shubham/Desktop/global_orc/dstack dstack logs whoami-e2e -f
```

Fetch allocated URL from API:

```bash
TOKEN=452d9a8b-4e61-4e9d-a346-7771f5a96e18
curl -sS -X POST "http://127.0.0.1:3000/api/project/main/direct_endpoints/list" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"state":"active"}' | python3 -m json.tool
```

Note `url` / `hostname` from the response (e.g. `https://ep-abc….winsli.com`).

---

## 7) Verify public HTTPS (success criteria)

```bash
HOST=ep-REPLACE.winsli.com   # from list API

# Should hit whoami via CF → VM Caddy → container
curl -fsS "https://$HOST/" | head -20

# DNS should be an exact A to the E2E public IP (proxied orange-cloud in CF)
dig +short "$HOST" A
```

On the VM (**T5**):

```bash
ls /etc/caddy/endpoints/
curl -sS http://127.0.0.1:7420/v1/routes | python3 -m json.tool
# Caddy should be serving :443
ss -ltn | grep ':443' || true
```

---

## 8) Offline control-plane test (FR-030)

In **T2**, stop the server (`Ctrl+C`).

Then from **T4**:

```bash
curl -fsS "https://$HOST/" | head -20
```

**Must still work** — traffic does not go through the laptop.

Restart server when done:

```bash
cd /Users/shubham/Desktop/global_orc/dstack
uv run dstack server --port 3000 -d
```

---

## 9) Teardown

```bash
cd /Users/shubham/Desktop/global_orc/e2e
export DSTACK_URL=http://127.0.0.1:3000 DSTACK_PROJECT=main
export DSTACK_TOKEN=452d9a8b-4e61-4e9d-a346-7771f5a96e18

uv run --directory /Users/shubham/Desktop/global_orc/dstack dstack stop whoami-e2e -y
# or: ./teardown.sh if you use that script

# Optional: stop Postgres
cd /Users/shubham/Desktop/global_orc/dstack
docker compose -f docker-compose.direct-origin-dev.yml down
# add -v to wipe DB volume
```

Stop T3 tunnel (`Ctrl+C`). Stop host-agent on VM if running in foreground.

---

## Unit tests (no E2E / no CF)

```bash
cd /Users/shubham/Desktop/global_orc/dstack
uv run pytest src/tests/direct_endpoints/ -q
```

---

## Troubleshooting

| Symptom | Check |
|---------|--------|
| `Direct-Origin requires PostgreSQL` | `DSTACK_DATABASE_URL` + Postgres up; restart server |
| Allocate works, public curl fails | Origin CA present? CF Full (strict)? Host route + DNS created? |
| Bind/activate fails: host agent unreachable | T3 tunnel up? `curl localhost:7420/v1/heartbeat` on laptop |
| Agent unit dead on VM | `journalctl -u dstack-host-agent -e`; ensure `dstack-host-agent` / module path exists |
| DNS not updating | CF token Zone.DNS Edit; server logs for Cloudflare API errors |
| Fleet apply can't pull image | Local image `whoami-poc:local` built by `prepare_node.sh`; `E2E_CPU_ARCH=x86` set |
| Server still on SQLite | Grep startup logs; ensure `.env` loaded from `dstack/` when starting server |

### Confirm tables exist

```bash
docker compose -f docker-compose.direct-origin-dev.yml exec -T postgres \
  psql -U dstack -d dstack -c '\dt direct_*'
```

After server boot you should see `direct_endpoints`, `direct_endpoint_dns`, `direct_endpoint_host_routes`, etc.

---

## Minimal “happy path” command checklist

```bash
# T1
cd /Users/shubham/Desktop/global_orc/dstack && docker compose -f docker-compose.direct-origin-dev.yml up -d

# T4
cd /Users/shubham/Desktop/global_orc/e2e && ./prepare_node.sh && ./generate_configs.sh

# T5 — start host-agent on VM (systemd or foreground)

# T3
ssh -i e2e.pem -N -L 7420:127.0.0.1:7420 root@164.52.193.199

# T2
cd /Users/shubham/Desktop/global_orc/dstack && uv run dstack server --port 3000 -d

# T4
export DSTACK_URL=http://127.0.0.1:3000 DSTACK_PROJECT=main DSTACK_TOKEN=452d9a8b-4e61-4e9d-a346-7771f5a96e18
uv run --directory ../dstack dstack apply -f fleet-e2e-ssh.dstack.yml -y
uv run --directory ../dstack dstack apply -f service-whoami-e2e.dstack.yml -y
# then curl https://ep-….winsli.com/
```

See also: `docs/DIRECT_ORIGIN_OPS.md`, `docs/DIRECT_ORIGIN_ACCEPTANCE.md`.
