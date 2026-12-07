"""Canonical GSB1109-PERSONAL-62277 narrative scenarios.

The numbers here are the exact small sheets from the task statement.  They are
also used by ``scripts/build_fixtures.py`` to generate the range-registered
long archive (including the real BSON receipt stream) and by the demo/tests.
"""
from __future__ import annotations

from pathlib import Path

TASK_ID = "GSB1109-PERSONAL-62277"
TASK_KEY = TASK_ID
ALPHA_SHIFT = "alpha-four-receipts"
GAMMA_SHIFT = "gamma-600-700"
OTHER_KEY = "GSB1109-OTHER"
BETA_SHIFT = "beta-isolated-device"

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = WORKSPACE_ROOT / "data"
ARCHIVE_DIR = DATA_DIR / "long_archive"
REPORTS_DIR = WORKSPACE_ROOT / "reports"

BASE_ISO = "1970-01-01T00:00:00+00:00"

# Four old receipts in original order; the BSON UTCdatetime column only
# retains these millisecond values (produced by the legacy codec rounding).
ALPHA_RECEIPTS = [
    {"rid": "R1", "order": 0, "bson_ms": 0},
    {"rid": "R2", "order": 1, "bson_ms": 1},
    {"rid": "R3", "order": 2, "bson_ms": 1},
    {"rid": "R4", "order": 3, "bson_ms": 2},
]

# Device sheets: (pid, raw microseconds, seq, display label).
ALPHA_DEVICES = [
    {
        "did": "jia", "label": "甲",
        "permits": [0, -2],
        "points": [("p501", 501, 0, "501"), ("p1501", 1501, 1, "1501")],
    },
    {
        "did": "yi", "label": "乙",
        "permits": [0, 2],
        "points": [("p499", 499, 0, "499"), ("p1499", 1499, 1, "1499")],
    },
]

# Second mini-case: one device, two points, permits +0/+100, two 1 ms receipts.
GAMMA_RECEIPTS = [
    {"rid": "Q1", "order": 0, "bson_ms": 1},
    {"rid": "Q2", "order": 1, "bson_ms": 1},
]
GAMMA_DEVICES = [
    {
        "did": "ding", "label": "丁",
        "permits": [0, 100],
        "points": [("p600", 600, 0, "600"), ("p700", 700, 1, "700")],
    },
]

# An unrelated shift/device registered in the same long archive; it must never
# influence the alpha or gamma conclusions.
BETA_RECEIPTS = [
    {"rid": "B1", "order": 0, "bson_ms": 0},
    {"rid": "B2", "order": 1, "bson_ms": 1},
]
BETA_DEVICES = [
    {
        "did": "bing", "label": "丙",
        "permits": [0, 5],
        "points": [("p300", 300, 0, "300"), ("p900", 900, 1, "900")],
    },
]

# Evidence tickets used by the scripted sequence.
E1_ATTRIBUTION = {
    "tid": "E1",
    "kind": "attribution",
    "receipt": "R2",
    "point": "jia/p501",
    "note": "补证：第二个收件确是甲设备原始 501µs 测点",
}
T1_RECEIPT_GAP = {
    "tid": "T1",
    "kind": "receipt_interval",
    "frm": "R2",
    "to": "R3",
    "delta_us": 998,
    "note": "第三收件实际时刻减第二收件为 998µs",
}
T2_POINT_GAP = {
    "tid": "T2",
    "kind": "point_interval",
    "frm": "yi/p1499",
    "to": "jia/p1501",
    "delta_us": 2,
    "note": "甲的 1501 点实际时刻比乙的 1499 点晚 2µs",
}
CONTRADICTORY_GAP = {
    "tid": "X1",
    "kind": "receipt_interval",
    "frm": "R2",
    "to": "R3",
    "delta_us": 0,
    "note": "与 E1 定出的 998µs 间距矛盾的示例票",
}
GAMMA_VALID_GAP = {
    "tid": "G1",
    "kind": "point_interval",
    "frm": "ding/p600",
    "to": "ding/p700",
    "delta_us": 100,
    "note": "同设备后一点始终晚 100µs（校时抵消）",
}
GAMMA_MIXED_GAP = {
    "tid": "G2",
    "kind": "point_interval",
    "frm": "ding/p600",
    "to": "ding/p700",
    "delta_us": 200,
    "note": "把 +0 校时下的 700 与 +100 校时下的 600 混算才会得到的伪差值",
}

# The four baseline alpha worlds, identified by calibration and mapping.
ALPHA_EXPECTED_WORLDS = [
    {
        "calibration": {"jia": 0, "yi": 0},
        "assignment": {
            "R1": "yi/p499", "R2": "jia/p501",
            "R3": "yi/p1499", "R4": "jia/p1501",
        },
        "actual_us": {"R1": 499, "R2": 501, "R3": 1499, "R4": 1501},
    },
    {
        "calibration": {"jia": 0, "yi": 0},
        "assignment": {
            "R1": "yi/p499", "R2": "yi/p1499",
            "R3": "jia/p501", "R4": "jia/p1501",
        },
        "actual_us": {"R1": 499, "R2": 1499, "R3": 501, "R4": 1501},
    },
    {
        "calibration": {"jia": -2, "yi": 2},
        "assignment": {
            "R1": "jia/p501", "R2": "jia/p1501",
            "R3": "yi/p499", "R4": "yi/p1499",
        },
        "actual_us": {"R1": 499, "R2": 1499, "R3": 501, "R4": 1501},
    },
    {
        "calibration": {"jia": -2, "yi": 2},
        "assignment": {
            "R1": "jia/p501", "R2": "yi/p499",
            "R3": "jia/p1501", "R4": "yi/p1499",
        },
        "actual_us": {"R1": 499, "R2": 501, "R3": 1499, "R4": 1501},
    },
]

FINAL_ALPHA_MAPPING = ALPHA_EXPECTED_WORLDS[0]["assignment"]
FINAL_ALPHA_ACTUAL_US = ALPHA_EXPECTED_WORLDS[0]["actual_us"]
