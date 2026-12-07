"""End-to-end demonstration of the offline catalog differential entry point.

Runs the controlled tiny-XML scenario from the task specification through
:func:`validify.differential.validate_diff` for every batch step:

1. v0 -> v1: Jia branch originally holds only item A; adding same-type B makes
   the library's real max-occurrence rule flag *both* A and B (the old child is
   re-checked within the whole parent domain).
2. v1 -> v2: A/B are reordered and the message language switches de -> en; the
   stable hint identities only change display text and position -> no new and
   no revoked hints.
3. v2 -> v3: B moves into the empty Yi branch; both excess hints are withdrawn,
   while the persistent attribute error in Jia remains.
4. v3 -> v4: original content edit (Jia status corrected, A title revised);
   the attribute hint is revoked by the content change.
5. ns before -> after: a same-local-name ``catalogItem`` moved from the legacy
   namespace is checked by its real complete Clark element name.

Every transition is computed once with full ``validate`` on both sides (the
small sample oracle) and once in incremental domain-scoped mode; the
classification must agree. A JSON report is written next to this module as
``sample_diff_report.json``.

Run from the repository root::

    .venv/bin/python -m validify.diff_catalog.demo
"""

import json
import sys

from validify.differential import validate_diff
from validify.diff_catalog import (
    VERSION_FILES,
    build_catalog_rules,
    ITEM_A_REGISTRATION,
    ITEM_B_REGISTRATION,
    ITEM_NS_MOVE_REGISTRATION,
    BRANCH_JIA_REGISTRATION,
    RULE_ID_MAX_ONE_ITEM_PER_BRANCH,
    RULE_ID_BRANCH_STATUS_ENUM,
)


def signature(entry):
    """Compact stable identity signature for acceptance checks."""

    return (entry.get("rule_id"), entry.get("message_id"), entry.get("registration"),
            entry.get("constraint_name"))


def classification(report):
    return {
        "added": sorted(signature(entry) for entry in report["added"]),
        "revoked": sorted(signature(entry) for entry in report["revoked"]),
        "persisted": sorted(signature(entry) for entry in report["persisted"]),
    }


TRANSITIONS = [
    {
        "title": "第一步 v0→v1：甲馆原有 A 仅一件；新增同型 B 后，超量提示按真实规则覆盖旧 A 与新 B",
        "old": "v0", "new": "v1", "old_lang": "de", "new_lang": "de",
        "expect": {
            "added": [
                (RULE_ID_MAX_ONE_ITEM_PER_BRANCH, "0007", ITEM_A_REGISTRATION, None),
                (RULE_ID_MAX_ONE_ITEM_PER_BRANCH, "0007", ITEM_B_REGISTRATION, None),
            ],
            "revoked": [],
            "persisted": [
                (RULE_ID_BRANCH_STATUS_ENUM, "0012", BRANCH_JIA_REGISTRATION, "catalog-status"),
            ],
        },
    },
    {
        "title": "第二步 v1→v2：调换 A/B 先后并切换英文提示；错误身份只换显示与位置，不算新增",
        "old": "v1", "new": "v2", "old_lang": "de", "new_lang": "en",
        "expect": {"added": [], "revoked": [], "persisted": [
            (RULE_ID_BRANCH_STATUS_ENUM, "0012", BRANCH_JIA_REGISTRATION, "catalog-status"),
            (RULE_ID_MAX_ONE_ITEM_PER_BRANCH, "0007", ITEM_A_REGISTRATION, None),
            (RULE_ID_MAX_ONE_ITEM_PER_BRANCH, "0007", ITEM_B_REGISTRATION, None),
        ]},
    },
    {
        "title": "第三步 v2→v3：把 B 移至空的乙馆；两条超量错误撤销，甲馆属性错仍在",
        "old": "v2", "new": "v3", "old_lang": "en", "new_lang": "en",
        "expect": {
            "added": [],
            "revoked": [
                (RULE_ID_MAX_ONE_ITEM_PER_BRANCH, "0007", ITEM_A_REGISTRATION, None),
                (RULE_ID_MAX_ONE_ITEM_PER_BRANCH, "0007", ITEM_B_REGISTRATION, None),
            ],
            "persisted": [
                (RULE_ID_BRANCH_STATUS_ENUM, "0012", BRANCH_JIA_REGISTRATION, "catalog-status"),
            ],
        },
    },
    {
        "title": "第四步 v3→v4：原内容改动（甲馆状态更正、A 题名校订）；属性错随内容更正撤销",
        "old": "v3", "new": "v4_content", "old_lang": "en", "new_lang": "de",
        "expect": {
            "added": [],
            "revoked": [
                (RULE_ID_BRANCH_STATUS_ENUM, "0012", BRANCH_JIA_REGISTRATION, "catalog-status"),
            ],
            "persisted": [],
        },
    },
    {
        "title": "第五步 命名空间移件：另一命名空间的同名 catalogItem 按真实完整元素名核对",
        "old": "ns_before", "new": "ns_after", "old_lang": "de", "new_lang": "de",
        "expect": {
            "added": [
                (RULE_ID_MAX_ONE_ITEM_PER_BRANCH, "0007", ITEM_A_REGISTRATION, None),
                (RULE_ID_MAX_ONE_ITEM_PER_BRANCH, "0007", ITEM_NS_MOVE_REGISTRATION, None),
            ],
            "revoked": [
                (RULE_ID_BRANCH_STATUS_ENUM, "0005", BRANCH_JIA_REGISTRATION,
                 "{https://import.example.org/ns/catalog-legacy}catalogItem"),
            ],
            "persisted": [],
        },
    },
]


def run_demo(write_json: bool = True):
    rules = build_catalog_rules()
    all_reports = []
    checks = []

    for transition in TRANSITIONS:
        old_path = VERSION_FILES[transition["old"]]
        new_path = VERSION_FILES[transition["new"]]

        full_report = validate_diff(
            old_path, new_path, rules,
            old_lang=transition["old_lang"], new_lang=transition["new_lang"],
            mode="full",
        )
        incremental_report = validate_diff(
            old_path, new_path, rules,
            old_lang=transition["old_lang"], new_lang=transition["new_lang"],
            mode="incremental",
        )

        full_classification = classification(full_report)
        incremental_classification = classification(incremental_report)
        modes_agree = full_classification == incremental_classification

        expectation_ok = all(
            sorted(full_classification[bucket]) == sorted(transition["expect"][bucket])
            for bucket in ("added", "revoked", "persisted")
        )

        print("\n" + "=" * 88)
        print(transition["title"])
        print("=" * 88)
        from validify.differential import render_diff_report
        print(render_diff_report(full_report, title=transition["title"]))
        print("增量模式重评估：{0}/{1} 个元素，受影响父域 {2}".format(
            incremental_report["scope"]["reassessed_element_count"],
            incremental_report["scope"]["total_element_count"],
            ", ".join(incremental_report["scope"]["affected_domain_keys"]),
        ))
        print("全量 validate 对照与增量差量分类一致：{0}".format("是" if modes_agree else "否"))

        checks.append({
            "transition": transition["title"],
            "expectation_met": expectation_ok,
            "full_and_incremental_agree": modes_agree,
            "counts": full_report["summary"],
        })
        all_reports.append({
            "transition": transition["title"],
            "expectation_met": expectation_ok,
            "full_and_incremental_agree": modes_agree,
            "full_report": full_report,
            "incremental_scope": incremental_report["scope"],
        })

    print("\n" + "#" * 88)
    print("验收清单")
    print("#" * 88)
    all_passed = True
    for check in checks:
        passed = check["expectation_met"] and check["full_and_incremental_agree"]
        all_passed = all_passed and passed
        print("[{0}] {1}".format("PASS" if passed else "FAIL", check["transition"]))
        print("       计数: {0}".format(json.dumps(check["counts"], ensure_ascii=False)))

    if write_json:
        report_path = VERSION_FILES["v0"].parent / "sample_diff_report.json"
        report_path.write_text(json.dumps(all_reports, ensure_ascii=False, indent=2), encoding="utf-8")
        print("\n完整 JSON 报告已写入：{0}".format(report_path))

    print("\n总体结果：{0}".format("全部通过" if all_passed else "存在不符项"))
    return 0 if all_passed else 1


if __name__ == "__main__":
    sys.exit(run_demo())
