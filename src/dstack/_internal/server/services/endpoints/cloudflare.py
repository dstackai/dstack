"""Cloudflare wildcard DNS — bootstrap only (zero writes on allocate/bind/release)."""

from __future__ import annotations

from typing import Any, Dict, Optional

import httpx2

from dstack._internal.server import settings
from dstack._internal.server.services.endpoints import metrics
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)


class CloudflareDNS:
    BASE_URL = "https://api.cloudflare.com/client/v4"

    def __init__(self, zone_id: str, api_token: str):
        self.zone_id = zone_id
        self.headers = {
            "Authorization": f"Bearer {api_token}",
            "Content-Type": "application/json",
        }

    async def ensure_wildcard(
        self,
        domain: str,
        target: str,
        record_type: str = "CNAME",
    ) -> Dict[str, Any]:
        """
        Ensure a single proxied *.<domain> record exists.

        Call ONLY on gateway/domain bootstrap — never on allocate/bind/release.
        """
        if record_type not in {"A", "AAAA", "CNAME"}:
            raise ValueError("Unsupported record type")

        name = f"*.{domain.lstrip('*.')}"
        url = f"{self.BASE_URL}/zones/{self.zone_id}/dns_records"
        payload = {
            "type": record_type,
            "name": name,
            "content": target,
            "proxied": True,
            "ttl": 1,
        }

        async with httpx2.AsyncClient(headers=self.headers, timeout=30.0) as client:
            response = await client.get(url, params={"name": name, "per_page": 5})
            response.raise_for_status()
            body = response.json()
            if not body.get("success"):
                raise RuntimeError(f"DNS lookup failed: {body}")

            records = body.get("result") or []
            if len(records) > 1:
                raise RuntimeError("Multiple DNS records require manual review")

            if records:
                record = records[0]
                if record["type"] != record_type:
                    raise RuntimeError("Existing DNS record type conflicts")
                unchanged = record.get("content") == target and record.get("proxied") is True
                if unchanged:
                    logger.info("Cloudflare wildcard %s already correct", name)
                    return record
                response = await client.patch(f"{url}/{record['id']}", json=payload)
                metrics.record_dns_write()
            else:
                response = await client.post(url, json=payload)
                metrics.record_dns_write()

            response.raise_for_status()
            body = response.json()
            if not body.get("success"):
                raise RuntimeError(f"DNS update failed: {body}")
            logger.info("Cloudflare wildcard ensured for %s → %s", name, target)
            return body["result"]


def cloudflare_from_settings() -> Optional[CloudflareDNS]:
    if not settings.CF_ZONE_ID or not settings.CF_API_TOKEN:
        return None
    return CloudflareDNS(settings.CF_ZONE_ID, settings.CF_API_TOKEN)


async def ensure_wildcard_on_bootstrap(gateway_host: str) -> Optional[Dict[str, Any]]:
    """Bootstrap helper: no-op when CF credentials or domain unset."""
    client = cloudflare_from_settings()
    domain = settings.ENDPOINT_DOMAIN
    if client is None or not domain:
        logger.debug("Skipping Cloudflare ensure_wildcard (credentials/domain unset)")
        return None
    return await client.ensure_wildcard(domain=domain, target=gateway_host)
