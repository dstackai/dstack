from typing import List, Optional, Type, Union

from dstack._internal.core.backends.base.configurator import Configurator
from dstack._internal.core.errors import BackendNotAvailable
from dstack._internal.core.models.backends.base import BackendType

_CONFIGURATOR_CLASSES: List[Type[Configurator]] = []

try:
    from dstack._internal.core.backends.amddevcloud.configurator import AMDDevCloudConfigurator

    _CONFIGURATOR_CLASSES.append(AMDDevCloudConfigurator)
except ImportError:
    pass

try:
    from dstack._internal.core.backends.aws.configurator import AWSConfigurator

    _CONFIGURATOR_CLASSES.append(AWSConfigurator)
except ImportError:
    pass

try:
    from dstack._internal.core.backends.azure.configurator import AzureConfigurator

    _CONFIGURATOR_CLASSES.append(AzureConfigurator)
except ImportError:
    pass

try:
    from dstack._internal.core.backends.cloudrift.configurator import (
        CloudRiftConfigurator,
    )

    _CONFIGURATOR_CLASSES.append(CloudRiftConfigurator)
except ImportError:
    pass

try:
    from dstack._internal.core.backends.crusoe.configurator import (
        CrusoeConfigurator,
    )

    _CONFIGURATOR_CLASSES.append(CrusoeConfigurator)
except ImportError:
    pass

try:
    from dstack._internal.core.backends.datacrunch.configurator import (
        DataCrunchConfigurator,
    )

    _CONFIGURATOR_CLASSES.append(DataCrunchConfigurator)
except ImportError:
    pass

try:
    from dstack._internal.core.backends.daytona.configurator import DaytonaConfigurator

    _CONFIGURATOR_CLASSES.append(DaytonaConfigurator)
except ImportError:
    pass

try:
    from dstack._internal.core.backends.digitalocean.configurator import (
        DigitalOceanConfigurator,
    )

    _CONFIGURATOR_CLASSES.append(DigitalOceanConfigurator)
except ImportError:
    pass

try:
    from dstack._internal.core.backends.everxcloud.configurator import (
        EverXCloudConfigurator,
    )

    _CONFIGURATOR_CLASSES.append(EverXCloudConfigurator)
except ImportError:
    pass

try:
    from dstack._internal.core.backends.gcp.configurator import GCPConfigurator

    _CONFIGURATOR_CLASSES.append(GCPConfigurator)
except ImportError:
    pass

try:
    from dstack._internal.core.backends.hotaisle.configurator import (
        HotAisleConfigurator,
    )

    _CONFIGURATOR_CLASSES.append(HotAisleConfigurator)
except ImportError:
    pass

try:
    from dstack._internal.core.backends.jarvislabs.configurator import (
        JarvisLabsConfigurator,
    )

    _CONFIGURATOR_CLASSES.append(JarvisLabsConfigurator)
except ImportError:
    pass

try:
    from dstack._internal.core.backends.kubernetes.configurator import (
        KubernetesConfigurator,
    )

    _CONFIGURATOR_CLASSES.append(KubernetesConfigurator)
except ImportError:
    pass

try:
    from dstack._internal.core.backends.lambdalabs.configurator import (
        LambdaConfigurator,
    )

    _CONFIGURATOR_CLASSES.append(LambdaConfigurator)
except ImportError:
    pass

try:
    from dstack._internal.core.backends.lium.configurator import LiumConfigurator

    _CONFIGURATOR_CLASSES.append(LiumConfigurator)
except ImportError:
    pass

try:
    from dstack._internal.core.backends.massedcompute.configurator import MassedComputeConfigurator

    _CONFIGURATOR_CLASSES.append(MassedComputeConfigurator)
except ImportError:
    pass

try:
    from dstack._internal.core.backends.nebius.configurator import (
        NebiusConfigurator,
    )

    _CONFIGURATOR_CLASSES.append(NebiusConfigurator)
except ImportError:
    pass

try:
    from dstack._internal.core.backends.oci.configurator import OCIConfigurator

    _CONFIGURATOR_CLASSES.append(OCIConfigurator)
except ImportError:
    pass

try:
    from dstack._internal.core.backends.runpod.configurator import RunpodConfigurator

    _CONFIGURATOR_CLASSES.append(RunpodConfigurator)
except ImportError:
    pass

try:
    from dstack._internal.core.backends.slurm.configurator import SlurmConfigurator

    _CONFIGURATOR_CLASSES.append(SlurmConfigurator)
except ImportError:
    pass

try:
    from dstack._internal.core.backends.seeweb.configurator import SeewebConfigurator

    _CONFIGURATOR_CLASSES.append(SeewebConfigurator)
except ImportError:
    pass

try:
    from dstack._internal.core.backends.vastai.configurator import VastAIConfigurator

    _CONFIGURATOR_CLASSES.append(VastAIConfigurator)
except ImportError:
    pass

try:
    from dstack._internal.core.backends.verda.configurator import (
        VerdaConfigurator,
    )

    _CONFIGURATOR_CLASSES.append(VerdaConfigurator)
except ImportError:
    pass

try:
    from dstack._internal.core.backends.vultr.configurator import VultrConfigurator

    _CONFIGURATOR_CLASSES.append(VultrConfigurator)
except ImportError:
    pass


_BACKEND_TYPE_TO_CONFIGURATOR_CLASS_MAP = {c.TYPE: c for c in _CONFIGURATOR_CLASSES}
_BACKEND_TYPES = [c.TYPE for c in _CONFIGURATOR_CLASSES]

# Backends that still work but aren't offered when adding a new one.
# TODO: Remove in 0.23 together with the backends.
DEPRECATED_BACKEND_TYPES = [BackendType.DATACRUNCH]


def get_configurator(backend_type: Union[BackendType, str]) -> Optional[Configurator]:
    """
    Returns an available `Configurator` for a given `backend_type`.
    """
    backend_type = BackendType(backend_type)
    configurator_class = _BACKEND_TYPE_TO_CONFIGURATOR_CLASS_MAP.get(backend_type)
    if configurator_class is None:
        return None
    return configurator_class()


def list_available_backend_types() -> List[BackendType]:
    """
    Lists all backend types available on the server.
    """
    return _BACKEND_TYPES


def list_builtin_configurator_classes() -> List[type[Configurator]]:
    """
    Lists all built-in backend configurator classes available on the server.
    """
    return _CONFIGURATOR_CLASSES


def list_builtin_and_registered_configurator_classes() -> List[type[Configurator]]:
    """
    Lists all built-in backend configurator classes available on the server
    and those added with `register_configurator()`.
    """
    return list(_BACKEND_TYPE_TO_CONFIGURATOR_CLASS_MAP.values())


def register_configurator(configurator: Type[Configurator]):
    """
    A hook to for registering new configurators without importing them.
    Can be used to extend dstack functionality.
    """
    _BACKEND_TYPE_TO_CONFIGURATOR_CLASS_MAP[configurator.TYPE] = configurator


def check_backend_type_available(backend_type: BackendType):
    if backend_type not in list_available_backend_types():
        raise BackendNotAvailable(
            f"Backend {backend_type.value} not available."
            " Ensure that backend dependencies are installed."
            f" Available backends: {[b.value for b in list_available_backend_types()]}."
        )
