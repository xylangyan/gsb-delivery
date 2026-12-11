import json
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from sqlite_transform.warehouse import (
    Approval,
    ApprovalBlocked,
    Coordinate,
    DuplicateTargetError,
    WarehouseEngine,
    prompt_spec,
)

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def engine(tmp_path):
    db_path = str(tmp_path / "warehouse.db")
    eng = WarehouseEngine(db_path=db_path, bootstrap=True)
    from sqlite_transform.warehouse import seed_prompt_world

    seed_prompt_world(eng, scenario="full")
    yield eng
    eng.close()


def _occupant(conn, warehouse, code):
    row = conn.execute(
        "SELECT i.item_id FROM positions p "
        "JOIN locations l ON l.location_id=p.location_id "
        "JOIN items i ON i.item_id=p.item_id "
        "WHERE l.warehouse=? AND l.loc_code=?",
        (warehouse, code),
    ).fetchone()
    return row[0] if row else None


def test_seed_matches_prompt_fixtures(engine):
    assert engine.coordinate_of("a") == Coordinate("W", 10, "formal")
    assert engine.coordinate_of("b") == Coordinate("W", 20, "formal")
    assert engine.coordinate_of("c") == Coordinate("W", 30, "formal")
    assert engine.coordinate_of("d") == Coordinate("W", 40, "formal")
    assert engine.coordinate_of("e") == Coordinate("W", 50, "formal")
    assert engine.occupant("X", 10) == "x"
    assert engine.occupant("W", 98) is None
    assert engine.occupant("W", 99) is None
    row = engine.conn.execute(
        "SELECT slot_kind, allow_empty FROM locations WHERE warehouse='W' AND loc_code=99"
    ).fetchone()
    assert row["slot_kind"] == "transit"
    assert row["allow_empty"] == 1


def test_location_uniqueness_is_scoped_by_warehouse(engine):
    conn = engine.conn
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("INSERT INTO warehouses(warehouse_code) VALUES ('Y')")
    conn.execute(
        "INSERT INTO locations(warehouse, loc_code, slot_kind) VALUES ('Y', 10, 'formal')"
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO locations(warehouse, loc_code, slot_kind) VALUES ('W', 10, 'formal')"
        )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO positions(item_id, location_id) VALUES ('a', "
            "(SELECT location_id FROM locations WHERE warehouse='W' AND loc_code=20))"
        )


def test_foreign_keys_and_checks_are_live(engine):
    conn = engine.conn
    conn.execute("PRAGMA foreign_keys=ON")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO locations(warehouse, loc_code, slot_kind) "
            "VALUES ('NOPE', 77, 'formal')"
        )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO locations(warehouse, loc_code, slot_kind) "
            "VALUES ('W', 77, 'weird')"
        )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO positions(item_id, location_id) VALUES ('ghost', 999999)"
        )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO tickets(ticket_id, item_id, original_location_id, location_id) "
            "VALUES ('T-BAD', 'a', 999999, "
            "(SELECT location_id FROM locations WHERE warehouse='W' AND loc_code=10))"
        )


def test_rotation_commits_both_versions_and_keeps_tickets(engine):
    receipt = engine.submit(prompt_spec("rotation"))
    assert receipt.ok, receipt.message
    assert receipt.status == "committed"
    assert receipt.execution == "atomic"
    assert engine.coordinate_of("a").code == 20
    assert engine.coordinate_of("b").code == 30
    assert engine.coordinate_of("c").code == 10
    assert engine.occupant("X", 10) == "x"
    assert engine.occupant("W", 10) == "c"

    versions = engine.get_item_versions("a")
    assert versions["before"]["label"] == "W:10"
    assert versions["after"]["label"] == "W:20"
    assert versions["order_id"] == "APPROVAL-W-ABC-ROTATION"
    assert {ticket["ticket_id"] for ticket in versions["tickets"]} == {
        "TICKET-a",
        "TICKET-a-2",
    }
    for ticket in versions["tickets"]:
        assert ticket["original_warehouse"] == "W"
        assert ticket["original_code"] == 10
        assert ticket["current_warehouse"] == "W"
        assert ticket["current_code"] == 20

    contents = engine.location_contents("W", 20)
    assert contents["occupant"] == "a"
    assert any(ticket["ticket_id"] == "TICKET-a" for ticket in contents["tickets"])

    order_row = engine.conn.execute(
        "SELECT status FROM approval_orders WHERE order_id=?",
        ("APPROVAL-W-ABC-ROTATION",),
    ).fetchone()
    assert order_row["status"] == "committed"
    before_rows = engine.conn.execute(
        "SELECT version, warehouse, loc_code FROM item_coordinate_versions "
        "WHERE item_id='a' ORDER BY version"
    ).fetchall()
    assert [tuple(row) for row in before_rows] == [
        ("after", "W", 20),
        ("before", "W", 10),
    ]


def test_original_value_conditions_use_pre_switch_table(engine):
    bad = Approval.from_dict(
        {
            "order_id": "BAD-CONDITION",
            "warehouse": "W",
            "moves": [{"item": "a", "from": "W:10", "to": "W:20"}],
            "conditions": [{"item": "a", "at": "W:99"}],
        }
    )
    before = engine.snapshot()
    receipt = engine.submit(bad)
    after = engine.snapshot()
    assert not receipt.ok
    assert receipt.status == "rejected"
    assert receipt.errors and receipt.errors[0]["kind"] == "condition_failed"
    assert before == after

    with pytest.raises(Exception):
        engine.submit(bad, strict=True)

    origin_bad = Approval.from_dict(
        {
            "order_id": "BAD-ORIGIN",
            "warehouse": "W",
            "moves": [{"item": "a", "from": "W:30", "to": "W:20"}],
        }
    )
    receipt = engine.submit(origin_bad)
    assert not receipt.ok
    assert receipt.errors[0]["kind"] == "origin_mismatch"
    assert engine.coordinate_of("a").code == 10


def test_b99_grant_stages_b_and_w20_carries_a_with_ticket(engine):
    receipt = engine.submit(prompt_spec("b99"))
    assert receipt.ok, receipt.message
    assert receipt.execution == "staged"
    assert engine.coordinate_of("a") == Coordinate("W", 20)
    assert engine.coordinate_of("b") == Coordinate("W", 30)
    assert engine.coordinate_of("c") == Coordinate("W", 10)
    assert engine.occupant("W", 99) is None
    assert engine.occupant("X", 10) == "x"
    contents = engine.location_contents("W", 20)
    assert contents["occupant"] == "a"
    assert any(t["item_id"] == "a" for t in contents["tickets"])
    transit_steps = [
        step for step in receipt.steps if step["phase"] == "transit"
    ]
    assert any(
        step["item"] == "b"
        and step["to"]["warehouse"] == "W"
        and step["to"]["code"] == 99
        for step in transit_steps
    )


def test_ungranted_other_work_orders_report_stuck_group_and_keep_table(engine):
    before = engine.snapshot()
    receipt = engine.run_work_orders(prompt_spec("blocked"))
    after = engine.snapshot()
    assert not receipt.ok
    assert receipt.status == "blocked"
    report = receipt.report
    assert set(report["stuck_group"]) == {"a", "b", "c"}
    assert report["wait_cycle"] == ["a", "b", "c"]
    reasons = {(edge["waiter"], edge["waits_for"], edge["reason"])
               for edge in report["edges"]}
    assert ("a", "b", "target_occupied") in reasons
    assert ("b", "c", "target_occupied") in reasons
    assert ("c", "a", "target_occupied") in reasons
    assert before == after
    assert engine.coordinate_of("a").code == 10
    assert engine.coordinate_of("b").code == 20
    assert engine.coordinate_of("c").code == 30

    with pytest.raises(ApprovalBlocked) as exc_info:
        engine.run_work_orders(prompt_spec("blocked"), strict=True)
    assert set(exc_info.value.report.stuck_group) == {"a", "b", "c"}


def test_two_rings_complete_with_separate_98_and_99(engine):
    receipt = engine.run_work_orders(prompt_spec("rings-ok"))
    assert receipt.ok, receipt.message
    assert engine.coordinate_of("a") == Coordinate("W", 20)
    assert engine.coordinate_of("b") == Coordinate("W", 30)
    assert engine.coordinate_of("c") == Coordinate("W", 10)
    assert engine.coordinate_of("d") == Coordinate("W", 50)
    assert engine.coordinate_of("e") == Coordinate("W", 40)
    assert engine.occupant("W", 98) is None
    assert engine.occupant("W", 99) is None
    assert engine.occupant("X", 10) == "x"
    assert engine.get_item_versions("d")["after"]["label"] == "W:50"
    assert engine.get_item_versions("e")["after"]["label"] == "W:40"
    transit = [(step["item"], step["to"]["code"])
               for step in receipt.steps if step["phase"] == "transit"]
    assert ("e", 98) in transit
    assert ("b", 99) in transit


def test_two_rings_with_only_99_deadlock_receipt_points_at_waiters(engine):
    before = engine.snapshot()
    receipt = engine.run_work_orders(prompt_spec("rings-deadlock"))
    after = engine.snapshot()
    assert not receipt.ok
    report = receipt.report
    assert set(report["wait_cycle"]) == {"b", "c", "d", "e"}
    assert {"b", "e"} <= set(report["mutual_wait_items"])
    assert report["transit_contention"] == ["b", "e"]
    edge_pairs = {(edge["waiter"], edge["waits_for"], edge["reason"])
                  for edge in report["edges"]}
    assert ("b", "c", "target_occupied") in edge_pairs
    assert ("c", "d", "precedence") in edge_pairs
    assert ("d", "e", "target_occupied") in edge_pairs
    assert ("e", "b", "transit_occupied") in edge_pairs
    assert before == after
    assert engine.coordinate_of("a").code == 10
    assert engine.coordinate_of("d").code == 40
    assert engine.coordinate_of("e").code == 50


def test_independent_rings_share_one_transit_slot_safely(engine):
    receipt = engine.run_work_orders(prompt_spec("shared-99-ok"))
    assert receipt.ok, receipt.message
    assert engine.coordinate_of("a").code == 20
    assert engine.coordinate_of("b").code == 30
    assert engine.coordinate_of("c").code == 10
    assert engine.coordinate_of("d").code == 50
    assert engine.coordinate_of("e").code == 40
    assert engine.occupant("W", 99) is None


def test_duplicate_target_names_both_items_and_conflict_without_publish(engine):
    before = engine.snapshot()
    receipt = engine.submit(prompt_spec("duplicate"))
    after = engine.snapshot()
    assert not receipt.ok
    assert receipt.status == "rejected"
    assert len(receipt.conflicts) == 1
    conflict = receipt.conflicts[0]
    assert conflict["kind"] == "duplicate_target"
    assert set(conflict["items"]) == {"a", "b"}
    assert conflict["location"]["warehouse"] == "W"
    assert conflict["location"]["code"] == 20
    assert before == after

    with pytest.raises(DuplicateTargetError) as exc_info:
        engine.submit(prompt_spec("duplicate"), strict=True)
    assert set(exc_info.value.items) == {"a", "b"}
    assert exc_info.value.location.label == "W:20"
    assert engine.occupant("W", 20) == "b"


def test_reader_connection_sees_only_complete_versions_during_staged_switch(tmp_path):
    db_path = str(tmp_path / "concurrency.db")
    starter = WarehouseEngine(db_path=db_path)
    from sqlite_transform.warehouse import seed_prompt_world

    seed_prompt_world(starter, scenario="full")
    starter.close()

    started = threading.Event()
    release = threading.Event()
    outcome = {}

    def worker():
        eng = WarehouseEngine(db_path=db_path)

        def hook(step, index, total):
            if index == 0:
                started.set()
                assert release.wait(timeout=15)

        try:
            outcome["receipt"] = eng.submit(prompt_spec("b99"), step_hook=hook)
        except Exception as exc:  # pragma: no cover - failure path reporting
            outcome["error"] = exc
        finally:
            eng.close()

    thread = threading.Thread(target=worker)
    thread.start()
    assert started.wait(timeout=10)

    reader = sqlite3.connect(db_path)
    try:
        assert _occupant(reader, "W", 10) == "a"
        assert _occupant(reader, "W", 20) == "b"
        assert _occupant(reader, "W", 30) == "c"
        assert _occupant(reader, "W", 99) is None
    finally:
        reader.close()

    release.set()
    thread.join(timeout=15)
    assert not thread.is_alive()
    assert "error" not in outcome, outcome.get("error")
    assert outcome["receipt"].ok

    final = sqlite3.connect(db_path)
    try:
        assert _occupant(final, "W", 20) == "a"
        assert _occupant(final, "W", 30) == "b"
        assert _occupant(final, "W", 10) == "c"
    finally:
        final.close()


def test_generic_multi_field_write_remains_available_and_rules_hold(engine):
    updated = engine.multi_field_write(
        "tickets", "ticket_id", "TICKET-a", {"note": "ordinary multi-field update"}
    )
    assert updated == 1
    note = engine.conn.execute(
        "SELECT note FROM tickets WHERE ticket_id='TICKET-a'"
    ).fetchone()[0]
    assert note == "ordinary multi-field update"

    with pytest.raises(Exception):
        engine.multi_field_write(
            "tickets", "ticket_id", "TICKET-a", {"no_such_column": "x"}
        )
    with pytest.raises(Exception):
        engine.multi_field_write("ghost_table", "id", 1, {"x": 1})

    from sqlite_transform.warehouse import multi_field_write

    db_path = engine.db_path if hasattr(engine, "db_path") else None
    if db_path:
        rows = multi_field_write(
            db_path, "items", "item_id", "a", {"label": "a-original"}
        )
        assert rows == 1
        assert engine.conn.execute(
            "SELECT label FROM items WHERE item_id='a'"
        ).fetchone()[0] == "a-original"

    with pytest.raises(sqlite3.IntegrityError):
        engine.generic_insert(
            "locations",
            {"warehouse": "W", "loc_code": 10, "slot_kind": "formal"},
        )


def test_flexible_chinese_and_string_slot_specs(tmp_path):
    db_path = str(tmp_path / "flex.db")
    eng = WarehouseEngine(db_path=db_path)
    from sqlite_transform.warehouse import seed_prompt_world

    seed_prompt_world(eng, scenario="canonical")
    spec = Approval.from_dict(
        {
            "批准单号": "CN-SPEC",
            "仓库": "W",
            "moves": [
                {"原件": "a", "原库位": "W:10", "目标库位": "W:20"},
                {"原件": "b", "原库位": "W:20", "目标库位": "W:30"},
                {"原件": "c", "原库位": "W:30", "目标库位": "W:10"},
            ],
        }
    )
    receipt = eng.submit(spec)
    assert receipt.ok, receipt.message
    assert eng.coordinate_of("a").code == 20
    eng.close()


def test_root_alias_modules_export_engine():
    sys.path.insert(0, str(ROOT))
    import warehouse as root_warehouse
    import warehouse_relocation
    import relocation

    assert root_warehouse.WarehouseEngine is WarehouseEngine
    assert warehouse_relocation.WarehouseEngine is WarehouseEngine
    assert relocation.Receipt is __import__(
        "sqlite_transform.warehouse", fromlist=["Receipt"]
    ).Receipt


def test_cli_scenario_and_apply(tmp_path, capsys):
    from sqlite_transform.warehouse import main

    assert main(["scenario", "rings-deadlock"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["order_id"] == "WORKORDER-TWO-RINGS-ONLY-99"

    db_path = str(tmp_path / "cli.db")
    starter = WarehouseEngine(db_path=db_path)
    from sqlite_transform.warehouse import seed_prompt_world

    seed_prompt_world(starter, scenario="full")
    starter.close()

    spec_path = tmp_path / "spec.json"
    spec_path.write_text(
        json.dumps({"order_id": "CLI-ROT", "warehouse": "W",
                    "moves": [
                        {"item": "a", "from": "W:10", "to": "W:20"},
                        {"item": "b", "from": "W:20", "to": "W:30"},
                        {"item": "c", "from": "W:30", "to": "W:10"},
                    ]}),
        encoding="utf-8",
    )
    assert main(["apply", db_path, "--spec", str(spec_path)]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["ok"] is True
    result = main(["query", db_path, "a"])
    assert result == 0
    queried = json.loads(capsys.readouterr().out)
    assert queried["after"]["label"] == "W:20"


def test_module_cli_subprocess_demo_passes():
    proc = subprocess.run(
        [sys.executable, "-m", "sqlite_transform.warehouse", "scenario", "duplicate"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["order_id"] == "APPROVAL-DUPLICATE-TARGET"


def test_click_cli_registers_warehouse_command():
    from sqlite_transform.cli import cli

    assert "warehouse" in cli.commands
