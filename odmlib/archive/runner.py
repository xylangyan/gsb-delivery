"""Case discovery and end-to-end archive reconciliation runners.

Two execution modes share one batch-processing core:

* :func:`run_reconciliation` loads a small case fully in memory and returns
  a :class:`ReconcileReport` (used by tests and direct API callers).
* :func:`run_streaming` processes a 120,000-row JSONL table batch by batch,
  writes per-batch shards and assembles deterministic JSONL outputs. With
  ``targeted_batches`` plus a prior state/index it performs the incremental
  correction path that only reads the affected batch byte ranges.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from .define_contract import ContractIndex, load_define_contract
from .model import (
    ReconcileReport,
    RunStats,
    SummaryRecord,
    row_batch_id,
)
from .reconcile import Reconciler
from .signatures import SignatureLedger, evaluate_batch
from .sources import (
    BatchIndex,
    ReadMeter,
    iter_table_rows,
    iter_jsonl_rows,
    load_json_records,
    read_batch_ranges_jsonl,
)

ROWS_FILENAMES = ("summaries.jsonl", "rows.jsonl", "batch_rows.jsonl", "summaries.ndjson", "summaries.csv", "rows.csv")
SIG_FILENAMES = ("signatures.jsonl", "batch_signatures.jsonl", "signatures.ndjson", "signatures.csv")
CORRECTION_FILENAMES = ("signature_corrections.jsonl", "corrections.jsonl", "signature_corrections.ndjson")
CONTRACT_DIRNAMES = ("contracts", "define", "defines")

ENTRIES_NAME = "entries.jsonl"
RESOLUTIONS_NAME = "resolutions.jsonl"
BATCHES_NAME = "batches.jsonl"
REPORT_NAME = "report.json"
INDEX_NAME = "index.json"
BATCH_SUMMARY_NAME = "batch_summary.jsonl"


@dataclass
class CaseLayout:
    case_dir: str
    contract_paths: list[str]
    rows_path: str
    sigs_path: str
    corrections_path: Optional[str] = None
    manifest_path: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_dir": self.case_dir,
            "contract_paths": self.contract_paths,
            "rows_path": self.rows_path,
            "sigs_path": self.sigs_path,
            "corrections_path": self.corrections_path,
            "manifest_path": self.manifest_path,
        }


@dataclass
class PipelineResult:
    out_dir: str
    state_dir: str
    stats: RunStats
    status_counts: dict[str, int]
    batch_status_counts: dict[str, int]
    output_paths: dict[str, str] = field(default_factory=dict)
    report_path: str = ""


def _find_first(directory: str, names: tuple[str, ...]) -> Optional[str]:
    for name in names:
        candidate = os.path.join(directory, name)
        if os.path.isfile(candidate):
            return candidate
    for name in names:
        stem = os.path.splitext(name)[0]
        for filename in sorted(os.listdir(directory)) if os.path.isdir(directory) else []:
            if filename.lower().startswith(stem) and filename.lower().endswith((".jsonl", ".ndjson", ".csv", ".json")):
                return os.path.join(directory, filename)
    return None


def discover_case(case_dir: str) -> CaseLayout:
    if not os.path.isdir(case_dir):
        raise FileNotFoundError(f"case directory not found: {case_dir}")
    contract_paths: list[str] = []
    for dirname in CONTRACT_DIRNAMES:
        contract_dir = os.path.join(case_dir, dirname)
        if os.path.isdir(contract_dir):
            contract_paths.extend(
                os.path.join(contract_dir, name)
                for name in sorted(os.listdir(contract_dir))
                if name.lower().endswith(".xml")
            )
    if not contract_paths:
        contract_paths = [
            os.path.join(case_dir, name)
            for name in sorted(os.listdir(case_dir))
            if name.lower().endswith(".xml")
        ]
    if not contract_paths:
        raise FileNotFoundError(f"no Define-XML contracts (*.xml) found under {case_dir}")

    rows_path = _find_first(case_dir, ROWS_FILENAMES)
    if rows_path is None:
        raise FileNotFoundError(f"no summary rows file found in {case_dir} (expected one of {ROWS_FILENAMES})")
    sigs_path = _find_first(case_dir, SIG_FILENAMES)
    if sigs_path is None:
        raise FileNotFoundError(f"no signatures ledger found in {case_dir} (expected one of {SIG_FILENAMES})")
    corrections_path = _find_first(case_dir, CORRECTION_FILENAMES)
    manifest_path = os.path.join(case_dir, "case.json")
    if not os.path.isfile(manifest_path):
        manifest_path = None
    return CaseLayout(
        case_dir=os.path.abspath(case_dir),
        contract_paths=[os.path.abspath(path) for path in contract_paths],
        rows_path=os.path.abspath(rows_path),
        sigs_path=os.path.abspath(sigs_path),
        corrections_path=os.path.abspath(corrections_path) if corrections_path else None,
        manifest_path=os.path.abspath(manifest_path) if manifest_path else None,
    )


def load_manifest(layout: CaseLayout) -> dict[str, Any]:
    if not layout.manifest_path:
        return {}
    with open(layout.manifest_path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def build_contract_index(layout: CaseLayout, meter: Optional[ReadMeter] = None) -> ContractIndex:
    contracts = []
    for path in layout.contract_paths:
        contract_id = os.path.splitext(os.path.basename(path))[0]
        contracts.append(load_define_contract(path, contract_id=contract_id))
        if meter is not None:
            meter.add_bytes(os.path.getsize(path), category="contract")
            meter.note_file(path)
    return ContractIndex(contracts)


def load_ledger(
    layout: CaseLayout,
    corrections_path: Optional[str] = None,
    meter: Optional[ReadMeter] = None,
) -> SignatureLedger:
    records = load_json_records(layout.sigs_path)
    if meter is not None and os.path.isfile(layout.sigs_path):
        meter.add_bytes(os.path.getsize(layout.sigs_path), category="ledger")
        meter.note_file(layout.sigs_path)
    correction_path = corrections_path or layout.corrections_path
    if correction_path and os.path.isfile(correction_path):
        records.extend(load_json_records(correction_path))
        if meter is not None:
            meter.add_bytes(os.path.getsize(correction_path), category="ledger")
            meter.note_file(correction_path)
    return SignatureLedger.from_dicts(records)


def process_batch_records(
    batch_id: str,
    row_dicts: list[dict[str, Any]],
    reconciler: Reconciler,
    ledger: SignatureLedger,
    candidate_steps: Optional[dict[str, str]] = None,
) -> tuple[Any, list[Any], list[Any]]:
    """Process one batch: signature verdict, measurements, archive entries."""
    batch_verdict = evaluate_batch(batch_id, row_dicts, ledger)
    records = [SummaryRecord.from_dict(row) for row in row_dicts]
    evaluations = {record.summary_id: reconciler.evaluate(record) for record in records}

    groups: dict[str, list[SummaryRecord]] = {}
    group_order: list[str] = []
    standalone: list[SummaryRecord] = []
    for record in records:
        measurement_id = record.measurement_id
        if measurement_id is None or measurement_id == "":
            standalone.append(record)
            continue
        if measurement_id not in groups:
            groups[measurement_id] = []
            group_order.append(measurement_id)
        groups[measurement_id].append(record)

    resolutions = []
    resolution_by_measurement: dict[str, Any] = {}
    for measurement_id in group_order:
        group = groups[measurement_id]
        group_evaluations = [evaluations[record.summary_id] for record in group]
        step_text = (candidate_steps or {}).get(measurement_id)
        step = None
        if step_text:
            from .numeric import parse_exact

            step = parse_exact(step_text)
        resolution = reconciler.reconcile_measurement(group, step)
        resolutions.append(resolution)
        resolution_by_measurement[measurement_id] = resolution

    entries = []
    for ordinal, (record, row) in enumerate(zip(records, row_dicts), start=1):
        row_key = str(row.get("row_id") or row.get("summary_id") or row.get("id") or ordinal)
        signature_id = batch_verdict.row_signature_map.get(row_key, "")
        signature_scope: dict[str, Any] = {}
        for sig in ledger.for_batch(batch_id):
            if sig.signature_id == signature_id:
                signature_scope = dict(sig.scope or {})
                break
        conformant = batch_verdict.status in {"conformant", "conformant_scoped"}
        resolution = resolution_by_measurement.get(record.measurement_id or "")
        evaluation = evaluations[record.summary_id]
        if resolution is None:
            if record.item_kind == "control":
                status_override = (
                    "recorded_blank" if evaluation.presence.value == "explicit_blank"
                    else "absent_control" if evaluation.presence.value == "absent"
                    else "standalone_control"
                )
            else:
                status_override = "standalone"
            entry = reconciler.build_entry(
                record, evaluation, None, signature_id, signature_scope, conformant
            )
            entry.resolution_status = status_override
        else:
            entry = reconciler.build_entry(
                record, evaluation, resolution, signature_id, signature_scope, conformant
            )
            resolution.entry_ids.append(entry.entry_id)
        entries.append(entry)

    return batch_verdict, resolutions, entries


def run_reconciliation(
    case_dir: str,
    *,
    corrections_path: Optional[str] = None,
    meter: Optional[ReadMeter] = None,
) -> ReconcileReport:
    """Load a complete small case from disk and return the full report."""
    started = time.perf_counter()
    layout = discover_case(case_dir)
    manifest = load_manifest(layout)
    meter = meter or ReadMeter()
    index = build_contract_index(layout, meter)
    ledger = load_ledger(layout, corrections_path, meter)
    reconciler = Reconciler(index)
    candidate_steps = manifest.get("candidate_steps") or {}

    report = ReconcileReport(contracts=list(index.contracts.values()))
    rows = list(iter_table_rows(layout.rows_path, meter))
    batches: dict[str, list[dict[str, Any]]] = {}
    batch_order: list[str] = []
    for row in rows:
        batch_id = row_batch_id(row)
        if batch_id not in batches:
            batches[batch_id] = []
            batch_order.append(batch_id)
        batches[batch_id].append(row)

    for batch_id in batch_order:
        verdict, resolutions, entries = process_batch_records(
            batch_id, batches[batch_id], reconciler, ledger, candidate_steps
        )
        report.batches.append(verdict)
        report.resolutions.extend(resolutions)
        report.entries.extend(entries)
        report.stats.batches += 1
        report.stats.entries_written += len(entries)
        report.stats.measurements += len(resolutions)
        report.stats.rows_processed += len(batches[batch_id])
        report.stats.signatures_checked += len(verdict.signatures)

    report.stats.rows_seen = meter.rows_read or len(rows)
    report.stats.bytes_read = meter.bytes_read
    report.stats.row_bytes_read = meter.row_bytes_read
    report.stats.contract_bytes_read = meter.contract_bytes_read
    report.stats.ledger_bytes_read = meter.ledger_bytes_read
    report.stats.reads = meter.reads
    report.stats.elapsed_seconds = time.perf_counter() - started
    report.stats.mode = "in_memory"
    report.issues = _collect_issues(report)
    return report


def reconcile_in_memory(
    contracts: list[Any],
    rows: list[dict[str, Any]],
    signatures: list[dict[str, Any]],
    *,
    candidate_steps: Optional[dict[str, str]] = None,
) -> ReconcileReport:
    """Run reconciliation directly on in-memory contracts/rows/signatures.

    Contracts may be :class:`DefineContract` objects or dicts produced by
    :func:`odmlib.archive.load_define_contract` (or plain contract metadata
    with the same shape). Rows and signatures are plain dictionaries.
    """
    from .model import DefineContract

    contract_objects = []
    for contract in contracts:
        if isinstance(contract, DefineContract):
            contract_objects.append(contract)
        elif isinstance(contract, dict):
            contract_objects.append(_contract_from_dict(contract))
    index = ContractIndex(contract_objects)
    ledger = SignatureLedger.from_dicts(signatures)
    reconciler = Reconciler(index)
    report = ReconcileReport(contracts=contract_objects)

    batches: dict[str, list[dict[str, Any]]] = {}
    batch_order: list[str] = []
    for row in rows:
        batch_id = row_batch_id(row)
        if batch_id not in batches:
            batches[batch_id] = []
            batch_order.append(batch_id)
        batches[batch_id].append(row)

    for batch_id in batch_order:
        verdict, resolutions, entries = process_batch_records(
            batch_id, batches[batch_id], reconciler, ledger, candidate_steps
        )
        report.batches.append(verdict)
        report.resolutions.extend(resolutions)
        report.entries.extend(entries)
        report.stats.batches += 1
        report.stats.entries_written += len(entries)
        report.stats.measurements += len(resolutions)
        report.stats.rows_processed += len(batches[batch_id])
        report.stats.signatures_checked += len(verdict.signatures)
    report.stats.rows_seen = len(rows)
    report.stats.mode = "in_memory"
    report.issues = _collect_issues(report)
    return report


def _contract_from_dict(data: dict[str, Any]) -> Any:
    from .model import ContractItem, DefineContract

    items = [ContractItem.from_dict(item) if isinstance(item, dict) else item for item in data.get("items", [])]
    return DefineContract(
        contract_id=str(data.get("contract_id") or data.get("id") or "C"),
        path=str(data.get("path") or ""),
        define_version=str(data.get("define_version") or ""),
        namespace_uri=str(data.get("namespace_uri") or ""),
        file_oid=str(data.get("file_oid") or ""),
        mdv_oid=str(data.get("mdv_oid") or ""),
        items=items,
    )


def _collect_issues(report: ReconcileReport) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    for resolution in report.resolutions:
        if resolution.status != "confirmed":
            issues.append({
                "type": resolution.status,
                "measurement_id": resolution.measurement_id,
                "batch_id": resolution.batch_id,
                "reasons": resolution.reasons,
                "candidates": resolution.candidates,
            })
    for batch in report.batches:
        if batch.status != "conformant":
            issues.append({
                "type": f"batch_{batch.status}",
                "batch_id": batch.batch_id,
                "reasons": batch.reasons,
                "uncovered_row_ids": batch.uncovered_row_ids,
            })
    for entry in report.entries:
        if entry.presence == "absent":
            issues.append({
                "type": "value_absent",
                "batch_id": entry.batch_id,
                "summary_id": entry.summary_id,
                "item_ref": entry.item_ref,
            })
    return issues


def _shard_paths(state_dir: str) -> dict[str, str]:
    shard_root = os.path.join(state_dir, "shards")
    return {
        "entries": os.path.join(shard_root, "entries"),
        "resolutions": os.path.join(shard_root, "resolutions"),
        "batches": os.path.join(shard_root, "batches"),
    }


def _write_jsonl(path: str, objects: list[Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        for obj in objects:
            payload = obj.to_dict() if hasattr(obj, "to_dict") else obj
            handle.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")


def _append_jsonl(path: str, objects: list[Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        for obj in objects:
            payload = obj.to_dict() if hasattr(obj, "to_dict") else obj
            handle.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")


def run_streaming(
    case_dir: str,
    out_dir: str,
    *,
    state_dir: Optional[str] = None,
    corrections_path: Optional[str] = None,
    targeted_batches: Optional[list[str]] = None,
    meter: Optional[ReadMeter] = None,
) -> PipelineResult:
    """Stream a case to sharded outputs; optionally reuse state for targeted batches."""
    started = time.perf_counter()
    layout = discover_case(case_dir)
    manifest = load_manifest(layout)
    candidate_steps = manifest.get("candidate_steps") or {}
    meter = meter or ReadMeter()
    index_contracts = build_contract_index(layout, meter)
    reconciler = Reconciler(index_contracts)
    ledger = load_ledger(layout, corrections_path, meter)

    os.makedirs(out_dir, exist_ok=True)
    state_dir = state_dir or os.path.join(out_dir, ".state")
    os.makedirs(state_dir, exist_ok=True)
    shards = _shard_paths(state_dir)
    for directory in shards.values():
        os.makedirs(directory, exist_ok=True)

    incremental = bool(targeted_batches)
    targeted = set(targeted_batches or [])
    batch_summary_path = os.path.join(state_dir, BATCH_SUMMARY_NAME)

    stats = RunStats(mode="incremental" if incremental else "full", targeted_batches=sorted(targeted))
    status_counts = {status: 0 for status in ("confirmed", "multiple_candidates", "no_common_explanation")}
    batch_status_counts: dict[str, int] = {}
    processed_batches: list[str] = []

    def record_batch_outcome(batch_id: str, verdict: Any, resolutions: list[Any], entries: list[Any]) -> None:
        _write_jsonl(os.path.join(shards["entries"], f"{batch_id}.jsonl"), entries)
        _write_jsonl(os.path.join(shards["resolutions"], f"{batch_id}.jsonl"), resolutions)
        with open(os.path.join(shards["batches"], f"{batch_id}.json"), "w", encoding="utf-8") as handle:
            json.dump(verdict.to_dict(), handle, ensure_ascii=False, sort_keys=True)
        stats.batches += 1
        stats.entries_written += len(entries)
        stats.measurements += len(resolutions)
        stats.rows_processed += verdict.row_count
        stats.signatures_checked += len(verdict.signatures)
        batch_status_counts[verdict.status] = batch_status_counts.get(verdict.status, 0) + 1
        for resolution in resolutions:
            status_counts[resolution.status] = status_counts.get(resolution.status, 0) + 1
        processed_batches.append(batch_id)

    if incremental:
        index_path = os.path.join(state_dir, INDEX_NAME)
        if not os.path.isfile(index_path):
            raise FileNotFoundError(f"incremental run requires prior batch index: {index_path}")
        if meter is not None:
            meter.add_bytes(os.path.getsize(index_path), category="cache")
        batch_index = BatchIndex.read_json(index_path)
        unknown = targeted - set(batch_index.batch_order)
        if unknown:
            raise ValueError(f"targeted batches absent from prior index: {sorted(unknown)}")
        targeted_rows = read_batch_ranges_jsonl(layout.rows_path, batch_index, sorted(targeted), meter)
        by_batch: dict[str, list[dict[str, Any]]] = {}
        for batch_id, _ordinal, row in targeted_rows:
            by_batch.setdefault(batch_id, []).append(row)
        for batch_id in batch_index.batch_order:
            if batch_id in targeted:
                row_dicts = by_batch.get(batch_id, [])
                verdict, resolutions, entries = process_batch_records(
                    batch_id, row_dicts, reconciler, ledger, candidate_steps
                )
                record_batch_outcome(batch_id, verdict, resolutions, entries)
            else:
                verdict_path = os.path.join(shards["batches"], f"{batch_id}.json")
                if os.path.isfile(verdict_path):
                    with open(verdict_path, "r", encoding="utf-8") as handle:
                        cached_verdict = json.load(handle)
                    batch_status_counts[cached_verdict["status"]] = (
                        batch_status_counts.get(cached_verdict["status"], 0) + 1
                    )
                    stats.batches += 1
                    stats.rows_processed += int(cached_verdict.get("row_count", 0))
                    summary_res_path = os.path.join(shards["resolutions"], f"{batch_id}.jsonl")
                    if os.path.isfile(summary_res_path):
                        with open(summary_res_path, "r", encoding="utf-8") as handle:
                            for line in handle:
                                if line.strip():
                                    resolution = json.loads(line)
                                    status_counts[resolution["status"]] = status_counts.get(resolution["status"], 0) + 1
                                    stats.measurements += 1
                    entries_path = os.path.join(shards["entries"], f"{batch_id}.jsonl")
                    if os.path.isfile(entries_path):
                        with open(entries_path, "r", encoding="utf-8") as handle:
                            stats.entries_written += sum(1 for line in handle if line.strip())
                    stats.signatures_checked += len(cached_verdict.get("signatures", []))
                processed_batches.append(batch_id)
    else:
        batch_index = BatchIndex(source_path=layout.rows_path)
        current_batch: Optional[str] = None
        current_rows: list[dict[str, Any]] = []

        def flush() -> None:
            if current_batch is None:
                return
            verdict, resolutions, entries = process_batch_records(
                current_batch, current_rows, reconciler, ledger, candidate_steps
            )
            record_batch_outcome(current_batch, verdict, resolutions, entries)

        for _line_number, row in iter_jsonl_rows(layout.rows_path, meter, build_index=batch_index):
            batch_id = row_batch_id(row)
            stats.rows_seen += 1
            if current_batch is None:
                current_batch = batch_id
            if batch_id != current_batch:
                flush()
                current_batch = batch_id
                current_rows = []
            current_rows.append(row)
        flush()
        batch_index.write_json(os.path.join(state_dir, INDEX_NAME))

    write_batch_summary(state_dir, batch_index.batch_order, shards)
    output_paths = assemble_outputs(out_dir, state_dir, batch_index.batch_order)
    stats.rows_seen = meter.rows_read
    stats.bytes_read = meter.bytes_read
    stats.row_bytes_read = meter.row_bytes_read
    stats.contract_bytes_read = meter.contract_bytes_read
    stats.ledger_bytes_read = meter.ledger_bytes_read
    stats.cache_bytes_read = meter.cache_bytes_read
    stats.reads = meter.reads
    stats.elapsed_seconds = time.perf_counter() - started

    report = {
        "status_counts": status_counts,
        "batch_status_counts": batch_status_counts,
        "stats": stats.to_dict(),
        "case_layout": layout.to_dict(),
        "outputs": output_paths,
    }
    report_path = os.path.join(out_dir, REPORT_NAME)
    with open(report_path, "w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2, sort_keys=True)

    return PipelineResult(
        out_dir=out_dir,
        state_dir=state_dir,
        stats=stats,
        status_counts=status_counts,
        batch_status_counts=batch_status_counts,
        output_paths=output_paths,
        report_path=report_path,
    )


def _count_resolutions(resolutions: list[Any]) -> dict[str, int]:
    counts = {"confirmed": 0, "multiple_candidates": 0, "no_common_explanation": 0}
    for resolution in resolutions:
        counts[resolution.status] = counts.get(resolution.status, 0) + 1
    return counts


def write_batch_summary(state_dir: str, batch_order: list[str], shards: dict[str, str]) -> str:
    """Rewrite the per-batch summary log from the final verdict shards."""
    summary_path = os.path.join(state_dir, BATCH_SUMMARY_NAME)
    with open(summary_path, "w", encoding="utf-8") as handle:
        for batch_id in batch_order:
            verdict_path = os.path.join(shards["batches"], f"{batch_id}.json")
            if not os.path.isfile(verdict_path):
                continue
            with open(verdict_path, "r", encoding="utf-8") as source:
                verdict = json.load(source)
            resolution_counts = {"confirmed": 0, "multiple_candidates": 0, "no_common_explanation": 0}
            resolution_path = os.path.join(shards["resolutions"], f"{batch_id}.jsonl")
            if os.path.isfile(resolution_path):
                with open(resolution_path, "r", encoding="utf-8") as source:
                    for line in source:
                        if line.strip():
                            resolution = json.loads(line)
                            status = resolution.get("status", "")
                            resolution_counts[status] = resolution_counts.get(status, 0) + 1
            handle.write(json.dumps({
                "batch_id": batch_id,
                "status": verdict.get("status"),
                "row_count": verdict.get("row_count"),
                "effective_signature_id": verdict.get("effective_signature_id"),
                "reviewable_signature_ids": verdict.get("reviewable_signature_ids", []),
                "resolution_counts": resolution_counts,
            }, ensure_ascii=False, sort_keys=True) + "\n")
    return summary_path


def assemble_outputs(out_dir: str, state_dir: str, batch_order: list[str]) -> dict[str, str]:
    """Concatenate per-batch shards into the deterministic top-level outputs."""
    shards = _shard_paths(state_dir)
    output_paths: dict[str, str] = {}
    for key, filename in (("entries", ENTRIES_NAME), ("resolutions", RESOLUTIONS_NAME), ("batches", BATCHES_NAME)):
        target = os.path.join(out_dir, filename)
        with open(target, "wb") as output:
            for batch_id in batch_order:
                if key == "batches":
                    shard_path = os.path.join(shards[key], f"{batch_id}.json")
                    if os.path.isfile(shard_path):
                        with open(shard_path, "rb") as source:
                            payload = source.read()
                        output.write(payload)
                        if not payload.endswith(b"\n"):
                            output.write(b"\n")
                else:
                    shard_path = os.path.join(shards[key], f"{batch_id}.jsonl")
                    if os.path.isfile(shard_path):
                        with open(shard_path, "rb") as source:
                            shutil.copyfileobj(source, output)
        output_paths[key] = target
    return output_paths


def write_report_outputs(report: ReconcileReport, out_dir: str) -> dict[str, str]:
    """Write an in-memory :class:`ReconcileReport` to the canonical output files."""
    os.makedirs(out_dir, exist_ok=True)
    paths = {
        "entries": os.path.join(out_dir, ENTRIES_NAME),
        "resolutions": os.path.join(out_dir, RESOLUTIONS_NAME),
        "batches": os.path.join(out_dir, BATCHES_NAME),
        "report": os.path.join(out_dir, REPORT_NAME),
    }
    _write_jsonl(paths["entries"], report.entries)
    _write_jsonl(paths["resolutions"], report.resolutions)
    _write_jsonl(paths["batches"], report.batches)
    with open(paths["report"], "w", encoding="utf-8") as handle:
        json.dump(report.to_dict(), handle, ensure_ascii=False, indent=2, sort_keys=True)
    return paths


def compare_output_directories(dir_a: str, dir_b: str) -> dict[str, Any]:
    """Compare the three deterministic JSONL outputs of two runs."""
    result: dict[str, Any] = {"identical": True, "files": {}}
    for filename in (ENTRIES_NAME, RESOLUTIONS_NAME, BATCHES_NAME):
        path_a = os.path.join(dir_a, filename)
        path_b = os.path.join(dir_b, filename)
        if not os.path.isfile(path_a) or not os.path.isfile(path_b):
            result["identical"] = False
            result["files"][filename] = {"missing": True}
            continue
        with open(path_a, "rb") as handle:
            bytes_a = handle.read()
        with open(path_b, "rb") as handle:
            bytes_b = handle.read()
        same = bytes_a == bytes_b
        result["files"][filename] = {
            "identical": same,
            "bytes_a": len(bytes_a),
            "bytes_b": len(bytes_b),
            "lines_a": bytes_a.count(b"\n"),
            "lines_b": bytes_b.count(b"\n"),
        }
        if not same:
            result["identical"] = False
    return result
