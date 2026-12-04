"""Service YAML endpoints: block parsing."""

from dstack._internal.core.models.configurations import ServiceConfiguration
from dstack._internal.core.models.endpoints import EndpointAuthMode, EndpointMode


def test_endpoints_block_defaults():
    conf = ServiceConfiguration.model_validate(
        {
            "type": "service",
            "image": "nginx:alpine",
            "port": 80,
            "endpoints": {"enabled": True},
        }
    )
    assert conf.endpoints is not None
    assert conf.endpoints.enabled is True
    assert conf.endpoints.mode == EndpointMode.PER_REPLICA
    assert conf.endpoints.pool == "default"
    assert conf.endpoints.auth == EndpointAuthMode.ENDPOINT_JWT
    assert conf.endpoints.preserve_on_restart is True


def test_endpoints_block_optional():
    conf = ServiceConfiguration.model_validate(
        {
            "type": "service",
            "image": "nginx:alpine",
            "port": 80,
        }
    )
    assert conf.endpoints is None


def test_endpoints_full_block():
    conf = ServiceConfiguration.model_validate(
        {
            "type": "service",
            "image": "ghcr.io/company/inference:latest",
            "port": 8000,
            "replicas": 1,
            "endpoints": {
                "enabled": True,
                "mode": "per-replica",
                "pool": "gpu",
                "auth": "endpoint-jwt",
                "preserve_on_restart": True,
                "recovery_grace_seconds": 120,
                "quarantine_seconds": 300,
                "requested_label": "server-1",
            },
        }
    )
    assert conf.endpoints.pool == "gpu"
    assert conf.endpoints.requested_label == "server-1"
    assert conf.endpoints.quarantine_seconds == 300
