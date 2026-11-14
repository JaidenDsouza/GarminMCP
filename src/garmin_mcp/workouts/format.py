"""Our workout step format: input models for the tool schema, plus validation.

A step is either a single step (warmup/run/recover/rest/cooldown) with exactly one
duration (distance_km, time or lap_button) and at most one target (pace, hr_zone or
hr_range), or a repeat with a count and child steps. Repeats nest one level only.
All values are strings because Claude Desktop drops integer arguments.

The tool-call models only describe the shape; validate_steps() checks the values
and reports every problem with the step it belongs to.
"""

import json
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

SimpleType = Literal["warmup", "run", "recover", "rest", "cooldown"]

_DIST = Field(None, description='Distance in km, e.g. "1.00" or "0.4".')
_TIME = Field(None, description='Duration "m:ss" or "h:mm:ss", e.g. "2:00".')
_LAP = Field(None, description="true = the step ends when the lap button is pressed.")
_PACE = Field(None, description='Pace range min/km, faster first, e.g. "4:55-5:05".')
_HR_ZONE = Field(None, description='Heart-rate zone "1" to "5".')
_HR_RANGE = Field(None, description='Heart-rate range in bpm, e.g. "150-160".')


class ChildStep(BaseModel):
    """A step inside a repeat."""

    model_config = ConfigDict(extra="forbid")
    type: SimpleType
    distance_km: str | None = _DIST
    time: str | None = _TIME
    lap_button: bool | None = _LAP
    pace: str | None = _PACE
    hr_zone: str | None = _HR_ZONE
    hr_range: str | None = _HR_RANGE


class StepIn(BaseModel):
    """A top-level step. type "repeat" takes count + steps instead of a duration."""

    model_config = ConfigDict(extra="forbid")
    type: Literal["warmup", "run", "recover", "rest", "cooldown", "repeat"]
    distance_km: str | None = _DIST
    time: str | None = _TIME
    lap_button: bool | None = _LAP
    pace: str | None = _PACE
    hr_zone: str | None = _HR_ZONE
    hr_range: str | None = _HR_RANGE
    count: str | None = Field(None, description='Repeat only: number of repetitions, e.g. "6".')
    steps: list[ChildStep] | None = Field(None, description="Repeat only: the steps to repeat.")


MAX_STEPS = 30
MAX_CHILD_STEPS = 10
DURATION_FIELDS = ("distance_km", "time", "lap_button")
TARGET_FIELDS = ("pace", "hr_zone", "hr_range")

_DIST_RE = re.compile(r"^\d{1,3}(\.\d{1,3})?$")
_TIME_RE = re.compile(r"^(?:(\d{1,2}):)?(\d{1,3}):([0-5]\d)$")
_PACE_RE = re.compile(r"^(\d{1,2}):([0-5]\d)\s*-\s*(\d{1,2}):([0-5]\d)$")
_HR_RANGE_RE = re.compile(r"^(\d{2,3})\s*-\s*(\d{2,3})$")


def parse_time(value: str) -> int:
    """'2:00' -> 120, '1:05:00' -> 3900."""
    m = _TIME_RE.match(value.strip())
    if not m:
        raise ValueError(f'time {value!r} must be "m:ss" or "h:mm:ss"')
    h, mins, secs = int(m.group(1) or 0), int(m.group(2)), int(m.group(3))
    if m.group(1) and mins > 59:
        raise ValueError(f"time {value!r} has more than 59 minutes")
    total = h * 3600 + mins * 60 + secs
    if total <= 0:
        raise ValueError(f"time {value!r} must be longer than 0")
    return total


def parse_distance_km(value: str) -> float:
    if not _DIST_RE.match(value.strip()):
        raise ValueError(f'distance_km {value!r} must be a number of km, e.g. "1.00"')
    km = float(value)
    if not 0 < km <= 100:
        raise ValueError(f"distance_km {value!r} must be between 0 and 100")
    return km


def parse_pace(value: str) -> tuple[int, int]:
    """'4:55-5:05' -> (295, 305) seconds per km, faster first."""
    m = _PACE_RE.match(value.strip())
    if not m:
        raise ValueError(f'pace {value!r} must be a min/km range, e.g. "4:55-5:05"')
    fast = int(m.group(1)) * 60 + int(m.group(2))
    slow = int(m.group(3)) * 60 + int(m.group(4))
    if fast > slow:
        raise ValueError(f'pace {value!r} is backwards: put the faster pace first, e.g. "4:55-5:05"')
    if fast < 120 or slow > 20 * 60:
        raise ValueError(f"pace {value!r} must be between 2:00 and 20:00 per km")
    return fast, slow


def parse_hr_zone(value: str) -> int:
    if value.strip() not in {"1", "2", "3", "4", "5"}:
        raise ValueError(f'hr_zone {value!r} must be "1" to "5"')
    return int(value)


def parse_hr_range(value: str) -> tuple[int, int]:
    m = _HR_RANGE_RE.match(value.strip())
    if not m:
        raise ValueError(f'hr_range {value!r} must be bpm low-high, e.g. "150-160"')
    low, high = int(m.group(1)), int(m.group(2))
    if low >= high:
        raise ValueError(f"hr_range {value!r}: the first number must be lower")
    if low < 60 or high > 230:
        raise ValueError(f"hr_range {value!r} must be within 60-230 bpm")
    return low, high


_PARSERS = {
    "distance_km": parse_distance_km,
    "time": parse_time,
    "pace": parse_pace,
    "hr_zone": parse_hr_zone,
    "hr_range": parse_hr_range,
}


def _clean(step: dict) -> dict:
    """Drop empty fields; strip strings."""
    out = {}
    for k, v in step.items():
        if v is None or v is False:
            continue
        out[k] = v.strip() if isinstance(v, str) else v
    return out


def _check_simple(step: dict, where: str, errors: list[str]) -> dict:
    durations = [f for f in DURATION_FIELDS if f in step]
    targets = [f for f in TARGET_FIELDS if f in step]
    for extra in ("count", "steps"):
        if extra in step:
            errors.append(f"{where}: {extra!r} is only allowed on a repeat step")
    if len(durations) != 1:
        found = ", ".join(durations) or "none"
        errors.append(f"{where}: needs exactly one of distance_km, time or lap_button (found: {found})")
    if len(targets) > 1:
        errors.append(f"{where}: at most one target among pace, hr_zone, hr_range (found: {', '.join(targets)})")
    for field, parse in _PARSERS.items():
        if field in step:
            try:
                parse(step[field])
            except ValueError as e:
                errors.append(f"{where}: {e}")
    return {k: v for k, v in step.items() if k not in ("count", "steps")}


def validate_steps(raw: list | str) -> list[dict]:
    """Check steps and return them cleaned (our stored format). Raises ValueError
    listing every problem, each prefixed with the step it belongs to."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as e:
            raise ValueError(f"steps is not valid JSON: {e}") from None
    if not isinstance(raw, list) or not raw:
        raise ValueError("steps must be a non-empty list of step objects")
    if len(raw) > MAX_STEPS:
        raise ValueError(f"at most {MAX_STEPS} top-level steps")

    errors: list[str] = []
    cleaned: list[dict] = []
    for i, item in enumerate(raw, 1):
        model = StepIn.model_validate(item) if isinstance(item, dict) else item
        step = _clean(model.model_dump())
        where = f"step {i} ({step.get('type')})"
        if step["type"] != "repeat":
            cleaned.append(_check_simple(step, where, errors))
            continue

        for f in DURATION_FIELDS + TARGET_FIELDS:
            if f in step:
                errors.append(f"{where}: a repeat has no {f}; put it on the steps inside")
        count = step.get("count")
        if count is None or not count.isdigit() or not 2 <= int(count) <= 50:
            errors.append(f'{where}: count must be "2" to "50" (got {count!r})')
        children = step.get("steps") or []
        if not children:
            errors.append(f"{where}: needs at least one step inside")
        if len(children) > MAX_CHILD_STEPS:
            errors.append(f"{where}: at most {MAX_CHILD_STEPS} steps inside a repeat")
        kids = [
            _check_simple(_clean(c), f"{where} > step {j} ({c.get('type')})", errors)
            for j, c in enumerate(children, 1)
        ]
        cleaned.append({"type": "repeat", "count": count, "steps": kids})

    if errors:
        raise ValueError("Invalid steps:\n- " + "\n- ".join(errors))
    return cleaned


def total_distance(steps: list[dict]) -> tuple[float, bool]:
    """Total metres from distance steps, and whether some steps have no distance
    (time or lap-button steps), making the total a lower bound."""
    metres, partial = 0.0, False
    for s in steps:
        if s["type"] == "repeat":
            inner, inner_partial = total_distance(s["steps"])
            metres += inner * int(s["count"])
            partial |= inner_partial
        elif "distance_km" in s:
            metres += float(s["distance_km"]) * 1000
        else:
            partial = True
    return metres, partial


def describe(steps: list[dict]) -> str:
    """One-line human summary, e.g. 'warmup 2 km; 6x (run 0.8 km @ 4:55-5:05; recover 2:00)'."""

    def one(s: dict) -> str:
        if s["type"] == "repeat":
            return f"{s['count']}x ({'; '.join(one(c) for c in s['steps'])})"
        if "distance_km" in s:
            dur = f"{float(s['distance_km']):g} km"
        elif "time" in s:
            dur = s["time"]
        else:
            dur = "until lap"
        target = ""
        if "pace" in s:
            target = f" @ {s['pace']}/km"
        elif "hr_zone" in s:
            target = f" @ HR zone {s['hr_zone']}"
        elif "hr_range" in s:
            target = f" @ HR {s['hr_range']}"
        return f"{s['type']} {dur}{target}"

    return "; ".join(one(s) for s in steps)
