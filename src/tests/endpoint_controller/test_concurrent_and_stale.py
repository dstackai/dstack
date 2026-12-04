"""Concurrent allocation fencing + stale generation replay (P0 hardening)."""

import threading
import uuid

import pytest

from dstack._internal.core.models.endpoints import (
    EndpointTarget,
    GatewayEndpointRouteUpsert,
)
from dstack._internal.server.services.endpoints import metrics
from dstack._internal.server.services.endpoints.gateway import (
    EndpointRouteTable,
    StaleRouteError,
)


def test_concurrent_upserts_last_writer_with_higher_revision_wins():
    table = EndpointRouteTable()
    eid = uuid.uuid4()
    errors = []

    def worker(rev: int):
        try:
            table.upsert(
                GatewayEndpointRouteUpsert(
                    endpoint_id=eid,
                    hostname="ep.example.com",
                    generation=1,
                    route_revision=rev,
                    target=EndpointTarget(run_id=uuid.uuid4(), port=80),
                )
            )
        except StaleRouteError as e:
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(r,)) for r in (1, 2, 3, 2, 1)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert table.routes[str(eid)].route_revision == 3
    # Lower revisions that raced after 3 may have been rejected
    assert all(isinstance(e, StaleRouteError) for e in errors)


def test_stale_generation_replay_rejected_after_new_owner():
    table = EndpointRouteTable()
    eid = uuid.uuid4()
    table.upsert(
        GatewayEndpointRouteUpsert(
            endpoint_id=eid,
            hostname="ep.example.com",
            generation=10,
            route_revision=1,
            target=EndpointTarget(run_id=uuid.uuid4(), port=80),
        )
    )
    # Old owner tries to reinstall gen=9
    with pytest.raises(StaleRouteError):
        table.upsert(
            GatewayEndpointRouteUpsert(
                endpoint_id=eid,
                hostname="ep.example.com",
                generation=9,
                route_revision=99,
                target=EndpointTarget(run_id=uuid.uuid4(), port=80),
            )
        )


def test_gateway_failure_fencing_via_tombstone():
    """Replica removed from LB: tombstone prevents resurrection from delayed ACK."""
    table = EndpointRouteTable()
    eid = uuid.uuid4()
    table.upsert(
        GatewayEndpointRouteUpsert(
            endpoint_id=eid,
            hostname="ep.example.com",
            generation=2,
            route_revision=1,
            target=EndpointTarget(run_id=uuid.uuid4(), port=80),
        )
    )
    from dstack._internal.core.models.endpoints import GatewayEndpointRouteRemove

    table.remove(
        GatewayEndpointRouteRemove(
            endpoint_id=eid,
            hostname="ep.example.com",
            generation=2,
            route_revision=1,
        )
    )
    metrics.reset_for_tests()
    with pytest.raises(StaleRouteError):
        table.upsert(
            GatewayEndpointRouteUpsert(
                endpoint_id=eid,
                hostname="ep.example.com",
                generation=2,
                route_revision=1,
                target=EndpointTarget(run_id=uuid.uuid4(), port=80),
            )
        )
    assert metrics.snapshot().get("endpoint_route_stale_rejected", 0) >= 1
