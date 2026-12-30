from typing import Optional
from unittest.mock import Mock, patch

import pytest

from dstack._internal.proxy.gateway.services import nginx
from dstack._internal.proxy.gateway.services.nginx import (
    Nginx,
    get_nginx_worker_pids,
    wait_for_nginx_workers_to_stop_accepting,
)
from dstack._internal.proxy.lib.errors import UnexpectedProxyError


class TestNginxReload:
    def test_waits_for_workers_from_before_reload(self):
        calls = []

        def reload_command(*args, **kwargs) -> Mock:
            calls.append("reload")
            return Mock(returncode=0)

        with (
            patch.object(
                nginx, "get_nginx_worker_pids", side_effect=lambda: calls.append("pids") or {1, 2}
            ),
            patch.object(nginx.subprocess, "run", side_effect=reload_command),
            patch.object(
                nginx,
                "wait_for_nginx_workers_to_stop_accepting",
                side_effect=lambda pids: calls.append(("wait", pids)),
            ),
        ):
            Nginx.reload()

        # The workers serving requests with the configuration being replaced
        assert calls == ["pids", "reload", ("wait", {1, 2})]

    def test_does_not_wait_if_reload_fails(self):
        with (
            patch.object(nginx, "get_nginx_worker_pids", return_value={1}),
            patch.object(nginx.subprocess, "run", return_value=Mock(returncode=1)),
            patch.object(nginx, "wait_for_nginx_workers_to_stop_accepting") as wait,
        ):
            with pytest.raises(UnexpectedProxyError, match="Failed to reload nginx"):
                Nginx.reload()

        wait.assert_not_called()


class TestGetNginxWorkerPids:
    def test_returns_workers_accepting_requests(self):
        # Command lines as psutil returns them for the titles nginx sets
        processes = [
            _process(100, ["nginx:", "master", "process", "/usr/sbin/nginx", "-g", "daemon on;"]),
            _process(101, ["nginx: worker process", "", "", ""]),
            _process(102, ["nginx: worker process is shutting down", "", ""]),
            _process(103, ["nginx: cache manager process", "", ""]),
            # A title that fills the arguments, with no null bytes to split it on
            _process(104, ["nginx:", "worker", "process"]),
            _process(105, ["/usr/bin/python3", "-m", "nginx: worker process"]),
            # The command line of a process of another user may not be readable
            _process(106, None),
        ]
        with patch.object(nginx.psutil, "process_iter", return_value=processes) as process_iter:
            assert get_nginx_worker_pids() == {101, 104}

        process_iter.assert_called_once_with(["cmdline"])


class TestWaitForNginxWorkersToStopAccepting:
    def test_returns_once_workers_exit_or_shut_down(self):
        # The new workers are started before the old ones are told to shut down
        with patch.object(
            nginx, "get_nginx_worker_pids", side_effect=[{1, 2}, {1, 2, 3, 4}, {2, 3, 4}, {3, 4}]
        ) as get_pids:
            wait_for_nginx_workers_to_stop_accepting({1, 2}, poll_interval=0)

        assert get_pids.call_count == 4

    def test_returns_right_away_without_workers(self):
        with patch.object(nginx, "get_nginx_worker_pids") as get_pids:
            wait_for_nginx_workers_to_stop_accepting(set(), poll_interval=0)

        get_pids.assert_not_called()

    def test_raises_if_workers_keep_accepting(self):
        # nginx keeps the current configuration if the new one is invalid
        with patch.object(nginx, "get_nginx_worker_pids", return_value={1, 2}):
            with pytest.raises(UnexpectedProxyError, match="did not apply"):
                wait_for_nginx_workers_to_stop_accepting({1, 2}, timeout=0, poll_interval=0)


def _process(pid: int, cmdline: Optional[list[str]]) -> Mock:
    return Mock(pid=pid, info={"cmdline": cmdline})
