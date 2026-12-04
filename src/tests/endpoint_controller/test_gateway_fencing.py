"""Generation / route_revision fencing + tombstone tests (P0)."""

import uuid

import pytest

from dstack._internal.core.models.endpoints import (
    EndpointTarget,
    GatewayEndpointRouteRemove,
    GatewayEndpointRouteUpsert,
)
from dstack._internal.server.services.endpoints.gateway import (
    EndpointRouteTable,
    StaleRouteError,
    reset_route_table_for_tests,
)


def _upsert(table: EndpointRouteTable, gen: int, rev: int, endpoint_id=None):
    eid = endpoint_id or uuid.uuid4()
    return table.upsert(
        GatewayEndpointRouteUpsert(
            endpoint_id=eid,
            hostname="ep-test.example.com",
            generation=gen,
            route_revision=rev,
            target=EndpointTarget(run_id=uuid.uuid4(), port=8000),
        )
    )


def _remove(table: EndpointRouteTable, eid, gen: int, rev: int):
    table.remove(
        GatewayEndpointRouteRemove(
            endpoint_id=eid,
            hostname="ep-test.example.com",
            generation=gen,
            route_revision=rev,
        )
    )


def test_upsert_advances_revision():
    reset_route_table_for_tests()
    table = EndpointRouteTable()
    eid = uuid.uuid4()
    _upsert(table, 1, 1, eid)
    _upsert(table, 1, 2, eid)
    assert table.routes[str(eid)].route_revision == 2


def test_stale_upsert_rejected():
    table = EndpointRouteTable()
    eid = uuid.uuid4()
    _upsert(table, 2, 1, eid)
    with pytest.raises(StaleRouteError):
        _upsert(table, 1, 9, eid)


def test_tombstone_blocks_delayed_install():
    table = EndpointRouteTable()
    eid = uuid.uuid4()
    _upsert(table, 3, 1, eid)
    _remove(table, eid, 3, 1)
    with pytest.raises(StaleRouteError):
        _upsert(table, 3, 1, eid)
    # Newer generation after remove is allowed
    _upsert(table, 4, 1, eid)
    assert str(eid) in table.routes


def test_stale_remove_rejected():
    table = EndpointRouteTable()
    eid = uuid.uuid4()
    _upsert(table, 5, 2, eid)
    with pytest.raises(StaleRouteError):
        _remove(table, eid, 5, 1)
