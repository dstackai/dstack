<!-- Synced from global_orc/plan.md for the dstack fork. Implementation lives in this repo. -->

# dstack Endpoint Controller & Cloudflare Integration

## Complete Requirements, Architecture and Implementation Guide

---

## Document Information

| Parameter | Specification |
|---|---|
| Base repository | https://github.com/dstackai/dstack |
| Reference version | dstack 0.22.8 (requires verification) |
| Control plane | Existing dstack server |
| Database | PostgreSQL |
| Public networking | Cloudflare |
| Primary routing engine | Extended native dstack gateway |
| Alternative routing engine | Traefik / Envoy |
| Compute providers | AWS, Azure, GCP, E2E, SSH and compatible dstack backends |
| Workloads | Individual CPU/GPU containers |
| Protocols | HTTPS, HTTP, WSS |
| Initial scale target | 10,000 registered endpoints |
| Deployment | Local development and self-hosted production |
| Implementation type | Extension of existing dstack fork |

### Implementation Status

This document is a proposed technical implementation specification.

The custom APIs, database models, configuration fields, CLI integrations
and endpoint lifecycle functionality described in this document must be
implemented in the dstack fork.

They are not all available in upstream dstack.

The private dstack fork has not been inspected. The reference release,
source paths and upstream configuration examples must be verified
against the actual Git commit used by the existing deployment.

The code examples are implementation starting points and have not
been executed against the user's cloud infrastructure.

---

# Table of Contents

1. Project objective
2. Recommended system architecture
3. Wildcard DNS architecture
4. Endpoint lifecycle management
5. Changes required in the dstack repository
6. Native dstack versus required extensions
7. PostgreSQL database design
8. Endpoint allocation logic
9. Endpoint management REST APIs
10. dstack gateway modifications
11. Cloudflare configuration
12. Cloudflare API integration
13. Cloudflare Tunnel
14. Local proof of concept using Docker and Traefik
15. Multiple containers on one bare-metal machine
16. AWS, Azure and E2E cross-cloud networking
17. Proposed dstack service configuration
18. Authentication and security
19. Long-running sessions and WebSockets
20. Production deployment architecture
21. Scaling to thousands of endpoints
22. Monitoring and observability
23. Testing and acceptance criteria
24. Implementation roadmap
25. Official documentation and source references
26. Markdown and PDF export instructions
27. Final technology recommendation

---

# 1. Project Objective

## 1.1 Current Implementation

The existing dstack fork is deployed locally and has successfully
provisioned GPU workloads on:

- AWS
- Microsoft Azure
- E2E Networks using SSH
- Existing bare-metal infrastructure

The next objective is to extend dstack to expose every individually
deployed container through a unique, publicly accessible, reusable
HTTPS endpoint.

## 1.2 Example Deployment

| Machine | Container | Public endpoint |
|---|---|---|
| AWS GPU VM | Container A | server-1.mydomain.com |
| Azure GPU VM | Container B | server-2.mydomain.com |
| E2E bare metal | Container C | server-3.mydomain.com |
| E2E bare metal | Container D | server-4.mydomain.com |
| E2E bare metal | Container E | server-5.mydomain.com |

Every container may independently run its application on port 8000,
even when multiple containers are deployed on the same physical machine.

## 1.3 Functional Requirements

| ID | Requirement | Priority |
|---|---|---|
| FR-001 | Assign a unique public hostname to every exposed container | P0 |
| FR-002 | Maintain exclusive endpoint ownership | P0 |
| FR-003 | Preserve endpoint throughout the deployment session | P0 |
| FR-004 | Preserve endpoint during recoverable container restart | P0 |
| FR-005 | Preserve endpoint ownership during dstack server restart | P0 |
| FR-006 | Release endpoint after confirmed session termination | P0 |
| FR-007 | Reassign released endpoint to another container | P0 |
| FR-008 | Support reassignment across cloud providers | P0 |
| FR-009 | Support multiple containers on the same machine | P0 |
| FR-010 | Support individual URLs for service replicas | P0 |
| FR-011 | Support HTTPS and WSS | P0 |
| FR-012 | Implement wildcard DNS integration | P0 |
| FR-013 | Avoid DNS updates for individual container deployments | P0 |
| FR-014 | Maintain endpoint ownership in PostgreSQL | P0 |
| FR-015 | Provide endpoint management REST APIs | P0 |
| FR-016 | Prevent stale lifecycle events from modifying new bindings | P0 |
| FR-017 | Implement endpoint-specific authorization | P0 |
| FR-018 | Support connection draining | P0 |
| FR-019 | Support endpoint allocation pools | P1 |
| FR-020 | Support friendly custom endpoint labels | P1 |
| FR-021 | Support multiple regional gateways | P1 |
| FR-022 | Support nested Docker container registration | P1 |
| FR-023 | Provide monitoring and audit history | P0 |
| FR-024 | Integrate all control-plane functionality into dstack | P0 |

## 1.4 Nonfunctional Requirements

| ID | Requirement | Proposed target |
|---|---|---|
| NFR-001 | Registered endpoint capacity | 10,000 |
| NFR-002 | Initially active endpoints | 1,000-2,000 |
| NFR-003 | Concurrent allocation requests | 50-100 |
| NFR-004 | Duplicate endpoint ownership | Zero |
| NFR-005 | Cross-container routing errors | Zero |
| NFR-006 | DNS writes per container deployment | Zero |
| NFR-007 | Long-running application sessions | 3-4 hours |
| NFR-008 | Gateway redundancy | At least two replicas in production |
| NFR-009 | Persistent endpoint ownership | Survives control-plane restart |
| NFR-010 | Security | Fail closed on uncertain ownership or authorization |

These targets are proposed engineering acceptance targets, not
measured performance results.

## 1.5 Scope

The Endpoint Controller will manage:

- Endpoint creation.
- Endpoint allocation.
- Endpoint ownership.
- Container target discovery.
- Route installation.
- Route synchronization.
- Authentication.
- Endpoint recovery.
- Connection draining.
- Endpoint release.
- Endpoint reassignment.
- Cloudflare configuration.
- Monitoring and auditing.

## 1.6 Non-Goals

The initial implementation does not require:

- A dedicated public IP for every container.
- A dedicated DNS record for every container.
- A dedicated Cloudflare Tunnel for every container.
- A dedicated load balancer for every container.
- Kubernetes for ordinary VM or bare-metal deployments.
- A separate FastAPI control-plane service.
- Replacement of the existing dstack compute orchestration engine.

---

# 2. Recommended System Architecture

## 2.1 High-Level Architecture

```text
                 EXTERNAL CLIENTS
               Browsers / API Clients
                        |
                   HTTPS / WSS
                        |
                        v
                +----------------+
                |   Cloudflare   |
                | DNS / TLS / WAF|
                |     Access     |
                +----------------+
                        |
                        v
                +----------------+
                | Public Gateway |
                | Load Balancer  |
                +----------------+
                        |
            +-----------+-----------+
            |                       |
            v                       v
      +-----------+           +-----------+
      | Gateway 1 |           | Gateway 2 |
      +-----------+           +-----------+
            |                       |
            +-----------+-----------+
                        |
               Private Connectivity
                        |
        +---------------+----------------+
        |               |                |
        v               v                v
   +---------+     +---------+      +----------+
   | AWS GPU |     |Azure GPU|      | E2E Bare |
   |   VM    |     |   VM    |      |  Metal   |
   +---------+     +---------+      +----------+
        |               |                |
   Container A     Container B     Container C
                                   Container D
                                   Container E
```

## 2.2 Control-Plane Architecture

```text
             EXISTING DSTACK SERVER
    +---------------------------------------+
    |                                       |
    | Existing Compute Orchestration        |
    | Existing Fleet Management             |
    | Existing Run Management               |
    | Existing Authentication               |
    |                                       |
    | +-----------------------------------+ |
    | | NEW ENDPOINT CONTROLLER           | |
    | |                                   | |
    | | Allocation Manager                | |
    | | Lifecycle Manager                 | |
    | | Target Resolver                   | |
    | | Gateway Reconciler                | |
    | | Cloudflare Integration            | |
    | | Endpoint Authentication           | |
    | | Monitoring and Audit              | |
    | +-----------------------------------+ |
    +---------------------------------------+
             |                    |
             v                    v
      +------------+       +--------------+
      | PostgreSQL |       | Gateway API  |
      | Endpoint   |       | Route Updates|
      | State      |       +--------------+
      +------------+
```

PostgreSQL stores the authoritative desired routing and ownership state.

PostgreSQL is not part of the application request path.

The dstack Endpoint Controller synchronizes desired routes to the
gateway, and the gateway independently forwards application traffic.

## 2.3 Component Responsibilities

| Component | Responsibility |
|---|---|
| Cloudflare | Public DNS, TLS, WAF and optional Access |
| dstack server | Compute provisioning and workload management |
| Endpoint Controller | Endpoint ownership, allocation, release and reuse |
| dstack gateway | Hostname-based routing to individual containers |
| dstack shim/runner | Runtime discovery and container lifecycle |
| PostgreSQL | Persistent desired state and binding history |
| Private networking | Gateway-to-container connectivity |

The Endpoint Controller must be implemented inside the existing
dstack fork.

No additional independent control-plane application is required.

---

# 3. Wildcard DNS Architecture

## 3.1 Available Approaches

| Approach | Scalability | Recommendation |
|---|---|---|
| Public IP per container | Low | Avoid as default |
| DNS record per container | Moderate | Avoid as default |
| Cloudflare Tunnel per container | Moderate | Avoid as default |
| Wildcard DNS and native dstack gateway | High | Preferred |
| Wildcard DNS and Traefik | High | Good alternative |
| Wildcard DNS and Envoy | High | Advanced production option |

## 3.2 Traditional DNS Approach

```text
server-1.mydomain.com -> Public IP 1
server-2.mydomain.com -> Public IP 2
server-3.mydomain.com -> Public IP 3
```

This requires DNS management for every deployment.

It also creates additional complexity when containers are restarted,
terminated or moved between machines.

## 3.3 Recommended Wildcard Approach

Create a single wildcard DNS record:

```text
*.mydomain.com -> Public Gateway
```

The gateway maintains the actual application routing table.

```text
server-1.mydomain.com -> AWS Container A
server-2.mydomain.com -> Azure Container B
server-3.mydomain.com -> E2E Container C
server-4.mydomain.com -> E2E Container D
server-5.mydomain.com -> E2E Container E
```

When a container is deployed, terminated or reassigned, only the
gateway routing table changes.

Cloudflare DNS does not need to change.

## 3.4 DNS Scaling Comparison

| Container endpoints | Individual DNS records | Wildcard DNS records | Records avoided |
|---:|---:|---:|---:|
| 100 | 100 | 1 | 99 |
| 1,000 | 1,000 | 1 | 999 |
| 5,000 | 5,000 | 1 | 4,999 |
| 10,000 | 10,000 | 1 | 9,999 |
| 50,000 | 50,000 | 1 | 49,999 |

This assumes one shared ingress namespace.

Gateway routing entries and database records still increase with
the number of active containers.

## 3.5 Important DNS Behavior

A Cloudflare-proxied hostname normally resolves to Cloudflare edge
addresses rather than the actual origin machine's IP address.

The public hostname is therefore independent of the underlying
machine's public IP.

This is desirable for stable endpoint reassignment.

Use hyphens rather than underscores in application hostnames.

Recommended:

```text
server-1.mydomain.com
```

Avoid:

```text
server_1.mydomain.com
```

## 3.6 Reference

Cloudflare wildcard DNS documentation:

https://developers.cloudflare.com/dns/manage-dns-records/reference/wildcard-dns-records/

---

# 4. Endpoint Lifecycle Management

## 4.1 Endpoint Ownership

An endpoint must not be permanently associated with:

- A physical machine.
- A cloud provider.
- A public IP address.
- A Docker runtime container ID.
- A dstack fleet.
- A service replica group.

Instead, associate the endpoint with a logical container deployment
session.

```text
Endpoint
    |
    +-- Deployment session
            |
            +-- dstack run
                    |
                    +-- Individual replica / container slot
                            |
                            +-- Current runtime container
```

The runtime container can change without changing the logical
deployment session.

## 4.2 Example Endpoint Lifecycle

### Stage 1: Initial Deployment

```text
Endpoint:   server-1.mydomain.com
Provider:   AWS
Container:  A
Session:    Session-001
Generation: 17
State:      ACTIVE
```

### Stage 2: Recoverable Container Restart

```text
Endpoint:   server-1.mydomain.com
Provider:   AWS
Container:  A2
Session:    Session-001
Generation: 17
State:      ACTIVE
```

The hostname and ownership generation remain unchanged.

### Stage 3: Deployment Session Terminates

```text
Session-001 terminates
        |
        v
Reject new application sessions
        |
        v
Drain existing connections
        |
        v
Remove gateway route
        |
        v
Confirm removal on all serving gateways
        |
        v
Revoke old authorization
        |
        v
Quarantine endpoint
        |
        v
Mark endpoint AVAILABLE
```

### Stage 4: Reassignment

```text
Endpoint:   server-1.mydomain.com
Provider:   Azure
Container:  B
Session:    Session-002
Generation: 18
State:      ACTIVE
```

The same public hostname is now associated with a different container.

## 4.3 Endpoint States

The following plain-text diagram describes the lifecycle.

```text
+-------------+
|  AVAILABLE  |
+-------------+
       |
       | Allocate
       v
+-------------+
|  RESERVED   |
+-------------+
       |
       | Trusted target becomes ready
       v
+-------------+
|   BINDING   |
+-------------+
       |
       | Gateway acknowledges route
       v
+-------------+
|   ACTIVE    |---------------------+
+-------------+                     |
       |                            |
       | Session ends               | Runtime failure
       |                            v
       |                    +-------------+
       |                    | RECOVERING  |
       |                    +-------------+
       |                            |
       |                            | Replacement ready
       |                            v
       |                         BINDING
       |
       v
+-------------+
|  DRAINING   |
+-------------+
       |
       | Connections drained and route removed
       v
+-------------+
|  RELEASING  |
+-------------+
       |
       | Credentials revoked
       v
+-------------+
| QUARANTINED |
+-------------+
       |
       | Reuse policy satisfied
       v
+-------------+
|  AVAILABLE  |
+-------------+
```

Additional transitions:

| Current state | Event | Next state |
|---|---|---|
| RESERVED | Unused reservation expires | AVAILABLE |
| BINDING | Deployment cancelled | DRAINING |
| RECOVERING | Session terminates | DRAINING |
| DRAINING | Route removal cannot be confirmed | ERROR |
| ERROR | Reconciliation resumes | DRAINING |

## 4.4 State Definitions

| State | Description |
|---|---|
| AVAILABLE | Endpoint can be allocated |
| RESERVED | Endpoint temporarily reserved for a deployment |
| BINDING | Desired route is being installed |
| ACTIVE | Endpoint is ready to serve traffic |
| RECOVERING | Existing session is waiting for a replacement target |
| DRAINING | New sessions rejected; existing connections handled |
| RELEASING | Route removed; ownership and credentials being cleared |
| QUARANTINED | Endpoint temporarily unavailable for reuse |
| ERROR | Endpoint requires reconciliation or administrative recovery |

## 4.5 Generation and Route Revision

Use three separate version fields.

| Field | Purpose |
|---|---|
| generation | Changes when endpoint ownership changes |
| route_revision | Changes when desired routing changes |
| auth_epoch | Changes when credentials must be revoked |

Example:

```text
Initial deployment:

generation = 17
route_revision = 1

Container restart:

generation = 17
route_revision = 2

Remove old route:

generation = 17
route_revision = 3

New deployment:

generation = 18
route_revision = 1
```

A delayed message from generation 17 must never overwrite a route
belonging to generation 18.

A delayed update from route revision 2 must never restore a route
removed at revision 3.

## 4.6 Restart Behavior

| Event | Endpoint behavior |
|---|---|
| Application process restart | Preserve |
| Recoverable container restart | Preserve |
| dstack server restart | Preserve |
| Gateway restart | Preserve and reconcile |
| Temporary network interruption | Preserve during recovery |
| Explicit deployment termination | Drain and release |
| New logical deployment session | Allocate or reuse |
| Uncertain runtime ownership | Do not release automatically |

An expired heartbeat alone must not cause endpoint reassignment.

The controller must confirm that the old deployment has ended and
its routes and connections are safely fenced.

---

# 5. Changes Required in the dstack Repository

## 5.1 Prepare the Existing Fork

Use the existing working dstack repository.

```bash
cd dstack

git status

git remote -v

git rev-parse HEAD

git checkout -b feature/per-container-endpoints
```

Record the current commit.

```bash
mkdir -p docs

git rev-parse HEAD > docs/upstream-dstack-base.txt
```

If starting from upstream:

```bash
git clone https://github.com/dstackai/dstack.git

cd dstack

git fetch --tags

git tag --list

git checkout -b feature/per-container-endpoints YOUR_VERIFIED_TAG
```

The earlier guide used dstack 0.22.8 as an illustrative reference
version. Verify that tag and the source layout before using it.

Do not replace or upgrade a working deployment merely to match
this document.

## 5.2 Candidate Upstream Integration Points

The following are candidate paths from the previous implementation
guide. Confirm their existence and responsibilities in the pinned
repository before modifying them.

Paths are relative to:

```text
src/dstack/_internal/
```

| File or directory | Required modification |
|---|---|
| core/models/configurations.py | Endpoint exposure configuration |
| server/models.py | Endpoint database models |
| server/services/runs/ | Run lifecycle integration |
| server/services/services/ | Individual replica routing |
| server/background/pipeline_tasks/jobs_running.py | Readiness and termination detection |
| server/background/pipeline_tasks/gateway_replicas.py | Gateway synchronization |
| server/routers/ | Endpoint management API |
| server/migrations/versions/ | Database migration |
| Shim/runner implementation | Runtime container discovery |

## 5.3 Locate Actual Integration Points

Use repository searches to identify the actual models and functions.

```bash
git ls-files | grep -E 'gateway|services|jobs_running|migrations'

git grep -n 'class ServiceConfiguration'

git grep -n 'class RunModel'

git grep -n 'class JobModel'

git grep -n 'class GatewayModel'

git grep -n 'APIRouter'

git grep -n 'register_service'

git grep -n 'unregister_service'
```

The exact names may differ between dstack releases.

## 5.4 Proposed Repository Structure

```text
dstack/
|
+-- src/
|   |
|   +-- dstack/
|       |
|       +-- _internal/
|           |
|           +-- core/
|           |   |
|           |   +-- models/
|           |       +-- endpoints.py
|           |
|           +-- server/
|               |
|               +-- models.py
|               |
|               +-- routers/
|               |   +-- endpoints.py
|               |
|               +-- services/
|               |   |
|               |   +-- endpoints/
|               |       +-- __init__.py
|               |       +-- allocation.py
|               |       +-- lifecycle.py
|               |       +-- target_resolver.py
|               |       +-- reconciliation.py
|               |       +-- gateway.py
|               |       +-- cloudflare.py
|               |       +-- auth.py
|               |       +-- metrics.py
|               |
|               +-- background/
|               |   |
|               |   +-- pipeline_tasks/
|               |       +-- endpoint_routes.py
|               |
|               +-- migrations/
|                   +-- versions/
|
+-- tests/
|   |
|   +-- endpoint_controller/
|       +-- test_allocation.py
|       +-- test_lifecycle.py
|       +-- test_gateway.py
|       +-- test_cloudflare.py
|       +-- test_auth.py
|       +-- test_endpoints_api.py
|
+-- docs/
    +-- Dstack_Endpoint_Controller_Cloudflare.md
```

The proposed structure must be aligned with the actual upstream
repository's test and migration conventions.

## 5.5 Module Responsibilities

| Module | Responsibility |
|---|---|
| allocation.py | Atomic endpoint reservation and ownership |
| lifecycle.py | Binding, recovery, draining and release |
| target_resolver.py | Resolve trusted runtime targets |
| reconciliation.py | Desired versus observed state |
| gateway.py | Gateway route installation and removal |
| cloudflare.py | Cloudflare DNS and ingress configuration |
| auth.py | Endpoint-scoped authorization |
| metrics.py | Metrics and structured audit events |
| endpoints.py router | Public management API |
| endpoint_routes.py | Background reconciliation task |

Keep modifications to existing upstream files minimal.

Most new functionality should reside in the dedicated endpoints
module to simplify future upstream merges.

---

# 6. Native dstack Versus Required Extensions

## 6.1 Feature Comparison

| Feature | Native dstack | Required action |
|---|---|---|
| Cloud VM provisioning | Available | Reuse |
| SSH and bare-metal fleets | Available | Reuse |
| GPU allocation | Available | Reuse |
| Docker image deployment | Available | Reuse |
| Git repository workloads | Available | Reuse |
| Service-level URL | Available | Reuse |
| Multiple service replicas | Available | Reuse |
| Individual URL per replica | Not normal service model | Implement |
| Reusable endpoint pool | Not provided as required | Implement |
| Persistent endpoint ownership | Custom requirement | Implement |
| Cloudflare wildcard automation | Custom integration | Implement |
| Generation-based authentication | Custom requirement | Implement |
| Cross-cloud endpoint reassignment | Custom requirement | Implement |
| Nested Docker discovery | Requires extension | Implement |
| Connection-aware endpoint draining | Additional guarantees required | Implement |

## 6.2 Native dstack Routing

```text
service.mydomain.com
        |
        +-- Replica 1
        |
        +-- Replica 2
        |
        +-- Replica 3
```

Multiple replicas normally share a service-level endpoint.

## 6.3 Extended dstack Routing

```text
server-1.mydomain.com -> Replica 1

server-2.mydomain.com -> Replica 2

server-3.mydomain.com -> Replica 3
```

Both routing modes should remain available.

A service with one replica can already provide a useful starting
point for individual-container exposure.

The custom controller is needed for persistent reusable ownership,
per-replica exposure and the additional lifecycle guarantees.

---

# 7. PostgreSQL Database Design

Use the existing dstack database.

Do not maintain endpoint ownership exclusively in memory or
Cloudflare.

The following SQL is a proposed PostgreSQL migration design.

Foreign-key types and relationships must be aligned with the pinned
dstack SQLAlchemy models.

## 7.1 Endpoint Slots

```sql
CREATE TABLE endpoint_slots (
    id UUID PRIMARY KEY,

    project_id UUID NOT NULL,
    gateway_id UUID NOT NULL,

    hostname VARCHAR(253) NOT NULL UNIQUE,

    state VARCHAR(32) NOT NULL
        DEFAULT 'available',

    generation BIGINT NOT NULL DEFAULT 0,
    route_revision BIGINT NOT NULL DEFAULT 0,
    auth_epoch BIGINT NOT NULL DEFAULT 0,

    owner_session_id UUID,
    owner_run_id UUID,
    owner_job_id UUID,

    replica_group INTEGER,
    replica_index INTEGER,

    desired_target JSONB,
    desired_route_hash VARCHAR(64),

    desired_action VARCHAR(16)
        NOT NULL DEFAULT 'remove',

    reuse_scope VARCHAR(32)
        NOT NULL DEFAULT 'project',

    reservation_expires_at TIMESTAMPTZ,

    assigned_at TIMESTAMPTZ,
    drain_started_at TIMESTAMPTZ,
    released_at TIMESTAMPTZ,
    quarantine_until TIMESTAMPTZ,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CHECK (state IN (
        'available',
        'reserved',
        'binding',
        'active',
        'recovering',
        'draining',
        'releasing',
        'quarantined',
        'error'
    )),

    CHECK (desired_action IN (
        'upsert',
        'drain',
        'remove'
    ))
);
```

Hostnames must be globally unique across gateways within the
product's managed domain namespace.

## 7.2 Binding History

```sql
CREATE TABLE endpoint_bindings (
    id UUID PRIMARY KEY,

    endpoint_id UUID NOT NULL
        REFERENCES endpoint_slots(id),

    project_id UUID NOT NULL,
    generation BIGINT NOT NULL,

    deployment_session_id UUID NOT NULL,

    run_id UUID,
    job_id UUID,

    target_snapshot JSONB,

    bound_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    unbound_at TIMESTAMPTZ,

    release_reason TEXT,

    UNIQUE(endpoint_id, generation)
);
```

## 7.3 Gateway Acknowledgements

A single observed-generation field is insufficient when multiple
gateway replicas are serving traffic.

```sql
CREATE TABLE endpoint_route_acks (
    endpoint_id UUID NOT NULL
        REFERENCES endpoint_slots(id),

    gateway_replica_id UUID NOT NULL,
    gateway_boot_id UUID NOT NULL,

    generation BIGINT NOT NULL,
    route_revision BIGINT NOT NULL,

    route_hash VARCHAR(64),

    status VARCHAR(32) NOT NULL,

    active_connections INTEGER,

    acknowledged_at TIMESTAMPTZ
        NOT NULL DEFAULT NOW(),

    PRIMARY KEY (
        endpoint_id,
        gateway_replica_id
    )
);
```

This table allows the controller to determine whether every
traffic-serving gateway has installed or removed a particular route.

## 7.4 Idempotency

```sql
CREATE TABLE endpoint_idempotency (
    project_id UUID NOT NULL,

    operation VARCHAR(64) NOT NULL,
    idempotency_key VARCHAR(128) NOT NULL,

    request_hash VARCHAR(64) NOT NULL,

    response_json JSONB,

    created_at TIMESTAMPTZ
        NOT NULL DEFAULT NOW(),

    PRIMARY KEY (
        project_id,
        operation,
        idempotency_key
    )
);
```

## 7.5 Indexes

```sql
CREATE INDEX idx_endpoint_project_state
ON endpoint_slots(project_id, state);

CREATE INDEX idx_endpoint_gateway_state
ON endpoint_slots(gateway_id, state);

CREATE INDEX idx_endpoint_session
ON endpoint_slots(owner_session_id);

CREATE INDEX idx_endpoint_quarantine
ON endpoint_slots(quarantine_until);

CREATE INDEX idx_endpoint_run
ON endpoint_slots(owner_run_id);
```

## 7.6 Database Integration Requirements

Use Alembic and the existing dstack SQLAlchemy migration conventions.

Before production, complete the following:

- Add foreign keys matching actual dstack model identifiers.
- Add a unique active ownership constraint for the logical
  container or replica identity.
- Persist reservation ownership and expiry.
- Validate state transitions.
- Implement durable route reconciliation.
- Implement idempotency request-hash validation.
- Define retention policies for binding and audit history.
- Ensure gateway acknowledgements cannot regress to stale versions.

The schema above is a starting point, not a complete production
migration.

---

# 8. Endpoint Allocation Logic

## 8.1 Endpoint Naming

Maintain a pool of reusable endpoints or generate new endpoints
when the pool is exhausted.

Friendly endpoint names:

```text
server-1.mydomain.com
server-2.mydomain.com
server-3.mydomain.com
...
server-10000.mydomain.com
```

For production, opaque identifiers are preferable because they
are harder to enumerate.

```text
ep-8d37f1a2b0e9.mydomain.com
ep-1f83c2e9d7a4.mydomain.com
```

Random identifiers do not replace authentication.

## 8.2 Python Hostname Generator

```python
import secrets


def generate_hostname(domain: str) -> str:
    endpoint_id = secrets.token_hex(12)

    return f"ep-{endpoint_id}.{domain}"
```

Use the database uniqueness constraint to handle collisions.

Validate the configured domain and requested hostname labels.

## 8.3 Atomic Endpoint Reservation

```sql
WITH candidate AS (
    SELECT id
    FROM endpoint_slots
    WHERE project_id = :project_id
      AND gateway_id = :gateway_id
      AND state = 'available'
    ORDER BY released_at NULLS FIRST
    FOR UPDATE SKIP LOCKED
    LIMIT 1
)
UPDATE endpoint_slots
SET state = 'reserved',
    reservation_expires_at =
        NOW() + INTERVAL '10 minutes',
    updated_at = NOW()
WHERE id = (SELECT id FROM candidate)
RETURNING *;
```

This prevents two concurrent requests from acquiring the same
available endpoint.

Production implementation must also persist the identity of the
reservation owner or an unguessable reservation token and verify
it during binding.

## 8.4 Binding Algorithm

The following is implementation pseudocode for the dstack
service layer.

```python
async def bind_endpoint(
    db,
    project_id,
    endpoint_id,
    session_id,
    owner,
    expected_generation,
    idempotency_key,
):
    async with db.begin():

        cached = await claim_idempotency_key(
            db,
            project_id,
            "bind",
            idempotency_key,
            request_hash=hash_request(
                endpoint_id,
                session_id,
                owner,
                expected_generation,
            ),
        )

        if cached is not None:
            return cached

        endpoint = await get_endpoint_for_update(
            db,
            project_id,
            endpoint_id,
        )

        if endpoint.generation != expected_generation:
            raise GenerationMismatch()

        if endpoint.state != "reserved":
            raise EndpointNotReusable()

        if reservation_expired(endpoint):
            raise ReservationExpired()

        target = await resolve_trusted_target(
            db=db,
            project_id=project_id,
            owner=owner,
        )

        endpoint.generation += 1
        endpoint.route_revision = 1
        endpoint.auth_epoch += 1

        endpoint.owner_session_id = session_id
        endpoint.owner_run_id = owner.run_id

        endpoint.desired_target = target.to_json()
        endpoint.desired_action = "upsert"

        endpoint.state = "binding"

        await save_binding_history(db, endpoint)

        response = serialize_endpoint(endpoint)

        await save_idempotent_response(
            db,
            idempotency_key,
            response,
        )

    return response
```

The helper functions must be implemented using dstack's existing
database and transaction infrastructure.

The actual implementation must additionally verify reservation
ownership, caller authorization and uniqueness of the logical
container binding.

Recovery of the same logical session uses a separate operation
that increments route_revision without incrementing generation.

## 8.5 Reconciliation Principles

Persist the desired state before attempting external gateway
operations.

```text
Database transaction
        |
        v
Persist desired route
        |
        v
Commit transaction
        |
        v
Background reconciliation worker
        |
        v
Gateway route installation
        |
        v
Gateway acknowledgement
        |
        v
Mark endpoint ACTIVE
```

Do not rely exclusively on in-memory events.

Use a durable outbox or a database-driven reconciliation mechanism
that can recover after a server restart.

---

# 9. Endpoint Management REST APIs

Follow dstack's existing project-scoped API conventions.

These are proposed custom APIs.

## 9.1 API Inventory

| Method | API | Purpose |
|---|---|---|
| POST | /api/project/{project}/endpoints/allocate | Reserve endpoint |
| POST | /api/project/{project}/endpoints/bind | Bind container |
| POST | /api/project/{project}/endpoints/get | Retrieve endpoint |
| POST | /api/project/{project}/endpoints/list | List endpoints |
| POST | /api/project/{project}/endpoints/release | Begin release |
| POST | /api/project/{project}/endpoints/transfer | Controlled reassignment |
| POST | /api/project/{project}/endpoints/reconcile | Trigger reconciliation |
| POST | /api/project/{project}/endpoints/force-release | Administrative recovery |

## 9.2 Allocate Endpoint

Request:

```http
POST /api/project/main/endpoints/allocate
Authorization: Bearer DSTACK_TOKEN
Idempotency-Key: allocate-request-001
Content-Type: application/json
```

```json
{
  "gateway": "public-india",
  "requested_label": "server-1",
  "reuse_scope": "project"
}
```

Response:

```json
{
  "endpoint_id": "endpoint-uuid",
  "hostname": "server-1.mydomain.com",
  "url": "https://server-1.mydomain.com",
  "state": "reserved",
  "generation": 0
}
```

## 9.3 Bind Endpoint to Individual Container

Request:

```http
POST /api/project/main/endpoints/bind
Authorization: Bearer DSTACK_TOKEN
Content-Type: application/json
```

```json
{
  "endpoint_id": "endpoint-uuid",
  "expected_generation": 0,
  "deployment_session_id": "session-uuid",
  "owner": {
    "run_id": "run-uuid",
    "replica_group": 0,
    "replica_index": 1
  }
}
```

Response:

```json
{
  "endpoint_id": "endpoint-uuid",
  "url": "https://server-1.mydomain.com",
  "generation": 1,
  "route_revision": 1,
  "state": "binding"
}
```

Once gateway routing is confirmed:

```json
{
  "state": "active",
  "generation": 1,
  "route_revision": 1,
  "route_status": "installed"
}
```

## 9.4 Retrieve Endpoint

Request:

```http
POST /api/project/main/endpoints/get
Authorization: Bearer DSTACK_TOKEN
Content-Type: application/json
```

```json
{
  "endpoint_id": "endpoint-uuid"
}
```

Response:

```json
{
  "endpoint_id": "endpoint-uuid",
  "hostname": "server-1.mydomain.com",
  "url": "https://server-1.mydomain.com",
  "state": "active",
  "generation": 1,
  "route_revision": 1,
  "deployment_session_id": "session-uuid",
  "run_id": "run-uuid",
  "replica_index": 1
}
```

## 9.5 List Available Endpoints

```http
POST /api/project/main/endpoints/list
Authorization: Bearer DSTACK_TOKEN
Content-Type: application/json
```

```json
{
  "state": "available",
  "limit": 100
}
```

Production listing APIs should support pagination and project
authorization.

## 9.6 Release Endpoint

```http
POST /api/project/main/endpoints/release
Authorization: Bearer DSTACK_TOKEN
Content-Type: application/json
```

```json
{
  "endpoint_id": "endpoint-uuid",
  "expected_generation": 1,
  "deployment_session_id": "session-uuid",
  "reason": "session_completed"
}
```

Response:

```json
{
  "state": "draining",
  "operation_id": "operation-uuid"
}
```

Return HTTP 202 Accepted because release is asynchronous.

Do not immediately mark the endpoint available.

## 9.7 API Error Handling

| HTTP status | Meaning |
|---|---|
| 200 | Operation completed |
| 202 | Asynchronous operation accepted |
| 400 | Invalid request |
| 401 | Authentication required |
| 403 | Caller lacks permission |
| 404 | Endpoint not found or not visible |
| 409 | Ownership or generation conflict |
| 422 | Request validation failure |
| 429 | Rate limit exceeded |
| 503 | Gateway or control plane unavailable |

## 9.8 API Security

The public management API must never accept arbitrary target
addresses such as:

```json
{
  "target_url": "http://10.0.0.5:8000"
}
```

Instead, it should accept trusted dstack resource identifiers.

The server resolves the actual target from authenticated runtime
metadata.

This prevents the endpoint system from becoming an unauthorized
proxy into private infrastructure.

## 9.9 Administrative Force Release

Force release must not bypass route fencing.

It may authorize termination of active connections or workloads,
but the endpoint must remain unavailable until old routes are
removed or the old gateways are conclusively isolated from traffic.

---

# 10. dstack Gateway Modifications

## 10.1 Existing Routing Model

```text
Hostname
    |
    v
Service
    |
    v
Replica group
```

## 10.2 Extended Routing Model

```text
Hostname
    |
    v
Endpoint
    |
    v
Exact replica or individual container
```

The gateway must support both modes.

## 10.3 Gateway Route Installation Protocol

Proposed internal message:

```json
{
  "operation": "upsert_endpoint_route",
  "endpoint_id": "endpoint-uuid",
  "hostname": "server-1.mydomain.com",
  "generation": 17,
  "route_revision": 2,
  "target": {
    "run_id": "run-uuid",
    "job_id": "job-uuid",
    "replica_index": 0,
    "transport_id": "trusted-transport-id",
    "port": 8000
  },
  "auth": {
    "mode": "endpoint-jwt",
    "audience": "ep:endpoint-uuid:17",
    "auth_epoch": 17
  }
}
```

The transport identifier should resolve through the existing
dstack gateway-to-workload connectivity mechanism wherever possible.

Do not assume that an AWS gateway can directly access an Azure
or E2E private IP.

## 10.4 Gateway Acknowledgement

```json
{
  "endpoint_id": "endpoint-uuid",
  "gateway_replica_id": "gateway-replica-1",
  "gateway_boot_id": "boot-uuid",
  "generation": 17,
  "route_revision": 2,
  "status": "installed",
  "route_hash": "sha256-route-hash"
}
```

The acknowledgement must refer to the actual installed route,
not merely receipt of the update request.

## 10.5 Route Removal

```json
{
  "operation": "remove_endpoint_route",
  "endpoint_id": "endpoint-uuid",
  "generation": 17,
  "route_revision": 3
}
```

Route removal must advance the route revision.

The gateway should retain a versioned removal marker, also known
as a tombstone.

Delayed installation messages must not recreate a deleted route.

## 10.6 Gateway Version Comparison

Conceptual Python implementation:

```python
def is_newer_route(incoming, current):
    incoming_version = (
        incoming.generation,
        incoming.route_revision,
    )

    current_version = (
        current.generation,
        current.route_revision,
    )

    return incoming_version > current_version
```

Identical versions may be acknowledged idempotently only when
their content matches.

Conflicting content for the same version must be rejected.

## 10.7 Gateway Restart Recovery

```text
1. Gateway starts in NOT_READY state.

2. Gateway authenticates to dstack.

3. Gateway retrieves authoritative routing state.

4. Gateway installs active routes and removal fences.

5. Gateway acknowledges its current boot ID.

6. Gateway becomes READY.

7. Load balancer permits application traffic.
```

Never allow a restarted gateway to serve stale routes from an
outdated local cache.

## 10.8 Multiple Gateway Replicas

Before an endpoint is marked ACTIVE, the controller must confirm
that the required traffic-serving gateways have installed the
correct route.

Before an endpoint is marked AVAILABLE, all gateways that could
serve the previous route must acknowledge removal or be reliably
excluded from traffic.

A missing acknowledgement is not equivalent to successful removal.

---

# 11. Cloudflare Configuration

## 11.1 Domain Setup

Use a domain managed through Cloudflare DNS.

Example:

```text
mydomain.com
```

Cloudflare provides authoritative nameservers when the domain is
added.

Update the domain registrar accordingly.

## 11.2 Choose Endpoint Namespace

| Namespace | Advantage | Consideration |
|---|---|---|
| server-1.mydomain.com | Simple | Shares main domain namespace |
| server-1.svc.mydomain.com | Better workload namespace separation | Requires deeper wildcard certificate |
| server-1.myworkloads.net | Stronger isolation from main application | Requires separate domain |

For initial development, use a first-level wildcard namespace.

For production hosting of potentially untrusted applications,
a dedicated workload domain is preferable.

A standard certificate for:

```text
*.mydomain.com
```

does not cover:

```text
server-1.svc.mydomain.com
```

The deeper namespace requires appropriate edge certificate coverage.

## 11.3 Create Wildcard DNS Record

Open the Cloudflare dashboard.

Navigate to:

```text
DNS -> Records -> Add record
```

For a gateway with a stable public IPv4 address:

| Field | Value |
|---|---|
| Type | A |
| Name | * |
| IPv4 address | YOUR_GATEWAY_PUBLIC_IP |
| Proxy status | Proxied |
| TTL | Auto |

For an AWS Application Load Balancer:

| Field | Value |
|---|---|
| Type | CNAME |
| Name | * |
| Target | your-alb.amazonaws.com |
| Proxy status | Proxied |
| TTL | Auto |

Ensure that the selected wildcard does not conflict with existing
applications and DNS records.

## 11.4 SSL/TLS Configuration

Open:

```text
Cloudflare -> SSL/TLS -> Overview
```

Configure Full (strict) encryption after installing a valid,
matching origin certificate.

```text
External Client
       |
       | HTTPS
       v
Cloudflare Edge
       |
       | HTTPS with origin certificate validation
       v
Gateway / Load Balancer
```

Do not use Flexible SSL for production.

## 11.5 Origin Certificate Options

| Certificate | Suitable for |
|---|---|
| Let's Encrypt wildcard using DNS-01 | Self-managed gateway |
| Cloudflare Origin CA | Cloudflare-proxied origin |
| AWS ACM wildcard | AWS Application Load Balancer |
| GCP Certificate Manager | GCP load balancer |

Cloudflare Origin CA certificates are intended for the
Cloudflare-to-origin connection.

They are not normally trusted directly by ordinary browsers.

## 11.6 Certificate Management

A wildcard certificate should cover the complete managed endpoint
namespace.

For example:

```text
*.mydomain.com
```

A wildcard certificate avoids issuing a separate certificate for
every container hostname.

Automate certificate renewal and monitor certificate expiry.

## 11.7 Official References

Wildcard DNS:

https://developers.cloudflare.com/dns/manage-dns-records/reference/wildcard-dns-records/

Full strict TLS:

https://developers.cloudflare.com/ssl/origin-configuration/ssl-modes/full-strict/

Cloudflare SSL/TLS:

https://developers.cloudflare.com/ssl/

---

# 12. Cloudflare API Integration

## 12.1 Create API Token

Open:

https://dash.cloudflare.com/profile/api-tokens

Create a token restricted to the workload domain.

Required permission for DNS management:

```text
Zone -> DNS -> Edit
```

Add read permissions only where needed.

Do not use a global API key when a restricted token is sufficient.

## 12.2 Environment Variables

```bash
export CF_ZONE_ID="your-zone-id"

export CF_API_TOKEN="your-api-token"

export ENDPOINT_DOMAIN="mydomain.com"
```

Store credentials in a protected secret store in production.

Do not commit tokens to Git.

## 12.3 Verify Token

```bash
curl --fail-with-body \
  "https://api.cloudflare.com/client/v4/user/tokens/verify" \
  -H "Authorization: Bearer $CF_API_TOKEN"
```

## 12.4 Create Wildcard CNAME Record

For an ALB:

```bash
export GATEWAY_HOST="your-alb.amazonaws.com"

curl --fail-with-body \
  -X POST \
  "https://api.cloudflare.com/client/v4/zones/$CF_ZONE_ID/dns_records" \
  -H "Authorization: Bearer $CF_API_TOKEN" \
  -H "Content-Type: application/json" \
  --data "{
    \"type\": \"CNAME\",
    \"name\": \"*.$ENDPOINT_DOMAIN\",
    \"content\": \"$GATEWAY_HOST\",
    \"proxied\": true,
    \"ttl\": 1
  }"
```

Run this only when the wildcard record does not already exist.

## 12.5 Retrieve Existing Wildcard Record

```bash
curl --fail-with-body \
  --get \
  "https://api.cloudflare.com/client/v4/zones/$CF_ZONE_ID/dns_records" \
  -H "Authorization: Bearer $CF_API_TOKEN" \
  --data-urlencode "name=*.$ENDPOINT_DOMAIN"
```

## 12.6 Python Cloudflare Integration Module

Suggested file:

```text
src/dstack/_internal/server/services/endpoints/cloudflare.py
```

Implementation:

```python
import httpx


class CloudflareDNS:

    BASE_URL = "https://api.cloudflare.com/client/v4"

    def __init__(self, zone_id: str, api_token: str):
        self.zone_id = zone_id

        self.headers = {
            "Authorization": f"Bearer {api_token}",
            "Content-Type": "application/json",
        }

    async def ensure_wildcard(
        self,
        domain: str,
        target: str,
        record_type: str = "CNAME",
    ):
        if record_type not in {"A", "AAAA", "CNAME"}:
            raise ValueError("Unsupported record type")

        name = f"*.{domain}"

        url = (
            f"{self.BASE_URL}/zones/"
            f"{self.zone_id}/dns_records"
        )

        payload = {
            "type": record_type,
            "name": name,
            "content": target,
            "proxied": True,
            "ttl": 1,
        }

        async with httpx.AsyncClient(
            headers=self.headers,
            timeout=30,
        ) as client:

            response = await client.get(
                url,
                params={"name": name},
            )

            response.raise_for_status()

            body = response.json()

            if not body.get("success"):
                raise RuntimeError("DNS lookup failed")

            records = body["result"]

            if len(records) > 1:
                raise RuntimeError(
                    "Multiple DNS records require review"
                )

            if records:
                record = records[0]

                if record["type"] != record_type:
                    raise RuntimeError(
                        "Existing DNS record type conflicts"
                    )

                unchanged = (
                    record["content"] == target
                    and record["proxied"] is True
                )

                if unchanged:
                    return record

                response = await client.patch(
                    f"{url}/{record['id']}",
                    json=payload,
                )

            else:
                response = await client.post(
                    url,
                    json=payload,
                )

            response.raise_for_status()

            body = response.json()

            if not body.get("success"):
                raise RuntimeError("DNS update failed")

            return body["result"]
```

## 12.7 Example Usage

```python
import asyncio
import os

from cloudflare import CloudflareDNS


async def main():
    client = CloudflareDNS(
        zone_id=os.environ["CF_ZONE_ID"],
        api_token=os.environ["CF_API_TOKEN"],
    )

    result = await client.ensure_wildcard(
        domain=os.environ["ENDPOINT_DOMAIN"],
        target=os.environ["GATEWAY_HOST"],
        record_type="CNAME",
    )

    print(result["id"])


if __name__ == "__main__":
    asyncio.run(main())
```

The import path above assumes a standalone local test alongside
cloudflare.py. Use the actual package import path inside dstack.

## 12.8 Production Hardening

The starter integration requires:

- Bounded retries.
- HTTP 429 handling.
- Retry-After support.
- Pagination where applicable.
- Audit logging.
- Concurrent bootstrap protection.
- Validation of managed domain ownership.
- Protection against overwriting unmanaged DNS records.
- Dry-run support.
- Secure credential storage.

## 12.9 When to Call Cloudflare

Call the Cloudflare API during:

- Gateway initialization.
- Domain registration.
- Authorized ingress migration.
- Wildcard record reconciliation.
- Certificate-related operations when applicable.

Do not call the Cloudflare DNS API every time a container starts.

The expected number of DNS writes per normal container deployment
is zero.

## 12.10 Official References

Cloudflare API:

https://developers.cloudflare.com/api/

DNS record creation:

https://developers.cloudflare.com/api/resources/dns/subresources/records/methods/create/

---

# 13. Cloudflare Tunnel

## 13.1 Local Development Use Case

Cloudflare Tunnel is useful when dstack runs on a laptop or
machine without a static public IP.

```text
Public Internet
       |
       v
Cloudflare Edge
       |
       | Encrypted outbound tunnel
       v
cloudflared on laptop or gateway host
       |
       v
Local dstack Gateway / Traefik
       |
       v
Private cross-cloud connectivity
       |
       +-- AWS workloads
       +-- Azure workloads
       +-- E2E workloads
```

Cloudflare Tunnel does not itself establish connectivity from
the local gateway to all remote workload containers.

That connectivity must be provided separately.

## 13.2 Install cloudflared

On macOS:

```bash
brew install cloudflared
```

For Linux and Windows, use the official installation instructions.

https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/

## 13.3 Authenticate

```bash
cloudflared tunnel login
```

## 13.4 Create Tunnel

```bash
cloudflared tunnel create dstack-gateway
```

Record the generated tunnel UUID.

## 13.5 Create Configuration

File:

```text
~/.cloudflared/config.yml
```

```yaml
tunnel: YOUR_TUNNEL_UUID

credentials-file: /absolute/path/to/TUNNEL_UUID.json

ingress:
  - hostname: "*.mydomain.com"
    service: http://127.0.0.1:8080

  - service: http_status:404
```

## 13.6 Configure Wildcard DNS

```bash
cloudflared tunnel route dns \
  dstack-gateway "*.mydomain.com"
```

This assumes the wildcard DNS name is not already assigned to
another gateway.

## 13.7 Validate Configuration

```bash
cloudflared tunnel ingress validate
```

## 13.8 Start Tunnel

```bash
cloudflared tunnel run dstack-gateway
```

## 13.9 Production Recommendations

- Run connectors on reliable cloud-hosted infrastructure.
- Use redundant connectors where appropriate.
- Protect tunnel credentials.
- Configure Cloudflare Access or equivalent authentication.
- Monitor tunnel health.
- Avoid routing all production traffic through a laptop.

## 13.10 Official Documentation

https://developers.cloudflare.com/tunnel/

---

# 14. Local Proof of Concept Using Docker and Traefik

This proof of concept demonstrates two independent containers
listening on the same internal port with different hostnames.

It does not require cloud credentials.

This is an illustrative test procedure, not an already executed
test result.

## 14.1 Prerequisites

- Docker Engine or Docker Desktop.
- Docker Compose.
- curl.
- Internet access to pull Docker images.

Verify:

```bash
docker version

docker compose version

curl --version
```

## 14.2 Create Directory

```bash
mkdir -p endpoint-poc/dynamic

cd endpoint-poc
```

Directory structure:

```text
endpoint-poc/
|
+-- compose.yml
|
+-- dynamic/
    +-- routes.yml
```

## 14.3 Docker Compose Configuration

Create compose.yml:

```yaml
services:

  gateway:
    image: traefik:v3.3

    command:
      - "--entrypoints.web.address=:80"
      - "--providers.file.directory=/dynamic"
      - "--providers.file.watch=true"

    ports:
      - "127.0.0.1:8080:80"

    volumes:
      - "./dynamic:/dynamic:ro"

    networks:
      - endpoint-network

  container-a:
    image: python:3.12-slim

    command:
      - sh
      - -c
      - |
        mkdir -p /tmp/www
        echo 'container-A' > /tmp/www/index.html
        cd /tmp/www
        python -m http.server 8000 --bind 0.0.0.0

    networks:
      - endpoint-network

  container-b:
    image: python:3.12-slim

    command:
      - sh
      - -c
      - |
        mkdir -p /tmp/www
        echo 'container-B' > /tmp/www/index.html
        cd /tmp/www
        python -m http.server 8000 --bind 0.0.0.0

    networks:
      - endpoint-network

networks:
  endpoint-network:
    driver: bridge
```

The image versions are illustrative.

Pin tested image digests and use supported, patched releases
for production.

## 14.4 Create Route Configuration

File:

```text
dynamic/routes.yml
```

```yaml
http:

  routers:

    endpoint-a:
      rule: "Host(`server-1.mydomain.com`)"
      entryPoints:
        - web
      service: container-a

    endpoint-b:
      rule: "Host(`server-2.mydomain.com`)"
      entryPoints:
        - web
      service: container-b

  services:

    container-a:
      loadBalancer:
        servers:
          - url: "http://container-a:8000"

    container-b:
      loadBalancer:
        servers:
          - url: "http://container-b:8000"
```

## 14.5 Start Services

```bash
docker compose up -d

docker compose ps
```

## 14.6 Test Individual Endpoints

Test container A:

```bash
curl \
  -H "Host: server-1.mydomain.com" \
  http://127.0.0.1:8080/
```

Expected output:

```text
container-A
```

Test container B:

```bash
curl \
  -H "Host: server-2.mydomain.com" \
  http://127.0.0.1:8080/
```

Expected output:

```text
container-B
```

Both containers are on the same machine.

Both listen on port 8000.

Neither application container requires a public IP or published
host port.

## 14.7 Test Container Restart

```bash
docker compose restart container-a
```

After the container becomes ready:

```bash
curl \
  -H "Host: server-1.mydomain.com" \
  http://127.0.0.1:8080/
```

Expected output:

```text
container-A
```

## 14.8 Test Endpoint Release

Remove the endpoint-a router from dynamic/routes.yml.

Wait for Traefik to reload its configuration.

Verify:

```bash
curl -i \
  -H "Host: server-1.mydomain.com" \
  http://127.0.0.1:8080/
```

Expected HTTP status:

```text
404 Not Found
```

Stop container A:

```bash
docker compose stop container-a
```

## 14.9 Test Endpoint Reuse

Add the endpoint-a router again, but point it to container B.

```yaml
endpoint-a:
  rule: "Host(`server-1.mydomain.com`)"
  entryPoints:
    - web
  service: container-b
```

After Traefik reloads:

```bash
curl \
  -H "Host: server-1.mydomain.com" \
  http://127.0.0.1:8080/
```

Expected output:

```text
container-B
```

This demonstrates hostname reassignment.

For simplicity, this example temporarily allows container B to
have two hostnames.

The production controller must enforce the required exclusive
one-endpoint-per-container ownership rule.

## 14.10 Expose Through Cloudflare Tunnel

After configuring the tunnel described in Section 13, requests
to the wildcard domain can reach the local Traefik gateway.

Configure authentication before exposing private workloads.

Test:

```bash
curl https://server-1.mydomain.com/

curl https://server-2.mydomain.com/
```

## 14.11 Cleanup

```bash
docker compose down
```

Stop the test tunnel and remove test DNS records if they are
no longer required.

## 14.12 Proof-of-Concept Limitations

This example demonstrates basic hostname routing and reassignment.

It does not implement:

- Persistent endpoint ownership.
- Database transactions.
- Endpoint authentication.
- Generation fencing.
- Connection draining.
- Gateway acknowledgements.
- dstack lifecycle integration.
- Multi-tenant isolation.

These are responsibilities of the production Endpoint Controller.

---

# 15. Multiple Containers on One Bare-Metal Machine

## 15.1 Case A: Containers Managed Individually by dstack

This should be the first implementation.

```text
E2E Bare-Metal Fleet
        |
        +-- dstack service replica A
        |
        +-- dstack service replica B
        |
        +-- dstack service replica C
```

Where supported by the fleet's resource-block configuration,
multiple workloads can share the same physical machine while
receiving separate CPU, memory and GPU allocations.

The Endpoint Controller resolves each replica independently.

## 15.2 Case B: Manually Launched Nested Containers

```text
E2E Bare-Metal Fleet
        |
        +-- dstack-managed parent workload
                |
                +-- Docker child container A
                |
                +-- Docker child container B
                |
                +-- Docker child container C
```

dstack does not automatically treat every manually launched child
container as a first-class service deployment.

Extend the trusted host-side shim or introduce a managed node
agent within the dstack architecture.

## 15.3 Node Agent Operations

| Operation | Purpose |
|---|---|
| CreateContainer | Launch managed container |
| InspectContainer | Retrieve runtime state |
| RegisterContainer | Register deployment identity |
| GetContainerTarget | Resolve private route |
| HealthCheck | Report readiness |
| StopContainer | Graceful termination |
| DeleteContainer | Cleanup |
| ListContainers | Reconciliation after restart |

The agent must communicate over an authenticated private
control channel.

Never expose the Docker Engine socket or an unauthenticated
Docker API to the public internet.

## 15.4 Example Private Host-Port Mapping

```text
E2E Bare-Metal Machine

Private address: 10.20.0.5

+--------------------------------------+
|                                      |
| Container A                          |
| GPU 0                                |
| Internal port: 8000                  |
| Private host port: 18081             |
|                                      |
| Container B                          |
| GPU 1                                |
| Internal port: 8000                  |
| Private host port: 18082             |
|                                      |
| Container C                          |
| GPU 2                                |
| Internal port: 8000                  |
| Private host port: 18083             |
|                                      |
+--------------------------------------+
```

Gateway routing table:

| Hostname | Private target |
|---|---|
| server-1.mydomain.com | 10.20.0.5:18081 |
| server-2.mydomain.com | 10.20.0.5:18082 |
| server-3.mydomain.com | 10.20.0.5:18083 |

Native dstack transport or private container networking may
avoid host-port publishing where supported.

Use private interface bindings and firewall restrictions if
publishing host ports.

## 15.5 GPU Isolation

The runtime must independently enforce GPU allocation.

Example:

```text
Container A -> GPU UUID A

Container B -> GPU UUID B

Container C -> GPU UUID C
```

Do not rely only on container names or GPU index numbers when
persistent GPU identity is required.

Use actual GPU UUIDs or supported partition identifiers.

---

# 16. AWS, Azure and E2E Cross-Cloud Networking

## 16.1 Networking Requirement

Cloudflare handles the connection between external clients and
the ingress gateway.

It does not automatically create a private network between the
gateway and every deployed cloud machine.

## 16.2 Available Networking Methods

| Method | Use case |
|---|---|
| Existing dstack gateway transport | Preferred for native workloads |
| WireGuard | Self-managed cross-cloud networking |
| Tailscale | Easier initial private networking |
| Site-to-site VPN | Enterprise cloud networking |
| Authenticated reverse tunnels | Machines behind NAT |
| Private node agent | Individually managed nested containers |

## 16.3 Recommended Topology

```text
Cloudflare
    |
    v
AWS Ingress Gateway
    |
    +-- Native dstack transport
    |       |
    |       +-- AWS workloads
    |
    +-- Private tunnel
    |       |
    |       +-- Azure workloads
    |
    +-- Private tunnel
            |
            +-- E2E workloads
```

Avoid opening every application port on every cloud machine
to the public internet.

## 16.4 Provider Responsibilities

| Provider | Compute | Private connectivity |
|---|---|---|
| AWS | Existing dstack backend | Native transport or VPC/private overlay |
| Azure | Existing dstack backend | Native transport or VNet/private overlay |
| E2E | Existing SSH fleet | Native transport or authenticated tunnel |
| GCP | Existing compatible backend | Native transport or private overlay |
| Other SSH machines | Existing SSH fleet | Private network or reverse tunnel |

The Endpoint Controller should be independent of provider-specific
networking details.

The target resolver should translate provider and runtime metadata
into a trusted gateway-reachable target.

---

# 17. Proposed dstack Service Configuration

## 17.1 Extended Service YAML

Extend the existing service configuration model with an optional
endpoint policy.

Example future configuration:

```yaml
type: service

name: gpu-inference-service

image: ghcr.io/company/inference:latest

port: 8000

replicas: 3

resources:
  gpu: 1

endpoints:
  enabled: true

  mode: per-replica

  pool: default

  reuse_scope: project

  auth: endpoint-jwt

  preserve_on_restart: true

  recovery_grace_seconds: 180

  quarantine_seconds: 600
```

The endpoints section is a proposed custom extension.

Upstream dstack will not understand it until the configuration
model and lifecycle integration have been implemented.

Validate all other fields against the pinned upstream schema.

## 17.2 Proposed Endpoint Configuration Fields

| Field | Purpose |
|---|---|
| enabled | Enable individual endpoint management |
| mode | Service-level or per-replica routing |
| pool | Endpoint allocation pool |
| reuse_scope | Allowed ownership reuse boundary |
| auth | Endpoint authentication mode |
| preserve_on_restart | Preserve logical session ownership |
| recovery_grace_seconds | Recovery waiting period |
| quarantine_seconds | Minimum delay before eligible reuse |

## 17.3 Expected Deployment Output

```json
{
  "run": "gpu-inference-service",
  "replicas": [
    {
      "replica": 0,
      "endpoint": "https://server-1.mydomain.com"
    },
    {
      "replica": 1,
      "endpoint": "https://server-2.mydomain.com"
    },
    {
      "replica": 2,
      "endpoint": "https://server-3.mydomain.com"
    }
  ]
}
```

## 17.4 Backward Compatibility

When the endpoints configuration is absent or disabled:

- Existing dstack service behavior remains unchanged.
- Existing service-level endpoints remain available.
- Existing fleets and tasks remain compatible.
- Existing API clients continue functioning.

The feature should initially be protected by a server-side
feature flag.

---

# 18. Authentication and Security

## 18.1 Security Layers

```text
Layer 1: Cloudflare
         TLS / WAF / DDoS protection / Access

Layer 2: Origin protection
         Tunnel or authenticated restricted origin

Layer 3: Endpoint authorization
         Project / Endpoint ID / Generation / Audience

Layer 4: Private workload networking
         Authorized gateway-to-container connectivity

Layer 5: Container isolation
         CPU / Memory / GPU / Filesystem / Secrets
```

A unique hostname does not make an endpoint secure.

## 18.2 Cloudflare Access

Cloudflare Access supports service-token authentication.

Example request headers:

```http
CF-Access-Client-Id: YOUR_CLIENT_ID
CF-Access-Client-Secret: YOUR_CLIENT_SECRET
```

Use a shared wildcard Access application where appropriate,
rather than creating an Access application and service token
for every container.

Cloudflare Access handles coarse identity authentication.

The dstack gateway must still enforce individual endpoint
authorization.

## 18.3 Endpoint-Specific JWT

Example JWT claims:

```json
{
  "iss": "https://api.mydomain.com",
  "sub": "client-123",
  "project": "project-main",
  "endpoint_id": "endpoint-uuid",
  "generation": 17,
  "auth_epoch": 17,
  "aud": "ep:endpoint-uuid:17",
  "exp": 1790000000
}
```

The expiry value above is illustrative.

The gateway must validate:

- Signature.
- Issuer.
- Audience.
- Expiration.
- Project.
- Endpoint identifier.
- Endpoint generation.
- Authentication epoch.
- Current authorization policy.

Use established JWT libraries and an explicit algorithm allowlist.

## 18.4 Credential Revocation During Reassignment

```text
Old token generation: 17

Current endpoint generation: 18

Result: 401 Unauthorized
```

Do not forward Cloudflare service-token secrets or dstack
administrative credentials into workload containers.

## 18.5 Origin Bypass Protection

For public gateways:

- Restrict inbound connections to approved infrastructure.
- Validate authenticated origin requests.
- Use appropriate mutual TLS or equivalent origin protection.
- Prevent direct public access to backend application ports.
- Validate the requested hostname.
- Do not trust arbitrary client-supplied forwarding headers.

Cloudflare Authenticated Origin Pulls can provide mutual TLS
protection when configured at the origin.

Documentation:

https://developers.cloudflare.com/ssl/origin-configuration/authenticated-origin-pull/

For Cloudflare Tunnel, use its outbound-only connectivity model.

## 18.6 Browser Security During Endpoint Reuse

Browsers may retain data associated with a hostname after the
previous container has stopped.

Examples:

- Cookies.
- Local storage.
- Session storage.
- IndexedDB.
- Cached responses.
- Service workers.

A quarantine period alone does not remove browser storage.

## 18.7 Recommended Reuse Policy

| Endpoint type | Reuse policy |
|---|---|
| Trusted API-only workload | Reusable with generation-scoped authorization |
| Same trusted application | Controlled reuse |
| Different untrusted browser applications | Prefer a new hostname |
| Different customer or tenant | Disable hostname reuse by default |

Use host-only cookies.

Avoid sharing authentication cookies across the workload domain.

Bypass Cloudflare caching for dynamic workload traffic.

Do not assume that clearing edge caches removes browser-side data.

## 18.8 Role-Based Access Control

| Role | Proposed permissions |
|---|---|
| Project viewer | View authorized endpoints |
| Project developer | Allocate and bind endpoints |
| Project operator | Release and reconcile endpoints |
| Project administrator | Manage project endpoint policies |
| Platform administrator | Manage gateways and Cloudflare configuration |
| Gateway identity | Retrieve authorized routes and report ACKs |
| Node agent identity | Report authorized runtime targets |

## 18.9 Security Audit Requirements

Record:

- Who allocated an endpoint.
- Who bound an endpoint.
- Previous and current owners.
- Deployment session identifiers.
- Ownership generation.
- Release reason.
- Administrative overrides.
- Authorization failures.
- Stale route update attempts.

Never log API tokens, private keys or raw authentication secrets.

---

# 19. Long-Running Sessions and WebSockets

## 19.1 Session Requirements

Workloads may have active sessions lasting three to four hours.

The gateway must support:

- WebSocket upgrades.
- Long-lived connections.
- Session-aware scaling.
- Graceful draining.
- Connection monitoring.
- Reconnection and recovery.

Cloudflare supports proxied WebSockets, but edge restarts and
network interruptions can still disconnect them.

## 19.2 Application-Level Recovery

Applications should implement:

```text
WebSocket ping/pong

Connection heartbeat

Automatic reconnect

Session identifier

Session resume

Graceful termination
```

Existing WebSocket connections cannot be transparently moved to
another container without application-level recovery.

## 19.3 Safe Release Sequence

```text
ACTIVE
   |
   | Deployment stop requested
   v
DRAINING
   |
   | Reject new sessions
   | Preserve permitted existing sessions
   | Wait for completion or authorized timeout
   v
REMOVE ROUTE
   |
   | Confirm removal on every serving gateway
   v
REVOKE AUTHENTICATION
   |
   v
QUARANTINE
   |
   v
AVAILABLE
```

For normal scaling operations, configure the drain policy to
respect active three-to-four-hour sessions.

A 60-second drain timeout is appropriate only for workloads
that tolerate interruption or explicit forced termination.

## 19.4 Important Connection Behavior

Removing a route does not necessarily terminate an existing
upgraded WebSocket connection.

The gateway must explicitly track and drain or terminate
connections associated with the old endpoint generation.

Endpoint reassignment must wait until those connections are
closed or conclusively isolated.

## 19.5 WebRTC and UDP Limitations

HTTPS and WSS can use the proposed Cloudflare ingress architecture.

Raw UDP, WebRTC media traffic and arbitrary TCP protocols require
separate networking support.

Possible alternatives include:

- Direct media connectivity.
- TURN servers.
- Dedicated public media endpoints.
- Appropriate Cloudflare Spectrum plans.

## 19.6 Official References

WebSockets:

https://developers.cloudflare.com/network/websockets/

Cloudflare Spectrum:

https://developers.cloudflare.com/spectrum/

---

# 20. Production Deployment Architecture

## 20.1 Production Topology

```text
                     INTERNET
                         |
                         v
                 +---------------+
                 |  Cloudflare   |
                 +---------------+
                         |
                         v
                 +---------------+
                 | Load Balancer |
                 +---------------+
                         |
                +--------+--------+
                |                 |
                v                 v
          +-----------+     +-----------+
          | Gateway 1 |     | Gateway 2 |
          +-----------+     +-----------+
                |                 |
                +--------+--------+
                         |
                         v
               Distributed Workloads
              AWS / Azure / E2E / GCP


                  CONTROL PLANE

          +-----------+     +-----------+
          | dstack 1  |     | dstack 2  |
          | Endpoint  |     | Endpoint  |
          | Controller|     | Controller|
          +-----------+     +-----------+
                |                 |
                +--------+--------+
                         |
                         v
                 +---------------+
                 |  PostgreSQL   |
                 +---------------+
```

Multiple dstack server replicas must be configured according
to the actual upstream version's supported deployment model.

## 20.2 Suggested Initial Infrastructure

| Component | Initial sizing suggestion |
|---|---|
| dstack server | 4 vCPU, 8-16 GB RAM |
| PostgreSQL | 4 vCPU, 8-16 GB RAM |
| Gateway replica | 4 vCPU, 8 GB RAM |
| Gateway replicas | 2 |
| Public load balancer | Managed cloud load balancer |
| Cloudflare DNS | One wildcard per ingress namespace |
| Monitoring | Prometheus and Grafana |

These are initial configurations, not benchmarked capacity
guarantees.

Actual sizing depends on:

- Concurrent connections.
- Request throughput.
- Streaming bandwidth.
- TLS processing.
- Workload geography.
- Gateway implementation.
- Failover requirements.

## 20.3 Illustrative AWS Gateway Configuration

```yaml
type: gateway

name: public-india

backend: aws

region: ap-south-1

domain: mydomain.com

replicas: 2

load_balancer:
  type: alb

certificate:
  type: acm
  arn: arn:aws:acm:ap-south-1:ACCOUNT_ID:certificate/CERT_ID
```

Validate this configuration against the gateway schema in the
installed dstack version.

The exact load balancer configuration fields may differ.

## 20.4 Gateway Deployment

```bash
dstack apply -f gateway.dstack.yml

dstack gateway --help
```

Retrieve the resulting gateway or load balancer hostname.

Point the Cloudflare wildcard CNAME to that hostname.

## 20.5 Local Development of the dstack Fork

Use the same installation method that already works for the
existing fork.

For versions using uv, the development workflow may resemble:

```bash
cd dstack

uv sync --all-extras

uv run dstack server
```

Confirm the commands against the pinned repository's development
documentation.

Run the existing test suite before making changes.

For example, if pytest is configured:

```bash
uv run pytest
```

Run the new endpoint-specific tests after implementing the module:

```bash
uv run pytest tests/endpoint_controller -v
```

The test path is proposed and must match the implemented structure.

## 20.6 Production Deployment Requirements

- Shared persistent PostgreSQL.
- Secure secret storage.
- Database backups.
- Gateway redundancy.
- Authenticated control-plane communication.
- Health checks.
- Route reconciliation after restart.
- Feature flags.
- Controlled migration and rollback.
- Monitoring and alerting.

## 20.7 Reference

dstack gateway documentation:

https://dstack.ai/docs/concepts/gateways/

---

# 21. Scaling to Thousands of Endpoints

## 21.1 Incremental Route Updates

The system should not regenerate the entire gateway configuration
whenever one container changes.

Preferred architecture:

```text
Endpoint changes
        |
        v
Database transaction
        |
        v
Reconciliation worker
        |
        v
Incremental gateway route update
        |
        v
Gateway acknowledgement
```

Periodically reconcile the complete desired routing state for
recovery and drift detection.

## 21.2 Scale Testing Targets

| Metric | Initial target |
|---|---:|
| Registered endpoint slots | 10,000 |
| Simultaneously active endpoints | 1,000-2,000 |
| Concurrent allocation requests | 50-100 |
| Gateway replicas | 2 |
| DNS writes per deployment | 0 |
| Endpoint ownership conflicts | 0 |
| Cross-container routing errors | 0 |

These are proposed engineering test targets, not measured results.

## 21.3 Gateway Bandwidth Planning

Formula:

```text
Aggregate bandwidth in Mbps =
    Active streaming containers
    multiplied by
    Average bandwidth per container
```

```text
Aggregate bandwidth in Gbps =
    Aggregate bandwidth in Mbps / 1000
```

```text
Transfer per hour in decimal GB =
    Aggregate bandwidth in Mbps * 3600 / 8000
```

## 21.4 Bandwidth Examples

Assuming an average one-direction payload bandwidth of 2 Mbps
per actively streaming container:

| Active containers | Total bandwidth | Transfer per hour | Transfer in 4 hours |
|---:|---:|---:|---:|
| 100 | 0.2 Gbps | 90 GB | 360 GB |
| 500 | 1 Gbps | 450 GB | 1,800 GB |
| 1,000 | 2 Gbps | 900 GB | 3,600 GB |
| 2,000 | 4 Gbps | 1,800 GB | 7,200 GB |
| 5,000 | 10 Gbps | 4,500 GB | 18,000 GB |
| 10,000 | 20 Gbps | 9,000 GB | 36,000 GB |

These calculations exclude protocol overhead, return traffic,
failover headroom and cross-cloud transfer charges.

## 21.5 Gateway Replica Capacity

For 1,000 actively streaming containers at 2 Mbps each:

| Gateway replicas | Average payload bandwidth per gateway |
|---:|---:|
| 1 | 2 Gbps |
| 2 | 1 Gbps |
| 4 | 0.5 Gbps |
| 8 | 0.25 Gbps |

This assumes perfectly even traffic distribution.

Production capacity must include redundancy and failover headroom.

## 21.6 Regional Gateways

For large GPU inference, audio or video streaming workloads,
bandwidth and cross-cloud data-transfer charges may become more
important than DNS record count.

Consider regional gateways at higher traffic volumes.

```text
Cloudflare
    |
    +-- India Gateway
    |       +-- India workloads
    |
    +-- Europe Gateway
    |       +-- Europe workloads
    |
    +-- US Gateway
            +-- US workloads
```

Regional ingress selection must preserve the endpoint identity.

A single wildcard DNS record does not automatically provide
per-hostname regional placement.

Additional global routing or ingress architecture is required.

## 21.7 Cloudflare Limits and Costs

Wildcard DNS reduces DNS record count and management API calls.

It does not remove limits associated with:

- Cloudflare plan capabilities.
- Access policies and users.
- Request rates.
- Origin timeouts.
- Certificate coverage.
- Traffic usage policies.
- Tunnel and connector quotas.
- Load balancing features.

Verify current limits and commercial terms before production.

Reference:

https://developers.cloudflare.com/cloudflare-one/account-limits/

---

# 22. Monitoring and Observability

## 22.1 Prometheus Metrics

Suggested metrics:

```text
dstack_endpoints_total

dstack_endpoints_active

dstack_endpoints_available

dstack_endpoints_draining

dstack_endpoint_allocation_total

dstack_endpoint_release_total

dstack_endpoint_stale_events_total

dstack_endpoint_route_convergence_seconds

dstack_endpoint_reconciliation_errors_total

dstack_gateway_active_connections

dstack_gateway_active_websockets

dstack_cloudflare_api_requests_total
```

## 22.2 Structured Audit Events

```text
ENDPOINT_ALLOCATED

ENDPOINT_BOUND

ENDPOINT_ROUTE_INSTALLED

ENDPOINT_RECOVERING

ENDPOINT_ROUTE_UPDATED

ENDPOINT_DRAIN_STARTED

ENDPOINT_ROUTE_REMOVED

ENDPOINT_RELEASED

ENDPOINT_QUARANTINED

ENDPOINT_REASSIGNED

ENDPOINT_AUTH_REJECTED

ENDPOINT_STALE_EVENT_REJECTED
```

## 22.3 Example Structured Event

```json
{
  "event": "ENDPOINT_REASSIGNED",
  "endpoint_id": "endpoint-uuid",
  "hostname": "server-1.mydomain.com",
  "previous_generation": 17,
  "generation": 18,
  "project": "main",
  "previous_provider": "aws",
  "current_provider": "azure",
  "deployment_session_id": "session-002"
}
```

## 22.4 Alerting

Create alerts for:

- Gateway unavailable.
- Route convergence failures.
- Endpoint stuck in draining state.
- Reconciliation backlog.
- Repeated stale event rejection.
- Unexpected DNS changes.
- Certificate expiry.
- Cloudflare API failures.
- Database connectivity failure.
- Excessive gateway bandwidth.
- Unauthorized endpoint access attempts.

## 22.5 Metric Cardinality

Avoid endpoint IDs and container IDs as unbounded Prometheus
metric labels.

Store individual identities in structured logs and audit records.

---

# 23. Testing and Acceptance Criteria

## 23.1 P0 Acceptance Checklist

- [ ] EP-001: Individual hostname per container.
- [ ] EP-002: Endpoint survives dstack server restart.
- [ ] EP-003: Endpoint survives recoverable container restart.
- [ ] EP-004: Safe endpoint release and reuse.
- [ ] EP-005: Reject stale generation and route updates.
- [ ] EP-006: Atomic concurrent allocation.
- [ ] EP-007: Idempotent API retries.
- [ ] EP-008: 1,000 deployments with zero additional DNS writes.
- [ ] EP-009: HTTPS and WSS connectivity.
- [ ] EP-010: AWS, Azure and SSH portability.
- [ ] EP-011: Multiple same-port containers on bare metal.
- [ ] EP-012: Project and tenant isolation.
- [ ] EP-013: Reject previous-generation authentication.
- [ ] EP-014: Block direct-origin bypass.
- [ ] EP-015: Reject arbitrary private network targets.
- [ ] EP-016: Require gateway ACK before ACTIVE.
- [ ] EP-017: Recover routes after gateway restart.
- [ ] EP-018: Complete lifecycle audit history.
- [ ] EP-019: Safe browser hostname reuse policy.
- [ ] EP-020: Failed route removal prevents reassignment.

## 23.2 P1 Acceptance Checklist

- [ ] EP-021: Optional friendly endpoint aliases.
- [ ] EP-022: Controlled low-downtime transfer.
- [ ] EP-023: Preallocated endpoint pools.
- [ ] EP-024: Configurable endpoint lifecycle policies.
- [ ] EP-025: Nested Docker container registration.
- [ ] EP-026: CLI and API endpoint visibility.
- [ ] EP-027: Regional gateway selection.
- [ ] EP-028: Controlled administrative force-release.
- [ ] EP-029: Metrics and monitoring.
- [ ] EP-030: Upgrade, rollback and feature-disabled compatibility.

Core audit, monitoring and backward compatibility requirements
should be implemented before production even where their
expanded acceptance tests are grouped under P1.

## 23.3 Requirements Traceability Matrix

| Acceptance test | Requirements | Implementation section |
|---|---|---|
| EP-001 | FR-001, FR-010 | 6, 9, 10, 17 |
| EP-002 | FR-005, FR-014 | 4, 7, 8 |
| EP-003 | FR-004 | 4, 10 |
| EP-004 | FR-006, FR-007 | 4, 8, 9 |
| EP-005 | FR-016 | 4, 10 |
| EP-006 | FR-002 | 7, 8 |
| EP-007 | FR-015 | 7, 8, 9 |
| EP-008 | FR-012, FR-013 | 3, 12, 21 |
| EP-009 | FR-011 | 11, 19 |
| EP-010 | FR-008 | 16 |
| EP-011 | FR-009 | 14, 15 |
| EP-012 | FR-017 | 18 |
| EP-013 | FR-016, FR-017 | 18 |
| EP-014 | FR-017 | 18 |
| EP-015 | FR-017 | 9, 18 |
| EP-016 | FR-002 | 7, 10 |
| EP-017 | FR-005 | 10 |
| EP-018 | FR-023 | 7, 22 |
| EP-019 | FR-007, FR-017 | 18 |
| EP-020 | FR-006, FR-018 | 4, 10, 19 |
| EP-021 | FR-020 | 8 |
| EP-022 | FR-007, FR-018 | 4, 9 |
| EP-023 | FR-019 | 8 |
| EP-024 | FR-003, FR-004 | 17 |
| EP-025 | FR-022 | 15 |
| EP-026 | FR-015 | 9 |
| EP-027 | FR-021 | 21 |
| EP-028 | FR-018 | 9 |
| EP-029 | FR-023 | 22 |
| EP-030 | FR-024 | 5, 17, 20 |

## 23.4 Essential End-to-End Test

Use the existing E2E bare-metal machine.

Step 1:

Deploy container A and container B.

Step 2:

Both containers listen on port 8000.

Step 3:

Assign server-1 to container A.

Assign server-2 to container B.

Step 4:

Verify both HTTPS endpoints independently.

Step 5:

Open a long-running WebSocket connection.

Step 6:

Restart the dstack server.

Step 7:

Verify endpoint ownership remains unchanged.

Step 8:

Restart container A within its logical deployment session.

Step 9:

Verify server-1 routes to the recovered container.

Step 10:

Terminate container A's deployment session.

Step 11:

Drain connections and remove server-1's route.

Step 12:

Verify gateway acknowledgements.

Step 13:

Reassign server-1 to a new Azure container C.

Step 14:

Verify the same URL now reaches container C.

Step 15:

Verify old credentials are rejected.

Step 16:

Verify container B was unaffected.

Repeat the same test using AWS as the source and E2E as the
destination.

## 23.5 Concurrent Allocation Test

Test procedure:

1. Create one available endpoint.
2. Submit 100 concurrent allocation requests.
3. Verify that no more than one request reserves that endpoint.
4. Verify that all successful allocations have distinct endpoint IDs.
5. Verify that no duplicate ownership exists in PostgreSQL.

## 23.6 Stale Event Test

```text
1. Bind endpoint to generation 17.

2. Release generation 17.

3. Reassign endpoint to generation 18.

4. Replay delayed route update from generation 17.

5. Verify gateway rejects the stale update.

6. Verify generation 18 remains active.
```

## 23.7 Gateway Failure Test

```text
1. Deploy two gateway replicas.

2. Bind an endpoint.

3. Disconnect gateway replica 2.

4. Request endpoint release.

5. Verify endpoint cannot be reused while replica 2
   could still serve the previous route.

6. Remove replica 2 from traffic and confirm isolation,
   or restore it and confirm route removal.

7. Verify endpoint becomes eligible for release.
```

## 23.8 Cloudflare DNS Scaling Test

```text
1. Create the wildcard DNS record.

2. Record the Cloudflare DNS record count.

3. Deploy and release 1,000 container endpoints.

4. Record the Cloudflare DNS record count again.

5. Verify that no per-container DNS records were created.

6. Verify Cloudflare DNS API writes were zero during
   ordinary endpoint allocation and release.
```

## 23.9 Testing Status

The tests described above are required validation procedures.

They have not been executed against the user's private dstack fork
or cloud accounts.

Do not mark acceptance criteria complete until actual test
evidence has been collected.

---

# 24. Implementation Roadmap

## Phase 1: Local Routing Proof of Concept

Deliverables:

- Docker Compose environment.
- Traefik gateway.
- Two independent containers.
- Same internal application port.
- Individual hostname routing.
- Hostname reassignment demonstration.
- Optional Cloudflare Tunnel integration.

Exit criteria:

Both containers are independently reachable through their
assigned hostnames.

## Phase 2: Endpoint Database and Lifecycle

Deliverables:

- SQLAlchemy endpoint models.
- Alembic migrations.
- Endpoint allocation.
- Binding history.
- Ownership generation.
- Idempotency.
- Reservation expiry.
- Release state machine.

Exit criteria:

Concurrent allocation is safe and endpoint ownership survives
dstack server restart.

## Phase 3: Native dstack Integration

Deliverables:

- Service configuration extension.
- Run lifecycle hooks.
- Individual replica identity.
- Trusted target resolver.
- Recovery and termination handling.

Exit criteria:

Every eligible dstack service replica receives its own
persistent endpoint.

## Phase 4: Gateway Extension

Deliverables:

- Individual Host routes.
- Incremental route updates.
- Generation fencing.
- Route revision fencing.
- Gateway acknowledgements.
- Connection draining.
- Gateway restart recovery.

Exit criteria:

Stale routes cannot be restored and endpoints cannot be
reassigned prematurely.

## Phase 5: Cloudflare Integration

Deliverables:

- Restricted API token.
- Wildcard DNS automation.
- TLS configuration.
- Cloudflare Tunnel or ALB integration.
- Access integration.
- Origin bypass protection.

Exit criteria:

Public HTTPS and WSS endpoints operate without individual
container DNS records.

## Phase 6: Multi-Cloud and Bare-Metal Support

Deliverables:

- AWS workload validation.
- Azure workload validation.
- E2E SSH workload validation.
- Private cross-cloud connectivity.
- Same-host container routing.
- Optional nested container registration.

Exit criteria:

An endpoint can be safely reassigned between containers
running on different cloud providers.

## Phase 7: Production Hardening

Deliverables:

- Load testing.
- High availability.
- Security testing.
- Monitoring.
- Audit logging.
- Backup and recovery.
- Migration and rollback.
- Operational documentation.

Exit criteria:

All required P0 acceptance tests pass with recorded evidence.

---

# 25. Official Documentation and Source References

## 25.1 dstack Repository and Documentation

Official GitHub repository:

https://github.com/dstackai/dstack

Official documentation:

https://dstack.ai/docs/

Services:

https://dstack.ai/docs/concepts/services/

Gateways:

https://dstack.ai/docs/concepts/gateways/

Gateway configuration reference:

https://dstack.ai/docs/reference/dstack.yml/gateway/

GitHub releases:

https://github.com/dstackai/dstack/releases

## 25.2 Candidate dstack Source References

The previous implementation guide identified the following
candidate source paths for reference version 0.22.8.

These exact paths and the tag have not been reverified during
this formatting conversion.

Service routing:

https://github.com/dstackai/dstack/blob/0.22.8/src/dstack/_internal/server/services/services/__init__.py

Run lifecycle:

https://github.com/dstackai/dstack/blob/0.22.8/src/dstack/_internal/server/services/runs/__init__.py

Gateway reconciliation:

https://github.com/dstackai/dstack/blob/0.22.8/src/dstack/_internal/server/background/pipeline_tasks/gateway_replicas.py

Job lifecycle:

https://github.com/dstackai/dstack/blob/0.22.8/src/dstack/_internal/server/background/pipeline_tasks/jobs_running.py

Use the actual verified commit from the existing fork to create
permanent source references.

## 25.3 Cloudflare Documentation

Cloudflare developer documentation:

https://developers.cloudflare.com/

Wildcard DNS records:

https://developers.cloudflare.com/dns/manage-dns-records/reference/wildcard-dns-records/

Cloudflare API:

https://developers.cloudflare.com/api/

DNS record creation:

https://developers.cloudflare.com/api/resources/dns/subresources/records/methods/create/

API token management:

https://dash.cloudflare.com/profile/api-tokens

Full strict TLS:

https://developers.cloudflare.com/ssl/origin-configuration/ssl-modes/full-strict/

Authenticated Origin Pulls:

https://developers.cloudflare.com/ssl/origin-configuration/authenticated-origin-pull/

Cloudflare Tunnel:

https://developers.cloudflare.com/tunnel/

Cloudflare Access service tokens:

https://developers.cloudflare.com/cloudflare-one/access-controls/service-credentials/service-tokens/

Cloudflare account limits:

https://developers.cloudflare.com/cloudflare-one/account-limits/

Cloudflare WebSockets:

https://developers.cloudflare.com/network/websockets/

Cloudflare Spectrum:

https://developers.cloudflare.com/spectrum/

## 25.4 Additional Technology References

Traefik:

https://doc.traefik.io/traefik/

Envoy:

https://www.envoyproxy.io/docs/envoy/latest/

Docker:

https://docs.docker.com/

PostgreSQL:

https://www.postgresql.org/docs/

SQLAlchemy:

https://docs.sqlalchemy.org/

Alembic:

https://alembic.sqlalchemy.org/

WireGuard:

https://www.wireguard.com/

Tailscale:

https://tailscale.com/kb/

Prometheus:

https://prometheus.io/docs/

Grafana:

https://grafana.com/docs/

---

# 26. Markdown and PDF Export Instructions

## 26.1 Save Markdown Document

Save this complete document as:

```text
Dstack_Endpoint_Controller_Cloudflare.md
```

Recommended repository location:

```text
dstack/docs/Dstack_Endpoint_Controller_Cloudflare.md
```

This document contains only standard Markdown, plain-text
diagrams, tables and fenced code blocks.

It does not require Mermaid, interactive widgets, SVG or
JavaScript rendering.

## 26.2 Export Using VS Code or Cursor

Install a Markdown-to-PDF extension, such as Markdown PDF.

Open the Markdown file.

Open the command palette.

Select:

```text
Markdown PDF: Export (pdf)
```

The PDF should be generated in the same directory.

## 26.3 Export Using Pandoc

Install Pandoc:

https://pandoc.org/installing.html

On macOS:

```bash
brew install pandoc
```

On Ubuntu or Debian:

```bash
sudo apt update

sudo apt install pandoc
```

## 26.4 Export to Microsoft Word

```bash
pandoc Dstack_Endpoint_Controller_Cloudflare.md \
  --from=gfm \
  --toc \
  -o Dstack_Endpoint_Controller_Cloudflare.docx
```

## 26.5 Export to PDF

Install an appropriate LaTeX distribution that provides XeLaTeX.

Then run:

```bash
pandoc Dstack_Endpoint_Controller_Cloudflare.md \
  --from=gfm \
  --pdf-engine=xelatex \
  --toc \
  -V geometry:margin=0.8in \
  -V fontsize=10pt \
  -o Dstack_Endpoint_Controller_Cloudflare.pdf
```

## 26.6 Export to HTML

```bash
pandoc Dstack_Endpoint_Controller_Cloudflare.md \
  --from=gfm \
  --standalone \
  --toc \
  --metadata title="dstack Endpoint Controller and Cloudflare" \
  -o Dstack_Endpoint_Controller_Cloudflare.html
```

Open the generated HTML in a browser.

Use:

```text
Print -> Save as PDF
```

This method does not require a LaTeX installation.

## 26.7 Expected Output Files

```text
Dstack_Endpoint_Controller_Cloudflare.md

Dstack_Endpoint_Controller_Cloudflare.pdf

Dstack_Endpoint_Controller_Cloudflare.docx

Dstack_Endpoint_Controller_Cloudflare.html
```

---

# 27. Final Technology Recommendation

## 27.1 Recommended Technology Stack

| Layer | Technology |
|---|---|
| Base orchestration | Existing dstack fork |
| Endpoint Controller | Python inside dstack |
| Persistent database | Existing PostgreSQL |
| Public DNS | Cloudflare wildcard DNS |
| Local ingress testing | Traefik |
| Production ingress | Extended native dstack gateway |
| Advanced gateway alternative | Envoy |
| Public TLS | Cloudflare and valid origin certificates |
| Private networking | Native dstack transport / WireGuard |
| Authentication | Cloudflare Access and endpoint-specific JWT |
| Runtime | Docker and dstack shim/runner |
| Compute | AWS, Azure, E2E and compatible backends |
| Monitoring | Prometheus and Grafana |

## 27.2 Recommended Initial Development Order

```text
1. Local Docker and Traefik proof of concept.

2. Cloudflare wildcard DNS or Tunnel.

3. Persistent endpoint database models.

4. Endpoint allocation and lifecycle APIs.

5. Native dstack service replica integration.

6. Native gateway per-container routing.

7. Gateway generation fencing and acknowledgements.

8. Endpoint release and reassignment.

9. AWS, Azure and E2E validation.

10. Production scaling and security hardening.
```

## 27.3 Final Architecture Decision

A dedicated public IP is not required for every container.

A dedicated DNS record is not required for every container.

A dedicated Cloudflare Tunnel is not required for every container.

A dedicated load balancer is not required for every container.

Instead, implement:

```text
One shared ingress architecture
            +
Cloudflare wildcard DNS
            +
Persistent Endpoint Controller
            +
Exclusive per-container routing
            +
Generation-based authorization
            +
Safe release and reassignment
```

The most important development task is implementing endpoint
ownership and gateway synchronization correctly inside dstack.

## 27.4 Design Decisions and Limitations

The following are proposed architectural defaults:

- Project-scoped endpoint reuse.
- Native dstack gateway integration.
- Traefik for initial local routing validation.
- PostgreSQL for persistent endpoint state.
- Generation-based ownership fencing.
- Cloudflare wildcard DNS.
- Cloudflare Access combined with endpoint-specific authorization.
- Private gateway-to-container connectivity.
- No separate control-plane service.

The private dstack fork has not been inspected.

The proposed SQL, Python, YAML and API examples require
implementation and testing against the actual pinned release.

The exact upstream source paths and version-specific configuration
fields require verification.

No new AWS, Azure, E2E, Docker or Cloudflare tests have been
executed as part of this document conversion.

The proposed scale targets are not measured capacity results.

---

# End of Document