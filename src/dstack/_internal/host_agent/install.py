"""Idempotent host install commands for dstack-host-agent + Caddy layout."""

from __future__ import annotations

from textwrap import dedent
from typing import List

HOST_AGENT_PORT = 7420
HOST_AGENT_STATE_DIR = "/var/lib/dstack-host-agent"
HOST_AGENT_CADDY_DIR = "/etc/caddy"


def systemd_unit_text(
    *,
    listen: str = f"127.0.0.1:{HOST_AGENT_PORT}",
    python_module: str = "dstack._internal.host_agent",
) -> str:
    return dedent(
        f"""\
        [Unit]
        Description=dstack-host-agent
        After=network-online.target
        Wants=network-online.target

        [Service]
        Type=simple
        User=root
        Restart=always
        RestartSec=5
        Environment=DSTACK_HOST_AGENT_LISTEN={listen}
        Environment=DSTACK_HOST_AGENT_STATE_DIR={HOST_AGENT_STATE_DIR}
        Environment=DSTACK_HOST_AGENT_CADDY_DIR={HOST_AGENT_CADDY_DIR}
        ExecStart=/usr/bin/env python3 -m {python_module}
        WorkingDirectory={HOST_AGENT_STATE_DIR}

        [Install]
        WantedBy=multi-user.target
        """
    )


def get_host_agent_install_commands() -> List[str]:
    """Shell commands for cloud-init / SSH (idempotent, soft-fail friendly)."""
    unit = systemd_unit_text()
    return [
        f"mkdir -p {HOST_AGENT_STATE_DIR} {HOST_AGENT_CADDY_DIR}/endpoints {HOST_AGENT_CADDY_DIR}/certs",
        (
            f"test -f {HOST_AGENT_CADDY_DIR}/Caddyfile || "
            f"printf '%s\\n' '# Managed by dstack-host-agent' '{{' '\\tadmin 127.0.0.1:2019' '}}' "
            f"'import endpoints/*.caddy' > {HOST_AGENT_CADDY_DIR}/Caddyfile"
        ),
        # Install caddy if missing (best-effort)
        "command -v caddy >/dev/null 2>&1 || "
        "(curl -fsSL 'https://github.com/caddyserver/caddy/releases/download/v2.8.4/caddy_2.8.4_linux_amd64.tar.gz' "
        "| tar -xz -C /usr/local/bin caddy) || true",
        f"cat > /etc/systemd/system/dstack-host-agent.service <<'EOF'\n{unit}EOF",
        "systemctl daemon-reload || true",
        "systemctl enable dstack-host-agent.service || true",
        "systemctl restart dstack-host-agent.service || true",
    ]
