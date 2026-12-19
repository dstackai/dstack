from verda import VerdaClient

from dstack._internal.core.backends.base.compute import (
    ComputeWithResourceListingSupport,
    parse_provider_ref_from_name,
)
from dstack._internal.core.backends.verda.api_client import VerdaVolume, VerdaVolumeClient
from dstack._internal.core.backends.verda.models import VerdaConfig
from dstack._internal.core.errors import ComputeError, NotYetTerminated
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.backends.orphans import (
    ListedResourceGroup,
    OwnerType,
    ResourceListing,
)
from dstack._internal.utils.common import get_or_error
from dstack._internal.utils.ssh import get_public_key_fingerprint


class VerdaBootVolumeSupport(ComputeWithResourceListingSupport):
    client: VerdaClient
    config: VerdaConfig
    storage: VerdaVolumeClient
    backend_type: BackendType

    def get_donor(self, name: str) -> VerdaVolume:
        spec = (self.config.boot_volumes or {}).get(name)
        if spec is None:
            raise ComputeError(f"Unknown Verda boot volume {name}")

        disk = self.storage.get(spec.volume_id)
        if not disk.is_os_volume or disk.status != "detached" or disk.location != spec.region:
            raise ComputeError(f"Verda donor {name} is unavailable in {spec.region}")
        return disk

    def clone_boot_volume(
        self, name: str, hostname: str, region: str, size: int, keys: list[str]
    ) -> str:
        donor = self.get_donor(name)
        spec = get_or_error(self.config.boot_volumes)[name]
        if donor.location != region or donor.size != size:
            raise ComputeError("Verda boot volume no longer matches the offer")
        if len(keys) != 1 or get_public_key_fingerprint(keys[0]) != spec.ssh_fingerprint:
            raise ComputeError("Project SSH key does not match Verda donor")

        clone_id = self.storage.clone(donor.id, hostname + "-boot")
        clone = self.storage.wait(clone_id, lambda disk: disk.status == "detached")
        if (
            not self._is_clone(clone)
            or clone.location != region
            or clone.name != hostname + "-boot"
        ):
            raise ComputeError("Unexpected Verda boot clone")
        return clone_id

    def list_resource_groups(self) -> ResourceListing:
        groups = []
        disks = [disk for disk in self.storage.list() if self._is_clone(disk)]
        if not disks:
            return ResourceListing(resource_groups=[])

        instances = {vm.os_volume_id: vm for vm in self.client.instances.get()}
        for disk in disks:
            hostname = disk.name.removesuffix("-boot")
            ref = parse_provider_ref_from_name(hostname)
            if ref is None:
                continue

            vm = instances.get(disk.id)
            if vm and vm.hostname != hostname:
                continue
            if not vm and (disk.status != "detached" or disk.instances or disk.instance_id):
                continue

            groups.append(
                ListedResourceGroup(
                    backend=self.backend_type,
                    owner_type=OwnerType.INSTANCE,
                    provider_ref=ref,
                    primary_id=vm.id if vm else None,
                    region=disk.location,
                    created_at=None,
                    description=f"Verda boot clone {disk.id}",
                    backend_data=disk.id,
                )
            )

        return ResourceListing(resource_groups=groups)

    def delete_resource_group(self, group: ListedResourceGroup) -> None:
        disk = self.storage.get(get_or_error(group.backend_data))
        hostname = disk.name.removesuffix("-boot")
        if (
            not self._is_clone(disk)
            or parse_provider_ref_from_name(hostname) != group.provider_ref
        ):
            raise ComputeError("Verda boot clone ownership changed")

        if group.primary_id:
            vm = self.client.instances.get_by_id(group.primary_id)
            if vm.os_volume_id != disk.id or vm.hostname != hostname:
                raise ComputeError("Verda instance ownership changed")
            self.client.instances.action(
                id_list=[vm.id], action="delete", volume_ids=[disk.id], delete_permanently=True
            )
            raise NotYetTerminated("Waiting for Verda instance deletion")

        if disk.status != "detached" or disk.instances or disk.instance_id:
            raise NotYetTerminated("Waiting for Verda boot clone to detach")
        self.client.volumes.delete(disk.id, is_permanent=True)

    def _is_clone(self, disk: VerdaVolume) -> bool:
        return (
            disk.is_os_volume and disk.name.endswith("-boot") and not self.config.is_donor(disk.id)
        )
