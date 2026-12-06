"""Runnable walkthrough of the GSB1109-PERSONAL-60128 revision scenario.

Run from the repository root with the project environment::

    python -m sdmx.revision_demo

It builds the North/South sample from the task handover, applies the version 2
North-only replacement, the date-only report projection, the old ``information``
draft, and the late-arriving but older-issue append; then asserts every invariant
from the prompt and prints the full per-version audit report.
"""

from __future__ import annotations

from sdmx.revision import (
    Handover,
    Rejection,
    RevisionLedger,
    Scope,
    SheetRejected,
    WithdrawalReason,
    build_observation,
    render_audit_report,
)

NORTH_DAY_1 = {"SERIES": "N", "TIME": "1"}
NORTH_DAY_2 = {"SERIES": "N", "TIME": "2"}
SOUTH_DAY_1 = {"SERIES": "S", "TIME": "1"}
SOUTH_DAY_2 = {"SERIES": "S", "TIME": "2"}


def north_south_observation(value: object, day: str, series: str = "N"):
    return build_observation(value, {"SERIES": series}, {"TIME": day})


def build_scenario_ledger() -> RevisionLedger:
    """Construct the exact North/South narrative ledger."""
    ledger = RevisionLedger(dataflow_id="DF-NS-60128", structure_version="1.0")

    # 第 1 版：北 7、8；南 12、13（同一数据流，日期 1、2）。
    ledger.receive(
        Handover.create(
            "replace",
            [
                north_south_observation(7, "1"),
                north_south_observation(8, "2"),
                north_south_observation(12, "1", "S"),
                north_south_observation(13, "2", "S"),
            ],
            Scope.patterns({"SERIES": ["N", "S"], "TIME": ["1", "2"]}),
            issue_no="R-01",
            sheet_id="V1-INIT",
            structure_version="1.0",
            note="第1版初始卷",
        )
    )

    # 第 2 版：仅替换北系列；只送北 2 日=9。北 1 日在许可范围内被省略，须撤回；南两项不动。
    ledger.receive(
        Handover.create(
            "replace",
            [north_south_observation(9, "2")],
            Scope.series([{"SERIES": "N"}]),
            issue_no="R-02",
            sheet_id="V2-NORTH-REPLACE",
            structure_version="1.0",
            note="第2版仅替换北系列",
        )
    )

    # 旧草案 information：北 1 日=20，只能进审校区，不动已发值。
    ledger.receive(
        Handover.create(
            "information",
            [north_south_observation(20, "1")],
            Scope.exact([NORTH_DAY_1]),
            issue_no=None,
            sheet_id="DRAFT-INFO-N1-20",
            structure_version="1.0",
            note="旧草案，仅供审校",
        )
    )

    # 停止发布界限落在第 2 版签发号。
    ledger.stop_publication("R-02", reason="第2版签发后停止发布")

    # 较晚到货（到货序最后）但正式签发号更早（R-01a，早于 R-02）的追加件，
    # 内容为北 1 日原始观测；重放按签发号归位，不得按到货序复活已撤回的北 1 日。
    ledger.receive(
        Handover.create(
            "append",
            [north_south_observation(7, "1")],
            Scope.exact([NORTH_DAY_1]),
            issue_no="R-01a",
            sheet_id="LATE-APPEND-R01A",
            structure_version="1.0",
            note="迟到的较早签发号追加件，用于复核历史版与实际收件",
        )
    )

    return ledger


def assert_scenario(ledger: RevisionLedger) -> None:
    # 当前卷：北1日保持撤回；北2日=9；南1=12、南2=13。
    assert ledger.current_value(NORTH_DAY_1) is None
    assert ledger.current_value(NORTH_DAY_2) == 9
    assert ledger.current_value(SOUTH_DAY_1) == 12
    assert ledger.current_value(SOUTH_DAY_2) == 13
    assert set(ledger.current_state()) == {
        tuple(sorted(NORTH_DAY_2.items())),
        tuple(sorted(SOUTH_DAY_1.items())),
        tuple(sorted(SOUTH_DAY_2.items())),
    }

    # 北 1 日的撤回记录来自第 2 版北系列 replace，原因明确。
    n1_withdrawals = ledger.withdrawals_for(NORTH_DAY_1)
    assert len(n1_withdrawals) == 1
    withdrawal = n1_withdrawals[0]
    assert withdrawal.reason is WithdrawalReason.REPLACE_OMITTED
    assert withdrawal.receipt_id == "V2-NORTH-REPLACE"
    assert withdrawal.previous_value == 7

    # 只显日期的页：2 日的 9（北）与 13（南）都保留，且各有系列证明。
    date_page = ledger.project(["TIME"])
    day_two = date_page.rows_for(TIME="2")
    assert len(day_two) == 2
    by_sheet = {row.provenance.source_sheet: row for row in day_two}
    assert set(by_sheet) == {"V2-NORTH-REPLACE", "V1-INIT"}
    assert by_sheet["V2-NORTH-REPLACE"].value == 9
    assert by_sheet["V2-NORTH-REPLACE"].provenance.series_dimensions == {"SERIES": "N"}
    assert by_sheet["V1-INIT"].value == 13
    assert by_sheet["V1-INIT"].provenance.series_dimensions == {"SERIES": "S"}
    assert any(
        {row.full_key for row in group}
        == {
            tuple(sorted(NORTH_DAY_2.items())),
            tuple(sorted(SOUTH_DAY_2.items())),
        }
        for group in date_page.collisions.values()
    )

    # information 的 20 只在审校区。
    review_obs = ledger.review.observations
    assert len(review_obs) == 1 and review_obs[0].value == 20
    assert ledger.review.filter(sheet_id="DRAFT-INFO-N1-20")
    assert all(obs.value != 20 for obs in ledger.current_observations())

    # 旧版可用原模型复查：第 1 版 DataSet 仍是 7/8/12/13。
    v1 = ledger.version("V1-INIT")
    assert v1.dataset.__class__.__name__ == "DataSet"
    for key, expected in (
        (NORTH_DAY_1, 7),
        (NORTH_DAY_2, 8),
        (SOUTH_DAY_1, 12),
        (SOUTH_DAY_2, 13),
    ):
        entry = v1.get_entry(key)
        assert entry is not None and entry.observation.value == expected

    # 第 2 版快照含撤回记录且北1日不在有效观测中。
    v2 = ledger.version("V2-NORTH-REPLACE")
    assert v2.get_entry(NORTH_DAY_1) is None
    assert len(v2.withdrawals) == 1
    assert v2.withdrawals[0].key_text == "SERIES=N, TIME=1"

    # 到货序最后一张追加件，在签发号重放序中位于第 2 版之前；没有复活北1日。
    arrival_order = [receipt.sheet_id for receipt in ledger.receipts]
    assert arrival_order[-1] == "LATE-APPEND-R01A"
    issue_order = [receipt.sheet_id for receipt in ledger.result.ordered_receipts]
    assert issue_order.index("LATE-APPEND-R01A") < issue_order.index("V2-NORTH-REPLACE")
    assert ledger.is_before_stop("R-01a") and not ledger.is_before_stop("R-02")


def demonstrate_atomic_rejections() -> None:
    """Out-of-scope mixing and append-key conflict each reject the whole sheet."""
    ledger = build_scenario_ledger()
    before_versions = len(ledger.versions)

    # 许可范围（仅北系列）外混入南系列一条 -> 整张不入账。
    bad_scope = Handover.create(
        "replace",
        [
            north_south_observation(99, "2"),
            north_south_observation(13, "2", "S"),
        ],
        Scope.series([{"SERIES": "N"}]),
        issue_no="R-03",
        sheet_id="BAD-SCOPE-MIX",
    )
    try:
        ledger.receive(bad_scope)
    except SheetRejected as exc:
        assert exc.rejection.reason.value == "scope_violation"
    else:
        raise AssertionError("out-of-scope sheet must be rejected")
    assert ledger.current_value(SOUTH_DAY_2) == 13
    assert len(ledger.versions) == before_versions

    # append 撞上当前生效完整键（北2日=9）-> 整张退回，旧版仍可查。
    bad_append = Handover.create(
        "append",
        [north_south_observation(10, "2")],
        Scope.exact([NORTH_DAY_2]),
        issue_no="R-04",
        sheet_id="BAD-APPEND-CONFLICT",
    )
    rejection = ledger.try_receive(bad_append)
    assert isinstance(rejection, Rejection)
    assert rejection.reason.value == "append_key_conflict"
    assert ledger.current_value(NORTH_DAY_2) == 9
    v1_n1 = ledger.version("V1-INIT").get_entry(NORTH_DAY_1)
    assert v1_n1 is not None and v1_n1.observation.value == 7
    assert len(ledger.rejections) == 2


def main() -> None:
    ledger = build_scenario_ledger()
    assert_scenario(ledger)
    demonstrate_atomic_rejections()
    print(render_audit_report(ledger))
    print("\n[demo] narrative invariants and atomic-rejection checks all passed.")


if __name__ == "__main__":
    main()
