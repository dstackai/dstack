import asyncio
import contextvars
import enum
import itertools
import re
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import Any, Final, Iterable, List, Optional, ParamSpec, TypeVar, Union
from urllib.parse import urlparse
from uuid import UUID

from pydantic import TypeAdapter

from dstack._internal.core.models.duration import Duration
from dstack._internal.utils.interpolator import InterpolatorError, VariablesInterpolator


class Unset:
    pass


UNSET: Final = Unset()
"""
Use `UNSET` as kwargs default value to distinguish between
specified and non-specified `Optional` values.
"""


@dataclass
class EntityName:
    name: str


@dataclass
class EntityID:
    id: UUID


EntityNameOrID = Union[EntityName, EntityID]


P = ParamSpec("P")
R = TypeVar("R")


async def run_async(func: Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> R:
    # Copy the context so that context-dependent features such as tracing
    # work in the executor thread, same as asyncio.to_thread()
    ctx = contextvars.copy_context()
    func_with_args = partial(ctx.run, func, *args, **kwargs)
    return await asyncio.get_running_loop().run_in_executor(None, func_with_args)


def get_dstack_dir() -> Path:
    return Path.joinpath(Path.home(), ".dstack")


def get_current_datetime() -> datetime:
    return datetime.now(tz=timezone.utc)


def get_milliseconds_since_epoch() -> int:
    return int(round(time.time() * 1000))


_DATETIME_ADAPTER = TypeAdapter(datetime)


def render_datetime_as_api(value: datetime) -> str:
    """
    Render a datetime the way the API serializes one.

    Delegates to pydantic rather than post-processing `isoformat()`, so the result cannot drift
    from what the models emit. The two differ: pydantic v2 spells a zero UTC offset `Z`, while
    `isoformat()` spells it `+00:00`.

    Only needed where a datetime is formatted by hand. Anything handed to pydantic or to
    `pydantic_core.to_json` is already rendered this way.
    """
    return _DATETIME_ADAPTER.dump_python(value, mode="json")


def parse_datetime(value: str) -> datetime:
    """
    Parse a datetime the way the API parses one: an ISO 8601 string or a Unix timestamp.

    Accepts the `Z` suffix and fractional seconds of any precision. Raises `ValueError` if
    `value` is not a datetime.
    """
    return _DATETIME_ADAPTER.validate_strings(value)


DateFormatter = Callable[[datetime], str]


def local_time(time: datetime) -> str:
    """Return HH:MM in local timezone"""
    return time.astimezone().strftime("%H:%M")


def pretty_date(time: datetime) -> str:
    """
    Return a pretty string like 'an hour ago', 'Yesterday', '3 months ago', 'just now', etc
    """
    now = get_current_datetime()
    diff = now - time
    if diff.days < 0:
        return ""

    if diff.days == 0:
        if diff.seconds < 10:
            return "now"
        if diff.seconds < 60:
            return str(diff.seconds) + " sec ago"
        if diff.seconds < 120:
            return "1 min ago"
        if diff.seconds < 3600:
            return str(round(diff.seconds / 60)) + " mins ago"
        if diff.seconds < 7200:
            return "1 hour ago"
        if diff.seconds < 86400:
            return str(round(diff.seconds / 3600)) + " hours ago"
    if diff.days == 1:
        return "yesterday"
    if diff.days < 7:
        return str(diff.days) + " days ago"
    if diff.days < 31:
        weeks = round(diff.days / 7)
        if weeks == 1:
            return str(weeks) + " week ago"
        return str(weeks) + " weeks ago"
    if diff.days < 365:
        months = round(diff.days / 30)
        if months == 1:
            return str(months) + " month ago"
        return str(months) + " months ago"
    years = round(diff.days / 365)
    if years == 1:
        return str(years) + " year ago"
    return str(years) + " years ago"


def format_mib_as_gb(mib: int) -> str:
    """Format a MiB value as a human-readable GB string, e.g. 512 → '0.5GB', 8192 → '8GB'."""
    return f"{round(mib / 1024, 1):g}GB"


def format_price(price: float) -> str:
    """Format a price in dollars with up to 3 decimals, e.g. 16.94678 → '$16.947', 2.0 → '$2'."""
    return f"${price:.3f}".rstrip("0").rstrip(".")


def pretty_resources(
    *,
    cpu_arch: Optional[Any] = None,
    cpus: Optional[Any] = None,
    memory: Optional[Any] = None,
    gpu_count: Optional[Any] = None,
    gpu_vendor: Optional[Any] = None,
    gpu_name: Optional[Any] = None,
    gpu_memory: Optional[Any] = None,
    total_gpu_memory: Optional[Any] = None,
    compute_capability: Optional[Any] = None,
    disk_size: Optional[Any] = None,
) -> str:
    """Format resource requirements as a human-readable string."""
    parts = []
    if cpus is not None:
        cpu_arch_lower: Optional[str] = None
        if isinstance(cpu_arch, enum.Enum):
            cpu_arch_lower = str(cpu_arch.value).lower()
        elif isinstance(cpu_arch, str):
            cpu_arch_lower = cpu_arch.lower()
        if cpu_arch_lower is not None:
            cpu_arch_prefix = f"{cpu_arch_lower}:"
        else:
            cpu_arch_prefix = ""
        parts.append(f"cpu={cpu_arch_prefix}{cpus}")
    if memory is not None:
        parts.append(f"mem={memory}")
    if disk_size:
        parts.append(f"disk={disk_size}")
    if gpu_count:
        gpu_parts = []
        if gpu_memory is not None:
            gpu_parts.append(f"{gpu_memory}")
        if gpu_count is not None:
            gpu_parts.append(f"{gpu_count}")
        if total_gpu_memory is not None:
            gpu_parts.append(f"{total_gpu_memory}")
        if compute_capability is not None:
            gpu_parts.append(f"{compute_capability}")

        if gpu_name:
            parts.append("gpu=" + ":".join([f"{gpu_name}"] + gpu_parts))
        elif gpu_vendor:
            vendor_str = gpu_vendor.value if isinstance(gpu_vendor, enum.Enum) else str(gpu_vendor)
            parts.append("gpu=" + ":".join([vendor_str] + gpu_parts))
        else:
            parts.append("gpu=" + ":".join(gpu_parts))
    return " ".join(parts)


def parse_since(value: str) -> datetime:
    """
    Returns a timestamp given an RFC 3339 string (e.g. 2023-09-24T15:30:00Z)
    or a duration (e.g. 10s, 5m, 1d) between the timestamp and now.
    """
    try:
        seconds = Duration.parse(value)
        return get_current_datetime() - timedelta(seconds=seconds)
    except ValueError:
        pass
    try:
        res = parse_datetime(value)
    except ValueError:
        raise ValueError("Invalid datetime format")
    else:
        return check_time_offset_aware(res)


def check_time_offset_aware(time: datetime) -> datetime:
    if time.tzinfo is None:
        raise ValueError("Timestamp is not offset-aware. Specify timezone.")
    return time


DURATION_UNITS_DESC = [
    ("w", 7 * 24 * 3600),
    ("d", 24 * 3600),
    ("h", 3600),
    ("m", 60),
    ("s", 1),
]


def format_pretty_duration(seconds: int) -> str:
    if seconds == 0:
        return "0s"
    if seconds < 0:
        raise ValueError("Seconds cannot be negative")
    for unit, multiplier in DURATION_UNITS_DESC:
        if seconds % multiplier == 0:
            return f"{seconds // multiplier}{unit}"
    return f"{seconds}s"  # Fallback to seconds if no larger unit fits perfectly


def format_duration_multiunit(seconds: int) -> str:
    """90 -> 1m 30s, 4545 -> 1h 15m 45s, etc"""
    if seconds < 0:
        raise ValueError("Seconds cannot be negative")
    result = ""
    for unit, multiplier in DURATION_UNITS_DESC:
        if unit_value := seconds // multiplier:
            result += f" {unit_value}{unit}"
            seconds -= unit_value * multiplier
    return result.lstrip() or "0s"


def sizeof_fmt(num, suffix="B"):
    for unit in ["", "Ki", "Mi", "Gi", "Ti", "Pi", "Ei", "Zi"]:
        if abs(num) < 1024.0:
            return "%3.1f%s%s" % (num, unit, suffix)
        num /= 1024.0
    return "%.1f%s%s" % (num, "Yi", suffix)


def remove_prefix(text: str, prefix: str) -> str:
    if text.startswith(prefix):
        return text[len(prefix) :]
    return text


def has_duplicates(iterable: Iterable[Any]) -> bool:
    """
    Checks if there are any duplicate items in the given iterable.

    O(n^2) implementation, but works with iterables with unhashable items.
    For iterables with hashable items, prefer len(set(iterable)) != len(iterable).
    """
    seen = []
    for item in iterable:
        if item in seen:
            return True
        seen.append(item)
    return False


T = TypeVar("T")


MEMORY_UNITS = {
    "B": 1,
    "K": 2**10,
    "M": 2**20,
    "G": 2**30,
    "T": 2**40,
    "P": 2**50,
}


def parse_memory(memory: str, as_untis: str = "M") -> float:
    """
    Converts memory units to the units specified.
    >>> parse_memory("512Ki", as_units="M")
    0.5
    >>> parse_memory("2Mi", as_units="K")
    2048
    """
    m = re.fullmatch(r"(\d+) *([kmgtp])(i|b)", memory.strip().lower())
    if not m:
        raise ValueError(f"Invalid memory: {memory}")
    value = int(m.group(1))
    units = m.group(2)
    value_in_bytes = value * MEMORY_UNITS[units.upper()]
    result = value_in_bytes / MEMORY_UNITS[as_untis.upper()]
    return result


def get_or_error(v: Optional[T]) -> T:
    """
    Unpacks an optional value. Used to denote that None is not possible in the current context.
    """
    if v is None:
        raise ValueError("Optional value is None")
    return v


# TODO: drop after dropping Python 3.11
def batched(seq: Iterable[T], n: int) -> Iterable[List[T]]:
    """
    Roughly equivalent to itertools.batched from Python 3.12.

    >>> list(batched([1, 2, 3, 4, 5], 2))
    [[1, 2], [3, 4], [5]]
    """

    if n < 1:
        raise ValueError(f"n should be a positive integer, not {n}")
    it = iter(seq)
    return iter(lambda: list(itertools.islice(it, n)), [])


def get_lowest_unused_nums(used_nums: set[int]) -> Iterator[int]:
    for num in itertools.count():
        if num not in used_nums:
            yield num


StrT = TypeVar("StrT", str, bytes)


def concat_url_path(a: StrT, b: StrT) -> StrT:
    if not b:
        return a
    sep = "/" if isinstance(a, str) else b"/"
    return a.removesuffix(sep) + sep + b.removeprefix(sep)


def make_proxy_url(server_url: str, proxy_url: str) -> str:
    """
    Constructs a URL to dstack-proxy services or endpoints.
    `proxy_url` can be a full URL (gateway), in which case it is returned as is,
    or a path (in-server proxy), in which case it is concatenated with `server_url`
    """
    proxy = urlparse(proxy_url)
    if proxy.scheme and proxy.netloc:
        return proxy_url
    server = urlparse(server_url)
    proxy = proxy._replace(
        scheme=server.scheme or "http",
        netloc=server.netloc,
        path=concat_url_path(server.path, proxy.path),
    )
    return proxy.geturl()


def interpolate_gateway_domain(
    domain: str, run_project_name: str, exception_type: Optional[type[Exception]]
) -> str:
    interpolator = VariablesInterpolator({"run": {"project_name": run_project_name}})
    try:
        return interpolator.interpolate_or_error(domain)
    except InterpolatorError as e:
        if exception_type is None:
            return domain
        raise exception_type(f"Cannot interpolate gateway domain name: {e.args[0]}") from e


def is_gateway_domain_fixed(domain: str) -> bool:
    """
    Returns `True` if the gateway domain is the same for all projects,
    that is, it has no `${{ run.project_name }}`.
    """
    return domain == interpolate_gateway_domain(
        domain=domain, run_project_name="", exception_type=None
    )


def list_enum_values_for_annotation(enum_class: type[enum.Enum]) -> str:
    return ", ".join(f"`{e.value}`" for e in enum_class)
