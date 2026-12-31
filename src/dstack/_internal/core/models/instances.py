import datetime
from enum import Enum
from typing import Any, Dict, List, Optional
from uuid import UUID

import gpuhunt
from pydantic import model_validator

from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.common import (
    CoreModel,
    FrozenCoreModel,
)
from dstack._internal.core.models.envs import Env
from dstack._internal.core.models.health import HealthStatus
from dstack._internal.core.models.volumes import Volume
from dstack._internal.utils.common import format_mib_as_gb, pretty_resources
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)


class Gpu(CoreModel):
    name: str
    memory_mib: int
    vendor: Optional[gpuhunt.AcceleratorVendor] = None
    """`vendor` is declared as optional, but the root validator always sets a value.
    `assert gpu.vendor is not None` should be a safe type narrowing.
    """

    @model_validator(mode="before")
    @classmethod
    def validate_name_and_vendor(cls, values):
        is_tpu = False
        name = values.get("name")
        if name and name.startswith("tpu-"):
            is_tpu = True
            values["name"] = name[4:]
        vendor = values.get("vendor")
        if vendor is None:
            if is_tpu:
                values["vendor"] = gpuhunt.AcceleratorVendor.GOOGLE
            else:
                values["vendor"] = gpuhunt.AcceleratorVendor.NVIDIA
        else:
            values["vendor"] = gpuhunt.AcceleratorVendor.cast(vendor)
        return values


class GpuDriverInfo(CoreModel):
    vendor: Optional[gpuhunt.AcceleratorVendor] = None
    """`vendor` is not set on hosts where shim could not detect it."""
    version: str


class Disk(CoreModel):
    size_mib: int
    """`size_mib=0` has a special meaning -- size is unknown"""


class Resources(CoreModel):
    cpus: int
    memory_mib: int
    gpus: List[Gpu]
    spot: bool
    disk: Disk = Disk(size_mib=102400)
    """`disk` defaults to 100GB for backward compatibility."""
    cpu_arch: Optional[gpuhunt.CPUArchitecture] = None
    # TODO: remove `description` in 0.22.
    description: str = ""
    """Never set by the server since 0.21. Kept because pre-0.21 clients echo it back inside
    `current_resource` on apply, and requests reject extra fields.
    """

    def pretty_format(self, include_spot: bool = False, gpu_only: bool = False) -> str:
        return Resources._pretty_format(
            self.cpus,
            self.cpu_arch,
            self.memory_mib,
            self.disk.size_mib,
            self.gpus,
            self.spot,
            include_spot,
            gpu_only,
        )

    @staticmethod
    def _pretty_format(
        cpus: int,
        cpu_arch: Optional[gpuhunt.CPUArchitecture],
        memory_mib: int,
        disk_size_mib: int,
        gpus: List[Gpu],
        spot: bool,
        include_spot: bool = False,
        gpu_only: bool = False,
    ) -> str:
        if gpu_only:
            if not gpus:
                return "-"
            gpu = gpus[0]
            gpu_resources = {
                "gpu_name": gpu.name,
                "gpu_count": len(gpus),
            }
            if gpu.memory_mib > 0:
                gpu_resources["gpu_memory"] = format_mib_as_gb(gpu.memory_mib)
            output = pretty_resources(**gpu_resources)
            if include_spot and spot:
                output += " (spot)"
            return output

        resources = {}
        if cpus > 0:
            resources["cpus"] = cpus
            resources["cpu_arch"] = cpu_arch
        if memory_mib > 0:
            resources["memory"] = format_mib_as_gb(memory_mib)
        if disk_size_mib > 0:
            resources["disk_size"] = format_mib_as_gb(disk_size_mib)
        if gpus:
            gpu = gpus[0]
            resources["gpu_name"] = gpu.name
            resources["gpu_count"] = len(gpus)
            if gpu.memory_mib > 0:
                resources["gpu_memory"] = format_mib_as_gb(gpu.memory_mib)
        output = pretty_resources(**resources)
        if include_spot and spot:
            output += " (spot)"
        return output


class InstanceType(CoreModel):
    name: str
    resources: Resources


class SSHConnectionParams(FrozenCoreModel):
    hostname: str
    username: str
    port: int


class SSHKey(CoreModel):
    public: str
    private: Optional[str] = None


class RemoteConnectionInfo(CoreModel):
    host: str
    port: int
    ssh_user: str
    ssh_keys: List[SSHKey]
    ssh_proxy: Optional[SSHConnectionParams] = None
    ssh_proxy_keys: Optional[list[SSHKey]] = None
    env: Env = Env()


class InstanceConfiguration(CoreModel):
    project_name: str
    instance_name: str
    user: str
    """`user` stores the dstack user name."""
    ssh_keys: List[SSHKey]
    instance_id: Optional[str] = None
    reservation: Optional[str] = None
    max_price: Optional[float] = None
    """`max_price` is the price per hour above which the provider should interrupt a spot instance.
    Backends that support it return the limit they set as `JobProvisioningData.max_price`.
    """
    volumes: Optional[List[Volume]] = None
    tags: Optional[Dict[str, str]] = None
    provider_ref: Optional[str] = None
    """`provider_ref` is set on provider resources created for this instance to identify orphaned resources.
    """

    def get_public_keys(self) -> List[str]:
        return [ssh_key.public.strip() for ssh_key in self.ssh_keys]


class InstanceRuntime(Enum):
    SHIM = "shim"
    RUNNER = "runner"


class InstanceAvailability(Enum):
    UNKNOWN = "unknown"
    AVAILABLE = "available"
    NOT_AVAILABLE = "not_available"
    NO_QUOTA = "no_quota"
    NO_BALANCE = "no_balance"
    """`NO_BALANCE` is used for dstack Sky."""
    IDLE = "idle"
    BUSY = "busy"

    def is_available(self) -> bool:
        return self in {
            InstanceAvailability.UNKNOWN,
            InstanceAvailability.AVAILABLE,
            InstanceAvailability.IDLE,
        }


class InstanceOffer(CoreModel):
    backend: BackendType
    instance: InstanceType
    region: str
    price: float
    backend_data: dict[str, Any] = {}

    def with_availability(self, **kwargs) -> "InstanceOfferWithAvailability":
        """Convert to InstanceOfferWithAvailability without re-serializing/re-validating fields.
        The result shares nested objects with self. This is generally safe because callers
        discard the original InstanceOffer after conversion."""
        return InstanceOfferWithAvailability.model_construct(**{**self.__dict__, **kwargs})


class InstanceOfferWithAvailability(InstanceOffer):
    availability: InstanceAvailability
    availability_zones: Optional[List[str]] = None
    availability_zone_prices: Optional[Dict[str, float]] = None
    """The price in each availability zone, if the price depends on the zone, e.g. AWS spot.
    `price` is one of these prices, so code that changes `price` must change them the same way.
    The server uses it only to show the price range, see `get_price_range()`.
    """
    instance_runtime: InstanceRuntime = InstanceRuntime.SHIM
    blocks: int = 1
    total_blocks: int = 1

    def get_price_range(self) -> tuple[float, float]:
        """
        Returns the lowest and the highest price the instance can cost: the prices of
        `availability_zones` if the price depends on the zone, `price` otherwise.
        """
        zone_prices = self.availability_zone_prices or {}
        prices = [zone_prices[z] for z in self.availability_zones or [] if z in zone_prices]
        if len(prices) == 0:
            return self.price, self.price
        return min(prices), max(prices)


class InstanceStatus(str, Enum):
    PENDING = "pending"
    PROVISIONING = "provisioning"
    IDLE = "idle"
    BUSY = "busy"
    TERMINATING = "terminating"
    TERMINATED = "terminated"

    def is_available(self) -> bool:
        return self in (
            self.IDLE,
            self.BUSY,
        )

    def is_active(self) -> bool:
        return self not in self.finished_statuses()

    @classmethod
    def finished_statuses(cls) -> List["InstanceStatus"]:
        return [cls.TERMINATING, cls.TERMINATED]


class InstanceTerminationReason(str, Enum):
    TERMINATED_BY_USER = "terminated_by_user"
    IDLE_TIMEOUT = "idle_timeout"
    PROVISIONING_TIMEOUT = "provisioning_timeout"
    NO_CAPACITY = "no_capacity"
    PREEMPTED = "preempted"
    ERROR = "error"
    JOB_FINISHED = "job_finished"
    UNREACHABLE = "unreachable"
    NO_OFFERS = "no_offers"
    MASTER_FAILED = "master_failed"
    MAX_INSTANCES_LIMIT = "max_instances_limit"
    FLEET_SPEC_MISMATCH = "fleet_spec_mismatch"
    NO_BALANCE = "no_balance"
    """`NO_BALANCE` is used in dstack Sky."""

    @classmethod
    def from_legacy_str(cls, v: str) -> "InstanceTerminationReason":
        """
        Convert legacy termination reason string to relevant termination reason enum.

        dstack versions prior to 0.20.1 represented instance termination reasons as raw
        strings. Such strings may still be stored in the database.
        """

        if v == "Idle timeout":
            return cls.IDLE_TIMEOUT
        if v in (
            "Instance has not become running in time",
            "Provisioning timeout expired",
            "Proivisioning timeout expired",  # typo is intentional
            "The proivisioning timeout expired",  # typo is intentional
        ):
            return cls.PROVISIONING_TIMEOUT
        if v in (
            "Unsupported private SSH key type",
            "Failed to locate internal IP address on the given network",
            "Specified internal IP not found among instance interfaces",
            "Cannot split into blocks",
            "Backend not available",
            "Error while waiting for instance to become running",
            "Empty profile, requirements or instance_configuration",
            "Unable to locate the internal ip-address for the given network",
            "Private SSH key is encrypted, password required",
            "Cannot parse private key, key type is not supported",
        ) or v.startswith("Error to parse profile, requirements or instance_configuration:"):
            return cls.ERROR
        if v in (
            "All offers failed",
            "No offers found",
            "There were no offers found",
            "Retry duration expired",
            "The retry's duration expired",
        ):
            return cls.NO_OFFERS
        if v == "Master instance failed to start":
            return cls.MASTER_FAILED
        if v == "Instance job finished":
            return cls.JOB_FINISHED
        if v == "Termination deadline":
            return cls.UNREACHABLE
        if v == "Fleet has too many instances":
            return cls.MAX_INSTANCES_LIMIT
        if v == "Low account balance":
            return cls.NO_BALANCE
        logger.warning("Unexpected instance termination reason string: %r", v)
        return cls.ERROR


class InstanceUser(CoreModel):
    project_name: str
    user: str


class Instance(CoreModel):
    id: UUID
    project_name: str
    backend: Optional[BackendType] = None
    instance_type: Optional[InstanceType] = None
    name: str
    fleet_id: Optional[UUID] = None
    fleet_name: Optional[str] = None
    instance_num: int
    job_name: Optional[str] = None
    """`job_name` is deprecated and always `None` because an instance can have more than one job."""
    hostname: Optional[str] = None
    status: InstanceStatus
    unreachable: bool = False
    drain: bool = False
    """If `drain` is `True`, the instance gets no new jobs, and its running jobs are interrupted.
    `BUSY` is shown as `draining` and `IDLE` as `drained`. These are not new statuses,
    since old clients would fail to parse them.
    """
    health_status: HealthStatus = HealthStatus.HEALTHY
    termination_reason: Optional[str] = None
    """`termination_reason` stores `InstanceTerminationReason`.
    `str` allows adding new enum members without breaking compatibility with old clients.
    """
    termination_reason_message: Optional[str] = None
    created: datetime.datetime
    finished_at: Optional[datetime.datetime] = None
    region: Optional[str] = None
    availability_zone: Optional[str] = None
    price: Optional[float] = None
    total_blocks: Optional[int] = None
    busy_blocks: int = 0
    gpu_driver: Optional[GpuDriverInfo] = None
    """`gpu_driver` is the accelerator driver installed on the host, when known."""
    users: List[InstanceUser] = []
    """`users` are the users whose runs use the instance. If the user who requests the instance is
    not a global admin or a member of its project, only the users from the user's own projects
    are included."""
