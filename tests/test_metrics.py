from conftest import lap

from garmin_mcp.activities.metrics import build_segments, compute_metrics, format_pace, normalize_lap

# 2 km warmup (auto-laps), 3 x (1 km work, 400 m recovery), cooldown, then a stray lap.
INTERVALS = [
    lap(1, 0, "WARMUP", 1000, 360, 130), lap(2, 0, "WARMUP", 1000, 350, 135),
    lap(3, 1, "ACTIVE", 1000, 300, 160), lap(4, 2, "RECOVERY", 400, 180, 140),
    lap(5, 1, "ACTIVE", 1000, 296, 164), lap(6, 2, "RECOVERY", 400, 180, 142),
    lap(7, 1, "ACTIVE", 1000, 304, 166), lap(8, 3, "COOLDOWN", 1000, 380, 145),
    lap(9, None, "ACTIVE", 30, 11, 146),
]


def test_format_pace():
    assert format_pace(300) == "5:00/km"
    assert format_pace(352.4) == "5:52/km"
    assert format_pace(None) is None


def test_autolaps_in_one_step_merge_into_one_segment():
    segs = build_segments([normalize_lap(l) for l in INTERVALS])
    assert [s["intensity"] for s in segs] == [
        "warmup", "active", "recovery", "active", "recovery", "active", "cooldown"
    ]
    assert segs[0]["distance_m"] == 2000 and segs[0]["lap_count"] == 2


def test_repeats_of_same_step_stay_separate_and_stray_lap_is_dropped():
    m = compute_metrics(INTERVALS)
    assert m["structured"] is True
    assert m["work"]["count"] == 3
    assert m["work"]["fastest_pace_s_per_km"] == 296
    assert m["work"]["slowest_pace_s_per_km"] == 304
    assert m["work"]["avg_pace_s_per_km"] == 300  # 900 s over 3 km
    assert m["recovery"]["count"] == 2


def test_hr_is_time_weighted():
    m = compute_metrics([lap(1, 0, "ACTIVE", 1000, 100, 150), lap(2, 0, "ACTIVE", 1000, 300, 170)])
    assert m["segments"][0]["avg_hr"] == 165.0  # (150*100 + 170*300) / 400


def test_unstructured_run_has_no_segments_but_has_splits_and_drift():
    easy = [lap(i, None, "ACTIVE", 1000, 330, 140 + i) for i in range(1, 7)]
    m = compute_metrics(easy)
    assert m["structured"] is False and m["segments"] == [] and m["work"] is None
    assert m["fastest_split_s_per_km"] == 330
    assert m["hr_drift_bpm"] == 3.0  # laps 4-6 avg 145 vs laps 1-3 avg 142
