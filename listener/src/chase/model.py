"""Core value types. All datetimes are timezone-aware UTC."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class BarkWindow:
    start: datetime
    end: datetime
    confidence: float
    loudness_dbfs: float


@dataclass(frozen=True)
class Episode:
    id: str
    start: datetime
    end: datetime
    windows: tuple[BarkWindow, ...]
    bark_count: int
    barking_seconds: float
    longest_gap_seconds: float
    mean_loudness_dbfs: float
    merged_from: int
    # Which rules the episode met: "continuous" (a long run with short gaps) and/or
    # "intermittent" (enough minutes with barking inside a window). Old logs lack it.
    triggers: tuple[str, ...] = ("continuous",)

    @property
    def duration_seconds(self) -> float:
        return (self.end - self.start).total_seconds()

    @property
    def barking_minutes(self) -> int:
        """Clock minutes (UTC) in which at least one barking window starts."""
        return len({minute_of(w.start) for w in self.windows})


def minute_of(t: datetime) -> int:
    """The UTC clock minute a moment falls in, as minutes since the epoch."""
    return int(t.timestamp() // 60)


@dataclass(frozen=True)
class RunStatus:
    start: datetime
    duration_seconds: float
    seconds_until_episode: float


@dataclass(frozen=True)
class Violation:
    id: str
    window_start: datetime
    window_end: datetime
    episode_ids: tuple[str, ...]
    revision: int
