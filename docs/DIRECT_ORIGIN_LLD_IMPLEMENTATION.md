# LLD Implementation Document — Direct-Origin Endpoint Controller

**Status:** P0 decisions frozen (2026-12-08)  
**Source of truth:** [`Design.md`](../Design.md) (v1.0, 2026-12-08)  
**Domain:** `winsli.com`  
**Architecture:** Option A — Cloudflare **exact DNS records** per endpoint  
**Fork HEAD (at doc authoring):** `d3e1658465637c5b2eac080524248137c8d391cf`  
**Upstream pin referenced by Design.md:** dstack `0.22.8` / `5e8977ff…`

---

## 0. Frozen decisions

### 0.1 Product / architecture freeze

| Topic | Decision |
|-------|----------|
| **P0 scope** | **B** — HTTP/HTTPS/WSS on **E2E SSH + AWS/Azure/GCP VMs**. Host Caddy + exact CF DNS + health + DB. **Defer WebRTC/UDP**. |
| **Scale / DNS quota** | Cap at **≤150 publicly exposed containers**. Each machine **1–5** containers. Soft DNS limit default **150**. |
| **Control plane (first POC)** | **Laptop** + **PostgreSQL Docker**; DB URL in env; **no SQLite**. |
| **Legacy `services/endpoints/`** | **Option 2** — keep old flag; ship Direct-Origin as `direct_endpoints` separately. |
| **Auth** | **`application`** — app handles auth; not dstack’s job. |
| **Host agent delivery** | **Option B** — separate **`dstack-host-agent` systemd service**. |

### 0.2 Host agent Option B (frozen)

```text
Server (laptop POC / later prod VM)
   ├──► dstack-shim           (Docker jobs only)
   └──► dstack-host-agent     (Caddy Host routes + inventory + local health)

Public clients
   └──► Cloudflare → machine:443 Caddy → container
        (no laptop / dstack server in the request path)
```

Installed on every Direct-Origin-capable VM via `prepare_node.sh` / cloud bootstrap. Own systemd unit, own control-plane identity, independent upgrade from shim.

### 0.3 Will Option B work well in production?

**Yes.** Option B is the production-appropriate packaging for this architecture.

| Concern | Production behavior with B |
|---------|----------------------------|
| Control plane / laptop down | **Traffic keeps working** — CF → host Caddy → containers. Only *new* allocate/DNS/recovery needs the server. |
| Shim restart / job churn | Ingress agent + Caddy stay up; existing routes remain. |
| Blast radius | Route bugs don’t take down the job runner (and vice versa). |
| Upgrades | Roll host-agent and shim on different schedules. |
| Multi-cloud VMs | Same agent contract on E2E/AWS/Azure/GCP Linux images. |
| ~150 endpoints, 1–5 per host | Light load; exact DNS + small per-host Caddy configs scale fine. |
| Security | Privileged ingress API separated from container lifecycle binary. |

**Still required for real prod (B alone is not enough):**

1. Move control plane off the laptop to an always-on VM when leaving POC.  
2. Managed/backed-up PostgreSQL (not only laptop Docker).  
3. systemd restart policies + **on-disk desired routes** so agent reboot re-applies Caddy.  
4. Automated Origin CA / Full (strict) TLS per host.  
5. Agent auth + “only labeled containers as upstreams.”  
6. DNS soft-limit + reconciliation with generation fencing.  
7. WebRTC/UDP still a later phase.

**Bottom line:** B matches Design.md and your “dstack must not be the tunnel” rule. Laptop POC proves the data plane; production is mainly operationalizing server/DB/agent/TLS — not switching back to shim-in-process.

### 0.4 Derived POC capacity numbers

| Parameter | Value |
|-----------|-------|
| Max exposed endpoints (P0 soft cap) | **150** |
| Containers per machine | **1–5** |
| Implied machine count (approx.) | ~30–150 hosts depending on density |
| Cloudflare records (HTTP only) | ≈ **1 A/AAAA per endpoint** → budget **≤150** (+ existing zone records) |
| `DSTACK_DIRECT_ORIGIN_DNS_SOFT_LIMIT` default | **150** |

### 0.5 Derived control-plane DB setup (POC)

- Run Postgres via Docker Compose (or `docker run`) on the laptop.  
- Put connection string in `dstack/.env`, e.g.:

```bash
DSTACK_DATABASE_URL=postgresql+asyncpg://dstack:dstack@127.0.0.1:5432/dstack
# exact key name must match whatever the fork already uses for DB URL — align at implementation
```

- Direct-Origin **refuses to start** allocation paths if DB is SQLite.  
- You may `ssh -L 5432:127.0.0.1:5432` from another machine to inspect the same DB.

---

## 1. Requirement summary (from Design.md)

### 1.1 Goal

Deploy containers across SSH/cloud VMs and give each independently exposed container a **stable public HTTPS URL**:

```text
https://ep-<random>.winsli.com
```

Ownership is tied to a **logical deployment session**, not a Docker container ID. Recoverable restarts keep the same hostname.

### 1.2 Non-negotiable data plane

```text
Client → Cloudflare → Machine public IP:443 → Host Caddy → App container
```

- **dstack must not relay application traffic** (FR-029).  
- Apps must keep serving if laptop/dstack is down (FR-030).  
- No Cloudflare Tunnel, no Cloudflare Worker, no central dstack gateway for this feature.

### 1.3 DNS model (Option A)

**Exact proxied A/AAAA record per endpoint**, not a single wildcard:

```text
ep-a.winsli.com → <host public IP>
ep-b.winsli.com → <same or other host public IP>
```

Host Caddy demuxes by `Host` header to the private container target.

### 1.4 Control-plane duties only

| Duty | Detail |
|------|--------|
| Deploy | OCI via existing dstack fleets/backends |
| Allocate URL | `ep-<id>.winsli.com` in PostgreSQL |
| Map URL → origin | Persist hostname ↔ service/run/job/child ↔ host public IP ↔ private target |
| Install host route | Via host agent → Caddy (nginx later) |
| Create/update/delete CF DNS | Exact record; store Cloudflare record ID |
| Health | Configurable local + public checks (30s/60s), results in DB |
| Recovery | Restart then redeploy; keep endpoint ownership |
| Audit | Operations, bindings, generations |

### 1.5 Supported workload shapes (P0 vs later)

| Shape | P0? |
|-------|-----|
| Native dstack service replica → one URL per replica | P0 |
| Plain HTTP app (FastAPI/nginx/Caddy inside image) | P0 |
| Host Caddy in front | P0 |
| Backends: E2E SSH **and** AWS/Azure/GCP VMs | P0 (scope B) |
| App-layer auth only (`direct_endpoints.auth.mode: application`) | P0 |
| Managed child Docker containers + register API | P1 (design-ready) |
| WebRTC UDP media ports + ICE | Deferred (not P0 implementation) |
| dstack-enforced endpoint JWT / host auth middleware | Out of scope (app handles auth) |

---

## 2. Gap vs current fork

Existing code under `src/dstack/_internal/server/services/endpoints/` and docs such as `CLOUDFLARE_ENDPOINT_OPS.md` implement an earlier model:

| Current fork | Design.md Direct-Origin |
|--------------|-------------------------|
| Wildcard DNS `*.domain` once | Exact DNS per endpoint |
| Optional Cloudflare Tunnel / in-server proxy / gateway | Direct to host public IP |
| Route push toward dstack gateway | Host-level Caddy via agent |
| Feature flag `DSTACK_SERVER_ENDPOINTS_ENABLED` + `endpoints:` YAML | `direct_endpoints:` policy; no native gateway data plane |
| SQLite-tolerant smoke | PostgreSQL required for allocation locking / scale |

**LLD decision (frozen):** Implement Direct-Origin as a **parallel** feature (`direct_endpoints` + `DSTACK_DIRECT_ORIGINS_ENABLED`). **Keep** existing `services/endpoints/` (wildcard/gateway) behind its current flag for compatibility. Do **not** extend `ensure_wildcard` for Direct-Origin. The two systems must not manage the same hostname simultaneously.

---

## 3. LLD component map

```text
┌─────────────────────────────────────────────────────────────┐
│ dstack server (control plane)                               │
│  routers/direct_endpoints.py                                │
│  routers/managed_children.py                                │
│  services/direct_endpoints/                                 │
│     allocation, lifecycle, dns_controller, host_routes,     │
│     media_ports, health, recovery, reconciliation, audit    │
│  background: direct_endpoint_reconciliation, health workers │
│  PostgreSQL: direct_* tables                                │
└───────────────┬───────────────────────────┬─────────────────┘
                │ control APIs only         │ Cloudflare API
                v                           v
┌───────────────────────────┐     ┌─────────────────────────┐
│ Host Agent (per machine)  │     │ Cloudflare zone         │
│  - inventory / capabilities│     │  exact A/AAAA records   │
│  - Caddy route manager    │     └─────────────────────────┘
│  - port / firewall (later)│
│  - local health           │
│  - ACK generation/revision│
└───────────────┬───────────┘
                │ loopback / docker net
                v
┌───────────────────────────┐
│ App container(s)          │
│  HTTP :private_port       │
│  optional inner nginx/Caddy│
└───────────────────────────┘

Public path (no dstack):
Client → CF → host:443 Caddy → 127.0.0.1:mapped_port → container
```

### 3.1 Module responsibilities

| Module | Responsibility |
|--------|----------------|
| `core/models/direct_endpoints.py` | Pydantic: policy, states, API request/response, host route payloads |
| `allocation.py` | Atomic hostname reserve (`FOR UPDATE SKIP LOCKED`), generation bump on new session |
| `lifecycle.py` | State machine transitions; bind/release/quarantine; session ownership |
| `dns_controller.py` | Cloudflare CRUD + quota + reconcile by stored record ID |
| `host_routes.py` | Desired route projection; agent RPC; ACK with generation fencing |
| `health.py` | Local + public checkers; write `direct_endpoint_health_*` |
| `recovery.py` | Restart/redeploy policy; never release on health failure alone |
| `reconciliation.py` | Converge desired DNS + host route + container presence |
| `media_ports.py` | UDP leases (Phase 6) |
| `audit.py` | Structured events |
| Host agent `route_manager.py` | Render Caddy snippet, `caddy validate`, atomic replace, reload, ACK |
| Host agent `docker_inventory.py` | Trusted labels → private HTTP target |

---

## 4. Configuration LLD

### 4.1 Feature flags / env (server)

| Variable | Purpose | Default |
|----------|---------|---------|
| `DSTACK_DIRECT_ORIGINS_ENABLED` | Master switch | unset/false |
| `DSTACK_DIRECT_ORIGIN_DOMAIN` | Apex e.g. `winsli.com` | required when enabled |
| `DSTACK_CF_ZONE_ID` | Cloudflare zone | required for DNS |
| `DSTACK_CF_API_TOKEN` | Zone DNS Edit | required for DNS |
| `DSTACK_DIRECT_ORIGIN_HEALTH_LOCAL_INTERVAL_SECONDS` | Local check | `30` |
| `DSTACK_DIRECT_ORIGIN_HEALTH_PUBLIC_INTERVAL_SECONDS` | Public HTTPS check | `60` |
| `DSTACK_DIRECT_ORIGIN_HEALTH_TIMEOUT_SECONDS` | Per check | `5` |
| `DSTACK_DIRECT_ORIGIN_HEALTH_FAILURE_THRESHOLD` | Before recovery | `3` |
| `DSTACK_DIRECT_ORIGIN_QUARANTINE_SECONDS` | Post-release reuse delay | `600` |
| `DSTACK_DIRECT_ORIGIN_DNS_SOFT_LIMIT` | Block create when at/above POC cap | **`150`** (max exposed containers) |
| `DSTACK_DATABASE_URL` (or fork-equivalent) | PostgreSQL DSN for laptop Docker Postgres | required; **SQLite rejected** for Direct-Origin |

### 4.2 Service YAML (`direct_endpoints`)

Canonical shape from Design.md §13.1. P0 validator must accept at least:

```yaml
type: service
name: demo-api
image: ...
port: 8080
gateway: false          # native gateway must NOT be used for data plane
replicas: 1
fleets: [e2e-ssh-fleet]
probes:
  - type: http
    url: /healthz
    interval: 30s
direct_endpoints:
  enabled: true
  mode: per-replica
  domain: winsli.com
  auth:
    mode: application   # P0 frozen: app handles auth; dstack does not enforce
  health:
    local_interval_seconds: 30
    public_interval_seconds: 60
    failure_threshold: 3
  lifecycle:
    preserve_hostname: true
    release_on_session_end: true
    quarantine_seconds: 600
```

**Config generation:** Update `e2e/generate_configs.sh` so regenerated YAML **always** preserves `direct_endpoints` (regression test required). Do not confuse with legacy `endpoints:` block.

### 4.3 Compatibility with existing `endpoints:` block (Option 2)

- Direct-Origin reads **`direct_endpoints` only** (`DSTACK_DIRECT_ORIGINS_ENABLED`).  
- Legacy controller reads **`endpoints:`** only (`DSTACK_SERVER_ENDPOINTS_ENABLED` / existing flag).  
- If **both** blocks are present on one service → **validation error**.  
- Both features may exist in the binary; they must not bind the same hostname/DNS record.

---

## 5. Data model LLD (PostgreSQL)

Implement Design.md §15 tables via Alembic migrations (new revisions only; never edit applied migrations).

### 5.1 Tables (P0)

1. `direct_origin_machines`  
2. `direct_endpoints`  
3. `direct_endpoint_dns`  
4. `direct_endpoint_host_routes`  
5. `direct_endpoint_health_current`  
6. `direct_endpoint_health_history` (partitioned by `checked_at`)  
7. `endpoint_operations` / `endpoint_idempotency` / `endpoint_audit_events` / `endpoint_binding_history`

### 5.2 Tables (Phase 6+)

- `direct_media_port_leases`  
- `managed_child_containers`  
- `host_agent_identities`  
- `machine_firewall_state`

### 5.3 Critical indexes / constraints

- `direct_endpoints.hostname` **UNIQUE**  
- Allocation: transactional claim of `state='available'` or insert-reserved with advisory/`SKIP LOCKED`  
- `direct_endpoint_dns.cloudflare_record_id` unique where not null  
- Health history retention jobs: detailed 7d, aggregate 90d (Design.md §3.1)

### 5.4 ORM mapping

- Prefer SQLAlchemy models alongside existing `server/models.py` patterns.  
- FK `project_id` must match fork’s project PK type (UUID vs text — **align during implementation**; Design.md uses TEXT as template).

---

## 6. State machine LLD

States (Design.md §16.1):

```text
available → reserved → deploying → binding → verifying → active
                                                      ↘ recovering → active
active|recovering → draining → releasing → quarantined → available
any → error (operable; reconcile may recover)
```

### 6.1 Generation vs route_revision

| Field | Changes when |
|-------|----------------|
| `generation` | Logical deployment **session** ownership changes (reuse after release) |
| `route_revision` | Physical target/route changes within same session (container replace) |
| `auth_epoch` (if token auth) | Credentials must be revoked |

Host agent and DNS reconciler **must reject** commands with stale `(generation, route_revision)`.

### 6.2 Release rules

- Health failure → **recover**, do **not** release.  
- Release only on confirmed session end (run stop / child terminate) or admin force-release.  
- DNS delete + host route remove must ACK (or fail closed / stay `releasing`) before quarantine→available (FR-020 / EP-style fail-closed).

---

## 7. Sequence LLD — activate endpoint (happy path)

```text
1. User: dstack apply service (direct_endpoints.enabled)
2. Server: plan/run as today; forbid gateway data-plane assignment for this service
3. On job scheduled on machine M:
   a. Ensure machine row + capabilities (public IPv4, ingress=caddy, agent healthy)
   b. Allocate endpoint row (RESERVED), hostname ep-<rand>.winsli.com
   c. Persist operation (PENDING → RESOURCES_RESERVED)
4. Deploy container; wait native probes READY
5. Resolve trusted private target (e.g. 127.0.0.1:<published_port>) via agent inventory
6. BINDING: upsert host route desired state; agent applies Caddy file; ACK
7. VERIFYING: local GET through host:443 Host header (or agent local verify)
8. DNS_APPLIED: dns_controller CreateRecord A/AAAA → origin_ip; store record_id
9. PUBLIC_VERIFIED: GET https://ep-…/healthz from control plane (or worker)
10. ACTIVE; return url in run/service options + APIs
```

**Ordering note (Design.md §8.5):** Prefer **host route before DNS** so early DNS hits do not blackhole. During DNS TTL/propagation, brief failures are acceptable; isolation > fake zero-downtime.

### 7.1 Control-plane offline acceptance

After ACTIVE:

1. Stop dstack server.  
2. From external network: `curl https://ep-….winsli.com/…` still succeeds.  
3. Pass = FR-029/FR-030 satisfied.

---

## 8. Host agent LLD (P0) — Option B frozen

### 8.1 Packaging

- Binary or Python service: **`dstack-host-agent`**  
- systemd unit: `dstack-host-agent.service` (Restart=always)  
- Installed/updated by `e2e/prepare_node.sh` and cloud VM bootstrap  
- Mutual auth with server: per-machine token in `host_agent_identities`  
- **On-disk desired route state** so reboot re-applies Caddy without waiting for a full server rewrite  
- Shim remains responsible only for Docker job lifecycle
### 8.2 Agent API (host-local or reverse connection)

Minimum RPCs:

| RPC | Purpose |
|-----|---------|
| `GetCapabilities` | public_ipv4/ipv6, arch, caddy version, udp pool |
| `UpsertHttpRoute` | hostname, private_target, generation, route_revision, tls material refs |
| `RemoveHttpRoute` | hostname, generation, route_revision |
| `VerifyHttpRoute` | local probe with Host header |
| `ListContainers` | trusted labeled inventory |
| `Heartbeat` | agent_boot_id, ingress health |

Public admin of Caddy must bind **127.0.0.1 only**.

### 8.3 Caddy layout (Design.md §14)

```text
/etc/caddy/Caddyfile          # imports endpoints/*.caddy
/etc/caddy/endpoints/<host>.caddy
/etc/caddy/certs/origin.pem
/etc/caddy/certs/origin.key
```

Update algorithm: validate → atomic replace → reload → verify → ACK (Design.md §14.3). Serialize updates per host.

### 8.4 Origin TLS (P0)

- Cloudflare SSL mode: **Full (strict)**  
- Install Cloudflare Origin CA cert covering `*.winsli.com` or exact names (automation later; P0 may install manually on E2E once)  
- Per-machine keys preferred before fleet scale

---

## 9. Cloudflare DNS controller LLD

### 9.1 Operations

`CreateRecord | GetRecord | ListRecords | UpdateRecord | DeleteRecord | ReconcileRecord | CheckQuota`

Rules:

- Always persist `cloudflare_record_id`.  
- Never blind recreate; GET/PATCH by ID.  
- On conflict (existing unmanaged record) → **error**, do not delete foreign records.  
- Proxied=`true`, ttl=`1` for proxied records.  
- IPv4 A and optional AAAA when machine dual-stack (FR-017).

### 9.2 Reassignment (cross-machine)

Preserve hostname; update origin IP; fence old generation; verify; cleanup old host route (Design.md §8.6).

### 9.3 Quota

Before create: `CheckQuota`; enforce `DSTACK_DIRECT_ORIGIN_DNS_SOFT_LIMIT`. Surface clear API error when exhausted.

---

## 10. Health & recovery LLD

### 10.1 Check types

| `check_type` | Where | Interval default |
|--------------|-------|------------------|
| `container_local` | Agent → private target readiness URL | 30s |
| `host_ingress` | Agent → Host header via local 443 | 30s |
| `public_https` | Server worker → `https://hostname/...` | 60s |

Configurable per Design.md / YAML / env.

### 10.2 Persistence

- Upsert `direct_endpoint_health_current`  
- Append `direct_endpoint_health_history`  
- Retention workers for 7d/90d

### 10.3 Recovery policy (defaults)

```text
failure_threshold consecutive fails
  → state RECOVERING
  → restart container (max_restarts)
  → if still failing: redeploy (max_redeploys)
  → cooldown_seconds
  → endpoint ownership UNCHANGED
```

Loop prevention: cooldown + max attempts + audit events (FR-038).

---

## 11. Management API LLD

Project-scoped, existing dstack authn/authz.

### 11.1 Direct endpoints

| Method | Path | Purpose |
|--------|------|---------|
| POST | `/api/project/{project}/direct-endpoints/allocate` | Reserve hostname |
| POST | `/api/project/{project}/direct-endpoints/bind` | Bind workload/target |
| POST | `/api/project/{project}/direct-endpoints/get` | Get by id/hostname |
| POST | `/api/project/{project}/direct-endpoints/list` | Inventory + filters |
| POST | `/api/project/{project}/direct-endpoints/release` | Session release |
| POST | `/api/project/{project}/direct-endpoints/force-release` | Admin |
| POST | `/api/project/{project}/direct-endpoints/reconcile` | Force converge |
| POST | `/api/project/{project}/direct-endpoints/health` | Current health |
| POST | `/api/project/{project}/direct-endpoints/health-history` | Logs |
| POST | `/api/project/{project}/direct-endpoints/transfer` | Controlled move |

### 11.2 Machines / children (P1+)

As Design.md §19.2–19.3.

**List response must include** URL ↔ service mapping fields: `hostname`, `url`, `state`, `owner_run_id`, `owner_job_id`, `replica_num`, `machine.public_ip`, `private_http_target`, `generation`, health summary.

---

## 12. Integration points in this fork (implementation checklist)

Locate and wire (do not implement in this doc revision):

1. `ServiceConfiguration` / params — add `direct_endpoints` model; `gateway: false` validation when enabled.  
2. Service assign path — **skip** native gateway / in-server public URL as the public origin when Direct-Origin enabled.  
3. Job running / replica ready hooks — call allocate/bind/activate.  
4. Run/job stop hooks — release.  
5. Background pipeline — reconciliation + health workers (follow existing `pipeline_tasks` patterns; **no network calls inside open DB transactions** — per `contributing/DATABASE.md`).  
6. Shim/fleet SSH bootstrap — install host agent + Caddy.  
7. Migrations under `server/migrations/versions/`.  
8. Tests under `src/tests/direct_endpoints/` (unit + hermetic mocks for CF/agent).

---

## 13. Phased implementation plan (closes Design.md roadmap)

### Phase 1 — Host networking POC (manual + scripts)

**Deliver**

- Caddy on one E2E host with Origin CA.  
- Two containers on loopback ports.  
- Two exact CF DNS records → E2E public IP.  
- External HTTPS works with **dstack server stopped**.

**Exit criteria:** FR-016, FR-018, FR-029, FR-030 smoke.

### Phase 2 — Data models + APIs (no full automation)

**Deliver**

- Migrations for P0 tables.  
- allocate/list/get/release APIs.  
- Idempotency + generation fields.

**Exit criteria:** Registry persists across server restart; unique hostname constraint proven.

### Phase 3 — Host agent

**Deliver**

- Agent install via `prepare_node.sh`.  
- Upsert/Remove/Verify routes.  
- Heartbeat + capabilities → `direct_origin_machines`.

**Exit criteria:** Server can install route without SSH-from-operator; ACK fencing works.

### Phase 4 — Lifecycle integration

**Deliver**

- `direct_endpoints` on service apply for E2E SSH fleet.  
- Auto activate sequence §7.  
- Preserve hostname on container restart.  
- Release on run stop + quarantine.

**Exit criteria:** `dstack apply` → public URL; stop → DNS+route cleanup.

### Phase 5 — Cloudflare controller hardening

**Deliver**

- Full dns_controller + quota + reconcile.  
- Cross-machine transfer (optional if single host POC).

**Exit criteria:** Idempotent create/update/delete; no duplicate records.

### Phase 6 — Health + recovery

**Deliver**

- Local + public checkers, history, restart/redeploy policy.

**Exit criteria:** FR-031–FR-040 for HTTP services.

### Phase 7 — Managed children (optional after P0)

**Deliver**

- register/list/terminate APIs + security model.

### Phase 8 — WebRTC/UDP

**Deliver**

- Port leases 30000–39999, firewall, ICE advertise host public IP (not docker IP).

### Phase 9 — Multi-host / 100–150 validation

**Deliver**

- Scale test, metrics (§25), split-brain prevention if two control planes.

---

## 14. Testing strategy

| Layer | What |
|-------|------|
| Unit | allocation races, state machine, generation fencing, DNS idempotency mocks |
| Component | agent Caddy render/reload with temp dirs |
| Integration | one E2E machine, real CF zone (or recorded HTTP), PostgreSQL |
| Acceptance | Design.md §23 checklist items relevant to HTTP Direct-Origin |
| Negative | server down traffic still works; stale generation rejected; unknown Host rejected by Caddy |

Hermetic CI: mock Cloudflare + agent; no real DNS in default pytest.

---

## 15. Observability (P0 subset)

Emit counters (no high-cardinality endpoint labels in Prometheus):

- `direct_endpoint_allocations_total`  
- `direct_endpoint_active_total`  
- `direct_endpoint_dns_sync_failures_total`  
- `direct_endpoint_route_sync_failures_total`  
- `host_agent_connected_total`  
- `direct_endpoint_public_check_latency_ms` (histogram)

Per-endpoint detail stays in PostgreSQL.

---

## 16. Security LLD (P0)

- CF token only on control plane; never in app images.  
- App ports not published publicly; only Caddy :443 (and later UDP media).  
- Caddy rejects unknown hostnames.  
- Agent auth required for route mutations.  
- Do not use dstack admin token as end-user app token (Design.md §9.4).  
- Prefer Cloudflare IP allowlist / Authenticated Origin Pulls when ready (P1).

---

## 17. Explicit non-goals for P0 implementation

- Laptop Cloudflare Tunnel as production data plane.  
- Wildcard-only DNS as the long-term Direct-Origin mode.  
- Relaying HTTP through dstack server proxy for public clients.  
- Unique public IP per container on a single VM.  
- Full WebRTC TURN mesh (Phase 8).

---

## 18. Traceability matrix (requirements → LLD)

| Design ID | LLD section |
|-----------|-------------|
| FR-011–FR-020 | §§5–9, 11 |
| FR-021–FR-022, FR-029–FR-030 | §§1.2, 7, 8 |
| FR-031–FR-040 | §10 |
| FR-001–FR-004, FR-010 | §§4, 12, Phase 4 |
| FR-023–FR-028 | Phase 8 / `media_ports` |
| DNS Option A | §9 |
| Host Caddy | §8 |
| DB | §5 |
| APIs | §11 |
| Roadmap | §13 |

---

## 19. Next action

P0 decisions are frozen (including host-agent **B**).

1. Start **Phase 1** — Caddy on E2E + ≤2 exact CF DNS records + curl with dstack server stopped.  
2. Bring up **laptop PostgreSQL Docker** + env DSN (no SQLite).  
3. Phase 2 — migrations/APIs under `direct_endpoints`; leave legacy `services/endpoints/` intact.  
4. Phase 3 — implement/install **`dstack-host-agent`** systemd service.

**No application/feature code has been changed in producing this document revision.**
