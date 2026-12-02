from typing import Annotated, Literal, Optional, Union

from pydantic import BaseModel, Field

from dstack._internal.core.models.instances import SSHConnectionParams
from dstack._internal.proxy.lib.const import DEFAULT_SERVICE_READ_TIMEOUT
from dstack._internal.proxy.lib.models import RateLimit


class BaseChatModel(BaseModel):
    type: Literal["chat"]
    name: str
    format: str


class TGIChatModel(BaseChatModel):
    format: Literal["tgi"]
    chat_template: str
    eos_token: str


class OpenAIChatModel(BaseChatModel):
    format: Literal["openai"]
    prefix: str


ChatModel = Annotated[Union[TGIChatModel, OpenAIChatModel], Field(discriminator="format")]
AnyModel = Union[ChatModel]  # embeddings and etc.


class OpenAIOptions(BaseModel):
    model: AnyModel


class Options(BaseModel):
    openai: Optional[OpenAIOptions] = None


class RegisterServiceRequest(BaseModel):
    id: Optional[str] = None
    """Only optional for compatibility with pre-0.21.0 callers"""
    run_name: str
    domain: str
    https: bool
    auth: bool
    client_max_body_size: int
    options: Options
    ssh_private_key: Optional[str] = None
    """The project key. Only used for replicas registered without their own key.
    Not sent to gateways of other projects."""
    rate_limits: tuple[RateLimit, ...] = ()
    has_router_replica: bool = False
    read_timeout: int = DEFAULT_SERVICE_READ_TIMEOUT


class SetServiceIdRequest(BaseModel):
    id: str


class RegisterReplicaRequest(BaseModel):
    job_id: str
    app_port: int
    ssh_host: str
    ssh_port: int
    ssh_private_key: Optional[str] = None
    """The key for `ssh_host` and, unless `ssh_proxy_private_key` is set, for `ssh_proxy`.
    `None` from pre-0.22.10 servers, which rely on the project key sent with the service."""
    ssh_proxy: Optional[SSHConnectionParams] = None
    ssh_proxy_private_key: Optional[str] = None
    # TODO: Rename ssh_head_proxy* to ssh_proxy_jump* while preserving registration API compatibility.
    ssh_head_proxy: Optional[SSHConnectionParams] = None
    ssh_head_proxy_private_key: Optional[str] = None
    internal_ip: Optional[str] = None


class RegisterEntrypointRequest(BaseModel):
    domain: str
    https: bool
    read_timeout: int = DEFAULT_SERVICE_READ_TIMEOUT


class RegisterImportRequest(BaseModel):
    export_id: str
    exporter_project: str
    name: str
    """The model's name in the exporter project."""


class UnregisterImportRequest(BaseModel):
    export_id: str
    name: str


class ImportListItem(BaseModel):
    importer_project: str
    export_id: str
    exporter_project: str
    name: str
    """The model's name in the exporter project."""


class ImportListResponse(BaseModel):
    imports: list[ImportListItem]


class ReplicaProxyJumpKeyUpdate(BaseModel):
    project_name: str
    run_name: str
    job_id: str
    ssh_proxy_jump_private_key: str
    """Private key for the SSH fleet's `proxy_jump`."""


class UpdateReplicaProxyJumpKeysRequest(BaseModel):
    replicas: list[ReplicaProxyJumpKeyUpdate]


class UpdateReplicaProxyJumpKeysResponse(BaseModel):
    failures: dict[str, str]
    """Job IDs whose key could not be updated; successful updates are saved together."""
