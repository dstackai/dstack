"""Endpoint Controller public models (per-container static URLs)."""

from datetime import datetime
from enum import Enum
from typing import Annotated, Any, Dict, List, Literal, Optional
from uuid import UUID

from pydantic import Field

from dstack._internal.core.models.common import CoreModel


class EndpointState(str, Enum):
    AVAILABLE = "available"
    RESERVED = "reserved"
    BINDING = "binding"
    ACTIVE = "active"
    RECOVERING = "recovering"
    DRAINING = "draining"
    RELEASING = "releasing"
    QUARANTINED = "quarantined"
    ERROR = "error"


class EndpointDesiredAction(str, Enum):
    UPSERT = "upsert"
    DRAIN = "drain"
    REMOVE = "remove"


class EndpointMode(str, Enum):
    PER_REPLICA = "per-replica"
    SERVICE = "service"


class EndpointAuthMode(str, Enum):
    NONE = "none"
    ENDPOINT_JWT = "endpoint-jwt"
    DSTACK = "dstack"


class EndpointConfig(CoreModel):
    """Optional `endpoints:` block on service configurations."""

    enabled: Annotated[bool, Field(description="Enable per-container endpoint management")] = False
    mode: Annotated[
        EndpointMode,
        Field(description="per-replica assigns one hostname per replica; service shares one"),
    ] = EndpointMode.PER_REPLICA
    pool: Annotated[str, Field(description="Endpoint allocation pool name")] = "default"
    reuse_scope: Annotated[str, Field(description="Ownership reuse boundary")] = "project"
    auth: Annotated[EndpointAuthMode, Field(description="Endpoint auth mode")] = (
        EndpointAuthMode.ENDPOINT_JWT
    )
    preserve_on_restart: Annotated[
        bool, Field(description="Keep ownership across recoverable container restarts")
    ] = True
    recovery_grace_seconds: Annotated[
        Optional[int], Field(description="Seconds to wait for replacement target")
    ] = None
    quarantine_seconds: Annotated[
        Optional[int], Field(description="Minimum delay before hostname reuse")
    ] = None
    requested_label: Annotated[
        Optional[str],
        Field(description="Optional friendly hostname label (without domain)"),
    ] = None


class EndpointOwner(CoreModel):
    run_id: UUID
    job_id: Optional[UUID] = None
    replica_group: Optional[int] = None
    replica_index: Optional[int] = None


class EndpointTarget(CoreModel):
    run_id: UUID
    job_id: Optional[UUID] = None
    replica_index: Optional[int] = None
    transport_id: Optional[str] = None
    port: int = 80
    hostname: Optional[str] = None


class Endpoint(CoreModel):
    id: UUID
    project_name: str
    hostname: str
    url: str
    state: EndpointState
    generation: int
    route_revision: int
    auth_epoch: int
    pool: str
    gateway_id: Optional[UUID] = None
    owner_session_id: Optional[UUID] = None
    owner_run_id: Optional[UUID] = None
    owner_job_id: Optional[UUID] = None
    replica_group: Optional[int] = None
    replica_index: Optional[int] = None
    desired_target: Optional[Dict[str, Any]] = None
    desired_action: EndpointDesiredAction = EndpointDesiredAction.REMOVE
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class AllocateEndpointRequest(CoreModel):
    gateway: Optional[str] = None
    pool: str = "default"
    requested_label: Optional[str] = None
    reuse_scope: str = "project"


class BindEndpointRequest(CoreModel):
    endpoint_id: UUID
    expected_generation: int
    deployment_session_id: UUID
    owner: EndpointOwner


class GetEndpointRequest(CoreModel):
    endpoint_id: Optional[UUID] = None
    hostname: Optional[str] = None


class ListEndpointsRequest(CoreModel):
    state: Optional[EndpointState] = None
    limit: int = 100


class ReleaseEndpointRequest(CoreModel):
    endpoint_id: UUID
    expected_generation: int
    deployment_session_id: Optional[UUID] = None
    reason: str = "session_completed"


class ReconcileEndpointRequest(CoreModel):
    endpoint_id: Optional[UUID] = None


class ForceReleaseEndpointRequest(CoreModel):
    endpoint_id: UUID
    reason: str = "admin_force_release"


class GatewayEndpointRouteUpsert(CoreModel):
    operation: Literal["upsert_endpoint_route"] = "upsert_endpoint_route"
    endpoint_id: UUID
    hostname: str
    generation: int
    route_revision: int
    target: EndpointTarget
    auth: Dict[str, Any] = Field(default_factory=dict)


class GatewayEndpointRouteRemove(CoreModel):
    operation: Literal["remove_endpoint_route"] = "remove_endpoint_route"
    endpoint_id: UUID
    hostname: str
    generation: int
    route_revision: int


class GatewayEndpointRouteAck(CoreModel):
    endpoint_id: UUID
    gateway_replica_id: UUID
    gateway_boot_id: UUID
    generation: int
    route_revision: int
    status: str
    route_hash: Optional[str] = None
    active_connections: int = 0
