import json
from pathlib import Path

import pystac_client.cli

EXAMPLE_TABLE = {
    "segments": ["S0", "S1", "S2", "S3"],
    "max_time_difference": 1800,
    "candidates": [
        {
            "segment": 0,
            "collection": "river",
            "item_id": "U",
            "revision": 1,
            "datetime": "2026-01-01T00:00:00Z",
            "left_control_band": "start",
            "right_control_band": "seam-0",
            "assets": [{"object_id": "Z", "version": 1, "range": [0, 8]}],
        },
        {
            "segment": 1,
            "collection": "river",
            "item_id": "A",
            "revision": 1,
            "datetime": "2026-01-01T00:10:00Z",
            "left_control_band": "seam-0",
            "right_control_band": "seam-1",
            "assets": [{"object_id": "Z", "version": 1, "range": [4, 12]}],
        },
        {
            "segment": 2,
            "collection": "river",
            "item_id": "F",
            "revision": 1,
            "datetime": "2026-01-01T00:25:00Z",
            "left_control_band": "seam-1",
            "right_control_band": "seam-3",
            "assets": [{"object_id": "F-obj", "version": 1, "range": [0, 7]}],
        },
        {
            "segment": 3,
            "collection": "river",
            "item_id": "D",
            "revision": 1,
            "datetime": "2026-01-01T00:50:00Z",
            "left_control_band": "seam-3",
            "right_control_band": "end",
            "assets": [{"object_id": "Z", "version": 1, "range": [0, 1]}],
        },
    ],
}

EXAMPLE_HANDOVER = {
    "signed_segments": [
        {
            "segment": "S0",
            "collection": "river",
            "item_id": "U",
            "revision": 1,
            "datetime": "2026-01-01T00:00:00Z",
            "left_control_band": "start",
            "right_control_band": "seam-0",
            "assets": [{"object_id": "Z", "version": 1, "range": [0, 8]}],
        },
        {
            "segment": "S1",
            "collection": "river",
            "item_id": "A",
            "revision": 1,
            "datetime": "2026-01-01T00:10:00Z",
            "left_control_band": "seam-0",
            "right_control_band": "seam-1",
            "assets": [{"object_id": "Z", "version": 1, "range": [4, 12]}],
        },
    ],
    "receipts": [{"object_id": "Z", "version": 1, "range": [0, 12]}],
}


def _write(path: Path, data: object) -> str:
    path.write_text(json.dumps(data))
    return str(path)


class TestCollectCommand:
    def test_parse_args(self) -> None:
        parsed = pystac_client.cli.parse_args(
            ["collect", "table.json", "--handover", "handover.json"]
        )

        assert parsed["command"] == "collect"
        assert parsed["table"] == "table.json"
        assert parsed["handover"] == "handover.json"
        assert parsed["logging"] == "INFO"

    def test_continue_example_order(self, tmp_path: Path) -> None:
        table = _write(tmp_path / "table.json", EXAMPLE_TABLE)
        handover = _write(tmp_path / "handover.json", EXAMPLE_HANDOVER)
        output = tmp_path / "plan.json"

        status = pystac_client.cli.collect_handover(
            table, handover=handover, save=str(output)
        )

        assert status == 0
        plan = json.loads(output.read_text())
        assert plan["ok"]
        assert plan["total_bytes"] == 7
        assert [segment["selected"]["item_id"] for segment in plan["segments"]] == [
            "U",
            "A",
            "F",
            "D",
        ]
        assert all(segment["signed"] for segment in plan["segments"][:2])

    def test_unreachable_order_returns_failure_status(self, tmp_path: Path) -> None:
        table = _write(
            tmp_path / "table.json",
            {
                "segments": ["S0", "S1"],
                "candidates": [
                    {
                        "segment": 0,
                        "item_id": "U",
                        "revision": 1,
                        "left_control_band": "start",
                        "right_control_band": "seam-0",
                        "assets": [
                            {"object_id": "Z", "version": 1, "range": [0, 8]}
                        ],
                    },
                    {
                        "segment": 1,
                        "item_id": "A",
                        "revision": 1,
                        "left_control_band": "wrong",
                        "right_control_band": "end",
                        "assets": [
                            {"object_id": "Z", "version": 1, "range": [0, 8]}
                        ],
                    },
                ],
            },
        )
        output = tmp_path / "plan.json"

        status = pystac_client.cli.collect_handover(table, save=str(output))

        assert status == 1
        plan = json.loads(output.read_text())
        assert not plan["ok"]
        assert plan["diagnostics"]["failure"]["reason"] == "control_band_mismatch"
