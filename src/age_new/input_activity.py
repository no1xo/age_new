"""Shared, fail-closed arbitration for physical input activity observations.

Snapshots use the process monotonic clock domain. This module never reads or
dispatches input; it only combines observations from the configured monitors.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import math
from typing import Iterable


class InputActivityState(str, Enum):
    ACTIVE = "active"
    IDLE = "idle"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class InputActivitySnapshot:
    state: InputActivityState
    sampled_at: float
    last_activity_at: float | None
    device_count: int
    reason: str

    @property
    def user_input_idle(self) -> bool | None:
        if self.state is InputActivityState.IDLE:
            return True
        if self.state is InputActivityState.ACTIVE:
            return False
        return None


def arbitrate_input_activity(
    snapshots: Iterable[InputActivitySnapshot | None],
    *,
    now: float,
    max_age_seconds: float = 1.0,
) -> InputActivitySnapshot:
    """Combine the configured platform's required monitor snapshots.

    A fresh ACTIVE observation always wins. IDLE is possible only when every
    supplied source is valid, fresh, and IDLE. Empty, stale, malformed,
    future-dated, or UNKNOWN observations fail closed. Callers must pass only
    monitors required for the current host/platform, not monitors for other OSes.
    """
    if (
        isinstance(now, bool)
        or not isinstance(now, (int, float))
        or not math.isfinite(now)
    ):
        raise ValueError("now must be a finite monotonic timestamp")
    if (
        isinstance(max_age_seconds, bool)
        or not isinstance(max_age_seconds, (int, float))
        or not math.isfinite(max_age_seconds)
        or max_age_seconds <= 0
    ):
        raise ValueError("max_age_seconds must be finite and positive")

    try:
        items = tuple(snapshots)
    except Exception:
        items = ()
        invalid_collection = True
    else:
        invalid_collection = False

    if not items or invalid_collection:
        return InputActivitySnapshot(
            InputActivityState.UNKNOWN, float(now), None, 0, "no_valid_input_observations"
        )

    valid: list[InputActivitySnapshot] = []
    invalid_reason: str | None = None
    for item in items:
        if not isinstance(item, InputActivitySnapshot):
            invalid_reason = "malformed_input_observation"
            continue
        if (
            not isinstance(item.state, InputActivityState)
            or isinstance(item.sampled_at, bool)
            or not isinstance(item.sampled_at, (int, float))
            or not math.isfinite(item.sampled_at)
            or item.sampled_at > now
            or now - item.sampled_at > max_age_seconds
            or isinstance(item.device_count, bool)
            or not isinstance(item.device_count, int)
            or item.device_count < 0
            or not isinstance(item.reason, str)
            or not item.reason
        ):
            invalid_reason = "invalid_or_stale_input_observation"
            continue
        if item.last_activity_at is not None and (
            isinstance(item.last_activity_at, bool)
            or not isinstance(item.last_activity_at, (int, float))
            or not math.isfinite(item.last_activity_at)
            or item.last_activity_at > item.sampled_at
        ):
            invalid_reason = "invalid_input_activity_timestamp"
            continue
        if item.state is InputActivityState.IDLE and item.device_count <= 0:
            invalid_reason = "idle_without_observed_devices"
            continue
        if item.state is InputActivityState.ACTIVE and item.last_activity_at is None:
            invalid_reason = "active_without_activity_evidence"
            continue
        valid.append(item)

    # A fresh positive observation of user activity must never be hidden by
    # another monitor's uncertainty.
    active = [item for item in valid if item.state is InputActivityState.ACTIVE]
    total_devices = sum(item.device_count for item in valid)
    latest_activity = max(
        (item.last_activity_at for item in valid if item.last_activity_at is not None),
        default=None,
    )
    if active:
        return InputActivitySnapshot(
            InputActivityState.ACTIVE, float(now), latest_activity,
            total_devices, "physical_input_activity_observed",
        )

    if invalid_reason is not None or len(valid) != len(items):
        return InputActivitySnapshot(
            InputActivityState.UNKNOWN, float(now), latest_activity,
            total_devices, invalid_reason or "invalid_input_observation",
        )

    if any(item.state is InputActivityState.UNKNOWN for item in valid):
        return InputActivitySnapshot(
            InputActivityState.UNKNOWN, float(now), latest_activity,
            total_devices, "one_or_more_input_sources_unknown",
        )

    return InputActivitySnapshot(
        InputActivityState.IDLE, float(now), latest_activity,
        total_devices, "all_required_input_sources_idle",
    )
