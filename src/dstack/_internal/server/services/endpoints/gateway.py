"""Per-endpoint gateway route upsert/remove with generation fencing."""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass, field
from typing import Dict, Optional, Tuple

from dstack._internal.core.models.endpoints import (
    EndpointDesiredAction,
    GatewayEndpointRouteRemove,
    GatewayEndpointRouteUpsert,
)
from dstack._internal.server.models import EndpointSlotModel
from dstack._internal.server.services.endpoints import metrics
from dstack._internal.server.services.endpoints.lifecycle import get_desired_target
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)


@dataclass
class EndpointRouteTombstone:
    generation: int
    route_revision: int


@dataclass
class EndpointRouteTable:
    """In-memory fencing table used by gateway process + unit tests."""

    routes: Dict[str, GatewayEndpointRouteUpsert] = field(default_factory=dict)
    tombstones: Dict[str, EndpointRouteTombstone] = field(default_factory=dict)
    active_connections: Dict[str, int] = field(default_factory=dict)

    def upsert(self, route: GatewayEndpointRouteUpsert) -> str:
        key = str(route.endpoint_id)
        tomb = self.tombstones.get(key)
        if tomb is not None:
            if (route.generation, route.route_revision) <= (
                tomb.generation,
                tomb.route_revision,
            ):
                metrics.incr("endpoint_route_stale_rejected")
                raise StaleRouteError(
                    f"route {key} gen={route.generation}/{route.route_revision} "
                    f"is behind tombstone {tomb.generation}/{tomb.route_revision}"
                )
        existing = self.routes.get(key)
        if existing is not None:
            if (route.generation, route.route_revision) < (
                existing.generation,
                existing.route_revision,
            ):
                metrics.incr("endpoint_route_stale_rejected")
                raise StaleRouteError("stale upsert rejected")
        self.routes[key] = route
        self.tombstones.pop(key, None)
        metrics.incr("endpoint_route_upsert")
        return route_hash(route)

    def remove(self, route: GatewayEndpointRouteRemove) -> None:
        key = str(route.endpoint_id)
        existing = self.routes.get(key)
        if existing is not None and (route.generation, route.route_revision) < (
            existing.generation,
            existing.route_revision,
        ):
            metrics.incr("endpoint_route_stale_rejected")
            raise StaleRouteError("stale remove rejected")
        self.routes.pop(key, None)
        self.tombstones[key] = EndpointRouteTombstone(
            generation=route.generation,
            route_revision=route.route_revision,
        )
        self.active_connections.pop(key, None)
        metrics.incr("endpoint_route_remove")

    def connection_count(self, endpoint_id: uuid.UUID) -> int:
        return self.active_connections.get(str(endpoint_id), 0)

    def set_connections(self, endpoint_id: uuid.UUID, count: int) -> None:
        self.active_connections[str(endpoint_id)] = max(0, count)


class StaleRouteError(Exception):
    pass


_GLOBAL_ROUTE_TABLE = EndpointRouteTable()


def get_route_table() -> EndpointRouteTable:
    return _GLOBAL_ROUTE_TABLE


def reset_route_table_for_tests() -> None:
    global _GLOBAL_ROUTE_TABLE
    _GLOBAL_ROUTE_TABLE = EndpointRouteTable()


def route_hash(route: GatewayEndpointRouteUpsert) -> str:
    payload = route.model_dump_json()
    return hashlib.sha256(payload.encode()).hexdigest()[:32]


def build_upsert_from_slot(slot: EndpointSlotModel) -> Optional[GatewayEndpointRouteUpsert]:
    target = get_desired_target(slot)
    if target is None:
        return None
    return GatewayEndpointRouteUpsert(
        endpoint_id=slot.id,
        hostname=slot.hostname,
        generation=slot.generation,
        route_revision=slot.route_revision,
        target=target,
        auth={"auth_epoch": slot.auth_epoch},
    )


def build_remove_from_slot(slot: EndpointSlotModel) -> GatewayEndpointRouteRemove:
    return GatewayEndpointRouteRemove(
        endpoint_id=slot.id,
        hostname=slot.hostname,
        generation=slot.generation,
        route_revision=slot.route_revision,
    )


def apply_desired_locally(slot: EndpointSlotModel) -> Tuple[str, Optional[str]]:
    """
    Apply slot desired_action against the in-process route table.
    Returns (status, route_hash_or_none).
    """
    table = get_route_table()
    action = slot.desired_action
    if action == EndpointDesiredAction.UPSERT.value:
        route = build_upsert_from_slot(slot)
        if route is None:
            return ("error", None)
        h = table.upsert(route)
        return ("installed", h)
    if action in (
        EndpointDesiredAction.REMOVE.value,
        EndpointDesiredAction.DRAIN.value,
    ):
        # Drain keeps route but we track conns; remove uninstalls.
        if action == EndpointDesiredAction.REMOVE.value:
            table.remove(build_remove_from_slot(slot))
            return ("removed", None)
        return ("draining", None)
    return ("noop", None)


async def push_endpoint_route_to_client(client, project_name: str, slot: EndpointSlotModel) -> dict:
    """
    Call gateway HTTP API when client supports endpoint routes.
    Falls back to local fencing table for servers without gateway extension yet.
    """
    action = slot.desired_action
    if hasattr(client, "upsert_endpoint_route") and action == EndpointDesiredAction.UPSERT.value:
        route = build_upsert_from_slot(slot)
        if route is None:
            return {"status": "error"}
        await client.upsert_endpoint_route(project_name, route)
        return {"status": "installed", "route_hash": route_hash(route)}
    if hasattr(client, "remove_endpoint_route") and action == EndpointDesiredAction.REMOVE.value:
        await client.remove_endpoint_route(project_name, build_remove_from_slot(slot))
        return {"status": "removed"}
    # Local / unit-test path
    status, h = apply_desired_locally(slot)
    return {"status": status, "route_hash": h}
