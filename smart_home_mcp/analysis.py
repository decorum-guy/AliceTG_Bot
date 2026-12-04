"""Evidence summaries for raw power history; not a mechanical diagnosis."""

from __future__ import annotations

from datetime import datetime, timezone
import math
from typing import Any


def _aware(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Power analysis timestamps must include a timezone")
    return value.astimezone(timezone.utc)


def _timestamp(sample: dict[str, Any]) -> datetime:
    value = sample.get("last_updated") or sample.get("last_changed")
    if not isinstance(value, str):
        raise ValueError("A power sample has no timestamp; analysis cannot safely bridge this gap")
    try:
        return _aware(datetime.fromisoformat(value.replace("Z", "+00:00")))
    except ValueError:
        raise ValueError("A power sample has an invalid timestamp; analysis cannot safely bridge this gap") from None


def _factor(unit: str) -> float:
    if unit == "W":
        return 1.0
    if unit == "kW":
        return 1000.0
    raise ValueError("Power units must be explicitly W or kW")


def _power(sample: dict[str, Any], factor: float) -> float | None:
    attributes = sample.get("attributes")
    if isinstance(attributes, dict) and "unit_of_measurement" in attributes:
        # Explicit historical metadata wins over current sensor metadata.
        factor = _factor(attributes["unit_of_measurement"])
    value = sample.get("state")
    if isinstance(value, bool) or value is None:
        return None
    try:
        result = float(value) * factor
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def summarize_power(
    samples: list[dict[str, Any]],
    start: datetime,
    end: datetime,
    unit: str,
    threshold_w: float = 500.0,
    *,
    truncated: bool = False,
) -> dict[str, Any]:
    """Summarize a complete event history over the half-open interval [start,end).

    Measurements are held until the next event; this is explicitly an energy
    estimate, not the plug's metered energy. An initial state is needed to cover
    the beginning of the interval. Unknown/unavailable/non-finite values create
    gaps. A missing timestamp is fatal, because skipping it could join two
    otherwise separate known intervals. An explicitly truncated series is
    rejected instead of being mistaken for a complete one.
    """
    start, end = _aware(start), _aware(end)
    if start >= end:
        raise ValueError("Power analysis requires a positive time window")
    if truncated:
        raise ValueError("Cannot summarize truncated history; request a smaller complete interval")
    if not isinstance(samples, list) or len(samples) > 100_000:
        raise ValueError("Power samples must be a bounded list")
    factor = _factor(unit)
    if (isinstance(threshold_w, bool) or not isinstance(threshold_w, (int, float))
            or not math.isfinite(threshold_w) or threshold_w < 0):
        raise ValueError("Power threshold must be a finite nonnegative number")

    events: dict[datetime, float | None] = {}
    duplicate_count = 0
    for sample in samples:
        if not isinstance(sample, dict):
            raise ValueError("Power history must contain state objects")
        timestamp = _timestamp(sample)
        if timestamp in events:
            duplicate_count += 1
        events[timestamp] = _power(sample, factor)
    ordered = sorted(events.items())
    anchor = next(((timestamp, value) for timestamp, value in reversed(ordered)
                   if timestamp <= start), None)
    in_window = [(timestamp, value) for timestamp, value in ordered if start < timestamp < end]
    included = ([anchor] if anchor is not None else []) + in_window
    value = anchor[1] if anchor is not None else None
    cursor = start
    segments: list[tuple[datetime, datetime, float | None]] = []
    for timestamp, next_value in in_window:
        segments.append((cursor, timestamp, value))
        cursor, value = timestamp, next_value
    segments.append((cursor, end, value))

    duration = (end - start).total_seconds()
    known_seconds = 0.0
    watt_seconds = 0.0
    above_seconds = 0.0
    powers: list[float] = []
    episodes: list[dict[str, Any]] = []
    active_episode: dict[str, Any] | None = None
    previous_value: float | None = None
    for index, (segment_start, segment_end, power) in enumerate(segments):
        seconds = (segment_end - segment_start).total_seconds()
        if power is not None:
            known_seconds += seconds
            watt_seconds += power * seconds
            if not math.isfinite(watt_seconds):
                raise ValueError("Power readings exceed the supported numerical range")
            powers.append(power)
        high = power is not None and power >= threshold_w
        if high:
            above_seconds += seconds
            if active_episode is None:
                active_episode = {
                    "start": segment_start.isoformat(),
                    "end": segment_end.isoformat(),
                    "duration_seconds": seconds,
                    "left_censored": index == 0 or previous_value is None,
                    "right_censored": True,
                }
            else:
                active_episode["end"] = segment_end.isoformat()
                active_episode["duration_seconds"] += seconds
        elif active_episode is not None:
            active_episode["right_censored"] = power is None
            episodes.append(active_episode)
            active_episode = None
        previous_value = power
    if active_episode is not None:
        # A low reading exactly at the boundary establishes the end of the
        # last high-power episode, even though it contributes no energy here.
        boundary_value = events.get(end)
        active_episode["right_censored"] = boundary_value is None or boundary_value >= threshold_w
        episodes.append(active_episode)

    warnings = [
        "Energy is estimated by holding each recorded power value until the next event; it is not metered energy.",
        "Power above the configured threshold is electrical evidence, not proof of boiler temperature or steam pressure.",
        "Recorder retention, excluded entities, missed updates and sensor failure can limit the available history.",
    ]
    if known_seconds < duration:
        warnings.append("Unknown intervals are excluded from energy and mean power; they are not treated as zero.")
    if anchor is None:
        warnings.append("No initial state was supplied; the interval before the first measurement is unknown.")
    if duplicate_count:
        warnings.append("Duplicate timestamps were resolved using the last occurrence in the supplied response.")
    if len(episodes) > 100:
        warnings.append("Only the first 100 threshold episodes are listed; aggregate durations include all episodes.")
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "duration_seconds": duration,
        "input_unit": unit,
        "output_power_unit": "W",
        "sample_count": len(samples),
        "numeric_sample_count": sum(value is not None for _, value in included),
        "missing_sample_count": sum(value is None for _, value in included),
        "duplicate_timestamp_count": duplicate_count,
        "has_initial_state": anchor is not None,
        "known_duration_seconds": known_seconds,
        "unknown_duration_seconds": duration - known_seconds,
        "coverage_ratio": known_seconds / duration,
        "coverage_basis": "recorded_state_continuity_not_sensor_polling",
        "first_recorded_at": included[0][0].isoformat() if included else None,
        "last_recorded_at": included[-1][0].isoformat() if included else None,
        "maximum_hold_seconds": max((b - a).total_seconds() for a, b, power in segments if power is not None)
        if powers else None,
        "observed_min_w": min(powers) if powers else None,
        "observed_peak_w": max(powers) if powers else None,
        "time_weighted_mean_w": watt_seconds / known_seconds if known_seconds else None,
        "estimated_energy_wh": watt_seconds / 3600 if known_seconds else None,
        "energy_scope": "known_intervals_only",
        "energy_method": "piecewise_constant_power_integral",
        "threshold_w": threshold_w,
        "above_threshold_seconds": above_seconds,
        "threshold_episode_count": len(episodes),
        "threshold_episodes": episodes[:100],
        "episodes_truncated": len(episodes) > 100,
        "mechanical_diagnosis": "not_determined_from_electrical_data",
        "warnings": warnings,
    }
