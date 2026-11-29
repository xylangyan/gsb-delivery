import json
import time
from pathlib import Path
from typing import Any

import pytest

from pystac_client.procurement import (
    CONTROL_BAND_MISMATCH,
    MISSING_EVIDENCE,
    NO_CANDIDATE,
    TIME_DIFFERENCE,
    Handover,
    ProcurementError,
    ProcurementPlanner,
    PurchaseTable,
    Receipts,
    plan_procurement,
)

BASE_TIME = "2026-01-01T00:00:00Z"


def _row(
    segment: int,
    item_id: str,
    revision: int,
    assets: list[tuple[str, int | str, list[int]]],
    left: str | None,
    right: str | None,
    minute: int,
    *,
    collection: str = "river",
    left_version: int | str | None = None,
    right_version: int | str | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "segment": segment,
        "collection": collection,
        "item_id": item_id,
        "revision": revision,
        "datetime": f"2026-01-01T00:{minute:02d}:00Z",
        "assets": [
            {
                "asset_key": "data",
                "object_id": object_id,
                "version": version,
                "range": byte_range,
            }
            for object_id, version, byte_range in assets
        ],
    }
    if left is not None:
        row["left_control_band"] = (
            {"band": left, "version": left_version}
            if left_version is not None
            else left
        )
    if right is not None:
        row["right_control_band"] = (
            {"band": right, "version": right_version}
            if right_version is not None
            else right
        )
    return row


def _example_rows(
    *,
    x_revision: int = 1,
    x_version: int = 1,
    x_evidence: bool = True,
    include_f: bool = False,
) -> list[dict[str, Any]]:
    rows = [
        _row(0, "U", 1, [("Z", 1, [0, 8])], "start", "seam-0", 0),
        _row(1, "A", 1, [("Z", 1, [4, 12])], "seam-0", "seam-1", 10),
        _row(1, "B", 1, [("B-obj", 1, [0, 5])], "seam-0", "seam-2", 20),
        _row(2, "Y", 1, [("Y-obj", 1, [0, 5])], "seam-2", "seam-3", 40),
        _row(3, "D", 1, [("Z", 1, [0, 1])], "seam-3", "end", 50),
    ]
    if x_evidence:
        rows.append(
            _row(
                2,
                "X",
                x_revision,
                [("Z", x_version, [8, 16])],
                "seam-1",
                "seam-3",
                30,
                left_version=x_version,
                right_version=x_version,
            )
        )
    else:
        rows.append(
            _row(
                2,
                "X",
                x_revision,
                [("Z", x_version, [8, 16])],
                None,
                None,
                30,
            )
        )
    if include_f:
        rows.append(
            _row(
                2,
                "F",
                1,
                [("F-obj", 1, [0, 7])],
                "seam-1",
                "seam-3",
                25,
            )
        )
    return rows


def _table(rows: list[dict[str, Any]], **overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "segments": ["S0", "S1", "S2", "S3"],
        "max_time_difference": 1800,
        "candidates": rows,
    }
    data.update(overrides)
    return data


def _handover() -> dict[str, Any]:
    return {
        "signed_segments": [
            {
                "segment": "S0",
                "collection": "river",
                "item_id": "U",
                "revision": 1,
                "datetime": BASE_TIME,
                "left_control_band": "start",
                "right_control_band": "seam-0",
                "assets": [
                    {
                        "asset_key": "data",
                        "object_id": "Z",
                        "version": 1,
                        "range": [0, 8],
                    }
                ],
            },
            {
                "segment": "S1",
                "collection": "river",
                "item_id": "A",
                "revision": 1,
                "datetime": "2026-01-01T00:10:00Z",
                "left_control_band": "seam-0",
                "right_control_band": "seam-1",
                "assets": [
                    {
                        "asset_key": "data",
                        "object_id": "Z",
                        "version": 1,
                        "range": [4, 12],
                    }
                ],
            },
        ],
        "receipts": [{"object_id": "Z", "version": 1, "range": [0, 12]}],
    }


class TestInitialPurchase:
    def test_example_selects_u_a_x_d_and_buys_16_bytes(self) -> None:
        plan = plan_procurement(PurchaseTable.from_dict(_table(_example_rows())))

        assert plan.ok
        assert plan.total_bytes == 16
        assert [segment.candidate.item_id for segment in plan.segments] == [
            "U",
            "A",
            "X",
            "D",
        ]
        assert plan.purchases == [
            {
                "object_id": "Z",
                "version": 1,
                "ranges": [[0, 16]],
                "bytes": 16,
            }
        ]

    def test_overlapping_receipts_are_purchased_once(self) -> None:
        rows = [
            _row(0, "U", 1, [("Z", 1, [0, 8])], "start", "seam-0", 0),
            _row(1, "A", 1, [("Z", 1, [4, 12])], "seam-0", "seam-1", 10),
        ]
        handover = Handover.from_dict(
            {
                "receipts": [
                    {"object_id": "Z", "version": 1, "range": [0, 4]},
                    {"object_id": "Z", "version": 1, "range": [2, 6]},
                ]
            }
        )
        plan = plan_procurement(
            PurchaseTable.from_dict(
                {
                    "segments": ["S0", "S1"],
                    "max_time_difference": 1800,
                    "candidates": rows,
                }
            ),
            handover,
        )

        assert plan.ok
        assert plan.total_bytes == 6
        assert plan.receipts.intervals("Z", 1) == ((0, 6),)

    def test_segment_detail_reports_selection_connection_receipts_and_purchase(
        self,
    ) -> None:
        plan = plan_procurement(PurchaseTable.from_dict(_table(_example_rows())))
        document = plan.to_dict()

        second = document["segments"][1]
        assert second["segment"] == "S1"
        assert second["selected"]["item_id"] == "A"
        assert second["selected"]["revision"] == 1
        assert second["connected_from"]["control_band"] == "seam-0"
        assert second["connected_from"]["observation_time_difference_seconds"] == 600
        assert second["new_purchase_ranges"][0]["range"] == [8, 12]

    def test_signed_segments_are_not_bought_again(self) -> None:
        plan = plan_procurement(
            PurchaseTable.from_dict(_table(_example_rows())),
            _handover(),
        )

        assert plan.ok
        assert plan.total_bytes == 16 - 12 + 0
        signed = [segment for segment in plan.segments if segment.signed]
        assert [segment.candidate.item_id for segment in signed] == ["U", "A"]
        assert all(segment.new_bytes == 0 for segment in signed)


class TestRevisionFreshness:
    def test_late_lower_revision_does_not_replace_higher_revision(self) -> None:
        rows = [
            row
            for row in _example_rows(x_revision=2, x_version=2)
            if row["item_id"] not in {"B", "Y"}
        ]
        # This older revision would be cheaper (4 new bytes instead of 8), but
        # it arrived after revision 2 and must not change the decision.
        rows.append(
            _row(2, "X", 1, [("Z", 1, [8, 16])], "seam-1", "seam-3", 30)
        )
        table = PurchaseTable.from_dict(_table(rows))

        plan = plan_procurement(table)
        assert plan.ok
        assert plan.total_bytes == 20
        selected = [
            segment.candidate.revision
            for segment in plan.segments
            if segment.candidate.item_id == "X"
        ]
        assert selected == [2]

    def test_new_revision_without_matching_evidence_cannot_connect(self) -> None:
        rows = [
            row
            for row in _example_rows(x_revision=2, x_version=2, x_evidence=False)
            if row["item_id"] not in {"B", "Y"}
        ]
        table = PurchaseTable.from_dict(_table(rows))
        plan = plan_procurement(table)

        assert not plan.ok
        assert plan.diagnostics is not None
        assert plan.diagnostics["failure"]["reason"] == MISSING_EVIDENCE
        assert plan.diagnostics["failure"]["seam"] == 1

    def test_stale_evidence_version_is_rejected(self) -> None:
        rows = [
            row
            for row in _example_rows(x_revision=2, x_version=2)
            if row["item_id"] not in {"B", "Y"}
        ]
        rows[-1]["left_control_band"] = {"band": "seam-1", "version": 1}
        plan = plan_procurement(PurchaseTable.from_dict(_table(rows)))

        assert not plan.ok
        assert plan.diagnostics is not None
        assert plan.diagnostics["failure"]["reason"] == MISSING_EVIDENCE

    def test_signed_segment_keeps_its_original_revision(self) -> None:
        handover = Handover.from_dict(
            {
                "signed_segments": [
                    {"segment": "S0", "item_id": "U", "revision": 1}
                ]
            }
        )
        plan = plan_procurement(
            PurchaseTable.from_dict(_table(_example_rows())),
            handover,
        )

        assert plan.ok
        assert plan.segments[0].signed
        assert plan.segments[0].candidate.revision == 1
        assert plan.segments[0].candidate.assets[0].start == 0


class TestContinuation:
    def test_continuation_with_new_x_revision_and_f_chooses_f(self) -> None:
        table = PurchaseTable.from_dict(
            _table(_example_rows(x_revision=2, x_version=2, include_f=True))
        )
        plan = plan_procurement(table, _handover())

        assert plan.ok
        assert plan.total_bytes == 7
        assert [segment.candidate.item_id for segment in plan.segments] == [
            "U",
            "A",
            "F",
            "D",
        ]
        assert plan.segments[2].candidate.label == "river/F@1"

    def test_after_new_evidence_arrives_f_is_still_cheaper(self) -> None:
        table = PurchaseTable.from_dict(
            _table(_example_rows(x_revision=2, x_version=2, include_f=True))
        )
        plan = plan_procurement(table, _handover())

        assert plan.ok
        assert plan.total_bytes == 7
        assert plan.segments[2].candidate.item_id == "F"

    def test_continuation_without_f_uses_new_x_after_evidence_arrives(self) -> None:
        table = PurchaseTable.from_dict(
            _table(_example_rows(x_revision=2, x_version=2))
        )
        plan = plan_procurement(table, _handover())

        assert plan.ok
        assert plan.total_bytes == 8
        assert plan.segments[2].candidate.label == "river/X@2"
        assert plan.segments[2].new_bytes == 8
        assert plan.segments[3].new_bytes == 0

    def test_handover_round_trips_to_another_machine(self, tmp_path: Path) -> None:
        table = PurchaseTable.from_dict(
            _table(_example_rows(x_revision=2, x_version=2, include_f=True))
        )
        first = plan_procurement(table, _handover())
        exported = tmp_path / "handover.json"
        exported.write_text(json.dumps(first.to_handover()))

        carried = Handover.from_json(exported)
        again = plan_procurement(table, carried)

        assert again.ok
        assert again.total_bytes == 7
        assert again.segments[2].candidate.item_id == "F"


class TestDiagnostics:
    def test_missing_candidate_reports_the_first_blocked_seam(self) -> None:
        rows = _example_rows()
        rows = [row for row in rows if row["segment"] != 3]
        plan = plan_procurement(PurchaseTable.from_dict(_table(rows)))

        assert not plan.ok
        assert plan.diagnostics is not None
        assert plan.diagnostics["failure"]["reason"] == NO_CANDIDATE
        assert plan.diagnostics["failure"]["seam"] == 2

    def test_control_band_mismatch_is_distinguished(self) -> None:
        rows = [
            row
            for row in _example_rows()
            if row["item_id"] not in {"B", "Y"}
        ]
        for row in rows:
            if row["item_id"] == "X":
                row["left_control_band"] = "other-seam"
        plan = plan_procurement(PurchaseTable.from_dict(_table(rows)))

        assert not plan.ok
        assert plan.diagnostics is not None
        failure = plan.diagnostics["failure"]
        assert failure["reason"] == CONTROL_BAND_MISMATCH
        assert failure["seam"] == 1

    def test_time_difference_is_distinguished(self) -> None:
        rows = [
            row
            for row in _example_rows()
            if row["item_id"] not in {"B", "Y"}
        ]
        for row in rows:
            if row["item_id"] == "X":
                row["datetime"] = "2026-01-01T03:00:00Z"
        plan = plan_procurement(PurchaseTable.from_dict(_table(rows)))

        assert not plan.ok
        assert plan.diagnostics is not None
        assert plan.diagnostics["failure"]["reason"] == TIME_DIFFERENCE

    def test_signed_prefix_that_cannot_continue_names_the_seam(self) -> None:
        rows = [
            _row(0, "U", 1, [("Z", 1, [0, 8])], "start", "seam-0", 0),
            _row(1, "A", 1, [("Z", 1, [4, 12])], "seam-1", "seam-2", 10),
        ]
        plan = plan_procurement(
            PurchaseTable.from_dict(
                {
                    "segments": ["S0", "S1", "S2"],
                    "max_time_difference": 1800,
                    "candidates": rows,
                }
            ),
            Handover.from_dict(
                {
                    "signed_segments": [
                        {"segment": "S0", "item_id": "U", "revision": 1}
                    ]
                }
            ),
        )

        assert not plan.ok
        assert plan.diagnostics is not None
        assert plan.diagnostics["failure"]["seam"] == 0
        assert plan.diagnostics["failure"]["between"] == ["S0", "S1"]


class TestInputFormats:
    def test_items_list_provides_revision_and_datetime(self) -> None:
        table = PurchaseTable.from_dict(
            {
                "segments": ["S0"],
                "max_time_difference": 1800,
                "items": [
                    {
                        "id": "U",
                        "collection": "river",
                        "properties": {
                            "datetime": BASE_TIME,
                            "procurement:revision": 3,
                        },
                    }
                ],
                "candidates": [
                    {
                        "segment": "S0",
                        "collection": "river",
                        "item_id": "U",
                        "left_control_band": "start",
                        "right_control_band": "end",
                        "assets": [
                            {
                                "asset_key": "data",
                                "object_id": "Z",
                                "version": "v1",
                                "range": "0..8",
                            }
                        ],
                    }
                ],
            }
        )
        plan = plan_procurement(table)

        assert plan.ok
        assert plan.segments[0].candidate.revision == 3
        assert plan.total_bytes == 8

    def test_rows_with_changed_download_url_are_coalesced(self) -> None:
        base = _row(0, "U", 1, [("Z", 1, [0, 8])], "start", "end", 0)
        signed = dict(base, href="https://example.com/signed?a=1")
        table = PurchaseTable.from_dict(
            {"segments": ["S0"], "candidates": [base, signed]}
        )

        assert len(table.candidates_for(0)) == 1

    def test_iso_duration_limit(self) -> None:
        table = PurchaseTable.from_dict(
            {
                "segments": ["S0", "S1"],
                "max_observation_time_difference": "PT30M",
                "candidates": [
                    _row(0, "U", 1, [("Z", 1, [0, 8])], "start", "seam-0", 0),
                    _row(1, "A", 1, [("Z", 1, [4, 12])], "seam-0", "end", 40),
                ],
            }
        )
        plan = plan_procurement(table)

        assert table.max_time_difference == 1800
        assert not plan.ok
        assert plan.diagnostics is not None
        assert plan.diagnostics["failure"]["reason"] == TIME_DIFFERENCE

    def test_invalid_byte_range_is_reported(self) -> None:
        with pytest.raises(ProcurementError):
            PurchaseTable.from_dict(
                {
                    "segments": ["S0"],
                    "candidates": [
                        {
                            "segment": "S0",
                            "item_id": "U",
                            "assets": [
                                {
                                    "object_id": "Z",
                                    "version": 1,
                                    "range": [8, 4],
                                }
                            ],
                        }
                    ],
                }
            )

    def test_receipts_merge_half_open_intervals(self) -> None:
        receipts = Receipts()
        receipts.add("Z", 1, 0, 4)
        receipts.add("Z", 1, 4, 6)
        receipts.add("Z", 1, 2, 3)
        receipts.add("Z", 2, 0, 2)

        assert receipts.intervals("Z", 1) == ((0, 6),)
        assert receipts.covered_length("Z", 1, 4, 6) == 2
        assert receipts.covered_length("Z", 2, 0, 2) == 2


def _compatible_table(segments: int, per_segment: int = 4) -> PurchaseTable:
    rows: list[dict[str, Any]] = []
    for segment in range(segments):
        for candidate in range(per_segment):
            object_id = f"OBJ{(segment // 4) % 9}"
            start = (segment * 7 + candidate * 3) % 100
            rows.append(
                _row(
                    segment,
                    f"I{segment}_{candidate}",
                    candidate + 1,
                    [(object_id, 1, [start, start + 20])],
                    f"seam-{segment - 1}" if segment else "start",
                    f"seam-{segment}",
                    segment % 60,
                )
            )
    return PurchaseTable.from_dict(
        {
            "segments": [str(index) for index in range(segments)],
            "max_time_difference": "PT2H",
            "candidates": rows,
        }
    )


class TestPerformance:
    def test_eighty_segment_table_plans_within_ten_seconds(self) -> None:
        table = _compatible_table(80)
        started = time.perf_counter()
        plan = plan_procurement(table)
        elapsed = time.perf_counter() - started

        assert plan.ok
        assert len(plan.segments) == 80
        assert elapsed < 10

    def test_planner_accepts_paths(self, tmp_path: Path) -> None:
        table_path = tmp_path / "table.json"
        handover_path = tmp_path / "handover.json"
        table_path.write_text(
            json.dumps(_table(_example_rows(x_revision=2, x_version=2, include_f=True)))
        )
        handover_path.write_text(json.dumps(_handover()))

        planner = ProcurementPlanner(table_path)
        plan = planner.continue_order(handover_path)

        assert plan.ok
        assert plan.total_bytes == 7


def test_public_alias_is_exported() -> None:
    from pystac_client import (
        Handover as ExportedHandover,
        ProcurementPlanner as ExportedPlanner,
        plan_procurement as exported_plan,
    )

    assert ExportedHandover is Handover
    assert ExportedPlanner is ProcurementPlanner
    assert exported_plan is plan_procurement
