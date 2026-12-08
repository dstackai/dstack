"""HTTP control API for dstack-host-agent (127.0.0.1 only)."""

from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlparse

from dstack._internal.host_agent import __version__
from dstack._internal.host_agent.docker_inventory import is_allowed_upstream, list_containers
from dstack._internal.host_agent.route_manager import CaddyRouteManager
from dstack._internal.host_agent.state import (
    DEFAULT_LISTEN,
    DEFAULT_TOKEN,
    RouteStateStore,
    StaleRouteError,
)

logger = logging.getLogger(__name__)

_STORE: Optional[RouteStateStore] = None
_MANAGER: Optional[CaddyRouteManager] = None


def _json_response(handler: BaseHTTPRequestHandler, code: int, body: Dict[str, Any]) -> None:
    data = json.dumps(body).encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)


def _read_json(handler: BaseHTTPRequestHandler) -> Dict[str, Any]:
    length = int(handler.headers.get("Content-Length") or 0)
    if length <= 0:
        return {}
    raw = handler.rfile.read(length)
    return json.loads(raw.decode("utf-8") or "{}")


def _auth_ok(handler: BaseHTTPRequestHandler) -> bool:
    if not DEFAULT_TOKEN:
        return True
    auth = handler.headers.get("Authorization") or ""
    return auth == f"Bearer {DEFAULT_TOKEN}"


class HostAgentHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        logger.info("%s - %s", self.address_string(), fmt % args)

    def do_GET(self) -> None:  # noqa: N802
        if not _auth_ok(self):
            _json_response(self, 401, {"ok": False, "error": "unauthorized"})
            return
        path = urlparse(self.path).path
        assert _STORE is not None and _MANAGER is not None
        if path == "/v1/capabilities":
            _json_response(
                self,
                200,
                {
                    "ok": True,
                    "version": __version__,
                    "boot_id": _STORE.boot_id,
                    "features": ["http_routes", "local_health", "docker_inventory"],
                    "caddy": True,
                },
            )
            return
        if path == "/v1/heartbeat":
            _json_response(
                self,
                200,
                {"ok": True, "boot_id": _STORE.boot_id, "routes": len(_STORE.list_routes())},
            )
            return
        if path == "/v1/containers":
            _json_response(self, 200, {"ok": True, "containers": list_containers()})
            return
        if path == "/v1/routes":
            _json_response(self, 200, {"ok": True, "routes": _STORE.list_routes()})
            return
        _json_response(self, 404, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        if not _auth_ok(self):
            _json_response(self, 401, {"ok": False, "error": "unauthorized"})
            return
        path = urlparse(self.path).path
        assert _STORE is not None and _MANAGER is not None
        try:
            body = _read_json(self)
        except json.JSONDecodeError:
            _json_response(self, 400, {"ok": False, "error": "invalid json"})
            return

        if path == "/v1/routes/http/upsert":
            self._upsert(body)
            return
        if path == "/v1/routes/http/remove":
            self._remove(body)
            return
        if path == "/v1/routes/http/verify":
            hostname = body.get("hostname") or ""
            result = _MANAGER.verify(hostname)
            result["hostname"] = hostname
            result["boot_id"] = _STORE.boot_id
            _json_response(self, 200 if result.get("ok") else 404, result)
            return
        if path == "/v1/health/local":
            self._local_health(body)
            return
        _json_response(self, 404, {"ok": False, "error": "not found"})

    def _upsert(self, body: Dict[str, Any]) -> None:
        assert _STORE is not None and _MANAGER is not None
        hostname = body["hostname"]
        private_target = body["private_target"]
        generation = int(body["generation"])
        route_revision = int(body["route_revision"])
        readiness_path = body.get("readiness_path") or "/healthz"
        if not is_allowed_upstream(private_target, list_containers()):
            _json_response(
                self,
                403,
                {"ok": False, "error": "upstream not allowed", "hostname": hostname},
            )
            return
        try:
            entry = _STORE.upsert(
                hostname,
                private_target=private_target,
                generation=generation,
                route_revision=route_revision,
                readiness_path=readiness_path,
                tls_cert_path=body.get("tls_cert_path", "/etc/caddy/certs/origin.pem"),
                tls_key_path=body.get("tls_key_path", "/etc/caddy/certs/origin.key"),
            )
            _MANAGER.upsert(entry)
        except StaleRouteError as e:
            _json_response(
                self,
                409,
                {
                    "ok": False,
                    "hostname": hostname,
                    "generation": generation,
                    "route_revision": route_revision,
                    "message": str(e),
                    "agent_boot_id": _STORE.boot_id,
                },
            )
            return
        except Exception as e:
            logger.exception("upsert failed")
            _json_response(self, 500, {"ok": False, "error": str(e), "hostname": hostname})
            return
        _json_response(
            self,
            200,
            {
                "ok": True,
                "hostname": hostname,
                "generation": generation,
                "route_revision": route_revision,
                "agent_boot_id": _STORE.boot_id,
            },
        )

    def _remove(self, body: Dict[str, Any]) -> None:
        assert _STORE is not None and _MANAGER is not None
        hostname = body["hostname"]
        generation = int(body["generation"])
        route_revision = int(body["route_revision"])
        try:
            _STORE.remove(hostname, generation=generation, route_revision=route_revision)
            _MANAGER.remove(hostname)
        except StaleRouteError as e:
            _json_response(
                self,
                409,
                {
                    "ok": False,
                    "hostname": hostname,
                    "generation": generation,
                    "route_revision": route_revision,
                    "message": str(e),
                    "agent_boot_id": _STORE.boot_id,
                },
            )
            return
        except Exception as e:
            _json_response(self, 500, {"ok": False, "error": str(e)})
            return
        _json_response(
            self,
            200,
            {
                "ok": True,
                "hostname": hostname,
                "generation": generation,
                "route_revision": route_revision,
                "agent_boot_id": _STORE.boot_id,
            },
        )

    def _local_health(self, body: Dict[str, Any]) -> None:
        assert _STORE is not None
        hostname = body.get("hostname") or ""
        path = body.get("path") or "/healthz"
        routes = _STORE.list_routes()
        entry = routes.get(hostname)
        if entry is None:
            _json_response(self, 404, {"ok": False, "error": "unknown hostname"})
            return
        target = entry["private_target"]
        if "://" not in target:
            target = f"http://{target}"
        url = target.rstrip("/") + (path if path.startswith("/") else "/" + path)
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=5) as resp:
                code = resp.getcode()
            ok = 200 <= int(code) < 400
            _json_response(self, 200, {"ok": ok, "status": code, "url": url})
        except Exception as e:
            _json_response(self, 200, {"ok": False, "error": str(e), "url": url})


def create_app_state(
    state_dir: Optional[str] = None,
    caddy_dir: Optional[str] = None,
) -> Tuple[RouteStateStore, CaddyRouteManager]:
    store = RouteStateStore() if state_dir is None else RouteStateStore(
        __import__("pathlib").Path(state_dir)
    )
    manager = CaddyRouteManager(store) if caddy_dir is None else CaddyRouteManager(
        store, __import__("pathlib").Path(caddy_dir)
    )
    manager.ensure_layout()
    try:
        manager.apply_all()
    except Exception:
        logger.exception("Failed to re-apply routes on boot (continuing)")
    return store, manager


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("DSTACK_HOST_AGENT_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    global _STORE, _MANAGER
    _STORE, _MANAGER = create_app_state()
    listen = DEFAULT_LISTEN
    host, _, port_s = listen.partition(":")
    port = int(port_s or "7420")
    if host not in ("127.0.0.1", "localhost", "::1"):
        logger.warning("Refusing non-loopback bind %s; forcing 127.0.0.1", host)
        host = "127.0.0.1"
    server = ThreadingHTTPServer((host, port), HostAgentHandler)
    logger.info("dstack-host-agent listening on %s:%s boot_id=%s", host, port, _STORE.boot_id)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
