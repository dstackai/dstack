import re

from verda import VerdaClient

from dstack._internal.core.backends.base.compute import (
    ComputeWithVolumeSupport,
    generate_unique_volume_name,
)
from dstack._internal.core.backends.verda.api_client import VerdaVolume, VerdaVolumeClient
from dstack._internal.core.backends.verda.models import VerdaConfig
from dstack._internal.core.errors import ComputeError
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.runs import JobProvisioningData
from dstack._internal.core.models.volumes import (
    VerdaVolumeConfiguration,
    Volume,
    VolumeAttachmentData,
    VolumeProvisioningData,
)
from dstack._internal.utils.common import get_or_error
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)


class VerdaSharedFilesystemSupport(ComputeWithVolumeSupport):
    client: VerdaClient
    config: VerdaConfig
    storage: VerdaVolumeClient

    def register_volume(self, volume: Volume) -> VolumeProvisioningData:
        config = self._check_sfs(volume)
        disk = self.storage.get(get_or_error(config.volume_id))
        return _provisioning_data(disk, config.region)

    def create_volume(self, volume: Volume) -> VolumeProvisioningData:
        config = self._check_sfs(volume)
        volume_id = self.storage.create_shared_filesystem(
            name=generate_unique_volume_name(volume),
            size=config.size_gb,
            region=config.region,
        )
        return VolumeProvisioningData(
            backend=BackendType.VERDA, volume_id=volume_id, size_gb=config.size_gb
        )

    def delete_volume(self, volume: Volume) -> None:
        if volume.external:
            return

        disk = self.storage.get(get_or_error(volume.volume_id))
        _validate(disk, volume.get_region())
        if disk.instances or disk.instance_id:
            raise ComputeError("Verda filesystem is still shared")
        self.client.volumes.delete(disk.id, is_permanent=True)

    def attach_volume(
        self, volume: Volume, provisioning_data: JobProvisioningData
    ) -> VolumeAttachmentData:
        self._check_sfs(volume)
        disk = self.storage.get(get_or_error(volume.volume_id))
        _validate(disk, provisioning_data.region)

        instance_id = provisioning_data.instance_id
        attached = disk.attached_to(instance_id)
        try:
            if not attached:
                self.storage.set_access(disk.id, instance_id, True)

            if not attached or not disk.pseudo_path:
                disk = self.storage.wait(
                    disk.id, lambda d: d.attached_to(instance_id) and bool(d.pseudo_path)
                )
                _validate(disk, provisioning_data.region)

            if not re.fullmatch(r"/?[a-zA-Z0-9_-]+", disk.pseudo_path or ""):
                raise ComputeError("Invalid Verda filesystem export path")
        except Exception:
            if not attached:
                try:
                    self.storage.set_access(disk.id, instance_id, False)
                except Exception:
                    logger.exception(
                        "Failed to revoke Verda SFS %s access for instance %s",
                        disk.id,
                        instance_id,
                    )
            raise

        return VolumeAttachmentData(
            nfs_source=f"nfs.{disk.location.lower()}.datacrunch.io:{disk.pseudo_path}"
        )

    def detach_volume(
        self, volume: Volume, provisioning_data: JobProvisioningData, force: bool = False
    ) -> None:
        disk = self.storage.get(get_or_error(volume.volume_id))
        _validate(disk, provisioning_data.region)
        if disk.attached_to(provisioning_data.instance_id):
            self.storage.set_access(disk.id, provisioning_data.instance_id, False)

    def is_volume_detached(self, volume: Volume, provisioning_data: JobProvisioningData) -> bool:
        return not self.storage.get(get_or_error(volume.volume_id)).attached_to(
            provisioning_data.instance_id
        )

    def _check_sfs(self, volume: Volume) -> VerdaVolumeConfiguration:
        config = volume.configuration
        if not isinstance(config, VerdaVolumeConfiguration):
            raise ComputeError("Expected a Verda volume")
        if not self.config.sfs_enabled:
            raise ComputeError("Verda shared filesystems are disabled")
        if self.config.regions and config.region not in self.config.regions:
            raise ComputeError("Verda filesystem region is disabled")
        return config


def _validate(disk: VerdaVolume, region: str) -> None:
    if (
        disk.is_os_volume
        or disk.type not in {"NVMe_Shared", "HDD_Shared"}
        or disk.location.lower() != region.lower()
        or not re.fullmatch(r"[a-zA-Z0-9-]+", disk.location)
    ):
        raise ComputeError("Expected a Verda shared filesystem in the instance region")


def _provisioning_data(disk: VerdaVolume, region: str) -> VolumeProvisioningData:
    _validate(disk, region)
    return VolumeProvisioningData(backend=BackendType.VERDA, volume_id=disk.id, size_gb=disk.size)
