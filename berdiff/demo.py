"""Generate a faithful offline scenario package exercising every contract.

The package mirrors the described task: two working BER measurement volumes
with same-labeled fields in one structural context, a manifest declaring
INTEGER/REAL/OCTET STRING paths and an unknown-extension carrier, two legal
REAL encodings of one exact value, two distinct REAL values sharing one
ordinary float rendering, coincidental numbers inside an unknown extension
that the legacy comparison wrongly expanded, overlapping/adjacent approved
queries on one slice, a late signature approving only an added scope, a
preserved old report, and a large sealed archive compared only on approved
small slices.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any

from .ber import parse_tlv_tree, tlv_path
from .sliceio import FileSource, SliceAccounting
from .slicewalk import extract_intervals

T_SEQ = 0x30
T_INT = 0x02
T_REAL = 0x09
T_OCT = 0x04
T_OCT_CONS = 0x24
T_CTX2_CONS = 0xA2


def encode_length(length: int) -> bytes:
    if length < 0x80:
        return bytes([length])
    body = length.to_bytes((length.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(body)]) + body


def tlv(tag: int, content: bytes) -> bytes:
    return bytes([tag]) + encode_length(len(content)) + content


def integer_content(value: int) -> bytes:
    if value == 0:
        return b"\x00"
    if value > 0:
        body = value.to_bytes((value.bit_length() + 7) // 8, "big")
        if body[0] & 0x80:
            body = b"\x00" + body
        return body
    length = 1
    while not (-(1 << (8 * length - 1)) <= value < (1 << (8 * length - 1))):
        length += 1
    return value.to_bytes(length, "big", signed=True)


def integer_tlv(value: int) -> bytes:
    return tlv(T_INT, integer_content(value))


def real_decimal(text: str) -> bytes:
    # First content octet 0x02 selects ISO 6093 NR2 (decimal point form).
    return tlv(T_REAL, bytes([0x02]) + text.encode("ascii"))


def real_binary_half() -> bytes:
    # Exact value 3/2: positive sign, base 2, scaling 0, 1-octet exponent -1
    # (two's complement 0xFF), unsigned mantissa 3.  First octet 0x80.
    return tlv(T_REAL, bytes([0x80, 0xFF, 0x03]))


def octet_tlv(payload: bytes, segmented: bool = False) -> bytes:
    if not segmented:
        return tlv(T_OCT, payload)
    cut = len(payload) // 2
    segments = tlv(T_OCT, payload[:cut]) + tlv(T_OCT, payload[cut:])
    return tlv(T_OCT_CONS, segments)


def extension_tlv() -> bytes:
    # Unknown extension carrier [2] constructed, containing the same numbers
    # as known fields (42 and 3/2) plus an octet string.
    children = integer_tlv(42) + real_decimal("1.5") + octet_tlv(b"same-extension-payload")
    return tlv(T_CTX2_CONS, children)


def record_volume(edition_values: dict[str, Any]) -> bytes:
    count = integer_tlv(42)
    pressure = integer_tlv(edition_values["pressure"])
    coefficient = edition_values["coefficient_encoding"]
    drift = edition_values["drift_encoding"]
    checksum = octet_tlv(b"measurement-payload-0123456789")
    segmented = octet_tlv(b"segmented-octet-payload-abcdef", segmented=edition_values.get("segmented", False))
    extension = extension_tlv()
    record = tlv(T_SEQ, count + pressure + coefficient + drift + checksum + segmented + extension)
    return tlv(T_SEQ, record)


def build_sealed_archive(target_interval_hint: dict | None = None) -> tuple[bytes, dict]:
    """Build a large archive: one target record plus many unrelated records."""
    target_metric = integer_tlv(777)
    target_record = tlv(T_SEQ, integer_tlv(9001) + target_metric)
    noise_parts = [target_record]
    for index in range(4000):
        noise = tlv(T_SEQ, integer_tlv(index % 251) + integer_tlv(1000 + index % 97))
        noise_parts.append(noise)
    archive = tlv(T_SEQ, b"".join(noise_parts))
    info = {"target_record_marker": "metric=777", "target_metric_value": 777, "unrelated_records": 4000}
    return archive, info


def _node_by_path(data: bytes, path: str):
    roots = parse_tlv_tree(data)
    from .manifest import resolve_path

    nodes = resolve_path(roots, path)
    return nodes[0] if nodes else None


def build_demo_package(root: str) -> dict:
    os.makedirs(root, exist_ok=True)
    volumes_dir = os.path.join(root, "volumes")
    approvals_dir = os.path.join(root, "approvals")
    signatures_dir = os.path.join(root, "signatures")
    legacy_dir = os.path.join(root, "legacy")
    for directory in (volumes_dir, approvals_dir, signatures_dir, legacy_dir):
        os.makedirs(directory, exist_ok=True)

    long_neighbor = "0.1000000000000000055511151231257827021181583404541015625"
    volume_a = record_volume({
        "pressure": 100,
        "coefficient_encoding": real_decimal("1.5"),
        "drift_encoding": real_decimal("0.1"),
        "segmented": False,
    })
    volume_b = record_volume({
        "pressure": 101,
        "coefficient_encoding": real_binary_half(),
        "drift_encoding": real_decimal(long_neighbor),
        "segmented": True,
    })
    archive, archive_info = build_sealed_archive()

    path_a = os.path.join(volumes_dir, "measurement-v1.ber")
    path_b = os.path.join(volumes_dir, "measurement-v2.ber")
    path_archive = os.path.join(volumes_dir, "sealed-archive.ber")
    with open(path_a, "wb") as handle:
        handle.write(volume_a)
    with open(path_b, "wb") as handle:
        handle.write(volume_b)
    with open(path_archive, "wb") as handle:
        handle.write(archive)

    record_path = "/U:16:SEQUENCE#0/U:16:SEQUENCE#0"
    field_paths = {
        "count": f"{record_path}/U:2:INTEGER#0",
        "pressure": f"{record_path}/U:2:INTEGER#1",
        "coefficient": f"{record_path}/U:9:REAL#0",
        "drift": f"{record_path}/U:9:REAL#1",
        "checksum": f"{record_path}/U:4:OCTET_STRING#0",
        "segmented": f"{record_path}/U:4:OCTET_STRING#1",
        "extension": f"{record_path}/C:2#0",
    }

    b_tree = parse_tlv_tree(volume_b)
    from .manifest import resolve_path

    def unit_range(path: str) -> list[int]:
        node = resolve_path(b_tree, path)[0]
        return list(node.unit_range)

    pressure_range = unit_range(field_paths["pressure"])
    coefficient_range = unit_range(field_paths["coefficient"])
    drift_range = unit_range(field_paths["drift"])
    segmented_range = unit_range(field_paths["segmented"])

    archive_tree = parse_tlv_tree(archive)
    archive_target_path = "/U:16:SEQUENCE#0/U:16:SEQUENCE#0/U:2:INTEGER#1"
    archive_target = resolve_path(archive_tree, archive_target_path)
    if archive_target:
        archive_slice = list(archive_target[0].unit_range)
        archive_target_info = {"path": archive_target_path, "unit_range": archive_slice}
    else:
        archive_slice = [0, 0]
        archive_target_info = {"path": archive_target_path, "unit_range": archive_slice, "missing": True}

    manifest = {
        "schema": "berdiff.structure-manifest/v1",
        "description": "Synthetic GSB1109 BER segment-diff scenario (validated fixture)",
        "volumes": {
            "A": {"edition": "working-v1", "path": "volumes/measurement-v1.ber", "role": "working"},
            "B": {"edition": "working-v2", "path": "volumes/measurement-v2.ber", "role": "working"},
            "ARCH": {"edition": "sealed-archive-r3", "path": "volumes/sealed-archive.ber", "role": "sealed-archive"},
        },
        "nodes": [
            {"id": "count", "path": field_paths["count"], "type": "INTEGER", "label": "同标签计数（两侧相同）"},
            {"id": "pressure", "path": field_paths["pressure"], "type": "INTEGER", "label": "压力读数（值变更）"},
            {"id": "coefficient", "path": field_paths["coefficient"], "type": "REAL", "label": "系数（REAL 两种合法编码同值）"},
            {"id": "drift", "path": field_paths["drift"], "type": "REAL", "label": "漂移（两个确切值普通浮点输出相同）"},
            {"id": "checksum", "path": field_paths["checksum"], "type": "OCTET STRING", "label": "净荷校验串（按原净荷相等）"},
            {"id": "segmented", "path": field_paths["segmented"], "type": "OCTET STRING", "label": "分段八位串（编码改变净荷相同）"},
            {"id": "extension", "path": field_paths["extension"], "type": "SEQUENCE", "label": "允许未知扩展的附着容器",
             "allow_unknown_extensions": True},
        ],
    }
    manifest_path = os.path.join(root, "manifest.json")
    with open(manifest_path, "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, ensure_ascii=False, indent=2)
        handle.write("\n")

    def query_doc(query_id: str, ranges: list[list[int]], note: str, signer: str = "measurement-approval-board",
                  signed_at: str = "2026-12-09T10:00:00Z", volume: str = "B", extra: dict | None = None) -> dict:
        doc = {
            "schema": "gsb1109.approved-query/v1",
            "query_id": query_id,
            "status": "approved",
            "signer": signer,
            "signed_at": signed_at,
            "note": note,
            "scope": {"volume": volume, "slices": [{"start": r[0], "end": r[1]} for r in ranges]},
        }
        if extra:
            doc.update(extra)
        return doc

    q1 = query_doc("Q-PRESSURE", [pressure_range], "批准比较 pressure 原片")
    q2 = query_doc("Q-COEFFICIENT", [coefficient_range], "批准比较 coefficient 两种 REAL 编码原片")
    # Two adjacent/overlapping approved queries both point at the same drift unit.
    q3 = query_doc("Q-DRIFT-A", [drift_range], "漂移原片批准查询 A（范围相接）")
    q4_range = [drift_range[0] + 1, drift_range[1] + 2]
    q4 = query_doc("Q-DRIFT-B", [q4_range], "漂移原片批准查询 B（与 A 相接/重叠，同指一个原片）",
                   signer="secondary-review-board", signed_at="2026-12-09T10:05:00Z")
    q_initial = {"schema": "gsb1109.approved-query-set/v1", "queries": [q1, q2, q3, q4]}
    initial_path = os.path.join(approvals_dir, "queries-initial.json")
    with open(initial_path, "w", encoding="utf-8") as handle:
        json.dump(q_initial, handle, ensure_ascii=False, indent=2)
        handle.write("\n")

    # Late signature: approves ONLY the previously unapproved segmented octet
    # unit and one small slice of the large sealed archive.
    late = {
        "schema": "gsb1109.late-signature/v1",
        "query_id": "CS-LATE-1",
        "kind": "late_signature",
        "late": True,
        "status": "approved",
        "signer": "late-scope-reviewer",
        "signed_at": "2026-12-10T01:30:00Z",
        "corrects": "Q-INITIAL-SCOPE",
        "note": "晚签仅更正本次真正批准的范围：分段八位串原片与封存卷获准小片；不回溯改写旧出件。",
        "scope": {
            "volume": "B",
            "slices": [{"start": segmented_range[0], "end": segmented_range[1]}],
        },
        "additional_scopes": [
            {"volume": "ARCH", "slices": [{"start": archive_slice[0], "end": archive_slice[1]}],
             "note": "大型封存卷仅批准的目标小片"},
        ],
    }
    late_path = os.path.join(signatures_dir, "late-signature-CS-LATE-1.json")
    with open(late_path, "w", encoding="utf-8") as handle:
        json.dump(late, handle, ensure_ascii=False, indent=2)
        handle.write("\n")

    legacy = {
        "schema": "gsb1109.legacy-comparison/v1",
        "report_id": "old-comparison-2026-12-08",
        "generated_at": "2026-12-08T22:00:00Z",
        "method": "naive recursive expansion; float REAL rendering; unknown extensions expanded as known measurements",
        "findings": [
            {"path": field_paths["count"], "label": "count", "value": 42, "classification": "known_measurement_equal"},
            {"path": field_paths["coefficient"], "label": "coefficient", "value": 1.5, "classification": "known_measurement_equal"},
            {"path": f"{field_paths['extension']}/U:2:INTEGER#0", "label": "extCount", "value": 42,
             "classification": "known_measurement_expansion", "note": "旧对照把未知扩展内数字当已知测量展开"},
            {"path": f"{field_paths['extension']}/U:9:REAL#0", "label": "extCoeff", "value": 1.5,
             "classification": "known_measurement_expansion"},
        ],
    }
    legacy_path = os.path.join(legacy_dir, "old-comparison.json")
    with open(legacy_path, "w", encoding="utf-8") as handle:
        json.dump(legacy, handle, ensure_ascii=False, indent=2)
        handle.write("\n")

    readme = """# 合成 BER 逐段差异场景（berdiff 自检夹具）

本目录由 `python -m berdiff.cli demo` 生成，用于在不接触真实封存题目录的情况下
验证四类记录、确切 REAL 判定、共指去重、晚签范围更正、旧出件保留与切片内存边界。
"""
    with open(os.path.join(root, "README.md"), "w", encoding="utf-8") as handle:
        handle.write(readme)

    # Bounded slice extraction against the large sealed archive.
    accounting = SliceAccounting()
    source = FileSource(path_archive, accounting)
    try:
        sliced_units = extract_intervals(source, [tuple(archive_slice)], accounting)
    finally:
        source.close()
    slice_audit = {
        "archive_path": path_archive,
        "archive_size": os.path.getsize(path_archive),
        "approved_slice": archive_slice,
        "target_info": archive_target_info,
        "accounting": accounting.as_dict(),
        "extracted_unit_count": len(sliced_units),
        "extracted_unit_ranges": [list(u.unit_range) for u in sliced_units],
    }
    with open(os.path.join(root, "slice-audit.json"), "w", encoding="utf-8") as handle:
        json.dump(slice_audit, handle, ensure_ascii=False, indent=2)
        handle.write("\n")

    return {
        "root": root,
        "paths": {
            "manifest": manifest_path,
            "volume_a": path_a,
            "volume_b": path_b,
            "archive": path_archive,
            "initial_queries": initial_path,
            "late_signature": late_path,
            "legacy": legacy_path,
            "slice_audit": os.path.join(root, "slice-audit.json"),
        },
        "ranges": {
            "pressure": pressure_range,
            "coefficient": coefficient_range,
            "drift": drift_range,
            "segmented": segmented_range,
            "archive_target": archive_slice,
        },
        "slice_audit": slice_audit,
    }
