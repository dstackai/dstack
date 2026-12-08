"""Regression: E2E generate_configs emits direct_endpoints (not legacy endpoints)."""

from pathlib import Path


def test_service_whoami_yaml_has_direct_endpoints_not_legacy():
    # Sibling e2e/ relative to this repo (global_orc/e2e)
    repo = Path(__file__).resolve().parents[3]  # .../dstack
    e2e_yaml = repo.parent / "e2e" / "service-whoami-e2e.dstack.yml"
    if not e2e_yaml.exists():
        # Soft skip when e2e sibling not checked out alongside
        return
    text = e2e_yaml.read_text()
    assert "direct_endpoints:" in text
    # Top-level legacy endpoints block should be absent
    for line in text.splitlines():
        if line.startswith("endpoints:"):
            raise AssertionError("legacy endpoints: present in Direct-Origin E2E YAML")
