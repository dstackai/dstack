import uuid
from datetime import datetime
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
    ssh_private_key: str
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
    importer_project: Optional[str]
    """`None` for a global import, which every project on the gateway has."""
    export_id: str
    exporter_project: str
    name: str
    """The model's name in the exporter project."""


class ImportListResponse(BaseModel):
    imports: list[ImportListItem]


_ImportQuota = Optional[Annotated[int, Field(ge=1)]]
"""`None` means no quota."""


class ImportQuotas(BaseModel):
    """The quotas of a model in an export. Each importer project gets them separately."""

    export_id: uuid.UUID
    name: str
    """The model's name in the exporter project."""
    priced: bool
    """`True` if requests to the model through the export cost the owner
    of the importer project. Only then the owner's balance is checked."""
    requests_per_minute: _ImportQuota = None
    tokens_per_minute: _ImportQuota = None
    tokens_per_hour: _ImportQuota = None
    tokens_per_day: _ImportQuota = None


class ImportMetering(BaseModel):
    """
    What the gateway, all its replicas together, has metered today for the requests
    of an importer project to an imported model.
    Tokens are input tokens that are not cached plus output tokens.
    """

    project_id: uuid.UUID
    export_id: uuid.UUID
    name: str
    """The model's name in the exporter project."""
    tokens_this_hour: int
    tokens_today: int
    requests_today: int


class SetImportQuotasRequest(BaseModel):
    quotas: list[ImportQuotas]
    """Replace the quotas that the gateway replica has. An import that is not listed
    has no quotas and is not priced."""
    owners_with_balance: Optional[list[uuid.UUID]] = None
    """IDs of the users whose balance is above zero. Replaces the list that the replica has.
    `None` if the list is not sent: the replica keeps the one it has."""
    metering: Optional[list[ImportMetering]] = None
    """The gateway's metering of the UTC day of `hour`. `None` if it is not sent:
    the replica keeps the one it has, and counts only its own requests if it has none.
    Comes with `hour` and `last_batch_no`."""
    hour: Optional[datetime] = None
    """UTC, start of the hour that `tokens_this_hour` in `metering` is for."""
    last_batch_no: Optional[int] = None
    """The number of the replica's last metering batch that `metering` includes."""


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
