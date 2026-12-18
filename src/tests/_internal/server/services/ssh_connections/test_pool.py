import threading
from pathlib import Path
from typing import Optional
from unittest.mock import Mock, patch

import pytest

from dstack._internal.core.errors import SSHError
from dstack._internal.core.models.instances import SSHConnectionParams
from dstack._internal.server.services.ssh_connections.pool import SSHConnectionPool
from dstack._internal.server.services.ssh_connections.spec import (
    Forward,
    SSHConnectionSpec,
    SSHHop,
)
from dstack._internal.utils.path import FileContent


def make_spec(
    hostname: str = "host",
    owner: object = "owner",
    reusable: bool = True,
    port: int = 10998,
    via: Optional[SSHConnectionSpec] = None,
    hops: tuple[SSHHop, ...] = (),
) -> SSHConnectionSpec:
    return SSHConnectionSpec(
        target=SSHConnectionParams(hostname=hostname, username="ubuntu", port=22),
        identity=FileContent("key"),
        forwards=(Forward(host="localhost", port=port),),
        owner=owner,
        reusable=reusable,
        via=via,
        hops=hops,
    )


class TestSSHConnectionSpec:
    def test_key_includes_via(self):
        parent = make_spec(hostname="vm")
        assert make_spec(hostname="localhost", via=parent).key != make_spec("localhost").key
        assert make_spec(hostname="localhost", via=parent).key.via == parent.key

    def test_via_cannot_have_hops(self):
        hop = SSHHop(SSHConnectionParams(hostname="jump", username="u", port=22), FileContent("k"))
        with pytest.raises(ValueError, match="cannot have `hops`"):
            make_spec(via=make_spec(hostname="vm"), hops=(hop,))

    def test_one_level_of_via(self):
        parent = make_spec(hostname="vm")
        with pytest.raises(ValueError, match="one level"):
            make_spec(via=make_spec(hostname="container", via=parent))

    def test_reusable_cannot_depend_on_non_reusable(self):
        with pytest.raises(ValueError, match="non-reusable"):
            make_spec(via=make_spec(hostname="vm", reusable=False))


@pytest.fixture
def conns():
    conns: list[Mock] = []

    def make_conn(
        spec: SSHConnectionSpec, conn_dir: Optional[Path] = None, via: Optional[Mock] = None
    ) -> Mock:
        conn = Mock()
        conn.spec = spec
        conn.key = spec.key
        conn.conn_dir = conn_dir
        conn.via = via
        conn.is_alive.return_value = True
        conns.append(conn)
        return conn

    with patch(
        "dstack._internal.server.services.ssh_connections.pool.SSHMasterConnection",
        side_effect=make_conn,
    ):
        yield conns


@pytest.fixture
def pool(tmp_path: Path) -> SSHConnectionPool:
    return SSHConnectionPool(base_dir=tmp_path / "conns")


class TestSSHConnectionPool:
    def test_reuses_connection_by_key(self, pool: SSHConnectionPool, conns: list[Mock]):
        with pool.connection(make_spec()) as first:
            pass
        # specs are compared by key, not by identity or secrets
        with pool.connection(make_spec()) as second:
            pass
        assert first is second
        assert len(conns) == 1
        assert conns[0].open.call_count == 1
        assert conns[0].close.call_count == 0

    def test_different_forwards_get_different_connections(
        self, pool: SSHConnectionPool, conns: list[Mock], tmp_path: Path
    ):
        with pool.connection(make_spec(port=10998)):
            pass
        with pool.connection(make_spec(port=10999)):
            pass
        assert len(conns) == 2
        assert conns[0].conn_dir != conns[1].conn_dir
        assert all(conn.conn_dir.parent == tmp_path / "conns" for conn in conns)

    def test_non_reusable_connection_is_closed_after_block(
        self, pool: SSHConnectionPool, conns: list[Mock]
    ):
        with pool.connection(make_spec(reusable=False)):
            assert conns[0].close.call_count == 0
        with pool.connection(make_spec(reusable=False)):
            pass
        assert len(conns) == 2
        assert all(conn.close.call_count == 1 for conn in conns)
        # non-reusable connections use their own tmp dirs
        assert all(conn.conn_dir is None for conn in conns)

    def test_reopens_dead_connection(self, pool: SSHConnectionPool, conns: list[Mock]):
        with pool.connection(make_spec()):
            pass
        conns[0].is_alive.return_value = False
        with pool.connection(make_spec()):
            pass
        assert len(conns) == 2
        assert conns[0].close.call_count == 1

    def test_failed_open_is_not_cached(self, pool: SSHConnectionPool, conns: list[Mock]):
        with patch(
            "dstack._internal.server.services.ssh_connections.pool.SSHMasterConnection"
        ) as conn_cls:
            conn_cls.return_value.open.side_effect = SSHError("no route")
            with pytest.raises(SSHError):
                with pool.connection(make_spec()):
                    pass
        with pool.connection(make_spec()):
            pass
        assert len(conns) == 1

    def test_invalidate(self, pool: SSHConnectionPool, conns: list[Mock]):
        with pool.connection(make_spec()) as conn:
            pool.invalidate(conn)
        assert conn.close.call_count == 1
        with pool.connection(make_spec()):
            pass
        assert len(conns) == 2

    def test_invalidate_ignores_replaced_connection(
        self, pool: SSHConnectionPool, conns: list[Mock]
    ):
        with pool.connection(make_spec()) as stale:
            pool.invalidate(stale)
        with pool.connection(make_spec()) as fresh:
            pass
        # e.g. a concurrent caller that got the stale connection reports it again
        pool.invalidate(stale)
        assert fresh.close.call_count == 0
        with pool.connection(make_spec()) as conn:
            assert conn is fresh

    def test_drop_owner(self, pool: SSHConnectionPool, conns: list[Mock]):
        with pool.connection(make_spec(hostname="a1", owner="a")):
            pass
        with pool.connection(make_spec(hostname="a2", owner="a")):
            pass
        with pool.connection(make_spec(hostname="b", owner="b")):
            pass

        pool.drop_owner("a")

        assert [conn.close.call_count for conn in conns] == [1, 1, 0]
        with pool.connection(make_spec(hostname="b", owner="b")):
            pass
        assert len(conns) == 3

    def test_close(self, pool: SSHConnectionPool, conns: list[Mock]):
        with pool.connection(make_spec(hostname="a")):
            pass
        with pool.connection(make_spec(hostname="b")):
            pass

        pool.close()

        assert all(conn.close.call_count == 1 for conn in conns)
        with pytest.raises(SSHError, match="closed"):
            with pool.connection(make_spec()):
                pass

    def test_close_tolerates_close_errors(self, pool: SSHConnectionPool, conns: list[Mock]):
        with pool.connection(make_spec(hostname="a")):
            pass
        with pool.connection(make_spec(hostname="b")):
            pass
        conns[0].close.side_effect = OSError("boom")

        pool.close()

        assert conns[1].close.call_count == 1

    def test_start_removes_leftovers(self, pool: SSHConnectionPool, tmp_path: Path):
        leftover = tmp_path / "conns" / "host:22-abc" / "control.sock"
        leftover.parent.mkdir(parents=True)
        leftover.touch()

        pool.start()

        assert not (tmp_path / "conns").exists()

    def test_drop_owner_concurrent_with_opens(self, pool: SSHConnectionPool, conns: list[Mock]):
        def open_conns(owner: str) -> None:
            for i in range(200):
                with pool.connection(make_spec(hostname=f"{owner}{i}", owner=owner)):
                    pass

        def drop_repeatedly() -> None:
            for _ in range(200):
                pool.drop_owner("a")

        threads = [
            threading.Thread(target=open_conns, args=("a",)),
            threading.Thread(target=open_conns, args=("b",)),
            threading.Thread(target=drop_repeatedly),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        pool.drop_owner("a")

        assert len(conns) == 400
        assert all(conn.close.call_count == 1 for conn in conns if conn.spec.owner == "a")
        assert all(conn.close.call_count == 0 for conn in conns if conn.spec.owner == "b")


class TestSSHConnectionPoolVia:
    @pytest.fixture
    def parent_spec(self) -> SSHConnectionSpec:
        return make_spec(hostname="vm", owner="instance")

    def child_spec(
        self, parent_spec: SSHConnectionSpec, port: int = 8000, reusable: bool = True
    ) -> SSHConnectionSpec:
        return make_spec(
            hostname="localhost", owner="job", port=port, via=parent_spec, reusable=reusable
        )

    def test_opens_parent_first_and_shares_it(
        self, pool: SSHConnectionPool, conns: list[Mock], parent_spec: SSHConnectionSpec
    ):
        with pool.connection(self.child_spec(parent_spec, port=8000)) as child1:
            pass
        with pool.connection(self.child_spec(parent_spec, port=8001)) as child2:
            pass
        with pool.connection(parent_spec) as parent:
            pass

        assert conns == [parent, child1, child2]
        assert child1.via is parent and child2.via is parent

    def test_dropping_parent_drops_children(
        self, pool: SSHConnectionPool, conns: list[Mock], parent_spec: SSHConnectionSpec
    ):
        with pool.connection(self.child_spec(parent_spec)) as child:
            pass
        parent = child.via

        # the child's owner differs from the parent's
        pool.drop_owner("instance")

        assert parent.close.call_count == 1
        assert child.close.call_count == 1
        with pool.connection(self.child_spec(parent_spec)) as new_child:
            pass
        assert new_child is not child and new_child.via is not parent

    def test_dropping_child_keeps_parent(
        self, pool: SSHConnectionPool, conns: list[Mock], parent_spec: SSHConnectionSpec
    ):
        with pool.connection(self.child_spec(parent_spec)) as child:
            pool.invalidate(child)
        parent = child.via

        assert child.close.call_count == 1
        assert parent.close.call_count == 0
        assert pool._children[parent.key] == set()

    def test_dead_parent_is_reopened_with_children(
        self, pool: SSHConnectionPool, conns: list[Mock], parent_spec: SSHConnectionSpec
    ):
        with pool.connection(self.child_spec(parent_spec)) as child:
            pass
        parent = child.via
        parent.is_alive.return_value = False

        with pool.connection(self.child_spec(parent_spec)) as new_child:
            pass

        assert parent.close.call_count == 1
        assert child.close.call_count == 1
        assert new_child is not child
        assert new_child.via is not parent

    def test_parent_dropped_while_child_opens(
        self, pool: SSHConnectionPool, conns: list[Mock], parent_spec: SSHConnectionSpec
    ):
        with pool.connection(parent_spec) as parent:
            pass
        child_spec = self.child_spec(parent_spec)

        def drop_parent_during_open(spec, conn_dir=None, via=None):
            conn = Mock()
            conn.spec = spec
            conn.key = spec.key
            conn.open.side_effect = lambda: pool.invalidate(parent)
            conns.append(conn)
            return conn

        with patch(
            "dstack._internal.server.services.ssh_connections.pool.SSHMasterConnection",
            side_effect=drop_parent_during_open,
        ):
            with pytest.raises(SSHError, match="parent SSH connection"):
                with pool.connection(child_spec):
                    pass
        child = conns[-1]
        assert child.close.call_count == 1

        with pool.connection(child_spec) as new_child:
            pass
        assert new_child is not child

    def test_non_reusable_child_through_pooled_parent(
        self, pool: SSHConnectionPool, conns: list[Mock], parent_spec: SSHConnectionSpec
    ):
        with pool.connection(self.child_spec(parent_spec, reusable=False)) as child:
            pass
        with pool.connection(parent_spec) as parent:
            pass

        assert child.via is parent
        assert child.close.call_count == 1
        assert parent.close.call_count == 0

    def test_non_reusable_child_through_non_reusable_parent(
        self, pool: SSHConnectionPool, conns: list[Mock]
    ):
        parent_spec = make_spec(hostname="vm", reusable=False)
        with pool.connection(self.child_spec(parent_spec, reusable=False)) as child:
            assert child.via.close.call_count == 0

        assert child.close.call_count == 1
        assert child.via.close.call_count == 1
