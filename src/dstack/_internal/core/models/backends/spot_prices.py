from datetime import datetime

from dstack._internal.core.models.common import CoreModel
from dstack._internal.core.models.runs import JobProvisioningData


class SpotInstancePeriod(CoreModel):
    provisioning_data: JobProvisioningData
    started_at: datetime
    """`started_at` is when the provider started the instance, not the start of the period."""
    start: datetime
    end: datetime


class SpotPrice(CoreModel):
    timestamp: datetime
    """`timestamp` is when the price starts to apply."""
    price: float
    """`price` is per hour for the whole instance, in dollars."""


class SpotPriceHistory(CoreModel):
    instance_id: str
    prices: list[SpotPrice]
    """`prices` are ordered by `timestamp`. The first one applies from the period's `start`,
    or from later if the provider no longer has the earlier prices.
    """
