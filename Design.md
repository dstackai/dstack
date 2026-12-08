
# dstack Direct-Origin Endpoint Controller
## Final System Design (HLD + LLD), Requirements and Developer Implementation Guide

**Version:** 1.0  
**Date:** December 8, 2026  
**Project domain:** `winsli.com`  
**Architecture:** Option A — Cloudflare exact DNS records  
**Control plane:** Existing dstack fork  
**Target infrastructure:** E2E SSH, AWS, Azure, GCP and compatible VM/bare-metal providers  
**Status:** Approved design baseline; custom functionality remains to be implemented and tested

---

# 1. Executive Summary

## 1.1 Objective

Extend dstack to create a distributed container hosting platform capable of deploying and managing CPU/GPU applications across multiple cloud providers and SSH-managed machines.

Each independently exposed container must receive a unique, stable HTTPS URL.

Example:

- `https://ep-1a2b3c.winsli.com`
- `https://ep-4d5e6f.winsli.com`
- `https://ep-7a8b9c.winsli.com`

The endpoint must remain associated with the logical deployment session, even when the underlying container is restarted or replaced.

The system must support:

1. Standard dstack service replicas.
2. Multiple child Docker containers launched under a managed dstack workload.
3. Applications with nginx or Caddy inside the container.
4. Applications that expose HTTP directly.
5. HTTPS and WebSocket traffic.
6. WebRTC signaling and UDP media.
7. Per-deployment endpoint authentication policies.
8. Configurable health checks.
9. Automatic restart and redeployment.
10. Persistent endpoint, routing and monitoring records.

## 1.2 Critical Architecture Requirement

**The dstack server must not process or relay application traffic.**

Public HTTP traffic must flow through:

```text
Client
   |
   v
Cloudflare
   |
   v
Actual machine public IP
   |
   v
Host-level Caddy
   |
   v
Exact application container
```

WebRTC media must use a separate direct UDP path:

```text
Browser / WebRTC Client
   |
   | ICE / DTLS-SRTP over UDP
   v
Actual machine public IP + allocated UDP port
   |
   v
Exact media container
```

dstack is responsible for deployment, configuration and monitoring only.

Application hosting must continue when the dstack server or developer laptop is unavailable.

## 1.3 Chosen Cloudflare Architecture

Use **Option A: exact DNS records per exposed endpoint**.

For example:

```text
ep-a.winsli.com -> E2E machine public IP
ep-b.winsli.com -> E2E machine public IP
ep-c.winsli.com -> AWS machine public IP
ep-d.winsli.com -> Azure machine public IP
```

Records are proxied through Cloudflare for HTTP/HTTPS/WSS.

No Cloudflare Worker is required.

No Cloudflare Tunnel is required.

No central dstack gateway is required.

---

# 2. Confirmed Requirements

## 2.1 POC Infrastructure

| Parameter | Confirmed |
|---|---|
| Machines | 100–150 |
| Containers per machine | 2–5 |
| Exposed container endpoints | Approximately 200–750 |
| Machine IP | Public IPv4 and/or IPv6 |
| Cloud providers | E2E, AWS, Azure and other compatible dstack backends |
| Deployments | Native dstack replicas and managed child Docker containers |
| Host router | Caddy initially; nginx supported |
| Host agent | Authorized privileged installation and management |
| Domain | `winsli.com` |
| Endpoint format | `ep-<random-id>.winsli.com` |
| Cloudflare routing | Exact per-endpoint DNS records |
| Authentication | Configurable per deployment |
| HTTP protocols | HTTP, HTTPS, WS, WSS |
| Media protocols | WebRTC signaling and UDP media |
| Health checks | Configurable, initially 30 or 60 seconds |
| Recovery | Restart, then redeploy if required |
| Database | PostgreSQL |
| Control-plane environments | Laptop for development, dedicated server for production POC |

## 2.2 DNS Capacity

The POC capacity depends on the number of publicly exposed containers.

| Machines | Exposed containers/machine | Endpoint records |
|---:|---:|---:|
| 100 | 2 | 200 |
| 100 | 3 | 300 |
| 100 | 5 | 500 |
| 150 | 2 | 300 |
| 150 | 3 | 450 |
| 150 | 5 | 750 |

The values above assume one DNS record per exposed HTTPS hostname.

Additional A/AAAA records for dual-stack origins or separate media hostnames increase the total.

For Cloudflare record planning:

- Free zones created on or after September 1, 2024: 200 default records.
- Older Free zones: 1,000 default records.
- Pro: 3,500 default records.
- Business: 3,500 default records.

**Recommendation:** Verify the actual `winsli.com` zone quota before load testing. Budget for at least 750 endpoint records, plus existing records and operational headroom.

No plan upgrade should be assumed without checking actual entitlement and quota.

---

# 3. Assumptions and Decisions

## 3.1 Assumptions

These are the proposed implementation defaults.

| Area | Assumption |
|---|---|
| Operating system | Linux, initially Ubuntu |
| Container runtime | Docker/OCI runtime managed by dstack |
| Application image format | OCI image |
| CPU architecture | amd64 or arm64, matched to host |
| GPU execution | Supported GPU runtime with compatible drivers |
| Public HTTP port | TCP 443 |
| Host ingress | One Caddy process per machine |
| Container HTTP network | Private container address or loopback-bound published port |
| UDP media | Individually allocated UDP ports on each machine |
| DNS | One proxied exact A or AAAA record per HTTPS endpoint |
| Certificate | Validated Cloudflare-compatible origin TLS |
| Auth | Public or protected, selected per deployment |
| Detailed health retention | 7 days initially |
| Aggregated health retention | 90 days initially |
| Container restart threshold | 3 consecutive failed checks |
| Redeploy policy | Attempt restart, then redeploy if failures persist |
| Maximum concurrent services per machine | Governed by actual CPU, GPU, memory and port capacity |
| Production dstack server | Dedicated VM/server |
| Local dstack | Development and staging |

These assumptions should be recorded in configuration rather than hardcoded.

## 3.2 Production Control Plane versus Laptop

The user requires both environments.

Recommended separation:

```text
Developer Mac
    |
    +-- Local dstack development instance
    +-- Development database
    +-- Test domain namespace

Production POC server
    |
    +-- Production dstack instance
    +-- Production PostgreSQL
    +-- Cloudflare controller
    +-- Health and reconciliation workers
    +-- 100–150 managed machines
```

Do not run two independent controllers against the same machines and endpoint records without coordination.

If both controllers must manage the same environment, use shared PostgreSQL, leader election or equivalent database-backed reconciliation leases.

Avoid split-brain ownership.

---

# 4. Functional Requirements

## 4.1 Deployment

| ID | Requirement | Priority |
|---|---|---|
| FR-001 | Deploy OCI containers using existing dstack provisioning | P0 |
| FR-002 | Support VM/SSH and bare-metal backends | P0 |
| FR-003 | Support 2–5 independently exposed containers per machine | P0 |
| FR-004 | Support native dstack service replicas | P0 |
| FR-005 | Support managed child Docker containers | P0 |
| FR-006 | Support CPU and GPU workloads | P0 |
| FR-007 | Validate architecture and runtime compatibility | P0 |
| FR-008 | Support private OCI registries | P1 |
| FR-009 | Use immutable image digests for production deployments | P1 |
| FR-010 | Support long-running services and background jobs | P0 |

## 4.2 Public Endpoints

| ID | Requirement | Priority |
|---|---|---|
| FR-011 | Allocate unique HTTPS hostname | P0 |
| FR-012 | Create exact Cloudflare DNS record | P0 |
| FR-013 | Preserve hostname during recoverable restarts | P0 |
| FR-014 | Persist hostname ownership | P0 |
| FR-015 | Map hostname to exact service/container | P0 |
| FR-016 | Support multiple containers on one public IP | P0 |
| FR-017 | Support IPv4 and IPv6 origins | P0 |
| FR-018 | Install per-host Caddy/nginx routing | P0 |
| FR-019 | Reconcile DNS, host routing and container state | P0 |
| FR-020 | Reassign hostname safely after confirmed release | P0 |

## 4.3 Networking

| ID | Requirement | Priority |
|---|---|---|
| FR-021 | Support HTTPS | P0 |
| FR-022 | Support WebSocket/WSS | P0 |
| FR-023 | Support WebRTC signaling | P0 |
| FR-024 | Support direct WebRTC UDP media | P0 |
| FR-025 | Allocate nonconflicting UDP ports | P0 |
| FR-026 | Advertise valid ICE candidates | P0 |
| FR-027 | Support STUN and optional TURN fallback | P0 |
| FR-028 | Manage firewall rules safely | P0 |
| FR-029 | Never relay application traffic through dstack | P0 |
| FR-030 | Continue serving applications during controller outage | P0 |

## 4.4 Health and Recovery

| ID | Requirement | Priority |
|---|---|---|
| FR-031 | Support 30- and 60-second checks | P0 |
| FR-032 | Check container-local readiness | P0 |
| FR-033 | Check public HTTPS availability | P0 |
| FR-034 | Track host ingress health | P0 |
| FR-035 | Persist check results | P0 |
| FR-036 | Restart unhealthy containers | P0 |
| FR-037 | Redeploy after unsuccessful restart | P0 |
| FR-038 | Prevent recovery loops | P0 |
| FR-039 | Keep endpoint ownership during recovery | P0 |
| FR-040 | Maintain audit history | P0 |

---

# 5. Workload Compatibility

## 5.1 Container Categories

| Type | Deployment support | Public exposure |
|---|---|---|
| nginx static server | Yes | HTTPS |
| Caddy static server | Yes | HTTPS |
| nginx reverse proxy + app | Yes | HTTPS/WSS |
| Caddy reverse proxy + app | Yes | HTTPS/WSS |
| FastAPI / Flask / Django | Yes | HTTPS/WSS |
| Node.js / NestJS | Yes | HTTPS/WSS |
| Go / Java server | Yes | HTTPS/WSS |
| GPU inference API | Yes | HTTPS/WSS |
| LiveKit/media server | Conditional on UDP capabilities | HTTPS signaling + direct UDP |
| Custom WebRTC server | Conditional on ICE and networking compatibility | HTTPS signaling + direct UDP |
| Background queue worker | Yes | No public URL by default |
| Batch training job | Yes | No public URL by default |
| Redis / PostgreSQL | Runtime-dependent | Private TCP, outside HTTP endpoint feature |
| Raw UDP application | Runtime-dependent | Requires explicit UDP exposure policy |

## 5.2 Important Workload Contract

Each publicly exposed container must declare:

- Application image.
- Runtime architecture.
- Resource requirements.
- HTTP listening port.
- Readiness endpoint.
- Authentication policy.
- Deployment lifetime.
- Optional UDP exposure requirements.
- Optional GPU allocation.
- Runtime restart policy.

Container software is not required to include Caddy/nginx if it already provides a compatible HTTP server.

## 5.3 One Container, Multiple Internal Applications

One container may run an internal nginx or Caddy reverse proxy that serves several applications.

Example:

```text
ep-a.winsli.com
       |
       v
Host Caddy
       |
       v
Container A
       |
       v
Internal nginx
       |
       +-- /api -> FastAPI
       +-- /web -> frontend
       +-- /ws  -> WebSocket server
```

This is still **one independently exposed container endpoint**.

If two child containers need two separate public URLs, both must be registered as separate endpoint owners.

---

# 6. High-Level Architecture (HLD)

## 6.1 Public HTTP/WSS Data Plane

```text
                    PUBLIC CLIENTS
                          |
                          v
                     CLOUDFLARE
                 DNS + HTTPS + WAF
                          |
            +-------------+-------------+
            |             |             |
            v             v             v
        E2E Host       AWS Host      Azure Host
        Public IP      Public IP     Public IP
            |             |             |
            v             v             v
        Host Caddy     Host Caddy    Host Caddy
            |             |             |
         +--+--+          |          +--+--+
         |     |          |          |     |
         v     v          v          v     v
       App A App B      App C      App D App E
```

The HTTP request path contains no dstack application gateway.

## 6.2 WebRTC Data Plane

```text
Browser / WebRTC Client
          |
          | Signaling over HTTPS/WSS
          v
       Cloudflare
          |
          v
       Host Caddy
          |
          v
    Media Container
          |
          | SDP / ICE candidates exchanged
          |
          +----------------------------------+
                                             |
Browser / WebRTC Client                      |
          |                                  |
          | Direct UDP media                 |
          v                                  |
 Host public IP + assigned UDP port <--------+
          |
          v
   Exact media container
```

Caddy handles HTTP and WebSocket signaling.

It does not handle raw WebRTC UDP media.

## 6.3 Control Plane

```text
                      DSTACK SERVER
                            |
       +--------------------+--------------------+
       |                    |                    |
       v                    v                    v
   Deployment          Endpoint/DNS          Health and
   Controller          Controller            Recovery
       |                    |                    |
       v                    v                    v
   dstack Run          Cloudflare API       Health Workers
   Management
       |                    |                    |
       +--------------------+--------------------+
                            |
                            v
                        PostgreSQL
                            |
                            v
                   Durable Desired State
                            |
                            v
                   Reconciliation Worker
                            |
                            v
                     Host-side Agent
                            |
              +-------------+-------------+
              |             |             |
              v             v             v
         Docker Runtime  Host Caddy   UDP/Firewall
```

## 6.4 Component Responsibilities

| Component | Responsibility |
|---|---|
| dstack server | Provisioning, run lifecycle, endpoint state and recovery |
| PostgreSQL | Authoritative persistent records |
| Cloudflare | DNS, public HTTP TLS and protection |
| Host agent | Trusted machine-level operations |
| Host Caddy | HTTPS/WSS routing to containers |
| Docker runtime | Container execution and isolation |
| UDP port allocator | Media port reservations |
| WebRTC application | ICE, signaling and media processing |
| Local monitor | Host/container health |
| Public monitor | End-to-end HTTPS health |
| Reconciler | Repair incomplete deployment and routing operations |

---

# 7. HTTP and WebRTC Networking Design

## 7.1 HTTP/WSS Ports

Every machine exposes:

```text
TCP 443 -> Host Caddy
```

Application containers expose private HTTP listeners:

```text
Container A :8080
Container B :8080
Container C :8080
```

The host agent maps them to unique private targets:

```text
127.0.0.1:18081 -> Container A:8080
127.0.0.1:18082 -> Container B:8080
127.0.0.1:18083 -> Container C:8080
```

Alternatively, the host Caddy instance can reach container-private IPs directly where supported.

The host agent must validate that a target belongs to the correct deployment.

## 7.2 HTTP Host Routing

```text
ep-a.winsli.com -> 127.0.0.1:18081
ep-b.winsli.com -> 127.0.0.1:18082
ep-c.winsli.com -> 127.0.0.1:18083
```

The HTTPS hostname selects the backend.

The internal application port may be identical across all containers.

## 7.3 UDP Media Routing

UDP is different.

With one shared public IP, independent media containers need unique UDP port bindings unless a separate protocol-aware media multiplexer is explicitly implemented.

Example:

```text
Machine public IP: 203.0.113.10

203.0.113.10:31000/UDP -> Media Container A
203.0.113.10:31001/UDP -> Media Container B
203.0.113.10:31002/UDP -> Media Container C
```

`203.0.113.10` is a documentation example, not an actual server IP.

The same host port must not be assigned to multiple containers.

## 7.4 Why HTTP Host Routing Cannot Solve UDP

For HTTPS, the hostname is available through TLS and HTTP routing.

For raw WebRTC UDP, there is generally no HTTP Host header that Caddy can use to select a container.

Therefore, one of the following is needed:

- Unique UDP port per container.
- Unique UDP port range per container.
- Dedicated public IP per media container.
- Specialized media-aware UDP routing.

For this POC, use **unique host UDP ports or ranges**.

## 7.5 UDP Port Allocation

Proposed host UDP allocation pool:

```text
30000–39999/UDP
```

For media servers that support UDP multiplexing, allocate one host UDP port per container.

For software requiring a port range, reserve a contiguous nonoverlapping block per container.

The pool must be configurable per machine/provider.

The agent must check actual OS socket ownership before assigning ports.

## 7.6 Port Allocation Record

Example:

```json
{
  "machine_id": "machine-001",
  "endpoint_id": "endpoint-123",
  "deployment_session_id": "session-456",
  "protocol": "udp",
  "public_ip": "203.0.113.10",
  "public_port": 31001,
  "container_port": 31001,
  "state": "allocated"
}
```

For an application that requires an unchanged internal UDP port, Docker may map the selected public port to its fixed container port.

In that case, the media application must correctly advertise the externally mapped IP and port.

Do not assume Docker's port mapping automatically rewrites ICE candidates.

## 7.7 ICE Candidate Requirements

The WebRTC application must advertise a reachable candidate such as:

```text
203.0.113.10:31001/UDP
```

not:

```text
172.17.0.2:31001/UDP
```

A private Docker IP is not normally reachable by internet clients.

The deployment must verify:

- Public IP discovery.
- ICE candidate address.
- Candidate UDP port.
- Public firewall rules.
- Cloud security-group rules.
- Container port mapping.
- STUN connectivity.
- Successful ICE candidate pair selection.

## 7.8 STUN/TURN

STUN helps discover connectivity information.

TURN relays media when direct connectivity cannot be established.

TURN is not needed for every successful direct media connection, but a robust internet-facing WebRTC service should support fallback.

Options:

1. Per-host TURN service.
2. Managed regional TURN infrastructure.
3. External TURN provider.

A per-host TURN deployment avoids one central media relay, but introduces additional credentials, firewall rules and relay port management.

TURN over TLS on port 443 can conflict with the host HTTPS ingress if both attempt to bind the same public IP and port. Use a supported alternative listener, additional IP or explicitly designed protocol multiplexing.

For POC:

- Validate direct UDP first.
- Add TURN fallback for restrictive networks.
- Record selected ICE candidate type and connection failures.
- Do not claim universal WebRTC connectivity until TURN tests pass.

## 7.9 IPv4 and IPv6

The HTTP endpoint may use:

```text
A -> public IPv4
```

or:

```text
AAAA -> public IPv6
```

Both can be proxied through Cloudflare for supported HTTP traffic.

For UDP media:

- IPv4 clients require an IPv4-reachable candidate or a suitable relay.
- IPv6 clients can use IPv6-reachable candidates.
- An IPv6-only origin is not guaranteed to support IPv4-only peers directly.

For the initial WebRTC POC, prefer dual-stack machines or a tested IPv4-compatible media path.

## 7.10 Important DNS Restriction for UDP

A proxied hostname such as:

```text
ep-a.winsli.com
```

resolves to Cloudflare edge addresses for ordinary public DNS clients.

Therefore, do not tell a WebRTC client to send raw UDP to:

```text
ep-a.winsli.com:31001
```

and assume it will reach the E2E machine.

Instead:

- Advertise the actual verified public IP in ICE candidates, or
- Create a separate DNS-only media hostname.

Example:

```text
ep-a.winsli.com       -> Proxied HTTPS/WSS
media-ep-a.winsli.com -> DNS-only origin address
```

A separate media hostname consumes another DNS record.

**Default POC design:** Use the public host IP and allocated UDP port in ICE candidates. Add DNS-only media hostnames only when necessary.

---

# 8. Cloudflare Option A Design

## 8.1 Exact DNS Records

Each publicly exposed container receives an exact proxied DNS record.

Example:

```text
ep-a.winsli.com -> 203.0.113.10
ep-b.winsli.com -> 203.0.113.10
ep-c.winsli.com -> 198.51.100.20
```

The first two containers share a machine.

Cloudflare connects to that machine using the configured origin.

Host-level Caddy selects the exact container.

## 8.2 DNS Controller Operations

Implement:

```text
CreateRecord
GetRecord
ListRecords
UpdateRecord
DeleteRecord
ReconcileRecord
CheckQuota
```

Cloudflare DNS record IDs must be stored.

Never recreate a record blindly during reconciliation.

## 8.3 Cloudflare API Credentials

Use a restricted API token with access only to the required zone.

Store credentials using an approved secret manager.

Never embed them in container images or expose them to application containers.

## 8.4 Record Creation Example

```bash
curl --fail-with-body \
  -X POST \
  "https://api.cloudflare.com/client/v4/zones/$CF_ZONE_ID/dns_records" \
  -H "Authorization: Bearer $CF_API_TOKEN" \
  -H "Content-Type: application/json" \
  --data '{
    "type": "A",
    "name": "ep-a.winsli.com",
    "content": "203.0.113.10",
    "proxied": true,
    "ttl": 1
  }'
```

Replace all example values before execution.

## 8.5 DNS Creation Rules

1. Allocate and reserve hostname in PostgreSQL.
2. Verify no conflicting existing DNS record.
3. Validate selected machine's public address.
4. Install and verify host route.
5. Create managed DNS record.
6. Persist returned Cloudflare record ID.
7. Verify public HTTPS.
8. Mark endpoint active.

If DNS creation fails:

- Do not return an ACTIVE endpoint.
- Retain the durable operation record.
- Retry with backoff.
- Avoid duplicate records.

## 8.6 DNS Reassignment

When an endpoint moves to another machine:

1. Preserve hostname.
2. Allocate new destination resources.
3. Deploy replacement workload.
4. Validate new host ingress.
5. Fence old owner and prevent wrong-tenant forwarding.
6. Update Cloudflare origin address.
7. Verify new public route.
8. Remove the old mapping and cleanup resources.

DNS and host configuration updates are not a single atomic transaction.

During a cross-machine transition, some requests may fail until the change converges.

Correct isolation is more important than pretending that a zero-downtime transition is guaranteed.

---

# 9. Origin TLS and Security

## 9.1 TLS Flow

```text
Client
  |
  | HTTPS
  v
Cloudflare
  |
  | HTTPS with validated origin certificate
  v
Host Caddy
  |
  | Private HTTP
  v
Application container
```

Set Cloudflare SSL/TLS mode to:

```text
Full (strict)
```

## 9.2 Origin Certificates

The host router must present a certificate valid for the requested hostname.

Options:

- Cloudflare Origin CA.
- Public CA certificate.
- ACME DNS-01 wildcard certificate.

For a fleet of 100–150 machines, automate installation, renewal and replacement.

Prefer separate private keys per machine.

Avoid distributing one reusable wildcard private key across the whole fleet.

## 9.3 Cloudflare Origin Protection

For HTTPS:

- Restrict ingress to Cloudflare where feasible.
- Authenticate the Cloudflare-to-origin connection where supported.
- Use a valid certificate.
- Keep application ports private.
- Reject unknown hostnames.
- Protect the host-router administrative interface.

For UDP media:

- Traffic necessarily reaches the media port directly in this design.
- The host firewall and WebRTC protocol security must protect it.
- Do not apply the Cloudflare-only IP restriction to media UDP ports.

## 9.4 Public Endpoint Authentication

Authentication is configurable per deployment.

Proposed modes:

```text
public
token
application
tenant
```

### Public

No endpoint-level access token required.

Use only for deliberately public workloads.

### Token

Validate short-lived, endpoint-scoped tokens.

### Application

Application implements its own authorization.

### Tenant

Restrict access using tenant identity and endpoint generation.

Do not use the dstack administrative API token as a public application token.

## 9.5 Local Authorization

The public application must remain functional while dstack is down.

Therefore, per-request authentication cannot require calling the dstack server.

Use:

- Application-local JWT validation.
- Host-local authentication middleware.
- Locally cached verification keys.
- Cloudflare Access where appropriate.

For browser WebSockets, design authorization around secure cookies, supported handshake mechanisms or application protocols. Browser WebSocket APIs do not provide unrestricted custom-header support.

---

# 10. dstack Fork Integration

## 10.1 Upstream Source Baseline

Use the public source baseline:

```text
dstack version: 0.22.8

commit:
5e8977ffbc74febd5b8d23557501d40839b8abd0
```

The private fork may differ.

Always record its actual commit before modifying it.

## 10.2 Verified Configuration Models

Source:

https://github.com/dstackai/dstack/blob/5e8977ffbc74febd5b8d23557501d40839b8abd0/src/dstack/_internal/core/models/configurations.py

Relevant classes:

```text
ServiceConfigurationParams
ServiceConfiguration
ProbeConfig
ReplicaGroup
```

Relevant upstream concepts:

- Application service port.
- Gateway selection.
- Replicas.
- Replica groups.
- HTTP probes.
- Resource requirements.
- Docker execution.

Extend the service configuration model with a custom `direct_endpoints` policy.

Do not reuse the existing native gateway feature for public data-plane routing.

## 10.3 Persistent Run/Job Models

Source to inspect:

https://github.com/dstackai/dstack/blob/5e8977ffbc74febd5b8d23557501d40839b8abd0/src/dstack/_internal/server/models.py

Relevant identities include:

```text
RunModel
JobModel
```

The extension must map an endpoint to the exact workload identity.

For native replicas:

```text
Project
    |
    v
Run
    |
    v
Replica group + replica number
    |
    v
Job / deployment
    |
    v
Runtime container
```

For child containers:

```text
Project
    |
    v
Parent dstack run
    |
    v
Managed child deployment
    |
    v
Child container identity
```

## 10.4 VM Runtime Reference

Source:

https://github.com/dstackai/dstack/blob/5e8977ffbc74febd5b8d23557501d40839b8abd0/contributing/BACKENDS.md

The VM-based backend architecture uses `dstack-shim` for managing Docker workloads.

This is the preferred initial integration point for machine-level networking.

Container-only backends must be capability-checked separately.

## 10.5 Find the Actual Integration Points

Run in the private fork:

```bash
git rev-parse HEAD

git describe --tags --always --dirty

git grep -n "class ServiceConfigurationParams"

git grep -n "class ServiceConfiguration"

git grep -n "class ProbeConfig"

git grep -n "class RunModel"

git grep -n "class JobModel"

git grep -n "replica_num"

git grep -n "deployment_num"

git grep -n "dstack-shim"

git grep -n "dstack-runner"

git grep -n "instance_health_checks"

git grep -n "gateway"
```

Then inspect run lifecycle transitions, job readiness, Docker creation, shutdown and restart behavior.

The proposed endpoint-controller modules described below must be adapted to the actual fork.

---

# 11. Two Deployment Methods

## 11.1 Method A: Native dstack Service Replicas

Example:

```yaml
type: service

name: api-service

image: ghcr.io/company/api:stable

port: 8080

gateway: false

replicas: 3

probes:
  - type: http
    url: /healthz
    interval: 30s
    timeout: 5s

direct_endpoints:
  enabled: true
  mode: per-replica
  domain: winsli.com
```

The `direct_endpoints` block is a proposed extension.

Expected behavior:

```text
replica 0 -> ep-a.winsli.com
replica 1 -> ep-b.winsli.com
replica 2 -> ep-c.winsli.com
```

Each replica has exclusive endpoint ownership.

If the runtime container is replaced but the logical replica session remains active, the hostname stays unchanged.

## 11.2 Method B: Managed Child Docker Containers

Some deployments require one dstack-managed workload to create several child Docker containers on the same machine.

Example:

```text
E2E Machine
    |
    v
Parent dstack workload
    |
    +-- Child container A
    +-- Child container B
    +-- Child container C
```

Each child can receive its own endpoint:

```text
Child A -> ep-a.winsli.com
Child B -> ep-b.winsli.com
Child C -> ep-c.winsli.com
```

Upstream dstack does not automatically treat arbitrary Docker children as separately managed service replicas.

A custom trusted registration mechanism is required.

## 11.3 Child Registration API

Proposed internal API:

```text
POST /api/project/{project}/managed-children/register
```

Example request:

```json
{
  "parent_run_id": "run-parent",
  "child_id": "child-a",
  "image_digest": "sha256:example",
  "http_port": 8080,
  "expose": true,
  "media": {
    "enabled": true,
    "protocol": "udp",
    "port_mode": "single"
  }
}
```

The request must be authenticated using a short-lived identity bound to the parent run and host.

The host agent or shim verifies the child container and its resources.

Do not accept arbitrary Docker runtime IDs as proof of ownership from an untrusted caller.

## 11.4 Child Container Security

Do not expose the raw Docker socket to ordinary application containers.

Recommended:

- Trusted host agent owns Docker operations.
- Parent workload requests authorized child operations.
- Agent enforces image/resource/port policies.
- Agent records parent-child ownership.
- Agent cleans up children when the parent session terminates.
- Children cannot install arbitrary public host routes.

If Docker-in-Docker is used, test its network and port-publication behavior separately; it must not be assumed equivalent to host-managed child Docker containers.

## 11.5 Reconciliation for Child Containers

After restart:

1. Enumerate managed child records.
2. Enumerate actual Docker containers.
3. Match by trusted labels and deployment identity.
4. Verify allocated resources and ports.
5. Restore intended host routing.
6. Mark unexpected or missing children appropriately.
7. Never reassign a hostname solely because a child heartbeat is missing.

---

# 12. Proposed Repository Structure

The following is a proposed extension layout.

```text
src/dstack/_internal/
|
+-- core/
|   +-- models/
|       +-- direct_endpoints.py
|
+-- server/
|   |
|   +-- routers/
|   |   +-- direct_endpoints.py
|   |   +-- managed_children.py
|   |
|   +-- services/
|   |   +-- direct_endpoints/
|   |       +-- allocation.py
|   |       +-- lifecycle.py
|   |       +-- capabilities.py
|   |       +-- dns_controller.py
|   |       +-- host_routes.py
|   |       +-- media_ports.py
|   |       +-- health.py
|   |       +-- recovery.py
|   |       +-- reconciliation.py
|   |       +-- audit.py
|   |
|   +-- background/
|   |   +-- pipeline_tasks/
|   |       +-- direct_endpoint_reconciliation.py
|   |
|   +-- migrations/
|       +-- versions/
|
+-- shim_or_host_agent_extension/
|   +-- route_manager.py
|   +-- docker_inventory.py
|   +-- port_allocator.py
|   +-- firewall_manager.py
|   +-- health_collector.py
|
tests/
    +-- direct_endpoints/
```

Preserve upstream behavior when the new feature is disabled.

---

# 13. Configuration Model

## 13.1 Proposed Endpoint Policy

```yaml
direct_endpoints:
  enabled: true

  domain: winsli.com
  mode: per-replica

  hostname:
    prefix: ep
    strategy: random

  routing:
    provider: cloudflare_exact_dns
    host_proxy: caddy
    public_https_port: 443

  tls:
    mode: cloudflare_full_strict

  auth:
    mode: application

  health:
    local_interval_seconds: 30
    public_interval_seconds: 60
    timeout_seconds: 5
    failure_threshold: 3

  recovery:
    enabled: true
    restart_first: true
    max_restarts: 1
    redeploy_after_restart_failure: true
    max_redeploys: 2
    cooldown_seconds: 600

  lifecycle:
    preserve_hostname: true
    release_on_session_end: true
    quarantine_seconds: 600
```

All fields in this block are proposed custom fields.

## 13.2 Proposed WebRTC Configuration

```yaml
direct_endpoints:
  enabled: true
  domain: winsli.com

  http:
    port: 7880
    websocket: true

  media:
    enabled: true
    protocol: webrtc
    transport: udp
    allocation: per-container
    port_mode: single
    public_port_range: "30000-39999"

    advertise:
      strategy: verified_public_ip

    stun:
      enabled: true

    turn:
      enabled: true
      strategy: managed_or_external

  health:
    local_interval_seconds: 30
    public_interval_seconds: 60
```

The application must support the selected media port mode.

A media application that requires a broad UDP port range must declare that requirement instead of requesting a single-port allocation.

## 13.3 Configuration Generation

Update:

```text
generate_configs.sh
apply_and_test.sh
```

and any related configuration-generation code so the custom endpoint configuration is always preserved.

Add regression tests verifying that:

- `direct_endpoints` survives regeneration.
- DNS policy survives reapplication.
- Media port policy survives reapplication.
- Auth policy survives reapplication.
- Invalid combinations fail validation.

---

# 14. Host-Level Caddy Design

## 14.1 Installation

Install Caddy as a host-managed service.

The host agent is responsible for:

- Installation.
- Starting and stopping.
- Configuration generation.
- Route updates.
- Configuration validation.
- Reloading.
- Health reporting.
- Restart recovery.

## 14.2 Example Caddy Configuration

```caddyfile
{
    admin 127.0.0.1:2019
}

import /etc/caddy/endpoints/*.caddy
```

Each endpoint receives a managed route file.

Example:

`/etc/caddy/endpoints/ep-a.winsli.com.caddy`

```caddyfile
ep-a.winsli.com {
    tls /etc/caddy/certs/origin.pem /etc/caddy/certs/origin.key

    reverse_proxy 127.0.0.1:18081
}
```

The origin certificate must cover the hostname.

## 14.3 Route Update Algorithm

1. Validate authorized endpoint generation.
2. Resolve the trusted container target.
3. Render route configuration.
4. Write a temporary file.
5. Validate the complete Caddy configuration.
6. Atomically replace managed configuration.
7. Reload Caddy.
8. Verify route behavior.
9. Persist applied route revision.
10. Send acknowledgement.

A single host agent must serialize conflicting updates.

Rollback configuration when validation fails.

## 14.4 Caddy API Alternative

At higher update frequency, use the authenticated local Caddy administration API.

Official documentation:

https://caddyserver.com/docs/api

The API must not be accessible on the public network.

Caddy supports automated configuration updates, but multi-request changes require coordination to avoid races.

## 14.5 nginx Alternative

Support nginx by generating individual virtual-host files.

Before activation:

```bash
nginx -t
```

After successful validation, perform a graceful reload.

Preserve equivalent hostname, WebSocket and origin TLS behavior.

---

# 15. PostgreSQL Database Design

The following schema is an implementation template.

Align types and foreign keys with the actual pinned dstack database models.

## 15.1 Machine Inventory

```sql
CREATE TABLE direct_origin_machines (
    machine_id TEXT PRIMARY KEY,

    provider TEXT NOT NULL,

    public_ipv4 INET,
    public_ipv6 INET,

    ingress_type TEXT NOT NULL DEFAULT 'caddy',

    direct_origin_capable BOOLEAN NOT NULL DEFAULT FALSE,

    capabilities JSONB NOT NULL DEFAULT '{}',

    last_agent_heartbeat TIMESTAMPTZ,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
```

## 15.2 Endpoint Registry

```sql
CREATE TABLE direct_endpoints (
    id UUID PRIMARY KEY,

    project_id TEXT NOT NULL,

    hostname TEXT NOT NULL UNIQUE,

    state TEXT NOT NULL,

    generation BIGINT NOT NULL DEFAULT 0,

    route_revision BIGINT NOT NULL DEFAULT 0,

    deployment_session_id TEXT,

    owner_kind TEXT,
    owner_run_id TEXT,
    owner_job_id TEXT,
    owner_replica_num INTEGER,
    owner_child_id TEXT,

    machine_id TEXT REFERENCES direct_origin_machines(machine_id),

    origin_ip INET,

    private_http_target TEXT,

    auth_policy TEXT NOT NULL DEFAULT 'application',

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    assigned_at TIMESTAMPTZ,

    released_at TIMESTAMPTZ,

    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CHECK (state IN (
        'available',
        'reserved',
        'deploying',
        'binding',
        'verifying',
        'active',
        'recovering',
        'draining',
        'releasing',
        'quarantined',
        'error'
    ))
);
```

## 15.3 Cloudflare DNS Records

```sql
CREATE TABLE direct_endpoint_dns (
    endpoint_id UUID PRIMARY KEY
        REFERENCES direct_endpoints(id),

    cloudflare_zone_id TEXT NOT NULL,

    cloudflare_record_id TEXT,

    record_type TEXT NOT NULL,

    desired_origin_ip INET,

    observed_origin_ip INET,

    desired_generation BIGINT NOT NULL,

    sync_status TEXT NOT NULL,

    last_synced_at TIMESTAMPTZ,

    last_error TEXT
);
```

## 15.4 Host Routing State

```sql
CREATE TABLE direct_endpoint_host_routes (
    endpoint_id UUID PRIMARY KEY
        REFERENCES direct_endpoints(id),

    machine_id TEXT NOT NULL,

    hostname TEXT NOT NULL,

    private_target TEXT NOT NULL,

    generation BIGINT NOT NULL,

    route_revision BIGINT NOT NULL,

    desired_state TEXT NOT NULL,

    observed_state TEXT,

    agent_boot_id TEXT,

    acknowledged_at TIMESTAMPTZ
);
```

## 15.5 UDP Port Leases

```sql
CREATE TABLE direct_media_port_leases (
    id UUID PRIMARY KEY,

    machine_id TEXT NOT NULL,

    endpoint_id UUID NOT NULL
        REFERENCES direct_endpoints(id),

    deployment_session_id TEXT NOT NULL,

    protocol TEXT NOT NULL DEFAULT 'udp',

    public_port INTEGER NOT NULL,

    container_port INTEGER NOT NULL,

    state TEXT NOT NULL,

    generation BIGINT NOT NULL,

    allocated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    released_at TIMESTAMPTZ,

    CHECK (public_port BETWEEN 1 AND 65535),

    CHECK (container_port BETWEEN 1 AND 65535)
);
```

Prevent duplicate active port assignments:

```sql
CREATE UNIQUE INDEX uq_active_machine_media_port
ON direct_media_port_leases(
    machine_id,
    protocol,
    public_port
)
WHERE state IN (
    'reserved',
    'allocated',
    'active',
    'releasing'
);
```

If an application requires a port range, allocate and persist each reserved port or introduce a dedicated range-leasing model with an exclusion constraint.

Also verify actual OS-level socket conflicts.

## 15.6 Current Health State

```sql
CREATE TABLE direct_endpoint_health_current (
    endpoint_id UUID NOT NULL
        REFERENCES direct_endpoints(id),

    check_type TEXT NOT NULL,

    status TEXT NOT NULL DEFAULT 'unknown',

    consecutive_failures INTEGER NOT NULL DEFAULT 0,

    last_http_status INTEGER,

    last_latency_ms INTEGER,

    last_checked_at TIMESTAMPTZ,

    last_healthy_at TIMESTAMPTZ,

    PRIMARY KEY(endpoint_id, check_type)
);
```

## 15.7 Health History

```sql
CREATE TABLE direct_endpoint_health_history (
    id BIGSERIAL,

    endpoint_id UUID NOT NULL,

    generation BIGINT NOT NULL,

    checked_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    check_type TEXT NOT NULL,

    status TEXT NOT NULL,

    http_status INTEGER,

    latency_ms INTEGER,

    error_code TEXT,

    error_message TEXT,

    PRIMARY KEY(id, checked_at)
) PARTITION BY RANGE(checked_at);
```

Create monthly or daily partitions and retention jobs before enabling large-scale writes.

## 15.8 Additional Tables

Implement:

```text
endpoint_binding_history
endpoint_operations
endpoint_idempotency
endpoint_audit_events
managed_child_containers
host_agent_identities
machine_firewall_state
```

These provide recovery, traceability, idempotency and auditing.

---

# 16. Endpoint Lifecycle

## 16.1 State Machine

```text
AVAILABLE
    |
    v
RESERVED
    |
    v
DEPLOYING
    |
    v
BINDING
    |
    v
VERIFYING
    |
    v
ACTIVE
    |
    +---- recoverable failure ----> RECOVERING
    |                                    |
    |                                    v
    |                                  ACTIVE
    |
    +---- explicit termination ---> DRAINING
                                          |
                                          v
                                      RELEASING
                                          |
                                          v
                                     QUARANTINED
                                          |
                                          v
                                      AVAILABLE
```

## 16.2 Ownership Invariant

A hostname is owned by a logical deployment session.

It is not owned permanently by a runtime Docker container ID.

Example:

```text
Hostname: ep-a.winsli.com
Session: session-123
Generation: 17

Container A crashes.
Container A2 is created.

Session: session-123
Generation: 17
Hostname: unchanged
```

When the logical deployment session terminates and the hostname is safely reused:

```text
New session: session-456
Generation: 18
Hostname: ep-a.winsli.com
```

Any stale instruction from generation 17 must be rejected.

## 16.3 Route Revision

Use a route revision separate from ownership generation.

Example:

```text
Generation 17, route revision 1:
    Container A

Generation 17, route revision 2:
    Container A2

Generation 17, route revision 3:
    Route removed

Generation 18, route revision 1:
    New owner
```

## 16.4 Release Rules

Do not release a hostname when:

- A health check fails.
- The host temporarily disconnects.
- dstack restarts.
- The Docker runtime reports a recoverable restart.
- DNS synchronization fails.
- A monitoring worker fails.

Release only when:

- The deployment explicitly ends.
- The authorized user requests release.
- A confirmed terminal lifecycle policy applies.

The old host route, UDP bindings and authorization must be safely removed or fenced before reuse.

---

# 17. Recovery Controller

## 17.1 Recovery Policy

Use:

```text
Healthy
   |
   v
Repeated probe failures
   |
   v
Mark UNHEALTHY
   |
   v
Attempt application/container restart
   |
   v
Check readiness
   |
   +-- Success -> ACTIVE
   |
   +-- Failure -> Redeploy replacement
                     |
                     v
                Check readiness
                     |
                     +-- Success -> ACTIVE
                     |
                     +-- Failure -> ERROR / escalation
```

## 17.2 Suggested Defaults

```yaml
recovery:
  enabled: true

  failure_threshold: 3

  restart_first: true

  max_restarts: 1

  redeploy_after_restart_failure: true

  max_redeploys: 2

  cooldown_seconds: 600

  preserve_endpoint: true
```

These are custom extension settings.

## 17.3 Recovery Guardrails

- Use exponential backoff.
- Avoid repeated rapid restarts.
- Respect active media sessions where possible.
- Never reassign an endpoint to another tenant as a health-recovery action.
- Preserve endpoint generation during same-session recovery.
- Record every recovery operation.
- Escalate after the configured retry budget.
- Avoid terminating healthy sibling containers.

## 17.4 WebRTC Recovery Limitation

An existing WebRTC media session generally cannot be transparently moved between arbitrary media containers.

If the media container restarts:

- Current media connections may disconnect.
- Clients may need ICE restart.
- Signaling may need to reconnect.
- Applications may need session recreation.
- The public HTTPS hostname can remain stable.

Therefore:

**Stable endpoint identity does not mean uninterrupted WebRTC media.**

Implement explicit client reconnect and session recovery behavior.

---

# 18. Health Monitoring and Logging

## 18.1 Health Types

| Type | Checks |
|---|---|
| Native dstack probe | Service readiness |
| Host-local HTTP check | Container local availability |
| Host ingress check | Caddy/nginx availability |
| Public HTTPS check | Full public request path |
| Media connectivity check | ICE/UDP readiness |
| Machine heartbeat | Agent and host reachability |

## 18.2 Default Intervals

| Check | Suggested default |
|---|---|
| Native dstack HTTP probe | 30 seconds |
| Host-local HTTP check | 30 seconds |
| Host ingress check | 30 seconds |
| Machine heartbeat | 30 seconds |
| Public HTTPS | 60 seconds |
| Media connectivity synthetic test | Configurable |
| DNS reconciliation | 5 minutes |
| Full inventory reconciliation | 10 minutes |

Every 30- or 60-second interval must be configurable.

## 18.3 POC Monitoring Capacity

At 200 endpoints:

- One 30-second stream: 576,000 checks/day.
- Two 30-second streams: 1.152 million checks/day.

At 750 endpoints:

- One 30-second stream: 2.16 million checks/day.
- Two 30-second streams: 4.32 million checks/day.

Use:

- Batching.
- Bounded concurrency.
- Jitter.
- PostgreSQL partitions.
- Indexes.
- Daily aggregates.
- Retention policies.

## 18.4 Health Result Example

```json
{
  "endpoint_id": "endpoint-123",
  "generation": 17,
  "check_type": "public_https",
  "status": "healthy",
  "checked_at": "2026-12-08T10:00:00Z",
  "http_status": 200,
  "latency_ms": 84
}
```

## 18.5 WebRTC Monitoring

HTTP health does not prove UDP media works.

Add test signals such as:

- Successful public UDP candidate validation.
- STUN connectivity where applicable.
- ICE connection establishment.
- Selected ICE candidate pair.
- Media packets transmitted and received.
- Connection loss rate.
- Media server process health.

Do not perform a full expensive media session for every endpoint every 30 seconds unless capacity and cost have been measured.

Use lightweight local checks frequently and schedule real media synthetic tests separately.

---

# 19. Proposed Management APIs

Use dstack's existing project-scoped authorization conventions.

## 19.1 Endpoint APIs

| Method | Proposed route | Purpose |
|---|---|---|
| POST | `/api/project/{project}/direct-endpoints/allocate` | Reserve hostname |
| POST | `/api/project/{project}/direct-endpoints/bind` | Bind workload |
| POST | `/api/project/{project}/direct-endpoints/get` | Retrieve endpoint |
| POST | `/api/project/{project}/direct-endpoints/list` | List inventory |
| POST | `/api/project/{project}/direct-endpoints/release` | Release |
| POST | `/api/project/{project}/direct-endpoints/reconcile` | Reconcile |
| POST | `/api/project/{project}/direct-endpoints/health` | Current health |
| POST | `/api/project/{project}/direct-endpoints/health-history` | Health logs |
| POST | `/api/project/{project}/direct-endpoints/transfer` | Controlled reassignment |

## 19.2 Machine APIs

```text
POST /api/project/{project}/machines/capabilities

POST /api/project/{project}/machines/host-routes

POST /api/project/{project}/machines/media-ports

POST /api/project/{project}/machines/health
```

## 19.3 Child Container APIs

```text
POST /api/project/{project}/managed-children/register

POST /api/project/{project}/managed-children/get

POST /api/project/{project}/managed-children/list

POST /api/project/{project}/managed-children/terminate
```

All child operations must validate parent-run ownership and the host agent identity.

## 19.4 Allocation Example

```json
{
  "deployment_session_id": "session-123",
  "run_id": "run-123",
  "replica_num": 0,
  "domain": "winsli.com",
  "expose_http": true,
  "media": {
    "enabled": true,
    "protocol": "udp"
  }
}
```

Response:

```json
{
  "endpoint_id": "endpoint-123",
  "hostname": "ep-a.winsli.com",
  "url": "https://ep-a.winsli.com",
  "state": "reserved"
}
```

After activation:

```json
{
  "endpoint_id": "endpoint-123",
  "hostname": "ep-a.winsli.com",
  "url": "https://ep-a.winsli.com",
  "state": "active",
  "machine": {
    "id": "e2e-01",
    "provider": "e2e",
    "public_ip": "203.0.113.10"
  },
  "http": {
    "origin_port": 443
  },
  "media": {
    "protocol": "udp",
    "public_port": 31001
  }
}
```

The public response should expose only the fields permitted by the caller's authorization.

---

# 20. Deployment Orchestration Algorithm

## 20.1 Deployment

```text
RECEIVE DEPLOYMENT REQUEST
          |
          v
VALIDATE PROJECT / IMAGE / RESOURCES
          |
          v
SELECT MACHINE VIA DSTACK
          |
          v
VERIFY PUBLIC IP AND INGRESS CAPABILITY
          |
          v
RESERVE HOSTNAME
          |
          v
RESERVE HTTP AND OPTIONAL UDP RESOURCES
          |
          v
DEPLOY CONTAINER
          |
          v
RUN NATIVE READINESS PROBES
          |
          v
DISCOVER TRUSTED PRIVATE CONTAINER TARGET
          |
          v
INSTALL HOST-LEVEL CADDY ROUTE
          |
          v
CONFIGURE UDP PORTS / FIREWALL IF REQUIRED
          |
          v
VERIFY ORIGIN ROUTING
          |
          v
CREATE CLOUDFLARE DNS RECORD
          |
          v
VERIFY PUBLIC HTTPS / WSS
          |
          v
VERIFY ICE/UDP IF MEDIA ENABLED
          |
          v
PERSIST ACTIVE STATE
          |
          v
RETURN ENDPOINT DETAILS
```

## 20.2 Durable Operations

Persist a deployment operation before making external changes.

Example stages:

```text
PENDING
RESOURCES_RESERVED
CONTAINER_CREATED
CONTAINER_READY
HOST_ROUTE_APPLIED
MEDIA_ROUTE_APPLIED
DNS_APPLIED
PUBLIC_VERIFIED
ACTIVE
```

Retries must continue from confirmed state, not restart the whole workflow blindly.

## 20.3 Idempotency

Use:

- Deployment operation ID.
- Request idempotency key.
- Endpoint ownership generation.
- Route revision.
- DNS record ID.
- Host agent acknowledgment.

Use PostgreSQL row locking to prevent duplicate endpoint allocation.

Never trust a stale agent update or a delayed Cloudflare operation belonging to an older generation.

---

# 21. Example Container Implementations

## 21.1 Direct HTTP Application

A basic FastAPI container is sufficient for the initial public endpoint test.

```dockerfile
FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .

RUN pip install --no-cache-dir -r requirements.txt

COPY app.py .

EXPOSE 8000

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
```

Example application:

```python
from fastapi import FastAPI

app = FastAPI()


@app.get("/")
def root():
    return {"service": "test", "status": "running"}


@app.get("/healthz")
def health():
    return {"status": "ok"}
```

## 21.2 nginx Static Application

```dockerfile
FROM nginx:stable-alpine

COPY ./dist/ /usr/share/nginx/html/

EXPOSE 80
```

Set dstack application port to 80.

## 21.3 Internal Caddy Application

Dockerfile:

```dockerfile
FROM caddy:alpine

COPY ./dist/ /srv/
COPY Caddyfile /etc/caddy/Caddyfile

EXPOSE 8080
```

Inner Caddyfile:

```caddyfile
:8080 {
    root * /srv
    file_server
}
```

The inner Caddy instance serves the application over private HTTP.

Host-level Caddy handles Cloudflare-origin HTTPS.

## 21.4 WebRTC Media Container

For a LiveKit-style media server, use:

- HTTPS/WSS signaling behind host Caddy.
- An explicitly configured, externally reachable UDP port.
- Verified ICE candidate public IP and port.
- Optional STUN/TURN fallback.
- Media-server-specific configuration.

Illustrative LiveKit configuration:

```yaml
port: 7880

rtc:
  use_external_ip: true
  udp_port: 31001
```

This is only an illustrative subset of a LiveKit configuration.

The exact config must match the installed LiveKit version, transport mode and container networking.

Allocate the same UDP port externally when practical.

Verify actual ICE candidates and successful media flow before treating the deployment as ready.

LiveKit reference:

https://docs.livekit.io/transport/self-hosting/ports-firewall/

---

# 22. End-to-End Testing Strategy

## 22.1 Stage 1 — Two Machines

Goal:

Prove the public data path.

Tests:

- Deploy Caddy.
- Deploy two HTTP containers per machine.
- Assign four unique hostnames.
- Create Cloudflare exact DNS records.
- Test HTTPS from another network.
- Stop dstack and verify endpoints continue.

## 22.2 Stage 2 — Ten Machines

Goal:

Prove automation.

Tests:

- Automatic host agent bootstrap.
- Automatic hostname allocation.
- DNS creation and cleanup.
- Multiple same-port containers.
- Native replica exposure.
- Managed child-container exposure.
- Authentication policy enforcement.

## 22.3 Stage 3 — Fifty Machines

Goal:

Prove monitoring and recovery.

Tests:

- 30-second checks.
- PostgreSQL health logging.
- Automatic restarts.
- Redeployment after failed restart.
- Agent reconnection.
- DNS reconciliation.
- Port collision rejection.
- Cross-machine reassignment.

## 22.4 Stage 4 — 100–150 Machines

Goal:

Validate the intended POC capacity.

Tests:

- 2–5 containers on each machine.
- Mixed providers.
- 200–750 unique hostnames.
- Concurrent deployment operations.
- Container restart recovery.
- Host Caddy restart recovery.
- dstack controller outages.
- Cloudflare API rate limiting.
- IPv4/IPv6 origins.
- WebSocket connections.
- WebRTC UDP media.
- TURN fallback.
- Health retention and aggregation.
- Safe endpoint release.

## 22.5 WebRTC Acceptance Tests

At least one selected media workload must demonstrate:

1. Signaling over `wss://ep-....winsli.com`.
2. Browser successfully negotiates an ICE connection.
3. Media flows directly to the intended host UDP port.
4. Two independent media containers on the same machine do not conflict.
5. ICE candidates do not contain an unreachable private Docker address as the only usable remote candidate.
6. An independent external network can establish media.
7. A restrictive-network scenario can use TURN fallback.
8. Terminating one media container does not break another.
9. UDP port ownership is released safely.
10. Recovery preserves URL identity, while failed calls reconnect explicitly.

## 22.6 dstack Independence Test

This is mandatory.

```text
1. Deploy containers through dstack.
2. Verify public HTTPS and UDP media.
3. Stop the dstack server.
4. Disconnect the developer laptop.
5. Verify existing HTTPS URLs continue working.
6. Verify ongoing media sessions if runtime supports it.
7. Reconnect dstack.
8. Verify inventory and state reconciliation.
```

Failure of this test means the system still has an unintended control-plane dependency.

---

# 23. Security and Failure Tests

- [ ] Concurrent requests cannot allocate the same hostname.
- [ ] One media port cannot be assigned twice on the same machine.
- [ ] Invalid runtime targets are rejected.
- [ ] Public application callers cannot access dstack administration.
- [ ] Application containers cannot access the host Caddy admin API.
- [ ] Ordinary containers cannot control the Docker Engine.
- [ ] Stale endpoint generations cannot restore routes.
- [ ] An unhealthy endpoint retains its ownership.
- [ ] Old credentials cannot authenticate after reassignment.
- [ ] Unknown hostnames are rejected.
- [ ] Cloudflare DNS updates are idempotent.
- [ ] Origin certificates are valid.
- [ ] Cloudflare bypass controls are tested.
- [ ] WebRTC media ports are not exposed unintentionally.
- [ ] A parent workload cannot register unauthorized children.
- [ ] Host-agent disconnect does not silently release endpoints.
- [ ] Reconciliation works after server restart.
- [ ] Existing dstack behavior remains unchanged when extension is disabled.

---

# 24. Development Roadmap

## Phase 1 — Host Networking POC

Deliver:

- Caddy on E2E host.
- Two independently exposed HTTP containers.
- Cloudflare exact DNS.
- HTTPS validation.
- Control-plane-offline test.

## Phase 2 — dstack Data Models

Deliver:

- Endpoint registry.
- Deployment session ownership.
- Binding history.
- DNS record state.
- Route revision and generation.
- Host capabilities.
- UDP port leases.
- Audit records.

## Phase 3 — Host Agent

Deliver:

- Authenticated control channel.
- Container inventory.
- Trusted private target discovery.
- Caddy configuration management.
- Firewall and UDP port management.
- Local health checks.
- Persistent reconciliation state.

## Phase 4 — dstack Lifecycle Integration

Deliver:

- Native replica registration.
- Managed child registration.
- Endpoint allocation.
- Activation.
- Recovery.
- Release.
- Safe reuse.

## Phase 5 — Cloudflare Integration

Deliver:

- Exact DNS API client.
- Quota checks.
- Record ownership verification.
- Create/update/delete.
- Idempotent retries.
- DNS reconciliation.
- TLS verification.

## Phase 6 — WebRTC/UDP

Deliver:

- UDP port allocator.
- Media container configuration.
- ICE candidate validation.
- Firewall automation.
- STUN/TURN support.
- WebRTC synthetic tests.

## Phase 7 — Monitoring and Recovery

Deliver:

- Configurable checks.
- Health history.
- Current health state.
- Restart controller.
- Redeployment controller.
- Recovery cooldown.
- Alerts.
- Audit dashboard.

## Phase 8 — 100–150-Machine Validation

Deliver:

- Automated POC deployment.
- Multi-provider testing.
- 200–750 endpoint records.
- Independent networking.
- Controller failure testing.
- Security testing.
- Performance and storage benchmarking.
- Production-readiness report.

---

# 25. Operational Metrics

Monitor:

```text
endpoint_allocations_total

endpoint_active_total

endpoint_unhealthy_total

endpoint_recovery_attempts_total

endpoint_redeployment_total

endpoint_dns_sync_failures_total

endpoint_route_sync_failures_total

host_agent_connected_total

host_ingress_active_routes

media_udp_ports_allocated

media_udp_port_conflicts_total

webrtc_ice_failures_total

webrtc_media_connection_failures_total

endpoint_public_check_latency_ms

endpoint_health_history_rows_total
```

Avoid unbounded endpoint IDs as Prometheus labels.

Keep per-endpoint details in PostgreSQL and structured logs.

---

# 26. Source Code and Official Documentation

## 26.1 dstack — Verified Upstream Reference

Repository:

https://github.com/dstackai/dstack

Reference version:

https://github.com/dstackai/dstack/releases/tag/0.22.8

Configuration models:

https://github.com/dstackai/dstack/blob/5e8977ffbc74febd5b8d23557501d40839b8abd0/src/dstack/_internal/core/models/configurations.py

Database models:

https://github.com/dstackai/dstack/blob/5e8977ffbc74febd5b8d23557501d40839b8abd0/src/dstack/_internal/server/models.py

VM backend architecture:

https://github.com/dstackai/dstack/blob/5e8977ffbc74febd5b8d23557501d40839b8abd0/contributing/BACKENDS.md

Official service documentation:

https://dstack.ai/docs/concepts/services/

Service YAML reference:

https://dstack.ai/docs/reference/dstack.yml/service/

Fleets:

https://dstack.ai/docs/concepts/fleets/

Backend architecture:

https://dstack.ai/docs/concepts/backends/

Server deployment:

https://dstack.ai/docs/guides/server-deployment/

HTTP API:

https://dstack.ai/docs/reference/http/runs/

## 26.2 Cloudflare

DNS records:

https://developers.cloudflare.com/dns/manage-dns-records/

DNS API:

https://developers.cloudflare.com/api/resources/dns/

Proxy behavior:

https://developers.cloudflare.com/dns/proxy-status/

Full (strict):

https://developers.cloudflare.com/ssl/origin-configuration/ssl-modes/full-strict/

Origin protection:

https://developers.cloudflare.com/fundamentals/security/protect-your-origin-server/

Authenticated Origin Pulls:

https://developers.cloudflare.com/ssl/origin-configuration/authenticated-origin-pull/

Cloudflare Spectrum:

https://developers.cloudflare.com/spectrum/

Spectrum protocol availability:

https://developers.cloudflare.com/spectrum/protocols-per-plan/

## 26.3 Caddy

Admin API:

https://caddyserver.com/docs/api

Caddyfile:

https://caddyserver.com/docs/caddyfile

Reverse proxy:

https://caddyserver.com/docs/caddyfile/directives/reverse_proxy

## 26.4 nginx

Documentation:

https://nginx.org/en/docs/

Reverse proxy:

https://nginx.org/en/docs/http/ngx_http_proxy_module.html

WebSockets:

https://nginx.org/en/docs/http/websocket.html

## 26.5 WebRTC and LiveKit

LiveKit deployment:

https://docs.livekit.io/transport/self-hosting/deployment/

LiveKit ports and firewall:

https://docs.livekit.io/transport/self-hosting/ports-firewall/

LiveKit VM deployment:

https://docs.livekit.io/transport/self-hosting/vm/

## 26.6 Docker and PostgreSQL

Docker:

https://docs.docker.com/

Docker networking:

https://docs.docker.com/engine/network/

PostgreSQL:

https://www.postgresql.org/docs/

PostgreSQL partitioning:

https://www.postgresql.org/docs/current/ddl-partitioning.html

---

# 27. Final Architecture Decision

The finalized POC uses:

**Option A: Exact Cloudflare DNS records.**

The public HTTP path is:

```text
Client
  -> Cloudflare
  -> Hosting machine public IP
  -> Host Caddy/nginx
  -> Exact container
```

The media path is:

```text
Client
  -> Direct ICE/UDP candidate
  -> Hosting machine public IP + allocated port
  -> Exact media container
```

dstack provides:

```text
Compute provisioning
Container deployment
Endpoint identity
DNS record management
Host routing management
UDP port allocation
Health monitoring
Automatic recovery
Deployment reconciliation
Persistent ownership records
Audit history
```

The architecture must satisfy all of the following invariants:

1. No application request is forwarded through dstack.
2. No public request depends on the developer laptop.
3. Each exposed container has an exclusive hostname.
4. Multiple containers on one host are independently addressable.
5. Recoverable restarts preserve hostname ownership.
6. WebRTC UDP ports never conflict on one machine.
7. Cloudflare's ordinary HTTP proxy is not treated as a raw UDP proxy.
8. Unhealthy does not mean endpoint released.
9. DNS and host routes are reconciled durably.
10. Cross-tenant hostname reuse is explicitly controlled.
11. The existing dstack deployment model remains backward-compatible.
12. The full 100–150-machine, 2–5-container-per-machine POC is validated before production scaling.

## Implementation Status

This is a system design and development specification, not a completed implementation.

The public upstream dstack source and official documentation form the reference baseline.

The private fork has not been inspected.

Custom models, APIs, host agents, DNS controllers, UDP allocation and lifecycle handlers must be implemented and tested.

Live cloud infrastructure, WebRTC connectivity and scaling tests have not been executed for this document.

---

# End of Document
