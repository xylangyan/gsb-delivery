import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from clockhandover import (  # noqa: E402
    AccessMeter,
    Countersign,
    build_scenario,
    compute_local_closure,
    load_orders,
    load_package,
    materialize,
    plan_package,
    verify_product,
)
from clockhandover.case import CaseStore  # noqa: E402
from clockhandover.locality import growth_probe  # noqa: E402
from clockhandover.model import write_json  # noqa: E402
from clockhandover.planner import PlanNotReady  # noqa: E402
from clockhandover.treeaccess import TreeAccess  # noqa: E402
from clockhandover.cli import main as cli_main  # noqa: E402


@pytest.fixture()
def scenario(tmp_path):
    return build_scenario(tmp_path / "world", unrelated_nodes=6)


def _orders(package_dir):
    package = load_package(package_dir)
    return package, load_orders(package)


def _write_cs(package_dir, cs):
    cs_dir = Path(package_dir) / "countersigns"
    cs_dir.mkdir(parents=True, exist_ok=True)
    path = cs_dir / f"{cs.countersign_id}.json"
    write_json(path, cs.to_dict())
    return path


def test_work_order_items_list_exact_coordinates_and_param_cells(scenario):
    main_pkg = load_package(scenario.package_main)
    orders = load_orders(main_pkg)
    by_id = {order.work_order_id: order for order in orders}

    wo_a = by_id["WO-A"]
    assert [(i.item_id, i.source_node_path, i.property, i.cell_position,
             i.entry_index, i.provider_param_cells, i.param_values)
            for i in wo_a.items] == [
        ("WO-A-000", "/soc/clock-a@3000", "clocks", 0, 0, 1, [3]),
        ("WO-A-001", "/soc/clock-a@3000", "clocks", 0, 0, 1, [4]),
        ("WO-A-002", "/soc/clock-a@3000", "clocks", 0, 0, 1, [5]),
        ("WO-A-003", "/soc/clock-a@3000", "clocks", 2, 1, 1, [6]),
    ]
    wo_b = by_id["WO-B"]
    assert [(i.source_node_path, i.property, i.cell_position,
             i.provider_param_cells, i.param_values) for i in wo_b.items] == [
        ("/other/clock-b@2000", "clocks", 0, 2, [1, 2]),
    ]

    from clockhandover.orders import verify_work_order
    for order, tree_id in [(wo_a, "DTB-A"), (wo_b, "DTB-B")]:
        source = main_pkg.source_path(tree_id)
        assert verify_work_order(source, order) == []


def test_single_branch_a_keeps_17_and_shared_clock(scenario, tmp_path):
    package = load_package(scenario.package_solo_a)
    plan = plan_package(package)
    assert plan["status"] == "ready"
    out = tmp_path / "solo-a"
    result = materialize(package, plan, out)
    report = verify_product(package, out)
    assert report["ok"], report

    output = TreeAccess.from_dtb(result["dtb_path"])
    provider = output.resolve("/imported/DTB-A/soc/clock-a@3000")
    assert output.phandle(provider) == 17

    expected = {
        "/imported/DTB-A/soc/dev-a1@1000": [17, 3],
        "/imported/DTB-A/soc/dev-a2@1100": [17, 4],
        "/imported/DTB-A/soc/dev-a3@1200": [17, 5, 17, 6],
    }
    for path, words in expected.items():
        node = output.resolve(path)
        assert output.words(node, "clocks") == words

    phandle_paths = [
        (path, output.phandle(node))
        for path, node in output.iter_subtree(output.root)
        if output.phandle(node) == 17
    ]
    assert phandle_paths == [("/imported/DTB-A/soc/clock-a@3000", 17)]

    capacity = output.resolve("/monitor/capacity-box@700")
    assert output.words(capacity, "capacity") == [17]
    uart = output.resolve("/soc/uart@100")
    assert output.words(uart, "clocks") == [16, 0]
    locked = output.resolve("/secure/locked-clock@800")
    assert output.phandle(locked) == 15


def test_single_branch_b_keeps_17_with_two_param_cells(scenario, tmp_path):
    package = load_package(scenario.package_solo_b)
    plan = plan_package(package)
    assert plan["status"] == "ready"
    assert plan["assignments"][0]["assigned_phandle"] == 17
    out = tmp_path / "solo-b"
    result = materialize(package, plan, out)
    report = verify_product(package, out)
    assert report["ok"], report

    output = TreeAccess.from_dtb(result["dtb_path"])
    provider = output.resolve("/imported/DTB-B/other/clock-b@2000")
    assert output.phandle(provider) == 17
    dev_b = output.resolve("/imported/DTB-B/other/dev-b@200")
    assert output.words(dev_b, "clocks") == [17, 1, 2]
    assert output.provider_param_cells(provider) == 2


def test_two_independent_tickets_conflict_report_shows_both_orders_and_origins(scenario):
    package = load_package(scenario.package_main)
    plan = plan_package(package)
    assert plan["status"] == "conflict"
    assert plan["counts"]["issues"] == 0
    assert plan["rewrites"] == []
    assert len(plan["projected_rewrites"]) == 4
    assert len(plan["conflicts"]) == 1
    conflict = plan["conflicts"][0]
    assert conflict["conflict_id"] == "PC-17"
    assert conflict["requested_phandle"] == 17
    identities = [side["provider_identity"] for side in conflict["sides"]]
    assert identities == [
        "DTB-A:/soc/clock-a@3000",
        "DTB-B:/other/clock-b@2000",
    ]
    by_identity = {side["provider_identity"]: side for side in conflict["sides"]}
    side_a = by_identity["DTB-A:/soc/clock-a@3000"]
    side_b = by_identity["DTB-B:/other/clock-b@2000"]
    assert side_a["ticket"]["ticket_id"] == "TICKET-A"
    assert side_a["work_order_id"] == "WO-A"
    assert side_a["source_dtb"] == "sources/source-a.dtb"
    assert side_a["source_phandle"] == 17
    assert side_a["provider_param_cells"] == 1
    assert {item["item_id"] for item in side_a["reference_items"]} == {
        "WO-A-000", "WO-A-001", "WO-A-002", "WO-A-003",
    }
    assert side_b["ticket"]["ticket_id"] == "TICKET-B"
    assert side_b["work_order_id"] == "WO-B"
    assert side_b["provider_source_path"] == "/other/clock-b@2000"
    assert side_b["provider_param_cells"] == 2

    from clockhandover.report import render_conflict_report
    markdown = render_conflict_report(plan)
    for needle in [
        "TICKET-A", "TICKET-B", "WO-A", "WO-B",
        "/soc/clock-a@3000", "/other/clock-b@2000",
        "sources/source-a.dtb", "sources/source-b.dtb", "17",
    ]:
        assert needle in markdown, needle

    with pytest.raises(PlanNotReady):
        materialize(package, plan, scenario.root / "should-not-exist")


def test_simultaneous_transfer_after_countersign_uses_two_distinct_numbers(scenario, tmp_path):
    package_dir = scenario.package_main
    package, orders = _orders(package_dir)
    wo_b = next(order for order in orders if order.work_order_id == "WO-B")
    cs_b = Countersign(
        countersign_id="CS-B-1", ticket_id="TICKET-B",
        scope_item_ids=[item.item_id for item in wo_b.items],
        add_allowed_phandles=[18], signer="local-counter-signer",
        reason="adjudicate shared 17",
    )
    _write_cs(package_dir, cs_b)

    package = load_package(package_dir)
    plan = plan_package(package)
    assert plan["status"] == "ready", plan["issues"] + plan["blockers"]
    assignments = {
        item["provider_identity"]: item for item in plan["assignments"]
    }
    assert assignments["DTB-A:/soc/clock-a@3000"]["assigned_phandle"] == 17
    assert assignments["DTB-A:/soc/clock-a@3000"]["assignment_kind"] == "preserved"
    assert assignments["DTB-B:/other/clock-b@2000"]["assigned_phandle"] == 18
    assert assignments["DTB-B:/other/clock-b@2000"]["assignment_kind"] == "approved_fallback"
    assert assignments["DTB-B:/other/clock-b@2000"]["countersign_ids"] == ["CS-B-1"]
    assert {item["new_phandle"] for item in plan["rewrites"]} == {17, 18}

    out = tmp_path / "main"
    result = materialize(package, plan, out)
    report = verify_product(package, out)
    assert report["ok"], [c for c in report["checks"] if not c["passed"]]

    output = TreeAccess.from_dtb(result["dtb_path"])
    assert output.phandle(output.resolve("/imported/DTB-A/soc/clock-a@3000")) == 17
    assert output.phandle(output.resolve("/imported/DTB-B/other/clock-b@2000")) == 18
    assert output.words(output.resolve("/imported/DTB-B/other/dev-b@200"), "clocks") == [18, 1, 2]
    capacity = output.resolve("/monitor/capacity-box@700")
    assert output.words(capacity, "capacity") == [17]
    duplicate = {}
    for path, node in output.iter_subtree(output.root):
        value = output.phandle(node)
        if value is not None:
            duplicate.setdefault(value, []).append(path)
    assert all(len(paths) == 1 for paths in duplicate.values()), duplicate
    assert set(duplicate) >= {15, 16, 17, 18}


def test_collision_with_unlocked_same_number_blocks_then_countersign_uses_allowed(scenario, tmp_path):
    package_dir = scenario.package_collision
    package = load_package(package_dir)
    blocked = plan_package(package)
    assert blocked["status"] == "blocked"
    blocker = blocked["blockers"][0]
    assert blocker["kind"] == "number_occupied"
    assert blocker["requested_phandle"] == 17
    assert blocker["occupant"]["receive_path"] == "/legacy/clock-old@600"
    assert blocker["occupant"]["locked"] is False

    receive_before = (package_dir / "receive.dtb").read_bytes()
    with pytest.raises(PlanNotReady):
        materialize(package, blocked, tmp_path / "draft")
    assert (package_dir / "receive.dtb").read_bytes() == receive_before

    order = load_orders(package)[0]
    cs_a = Countersign(
        countersign_id="CS-A-1", ticket_id="TICKET-A",
        scope_item_ids=[item.item_id for item in order.items],
        add_allowed_phandles=[19], signer="local-counter-signer",
    )
    _write_cs(package_dir, cs_a)
    package = load_package(package_dir)
    plan = plan_package(package)
    assert plan["status"] == "ready", plan["blockers"]
    assert plan["assignments"][0]["assigned_phandle"] == 19

    out = tmp_path / "collision"
    result = materialize(package, plan, out)
    report = verify_product(package, out)
    assert report["ok"], [c for c in report["checks"] if not c["passed"]]

    output = TreeAccess.from_dtb(result["dtb_path"])
    legacy = output.resolve("/legacy/clock-old@600")
    assert output.phandle(legacy) == 17
    migrated = output.resolve("/imported/DTB-A/soc/clock-a@3000")
    assert output.phandle(migrated) == 19
    assert output.words(output.resolve("/monitor/capacity-box@700"), "capacity") == [17]
    values = {}
    for path, node in output.iter_subtree(output.root):
        value = output.phandle(node)
        if value is not None:
            values.setdefault(value, []).append(path)
    assert values[17] == ["/legacy/clock-old@600"]
    assert values[19] == ["/imported/DTB-A/soc/clock-a@3000"]


def test_locked_same_number_occupant_is_reported_locked(scenario):
    package_dir = scenario.package_collision
    locks_path = package_dir / "locks.json"
    locks = json.loads(locks_path.read_text())
    locks["locked_node_paths"].append("/legacy/clock-old@600")
    write_json(locks_path, locks)
    package = load_package(package_dir)
    plan = plan_package(package)
    assert plan["status"] == "blocked"
    assert plan["blockers"][0]["occupant"]["locked"] is True


def test_local_closure_expands_to_shared_clock_consumers_only(scenario):
    package_dir = scenario.package_solo_a
    ticket_path = package_dir / "tickets" / "TICKET-A.json"
    ticket = json.loads(ticket_path.read_text())
    ticket["authorized_item_ids"] = ["WO-A-000"]
    write_json(ticket_path, ticket)
    package = load_package(package_dir)

    cs = Countersign(
        countersign_id="CS-NARROW", ticket_id="TICKET-A",
        scope_item_ids=["WO-A-000"], add_allowed_phandles=[18],
        signer="local",
    )
    meter = AccessMeter()
    closure = compute_local_closure(package, cs, meter=meter)
    assert closure["affected_item_ids"] == [
        "WO-A-000", "WO-A-001", "WO-A-002", "WO-A-003",
    ]
    assert set(closure["shared_clock_expansion_item_ids"]) == {
        "WO-A-001", "WO-A-002", "WO-A-003",
    }
    assert closure["affected_valid_branch_ids"] == ["BR-A"]
    assert all(not path["path"].startswith("/unrelated")
               for path in closure["touched_paths"])
    entered = closure["access"]["entered_paths"]
    assert not any(path.startswith("/unrelated") for path in entered)


def test_access_count_invariant_under_unrelated_branch_growth(tmp_path):
    probe = growth_probe(tmp_path / "locality", sizes=(8, 64, 2000))
    assert probe["access_independent_of_unrelated_growth"] is True
    counts = {(run["unrelated_node_count"], run["child_inspections"],
               run["event_count"], run["entered_path_count"]): None
              for run in probe["runs"]}
    inspection_counts = {run["child_inspections"] for run in probe["runs"]}
    event_counts = {run["event_count"] for run in probe["runs"]}
    entered_counts = {run["entered_path_count"] for run in probe["runs"]}
    assert len(inspection_counts) == len(event_counts) == len(entered_counts) == 1
    assert all(not run["touched_unrelated_paths"] for run in probe["runs"])
    large = probe["runs"][-1]
    assert large["unrelated_node_count"] == 2000
    assert large["affected_item_count"] == 4


def test_sign_reopen_resign_lifecycle_and_seal(tmp_path, scenario):
    package = load_package(scenario.package_solo_a)
    plan = plan_package(package)
    out = tmp_path / "case"
    result = materialize(package, plan, out)
    store = CaseStore(out, case_id="test-case")
    product_p1 = store.register_produced(result["manifest_path"])
    signed_p1 = store.sign(signer="board")
    assert signed_p1["status"] == "signed"
    assert (out / "products" / product_p1["product_id"] / "manifest.json").is_file()
    assert (out / "products" / product_p1["product_id"] / "receive.handover.dtb").is_file()

    store.reopen(reason="review", actor="tester")
    second = materialize(package, plan, out)
    product_p2 = store.register_produced(second["manifest_path"])
    signed_p2 = store.sign(signer="board")
    state = store.load()
    assert state["state"] == "signed"
    assert [event["type"] for event in state["events"]] == [
        "product_produced", "product_signed", "product_reopened",
        "product_produced", "product_signed",
    ]
    assert signed_p2["seal"]["digest"] != signed_p1["seal"]["digest"]
    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["seal"]["signer"] == "board"
    assert len(manifest["seal"]["digest"]) == 64


def test_tampered_work_order_is_detected_as_invalid(scenario):
    package_dir = scenario.package_solo_a
    order_path = package_dir / "work-orders" / "WO-A.json"
    order = json.loads(order_path.read_text())
    order["items"][0]["cell_position"] = 99
    write_json(order_path, order)
    package = load_package(package_dir)
    plan = plan_package(package)
    assert plan["status"] == "invalid"
    assert any(issue["kind"] == "work_order_dtb_mismatch" for issue in plan["issues"])


def test_package_without_tickets_is_invalid(scenario):
    package_dir = scenario.package_solo_a
    manifest_path = package_dir / "package.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["tickets"] = []
    write_json(manifest_path, manifest)
    package = load_package(package_dir)
    plan = plan_package(package)
    assert plan["status"] == "invalid"
    assert any(issue["kind"] == "provider_without_approval" for issue in plan["issues"])


def test_cli_conflict_plan_apply_blocked_then_countersign_apply_verify(tmp_path, scenario, monkeypatch):
    package_dir = scenario.package_main
    assert cli_main(["plan", "--package", str(package_dir),
                     "--out-dir", str(tmp_path / "plan-out")]) == 0
    plan_json = tmp_path / "plan-out" / "plan.json"
    assert json.loads(plan_json.read_text())["status"] == "conflict"

    assert cli_main(["apply", "--package", str(package_dir),
                     "--out-dir", str(tmp_path / "apply-conflict")]) == 2

    orders = load_orders(load_package(package_dir))
    wo_b = next(order for order in orders if order.work_order_id == "WO-B")
    item_args = [value for item in wo_b.items for value in ("--item", item.item_id)]
    cs_args = [
        "countersign", "--package", str(package_dir),
        "--ticket", "TICKET-B", *item_args,
        "--add-allowed", "18", "--cs-id", "CS-CLI-B",
        "--reason", "cli countersign",
    ]
    assert cli_main(cs_args) == 0
    assert (package_dir / "countersigns" / "CS-CLI-B.json").is_file()

    apply_out = tmp_path / "apply-main"
    assert cli_main(["apply", "--package", str(package_dir),
                     "--out-dir", str(apply_out)]) == 0
    assert (apply_out / "VERIFICATION.md").is_file()
    assert cli_main(["verify", "--package", str(package_dir),
                     "--out-dir", str(apply_out)]) == 0
    assert cli_main(["sign", "--out-dir", str(apply_out),
                     "--signer", "cli-board"]) == 0
    assert cli_main(["reopen", "--out-dir", str(apply_out),
                     "--reason", "cli reopen"]) == 0


def test_committed_demo_artifacts_verify_when_present():
    main_out = ROOT / "scenario" / "clock-handover" / "out-main"
    if not main_out.exists():
        pytest.skip("committed demo artifacts not present")
    package = load_package(ROOT / "scenario" / "clock-handover" / "package-main")
    report = verify_product(package, main_out)
    assert report["ok"], [c for c in report["checks"] if not c["passed"]]
    collision_out = ROOT / "scenario" / "clock-handover" / "out-collision"
    collision_package = load_package(
        ROOT / "scenario" / "clock-handover" / "package-collision"
    )
    collision_report = verify_product(collision_package, collision_out)
    assert collision_report["ok"], [c for c in collision_report["checks"] if not c["passed"]]
