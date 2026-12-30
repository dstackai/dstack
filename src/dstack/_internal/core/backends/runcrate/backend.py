from dstack._internal.core.backends.base.backend import Backend
from dstack._internal.core.backends.runcrate.compute import RuncrateCompute
from dstack._internal.core.backends.runcrate.models import RuncrateConfig
from dstack._internal.core.models.backends.base import BackendType


class RuncrateBackend(Backend):
    TYPE = BackendType.RUNCRATE
    COMPUTE_CLASS = RuncrateCompute

    def __init__(self, config: RuncrateConfig):
        self.config = config
        self._compute = RuncrateCompute(self.config)

    def compute(self) -> RuncrateCompute:
        return self._compute
