"""ServiceConfiguration mutual exclusion for direct_endpoints."""

import pytest
from pydantic import ValidationError

from dstack._internal.core.models.configurations import ServiceConfiguration


def test_direct_endpoints_requires_gateway_false():
    with pytest.raises(ValidationError, match="gateway: false"):
        ServiceConfiguration.model_validate(
            {
                "type": "service",
                "image": "nginx",
                "port": 80,
                "direct_endpoints": {"enabled": True},
            }
        )


def test_direct_endpoints_ok_with_gateway_false():
    cfg = ServiceConfiguration.model_validate(
        {
            "type": "service",
            "image": "nginx",
            "port": 80,
            "gateway": False,
            "direct_endpoints": {"enabled": True},
        }
    )
    assert cfg.direct_endpoints is not None
    assert cfg.direct_endpoints.enabled
    assert cfg.direct_endpoints.auth.mode.value == "application"


def test_endpoints_and_direct_endpoints_mutex():
    with pytest.raises(ValidationError, match="cannot both be enabled"):
        ServiceConfiguration.model_validate(
            {
                "type": "service",
                "image": "nginx",
                "port": 80,
                "gateway": False,
                "endpoints": {"enabled": True},
                "direct_endpoints": {"enabled": True},
            }
        )


def test_legacy_endpoints_still_valid():
    cfg = ServiceConfiguration.model_validate(
        {
            "type": "service",
            "image": "nginx",
            "port": 80,
            "endpoints": {"enabled": True},
        }
    )
    assert cfg.endpoints is not None and cfg.endpoints.enabled
    assert cfg.direct_endpoints is None
