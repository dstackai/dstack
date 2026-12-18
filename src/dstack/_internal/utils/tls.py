import functools
import os
import platform
import re
import ssl

import certifi
import httpx2

from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)


def get_default_ssl_context() -> ssl.SSLContext:
    """
    Returns a new SSL context to verify HTTPS servers with. It is the httpx2 default
    (`SSL_CERT_FILE` / `SSL_CERT_DIR` if set, the OS verifier on macOS and Windows,
    the system CA certificates elsewhere), except on systems without CA certificates,
    such as containers from images without `ca-certificates`, where it trusts the certifi bundle.

    Give each client its own context: httpx2 modifies the context on every connection
    (it sets the ALPN protocols from the client's HTTP/2 settings).
    """
    if _should_use_certifi():
        return ssl.create_default_context(cafile=certifi.where())
    return httpx2.create_ssl_context()


@functools.cache
def _should_use_certifi() -> bool:
    if (
        # httpx2 uses the OS verifier on these, which always has a store.
        platform.system() in ("Windows", "Darwin")
        or os.environ.get("SSL_CERT_FILE")
        or os.environ.get("SSL_CERT_DIR")
        or _has_ca_certificates(httpx2.create_ssl_context())
    ):
        return False
    logger.warning(
        "No system CA certificates found, using the certifi bundle."
        " Install the ca-certificates package or set SSL_CERT_FILE=$(python -m certifi)."
    )
    return True


def _has_ca_certificates(ctx: ssl.SSLContext) -> bool:
    # Relies on httpx2 loading the CA file when it creates the context, so that the count
    # reflects the system store it found. This holds for the stdlib `SSLContext` that httpx2
    # builds outside macOS and Windows; it would not if loading were deferred to the first
    # handshake.
    if ctx.cert_store_stats()["x509_ca"] > 0:
        return True
    # Certificates from a CA directory are loaded on demand, so they are not counted above.
    # E.g. uv-managed Python looks for /etc/ssl/cert.pem and /etc/ssl/certs, and Debian and
    # Ubuntu provide only the latter.
    return _has_hashed_certificates(ssl.get_default_verify_paths().openssl_capath)


def _has_hashed_certificates(capath: str) -> bool:
    if not os.path.isdir(capath):
        return False
    return any(re.fullmatch(r"[0-9a-fA-F]{8}\.\d+", name) for name in os.listdir(capath))
