"""High-level attribution pipeline: scan a SEG-Y volume, solve the receipt."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional, Union

from .model import Receipt
from .report import build_manifest, write_manifest_csv, write_manifest_json
from .segy_index import scan_volume
from .sheet import load_receipt
from .solver import solve


ReceiptLike = Union[str, Path, Receipt]


def resolve_segy_path(explicit: Optional[str], receipt: Receipt,
                      receipt_path: Optional[Path]) -> str:
    if explicit:
        return explicit
    hint = receipt.volume_hint
    if not hint:
        raise ValueError("no --segy path and the receipt has no 'volume' hint")
    hint_path = Path(hint)
    if hint_path.exists():
        return str(hint_path)
    if receipt_path is not None:
        sibling = receipt_path.parent / hint_path
        if sibling.exists():
            return str(sibling)
    return str(hint_path)


def run_attribution(segy_path: str | Path,
                    receipt: Receipt,
                    receipt_path: Optional[str | Path] = None,
                    endian: str = ">",
                    reconciliation: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Scan ``segy_path`` with Segpy headers only, solve and build manifest."""
    volume = scan_volume(segy_path, receipt=receipt, endian=endian)
    result = solve(receipt, volume)
    manifest = build_manifest(
        segy_path=str(Path(segy_path)),
        receipt_path=str(receipt_path) if receipt_path is not None else None,
        receipt=receipt,
        volume=volume,
        result=result,
        reconciliation=reconciliation,
    )
    return manifest


def attribute_from_files(segy_path: Optional[str],
                         sheet_path: str | Path,
                         endian: str = ">",
                         manifest_out: Optional[str | Path] = None,
                         csv_out: Optional[str | Path] = None,
                         reconciliation: Optional[dict[str, Any]] = None
                         ) -> tuple[dict[str, Any], Receipt, str]:
    """Load a receipt file, resolve the volume and (optionally) write outputs."""
    sheet_path = Path(sheet_path)
    receipt = load_receipt(sheet_path)
    resolved_segy = resolve_segy_path(segy_path, receipt, sheet_path)
    manifest = run_attribution(resolved_segy, receipt, receipt_path=sheet_path,
                               endian=endian, reconciliation=reconciliation)
    if manifest_out is not None:
        write_manifest_json(manifest, manifest_out)
    if csv_out is not None:
        write_manifest_csv(manifest, csv_out)
    return manifest, receipt, resolved_segy
