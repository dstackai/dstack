import json
import shlex
from datetime import datetime
from typing import List, Optional

import gpuhunt
from gpuhunt.providers.everxcloud import EverXCloudProvider

from dstack._internal.core.backends.base.authorized_keys import build_authorized_keys
from dstack._internal.core.backends.base.compute import (
    Compute,
    ComputeWithAllOffersCached,
    ComputeWithResourceListingSupport,
    generate_unique_instance_name_for_job,
    get_dstack_runner_download_url,
    parse_provider_ref_from_name,
)
from dstack._internal.core.backends.base.offers import get_catalog_offers
from dstack._internal.core.backends.everxcloud.api_client import (
    EverXCloudApiClient,
    EverXCloudCapacityError,
)
from dstack._internal.core.backends.everxcloud.models import EverXCloudConfig
from dstack._internal.core.consts import DSTACK_RUNNER_HTTP_PORT
from dstack._internal.core.errors import (
    BackendError,
    BackendInvalidCredentialsError,
    NoCapacityError,
    ProvisioningError,
)
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.backends.orphans import (
    ListedResourceGroup,
    OwnerType,
    ResourceListing,
)
from dstack._internal.core.models.instances import (
    InstanceAvailability,
    InstanceOfferWithAvailability,
    InstanceRuntime,
)
from dstack._internal.core.models.placement import PlacementGroup
from dstack._internal.core.models.runs import Job, JobProvisioningData, Requirements, Run
from dstack._internal.core.models.volumes import Volume
from dstack._internal.utils.common import parse_datetime
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)

MAX_INSTANCE_NAME_LEN = 60
# `image: scratch` is dstack's marker for "no image, run the commands as is". On EverXCloud it
# selects the platform's own `ubuntu-cuda` template: Ubuntu with the NVIDIA stack, Python,
# git, curl, and the platform's SSH server. Any other image, including the default dstack
# image, is started as a custom image.
NO_IMAGE_NAME = "scratch"
NO_IMAGE_TEMPLATE_ID = "ubuntu-cuda"
# The SSH server provided by the platform. EverXCloud instances are containers that expose
# only this port, through a relay, so the runner reuses it instead of starting its own sshd.
PLATFORM_SSH_PORT = 22
# Instances are containers without root, `/usr/local/bin` is not writable.
# `$HOME` is a persistent writable directory (`/workspace`).
RUNNER_DIR = "$HOME/.dstack"
RUNNER_BINARY_PATH = f"{RUNNER_DIR}/bin/dstack-runner"


class EverXCloudCompute(
    ComputeWithAllOffersCached,
    ComputeWithResourceListingSupport,
    Compute,
):
    def __init__(self, config: EverXCloudConfig):
        super().__init__()
        self.config = config
        self.api_client = EverXCloudApiClient(config.creds.api_key)
        self.catalog = gpuhunt.Catalog(balance_resources=False, auto_reload=False)
        self.catalog.add_provider(EverXCloudProvider(api_key=config.creds.api_key))

    def close(self) -> None:
        self.api_client.close()

    def get_all_offers_with_availability(
        self, unallocated_resources: bool
    ) -> List[InstanceOfferWithAvailability]:
        offers = get_catalog_offers(
            backend=BackendType.EVERXCLOUD,
            locations=self.config.regions or None,
            catalog=self.catalog,
        )
        # The catalog lists only offers that are available now
        return [
            offer.with_availability(
                availability=InstanceAvailability.AVAILABLE,
                instance_runtime=InstanceRuntime.RUNNER,
            )
            for offer in offers
        ]

    def run_job(
        self,
        run: Run,
        job: Job,
        instance_offer: InstanceOfferWithAvailability,
        project_name: str,
        project_ssh_public_key: str,
        project_ssh_private_key: str,
        volumes: List[Volume],
        placement_group: Optional[PlacementGroup],
        requirements: Requirements,
        extra_authorized_keys: list[str],
    ) -> JobProvisioningData:
        # EverXCloud instances have no tags, so `provider_ref` is encoded in the instance name
        instance_name = generate_unique_instance_name_for_job(
            run, job, project_name, max_length=MAX_INSTANCE_NAME_LEN, with_provider_ref=True
        )
        authorized_keys = build_authorized_keys(project_ssh_public_key, extra_authorized_keys)
        image_name = job.job_spec.image_name
        use_template = image_name == NO_IMAGE_NAME
        try:
            instance = self.api_client.create_instance(
                offer_id=instance_offer.instance.name,
                price_micro=_get_price_micro(instance_offer),
                ssh_key_id=self.api_client.ensure_ssh_key(project_ssh_public_key),
                name=instance_name,
                template_id=NO_IMAGE_TEMPLATE_ID if use_template else None,
                custom_image=None if use_template else image_name,
                startup_script=get_runner_startup_script(authorized_keys),
                interruptible=instance_offer.instance.resources.spot,
            )
        except EverXCloudCapacityError as e:
            raise NoCapacityError(str(e)) from e
        return JobProvisioningData(
            backend=instance_offer.backend,
            instance_type=instance_offer.instance,
            instance_id=instance["id"],
            hostname=None,
            internal_ip=None,
            region=instance_offer.region,
            price=instance_offer.price,
            username="ubuntu",
            ssh_port=None,
            # The runner runs directly in the instance container, there is no shim
            dockerized=False,
            ssh_proxy=None,
            # Keys of the user, attached once the instance is running (see
            # `update_provisioning_data`). The project key is registered at launch.
            backend_data=json.dumps(
                {"user_keys": [k for k in authorized_keys if k != project_ssh_public_key]}
            ),
        )

    def update_provisioning_data(
        self,
        provisioning_data: JobProvisioningData,
        project_ssh_public_key: str,
        project_ssh_private_key: str,
    ):
        instance = self.api_client.get_instance(provisioning_data.instance_id)
        if instance is None:
            raise ProvisioningError(f"Instance {provisioning_data.instance_id} not found")
        state = instance["state"]
        if state in ("failed", "terminated", "terminating", "preempted"):
            raise ProvisioningError(
                f"Instance is {state}: {instance.get('failure_reason') or 'no reason given'}"
            )
        ssh = instance.get("ssh")
        if state != "running" or not ssh:
            return
        self._attach_user_keys(provisioning_data)
        provisioning_data.hostname = ssh["host"]
        provisioning_data.ssh_port = ssh["port"]
        provisioning_data.username = ssh.get("user") or provisioning_data.username

    def _attach_user_keys(self, provisioning_data: JobProvisioningData) -> None:
        """
        Lets the user connect to the instance (`dstack attach`, `dstack ssh`) with their own key.
        Never fails the run: the platform may refuse, e.g., for custom images or API keys without
        the `ssh_keys:write` scope.
        """
        try:
            user_keys = json.loads(provisioning_data.backend_data or "{}").get("user_keys", [])
            for user_key in user_keys:
                self.api_client.add_instance_ssh_key(
                    provisioning_data.instance_id, self.api_client.ensure_ssh_key(user_key)
                )
        except (BackendError, BackendInvalidCredentialsError, ValueError) as e:
            logger.warning(
                "Could not attach the user SSH key to EverXCloud instance %s,"
                " `dstack attach` and `dstack ssh` may be unavailable: %s",
                provisioning_data.instance_id,
                e,
            )

    def terminate_instance(
        self, instance_id: str, region: str, backend_data: Optional[str] = None
    ):
        self.api_client.delete_instance(instance_id)

    def list_resource_groups(self) -> ResourceListing:
        resource_groups = []
        for instance in self.api_client.list_instances(name_prefix="dstack-"):
            if instance["state"] in ("terminated", "terminating"):
                continue
            provider_ref = parse_provider_ref_from_name(instance["name"])
            if provider_ref is None:
                continue
            resource_groups.append(
                ListedResourceGroup(
                    backend=BackendType.EVERXCLOUD,
                    owner_type=OwnerType.INSTANCE,
                    provider_ref=provider_ref,
                    primary_id=instance["id"],
                    region=instance.get("region"),
                    created_at=_parse_created_at(instance),
                    description=f"instance {instance['id']}",
                    backend_data=None,
                )
            )
        return ResourceListing(resource_groups=resource_groups, failures=[])

    def delete_resource_group(self, group: ListedResourceGroup) -> None:
        if group.primary_id is None:
            return
        self.api_client.delete_instance(group.primary_id)


def get_runner_startup_script(authorized_keys: List[str]) -> str:
    """
    A startup script that downloads and starts `dstack-runner` as a regular user, with the
    platform's SSH server (`--external-sshd`) instead of the runner's own sshd. It does not
    install packages: the instance has no root.
    """
    # `$HOME` is expanded by the shell, so the paths are double-quoted, not `shlex.quote`d
    command = (
        f'"{RUNNER_BINARY_PATH}" --log-level 6 start --temp-dir "{RUNNER_DIR}/runner"'
        f" --http-port {DSTACK_RUNNER_HTTP_PORT} --ssh-port {PLATFORM_SSH_PORT}"
        f' --external-sshd --dstack-dir "{RUNNER_DIR}"'
    )
    for authorized_key in authorized_keys:
        command += f" --ssh-authorized-key {shlex.quote(authorized_key)}"
    url = get_dstack_runner_download_url()
    lines = [
        "#!/bin/bash",
        "set -e",
        f'mkdir -p "{RUNNER_DIR}/bin"',
        f'curl --connect-timeout 60 --max-time 240 --retry 1 -fsSL --output "{RUNNER_BINARY_PATH}" {shlex.quote(url)}',
        f'chmod +x "{RUNNER_BINARY_PATH}"',
        f'nohup setsid {command} > "{RUNNER_DIR}/runner.log" 2>&1 < /dev/null &',
    ]
    return "\n".join(lines) + "\n"


def _get_price_micro(offer: InstanceOfferWithAvailability) -> int:
    backend_data = offer.backend_data
    if isinstance(backend_data, dict) and backend_data.get("price_micro") is not None:
        return int(backend_data["price_micro"])
    return round(offer.price * 1_000_000)


def _parse_created_at(instance: dict) -> Optional[datetime]:
    try:
        return parse_datetime(instance["created_at"])
    except (KeyError, ValueError, TypeError):
        logger.warning("Failed to parse created_at of EverXCloud instance %s", instance.get("id"))
        return None
