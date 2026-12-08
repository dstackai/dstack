from types import SimpleNamespace

from dstack._internal.core.models.configurations import PortMapping, ServiceConfiguration
from dstack._internal.server.services.direct_endpoints.target_discovery import (
    resolve_direct_origin_target,
)


def test_resolve_loopback_mapped_port():
    cfg = ServiceConfiguration.model_validate(
        {
            "type": "service",
            "image": "nginx",
            "port": 80,
            "gateway": False,
            "direct_endpoints": {"enabled": True},
        }
    )
    jpd = SimpleNamespace(hostname="203.0.113.9", instance_id="i-abc")
    jrd = SimpleNamespace(ports={80: 32768})
    out = resolve_direct_origin_target(configuration=cfg, jpd=jpd, jrd=jrd)
    assert out == ("127.0.0.1:32768", "i-abc", "203.0.113.9")


def test_resolve_none_without_hostname():
    cfg = ServiceConfiguration.model_validate(
        {
            "type": "service",
            "image": "nginx",
            "port": PortMapping(container_port=8080),
            "gateway": False,
            "direct_endpoints": {"enabled": True},
        }
    )
    jpd = SimpleNamespace(hostname=None, instance_id="i-1")
    assert resolve_direct_origin_target(configuration=cfg, jpd=jpd, jrd=None) is None
