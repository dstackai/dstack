"""Things stored in BaseProxyRepo implementations."""

from datetime import datetime
from functools import cached_property
from typing import Annotated, Any, Iterable, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, model_validator

from dstack._internal.core.models.instances import SSHConnectionParams
from dstack._internal.proxy.lib.const import DEFAULT_SERVICE_READ_TIMEOUT
from dstack._internal.proxy.lib.errors import UnexpectedProxyError
from dstack._internal.utils import ssh as ssh_utils


# Models should be immutable so that they can be stored in memory and safely shared by
# coroutines without copying on every read operation.
class ImmutableModel(BaseModel):
    model_config = ConfigDict(frozen=True)


class Replica(ImmutableModel):
    id: str
    app_port: int
    ssh_destination: str
    ssh_port: int
    ssh_private_key: Optional[str] = None
    """The key for `ssh_destination`. `None` means the service project's key, which is the case
    in-server and for replicas registered on gateways by pre-0.22.10 servers."""
    ssh_proxy: Optional[SSHConnectionParams] = None
    ssh_proxy_private_key: Optional[str] = None
    "`None` means the same key as for `ssh_destination`"
    # SSH fleet proxy_jump.
    # TODO: Rename ssh_head_proxy* to ssh_proxy_jump* while preserving gateway state/API compatibility.
    ssh_head_proxy: Optional[SSHConnectionParams] = None
    ssh_head_proxy_private_key: Optional[str] = None
    internal_ip: Optional[str] = None

    @cached_property
    def ssh_proxy_jump_public_key(self) -> Optional[str]:
        if self.ssh_head_proxy_private_key is None:
            return None
        return ssh_utils.get_public_key_from_private_key(self.ssh_head_proxy_private_key)


class IPAddressPartitioningKey(ImmutableModel):
    type: Literal["ip_address"] = "ip_address"


class HeaderPartitioningKey(ImmutableModel):
    type: Literal["header"] = "header"
    header: Annotated[str, Field(pattern=r"^[a-zA-Z0-9-_]+$")]  # prevent Nginx config injection


class RateLimit(ImmutableModel):
    prefix: Annotated[str, Field(pattern=r"^/[^\s\\{}]*$")]  # prevent Nginx config injection
    key: Annotated[
        Union[IPAddressPartitioningKey, HeaderPartitioningKey],
        Field(discriminator="type"),
    ]
    rps: float
    burst: int


class Service(ImmutableModel):
    id: Optional[str] = None
    """Can temporarily be `None` for services registered before 0.21.0"""
    project_name: str
    run_name: str
    domain: Optional[str] = None  # only used on gateways
    https: Optional[bool] = None  # only used on gateways
    rate_limits: tuple[RateLimit, ...] = ()  # only used on gateways
    auth: bool
    client_max_body_size: int  # only enforced on gateways
    strip_prefix: bool = True  # only used in-server
    replicas: tuple[Replica, ...]
    has_router_replica: bool = False
    cors_enabled: bool = False  # only used on gateways; enabled for openai-format models
    proxy_buffering: bool = True
    """Only used on gateways. Disabled for services with a model so that streamed responses
    reach the client as the replica emits them."""
    read_timeout: int = DEFAULT_SERVICE_READ_TIMEOUT
    """Seconds to wait for data from a replica between two successive reads."""

    @model_validator(mode="before")
    @classmethod
    def _ignore_router(cls, data: Any) -> Any:
        """Ignore the dropped `router` field for compatibility with 0.19.38-0.21.3 state files."""
        if isinstance(data, dict) and "router" in data:
            data = {k: v for k, v in data.items() if k != "router"}
        return data

    @property
    def domain_safe(self) -> str:
        if self.domain is None:
            raise UnexpectedProxyError(f"domain unexpectedly missing for service {self.fmt()}")
        return self.domain

    @property
    def https_safe(self) -> bool:
        if self.https is None:
            raise UnexpectedProxyError(f"https unexpectedly missing for service {self.fmt()}")
        return self.https

    def with_replicas(self, new_replicas: Iterable[Replica]) -> "Service":
        return Service(**{**self.model_dump(), "replicas": tuple(new_replicas)})

    def with_id(self, new_id: str) -> "Service":
        return Service(**{**self.model_dump(), "id": new_id})

    def find_replica(self, replica_id: str) -> Optional[Replica]:
        for replica in self.replicas:
            if replica.id == replica_id:
                return replica
        return None

    def fmt(self) -> str:
        return f"{self.project_name}/{self.run_name}"


class Project(ImmutableModel):
    name: str
    ssh_private_key: str


class TGIChatModelFormat(ImmutableModel):
    format: Literal["tgi"] = "tgi"
    chat_template: str
    eos_token: str


class OpenAIChatModelFormat(ImmutableModel):
    format: Literal["openai"] = "openai"
    prefix: str


AnyModelFormat = Union[TGIChatModelFormat, OpenAIChatModelFormat]


class ChatModel(ImmutableModel):
    project_name: str
    name: str
    created_at: datetime
    run_name: str
    format_spec: Annotated[AnyModelFormat, Field(discriminator="format")]
    export_id: Optional[str] = None
    """Only set on gateways, for a model that a project imports: the export that the model
    comes through. `project_name` and `run_name` are then the exporter project's."""
