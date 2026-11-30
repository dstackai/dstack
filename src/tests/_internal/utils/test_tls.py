import logging
import ssl
import sys
from pathlib import Path

import certifi
import pytest

from dstack._internal.utils import tls
from dstack._internal.utils.tls import get_default_ssl_context


class TestGetDefaultSSLContext:
    @pytest.fixture(autouse=True)
    def clear_cache(self):
        tls._should_use_certifi.cache_clear()
        yield
        tls._should_use_certifi.cache_clear()

    @pytest.fixture(autouse=True)
    def linux(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(tls.platform, "system", lambda: "Linux")
        monkeypatch.delenv("SSL_CERT_FILE", raising=False)
        monkeypatch.delenv("SSL_CERT_DIR", raising=False)

    @pytest.fixture
    def empty_context(self, monkeypatch: pytest.MonkeyPatch) -> ssl.SSLContext:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        monkeypatch.setattr(tls.httpx2, "create_ssl_context", lambda: ctx)
        return ctx

    @pytest.mark.parametrize("system", ["Linux", "FreeBSD"])
    def test_falls_back_to_certifi_without_system_store(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        empty_context: ssl.SSLContext,
        caplog: pytest.LogCaptureFixture,
        system: str,
    ):
        monkeypatch.setattr(tls.platform, "system", lambda: system)
        caplog.set_level(logging.WARNING)
        self._set_openssl_capath(monkeypatch, tmp_path / "missing")
        ctx = get_default_ssl_context()
        assert ctx is not empty_context
        assert ctx.verify_mode == ssl.CERT_REQUIRED
        assert ctx.check_hostname
        assert ctx.cert_store_stats()["x509_ca"] > 0
        assert "using the certifi bundle" in caplog.text

    def test_keeps_system_store_loaded_from_file(self, monkeypatch: pytest.MonkeyPatch):
        system_ctx = ssl.create_default_context(cafile=certifi.where())
        monkeypatch.setattr(tls.httpx2, "create_ssl_context", lambda: system_ctx)
        assert get_default_ssl_context() is system_ctx

    def test_keeps_system_store_loaded_from_directory(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, empty_context: ssl.SSLContext
    ):
        (tmp_path / "1a2b3c4d.0").touch()
        self._set_openssl_capath(monkeypatch, tmp_path)
        assert get_default_ssl_context() is empty_context

    def test_ignores_directory_without_hashed_certificates(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, empty_context: ssl.SSLContext
    ):
        (tmp_path / "ca-bundle.crt").touch()
        self._set_openssl_capath(monkeypatch, tmp_path)
        assert get_default_ssl_context() is not empty_context

    @pytest.mark.parametrize("env_var", ["SSL_CERT_FILE", "SSL_CERT_DIR"])
    def test_does_not_fall_back_with_explicit_store(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        empty_context: ssl.SSLContext,
        env_var: str,
    ):
        monkeypatch.setenv(env_var, str(tmp_path / "custom"))
        self._set_openssl_capath(monkeypatch, tmp_path / "missing")
        assert get_default_ssl_context() is empty_context

    @pytest.mark.parametrize("system", ["Darwin", "Windows"])
    def test_does_not_fall_back_on_macos_and_windows(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        empty_context: ssl.SSLContext,
        system: str,
    ):
        monkeypatch.setattr(tls.platform, "system", lambda: system)
        self._set_openssl_capath(monkeypatch, tmp_path / "missing")
        assert get_default_ssl_context() is empty_context

    @pytest.mark.parametrize("has_system_store", [True, False])
    def test_returns_new_context_on_each_call(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, has_system_store: bool
    ):
        monkeypatch.setattr(
            tls.httpx2, "create_ssl_context", lambda: ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        )
        if has_system_store:
            (tmp_path / "1a2b3c4d.0").touch()
        self._set_openssl_capath(monkeypatch, tmp_path)
        assert get_default_ssl_context() is not get_default_ssl_context()

    @pytest.mark.skipif(sys.platform != "linux", reason="httpx2 builds a stdlib context on Linux")
    def test_keeps_system_store_of_real_httpx2_context(self):
        # Assumes a host with system CA certificates, as CI runners have. Fails if httpx2 stops
        # loading them when it creates the context, which the detection relies on.
        assert not tls._should_use_certifi()

    @staticmethod
    def _set_openssl_capath(monkeypatch: pytest.MonkeyPatch, capath: Path) -> None:
        paths = ssl.DefaultVerifyPaths("", "", "SSL_CERT_FILE", "", "SSL_CERT_DIR", str(capath))
        monkeypatch.setattr(tls.ssl, "get_default_verify_paths", lambda: paths)
