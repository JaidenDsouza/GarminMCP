"""HR and pace in 30-second bins, aligned to workout steps (or laps).

Samples are irregular, so HR is time-weighted. Bins use timer time, which stops
when the watch is paused, matching how lap durations are measured.
"""

from bisect import bisect_right
from typing import Any

from garminconnect.activity_details import parse_activity_detail_metrics

from .metrics import WORK, format_duration, format_pace, normalize_lap

BIN_S = 30
MIN_LAST_BIN_S = 10  # a shorter final bin is merged into the previous one
STREAM_VERSION = 1
CHANNELS = {  # our key -> Garmin metric key
    "t": "sumDuration",  # timer seconds
    "d": "sumDistance",  # metres
    "hr": "directHeartRate",
    "v": "directSpeed",  # m/s
    "cad": "directRunCadence",
}
COLUMNS = ["time", "avg_hr", "max_hr", "pace"]


def _round(key: str, value: Any) -> Any:
    if value is None:
        return None
    return round(value, 2) if key in ("d", "v") else round(value, 1) if key == "t" else round(value)


def trim_stream(details: dict) -> dict:
    """Keep only the channels we use, as parallel lists. Empty lists (not None) mean
    the run was fetched but has no samples, so it isn't retried."""
    rows = [r for r in parse_activity_detail_metrics(details) if r.get("sumDuration") is not None]
    rows.sort(key=lambda r: r["sumDuration"])
    return {
        "version": STREAM_VERSION,
        **{key: [_round(key, r.get(garmin_key)) for r in rows] for key, garmin_key in CHANNELS.items()},
    }


def _segments(raw_laps: list[dict]) -> tuple[bool, list[dict]]:
    """Timer-time ranges to bin: one per workout step if structured, else one per lap."""
    laps = [normalize_lap(l) for l in raw_laps]
    structured = any(l["step_index"] is not None for l in laps)
    segments: list[dict] = []
    offset = 0.0
    for lap in laps:
        start, offset = offset, offset + lap["duration_s"]
        if structured and lap["step_index"] is None:
            continue  # recorded after the workout ended
        key = (lap["step_index"], lap["intensity"]) if structured else lap["index"]
        if segments and segments[-1]["key"] == key and segments[-1]["end"] == start:
            segments[-1]["end"] = offset
        else:
            segments.append({"key": key, "intensity": lap["intensity"], "start": start, "end": offset})
    return structured, segments


def _label(structured: bool, segments: list[dict]) -> None:
    reps = 0
    for i, seg in enumerate(segments, 1):
        kind = seg["intensity"]
        if not structured:
            seg["kind"], seg["label"] = "lap", f"lap {i}"
        elif kind in WORK:
            reps += 1
            seg["kind"], seg["label"] = "work", f"rep {reps}"
        elif kind in ("recovery", "rest"):
            seg["kind"] = "recovery"
            seg["label"] = f"{kind} after rep {reps}" if reps else kind
        else:
            seg["kind"], seg["label"] = kind, kind  # warmup, cooldown


def _interp(pts: list[tuple[float, float]], at: float) -> float | None:
    """Linear interpolation of cumulative distance at timer time `at`."""
    if not pts:
        return None
    i = bisect_right(pts, at, key=lambda p: p[0])
    if i == 0:
        return pts[0][1]
    if i == len(pts):
        return pts[-1][1]
    (t0, y0), (t1, y1) = pts[i - 1], pts[i]
    return y0 if t1 == t0 else y0 + (y1 - y0) * (at - t0) / (t1 - t0)


def _hr_in(ts: list[float], hrs: list[int | None], a: float, b: float) -> tuple[float | None, int | None]:
    """Time-weighted average and max HR over [a, b). Each sample holds until the next."""
    weighted, covered, peak = 0.0, 0.0, None
    for i, (t, hr) in enumerate(zip(ts, hrs)):
        if hr is None:
            continue
        until = ts[i + 1] if i + 1 < len(ts) else t
        lo, hi = max(t, a), min(until, b)
        if hi > lo:
            weighted += hr * (hi - lo)
            covered += hi - lo
        if hi > lo or a <= t < b:
            peak = hr if peak is None else max(peak, hr)
    return (round(weighted / covered) if covered else None), peak


def _bin_edges(start: float, end: float) -> list[tuple[float, float]]:
    edges, a = [], start
    while a < end - 1e-6:
        edges.append((a, min(a + BIN_S, end)))
        a += BIN_S
    if len(edges) > 1 and edges[-1][1] - edges[-1][0] < MIN_LAST_BIN_S:
        last = edges.pop()
        edges[-1] = (edges[-1][0], last[1])
    return edges


def compute_bins(stream: dict | None, raw_laps: list[dict]) -> dict | None:
    if not stream or not stream.get("t") or not raw_laps:
        return None
    ts, hrs = stream["t"], stream["hr"]
    dist = [(t, d) for t, d in zip(ts, stream["d"]) if d is not None]
    structured, segments = _segments(raw_laps)
    _label(structured, segments)

    out = []
    for seg in segments:
        rows = []
        for a, b in _bin_edges(seg["start"], seg["end"]):
            avg_hr, max_hr = _hr_in(ts, hrs, a, b)
            d0, d1 = _interp(dist, a), _interp(dist, b)
            pace = (b - a) / ((d1 - d0) / 1000) if d0 is not None and d1 is not None and d1 > d0 else None
            rows.append([format_duration(b - seg["start"]), avg_hr, max_hr, format_pace(pace)])
        out.append({
            "label": seg["label"],
            "kind": seg["kind"],
            "duration": format_duration(seg["end"] - seg["start"]),
            "rows": rows,
        })
    return {"version": STREAM_VERSION, "bin_s": BIN_S, "structured": structured,
            "columns": COLUMNS, "segments": out}


def bins_view(bins: dict, only: str | None = None) -> dict:
    """What get_session_bins returns; `only` = work / recovery filters the segments."""
    segments = bins["segments"]
    if only:
        segments = [s for s in segments if s["kind"] == only]
    return {
        "bin_seconds": bins["bin_s"],
        "aligned_to": "workout steps" if bins["structured"] else "laps",
        "columns": bins["columns"],
        "time_note": "time = end of the bin, counted from the start of the step (timer time, pauses excluded)",
        "segments": segments,
    }
