"""Install dstack-host-agent + Caddy alongside shim (SSH / cloud-init)."""

from __future__ import annotations

from typing import List

from dstack._internal.host_agent.install import (
    HOST_AGENT_CADDY_DIR,
    HOST_AGENT_PORT,
    HOST_AGENT_STATE_DIR,
    get_host_agent_install_commands,
    systemd_unit_text,
)


def get_host_agent_cloud_init_runcmd() -> List[List[str]]:
    script = " && ".join(get_host_agent_install_commands())
    return [["sh", "-c", script]]


def run_host_agent_as_systemd_service(client) -> None:
    """Upload unit and enable via existing paramiko SSH client."""
    from dstack._internal.core.errors import SSHProvisioningError
    from dstack._internal.server.services.ssh_fleets.provisioning import sftp_upload

    prep = [
        "command -v caddy >/dev/null 2>&1 || true",
        f"sudo mkdir -p {HOST_AGENT_STATE_DIR} {HOST_AGENT_CADDY_DIR}/endpoints {HOST_AGENT_CADDY_DIR}/certs",
        (
            f"sudo test -f {HOST_AGENT_CADDY_DIR}/Caddyfile || "
            f"echo -e '# Managed by dstack-host-agent\\n{{\\n\\tadmin 127.0.0.1:2019\\n}}\\nimport endpoints/*.caddy' "
            f"| sudo tee {HOST_AGENT_CADDY_DIR}/Caddyfile >/dev/null"
        ),
    ]
    unit = systemd_unit_text()
    sftp_upload(client, "/tmp/dstack-host-agent.service", unit)
    script = " && ".join(
        prep
        + [
            "sudo mv /tmp/dstack-host-agent.service /etc/systemd/system/dstack-host-agent.service",
            "{ sudo chcon system_u:object_r:systemd_unit_file_t:s0 /etc/systemd/system/dstack-host-agent.service 2>/dev/null || true; }",
            "sudo systemctl daemon-reload",
            "sudo systemctl --quiet enable dstack-host-agent",
            "sudo systemctl restart dstack-host-agent || true",
        ]
    )
    try:
        _, stdout, stderr = client.exec_command(f"sudo sh -c '{script}'", timeout=180)
        out = stdout.read().strip().decode()
        err = stderr.read().strip().decode()
        if err and "Failed" in err:
            raise SSHProvisioningError(f"host-agent install failed: {err}")
        _ = out
        _ = HOST_AGENT_PORT
    except Exception as e:
        if isinstance(e, SSHProvisioningError):
            raise
        raise SSHProvisioningError(f"host-agent install failed: {e}") from e
