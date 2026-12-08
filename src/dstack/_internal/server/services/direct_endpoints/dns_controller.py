"""Exact Cloudflare A/AAAA DNS for Direct-Origin hostnames.

Network I/O must happen outside open DB transactions. Callers should:
1. Load endpoint + dns row, commit/close
2. Call Cloudflare
3. Open short session to persist record_id / sync_status
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

import httpx2

from dstack._internal.server import settings
from dstack._internal.server.services.direct_endpoints.errors import DirectOriginError

logger = logging.getLogger(__name__)

CF_API = "https://api.cloudflare.com/client/v4"


class CloudflareDnsClient:
    def __init__(
        self,
        *,
        zone_id: Optional[str] = None,
        api_token: Optional[str] = None,
        timeout: float = 30.0,
    ):
        self.zone_id = zone_id or settings.DIRECT_ORIGIN_CF_ZONE_ID
        self.api_token = api_token or settings.DIRECT_ORIGIN_CF_API_TOKEN
        self.timeout = timeout

    def _headers(self) -> Dict[str, str]:
        if not self.api_token:
            raise DirectOriginError("DSTACK_CF_API_TOKEN is not configured")
        return {
            "Authorization": f"Bearer {self.api_token}",
            "Content-Type": "application/json",
        }

    def _require_zone(self) -> str:
        if not self.zone_id:
            raise DirectOriginError("DSTACK_CF_ZONE_ID is not configured")
        return self.zone_id

    async def upsert_a_record(
        self,
        *,
        hostname: str,
        ipv4: str,
        proxied: bool = True,
        existing_record_id: Optional[str] = None,
    ) -> str:
        zone = self._require_zone()
        payload = {
            "type": "A",
            "name": hostname,
            "content": ipv4,
            "ttl": 1,
            "proxied": proxied,
        }
        async with httpx2.AsyncClient(timeout=self.timeout) as client:
            if existing_record_id:
                url = f"{CF_API}/zones/{zone}/dns_records/{existing_record_id}"
                resp = await client.put(url, headers=self._headers(), json=payload)
            else:
                # Try find existing by name first (idempotent)
                found = await self._find_record(client, zone, hostname, "A")
                if found:
                    url = f"{CF_API}/zones/{zone}/dns_records/{found['id']}"
                    resp = await client.put(url, headers=self._headers(), json=payload)
                else:
                    url = f"{CF_API}/zones/{zone}/dns_records"
                    resp = await client.post(url, headers=self._headers(), json=payload)
            data = self._parse(resp)
            return str(data["result"]["id"])

    async def upsert_aaaa_record(
        self,
        *,
        hostname: str,
        ipv6: str,
        proxied: bool = True,
        existing_record_id: Optional[str] = None,
    ) -> str:
        zone = self._require_zone()
        payload = {
            "type": "AAAA",
            "name": hostname,
            "content": ipv6,
            "ttl": 1,
            "proxied": proxied,
        }
        async with httpx2.AsyncClient(timeout=self.timeout) as client:
            if existing_record_id:
                url = f"{CF_API}/zones/{zone}/dns_records/{existing_record_id}"
                resp = await client.put(url, headers=self._headers(), json=payload)
            else:
                found = await self._find_record(client, zone, hostname, "AAAA")
                if found:
                    url = f"{CF_API}/zones/{zone}/dns_records/{found['id']}"
                    resp = await client.put(url, headers=self._headers(), json=payload)
                else:
                    url = f"{CF_API}/zones/{zone}/dns_records"
                    resp = await client.post(url, headers=self._headers(), json=payload)
            data = self._parse(resp)
            return str(data["result"]["id"])

    async def delete_record(self, record_id: str) -> None:
        if not record_id:
            return
        zone = self._require_zone()
        url = f"{CF_API}/zones/{zone}/dns_records/{record_id}"
        async with httpx2.AsyncClient(timeout=self.timeout) as client:
            resp = await client.delete(url, headers=self._headers())
            if resp.status_code == 404:
                return
            self._parse(resp)

    async def _find_record(
        self,
        client: httpx2.AsyncClient,
        zone: str,
        hostname: str,
        record_type: str,
    ) -> Optional[Dict[str, Any]]:
        url = f"{CF_API}/zones/{zone}/dns_records"
        resp = await client.get(
            url,
            headers=self._headers(),
            params={"type": record_type, "name": hostname},
        )
        data = self._parse(resp)
        results = data.get("result") or []
        return results[0] if results else None

    @staticmethod
    def _parse(resp: httpx2.Response) -> Dict[str, Any]:
        try:
            data = resp.json()
        except Exception as e:
            raise DirectOriginError(f"Cloudflare API non-JSON response: {resp.status_code}") from e
        if resp.status_code >= 400 or not data.get("success", False):
            errors = data.get("errors") or [{"message": resp.text}]
            raise DirectOriginError(f"Cloudflare API error: {errors}")
        return data
