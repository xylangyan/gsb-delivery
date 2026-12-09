"""Tests for the GSB1109 diagnostic-bench short-window VCD engine.

These tests encode the acceptance rules from the task brief:

* same VCD literal code in two files may name different physical wires;
* exactly one registered true alias joins a physical line;
* calibration segments are half-open ``[tick_start, tick_end)`` and the right
  endpoint belongs to the next segment; ticket-outside events are pending;
* windows are common-time ``[left, right)``; the head at ``left`` is the state
  after all calibrated events at ``left``, in original file order;
* concurrent conflicting sources of one physical wire keep every edge;
* ``x`` / ``z`` / stopped-without-recovery ``undetermined`` are distinct;
* a supplement changes only intersecting waveforms; old versions reopen.
"""

from __future__ import annotations

import json
import tracemalloc
from fractions import Fraction
from pathlib import Path

import pytest

from vcd.diagnostic import (
    STATE_HIGHZ,
    STATE_UNDETERMINED,
    STATE_UNKNOWN,
    CalibrationIndex,
    ClockSegment,
    DiagnosticBench,
    ProductArchive,
    WindowProduct,
    WindowRequest,
    build_window,
    diff_products,
    main,
    open_product,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_BUNDLE = REPO_ROOT / "examples" / "bench-bundle"


def vcd_text(
    body: str, variables: str, *, scope: str = "bench", timescale: str = "1 ns"
) -> bytes:
    header = (
        "$date test $end\n"
        f"$timescale {timescale} $end\n"
        f"$scope module {scope} $end\n"
        f"{variables}\n"
        "$upscope $end\n"
        "$enddefinitions $end\n"
    )
    return (header + body).encode()


def scalar_var(code: str, name: str, width: int = 1, kind: str = "wire") -> str:
    return f"$var {kind} {width} {code} {name} $end"


def ticket_1to1(
    source: str, end: int = 10_000, *, segment_id: str = "S1"
) -> list[dict]:
    return [
        {
            "ticket_id": f"T-{source}",
            "source": source,
            "segments": [
                {
                    "segment_id": segment_id,
                    "tick_start": 0,
                    "tick_end": end,
                    "common_start": 0,
                    "tick_duration": 1,
                }
            ],
        }
    ]


# ---------------------------------------------------------------------------
# Calibration index rules
# ---------------------------------------------------------------------------


def test_half_open_endpoint_belongs_to_next_segment():
    index = CalibrationIndex(
        [
            ClockSegment("A", 0, 10, Fraction(0), Fraction(1), segment_id="s1"),
            ClockSegment("A", 10, 20, Fraction(10), Fraction(3), segment_id="s2"),
        ]
    )

    owner, common = index.resolve("A", 9)  # type: ignore[misc]
    assert owner.segment_id == "s1"
    assert common == 9

    owner, common = index.resolve("A", 10)  # type: ignore[misc]
    assert owner.segment_id == "s2"
    assert common == 10

    owner, common = index.resolve("A", 11)  # type: ignore[misc]
    assert owner.segment_id == "s2"
    assert common == 13

    assert index.resolve("A", 20) is None
    assert index.resolve("A", 999) is None


def test_supplement_revision_wins_over_overlapping_segment():
    index = CalibrationIndex(
        [
            ClockSegment(
                "A", 0, 200, Fraction(0), Fraction(1), segment_id="old", revision=0
            ),
            ClockSegment(
                "A", 100, 200, Fraction(100), Fraction(2), segment_id="new", revision=1
            ),
        ]
    )
    owner, common = index.resolve("A", 150)  # type: ignore[misc]
    assert owner.segment_id == "new"
    assert common == 200
    owner, common = index.resolve("A", 50)  # type: ignore[misc]
    assert owner.segment_id == "old"
    assert common == 50


def test_ticket_outside_events_are_pending():
    vcd = vcd_text(
        "#0\n$dumpvars\n0!\n$end\n#5\n1!\n#20\n0!\n",
        scalar_var("!", "clk"),
    )
    product = build_window(
        {"A": vcd}, 0, 30, tickets=ticket_1to1("A", end=10), window_id="W"
    )
    assert [event["common_time"] for event in product.events] == [0, 5]
    assert len(product.pending_events) == 1
    pending = product.pending_events[0]
    assert pending["event_id"] == "A#3"
    assert pending["tick"] == 20
    assert pending["calibration_status"] == "pending_calibration"
    assert pending["common_time"] is None
    assert product.stats["pending_events_scanned"] == 1
    bench = DiagnosticBench({"A": vcd}, tickets=ticket_1to1("A", end=10))
    assert bench.index.resolve("A", 20) is None


# ---------------------------------------------------------------------------
# Window interval and head semantics
# ---------------------------------------------------------------------------


def test_window_left_inclusive_right_exclusive_and_head_after_left_events():
    vcd = vcd_text(
        "#0\n$dumpvars\n0!\n$end\n#10\n1!\n#20\n0!\n#30\n1!\n",
        scalar_var("!", "clk"),
    )
    product = build_window({"A": vcd}, 10, 30, tickets=ticket_1to1("A"), window_id="W")

    assert [event["common_time"] for event in product.events] == [10, 20]
    head = product.head["wire:A:!"]
    assert head["position"]["state_class"] == "known"
    assert head["position"]["value"] == "1"
    assert head["position"]["tick"] == 10
    assert head["left_common_time"] == 10


def test_same_instant_actions_keep_original_file_order():
    vcd = vcd_text(
        "#0\n$dumpvars\n0!\n$end\n#10\n1!\n0!\n1!\n",
        scalar_var("!", "clk"),
    )
    product = build_window({"A": vcd}, 10, 11, tickets=ticket_1to1("A"), window_id="W")
    left_events = [event for event in product.events if event["common_time"] == 10]
    assert [event["value"] for event in left_events] == ["1", "0", "1"]
    assert [event["seq"] for event in left_events] == [2, 3, 4]
    assert [event["order_in_tick"] for event in left_events] == [1, 2, 3]
    head = product.head["wire:A:!"]
    assert head["position"]["value"] == "1"
    assert head["position"]["event_seq"] == 4


def test_cross_source_common_instant_merges_by_calibrated_time():
    vcd_a = vcd_text("#0\n$dumpvars\n0!\n$end\n#50\n1!\n", scalar_var("!", "clk"))
    vcd_b = vcd_text("#0\n$dumpvars\n0!\n$end\n#100\n1!\n", scalar_var("!", "clk"))
    tickets = [
        {
            "ticket_id": "TA",
            "source": "A",
            "segments": [
                {
                    "segment_id": "AS",
                    "tick_start": 0,
                    "tick_end": 200,
                    "common_start": 0,
                    "tick_duration": 2,
                }
            ],
        },
        {
            "ticket_id": "TB",
            "source": "B",
            "segments": [
                {
                    "segment_id": "BS",
                    "tick_start": 0,
                    "tick_end": 200,
                    "common_start": 0,
                    "tick_duration": 1,
                }
            ],
        },
    ]
    product = build_window(
        {"A": vcd_a, "B": vcd_b},
        100,
        101,
        tickets=tickets,
        aliases=[
            {
                "alias_id": "AL1",
                "endpoints": [
                    {"source": "A", "id_code": "!"},
                    {"source": "B", "id_code": "!"},
                ],
            }
        ],
    )
    assert [event["common_time"] for event in product.events] == [100, 100]
    assert {event["source"] for event in product.events} == {"A", "B"}


# ---------------------------------------------------------------------------
# Identity and alias rules
# ---------------------------------------------------------------------------


def test_same_literal_in_two_files_are_distinct_wires_without_alias():
    vcd_a = vcd_text("#0\n$dumpvars\n0!\n$end\n#10\n1!\n", scalar_var("!", "clk"))
    vcd_b = vcd_text("#0\n$dumpvars\n1!\n$end\n#10\n0!\n", scalar_var("!", "clk"))
    product = build_window(
        {"A": vcd_a, "B": vcd_b}, 0, 100, tickets=ticket_1to1("A") + ticket_1to1("B")
    )

    wire_ids = {event["wire_id"] for event in product.events}
    assert wire_ids == {"wire:A:!", "wire:B:!"}
    assert "wire:A:!" in product.head and "wire:B:!" in product.head
    catalog = {
        (item["source"], item["id_code"]): item["wire_id"] for item in product.literals
    }
    assert catalog[("A", "!")] == "wire:A:!"
    assert catalog[("B", "!")] == "wire:B:!"
    assert product.conflicts == []


def test_proposed_alias_is_not_a_handoff():
    vcd_a = vcd_text("#0\n$dumpvars\n0!\n$end\n#10\n1!\n", scalar_var("!", "clk"))
    vcd_b = vcd_text("#0\n$dumpvars\n1!\n$end\n#10\n0!\n", scalar_var("!", "clk"))
    product = build_window(
        {"A": vcd_a, "B": vcd_b},
        0,
        100,
        tickets=ticket_1to1("A") + ticket_1to1("B"),
        aliases=[
            {
                "alias_id": "AL1",
                "status": "proposed",
                "endpoints": [
                    {"source": "A", "id_code": "!"},
                    {"source": "B", "id_code": "!"},
                ],
            }
        ],
    )
    assert {event["wire_id"] for event in product.events} == {"wire:A:!", "wire:B:!"}
    assert product.conflicts == []


def test_registered_alias_conflict_preserves_both_edges_at_left():
    vcd_a = vcd_text("#0\n$dumpvars\n0!\n$end\n#100\n0!\n", scalar_var("!", "clk"))
    vcd_b = vcd_text("#0\n$dumpvars\n0!\n$end\n#100\n1!\n", scalar_var("!", "clk"))
    aliases = [
        {
            "alias_id": "TRUE-1",
            "ticket_id": "HANDOFF-1",
            "endpoints": [
                {"source": "A", "id_code": "!", "reference": "clk"},
                {"source": "B", "id_code": "!", "reference": "clk"},
            ],
        }
    ]
    product = build_window(
        {"A": vcd_a, "B": vcd_b},
        100,
        200,
        tickets=ticket_1to1("A") + ticket_1to1("B"),
        aliases=aliases,
        window_id="W",
    )

    assert [event["wire_id"] for event in product.events] == [
        "wire:alias:TRUE-1",
        "wire:alias:TRUE-1",
    ]
    assert len(product.conflicts) == 1
    conflict = product.conflicts[0]
    assert conflict["phase"] == "left_head"
    assert conflict["resolution"] == "preserve_all_edges"
    assert {(edge["source"], edge["value"]) for edge in conflict["edges"]} == {
        ("A", "0"),
        ("B", "1"),
    }

    head = product.head["wire:alias:TRUE-1"]
    assert head["divergent"] is True
    assert head["position"] is None
    assert head["source_positions"]["A"]["state_class"] == "known"
    assert head["source_positions"]["A"]["value"] == "0"
    assert head["source_positions"]["B"]["value"] == "1"
    assert head["conflict"]["conflict_id"] == conflict["conflict_id"]


def test_window_phase_conflict_at_non_left_instant():
    vcd_a = vcd_text("#0\n$dumpvars\n0!\n$end\n#150\n0!\n", scalar_var("!", "clk"))
    vcd_b = vcd_text("#0\n$dumpvars\n0!\n$end\n#150\n1!\n", scalar_var("!", "clk"))
    aliases = [
        {
            "alias_id": "TRUE-1",
            "endpoints": [
                {"source": "A", "id_code": "!"},
                {"source": "B", "id_code": "!"},
            ],
        }
    ]
    product = build_window(
        {"A": vcd_a, "B": vcd_b},
        100,
        200,
        tickets=ticket_1to1("A") + ticket_1to1("B"),
        aliases=aliases,
    )
    assert len(product.conflicts) == 1
    assert product.conflicts[0]["phase"] == "window"
    assert product.conflicts[0]["common_time"] == 150


# ---------------------------------------------------------------------------
# Value positions and acquisition lifecycle
# ---------------------------------------------------------------------------


def test_unknown_highz_and_undetermined_have_distinct_positions():
    vcd = vcd_text(
        '#0\n$dumpvars\nx#\nz$\n1"\n$end\n#40\n1"\n',
        "\n".join(
            [scalar_var("#", "unk"), scalar_var("$", "hz"), scalar_var('"', "stop")]
        ),
    )
    lifecycle = {
        "stops": [{"stop_id": "STOP1", "source": "A", "id_code": '"', "at_tick": 50}]
    }
    product = build_window(
        {"A": vcd},
        55,
        80,
        tickets=ticket_1to1("A"),
        lifecycle=lifecycle,
    )
    assert product.head["wire:A:#"]["position"]["state_class"] == STATE_UNKNOWN
    assert product.head["wire:A:$"]["position"]["state_class"] == STATE_HIGHZ
    stop_head = product.head['wire:A:"']
    assert stop_head["position"]["state_class"] == STATE_UNDETERMINED
    assert stop_head["position"]["value"] is None
    assert stop_head["position"]["last_credible"]["value"] == "1"
    assert len(product.undetermined) == 1
    item = product.undetermined[0]
    assert item["state_position"] == STATE_UNDETERMINED
    assert item["source"] == "A" and item["id_code"] == '"'
    assert item["recovered"] is False
    assert item["last_credible_value"] == "1"


def test_stopped_line_is_never_filled_from_same_named_other_file():
    vcd_a = vcd_text(
        '#0\n$dumpvars\n1"\n$end\n#20\n0"\n#40\n1"\n',
        scalar_var('"', "status_line"),
    )
    vcd_b = vcd_text(
        '#0\n$dumpvars\n0"\n$end\n#100\n1"\n#200\n0"\n#300\n1"\n',
        scalar_var('"', "status_line"),
    )
    lifecycle = {
        "stops": [{"stop_id": "STOP-A", "source": "A", "id_code": '"', "at_tick": 60}]
    }
    product = build_window(
        {"A": vcd_a, "B": vcd_b},
        100,
        320,
        tickets=ticket_1to1("A", end=400) + ticket_1to1("B", end=400),
        lifecycle=lifecycle,
        aliases=[
            {
                "alias_id": "CLK-ONLY",
                "endpoints": [
                    {"source": "A", "id_code": "!"},
                    {"source": "B", "id_code": "!"},
                ],
            }
        ],
    )

    a_head = product.head['wire:A:"']
    b_head = product.head['wire:B:"']
    assert a_head["source_positions"]["A"]["state_class"] == STATE_UNDETERMINED
    assert b_head["source_positions"]["B"]["state_class"] == "known"
    assert b_head["source_positions"]["B"]["value"] == "1"
    assert product.undetermined[0]["wire_id"] == 'wire:A:"'
    event_wires = {(event["source"], event["wire_id"]) for event in product.events}
    assert ("A", 'wire:B:"') not in event_wires
    assert ("B", 'wire:A:"') not in event_wires
    assert all(
        item["source"] != "B" or item["id_code"] != '"' or item["wire_id"] == 'wire:B:"'
        for item in product.literals
    )


def test_confirmed_recovery_clears_undetermined_head():
    vcd = vcd_text(
        '#0\n$dumpvars\n0"\n$end\n#10\n0"\n#20\n#30\n1"\n#50\n1"\n',
        scalar_var('"', "status_line"),
    )
    lifecycle = {
        "stops": [{"stop_id": "STOP1", "source": "A", "id_code": '"', "at_tick": 20}]
    }
    product = build_window(
        {"A": vcd},
        40,
        100,
        tickets=ticket_1to1("A"),
        lifecycle=lifecycle,
    )
    head = product.head['wire:A:"']
    assert head["position"]["state_class"] == "known"
    assert head["position"]["value"] == "1"
    assert product.undetermined == []


def test_vcd_dumpoff_without_dumpon_marks_undetermined():
    vcd = vcd_text(
        '#0\n$dumpvars\n1"\n$end\n#50\n$dumpoff\nx"\n$end\n',
        scalar_var('"', "status_line"),
    )
    product = build_window({"A": vcd}, 60, 100, tickets=ticket_1to1("A"))
    source = product.sources[0]
    assert source["dumping_enabled_at_eof"] is False
    head_position = product.head['wire:A:"']["source_positions"]["A"]
    assert head_position["state_class"] == STATE_UNDETERMINED
    assert "dumpoff" in head_position["reason"]
    assert any(
        item["reason"] == "vcd_dumpoff_without_dumpon" for item in product.undetermined
    )


# ---------------------------------------------------------------------------
# Reopenable products and versioned supplements
# ---------------------------------------------------------------------------


def test_product_json_roundtrip_and_reopen(tmp_path: Path):
    vcd = vcd_text("#0\n$dumpvars\n0!\n$end\n#10\n1!\n", scalar_var("!", "clk"))
    product = build_window({"A": vcd}, 0, 100, tickets=ticket_1to1("A"))
    path = product.write(tmp_path / "window.json")

    reopened = WindowProduct.load(path)
    assert reopened.to_dict() == product.to_dict()
    assert open_product(path).events == product.events
    assert "窗首状态" in product.to_markdown()
    assert "有效事件" in product.to_markdown()


def test_archive_versions_are_immutable_and_reopenable(tmp_path: Path):
    vcd = vcd_text(
        "#0\n$dumpvars\n0!\n$end\n#50\n1!\n#150\n0!\n",
        scalar_var("!", "clk"),
    )
    tickets_v1 = [
        {
            "ticket_id": "T1",
            "source": "A",
            "segments": [
                {
                    "segment_id": "S1",
                    "tick_start": 0,
                    "tick_end": 100,
                    "common_start": 0,
                    "tick_duration": 1,
                }
            ],
        }
    ]
    supplement = {
        "ticket_id": "T2",
        "source": "A",
        "segments": [
            {
                "segment_id": "S2",
                "tick_start": 100,
                "tick_end": 200,
                "common_start": 100,
                "tick_duration": 1,
            }
        ],
    }

    bench = DiagnosticBench({"A": vcd}, tickets=tickets_v1)
    request = WindowRequest(Fraction(0), Fraction(200), window_id="W")
    product_v1 = bench.window(request, version="v001")

    archive = ProductArchive(tmp_path / "archive")
    dir_v1 = archive.save(product_v1, version="v001")
    v1_bytes = (dir_v1 / "window.json").read_bytes()

    bench_v2 = bench.with_supplement([supplement])
    product_v2 = bench_v2.window(request, version="v002")
    archive.save(product_v2, version="v002")

    assert (dir_v1 / "window.json").read_bytes() == v1_bytes
    old = archive.load("W", "v001")
    new = archive.load("W", "v002")
    assert len(old.pending_events) == 1
    assert old.pending_events[0]["event_id"] == "A#3"
    assert [event["event_id"] for event in new.events if event["tick"] == 150] == [
        "A#3"
    ]
    assert new.events[-1]["common_time"] == 150

    diff = diff_products(product_v1, product_v2, affected_segment_ids=["S2"])
    assert diff["changed_event_count"] == 1
    change = diff["changed_events"][0]
    assert change["event_id"] == "A#3"
    assert change["location_before"] == "pending_calibration"
    assert change["location_after"] == "window_event"
    assert change["segment_id_after"] == "S2"
    assert change["common_time_after"] == 150
    assert diff["only_intersecting_waveforms_changed"] is True
    assert diff["changes_outside_supplement"] == []
    assert diff["unchanged_event_count"] >= 2


def test_supplement_does_not_touch_unrelated_source(tmp_path: Path):
    vcd_a = vcd_text("#0\n$dumpvars\n0!\n$end\n#150\n0!\n", scalar_var("!", "clk"))
    vcd_b = vcd_text("#0\n$dumpvars\n1!\n$end\n#150\n1!\n", scalar_var("!", "clk"))
    tickets_v1 = [
        {
            "ticket_id": "TA",
            "source": "A",
            "segments": [
                {
                    "segment_id": "AS1",
                    "tick_start": 0,
                    "tick_end": 100,
                    "common_start": 0,
                    "tick_duration": 1,
                }
            ],
        },
        ticket_1to1("B", end=300)[0],
    ]
    bench = DiagnosticBench({"A": vcd_a, "B": vcd_b}, tickets=tickets_v1)
    request = WindowRequest(Fraction(0), Fraction(200), window_id="W")
    p1 = bench.window(request)
    supplement = [
        {
            "ticket_id": "TA2",
            "source": "A",
            "segments": [
                {
                    "segment_id": "AS2",
                    "tick_start": 100,
                    "tick_end": 200,
                    "common_start": 100,
                    "tick_duration": 1,
                }
            ],
        }
    ]
    p2 = bench.with_supplement(supplement).window(request)
    diff = diff_products(p1, p2, affected_segment_ids=["AS2"])

    stable_fields = (
        "event_id",
        "source",
        "tick",
        "id_code",
        "value",
        "value_text",
        "state_class",
        "calibration_status",
        "common_time",
        "segment_id",
        "ticket_id",
        "seq",
        "wire_id",
    )

    def projection(product: WindowProduct, source: str) -> dict:
        return {
            event["event_id"]: {field: event.get(field) for field in stable_fields}
            for event in product.events
            if event["source"] == source
        }

    assert projection(p1, "B") == projection(p2, "B")
    assert all(change["source"] == "A" for change in diff["changed_events"])


# ---------------------------------------------------------------------------
# Streaming / memory behavior
# ---------------------------------------------------------------------------


def test_memory_growth_tracks_window_not_whole_file(tmp_path: Path):
    event_count = 50_000
    lines = [
        "$timescale 1 ns $end",
        "$scope module big $end",
        scalar_var("!", "big_clk"),
        "$upscope $end",
        "$enddefinitions $end",
        "#0",
        "$dumpvars",
        "0!",
        "$end",
    ]
    for tick in range(1, event_count + 1):
        lines.append(f"#{tick}")
        lines.append("1!" if tick % 2 else "0!")
    vcd_path = tmp_path / "big.vcd"
    vcd_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tickets = ticket_1to1("A", end=event_count + 10)

    tracemalloc.start()
    try:
        bench = DiagnosticBench({"A": vcd_path}, tickets=tickets)
        product = bench.build_window(10_000, 10_010, window_id="W")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert product.stats["change_events_scanned"] == event_count + 1
    assert len(product.events) == 10
    assert all(10_000 <= event["tick"] < 10_010 for event in product.events)
    assert peak < 120 * 1024 * 1024


# ---------------------------------------------------------------------------
# CLI and bundle directory integration
# ---------------------------------------------------------------------------


def _make_cli_bundle(root: Path) -> Path:
    (root / "waves").mkdir(parents=True)
    (root / "waves" / "a.vcd").write_bytes(
        vcd_text(
            '#0\n$dumpvars\n0!\n1"\n$end\n#100\n1!\n1"\n#220\nb1111 %\n#240\nb0000 %\n',
            "\n".join(
                [
                    scalar_var("!", "clk"),
                    scalar_var('"', "status"),
                    scalar_var("%", "bus", width=4),
                ]
            ),
        )
    )
    (root / "waves" / "b.vcd").write_bytes(
        vcd_text(
            '#0\n$dumpvars\n0!\n0"\n$end\n#100\n1!\n1"\n#200\n1!\n0"\n',
            "\n".join([scalar_var("!", "clk"), scalar_var('"', "status")]),
        )
    )
    (root / "bundle.json").write_text(
        json.dumps(
            {
                "schema": "gsb1109-vcd-bench-bundle/v1",
                "case_id": "cli-test",
                "sources": {
                    "A": {"file": "waves/a.vcd"},
                    "B": {"file": "waves/b.vcd"},
                },
                "aliases": "aliases.json",
                "tickets": ["tickets.json"],
                "lifecycle": "lifecycle.json",
            }
        ),
        encoding="utf-8",
    )
    (root / "aliases.json").write_text(
        json.dumps(
            {
                "schema": "gsb1109-vcd-master-aliases/v1",
                "aliases": [
                    {
                        "alias_id": "AL1",
                        "status": "registered",
                        "endpoints": [
                            {"source": "A", "id_code": "!"},
                            {"source": "B", "id_code": "!"},
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (root / "tickets.json").write_text(
        json.dumps(
            {
                "schema": "gsb1109-vcd-calibration-tickets/v1",
                "tickets": [
                    {
                        "ticket_id": "TA",
                        "source": "A",
                        "segments": [
                            {
                                "segment_id": "AS1",
                                "tick_start": 0,
                                "tick_end": 100,
                                "common_start": 0,
                                "tick_duration": 1,
                            },
                            {
                                "segment_id": "AS2",
                                "tick_start": 100,
                                "tick_end": 200,
                                "common_start": 100,
                                "tick_duration": 2,
                            },
                        ],
                    },
                    {
                        "ticket_id": "TB",
                        "source": "B",
                        "segments": [
                            {
                                "segment_id": "BS1",
                                "tick_start": 0,
                                "tick_end": 400,
                                "common_start": 0,
                                "tick_duration": 1,
                            }
                        ],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    (root / "lifecycle.json").write_text(
        json.dumps(
            {
                "stops": [
                    {"stop_id": "ST1", "source": "A", "id_code": '"', "at_tick": 60}
                ]
            }
        ),
        encoding="utf-8",
    )
    (root / "supp.json").write_text(
        json.dumps(
            {
                "tickets": [
                    {
                        "ticket_id": "TS",
                        "source": "A",
                        "segments": [
                            {
                                "segment_id": "AS3",
                                "tick_start": 200,
                                "tick_end": 240,
                                "common_start": 300,
                                "tick_duration": 1,
                            }
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return root


def test_cli_build_reopen_and_supplement(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    bundle = _make_cli_bundle(tmp_path / "bundle")

    exit_code = main(
        ["build", "--bundle", str(bundle), "--window", "100:340", "--window-id", "W1"]
    )
    assert exit_code == 0
    capsys.readouterr()
    v1_path = bundle / "products" / "W1" / "v001" / "window.json"
    assert v1_path.exists()
    product_v1 = WindowProduct.load(v1_path)
    assert len(product_v1.events) == 6
    assert any(
        event["event_id"] == "A#5"
        and event["calibration_status"] == "pending_calibration"
        and event["tick"] == 220
        for event in product_v1.pending_events
    )
    assert any(event["event_id"] == "A#6" for event in product_v1.pending_events)

    exit_code = main(["reopen", str(v1_path), "--json"])
    assert exit_code == 0
    reopened = json.loads(capsys.readouterr().out)
    assert reopened["product_id"] == "W1-v001"

    exit_code = main(
        [
            "supplement",
            "--bundle",
            str(bundle),
            "--ticket",
            str(bundle / "supp.json"),
            "--window",
            "100:340",
            "--window-id",
            "W1",
            "--register",
        ]
    )
    assert exit_code == 0
    v2_dir = bundle / "products" / "W1" / "v002"
    assert (v2_dir / "window.json").exists()
    diff = json.loads((v2_dir / "diff.json").read_text(encoding="utf-8"))
    assert diff["changed_event_count"] == 1
    assert diff["changed_events"][0]["event_id"] == "A#5"
    assert diff["changed_events"][0]["common_time_after"] == 320
    assert diff["only_intersecting_waveforms_changed"] is True

    assert WindowProduct.load(v1_path).version == "v001"
    assert WindowProduct.load(v2_dir / "window.json").version == "v002"
    assert (bundle / "supplements" / "TS.json").exists()


# ---------------------------------------------------------------------------
# Shipped example bundle contract (the demonstrable deliverable)
# ---------------------------------------------------------------------------


def test_shipped_example_bundle_history_matches_spec():
    assert EXAMPLE_BUNDLE.is_dir()
    v1_path = EXAMPLE_BUNDLE / "products" / "W1" / "v001" / "window.json"
    v2_path = EXAMPLE_BUNDLE / "products" / "W1" / "v002" / "window.json"
    diff_path = EXAMPLE_BUNDLE / "products" / "W1" / "v002" / "diff.json"
    assert v1_path.exists() and v2_path.exists() and diff_path.exists()

    v1 = WindowProduct.load(v1_path)
    v2 = WindowProduct.load(v2_path)
    diff = json.loads(diff_path.read_text(encoding="utf-8"))

    assert v1.version == "v001" and v2.version == "v002"
    assert len(v1.events) == 14 and len(v1.pending_events) == 2
    assert len(v2.events) == 15 and len(v2.pending_events) == 1
    assert len(v1.conflicts) == 2 and len(v2.conflicts) == 2
    assert len(v1.undetermined) == 1
    assert len(v1.clock_segments) == 3 and len(v2.clock_segments) == 4

    gap_event_v1 = next(e for e in v1.pending_events if e["event_id"] == "A#16")
    assert gap_event_v1["tick"] == 220
    gap_event_v2 = next(e for e in v2.events if e["event_id"] == "A#16")
    assert gap_event_v2["common_time"] == 320
    assert gap_event_v2["segment_id"] == "A-S3"

    assert diff["changed_event_count"] == 1
    assert diff["changed_events"][0]["event_id"] == "A#16"
    assert diff["only_intersecting_waveforms_changed"] is True

    archive = ProductArchive(EXAMPLE_BUNDLE)
    assert archive.load("W1", "v001").product_id == v1.product_id
    assert archive.load("W1", "v002").product_id == v2.product_id

    live = DiagnosticBench.from_bundle(EXAMPLE_BUNDLE)
    live_product = live.build_window(100, 340, window_id="W1")
    assert len(live_product.events) == 15
    assert any(
        alias.alias_id == "TRUE-ALIAS-CLK-01" and alias.status == "registered"
        for alias in live.identity.aliases
    )


def test_request_parse_accepts_bracket_forms():
    request = WindowRequest.parse("[100, 340)", window_id="W")
    assert request.common_start == Fraction(100)
    assert request.common_end == Fraction(340)
