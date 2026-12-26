from datetime import datetime

from dstack._internal.core.models.common import CoreModel
from dstack._internal.core.models.runs import JobProvisioningData


class SpotInstancePeriod(CoreModel):
    """
    A part of a spot instance's life to get the spot prices of.
    """

    provisioning_data: JobProvisioningData
    started_at: datetime
    """When the instance started. Providers that fix a price at the instance's start need it."""
    start: datetime
    end: datetime


class SpotPrice(CoreModel):
    timestamp: datetime
    """The price applies from this time."""
    price: float
    """In dollars per hour."""
