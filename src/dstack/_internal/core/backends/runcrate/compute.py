import shlex
from typing import Dict, List, Optional

import gpuhunt
from gpuhunt.providers.runcrate import RuncrateProvider

from dstack._internal.core.backends.base.authorized_keys import get_add_authorized_keys_script
from dstack._internal.core.backends.base.compute import (
    DEFAULT_PRIVATE_SUBNETS,
    DSTACK_SHIM_RESTART_INTERVAL_SECONDS,
    Compute,
    ComputeWithAllOffersCached,
    ComputeWithCreateInstanceSupport,
    ComputeWithInstanceVolumesSupport,
    ComputeWithPrivilegedSupport,
    ComputeWithResourceListingSupport,
    generate_unique_instance_name,
    get_dstack_shim_binary_path,
    get_setup_cloud_instance_commands,
    get_shim_env,
    get_shim_pre_start_commands,
    parse_provider_ref_from_name,
)
from dstack._internal.core.backends.base.offers import get_catalog_offers
from dstack._internal.core.backends.runcrate.api_client import (
    RuncrateAPIClient,
    RuncrateCapacityError,
)
from dstack._internal.core.backends.runcrate.models import RuncrateConfig
from dstack._internal.core.errors import NoCapacityError, ProvisioningError
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.backends.orphans import (
    ListedResourceGroup,
    OwnerType,
    ResourceListing,
)
from dstack._internal.core.models.common import CoreModel, validate_json_extra_ignore
from dstack._internal.core.models.instances import (
    InstanceAvailability,
    InstanceConfiguration,
    InstanceOfferWithAvailability,
)
from dstack._internal.core.models.placement import PlacementGroup
from dstack._internal.core.models.runs import JobProvisioningData
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)

MAX_INSTANCE_NAME_LEN = 60
DEFAULT_TEMPLATE = "ubuntu-devbox"
DEFAULT_SSH_PORT = 22
TERMINAL_INSTANCE_STATUSES = frozenset({"error", "terminated"})


class RuncrateCompute(
    ComputeWithAllOffersCached,
    ComputeWithCreateInstanceSupport,
    ComputeWithInstanceVolumesSupport,
    ComputeWithPrivilegedSupport,
    ComputeWithResourceListingSupport,
    Compute,
):
    def __init__(self, config: RuncrateConfig):
        super().__init__()
        self.config = config
        self.api_client = RuncrateAPIClient(config.creds.api_key)
        self.catalog = gpuhunt.Catalog(balance_resources=False, auto_reload=False)
        self.catalog.add_provider(RuncrateProvider(api_key=config.creds.api_key))

    def close(self) -> None:
        self.api_client.close()

    def get_all_offers_with_availability(
        self, unallocated_resources: bool
    ) -> List[InstanceOfferWithAvailability]:
        locations = _normalize_locations(self.config.regions)
        offers = get_catalog_offers(
            backend=BackendType.RUNCRATE,
            locations=locations,
            catalog=self.catalog,
        )
        # The online Runcrate catalog lists only currently available direct-SSH VM offers.
        return [
            offer.with_availability(availability=InstanceAvailability.AVAILABLE)
            for offer in offers
        ]

    def create_instance(
        self,
        instance_offer: InstanceOfferWithAvailability,
        instance_config: InstanceConfiguration,
        placement_group: Optional[PlacementGroup],
    ) -> JobProvisioningData:
        # Runcrate instances do not expose user tags, so encode provider_ref in the name.
        instance_name = generate_unique_instance_name(
            instance_config,
            max_length=MAX_INSTANCE_NAME_LEN,
            with_provider_ref=True,
        )
        ssh_key_id = self.api_client.ensure_ssh_key(instance_config.ssh_keys[0].public)
        launch_script = _build_launch_script(
            authorized_keys=instance_config.get_public_keys(),
            arch=instance_offer.instance.resources.cpu_arch,
        )
        try:
            instance = self.api_client.create_instance(
                name=instance_name,
                instance_type_id=instance_offer.instance.name,
                ssh_key_id=ssh_key_id,
                launch_script=launch_script,
                expected_hourly_rate=instance_offer.price,
                region=instance_offer.region,
                template=DEFAULT_TEMPLATE,
            )
        except RuncrateCapacityError as e:
            raise NoCapacityError(str(e)) from e

        return JobProvisioningData(
            backend=instance_offer.backend,
            instance_type=instance_offer.instance,
            instance_id=instance.id,
            hostname=None,
            internal_ip=None,
            region=instance_offer.region,
            price=instance_offer.price,
            username="root",
            ssh_port=DEFAULT_SSH_PORT,
            dockerized=True,
            ssh_proxy=None,
            backend_data=RuncrateInstanceBackendData(ssh_key_id=ssh_key_id).model_dump_json(),
        )

    def update_provisioning_data(
        self,
        provisioning_data: JobProvisioningData,
        project_ssh_public_key: str,
        project_ssh_private_key: str,
    ) -> None:
        # `/status` triggers live status synchronization on Runcrate's control plane.
        status_info = self.api_client.get_instance_status(provisioning_data.instance_id)
        if status_info is None:
            raise ProvisioningError(
                f"Runcrate instance {provisioning_data.instance_id} was not found"
            )
        status = status_info.status.lower()
        if status in TERMINAL_INSTANCE_STATUSES:
            raise ProvisioningError(
                f"Runcrate instance {provisioning_data.instance_id} entered status {status!r}"
            )
        if status != "running":
            return

        instance = self.api_client.get_instance(provisioning_data.instance_id)
        if instance is None:
            raise ProvisioningError(
                f"Runcrate instance {provisioning_data.instance_id} was not found"
            )
        instance_status = instance.status.lower()
        if instance_status in TERMINAL_INSTANCE_STATUSES:
            raise ProvisioningError(
                f"Runcrate instance {provisioning_data.instance_id} entered status {instance_status!r}"
            )
        hostname = instance.ssh_host or instance.ip or status_info.ip
        if not hostname:
            return
        provisioning_data.hostname = hostname
        provisioning_data.ssh_port = instance.ssh_port or DEFAULT_SSH_PORT
        provisioning_data.username = "root"

    def terminate_instance(
        self, instance_id: str, region: str, backend_data: Optional[str] = None
    ) -> None:
        self.api_client.delete_instance(instance_id)

    def list_resource_groups(self) -> ResourceListing:
        groups: list[ListedResourceGroup] = []
        for instance in self.api_client.list_instances(search="dstack-"):
            if instance.status.lower() in TERMINAL_INSTANCE_STATUSES:
                continue
            provider_ref = parse_provider_ref_from_name(instance.name)
            if provider_ref is None:
                continue
            groups.append(
                ListedResourceGroup(
                    backend=BackendType.RUNCRATE,
                    owner_type=OwnerType.INSTANCE,
                    provider_ref=provider_ref,
                    primary_id=instance.id,
                    region=instance.region,
                    created_at=instance.created_at,
                    description=instance.name,
                    backend_data=None,
                )
            )
        return ResourceListing(resource_groups=groups, failures=[])

    def delete_resource_group(self, group: ListedResourceGroup) -> None:
        if group.primary_id is None:
            return
        self.api_client.delete_instance(group.primary_id)


class RuncrateInstanceBackendData(CoreModel):
    ssh_key_id: Optional[str] = None

    @classmethod
    def load(cls, raw: Optional[str]) -> "RuncrateInstanceBackendData":
        if raw is None:
            return cls()
        return validate_json_extra_ignore(cls, raw)


def _normalize_locations(regions: Optional[List[str]]) -> Optional[List[str]]:
    if not regions:
        return None
    normalized: list[str] = []
    for region in regions:
        stripped = region.strip()
        if not stripped:
            continue
        normalized.append("global" if stripped.lower() == "global" else stripped)
    return normalized or None


def _build_launch_script(
    *,
    authorized_keys: Optional[List[str]] = None,
    arch: Optional[str] = None,
) -> str:
    """
    Build the boot script appended to Runcrate's VM setup.

    Runcrate attaches one workspace SSH key (`ssh_key_id`) at launch, so any additional project
    and user public keys are installed idempotently into `/root/.ssh/authorized_keys` inside a
    subshell. Runcrate manages host firewall rules via nftables (`runcrate-firewall`) and
    disables ufw, so dstack's ufw reset step is skipped. When systemd is PID 1, `dstack-shim`
    runs as its own systemd service so it survives the boot script unit exiting and never holds
    the setup log pipe open; otherwise it falls back to a detached `nohup` loop.
    """
    commands: List[str] = []
    if authorized_keys:
        key_script = get_add_authorized_keys_script(authorized_keys)
        commands.append(f"(\n{key_script}\n)")
    commands += get_setup_cloud_instance_commands(
        skip_firewall_setup=True,
        firewall_allow_from_subnets=DEFAULT_PRIVATE_SUBNETS,
    )
    commands += get_shim_pre_start_commands(arch=arch)
    commands += _start_shim_commands(get_shim_env(arch=arch))
    return "#!/bin/bash\nset -e\n" + "\n".join(commands) + "\n"


def _start_shim_commands(shim_env: Dict[str, str]) -> List[str]:
    shim_bin = get_dstack_shim_binary_path()
    env_lines = [f"{key}={value}" for key, value in shim_env.items()]
    write_env = "printf '%s\\n' " + " ".join(map(shlex.quote, env_lines))
    unit_lines = [
        "[Unit]",
        "Description=dstack shim",
        "Wants=network-online.target",
        "After=network-online.target docker.service",
        "",
        "[Service]",
        "EnvironmentFile=/etc/dstack-shim.env",
        f"ExecStart={shim_bin}",
        "Restart=always",
        f"RestartSec={DSTACK_SHIM_RESTART_INTERVAL_SECONDS}",
        "",
        "[Install]",
        "WantedBy=multi-user.target",
    ]
    write_unit = "printf '%s\\n' " + " ".join(map(shlex.quote, unit_lines))
    export_lines = [f"export {shlex.quote(f'{key}={value}')}" for key, value in shim_env.items()]
    fallback_body = (
        f"while true; do {shim_bin}; sleep {DSTACK_SHIM_RESTART_INTERVAL_SECONDS}; done"
    )
    fallback_cmd = "; ".join(
        [
            *export_lines,
            f"nohup sh -c {shlex.quote(fallback_body)} >/var/log/dstack-shim.log 2>&1 </dev/null &",
        ]
    )
    return [
        "install -m 600 /dev/null /etc/dstack-shim.env",
        f"{write_env} > /etc/dstack-shim.env",
        "if [ -d /run/systemd/system ]; then",
        f"  {write_unit} > /etc/systemd/system/dstack-shim.service",
        "  systemctl daemon-reload",
        "  systemctl enable --now dstack-shim.service",
        "else",
        f"  {fallback_cmd}",
        "fi",
    ]
