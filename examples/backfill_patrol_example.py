#!/usr/bin/env python3
"""本地巡站 ORC 回填示例（GSB1109-PERSONAL-43835）。

运行方式（在仓库根目录）::

    .venv/bin/python examples/backfill_patrol_example.py

脚本会在 ``examples/backfill_data/`` 下生成两代归档 ORC（每个文件至少
两个 stripe），然后用 ``pyorc.backfill.BackfillService`` 跑两条查询并把
完整查账报告写到 ``backfill_audit_report.json``：

1. 同笔合取 ``temp > 10 且 同一笔观测 qc == 'pass'``：
   - 父行 1001 的两笔观测是 ``(12, 缺值)`` 与 ``(8, pass)``，没有任何一笔
     同时满足；
   - 父行 1002 的唯一观测是 ``(12, pass)``，必须是唯一命中，并带回它在
     列表中的原始位置 ``observation_index=0``；
   - 父行 1003 的观测列表为空，查账状态为 ``empty_observations``；
   - 旧档 ``patrol_legacy.orc`` 的列表有值，但声明里的观测结构没有
     ``qc`` 字段，查账状态为 ``missing_field_evidence``，不得被说成旧源
     逐笔拒绝。
2. 组合查询 ``同笔(temp>10 & qc=='pass') OR 顶层 status=='verified'``：
   旧档中仅靠顶层状态就能确证的父行（2001、2003）照样交付，不能因为另一
   路缺整列质检字段而整行拒收。

脚本末尾对上述结论做硬断言，任一不满足即以非零状态退出。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import pyorc  # noqa: E402
from pyorc import (  # noqa: E402
    COMBINE_OR,
    BackfillService,
    Condition,
    gt,
    eq,
)

CURRENT_SCHEMA = (
    "struct<parent_id:int,station:string,status:string,body:string,"
    "observations:array<struct<temp:int,qc:string>>>"
)

LEGACY_SCHEMA = (
    "struct<parent_id:int,station:string,status:string,body:string,"
    "observations:array<struct<temp:int>>>"
)


def large_body(tag: str) -> str:
    """A wide, irrelevant column that the query must never project-read."""
    return ("patrol narrative body for station {} ".format(tag)) * 12


def build_current_rows() -> list[tuple]:
    """New-generation archive: qc exists as a field of every observation."""
    rows: list[tuple] = [
        # 第二条真实父行之外的对照行：两笔观测分别 (12, 缺值) 与 (8, pass)。
        (1001, "ST-01", "open", large_body("ST-01"), [(12, None), (8, "pass")]),
        # 唯一的同笔命中：温度 12>10 且同一笔标记 pass，列表位置 0。
        (1002, "ST-02", "open", large_body("ST-02"), [(12, "pass")]),
        # 列表为空的父行：确实没有观测。
        (1003, "ST-03", "open", large_body("ST-03"), []),
        # 同笔分支不满足，但顶层状态独立满足第二个查询分支。
        (1004, "ST-04", "verified", large_body("ST-04"), [(1, "fail")]),
        # 温度够高但标记是 fail；标记 pass 的那笔温度又不够：同笔不成立。
        (1005, "ST-05", "open", large_body("ST-05"), [(20, "fail"), (5, "pass")]),
    ]
    # 统计剪枝尾部：温度上界 <= 10、顶层状态全为 open，行组统计即可整组排除。
    for index, temp in enumerate(range(2, 10), start=1006):
        qc = "pass" if temp % 2 == 0 else "fail"
        rows.append(
            (
                index,
                "ST-{}".format(index - 1000),
                "open",
                large_body("ST-TAIL"),
                [(temp, qc)],
            )
        )
    return rows


def build_legacy_rows() -> list[tuple]:
    """Old-generation archive: observation struct has temp but no qc column."""
    return [
        # 列表有值；顶层 status=verified 可独立确证组合查询的一个分支。
        (2001, "OLD-01", "verified", large_body("OLD-01"), [(12,), (7,)]),
        # 列表有值且温度看起来够高，但声明中没有质检字段：缺字段证据。
        (2002, "OLD-02", "open", large_body("OLD-02"), [(12,), (9,)]),
        # 列表为空，但顶层状态 verified 仍可独立交付。
        (2003, "OLD-03", "verified", large_body("OLD-03"), []),
    ]


def write_orc(
    path: Path, schema: str, rows: list[tuple], **writer_kwargs: object
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as file_object:
        with pyorc.Writer(file_object, schema, **writer_kwargs) as writer:
            writer.writerows(rows)


def build_dataset(data_dir: Path) -> dict[str, Path]:
    current_path = data_dir / "patrol_current.orc"
    legacy_path = data_dir / "patrol_legacy.orc"
    write_orc(
        current_path,
        CURRENT_SCHEMA,
        build_current_rows(),
        batch_size=4,
        stripe_size=2048,
        row_index_stride=4,
        compression=pyorc.CompressionKind.NONE,
    )
    write_orc(
        legacy_path,
        LEGACY_SCHEMA,
        build_legacy_rows(),
        batch_size=2,
        stripe_size=1024,
        row_index_stride=2,
        compression=pyorc.CompressionKind.NONE,
    )
    return {"current": current_path, "legacy": legacy_path}


def strict_query() -> pyorc.BackfillQuery:
    return pyorc.BackfillQuery(
        same_element=(gt("temp", 10), eq("qc", "pass")),
        combine=COMBINE_OR,
    )


def status_branch_query() -> pyorc.BackfillQuery:
    return pyorc.BackfillQuery(
        same_element=(gt("temp", 10), eq("qc", "pass")),
        top_level=(Condition("status", "eq", "verified"),),
        combine=COMBINE_OR,
    )


def check(condition: bool, message: str, failures: list[str]) -> None:
    status = "PASS" if condition else "FAIL"
    print("[{}] {}".format(status, message))
    if not condition:
        failures.append(message)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=REPO_ROOT / "examples" / "backfill_data",
        help="Directory for the generated ORC files and JSON report.",
    )
    args = parser.parse_args(argv)

    print("== 1. 生成两代巡站 ORC 示例数据 ==")
    paths = build_dataset(args.data_dir)
    for label, path in paths.items():
        with open(path, "rb") as metadata_file:
            metadata_reader = pyorc.Reader(metadata_file)
            print(
                "  {}: {} ({} bytes, {} stripes, {} parent rows, row stride {})".format(
                    label,
                    path,
                    path.stat().st_size,
                    metadata_reader.num_of_stripes,
                    len(metadata_reader),
                    metadata_reader.row_index_stride,
                )
            )

    service = BackfillService()
    print("\n== 2. 查询一：temp>10 且同笔 qc=='pass' ==")
    strict_report = service.query(list(paths.values()), strict_query())
    print(strict_report.audit_text())

    print("\n== 3. 查询二：同笔合取 OR 顶层 status=='verified' ==")
    status_report = service.query(list(paths.values()), status_branch_query())
    print(status_report.audit_text())

    report_path = args.data_dir / "backfill_audit_report.json"
    report_path.write_text(
        json.dumps(
            {
                "strict_same_element": json.loads(strict_report.to_json()),
                "with_top_status_branch": json.loads(status_report.to_json()),
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        ),
        encoding="utf-8",
    )
    print("\n查账 JSON 报告已写入: {}".format(report_path))

    print("\n== 4. 硬断言 ==")
    failures: list[str] = []

    current = next(s for s in strict_report.sources if s.file == str(paths["current"]))
    legacy = next(s for s in strict_report.sources if s.file == str(paths["legacy"]))
    legacy2 = next(s for s in status_report.sources if s.file == str(paths["legacy"]))

    check(
        current.stripe_count >= 2,
        "新档至少包含两个 stripe（实际 {}）".format(current.stripe_count),
        failures,
    )
    check(
        legacy.stripe_count >= 2,
        "旧档至少包含两个 stripe（实际 {}）".format(legacy.stripe_count),
        failures,
    )

    strict_hits = strict_report.hits
    check(
        len(strict_hits) == 1,
        "查询一全局只交付 1 条命中（实际 {}）".format(len(strict_hits)),
        failures,
    )
    if strict_hits:
        hit = strict_hits[0]
        check(
            Path(hit.file).name == paths["current"].name,
            "唯一命中来自新档 patrol_current.orc（实际 {}）".format(hit.file),
            failures,
        )
        check(
            hit.parent_id == 1002,
            "唯一命中父记录 id=1002（实际 {}）".format(hit.parent_id),
            failures,
        )
        check(
            hit.parent_index == 1 and hit.parent_number == 2,
            "命中父行计数位置为第 2 条/0-based index=1（实际 index={} number={}）".format(
                hit.parent_index, hit.parent_number
            ),
            failures,
        )
        check(
            hit.observation_index == 0 and hit.observation_number == 1,
            "命中观测的原列表位置为 0（第 1 笔，实际 index={}）".format(
                hit.observation_index
            ),
            failures,
        )
        check(
            hit.observation == {"temp": 12, "qc": "pass"},
            "回查观测值为 (temp=12, qc=pass)（实际 {}）".format(hit.observation),
            failures,
        )
        check(
            hit.branch == pyorc.BRANCH_SAME_ELEMENT,
            "命中分支标记为 same_element",
            failures,
        )

    audit_1001 = next(a for a in current.parents if a.parent_id == 1001)
    check(
        audit_1001.verdict == pyorc.VERDICT_NO_SAME_ELEMENT_MATCH
        and len(audit_1001.checks) == 2
        and audit_1001.checks[0].values["qc"] is None
        and audit_1001.checks[0].matched is False
        and audit_1001.checks[1].values["temp"] == 8
        and audit_1001.checks[1].matched is False,
        "父行 1001 的两笔观测被逐笔精确判定为不同时满足（(12,缺值) 与 (8,pass)）",
        failures,
    )
    audit_1003 = next(a for a in current.parents if a.parent_id == 1003)
    check(
        audit_1003.verdict == pyorc.VERDICT_EMPTY_OBSERVATIONS
        and audit_1003.observation_count == 0,
        "父行 1003 被一眼区分为 empty_observations（确实无观测）",
        failures,
    )

    check(
        legacy.evidence_status == pyorc.EVIDENCE_MISSING_FIELDS
        and legacy.missing_fields == ["observations.qc"],
        "旧档被标记为缺字段证据且缺失列为 observations.qc（实际 {} / {}）".format(
            legacy.evidence_status, legacy.missing_fields
        ),
        failures,
    )
    check(len(legacy.hits) == 0, "查询一在旧档上 0 命中", failures)
    legacy_audits = {a.parent_id: a for a in legacy.parents}
    check(
        2002 in legacy_audits
        and legacy_audits[2002].verdict == pyorc.VERDICT_MISSING_FIELD_EVIDENCE
        and legacy_audits[2002].observation_count == 2,
        "旧档父行 2002（列表有 2 笔值）判为 missing_field_evidence 而非逐笔拒绝",
        failures,
    )

    check(
        current.pruning is not None and "body" not in current.pruning.projected_columns,
        "扫描投影只含必要列，不包含大正文 body（实际 {}）".format(
            current.pruning.projected_columns if current.pruning else None
        ),
        failures,
    )
    check(
        current.pruning is not None and current.pruning.groups_skipped >= 1,
        "统计预筛至少跳过 1 个 stripe/行组（实际跳过 {} 组）".format(
            current.pruning.groups_skipped if current.pruning else 0
        ),
        failures,
    )

    status_hits = status_report.hits
    by_key = {(Path(h.file).name, h.parent_id): h for h in status_hits}
    check(
        ("patrol_current.orc", 1002) in by_key
        and by_key[("patrol_current.orc", 1002)].branch == pyorc.BRANCH_SAME_ELEMENT
        and by_key[("patrol_current.orc", 1002)].observation_index == 0,
        "组合查询仍通过同笔分支交付新档 1002 及其列表位置 0",
        failures,
    )
    for pid, fname in (
        (1004, "patrol_current.orc"),
        (2001, "patrol_legacy.orc"),
        (2003, "patrol_legacy.orc"),
    ):
        hit = by_key.get((fname, pid))
        check(
            hit is not None and hit.branch == pyorc.BRANCH_TOP_LEVEL,
            "顶层 status 分支独立交付 {} 父行 {}（实际 {}）".format(
                fname, pid, None if hit is None else hit.branch
            ),
            failures,
        )
    check(
        ("patrol_legacy.orc", 2002) not in by_key
        and ("patrol_current.orc", 1001) not in by_key
        and ("patrol_current.orc", 1003) not in by_key
        and ("patrol_current.orc", 1005) not in by_key,
        "组合查询不误交 status 非 verified 且同笔不成立的父行",
        failures,
    )
    legacy2001 = next(a for a in legacy2.parents if a.parent_id == 2001)
    check(
        legacy2001.top_state == pyorc.STATE_MATCHED
        and legacy2001.nested_state == pyorc.STATE_UNEVALUABLE
        and legacy2001.verdict == pyorc.VERDICT_HIT_TOP_LEVEL,
        "旧档 2001：顶层分支已确证交付，同笔分支标记 unevaluable（缺列不整行拒收）",
        failures,
    )

    print("\n" + ("=" * 78))
    if failures:
        print("示例断言失败 {} 项：".format(len(failures)))
        for message in failures:
            print("  - {}".format(message))
        return 1
    print("全部断言通过：唯一同笔命中为 patrol_current.orc 父行 1002 的列表位置 0；")
    print("空列表与旧档缺质检字段在查账中明确区分；顶层状态分支在旧档上照常交付。")
    print("EXAMPLE OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
