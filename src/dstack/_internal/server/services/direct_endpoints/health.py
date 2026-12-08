"""Public + local health checks for Direct-Origin endpoints."""

from __future__ import annotations

import logging
from typing import Optional, Tuple

import httpx2

from dstack._internal.server import settings

logger = logging.getLogger(__name__)


async def check_public_https(
    hostname: str,
    *,
    path: str = "/healthz",
    timeout: Optional[float] = None,
) -> Tuple[bool, Optional[int], Optional[str]]:
    """Return (ok, status_code, error_message)."""
    url = f"https://{hostname}{path if path.startswith('/') else '/' + path}"
    t = timeout if timeout is not None else float(settings.DIRECT_ORIGIN_PUBLIC_HEALTH_TIMEOUT)
    try:
        async with httpx2.AsyncClient(timeout=t, follow_redirects=True) as client:
            resp = await client.get(url)
        ok = 200 <= resp.status_code < 400
        return ok, resp.status_code, None if ok else f"HTTP {resp.status_code}"
    except httpx2.HTTPError as e:
        return False, None, str(e)


async def check_local_via_agent(
    agent_base_url: str,
    hostname: str,
    *,
    path: str = "/healthz",
) -> Tuple[bool, Optional[str]]:
    from dstack._internal.server.services.direct_endpoints.host_routes import HostAgentClient

    client = HostAgentClient(agent_base_url)
    try:
        data = await client.local_health(hostname=hostname, path=path)
        ok = bool(data.get("ok", False))
        return ok, None if ok else data.get("error") or "local health failed"
    except Exception as e:
        return False, str(e)
