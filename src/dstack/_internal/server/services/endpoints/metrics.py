"""In-process Endpoint Controller metrics (P0 observability)."""

from __future__ import annotations

import threading
from collections import Counter
from typing import Dict

_lock = threading.Lock()
_counters: Counter = Counter()
_dns_writes = 0


def incr(name: str, amount: int = 1) -> None:
    with _lock:
        _counters[name] += amount


def record_dns_write() -> None:
    global _dns_writes
    with _lock:
        _dns_writes += 1
        _counters["endpoint_dns_writes"] += 1


def dns_write_count() -> int:
    with _lock:
        return _dns_writes


def snapshot() -> Dict[str, int]:
    with _lock:
        return dict(_counters)


def reset_for_tests() -> None:
    global _dns_writes
    with _lock:
        _counters.clear()
        _dns_writes = 0
