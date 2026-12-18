import uuid
from typing import Annotated, Optional

from pydantic import Field

from dstack._internal.core.models.common import CoreModel

MAX_EXPORTED_MODEL_PRICE = 10**8
"""USD 10,000 per million tokens. A mistyped price cannot overflow a cost."""


class ExportImport(CoreModel):
    project_name: str


class ExportedFleet(CoreModel):
    id: uuid.UUID
    name: str


class ExportedGateway(CoreModel):
    id: uuid.UUID
    name: str


class ExportedModel(CoreModel):
    name: str


_ExportedModelPrice = Annotated[int, Field(ge=0, le=MAX_EXPORTED_MODEL_PRICE)]
_ExportedModelQuota = Optional[Annotated[int, Field(ge=1)]]


class ExportedModelPrices(CoreModel):
    """
    Prices of an exported model in 1e-10 USD per token,
    which is the same number as in 1/10,000 USD per million tokens.
    """

    input: _ExportedModelPrice
    """Input tokens that are not cached."""
    cached_input: _ExportedModelPrice
    output: _ExportedModelPrice


class ExportedModelQuotas(CoreModel):
    """
    Quotas of an exported model. Each importer project of the export gets them separately.
    Token quotas count input tokens, cached ones included, plus output tokens.
    `None` means no quota.
    """

    requests_per_minute: _ExportedModelQuota = None
    tokens_per_minute: _ExportedModelQuota = None
    tokens_per_hour: _ExportedModelQuota = None
    tokens_per_day: _ExportedModelQuota = None


class ExportedModelPolicy(CoreModel):
    """The terms on which the importer projects of an export use an exported model."""

    prices: Optional[ExportedModelPrices] = None
    """`None` if the model is free."""
    quotas: ExportedModelQuotas = ExportedModelQuotas()


class ExportedModelPolicyListItem(CoreModel):
    export_id: uuid.UUID
    model_name: str
    policy: Optional[ExportedModelPolicy] = None
    """`None` if the export sets no policy for the model: the model is free and has no quotas."""


class ListExportedModelPoliciesResponse(CoreModel):
    policies: list[ExportedModelPolicyListItem]


class Export(CoreModel):
    id: uuid.UUID
    name: str
    is_global: bool = False
    imports: list[ExportImport]
    exported_fleets: list[ExportedFleet]
    exported_gateways: list[ExportedGateway] = []
    exported_models: list[ExportedModel] = []


class ListExportsResponse(CoreModel):
    exports: list[Export]
    warnings: list[str] = []
