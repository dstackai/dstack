import math
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from fastapi import status

from dstack._internal.proxy.gateway.schemas.registry import ImportQuotas
from dstack._internal.proxy.lib.auth import ProxyCaller
from dstack._internal.proxy.lib.errors import ProxyError
from dstack._internal.proxy.lib.quotas import BaseProxyQuotas
from dstack._internal.utils.common import get_current_datetime

_COUNTS_TTL = timedelta(days=1)
"""Counts that no request has touched for this long are dropped:
their hour and their day are over, and their buckets are full again."""


@dataclass(frozen=True)
class ImportQuotasKey:
    export_id: uuid.UUID
    """The export that the model is imported through."""
    name: str
    """The model's name in the exporter project."""


@dataclass
class ImportCounts:
    """
    What an importer project has used of the quotas of an imported model.

    The quotas per minute are token buckets. A bucket holds up to the quota, starts full
    and refills continuously at the quota per minute, so a project can use a minute's worth
    at once and then gets the steady rate. Without the quota, the bucket is always full.
    """

    updated_at: datetime
    """When the buckets were refilled last."""
    requests: float = math.inf
    """What the bucket of requests holds."""
    tokens: float = math.inf
    """What the bucket of tokens holds. Below zero if the requests that were let through
    have counted more tokens than it held: the next requests then wait for the refill."""
    hour_tokens: int = 0
    """Tokens counted in the clock hour of `updated_at`."""
    day_tokens: int = 0
    """Tokens counted in the UTC day of `updated_at`."""

    def update(self, quotas: ImportQuotas, now: datetime) -> None:
        """Refills the buckets up to `now` and starts the count of a new hour or day at zero."""
        # Not below zero: the clock can be set back.
        elapsed = max((now - self.updated_at).total_seconds(), 0)
        self.requests = _refill(self.requests, quotas.requests_per_minute, elapsed)
        self.tokens = _refill(self.tokens, quotas.tokens_per_minute, elapsed)
        if _get_hour(now) != _get_hour(self.updated_at):
            self.hour_tokens = 0
        if now.date() != self.updated_at.date():
            self.day_tokens = 0
        self.updated_at = now


class GatewayProxyQuotas(BaseProxyQuotas):
    """
    Keeps what the server syncs, the quotas of imported models and the owners with a balance,
    and counts the requests and tokens of each importer project against the quotas.
    All of it is in memory: after a restart, every request is let through until the next sync.
    """

    def __init__(self) -> None:
        self._quotas: dict[ImportQuotasKey, ImportQuotas] = {}
        # `None` until the server sends the list. No balance is checked then.
        self._owners_with_balance: Optional[frozenset[uuid.UUID]] = None
        # Imported model -> importer project ID -> counts
        self._counts: dict[ImportQuotasKey, dict[uuid.UUID, ImportCounts]] = {}

    def set(
        self, quotas: list[ImportQuotas], owners_with_balance: Optional[list[uuid.UUID]]
    ) -> None:
        """
        Replaces the quotas. An import that is not in `quotas` has no quotas and is not priced.
        A changed quota applies to what is counted so far, also if a sync in between
        left the import out, e.g. while its service was stopped.
        Replaces the owners with a balance unless `owners_with_balance` is `None`.
        """
        self._quotas = {ImportQuotasKey(q.export_id, q.name): q for q in quotas}
        if owners_with_balance is not None:
            self._owners_with_balance = frozenset(owners_with_balance)
        self._drop_old_counts()

    def check_request(
        self,
        caller: ProxyCaller,
        export_id: str,
        model_name: str,
        stream: bool,
        n: int,
    ) -> None:
        key = ImportQuotasKey(uuid.UUID(export_id), model_name)
        quotas = self._quotas.get(key)
        if quotas is None:
            return
        if quotas.priced:
            if stream and n > 1:
                # Some services count each answer of a stream on its own chunks, so a stream
                # that the client stops would be metered for its longest answer only.
                raise ProxyError(
                    "Streaming requests with n above 1 are not supported for this model."
                    " Use n=1 or a non-streaming request."
                )
            if (
                self._owners_with_balance is not None
                and caller.owner_id not in self._owners_with_balance
            ):
                raise ProxyError(
                    "No credits on the project owner's balance."
                    " Top up the balance to use imported models.",
                    status.HTTP_402_PAYMENT_REQUIRED,
                )
        now = get_current_datetime()
        counts = self._get_counts(key, caller.project_id, quotas, now)
        refusal = _get_refusal(counts, quotas, now)
        if refusal is not None:
            raise ProxyError(
                refusal.detail,
                status.HTTP_429_TOO_MANY_REQUESTS,
                headers={"Retry-After": str(refusal.retry_after)},
            )
        counts.requests -= 1

    def add_tokens(
        self,
        caller: ProxyCaller,
        export_id: str,
        model_name: str,
        tokens: int,
    ) -> None:
        key = ImportQuotasKey(uuid.UUID(export_id), model_name)
        quotas = self._quotas.get(key)
        if quotas is None:
            return
        counts = self._get_counts(key, caller.project_id, quotas, get_current_datetime())
        counts.tokens -= tokens
        counts.hour_tokens += tokens
        counts.day_tokens += tokens

    def _get_counts(
        self, key: ImportQuotasKey, project_id: uuid.UUID, quotas: ImportQuotas, now: datetime
    ) -> ImportCounts:
        """Returns the counts of the importer project for the imported model as of `now`."""
        project_counts = self._counts.setdefault(key, {})
        counts = project_counts.get(project_id)
        if counts is None:
            counts = project_counts[project_id] = ImportCounts(updated_at=now)
        counts.update(quotas, now)
        return counts

    def _drop_old_counts(self) -> None:
        now = get_current_datetime()
        for key, project_counts in list(self._counts.items()):
            for project_id, counts in list(project_counts.items()):
                if now - counts.updated_at >= _COUNTS_TTL:
                    del project_counts[project_id]
            if not project_counts:
                del self._counts[key]


@dataclass(frozen=True)
class _Refusal:
    detail: str
    retry_after: int
    """Whole seconds until the quota allows a request, at least 1."""


def _get_refusal(counts: ImportCounts, quotas: ImportQuotas, now: datetime) -> Optional[_Refusal]:
    """
    Returns `None` if the quotas allow one more request.
    If several quotas refuse it, returns the refusal with the longest wait.
    """
    refusals = []
    if quotas.requests_per_minute is not None and counts.requests < 1:
        refusals.append(
            _Refusal(
                detail=(
                    f"The project's quota of {quotas.requests_per_minute} requests per minute"
                    " for this model is reached."
                ),
                retry_after=math.ceil((1 - counts.requests) * 60 / quotas.requests_per_minute),
            )
        )
    if quotas.tokens_per_minute is not None and counts.tokens <= 0:
        refusals.append(
            _Refusal(
                detail=(
                    f"The project's quota of {quotas.tokens_per_minute} tokens per minute"
                    " for this model is reached."
                ),
                # The bucket has to get above zero, not just to zero.
                retry_after=math.floor(-counts.tokens * 60 / quotas.tokens_per_minute) + 1,
            )
        )
    if quotas.tokens_per_hour is not None and counts.hour_tokens >= quotas.tokens_per_hour:
        next_hour = _get_hour(now) + timedelta(hours=1)
        refusals.append(
            _Refusal(
                detail=(
                    "The project's hourly token quota for this model is used up."
                    f" It resets at {next_hour:%H:%M} UTC."
                ),
                retry_after=math.ceil((next_hour - now).total_seconds()),
            )
        )
    if quotas.tokens_per_day is not None and counts.day_tokens >= quotas.tokens_per_day:
        next_day = _get_hour(now).replace(hour=0) + timedelta(days=1)
        refusals.append(
            _Refusal(
                detail=(
                    "The project's daily token quota for this model is used up."
                    " It resets at 00:00 UTC."
                ),
                retry_after=math.ceil((next_day - now).total_seconds()),
            )
        )
    return max(refusals, key=lambda refusal: refusal.retry_after, default=None)


def _refill(level: float, quota: Optional[int], elapsed: float) -> float:
    """Returns what a bucket holds `elapsed` seconds after it held `level`."""
    if quota is None:
        return math.inf
    return min(level + elapsed * quota / 60, quota)


def _get_hour(dt: datetime) -> datetime:
    """Returns the start of the clock hour of `dt`."""
    return dt.replace(minute=0, second=0, microsecond=0)
