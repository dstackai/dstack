"""Discover private HTTP target + origin IP for a ready replica."""

from __future__ import annotations

from typing import Optional, Tuple

from dstack._internal.core.models.configurations import ServiceConfiguration
from dstack._internal.core.models.runs import JobProvisioningData, JobRuntimeData


def resolve_direct_origin_target(
    *,
    configuration: ServiceConfiguration,
    jpd: Optional[JobProvisioningData],
    jrd: Optional[JobRuntimeData],
) -> Optional[Tuple[str, str, str]]:
    """
    Returns (private_http_target, machine_id, origin_ip) or None if not ready.

    Host Caddy talks to the container via the host-mapped port on loopback.
    """
    if jpd is None or jpd.hostname is None:
        return None
    port = configuration.port
    if isinstance(port, int):
        container_port = port
    else:
        container_port = int(getattr(port, "container_port", None) or 80)

    host_port = container_port
    if jrd is not None and jrd.ports:
        # ports keys may be int or str depending on JSON round-trip
        mapped = jrd.ports.get(container_port)
        if mapped is None:
            mapped = jrd.ports.get(str(container_port))  # type: ignore[arg-type]
        if mapped is not None:
            host_port = int(mapped)

    private_target = f"127.0.0.1:{host_port}"
    # SSH fleets historically store a placeholder instance_id="instance_id".
    # Prefer a stable host identity for Direct-Origin machine inventory.
    raw_id = (jpd.instance_id or "").strip()
    if not raw_id or raw_id == "instance_id":
        machine_id = f"host-{jpd.hostname}" if jpd.hostname else "host-unknown"
    else:
        machine_id = raw_id
    origin_ip = jpd.hostname
    return private_target, machine_id, origin_ip
