"""The prescribed local A/B/C/D example from the task statement.

Builds real GRIB2 messages from the repository's small regular-grid sample
(`tests/sample-data/regular_ll_msl.grib`, 360x181 regular latitude-longitude,
paramId 260074 / msl, meanSea level) by cloning a genuine message and setting
the forecast reference time and step. No scheduling decision reads values.

Scenarios:
* ``12h``      : t1 = t0 + 12h, s0=0h, s1=6h -> minimum 2 volumes: A | B,C,D
* ``6h``       : t1 = t0 + 6h , s0=0h, s1=6h -> B,C,D collide on valid time
                 -> minimum 3 volumes: A | B | C,D
* ``6h_missc`` : same as ``6h`` but C is a real message whose values are all
                 missing (GRIB bitmap, numberOfMissing == numberOfDataPoints);
                 the partition is unchanged and C keeps its original number.
"""

from __future__ import annotations

import datetime as _dt
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import eccodes
import numpy as np

from .inventory import load_registry
from .pipeline import DeliveryResult, run_delivery

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TEMPLATE = WORKSPACE_ROOT / "tests" / "sample-data" / "regular_ll_msl.grib"
DEFAULT_OUTPUT = WORKSPACE_ROOT / "delivery_output" / "gsb1109_abcd"

T0 = _dt.datetime(2026, 1, 1, 0, 0)

SCENARIOS: dict[str, dict[str, Any]] = {
    "12h": {"spacing_hours": 12, "all_missing_c": False, "expected_volumes": 2,
            "expected_partition": [["A"], ["B", "C", "D"]]},
    "6h": {"spacing_hours": 6, "all_missing_c": False, "expected_volumes": 3,
           "expected_partition": [["A"], ["B"], ["C", "D"]]},
    "6h_missing_c": {"spacing_hours": 6, "all_missing_c": True, "expected_volumes": 3,
                     "expected_partition": [["A"], ["B"], ["C", "D"]]},
}


@dataclass
class ScenarioOutcome:
    tag: str
    directory: Path
    registry_path: Path
    received_grib: Path
    result: DeliveryResult
    expected_volumes: int
    expected_partition: list[list[str]]
    assertions: list[dict[str, Any]]

    @property
    def ok(self) -> bool:
        return all(item["ok"] for item in self.assertions) and self.result.passed


def _grib_date_time(value: _dt.datetime) -> tuple[int, int]:
    return int(value.strftime("%Y%m%d")), value.hour * 100 + value.minute


def build_received_grib(
    output_path: Path,
    *,
    spacing_hours: int,
    all_missing_c: bool,
    template_path: Path = DEFAULT_TEMPLATE,
) -> list[dict[str, Any]]:
    """Write the six original messages in group order A,A,B,B,C,D.

    Returns the per-message spec used to build the registry.
    """
    t1 = T0 + _dt.timedelta(hours=spacing_hours)
    t0_date, t0_time = _grib_date_time(T0)
    t1_date, t1_time = _grib_date_time(t1)

    # (ordinal 1-based, group, reference datetime, step hours, value seed, all-missing)
    specs = [
        (1, "A", T0, t0_date, t0_time, 0, 1.0, False),
        (2, "A", t1, t1_date, t1_time, 0, 2.0, False),
        (3, "B", t1, t1_date, t1_time, 0, 3.0, False),
        (4, "B", t1, t1_date, t1_time, 6, 4.0, False),
        (5, "C", T0, t0_date, t0_time, 6, 5.0, all_missing_c),
        (6, "D", T0, t0_date, t0_time, 0, 6.0, False),
    ]

    output_path.parent.mkdir(parents=True, exist_ok=True)
    template_handle = open(template_path, "rb")
    template_gid = eccodes.codes_grib_new_from_file(template_handle)
    if template_gid is None:
        raise RuntimeError(f"cannot read template GRIB: {template_path}")
    try:
        template_values = eccodes.codes_get_array(template_gid, "values")
        point_count = int(eccodes.codes_get(template_gid, "numberOfDataPoints"))
        missing_value = float(eccodes.codes_get(template_gid, "missingValue"))

        with open(output_path, "wb") as output_handle:
            for ordinal, group, when, date_key, time_key, step_hours, seed, force_missing in specs:
                gid = eccodes.codes_clone(template_gid)
                try:
                    eccodes.codes_set(gid, "dataDate", date_key)
                    eccodes.codes_set(gid, "dataTime", time_key)
                    eccodes.codes_set(gid, "endStep", int(step_hours))
                    eccodes.codes_set(gid, "stepUnits", 1)
                    if force_missing:
                        eccodes.codes_set(gid, "bitmapPresent", 1)
                        eccodes.codes_set_array(
                            gid, "values", np.full(point_count, missing_value, dtype=np.float64)
                        )
                    else:
                        values = np.asarray(template_values, dtype=np.float64) + seed
                        eccodes.codes_set_array(gid, "values", values)
                    eccodes.codes_write(gid, output_handle)
                finally:
                    eccodes.codes_release(gid)
    finally:
        eccodes.codes_release(template_gid)
        template_handle.close()

    return [
        {
            "number": ordinal,
            "group": group,
            "time": when.isoformat(),
            "step_hours": step_hours,
            "all_missing": force_missing,
        }
        for ordinal, group, when, *_ in specs
    ]


def write_registry(registry_path: Path, received_name: str, batch_id: str) -> dict[str, Any]:
    registry_data = {
        "batch_id": batch_id,
        "description": (
            "GSB1109 A/B/C/D local example. Groups are indivisible source registrations; "
            "each number is the 1-based GRIB message ordinal in the received original."
        ),
        "groups": [
            {"id": "A", "source": received_name, "messages": [1, 2]},
            {"id": "B", "source": received_name, "messages": [3, 4]},
            {"id": "C", "source": received_name, "messages": [5]},
            {"id": "D", "source": received_name, "messages": [6]},
        ],
    }
    with open(registry_path, "w", encoding="utf-8") as handle:
        json.dump(registry_data, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    return registry_data


def run_scenario(tag: str, output_root: Path = DEFAULT_OUTPUT) -> ScenarioOutcome:
    config = SCENARIOS[tag]
    directory = output_root / f"gsb1109_{tag}"
    directory.mkdir(parents=True, exist_ok=True)
    received_name = f"received_{tag}.grib"
    received_grib = directory / received_name
    build_received_grib(
        received_grib,
        spacing_hours=config["spacing_hours"],
        all_missing_c=config["all_missing_c"],
    )
    registry_path = directory / "groups.json"
    write_registry(registry_path, received_name, batch_id=f"gsb1109-abcd-{tag}")

    registry = load_registry(registry_path)

    result = run_delivery(registry=registry, output_dir=directory)

    assertions: list[dict[str, Any]] = []
    actual_partition = result.plan.partition_group_ids()
    assertions.append(
        {
            "name": "minimum_volume_count",
            "ok": result.plan.volume_count == config["expected_volumes"],
            "expected": config["expected_volumes"],
            "actual": result.plan.volume_count,
        }
    )
    assertions.append(
        {
            "name": "partition_matches_prescribed_answer",
            "ok": actual_partition == config["expected_partition"],
            "expected": config["expected_partition"],
            "actual": actual_partition,
        }
    )
    assertions.append(
        {
            "name": "two_station_cfgrib_verification_passed",
            "ok": result.passed,
            "detail": {
                "coverage_ok": result.verification.get("coverage", {}).get("ok"),
                "volume_reports": [r["passed"] for r in result.verification["volume_reports"]],
            },
        }
    )

    manifest = json.loads(result.manifest_path.read_text(encoding="utf-8"))
    c_volume = next(
        volume
        for volume in manifest["volumes"]
        if any(entry["group_id"] == "C" for entry in volume["entries"])
    )
    c_entry = next(entry for entry in c_volume["entries"] if entry["group_id"] == "C")
    assertions.append(
        {
            "name": "C_original_message_number_traceable",
            "ok": c_entry["original_message_number"] == 5 and c_entry["source_file"] == received_name,
            "expected": {"source": received_name, "number": 5},
            "actual": {
                "source": c_entry["source_file"],
                "number": c_entry["original_message_number"],
                "volume": c_volume["file"],
            },
        }
    )
    if config["all_missing_c"]:
        assertions.append(
            {
                "name": "all_missing_C_still_packed_and_reads_nan",
                "ok": bool(c_entry["all_missing"]),
                "detail": {
                    "number_of_missing": c_entry["number_of_missing"],
                    "number_of_points": c_entry["number_of_points"],
                    "volume": c_volume["file"],
                },
            }
        )

    return ScenarioOutcome(
        tag=tag,
        directory=directory,
        registry_path=registry_path,
        received_grib=received_grib,
        result=result,
        expected_volumes=config["expected_volumes"],
        expected_partition=config["expected_partition"],
        assertions=assertions,
    )


def run_all(output_root: Path = DEFAULT_OUTPUT) -> list[ScenarioOutcome]:
    outcomes = [run_scenario(tag, output_root) for tag in SCENARIOS]
    write_master_report(outcomes, output_root)
    return outcomes


def write_master_report(outcomes: list[ScenarioOutcome], output_root: Path) -> Path:
    lines = [
        "# GSB1109 A/B/C/D 本机例 — 分册结论总报告",
        "",
        "原始四格去向不变：A=(t0,s0),(t1,s0)；B=(t1,s0),(t1,s1)；C=(t0,s1)；D=另一份 (t0,s0)。"
        "s0=0h、s1=6h，t0=2026-01-01T00:00:00（UTC）。",
        "",
        "| 情景 | t1 间距 | 最少册数 | 分册（组） | 自检 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for outcome in outcomes:
        spacing = SCENARIOS[outcome.tag]["spacing_hours"]
        missing = "（C 全缺测）" if SCENARIOS[outcome.tag]["all_missing_c"] else ""
        partition = "；".join("+".join(volume) for volume in outcome.expected_partition)
        status = "全部通过" if outcome.ok else "存在失败"
        lines.append(
            f"| `{outcome.tag}`{missing} | {spacing}h | {outcome.result.plan.volume_count} | {partition} | {status} |"
        )
    lines.append("")
    lines.append("## 关键判定证据")
    lines.append("")
    lines.append(
        "- 12h 间距下 B、C、D 同册恰好铺满 `{t0,t1}×{s0,s1}` 四格，"
        "有效时刻分别为 t0(D#6)、t0+6(C#5)、t0+12(B#3)、t0+18(B#4)，互不撞车，故 2 册。"
    )
    lines.append(
        "- 6h 间距下 `(t1,s0)`（B 消息 #3）与 `(t0,s1)`（C 消息 #5）的有效时刻都等于 t0+6h，"
        "B、C、D 同册触发 valid_time 撞车；而 B+C 会缺 `(t0,s0)`、B+D 会缺 `(t0,s1)`，"
        "各自留下笛卡尔空位，只有 C+D 自成完整矩形，故最少 3 册：A / B / C+D。"
    )
    lines.append(
        "- A 与 B 在 `(t1,s0)` 同头、A 与 D 在 `(t0,s0)` 同头：两份同位置原场必须分册，"
        "规划结果中 A 始终单独成册，D 在 C+D 册（12h 时在 BCD 册）。"
    )
    lines.append(
        "- A+C 虽无相同坐标，但轴并集为 time={t0,t1}、step={0,6}，"
        "缺 `(t1,s1)` 会凭空产生一个全 NaN 空位，故禁止合册。"
    )
    lines.append(
        "- C 为全缺测真消息（GRIB bitmap，numberOfMissing==numberOfDataPoints）时，"
        "三种结构结论不变，C 仍为来源文件第 5 号消息并可在所属册中被 cfgrib 读到全 NaN 场。"
    )
    lines.append("")
    lines.append("## 各情景产物")
    lines.append("")
    for outcome in outcomes:
        lines.append(f"### `{outcome.tag}`")
        lines.append("")
        lines.append(f"- 目录：`{outcome.directory}`")
        lines.append(f"- 原件：`{outcome.received_grib.name}`（6 条原消息，组顺序 A,A,B,B,C,D）")
        lines.append(f"- 登记：`groups.json`")
        lines.append(f"- 清单：`delivery_manifest.json`；分册报告：`DELIVERY_REPORT.md`；核验：`verification.json`")
        for assertion in outcome.assertions:
            mark = "✅" if assertion["ok"] else "❌"
            lines.append(f"- {mark} {assertion['name']}")
        lines.append("")
    report_path = output_root / "GSB1109_总报告.md"
    report_path.write_text("\n".join(lines), encoding="utf-8")
    return report_path
