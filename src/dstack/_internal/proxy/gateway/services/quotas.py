import math
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from fastapi import status
from pydantic import ValidationError

from dstack._internal.proxy.gateway.schemas.metering import MeteringBatch
from dstack._internal.proxy.gateway.schemas.registry import (
    ImportMetering,
    ImportQuotas,
    SetImportQuotasRequest,
)
from dstack._internal.proxy.lib.auth import ProxyCaller
from dstack._internal.proxy.lib.errors import ProxyError
from dstack._internal.proxy.lib.quotas import BaseProxyQuotas
from dstack._internal.utils.common import get_current_datetime
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)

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
    """Tokens that the replica has counted in the clock hour of `updated_at`
    and that the metering of the last sync does not include."""
    day_tokens: int = 0
    """The same for the UTC day of `updated_at`."""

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


@dataclass(frozen=True)
class _SyncedMetering:
    """What the gateway, all its replicas together, has metered today as of a sync."""

    hour: datetime
    """UTC, start of the hour of the sync."""
    last_batch_no: int
    """The number of the replica's last batch that the totals include."""
    totals: dict[tuple[ImportQuotasKey, uuid.UUID], ImportMetering]
    """Imported model, importer project ID -> what is metered for them."""


@dataclass
class _OwnCounts:
    tokens: int = 0
    requests: int = 0


@dataclass(frozen=True)
class _OwnBatch:
    """What a metering batch of the replica holds for imported models."""

    created_at: datetime
    counts: dict[tuple[ImportQuotasKey, uuid.UUID, datetime], _OwnCounts]
    """Imported model, importer project ID, hour -> tokens and requests."""


class GatewayProxyQuotas(BaseProxyQuotas):
    """
    Keeps what the server syncs: the quotas of imported models, the owners with a balance
    and what the gateway, all its replicas together, has metered today. Counts the requests
    and tokens of each importer project against the quotas: the replica's own at once,
    the other replicas' as of the last sync.

    With `path`, `save` writes the last sync to that file, and a new instance reads it,
    so a restarted gateway app has it at once. Without a sync, every request is let through.
    """

    def __init__(self, path: Optional[Path] = None) -> None:
        self._path = path
        self._last_sync: Optional[SetImportQuotasRequest] = None
        self._quotas: dict[ImportQuotasKey, ImportQuotas] = {}
        # `None` until the server sends the list. No balance is checked then.
        self._owners_with_balance: Optional[frozenset[uuid.UUID]] = None
        # Imported model -> importer project ID -> counts
        self._counts: dict[ImportQuotasKey, dict[uuid.UUID, ImportCounts]] = {}
        # `None` until the server sends it. The replica then counts only its own requests.
        self._metering: Optional[_SyncedMetering] = None
        # `False` for the metering read from the file: the buckets have started full since,
        # so the next sync has no earlier total to compare with.
        self._is_metering_from_sync = False
        # Batch number -> the replica's batch that `_metering` does not include yet
        self._own_batches: dict[int, _OwnBatch] = {}
        if path is not None:
            self._load(path)

    @property
    def last_batch_no(self) -> Optional[int]:
        """The number of the replica's last batch that the metering of the last sync includes.
        `None` if the server has not sent the metering."""
        return self._metering.last_batch_no if self._metering is not None else None

    def set(
        self,
        quotas: list[ImportQuotas],
        owners_with_balance: Optional[list[uuid.UUID]],
        metering: Optional[list[ImportMetering]] = None,
        hour: Optional[datetime] = None,
        last_batch_no: Optional[int] = None,
    ) -> None:
        """
        Replaces the quotas. An import that is not in `quotas` has no quotas and is not priced.
        A changed quota applies to what is counted so far, also if a sync in between
        left the import out, e.g. while its service was stopped.
        Replaces the owners with a balance unless `owners_with_balance` is `None`,
        and the gateway's metering unless `metering` is `None`.

        `metering` is the gateway's metering of the UTC day of `hour`, which includes
        the replica's batches up to `last_batch_no`. What it rose by since the previous sync,
        less the replica's own batches in between, is what the other replicas have served,
        and comes out of the buckets. The first sync of the gateway app, of a UTC day
        and of an importer project and model has no earlier total, so it takes nothing out.
        """
        self._quotas = {ImportQuotasKey(q.export_id, q.name): q for q in quotas}
        if owners_with_balance is not None:
            self._owners_with_balance = frozenset(owners_with_balance)
        if metering is not None and hour is not None and last_batch_no is not None:
            self._set_metering(
                _SyncedMetering(
                    hour=hour,
                    last_batch_no=last_batch_no,
                    totals={
                        (ImportQuotasKey(m.export_id, m.name), m.project_id): m for m in metering
                    },
                )
            )
        self._drop_old_counts()
        self._last_sync = SetImportQuotasRequest(
            quotas=quotas,
            owners_with_balance=(
                None if self._owners_with_balance is None else list(self._owners_with_balance)
            ),
        )
        if self._metering is not None:
            self._last_sync.metering = list(self._metering.totals.values())
            self._last_sync.hour = self._metering.hour
            self._last_sync.last_batch_no = self._metering.last_batch_no

    def save(self) -> None:
        """Writes the last sync to the file atomically."""
        if self._path is None or self._last_sync is None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", dir=self._path.parent, delete=False) as f:
            temporary_path = Path(f.name)
            try:
                f.write(self._last_sync.model_dump_json())
                f.close()
                temporary_path.replace(self._path)
            finally:
                temporary_path.unlink(missing_ok=True)

    def add_batch(self, batch: MeteringBatch) -> None:
        """
        Keeps what a metering batch that the replica has written holds for imported models,
        until a sync brings the metering that includes the batch.
        """
        if self._metering is None or batch.batch_no <= self._metering.last_batch_no:
            return
        counts: dict[tuple[ImportQuotasKey, uuid.UUID, datetime], _OwnCounts] = {}
        for record in batch.records:
            if record.export_id is None or record.model_name is None:
                continue
            key = ImportQuotasKey(record.export_id, record.model_name)
            own = counts.setdefault((key, record.project_id, record.hour), _OwnCounts())
            not_cached_input_tokens = max(record.input_tokens - record.cached_input_tokens, 0)
            own.tokens += not_cached_input_tokens + record.output_tokens
            own.requests += record.requests
        if counts:
            self._own_batches[batch.batch_no] = _OwnBatch(batch.created_at, counts)
        # Without syncs the batches would pile up. Those of a day ago count for nothing.
        while self._own_batches:
            oldest_batch_no = next(iter(self._own_batches))
            if batch.created_at - self._own_batches[oldest_batch_no].created_at < _COUNTS_TTL:
                break
            del self._own_batches[oldest_batch_no]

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
        hour_tokens, day_tokens = self._get_tokens(key, caller.project_id, counts, now)
        refusal = _get_refusal(counts, quotas, now, hour_tokens, day_tokens)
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
            # The replica's batches that the metering of the last sync does not include yet,
            # such as the ones that a restarted gateway app finds on disk.
            for own_batch in self._own_batches.values():
                for (own_key, own_project_id, hour), own in own_batch.counts.items():
                    if (own_key, own_project_id) != (key, project_id):
                        continue
                    if hour == _get_hour(now):
                        counts.hour_tokens += own.tokens
                    if hour.date() == now.date():
                        counts.day_tokens += own.tokens
        counts.update(quotas, now)
        return counts

    def _get_tokens(
        self, key: ImportQuotasKey, project_id: uuid.UUID, counts: ImportCounts, now: datetime
    ) -> tuple[int, int]:
        """
        Returns the tokens of the importer project for the imported model in the clock hour
        and in the UTC day of `now` on the whole gateway: its metering as of the last sync,
        if that is of the same hour and day, plus what the replica has counted since.
        """
        hour_tokens, day_tokens = counts.hour_tokens, counts.day_tokens
        if self._metering is not None:
            total = self._metering.totals.get((key, project_id))
            if total is not None:
                if self._metering.hour == _get_hour(now):
                    hour_tokens += total.tokens_this_hour
                if self._metering.hour.date() == now.date():
                    day_tokens += total.tokens_today
        return hour_tokens, day_tokens

    def _set_metering(self, metering: _SyncedMetering) -> None:
        """
        Replaces the metering of the last sync. Takes the replica's batches that `metering`
        includes out of its own hour and day counts, which the first metering resets.
        Takes what the other replicas have served since the previous sync out of the buckets.
        """
        own_today: dict[tuple[ImportQuotasKey, uuid.UUID], _OwnCounts] = {}
        for batch_no in [b for b in self._own_batches if b <= metering.last_batch_no]:
            for (key, project_id, hour), own in self._own_batches.pop(batch_no).counts.items():
                # `metering` has these tokens now, so the replica stops counting them.
                counts = self._counts.get(key, {}).get(project_id)
                if counts is not None:
                    if hour == _get_hour(counts.updated_at):
                        counts.hour_tokens = max(counts.hour_tokens - own.tokens, 0)
                    if hour.date() == counts.updated_at.date():
                        counts.day_tokens = max(counts.day_tokens - own.tokens, 0)
                if hour.date() == metering.hour.date():
                    total = own_today.setdefault((key, project_id), _OwnCounts())
                    total.tokens += own.tokens
                    total.requests += own.requests
        if self._metering is None:
            # The replica has counted its tokens alone so far, without keeping its batches,
            # and `metering` includes them, but for its last seconds.
            for project_counts in self._counts.values():
                for counts in project_counts.values():
                    counts.hour_tokens = counts.day_tokens = 0
        previous = self._metering if self._is_metering_from_sync else None
        self._metering = metering
        self._is_metering_from_sync = True
        if previous is None or previous.hour.date() != metering.hour.date():
            return
        now = get_current_datetime()
        for (key, project_id), total in metering.totals.items():
            quotas = self._quotas.get(key)
            previous_total = previous.totals.get((key, project_id))
            if quotas is None or previous_total is None:
                continue
            own = own_today.get((key, project_id), _OwnCounts())
            requests = total.requests_today - previous_total.requests_today - own.requests
            tokens = total.tokens_today - previous_total.tokens_today - own.tokens
            if requests <= 0 and tokens <= 0:
                continue
            counts = self._get_counts(key, project_id, quotas, now)
            counts.requests = _take(counts.requests, requests, quotas.requests_per_minute)
            counts.tokens = _take(counts.tokens, tokens, quotas.tokens_per_minute)

    def _load(self, path: Path) -> None:
        try:
            sync = SetImportQuotasRequest.model_validate_json(path.read_text())
        except FileNotFoundError:
            return
        except ValidationError:
            logger.exception("Ignoring the invalid file of the last quotas sync %s", path)
            return
        self.set(
            sync.quotas, sync.owners_with_balance, sync.metering, sync.hour, sync.last_batch_no
        )
        self._is_metering_from_sync = False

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


def _get_refusal(
    counts: ImportCounts, quotas: ImportQuotas, now: datetime, hour_tokens: int, day_tokens: int
) -> Optional[_Refusal]:
    """
    Returns `None` if the quotas allow one more request.
    If several quotas refuse it, returns the refusal with the longest wait.
    `hour_tokens` and `day_tokens` are the tokens of the clock hour and of the UTC day of `now`.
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
    if quotas.tokens_per_hour is not None and hour_tokens >= quotas.tokens_per_hour:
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
    if quotas.tokens_per_day is not None and day_tokens >= quotas.tokens_per_day:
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


def _take(level: float, amount: int, quota: Optional[int]) -> float:
    """
    Returns what a bucket that held `level` holds after a sync takes out `amount`,
    which the other replicas have served. It does not take the bucket below minus a minute's
    worth, so that traffic that arrives late does not block a project for minutes.
    """
    if quota is None or amount <= 0:
        return level
    return max(level - amount, min(level, -quota))


def _get_hour(dt: datetime) -> datetime:
    """Returns the start of the clock hour of `dt`."""
    return dt.replace(minute=0, second=0, microsecond=0)
