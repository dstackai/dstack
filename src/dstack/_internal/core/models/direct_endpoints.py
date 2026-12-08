"""Direct-Origin Endpoint Controller models (exact Cloudflare DNS + host Caddy)."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Annotated, Optional
from uuid import UUID

from pydantic import Field

from dstack._internal.core.models.common import CoreModel


class DirectEndpointState(str, Enum):
    AVAILABLE = "available"
    RESERVED = "reserved"
    DEPLOYING = "deploying"
    BINDING = "binding"
    VERIFYING = "verifying"
    ACTIVE = "active"
    RECOVERING = "recovering"
    DRAINING = "draining"
    RELEASING = "releasing"
    QUARANTINED = "quarantined"
    ERROR = "error"


class DirectEndpointMode(str, Enum):
    PER_REPLICA = "per-replica"
    SERVICE = "service"


class DirectEndpointAuthMode(str, Enum):
    APPLICATION = "application"
    PUBLIC = "public"
    TOKEN = "token"
    TENANT = "tenant"


class DirectEndpointHealthConfig(CoreModel):
    local_interval_seconds: Annotated[int, Field(ge=5)] = 30
    public_interval_seconds: Annotated[int, Field(ge=5)] = 60
    timeout_seconds: Annotated[int, Field(ge=1)] = 5
    failure_threshold: Annotated[int, Field(ge=1)] = 3


class DirectEndpointLifecycleConfig(CoreModel):
    preserve_hostname: bool = True
    release_on_session_end: bool = True
    quarantine_seconds: Annotated[int, Field(ge=0)] = 600


class DirectEndpointAuthConfig(CoreModel):
    mode: DirectEndpointAuthMode = DirectEndpointAuthMode.APPLICATION


class DirectEndpointConfig(CoreModel):
    """Optional `direct_endpoints:` block on service configurations."""

    enabled: Annotated[bool, Field(description="Enable Direct-Origin public URLs")] = False
    mode: Annotated[
        DirectEndpointMode,
        Field(description="per-replica assigns one hostname per replica"),
    ] = DirectEndpointMode.PER_REPLICA
    domain: Annotated[
        Optional[str],
        Field(description="Apex domain override; defaults to DSTACK_DIRECT_ORIGIN_DOMAIN"),
    ] = None
    auth: DirectEndpointAuthConfig = Field(default_factory=DirectEndpointAuthConfig)
    health: DirectEndpointHealthConfig = Field(default_factory=DirectEndpointHealthConfig)
    lifecycle: DirectEndpointLifecycleConfig = Field(
        default_factory=DirectEndpointLifecycleConfig
    )


class DirectEndpointMachineInfo(CoreModel):
    id: str
    provider: Optional[str] = None
    public_ip: Optional[str] = None


class DirectEndpointHttpInfo(CoreModel):
    origin_port: int = 443
    private_target: Optional[str] = None


class DirectEndpoint(CoreModel):
    id: UUID
    project_name: str
    hostname: str
    url: str
    state: DirectEndpointState
    generation: int
    route_revision: int
    deployment_session_id: Optional[UUID] = None
    owner_run_id: Optional[UUID] = None
    owner_job_id: Optional[UUID] = None
    replica_index: Optional[int] = None
    machine: Optional[DirectEndpointMachineInfo] = None
    http: Optional[DirectEndpointHttpInfo] = None
    auth_policy: DirectEndpointAuthMode = DirectEndpointAuthMode.APPLICATION
    created_at: datetime
    updated_at: datetime
    last_error: Optional[str] = None


class AllocateDirectEndpointRequest(CoreModel):
    deployment_session_id: Optional[UUID] = None
    run_id: Optional[UUID] = None
    replica_num: Optional[int] = None
    domain: Optional[str] = None
    machine_id: Optional[str] = None
    idempotency_key: Optional[str] = None


class BindDirectEndpointRequest(CoreModel):
    endpoint_id: UUID
    expected_generation: int
    private_http_target: str
    machine_id: str
    origin_ip: str
    owner_run_id: Optional[UUID] = None
    owner_job_id: Optional[UUID] = None
    replica_index: Optional[int] = None
    readiness_path: str = "/healthz"


class GetDirectEndpointRequest(CoreModel):
    endpoint_id: Optional[UUID] = None
    hostname: Optional[str] = None


class ListDirectEndpointsRequest(CoreModel):
    state: Optional[DirectEndpointState] = None
    owner_run_id: Optional[UUID] = None
    limit: Annotated[int, Field(ge=1, le=500)] = 100


class ReleaseDirectEndpointRequest(CoreModel):
    endpoint_id: UUID
    expected_generation: int
    reason: str = "session_completed"


class ForceReleaseDirectEndpointRequest(CoreModel):
    endpoint_id: UUID
    reason: str = "admin_force_release"


class ReconcileDirectEndpointRequest(CoreModel):
    endpoint_id: Optional[UUID] = None


class DirectEndpointHealthRequest(CoreModel):
    endpoint_id: UUID


class DirectEndpointHealthHistoryRequest(CoreModel):
    endpoint_id: UUID
    limit: Annotated[int, Field(ge=1, le=1000)] = 100


class DirectEndpointHealthCurrent(CoreModel):
    endpoint_id: UUID
    check_type: str
    status: str
    consecutive_failures: int
    last_http_status: Optional[int] = None
    last_latency_ms: Optional[int] = None
    last_checked_at: Optional[datetime] = None
    last_healthy_at: Optional[datetime] = None


class DirectEndpointHealthHistoryEntry(CoreModel):
    id: int
    endpoint_id: UUID
    generation: int
    checked_at: datetime
    check_type: str
    status: str
    http_status: Optional[int] = None
    latency_ms: Optional[int] = None
    error_code: Optional[str] = None
    error_message: Optional[str] = None


class TransferDirectEndpointRequest(CoreModel):
    endpoint_id: UUID
    expected_generation: int
    new_machine_id: str
    new_origin_ip: str
    new_private_http_target: str


class HostAgentUpsertRouteRequest(CoreModel):
    hostname: str
    private_target: str
    generation: int
    route_revision: int
    tls_cert_path: str = "/etc/caddy/certs/origin.pem"
    tls_key_path: str = "/etc/caddy/certs/origin.key"


class HostAgentRemoveRouteRequest(CoreModel):
    hostname: str
    generation: int
    route_revision: int


class HostAgentAck(CoreModel):
    ok: bool
    hostname: str
    generation: int
    route_revision: int
    message: Optional[str] = None
    agent_boot_id: Optional[str] = None
