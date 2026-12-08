"""In-process counters for Direct-Origin (no per-endpoint Prometheus labels)."""

from __future__ import annotations

from typing import Dict

_COUNTERS: Dict[str, int] = {}


def incr(name: str, amount: int = 1) -> None:
    _COUNTERS[name] = _COUNTERS.get(name, 0) + amount


def snapshot() -> Dict[str, int]:
    return dict(_COUNTERS)


def reset_for_tests() -> None:
    _COUNTERS.clear()
