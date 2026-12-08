"""On-disk desired route state so agent restart re-applies Caddy."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Any, Dict

DEFAULT_STATE_DIR = Path(os.environ.get("DSTACK_HOST_AGENT_STATE_DIR", "/var/lib/dstack-host-agent"))
DEFAULT_CADDY_DIR = Path(os.environ.get("DSTACK_HOST_AGENT_CADDY_DIR", "/etc/caddy"))
DEFAULT_LISTEN = os.environ.get("DSTACK_HOST_AGENT_LISTEN", "127.0.0.1:7420")
DEFAULT_TOKEN = os.environ.get("DSTACK_HOST_AGENT_TOKEN") or ""
DEFAULT_CADDYFILE_HEADER = (
    "# Managed by dstack-host-agent\n"
    "{\n"
    "\tadmin 127.0.0.1:2019\n"
    "\tauto_https disable_redirects\n"
    "}\n"
    "import endpoints/*.caddy\n"
)


class RouteStateStore:
    def __init__(self, state_dir: Path = DEFAULT_STATE_DIR):
        self.state_dir = Path(state_dir)
        self.routes_path = self.state_dir / "routes.json"
        self._lock = threading.Lock()
        self.boot_id = str(uuid.uuid4())
        self.state_dir.mkdir(parents=True, exist_ok=True)
        if not self.routes_path.exists():
            self._atomic_write(self.routes_path, {"routes": {}})

    def load(self) -> Dict[str, Any]:
        with self._lock:
            with open(self.routes_path, encoding="utf-8") as f:
                return json.load(f)

    def upsert(
        self,
        hostname: str,
        *,
        private_target: str,
        generation: int,
        route_revision: int,
        readiness_path: str = "/healthz",
        tls_cert_path: str = "/etc/caddy/certs/origin.pem",
        tls_key_path: str = "/etc/caddy/certs/origin.key",
    ) -> Dict[str, Any]:
        with self._lock:
            data = self._read_unlocked()
            existing = data["routes"].get(hostname)
            if existing is not None:
                if int(existing.get("generation", 0)) > generation:
                    raise StaleRouteError("stale generation")
                if (
                    int(existing.get("generation", 0)) == generation
                    and int(existing.get("route_revision", 0)) > route_revision
                ):
                    raise StaleRouteError("stale route_revision")
            entry = {
                "hostname": hostname,
                "private_target": private_target,
                "generation": generation,
                "route_revision": route_revision,
                "readiness_path": readiness_path,
                "tls_cert_path": tls_cert_path,
                "tls_key_path": tls_key_path,
            }
            data["routes"][hostname] = entry
            self._atomic_write(self.routes_path, data)
            return entry

    def remove(self, hostname: str, *, generation: int, route_revision: int) -> None:
        with self._lock:
            data = self._read_unlocked()
            existing = data["routes"].get(hostname)
            if existing is None:
                return
            if int(existing.get("generation", 0)) > generation:
                raise StaleRouteError("stale generation on remove")
            if (
                int(existing.get("generation", 0)) == generation
                and int(existing.get("route_revision", 0)) > route_revision
            ):
                raise StaleRouteError("stale route_revision on remove")
            data["routes"].pop(hostname, None)
            self._atomic_write(self.routes_path, data)

    def list_routes(self) -> Dict[str, Any]:
        return self.load().get("routes", {})

    def _read_unlocked(self) -> Dict[str, Any]:
        with open(self.routes_path, encoding="utf-8") as f:
            return json.load(f)

    @staticmethod
    def _atomic_write(path: Path, data: Dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".routes.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, sort_keys=True)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


class StaleRouteError(Exception):
    pass
