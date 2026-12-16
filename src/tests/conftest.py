import inspect
import os
import subprocess
from collections.abc import Generator
from functools import cache
from typing import Optional

import pytest

from dstack._internal.server.testing.conf import (  # noqa: F401
    postgres_container,
    postgres_db,
    session,
    sqlite_db,
    test_db,
)
from dstack._internal.settings import FeatureFlags
from dstack._internal.utils import crypto
from dstack._internal.utils import ssh as ssh_utils
from tests.http_mock import HTTPMock


def pytest_configure(config):
    config.addinivalue_line("markers", "ui: mark test as testing UI to run only with --runui")
    config.addinivalue_line(
        "markers", "postgres: mark test as testing Postgres to run only with --runpostgres"
    )
    config.addinivalue_line(
        "markers", "docker: mark test as requiring Docker to run only with --rundocker"
    )
    config.addinivalue_line(
        "markers", "windows: mark test to be run on Windows in addition to POSIX"
    )
    config.addinivalue_line("markers", "windows_only: mark test to be run on Windows only")
    if config.getoption("--runall"):
        config.option.runui = True
        config.option.runpostgres = True
        config.option.rundocker = True


def pytest_addoption(parser):
    parser.addoption("--runui", action="store_true", default=False, help="Run UI tests")
    parser.addoption(
        "--runpostgres", action="store_true", default=False, help="Run tests with PostgreSQL"
    )
    parser.addoption(
        "--rundocker", action="store_true", default=False, help="Run tests requiring Docker"
    )
    parser.addoption(
        "--runall", action="store_true", default=False, help="Run all of the opt-in tests above"
    )


def pytest_collection_modifyitems(config, items):
    skip_ui = pytest.mark.skip(reason="need --runui option to run")
    skip_postgres = pytest.mark.skip(reason="need --runpostgres option to run")
    skip_docker = pytest.mark.skip(reason="need --rundocker option to run")
    is_windows = os.name == "nt"
    skip_posix = pytest.mark.skip(reason="requires POSIX")
    skip_windows = pytest.mark.skip(reason="requires Windows")
    for item in items:
        if not config.getoption("--runui") and "ui" in item.keywords:
            item.add_marker(skip_ui)
        if not config.getoption("--runpostgres") and "postgres" in item.keywords:
            item.add_marker(skip_postgres)
        if not config.getoption("--rundocker") and "docker" in item.keywords:
            item.add_marker(skip_docker)
        for_windows_only = "windows_only" in item.keywords
        for_windows = for_windows_only or "windows" in item.keywords
        if for_windows_only and not is_windows:
            item.add_marker(skip_windows)
        if not for_windows and is_windows:
            item.add_marker(skip_posix)


@pytest.fixture(scope="session", autouse=True)
def reuse_one_rsa_key_pair():
    """
    Hands the same RSA key pair to every caller for the whole test session.

    Generating a 2048-bit key takes ~80ms and the server generates one per user, project,
    gateway, and job. A test that needs two different keys has to generate its own.
    """
    private_bytes, public_bytes = crypto.generate_rsa_key_pair_bytes()
    public_key = public_bytes.rsplit(b" ", 1)[0]  # drop the comment, callers pass their own

    def generate_rsa_key_pair_bytes(comment: str = "dstack") -> tuple[bytes, bytes]:
        return private_bytes, public_key + f" {comment}\n".encode()

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(crypto, "generate_rsa_key_pair_bytes", generate_rsa_key_pair_bytes)
        yield


@pytest.fixture(scope="session", autouse=True)
def cache_parsed_ssh_keys():
    """
    Parses each SSH key once per session instead of once per call.

    Parsing an RSA key costs ~190ms because paramiko validates it, and fleet spec
    validation parses the same handful of test keys over and over.
    """
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(ssh_utils, "pkey_from_str", cache(ssh_utils.pkey_from_str))
        yield


@pytest.fixture(scope="session", autouse=True)
def disable_feature_flags():
    """
    Disables all feature flags once per test session.

    If you need to test a feature flag, monkeypatch `FeatureFlags` class on a per-test basis.
    """
    for name, value in inspect.getmembers(FeatureFlags):
        if not name.startswith("_") and name.isupper():
            if not isinstance(value, bool):
                raise RuntimeError(f"FeatureFlags.{name}: only bool values are supported")
            setattr(FeatureFlags, name, False)


@pytest.fixture(autouse=True)
def forbid_ssh_to_remote_hosts(monkeypatch: pytest.MonkeyPatch) -> Generator[None, None, None]:
    """
    Fails a test that runs `ssh` against a non-local host.

    `--disable-socket` only blocks sockets of the test process. An `ssh` subprocess opens its
    own, so a missing stub would contact a real host and wait for the connect timeout.
    """
    hosts: list[str] = []
    popen_init = subprocess.Popen.__init__

    def guarded_popen_init(self, args, *other_args, **kwargs):
        host = _get_remote_ssh_host(args)
        if host is not None:
            hosts.append(host)
            raise OSError(f"Running ssh against {host} is not allowed in tests")
        popen_init(self, args, *other_args, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "__init__", guarded_popen_init)
    yield
    if hosts:
        pytest.fail(f"The test ran ssh against {', '.join(hosts)}; stub the SSH connection")


_SSH_OPTIONS_WITH_VALUE = frozenset("BbcDEeFIiJLlmOoPpQRSWw")
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _get_remote_ssh_host(args) -> Optional[str]:
    if isinstance(args, (str, bytes, os.PathLike)):
        return None
    args = [os.fsdecode(arg) for arg in args]
    if not args or os.path.basename(args[0]) not in ("ssh", "ssh.exe"):
        return None
    options = iter(args[1:])
    for arg in options:
        if arg in ("-V", "-O"):
            # Prints the version or talks to a local control socket
            return None
        if arg.startswith("-"):
            if len(arg) == 2 and arg[1] in _SSH_OPTIONS_WITH_VALUE:
                next(options, None)
            continue
        host = arg.rsplit("@", 1)[-1]
        return None if host in _LOCAL_HOSTS else host
    return None


@pytest.fixture
def http_mock(monkeypatch: pytest.MonkeyPatch) -> HTTPMock:
    """Mocks the responses of httpx2 clients. See `HTTPMock`."""
    mock = HTTPMock()
    mock.install(monkeypatch)
    return mock
