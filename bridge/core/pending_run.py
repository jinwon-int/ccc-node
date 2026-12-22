"""Progress of a provider run that a submitted user turn is queued behind (#3274)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class PendingRunProgress:
    """Body-free state of the run ahead of a turn that has no event yet.

    ``running`` is True until that run's result has been attributed.
    ``quiet_seconds`` is how long ago it last showed work; after it ended, how
    long ago it ended.
    """

    running: bool
    quiet_seconds: float


# Optional session seam. ``None`` means no such run is known.
PendingRunProbe = Callable[[], PendingRunProgress | None]


__all__ = ["PendingRunProbe", "PendingRunProgress"]
