"""Run metrics computed from Garmin laps.

Garmin tags each lap with its workout step (wktStepIndex). Auto-laps inside one
step share the index, so consecutive laps with the same step are grouped into a
segment, which corresponds to one actual interval, recovery, warmup or cooldown.
"""

from typing import Any

WORK = {"active", "interval"}
DROPPED_LAP_KEYS = {"lengthDTOs", "connectIQMeasurement"}


def format_pace(sec_per_km: float | None) -> str | None:
    if not sec_per_km:
        return None
    total = round(sec_per_km)
    return f"{total // 60}:{total % 60:02d}/km"


def format_duration(seconds: float | None) -> str | None:
    if seconds is None:
        return None
    s = round(seconds)
    h, m, sec = s // 3600, s % 3600 // 60, s % 60
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def _pace(duration_s: float, distance_m: float) -> float | None:
    return duration_s / (distance_m / 1000) if distance_m > 0 else None


def clean_raw_laps(raw_laps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: v for k, v in lap.items() if k not in DROPPED_LAP_KEYS} for lap in raw_laps]


def normalize_lap(raw: dict[str, Any]) -> dict[str, Any]:
    distance = raw.get("distance") or 0.0
    duration = raw.get("duration") or 0.0
    return {
        "index": raw.get("lapIndex"),
        "step_index": raw.get("wktStepIndex"),
        "intensity": (raw.get("intensityType") or "active").lower(),
        "distance_m": distance,
        "duration_s": duration,
        "pace_s_per_km": _pace(duration, distance),
        "avg_hr": raw.get("averageHR"),
        "max_hr": raw.get("maxHR"),
        "cadence": raw.get("averageRunCadence"),
    }


def _weighted_hr(parts: list[dict[str, Any]]) -> float | None:
    with_hr = [(p["avg_hr"], p["duration_s"]) for p in parts if p.get("avg_hr")]
    total = sum(d for _, d in with_hr)
    return round(sum(hr * d for hr, d in with_hr) / total, 1) if total else None


def _combine(laps: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    distance = sum(l["distance_m"] for l in laps)
    duration = sum(l["duration_s"] for l in laps)
    max_hrs = [l["max_hr"] for l in laps if l.get("max_hr")]
    return {
        **extra,
        "distance_m": round(distance, 1),
        "duration_s": round(duration, 1),
        "pace_s_per_km": _pace(duration, distance),
        "avg_hr": _weighted_hr(laps),
        "max_hr": max(max_hrs) if max_hrs else None,
        "lap_count": len(laps),
    }


def build_segments(laps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not any(l["step_index"] is not None for l in laps):
        return []
    segments: list[dict[str, Any]] = []
    group: list[dict[str, Any]] = []
    for lap in laps:
        if lap["step_index"] is None:  # recorded after the workout ended
            continue
        if group and (lap["step_index"], lap["intensity"]) != (group[0]["step_index"], group[0]["intensity"]):
            segments.append(_combine(group, step_index=group[0]["step_index"], intensity=group[0]["intensity"]))
            group = []
        group.append(lap)
    if group:
        segments.append(_combine(group, step_index=group[0]["step_index"], intensity=group[0]["intensity"]))
    return segments


def _block_summary(segments: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not segments:
        return None
    paces = [s["pace_s_per_km"] for s in segments if s["pace_s_per_km"]]
    combined = _combine(segments)
    return {
        "count": len(segments),
        "distance_m": combined["distance_m"],
        "duration_s": combined["duration_s"],
        "avg_pace_s_per_km": combined["pace_s_per_km"],
        "fastest_pace_s_per_km": min(paces) if paces else None,
        "slowest_pace_s_per_km": max(paces) if paces else None,
        "avg_hr": combined["avg_hr"],
    }


def _hr_drift(laps: list[dict[str, Any]]) -> float | None:
    """Average HR of the second half minus the first half, split by time."""
    total = sum(l["duration_s"] for l in laps)
    if total == 0:
        return None
    first, second, elapsed = [], [], 0.0
    for lap in laps:
        (first if elapsed + lap["duration_s"] / 2 < total / 2 else second).append(lap)
        elapsed += lap["duration_s"]
    a, b = _weighted_hr(first), _weighted_hr(second)
    return round(b - a, 1) if a is not None and b is not None else None


def compute_metrics(raw_laps: list[dict[str, Any]]) -> dict[str, Any]:
    laps = [normalize_lap(l) for l in raw_laps]
    segments = build_segments(laps)
    full_km = [l for l in laps if l["distance_m"] >= 900 and l["pace_s_per_km"]]
    return {
        "version": 1,  # bump when metrics change; recompute from stored laps
        "structured": bool(segments),
        "segments": segments,
        "work": _block_summary([s for s in segments if s["intensity"] in WORK]),
        "recovery": _block_summary([s for s in segments if s["intensity"] in {"recovery", "rest"}]),
        "fastest_split_s_per_km": min((l["pace_s_per_km"] for l in full_km), default=None),
        "slowest_split_s_per_km": max((l["pace_s_per_km"] for l in full_km), default=None),
        "hr_drift_bpm": _hr_drift(laps),
    }
