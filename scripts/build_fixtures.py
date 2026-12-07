#!/usr/bin/env python3
"""Generate the plain-data fixtures for GSB1109-PERSONAL-62277.

Produces:
  data/long_archive/receipts.jsonl     -- all old receipt rows (byte ranges registered)
  data/long_archive/points.jsonl        -- all per-device microsecond sheets (ranges)
  data/long_archive/old_receipts.bson   -- alpha receipts written with the vendored bson codec
  data/long_archive/index.json          -- business-key/shift range registry
  data/cases/small_shift.json           -- standalone alpha CaseBundle
  data/cases/single_device.json         -- standalone gamma CaseBundle
  data/evidence/*.json                  -- example ticket files

Only ordinary mappings/scalars and timezone-aware dates are persisted; the
BSON file is the legacy archive format whose date column is UTCdatetime.
"""
from __future__ import annotations

import json
import sys
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import bson  # noqa: E402
from reconcile.model import CaseBundle, Device, Point, Receipt  # noqa: E402
from reconcile.scenario import (  # noqa: E402
    ALPHA_DEVICES,
    ALPHA_RECEIPTS,
    ALPHA_SHIFT,
    BASE_ISO,
    BETA_DEVICES,
    BETA_RECEIPTS,
    BETA_SHIFT,
    DATA_DIR,
    E1_ATTRIBUTION,
    GAMMA_DEVICES,
    GAMMA_MIXED_GAP,
    GAMMA_RECEIPTS,
    GAMMA_SHIFT,
    GAMMA_VALID_GAP,
    OTHER_KEY,
    T1_RECEIPT_GAP,
    T2_POINT_GAP,
    TASK_KEY,
)
from reconcile.timebase import UNIX_EPOCH  # noqa: E402


def write_jsonl_ranges(path: Path, records: list[dict]) -> list[dict]:
    path.parent.mkdir(parents=True, exist_ok=True)
    ranges = []
    offset = 0
    with path.open("wb") as handle:
        for record in records:
            line = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            handle.write(line)
            ranges.append({"offset": offset, "length": len(line)})
            offset += len(line)
    return ranges


def receipt_record(key: str, shift: str, item: dict) -> dict:
    archived = UNIX_EPOCH + timedelta(milliseconds=int(item["bson_ms"]))
    return {
        "business_key": key,
        "shift_id": shift,
        "rid": item["rid"],
        "order": item["order"],
        "bson_ms": item["bson_ms"],
        "archived_at_iso": archived.isoformat(),
        "source": "fixture:receipts.jsonl",
    }


def point_record(key: str, shift: str, device: dict, point_tuple: tuple) -> dict:
    pid, raw_us, seq, label = point_tuple
    return {
        "business_key": key,
        "shift_id": shift,
        "device": device["did"],
        "device_label": device["label"],
        "pid": pid,
        "raw_us": raw_us,
        "seq": seq,
        "label": label,
    }


def build_scope(key: str, shift: str, receipts: list[dict], devices: list[dict],
                receipt_records: list[dict], point_records: list[dict],
                receipt_index_entries: list[dict], point_index_entries: list[dict],
                bson_blob_writer=None) -> dict:
    # Records are appended to the global JSONL stores; byte ranges are filled
    # in after all scopes are written.
    for item in receipts:
        receipt_records.append(receipt_record(key, shift, item))
    for device in devices:
        for point_tuple in device["points"]:
            point_records.append(point_record(key, shift, device, point_tuple))

    receipt_entries = [
        {"file": "receipts", "rid": item["rid"], "order": item["order"]}
        for item in receipts
    ]
    point_entries = [
        {"file": "points", "device": device["did"], "pid": pt[0], "seq": pt[2]}
        for device in devices for pt in device["points"]
    ]
    receipt_index_entries.extend((key, shift, entry) for entry in receipt_entries)
    point_index_entries.extend((key, shift, entry) for entry in point_entries)

    spec = {
        "base_iso": BASE_ISO,
        "devices": [{"did": d["did"], "label": d["label"], "permits": list(d["permits"])}
                    for d in devices],
        "receipt_ranges": [],
        "point_ranges": [],
    }
    if bson_blob_writer is not None:
        spec["bson_file"] = "bson"
        spec["bson_ranges"] = bson_blob_writer(key, shift, receipts)
    return spec


def main() -> int:
    archive_dir = DATA_DIR / "long_archive"
    archive_dir.mkdir(parents=True, exist_ok=True)
    cases_dir = DATA_DIR / "cases"
    evidence_dir = DATA_DIR / "evidence"
    cases_dir.mkdir(parents=True, exist_ok=True)
    evidence_dir.mkdir(parents=True, exist_ok=True)

    receipt_records: list[dict] = []
    point_records: list[dict] = []
    receipt_index: list[tuple[str, str, dict]] = []
    point_index: list[tuple[str, str, dict]] = []

    bson_path = archive_dir / "old_receipts.bson"
    bson_ranges_by_scope: dict[tuple[str, str], list[dict]] = {}
    bson_offset = 0
    bson_handle = bson_path.open("wb")

    def write_bson(key: str, shift: str, receipts: list[dict]) -> list[dict]:
        nonlocal bson_offset
        ranges = []
        for item in receipts:
            archived = UNIX_EPOCH + timedelta(milliseconds=int(item["bson_ms"]))
            doc = {
                "business_key": key,
                "shift_id": shift,
                "receipt_no": item["rid"],
                "seq": item["order"],
                "archived_at": archived,
            }
            blob = bson.dumps(doc)
            bson_handle.write(blob)
            ranges.append({"file": "bson", "rid": item["rid"],
                           "offset": bson_offset, "length": len(blob)})
            bson_offset += len(blob)
        bson_ranges_by_scope[(key, shift)] = ranges
        return ranges

    alpha_spec = build_scope(
        TASK_KEY, ALPHA_SHIFT, ALPHA_RECEIPTS, ALPHA_DEVICES,
        receipt_records, point_records, receipt_index, point_index,
        bson_blob_writer=write_bson)
    gamma_spec = build_scope(
        TASK_KEY, GAMMA_SHIFT, GAMMA_RECEIPTS, GAMMA_DEVICES,
        receipt_records, point_records, receipt_index, point_index)
    beta_spec = build_scope(
        OTHER_KEY, BETA_SHIFT, BETA_RECEIPTS, BETA_DEVICES,
        receipt_records, point_records, receipt_index, point_index)
    bson_handle.close()

    # Write global JSONL files and fill in byte ranges.
    receipt_ranges = write_jsonl_ranges(archive_dir / "receipts.jsonl", receipt_records)
    point_ranges = write_jsonl_ranges(archive_dir / "points.jsonl", point_records)
    assert len(receipt_ranges) == len(receipt_index)
    assert len(point_ranges) == len(point_index)

    def attach(index_entries, ranges, spec_key):
        for (key, shift, entry), rng in zip(index_entries, ranges):
            entry.update({"offset": rng["offset"], "length": rng["length"]})
            specs = {
                (TASK_KEY, ALPHA_SHIFT): alpha_spec,
                (TASK_KEY, GAMMA_SHIFT): gamma_spec,
                (OTHER_KEY, BETA_SHIFT): beta_spec,
            }
            spec = specs[(key, shift)]
            bucket = "receipt_ranges" if spec_key == "receipt" else "point_ranges"
            spec[bucket].append(entry)

    attach(receipt_index, receipt_ranges, "receipt")
    attach(point_index, point_ranges, "point")
    for spec in (alpha_spec,):
        spec["bson_ranges"] = bson_ranges_by_scope[(TASK_KEY, ALPHA_SHIFT)]

    index = {
        "format": "gsb-reconcile-long-archive/1",
        "description": "Range-registered legacy receipt and microsecond-sheet archive "
                       "for GSB1109-PERSONAL-62277. Each scope is reconciled independently.",
        "files": {
            "receipts": "receipts.jsonl",
            "points": "points.jsonl",
            "bson": "old_receipts.bson",
        },
        "keys": {
            TASK_KEY: {
                "shifts": {
                    ALPHA_SHIFT: alpha_spec,
                    GAMMA_SHIFT: gamma_spec,
                }
            },
            OTHER_KEY: {
                "shifts": {
                    BETA_SHIFT: beta_spec,
                }
            },
        },
    }
    (archive_dir / "index.json").write_text(
        json.dumps(index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Standalone case files (plain mappings only).
    def bundle_plain(key, shift, receipts, devices):
        return CaseBundle(
            business_key=key, shift_id=shift, base_iso=BASE_ISO,
            source="data/cases",
            receipts=tuple(Receipt(
                rid=r["rid"], order=r["order"], bson_ms=r["bson_ms"],
                business_key=key, shift_id=shift) for r in receipts),
            devices=tuple(Device(
                did=d["did"], label=d["label"],
                permits=tuple(d["permits"]),
                points=tuple(Point(pid=p[0], raw_us=p[1], seq=p[2], label=p[3])
                             for p in d["points"])) for d in devices),
        ).to_plain()

    (cases_dir / "small_shift.json").write_text(
        json.dumps(bundle_plain(TASK_KEY, ALPHA_SHIFT, ALPHA_RECEIPTS, ALPHA_DEVICES),
                   ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (cases_dir / "single_device.json").write_text(
        json.dumps(bundle_plain(TASK_KEY, GAMMA_SHIFT, GAMMA_RECEIPTS, GAMMA_DEVICES),
                   ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    evidence_files = {
        "e1_attribution.json": [E1_ATTRIBUTION],
        "t1_receipt_gap.json": [T1_RECEIPT_GAP],
        "t2_point_gap.json": [T2_POINT_GAP],
        "t1_t2.json": [T1_RECEIPT_GAP, T2_POINT_GAP],
        "e1_plus_contradiction.json": [E1_ATTRIBUTION, {
            "tid": "X1", "kind": "receipt_interval", "frm": "R2", "to": "R3",
            "delta_us": 0}],
        "gamma_valid_gap.json": [GAMMA_VALID_GAP],
        "gamma_mixed_gap.json": [GAMMA_MIXED_GAP],
        "sequence_book.json": {"format": "gsb-reconcile-evidence/1", "tickets": [
            E1_ATTRIBUTION, T1_RECEIPT_GAP, T2_POINT_GAP]},
    }
    for name, payload in evidence_files.items():
        (evidence_dir / name).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    readme = archive_dir / "README.md"
    readme.write_text(
        "# 长档夹具（range-registered long archive）\n\n"
        "- `receipts.jsonl`：各业务键/班次的旧收件行，`index.json` 用字节范围登记。\n"
        "- `points.jsonl`：按设备留存的原始微秒测点单，同样按范围登记。\n"
        "- `old_receipts.bson`：alpha 班四件旧收件，用本仓库 `bson` 库写成 BSON "
        "UTCdatetime（毫秒列 0/1/1/2），可直接用 `reconcile archive-run --bson-receipts` 读取。\n"
        "- `index.json`：`业务键 -> 班次 -> 范围/设备/校时许可` 登记表；互不关连的范围分别对账。\n",
        encoding="utf-8")

    print(f"fixtures written under {DATA_DIR}")
    print(f"  archive scopes: {list(index['keys'][TASK_KEY]['shifts'])} + {OTHER_KEY}/{BETA_SHIFT}")
    print(f"  bson bytes: {bson_path.stat().st_size}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
