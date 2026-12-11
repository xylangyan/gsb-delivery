"""Top-level execution: plan an order, materialize products, write receipts."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from lxml import etree as _lxml_etree

from . import xmlsource as xs
from .model import (
    PUBLISHED,
    Job,
    load_job,
)
from .planner import PlanOutcome, plan_order
from .receipt import build_receipt, write_diff_ledger, write_receipt_files


def check_reference_ports(job: Job) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    texts = {
        doc.id: xs.read_text(job.base_dir / doc.file) for doc in job.reference_documents
    }
    for check in job.reference_checks:
        text = texts[check.document]
        resolutions, _ = xs.resolve_document_slots(
            text,
            check.document,
            [
                {
                    "id": check.id,
                    "locator": check.locator,
                    "index": check.index,
                    "expected_uri": check.expected_uri,
                    "local": check.local,
                }
            ],
            [],
        )
        res = resolutions[0]
        results.append(
            {
                "id": check.id,
                "document": check.document,
                "locator": check.locator,
                "token_index": check.index,
                "lexical": res.lexical,
                "expanded_name": (
                    f"{{{res.uri}}}{res.local}" if res.uri else res.local
                ),
                "expected_name": (
                    f"{{{check.expected_uri}}}{check.local}"
                    if check.expected_uri
                    else check.local
                ),
                "ok": res.ok,
                "source": check.source,
            }
        )
    return results


def _output_file_name(doc: Any) -> str:
    return doc.output_name or f"{doc.id}.xml"


def run_order(job: Job, order_id: str, out_root: str | Path) -> dict[str, Any]:
    order = next(order for order in job.orders if order.id == order_id)
    out_root = Path(out_root)
    order_dir = out_root / order.id
    order_dir.mkdir(parents=True, exist_ok=True)

    outcome: PlanOutcome = plan_order(job, order)
    reference_results = check_reference_ports(job)

    written_outputs: dict[str, str] = {}
    materialized = outcome.materialized

    if materialized is not None:
        write_diff_ledger(materialized, order_dir)
        is_complete = outcome.status == PUBLISHED
        target_dir = order_dir if is_complete else order_dir / "partial"
        target_dir.mkdir(parents=True, exist_ok=True)
        prefix = "" if is_complete else "best_effort."

        for doc in job.documents:
            name = _output_file_name(doc)
            relative = name if is_complete else f"partial/{prefix}{name}"
            path = order_dir / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(materialized.doc_final[doc.id], encoding="utf-8")
            written_outputs[f"doc:{doc.id}"] = relative

        for artifact in job.artifacts:
            name = artifact.output_name or f"{artifact.id}.xml"
            relative = name if is_complete else f"partial/{prefix}{name}"
            path = order_dir / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                materialized.artifact_patched[artifact.id], encoding="utf-8"
            )
            written_outputs[f"artifact:{artifact.id}"] = relative

    receipt = build_receipt(job, outcome, written_outputs, reference_results)
    receipt["lxml_version"] = _lxml_etree.__version__
    receipt_path, report_path = write_receipt_files(receipt, order_dir)
    receipt["receipt_path"] = str(receipt_path)
    receipt["report_path"] = str(report_path)
    return receipt


def run_job_file(job_path: str | Path, out_root: str | Path) -> list[dict[str, Any]]:
    job = load_job(job_path)
    return [run_order(job, order.id, out_root) for order in job.orders]


def summarize(receipts: list[dict[str, Any]]) -> dict[str, Any]:
    rows = []
    all_expectations_met = True
    for receipt in receipts:
        expected_status = receipt.get("expected_status")
        expected_changes = receipt.get("expected_change_count")
        status_ok = expected_status is None or receipt["status"] == expected_status
        changes_ok = (
            expected_changes is None or receipt["change_count"] == expected_changes
        )
        if not (status_ok and changes_ok):
            all_expectations_met = False
        rows.append(
            {
                "order_id": receipt["order_id"],
                "status": receipt["status"],
                "change_count": receipt["change_count"],
                "expected_status": expected_status,
                "expected_change_count": expected_changes,
                "status_ok": status_ok,
                "changes_ok": changes_ok,
                "receipt": receipt["receipt_path"],
                "report": receipt["report_path"],
            }
        )
    return {"all_expectations_met": all_expectations_met, "orders": rows}
