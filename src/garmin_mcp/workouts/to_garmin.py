"""Translate our step format (already validated) into Garmin's workout JSON.

Garmin details this has to get right:
- steps are numbered by stepOrder across the whole workout, including steps
  inside repeats (a repeat group takes a number, then its children follow);
- each repeat group gets its own childStepId (1, 2, ...), shared by its children;
- pace targets are speeds in m/s, with the slower pace as targetValueOne;
- type IDs come from Garmin's /workout/types dictionary.
"""

from garminconnect.workout import ConditionType, SportType, StepType, TargetType

from .format import parse_distance_km, parse_hr_range, parse_hr_zone, parse_pace, parse_time

RUNNING = {"sportTypeId": SportType.RUNNING, "sportTypeKey": "running", "displayOrder": 1}

# Our step type -> Garmin step type (id, key). "run" is Garmin's "interval".
STEP_TYPES = {
    "warmup": (StepType.WARMUP, "warmup"),
    "cooldown": (StepType.COOLDOWN, "cooldown"),
    "run": (StepType.INTERVAL, "interval"),
    "recover": (StepType.RECOVERY, "recovery"),
    "rest": (StepType.REST, "rest"),
    "repeat": (StepType.REPEAT, "repeat"),
}
CONDITIONS = {
    "lap_button": (ConditionType.LAP_BUTTON, "lap.button"),
    "time": (ConditionType.TIME, "time"),
    "distance_km": (ConditionType.DISTANCE, "distance"),
    "iterations": (ConditionType.ITERATIONS, "iterations"),
}
TARGETS = {
    None: (TargetType.NO_TARGET, "no.target"),
    "hr": (TargetType.HEART_RATE_ZONE, "heart.rate.zone"),
    "pace": (TargetType.PACE_ZONE, "pace.zone"),
}
# Used only for Garmin's duration estimate when a distance step has no pace target.
DEFAULT_PACE_S_PER_KM = 360


def _step_type(kind: str) -> dict:
    tid, key = STEP_TYPES[kind]
    return {"stepTypeId": tid, "stepTypeKey": key, "displayOrder": tid}


def _condition(kind: str) -> dict:
    cid, key = CONDITIONS[kind]
    return {
        "conditionTypeId": cid,
        "conditionTypeKey": key,
        "displayOrder": cid,
        "displayable": kind != "iterations",
    }


def _target(kind: str | None) -> dict:
    tid, key = TARGETS[kind]
    return {"workoutTargetTypeId": tid, "workoutTargetTypeKey": key, "displayOrder": tid}


def pace_to_mps(seconds_per_km: int) -> float:
    return round(1000 / seconds_per_km, 6)


def _executable(step: dict, order: int, child_id: int | None) -> tuple[dict, float]:
    """One Garmin ExecutableStepDTO, plus its estimated duration in seconds."""
    out: dict = {
        "type": "ExecutableStepDTO",
        "stepOrder": order,
        "stepType": _step_type(step["type"]),
    }
    if child_id is not None:
        out["childStepId"] = child_id

    pace = parse_pace(step["pace"]) if "pace" in step else None
    if "distance_km" in step:
        km = parse_distance_km(step["distance_km"])
        out["endCondition"] = _condition("distance_km")
        out["endConditionValue"] = round(km * 1000, 1)
        estimate = km * (sum(pace) / 2 if pace else DEFAULT_PACE_S_PER_KM)
    elif "time" in step:
        seconds = parse_time(step["time"])
        out["endCondition"] = _condition("time")
        out["endConditionValue"] = float(seconds)
        estimate = seconds
    else:
        out["endCondition"] = _condition("lap_button")
        estimate = 0

    if pace:
        fast, slow = pace
        out["targetType"] = _target("pace")
        out["targetValueOne"] = pace_to_mps(slow)  # lower speed
        out["targetValueTwo"] = pace_to_mps(fast)  # higher speed
    elif "hr_zone" in step:
        out["targetType"] = _target("hr")
        out["zoneNumber"] = parse_hr_zone(step["hr_zone"])
    elif "hr_range" in step:
        low, high = parse_hr_range(step["hr_range"])
        out["targetType"] = _target("hr")
        out["targetValueOne"] = float(low)
        out["targetValueTwo"] = float(high)
    else:
        out["targetType"] = _target(None)
    return out, estimate


def to_garmin(name: str, steps: list[dict], description: str | None = None) -> dict:
    """Build the full Garmin workout JSON for upload_workout / update_workout."""
    order = 0
    repeat_groups = 0
    total_estimate = 0.0
    garmin_steps: list[dict] = []

    for step in steps:
        order += 1
        if step["type"] != "repeat":
            out, est = _executable(step, order, None)
            garmin_steps.append(out)
            total_estimate += est
            continue

        repeat_groups += 1
        count = int(step["count"])
        group = {
            "type": "RepeatGroupDTO",
            "stepOrder": order,
            "stepType": _step_type("repeat"),
            "childStepId": repeat_groups,
            "numberOfIterations": count,
            "smartRepeat": False,
            "endCondition": _condition("iterations"),
            "endConditionValue": float(count),
            "workoutSteps": [],
        }
        group_estimate = 0.0
        for child in step["steps"]:
            order += 1
            out, est = _executable(child, order, repeat_groups)
            group["workoutSteps"].append(out)
            group_estimate += est
        garmin_steps.append(group)
        total_estimate += group_estimate * count

    workout = {
        "workoutName": name,
        "sportType": RUNNING,
        "estimatedDurationInSecs": int(round(total_estimate)),
        "workoutSegments": [
            {"segmentOrder": 1, "sportType": RUNNING, "workoutSteps": garmin_steps}
        ],
    }
    if description:
        workout["description"] = description
    return workout
