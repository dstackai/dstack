"""List containers that look like dstack-owned workloads (label-gated)."""

from __future__ import annotations

import json
import logging
import subprocess
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

OWNED_LABEL = "ai.dstack.owned"


def list_containers() -> List[Dict[str, Any]]:
    try:
        proc = subprocess.run(
            [
                "docker",
                "ps",
                "--format",
                "{{json .}}",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        logger.warning("docker ps failed: %s", e)
        return []
    if proc.returncode != 0:
        return []
    out: List[Dict[str, Any]] = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        labels = row.get("Labels") or ""
        # docker ps Labels is comma-separated key=value
        owned = OWNED_LABEL in labels or "dstack" in labels.lower()
        out.append(
            {
                "id": row.get("ID"),
                "name": row.get("Names"),
                "image": row.get("Image"),
                "ports": row.get("Ports"),
                "owned": owned,
                "labels": labels,
            }
        )
    return out


def is_allowed_upstream(private_target: str, containers: List[Dict[str, Any]]) -> bool:
    """P0: allow loopback/private targets; prefer owned containers when detectable."""
    host = private_target.split("://")[-1].split("/")[0]
    host_only = host.rsplit(":", 1)[0]
    if host_only in ("127.0.0.1", "localhost", "0.0.0.0"):
        return True
    # Private RFC1918 / link-local accepted for mapped docker bridges
    if host_only.startswith(("10.", "192.168.", "172.")):
        return True
    owned = [c for c in containers if c.get("owned")]
    if not owned:
        # Soft allow when inventory empty / unlabeled (E2E POC)
        return True
    return any(host_only in (c.get("ports") or "") for c in owned)
