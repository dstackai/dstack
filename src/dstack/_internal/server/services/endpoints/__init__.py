"""Endpoint Controller — per-container static HTTPS URL lifecycle."""

from dstack._internal.server.services.endpoints.allocation import (
    allocate_endpoint,
    create_endpoint_slot,
)
from dstack._internal.server.services.endpoints.lifecycle import (
    bind_endpoint,
    force_release_endpoint,
    recover_endpoint_route,
    release_endpoint,
    serialize_endpoint,
)
from dstack._internal.server.services.endpoints.reconciliation import (
    process_endpoint_quarantines,
    reconcile_endpoint_routes,
)

__all__ = [
    "allocate_endpoint",
    "bind_endpoint",
    "create_endpoint_slot",
    "force_release_endpoint",
    "process_endpoint_quarantines",
    "reconcile_endpoint_routes",
    "recover_endpoint_route",
    "release_endpoint",
    "serialize_endpoint",
]
