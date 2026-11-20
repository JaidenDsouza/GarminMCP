"""Planned vs actual for one linked run: the numbers side by side, no verdict.

Step by step when the run was done from the workout on the watch: each lap carries
the watch's step index (wktStepIndex). The watch numbers steps in order, and a repeat
takes its own index after the steps it repeats (checked against real runs), e.g.
warmup 0, run 1, recover 2, (repeat 3), cooldown 4. Otherwise only totals compare.
"""

from ..activities.metrics import WORK, format_duration, format_pace
from ..shared.db import Session, Workout
from ..workouts.format import describe, parse_hr_range, parse_pace, parse_time


def _km(m: float | None) -> float | None:
    return round(m / 1000, 2) if m is not None else None


def by_watch_index(steps: list[dict]) -> dict[int, dict]:
    out, i = {}, 0
    for s in steps:
        if s["type"] == "repeat":
            for child in s["steps"]:
                out[i] = child
                i += 1
            i += 1  # the repeat itself
        else:
            out[i] = s
            i += 1
    return out


def planned_seconds(steps: list[dict]) -> tuple[int, bool]:
    """Total of the timed steps, and whether other steps (distance, lap button) add to it."""
    total, partial = 0, False
    for s in steps:
        if s["type"] == "repeat":
            inner, inner_partial = planned_seconds(s["steps"])
            total += inner * int(s["count"])
            partial |= inner_partial
        elif "time" in s:
            total += parse_time(s["time"])
        else:
            partial = True
    return total, partial


def planned_reps(steps: list[dict]) -> int:
    reps = 0
    for s in steps:
        if s["type"] == "repeat":
            reps += int(s["count"]) * sum(c["type"] == "run" for c in s["steps"])
        elif s["type"] == "run":
            reps += 1
    return reps


def _off(actual: float | None, low: float, high: float) -> float | None:
    """0 inside the range, else how far outside (negative = below low)."""
    if actual is None:
        return None
    return actual - low if actual < low else actual - high if actual > high else 0


def _vs_target(step: dict, seg: dict) -> dict:
    if "pace" in step:
        fast, slow = parse_pace(step["pace"])
        off = _off(seg["pace_s_per_km"], fast, slow)
        if off is None:
            return {}
        text = "in range" if off == 0 else f"{abs(round(off))} s/km {'fast' if off < 0 else 'slow'}"
        return {"vs_target": text, "in_target": off == 0}
    if "hr_range" in step:
        low, high = parse_hr_range(step["hr_range"])
        off = _off(seg["avg_hr"], low, high)
        if off is None:
            return {}
        text = "in range" if off == 0 else f"{abs(round(off))} bpm {'under' if off < 0 else 'over'}"
        return {"vs_target": text, "in_target": off == 0}
    return {}  # HR zones: no zone limits stored, so only the HR is shown


def compare(w: Workout, s: Session) -> dict:
    seconds, time_partial = planned_seconds(w.steps)
    totals = {
        "planned_km": _km(w.total_distance_m) or None,
        "planned_time": format_duration(seconds) if seconds else None,
        "planned_is_minimum": bool(w.distance_is_partial and w.total_distance_m) or bool(seconds and time_partial),
        "actual_km": _km(s.distance_m),
        "actual_time": format_duration(s.duration_s),
    }
    segments = (s.metrics or {}).get("segments") or []
    from_watch = w.garmin_workout_id is not None and s.garmin_workout_id == w.garmin_workout_id
    if not (from_watch and segments):
        return {
            "compared_by": "totals",
            "why": "the run wasn't done from this workout on the watch, so steps can't be matched",
            "totals": totals,
        }

    plan = by_watch_index(w.steps)
    steps, reps, with_target, in_target = [], 0, 0, 0
    for seg in segments:
        kind = seg["intensity"]
        if kind in WORK:
            reps += 1
            label = f"rep {reps}"
        elif kind in ("recovery", "rest"):
            label = f"{kind} after rep {reps}" if reps else kind
        else:
            label = kind
        step = plan.get(seg["step_index"])
        row = {
            "step": label,
            "planned": describe([step]) if step else None,
            "distance_km": _km(seg["distance_m"]),
            "time": format_duration(seg["duration_s"]),
            "pace": format_pace(seg["pace_s_per_km"]),
            "avg_hr": seg["avg_hr"],
        }
        if step:
            row.update(_vs_target(step, seg))
            if kind in WORK and "in_target" in row:
                with_target += 1
                in_target += row["in_target"]
        steps.append(row)
    return {
        "compared_by": "steps",
        "totals": totals,
        "reps": {"planned": planned_reps(w.steps), "done": reps,
                 "with_target": with_target, "in_target": in_target},
        "steps": steps,
    }
