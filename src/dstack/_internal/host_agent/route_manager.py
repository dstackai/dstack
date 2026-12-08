"""Render Caddy snippets, validate, atomic replace, reload."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict

from dstack._internal.host_agent.state import DEFAULT_CADDY_DIR, RouteStateStore

logger = logging.getLogger(__name__)


class CaddyRouteManager:
    def __init__(
        self,
        store: RouteStateStore,
        caddy_dir: Path = DEFAULT_CADDY_DIR,
        caddy_bin: str = "caddy",
    ):
        self.store = store
        self.caddy_dir = Path(caddy_dir)
        self.endpoints_dir = self.caddy_dir / "endpoints"
        self.caddyfile = self.caddy_dir / "Caddyfile"
        self.caddy_bin = caddy_bin

    def ensure_layout(self) -> None:
        self.endpoints_dir.mkdir(parents=True, exist_ok=True)
        certs = self.caddy_dir / "certs"
        certs.mkdir(parents=True, exist_ok=True)
        # Packaged Caddy runs as user `caddy`; keep certs group-readable.
        try:
            os.chmod(certs, 0o755)
            for p in certs.glob("origin.*"):
                if p.suffix == ".key":
                    os.chmod(p, 0o640)
                else:
                    os.chmod(p, 0o644)
        except OSError:
            pass
        from dstack._internal.host_agent.state import DEFAULT_CADDYFILE_HEADER

        if not self.caddyfile.exists():
            self.caddyfile.write_text(DEFAULT_CADDYFILE_HEADER, encoding="utf-8")
        elif "auto_https disable_redirects" not in self.caddyfile.read_text(encoding="utf-8"):
            # Upgrade older layouts so host-network :80 workloads do not collide.
            self.caddyfile.write_text(DEFAULT_CADDYFILE_HEADER, encoding="utf-8")

    def apply_all(self) -> None:
        """Re-render all routes from disk state (agent boot)."""
        self.ensure_layout()
        routes = self.store.list_routes()
        # Remove orphan endpoint files
        existing = {p.stem for p in self.endpoints_dir.glob("*.caddy")}
        desired = set(routes.keys())
        for orphan in existing - desired:
            try:
                (self.endpoints_dir / f"{orphan}.caddy").unlink()
            except OSError:
                pass
        for hostname, entry in routes.items():
            self._write_snippet(hostname, entry)
        self._validate_and_reload()

    def upsert(self, entry: Dict[str, Any]) -> None:
        self.ensure_layout()
        self._write_snippet(entry["hostname"], entry)
        self._validate_and_reload()

    def remove(self, hostname: str) -> None:
        self.ensure_layout()
        path = self._snippet_path(hostname)
        if path.exists():
            path.unlink()
        self._validate_and_reload()

    def verify(self, hostname: str) -> Dict[str, Any]:
        path = self._snippet_path(hostname)
        present = path.exists()
        in_state = hostname in self.store.list_routes()
        return {"ok": present and in_state, "file_present": present, "in_state": in_state}

    def _snippet_path(self, hostname: str) -> Path:
        # Safe filename from hostname
        safe = hostname.replace("/", "_")
        return self.endpoints_dir / f"{safe}.caddy"

    def _write_snippet(self, hostname: str, entry: Dict[str, Any]) -> None:
        target = entry["private_target"]
        if "://" not in target:
            target = f"http://{target}"
        cert = entry.get("tls_cert_path", "/etc/caddy/certs/origin.pem")
        key = entry.get("tls_key_path", "/etc/caddy/certs/origin.key")
        # Use https:// site address so Caddy does not also bind :80
        # (host-network workloads often already own :80).
        body = (
            f"https://{hostname} {{\n"
            f"\ttls {cert} {key}\n"
            f"\treverse_proxy {target}\n"
            f"}}\n"
        )
        path = self._snippet_path(hostname)
        fd, tmp = tempfile.mkstemp(dir=str(self.endpoints_dir), prefix=".ep.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(body)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _validate_and_reload(self) -> None:
        if shutil.which(self.caddy_bin) is None:
            logger.warning("caddy binary not found; writing config only")
            return
        validate = subprocess.run(
            [self.caddy_bin, "validate", "--config", str(self.caddyfile)],
            capture_output=True,
            text=True,
            check=False,
        )
        if validate.returncode != 0:
            raise RuntimeError(
                f"caddy validate failed: {validate.stderr or validate.stdout}"
            )
        reload = subprocess.run(
            [self.caddy_bin, "reload", "--config", str(self.caddyfile)],
            capture_output=True,
            text=True,
            check=False,
        )
        if reload.returncode != 0:
            # Fallback: try systemctl reload
            subprocess.run(
                ["systemctl", "reload", "caddy"],
                capture_output=True,
                check=False,
            )
