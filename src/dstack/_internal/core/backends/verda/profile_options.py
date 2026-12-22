from collections.abc import Iterable
from typing import Literal

from pydantic import Field

from dstack._internal.core.backends.base.profile_options import BackendProfileOptions
from dstack._internal.utils.combine import get_single_value_optional


class VerdaProfileOptions(BackendProfileOptions["VerdaProfileOptions"]):
    type: Literal["verda"] = "verda"
    boot_volume: str | None = Field(default=None, min_length=1)
    """Name of a prepared OS disk configured by the project administrator."""
    allowed_shared_filesystems: list[str] | None = None
    """Only allow these Verda volume names. An empty list denies all."""

    def combine(self, other: "VerdaProfileOptions") -> "VerdaProfileOptions":
        allowed = self.allowed_shared_filesystems
        if allowed is None:
            allowed = other.allowed_shared_filesystems
        elif other.allowed_shared_filesystems is not None:
            allowed = [name for name in allowed if name in other.allowed_shared_filesystems]

        return VerdaProfileOptions(
            boot_volume=get_single_value_optional(self.boot_volume, other.boot_volume),
            allowed_shared_filesystems=allowed,
        )

    def allows_filesystems(self, names: Iterable[str]) -> bool:
        allowed = self.allowed_shared_filesystems
        return allowed is None or all(name in allowed for name in names)
