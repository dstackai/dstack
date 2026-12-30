from dstack._internal.core.backends.base.backend import Backend
from dstack._internal.core.backends.everxcloud.compute import EverXCloudCompute
from dstack._internal.core.backends.everxcloud.models import EverXCloudConfig
from dstack._internal.core.models.backends.base import BackendType


class EverXCloudBackend(Backend):
    TYPE = BackendType.EVERXCLOUD
    COMPUTE_CLASS = EverXCloudCompute

    def __init__(self, config: EverXCloudConfig):
        self.config = config
        self._compute = EverXCloudCompute(self.config)

    def compute(self) -> EverXCloudCompute:
        return self._compute
