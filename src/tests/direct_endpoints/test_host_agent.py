"""Host agent route state + fencing unit tests."""

import json
from pathlib import Path

import pytest

from dstack._internal.host_agent.route_manager import CaddyRouteManager
from dstack._internal.host_agent.state import RouteStateStore, StaleRouteError


def test_upsert_and_persist(tmp_path: Path):
    store = RouteStateStore(tmp_path / "state")
    entry = store.upsert(
        "ep-a.winsli.com",
        private_target="127.0.0.1:8080",
        generation=1,
        route_revision=1,
    )
    assert entry["hostname"] == "ep-a.winsli.com"
    reloaded = RouteStateStore(tmp_path / "state")
    assert "ep-a.winsli.com" in reloaded.list_routes()


def test_stale_generation_rejected(tmp_path: Path):
    store = RouteStateStore(tmp_path / "state")
    store.upsert("ep-a.winsli.com", private_target="127.0.0.1:1", generation=2, route_revision=1)
    with pytest.raises(StaleRouteError):
        store.upsert(
            "ep-a.winsli.com", private_target="127.0.0.1:2", generation=1, route_revision=99
        )


def test_caddy_snippet_written_without_binary(tmp_path: Path):
    store = RouteStateStore(tmp_path / "state")
    caddy_dir = tmp_path / "caddy"
    mgr = CaddyRouteManager(store, caddy_dir=caddy_dir, caddy_bin="caddy-not-installed-xyz")
    entry = store.upsert(
        "ep-b.winsli.com",
        private_target="10.0.0.5:9000",
        generation=1,
        route_revision=0,
    )
    mgr.upsert(entry)
    snippet = (caddy_dir / "endpoints" / "ep-b.winsli.com.caddy").read_text()
    assert "ep-b.winsli.com" in snippet
    assert "reverse_proxy http://10.0.0.5:9000" in snippet
    assert "admin" in (caddy_dir / "Caddyfile").read_text()


def test_remove_and_reapply(tmp_path: Path):
    store = RouteStateStore(tmp_path / "state")
    store.upsert("ep-c.winsli.com", private_target="127.0.0.1:1", generation=1, route_revision=0)
    store.remove("ep-c.winsli.com", generation=1, route_revision=0)
    assert store.list_routes() == {}
