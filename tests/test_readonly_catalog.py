from __future__ import annotations

import json
import os
import pathlib


from drain3.drain import Drain, LogCluster
from drain3.readonly_catalog import (
    ReceiptLedger,
    atomic_write_bytes,
    build_readonly_catalog,
    recover_catalog,
    sha256_bytes,
    supplement_catalog,
    verify_catalog_directory,
    verify_receipts,
    serialize_drain_state,
)


def write_discrepant_source(path: pathlib.Path, compress: bool = True) -> None:
    source = Drain(depth=4, sim_th=0.4, max_children=100, param_str="<*>")
    licensed = LogCluster(["<*>", "start"], 101)
    licensed.size = 3
    competing = LogCluster(["loadModel", "<*>"], 102)
    competing.size = 9
    archived = LogCluster(["status", "ok"], 103)
    source.id_to_cluster = {101: licensed, 102: competing, 103: archived}
    source.clusters_counter = 103
    source.add_seq_to_prefix_tree(source.root_node, licensed)
    source.add_seq_to_prefix_tree(source.root_node, competing)
    source.add_seq_to_prefix_tree(source.root_node, archived)
    path.write_bytes(serialize_drain_state(source, compress))


def write_review_fixtures(root: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    reviews = [
        {
            "row_id": "r1",
            "message": "loadModel start",
            "strategy": "never",
            "ticket_id": "shift-a",
            "expected_cluster_id": 101,
            "revision": 1,
        }
    ]
    reviews_path = root / "reviews.jsonl"
    reviews_path.write_text(
        "".join(json.dumps(review, ensure_ascii=False) + "\n" for review in reviews),
        encoding="utf-8",
    )
    tickets = [
        {
            "ticket_id": "shift-a",
            "station": "机坪一班",
            "signer": "甲",
            "cluster_ids": [101],
            "signature": "demo-signature",
        }
    ]
    tickets_path = root / "tickets.json"
    tickets_path.write_text(
        json.dumps(tickets, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return reviews_path, tickets_path


def make_writable(path: pathlib.Path) -> None:
    for root, directories, files in os.walk(path):
        for name in directories + files:
            os.chmod(pathlib.Path(root) / name, 0o755)
    os.chmod(path, 0o755)


def test_build_aligns_tree_and_full_search_to_licensed_cluster(tmp_path):
    source_path = tmp_path / "source.bin"
    write_discrepant_source(source_path)
    reviews_path, tickets_path = write_review_fixtures(tmp_path)
    catalog_path = tmp_path / "catalog"

    result = build_readonly_catalog(
        source_path,
        catalog_path,
        reviews=reviews_path,
        tickets=tickets_path,
        readonly=False,
    )

    assert result.ok is True
    assert result.conflicts == []
    report = verify_catalog_directory(catalog_path)
    assert report["passed"] is True
    assert report["receipt_chain_ok"] is True
    assert report["state_hash_ok"] is True
    assert report["manifest_hash_ok"] is True
    assert all(
        item["hash_ok"] and item["manifest_hash_ok"]
        for item in report["signoff_checks"]
    )

    row_report = report["matching"]["reports"][0]
    assert row_report["row_id"] == "r1"
    assert {
        strategy: outcome["cluster_id"]
        for strategy, outcome in row_report["outcomes"].items()
    } == {
        "never": 101,
        "fallback": 101,
        "always": 101,
    }
    assert (catalog_path / "state.bin").is_file()
    assert (catalog_path / "signoffs" / "shift-a.json").is_file()
    recovery = recover_catalog(catalog_path)
    assert recovery["recoverable"] is True
    assert recovery["last_event"] == "catalog_committed"


def test_disabled_signed_cluster_is_excluded_from_catalog(tmp_path):
    source_path = tmp_path / "source.bin"
    write_discrepant_source(source_path)
    reviews_path, tickets_path = write_review_fixtures(tmp_path)
    tickets = json.loads(tickets_path.read_text(encoding="utf-8"))
    tickets[0]["cluster_ids"] = [101, 103]
    tickets_path.write_text(json.dumps(tickets, ensure_ascii=False), encoding="utf-8")
    catalog_path = tmp_path / "catalog"

    result = build_readonly_catalog(
        source_path,
        catalog_path,
        reviews=reviews_path,
        tickets=tickets_path,
        disable_cluster_ids=[103],
        readonly=False,
    )

    assert result.ok is True
    assert result.manifest["cluster_ids"] == [101]
    assert result.manifest["disabled_cluster_ids"] == [103]
    assert verify_catalog_directory(catalog_path)["passed"] is True


def test_interrupted_commit_leaves_verifiable_chain_and_atomic_state(tmp_path):
    catalog_path = tmp_path / "interrupted"
    catalog_path.mkdir()
    state_path = catalog_path / "state.bin"
    state_bytes = serialize_drain_state(Drain(depth=4), compress=False)
    atomic_write_bytes(state_path, state_bytes, mode=0o444)
    ledger = ReceiptLedger(catalog_path / "receipts.jsonl")
    ledger.append(
        "catalog_build_started",
        {"state_sha256": sha256_bytes(state_bytes)},
    )
    ledger.append("state_saved", {"state_file": "state.bin"})

    recovery = recover_catalog(catalog_path)
    assert recovery["recoverable"] is False
    assert recovery["receipt_chain_ok"] is True
    assert recovery["last_event"] == "state_saved"
    assert recovery["temporary_files"] == []
    assert verify_receipts(catalog_path / "receipts.jsonl")[0] is True


def test_supplement_creates_verified_revision_and_records_superseded_row(tmp_path):
    source_path = tmp_path / "source.bin"
    write_discrepant_source(source_path)
    reviews_path, tickets_path = write_review_fixtures(tmp_path)
    catalog_path = tmp_path / "catalog"
    build_readonly_catalog(
        source_path,
        catalog_path,
        reviews=reviews_path,
        tickets=tickets_path,
        readonly=False,
    )

    supplement_path = tmp_path / "reviews-v2.jsonl"
    supplement_path.write_text(
        json.dumps(
            {
                "row_id": "r1",
                "message": "loadModel start",
                "strategy": "fallback",
                "ticket_id": "shift-a",
                "expected_cluster_id": 101,
                "revision": 2,
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    revision_path = tmp_path / "catalog-v2"
    result = supplement_catalog(
        catalog_path, supplement_path, revision_path, readonly=False
    )

    assert result.ok is True
    manifest = json.loads((revision_path / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["catalog_revision"] == 2
    assert (
        manifest["parent_catalog_id"]
        == json.loads((catalog_path / "manifest.json").read_text(encoding="utf-8"))[
            "catalog_id"
        ]
    )
    superseded = [
        json.loads(line)
        for line in (revision_path / "reviews.superseded.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    assert [row["row_id"] for row in superseded] == ["r1"]
    assert superseded[0]["revision"] == 1
    report = verify_catalog_directory(revision_path)
    assert report["passed"] is True


def test_conflicting_signed_tickets_pass_separately_but_not_together(tmp_path):
    source = Drain(depth=4, param_str="<*>")
    cluster_a = LogCluster(["shared", "line"], 201)
    cluster_b = LogCluster(["shared", "line"], 202)
    source.id_to_cluster = {201: cluster_a, 202: cluster_b}
    source.clusters_counter = 202
    source.add_seq_to_prefix_tree(source.root_node, cluster_a)
    source.add_seq_to_prefix_tree(source.root_node, cluster_b)
    source_path = tmp_path / "source.bin"
    source_path.write_bytes(serialize_drain_state(source, compress=False))

    reviews_path = tmp_path / "reviews.jsonl"
    reviews_path.write_text(
        "".join(
            json.dumps(review, ensure_ascii=False) + "\n"
            for review in [
                {
                    "row_id": "a1",
                    "message": "shared line",
                    "strategy": "never",
                    "ticket_id": "TA",
                    "expected_cluster_id": 201,
                },
                {
                    "row_id": "b1",
                    "message": "shared line",
                    "strategy": "never",
                    "ticket_id": "TB",
                    "expected_cluster_id": 202,
                },
            ]
        ),
        encoding="utf-8",
    )
    tickets_path = tmp_path / "tickets.json"
    tickets_path.write_text(
        json.dumps(
            [
                {"ticket_id": "TA", "station": "甲班", "cluster_ids": [201]},
                {"ticket_id": "TB", "station": "乙班", "cluster_ids": [202]},
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    output_path = tmp_path / "conflict"
    result = build_readonly_catalog(
        source_path,
        output_path,
        reviews=reviews_path,
        tickets=tickets_path,
        compress_state=False,
        readonly=False,
    )

    assert result.ok is False
    report = json.loads((output_path / "merge_report.json").read_text(encoding="utf-8"))
    assert report["non_mergeable_ticket_ids"] == ["TA", "TB"]
    assert {
        ticket["ticket_id"]: ticket["individual_ok"] for ticket in report["tickets"]
    } == {
        "TA": True,
        "TB": True,
    }
    for ticket in report["tickets"]:
        assert verify_catalog_directory(ticket["catalog_path"])["passed"] is True
    assert any(
        conflict["reason"] == "disjoint_authorization_for_same_original_line"
        for conflict in result.conflicts
    )


def test_readonly_permissions_and_receipt_tamper_detection(tmp_path):
    source_path = tmp_path / "source.bin"
    write_discrepant_source(source_path)
    reviews_path, tickets_path = write_review_fixtures(tmp_path)
    catalog_path = tmp_path / "readonly-catalog"

    try:
        result = build_readonly_catalog(
            source_path, catalog_path, reviews=reviews_path, tickets=tickets_path
        )
        assert result.ok is True
        assert (catalog_path / "state.bin").stat().st_mode & 0o022 == 0
        assert catalog_path.stat().st_mode & 0o022 == 0

        valid, records, errors = verify_receipts(catalog_path / "receipts.jsonl")
        assert valid is True
        assert errors == []
        assert len(records) >= 5

        tampered_path = tmp_path / "tampered-receipts.jsonl"
        lines = (
            (catalog_path / "receipts.jsonl").read_text(encoding="utf-8").splitlines()
        )
        first_record = json.loads(lines[0])
        first_record["payload"]["unexpected"] = True
        tampered_path.write_text(json.dumps(first_record) + "\n", encoding="utf-8")
        tampered_valid, _, tampered_errors = verify_receipts(tampered_path)
        assert tampered_valid is False
        assert tampered_errors
    finally:
        make_writable(catalog_path)


def test_cli_verify_command_returns_success(tmp_path, monkeypatch, capsys):
    from drain3.readonly_catalog import main

    source_path = tmp_path / "source.bin"
    write_discrepant_source(source_path)
    reviews_path, tickets_path = write_review_fixtures(tmp_path)
    catalog_path = tmp_path / "catalog"
    build_exit = main(
        [
            "build",
            "--source",
            str(source_path),
            "--reviews",
            str(reviews_path),
            "--tickets",
            str(tickets_path),
            "--output",
            str(catalog_path),
            "--writable",
        ]
    )
    assert build_exit == 0

    monkeypatch.chdir(tmp_path)
    verify_exit = main(["verify", "--catalog", str(catalog_path)])
    assert verify_exit == 0
    captured = capsys.readouterr()
    assert "verified=True" in captured.out
