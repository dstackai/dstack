from datetime import timedelta

from dstack._internal.core.models.backends.base import BackendType


def get_provisioning_timeout(backend_type: BackendType, instance_type_name: str) -> timedelta:
    """
    This timeout refers to the max time between requesting instance creation and the instance becoming ready to accept jobs.
    For container-based backends, this also includes the image pulling time.
    """
    if backend_type == BackendType.LAMBDA:
        return timedelta(minutes=30)
    if backend_type == BackendType.CLOUDRIFT:
        # CloudRift may download a large VM image before booting and starting the shim.
        return timedelta(minutes=30)
    if backend_type == BackendType.EVERXCLOUD:
        # Custom images are pulled on the host, the default dstack image is several GB
        return timedelta(minutes=20)
    if backend_type == BackendType.RUNPOD:
        return timedelta(minutes=20)
    if backend_type == BackendType.DAYTONA:
        return timedelta(minutes=20)
    if backend_type == BackendType.SEEWEB:
        # Seeweb GPU servers install drivers/Docker on first boot, which can exceed 10 minutes.
        return timedelta(minutes=20)
    if backend_type == BackendType.KUBERNETES:
        return timedelta(minutes=20)
    if backend_type == BackendType.SLURM:
        return timedelta(minutes=20)
    if backend_type == BackendType.OCI and instance_type_name.startswith("BM."):
        return timedelta(minutes=20)
    if backend_type == BackendType.VULTR and instance_type_name.startswith("vbm"):
        return timedelta(minutes=55)
    if backend_type == BackendType.GCP and instance_type_name == "a4-highgpu-8g":
        return timedelta(minutes=16)
    return timedelta(minutes=10)
