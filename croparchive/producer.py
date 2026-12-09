"""Build the release bundle: real lossless crops + real EXIF + provenance."""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from .exif_ops import write_orientation
from .geometry import Rect
from .jpeg_codec import JpegCodecError, lossless_crop_jpeg
from .manifest import AuditManifest, HistoricalArtifact, sha256_file
from .planner import Plan, build_historical_sigs, plan
from .verify import (
    CheckResult,
    detect_existing_defects,
    hash_bytes,
    verify_emitted_jpeg,
    verify_rect_against_source,
    verify_source,
)

SCHEMA_DELIVERY = "gsb-crop-delivery/v1"


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def safe_filename(sig: Dict[str, Any]) -> str:
    r = sig["rect"]
    return (f"crop_{sig['source_id']}_"
            f"x{r[0]}-y{r[1]}-w{r[2]}-h{r[3]}_o{sig['orientation']}.jpg")


@dataclass
class BuildResult:
    out_dir: str
    plan: Plan
    delivery: Dict[str, Any]
    ok: bool
    emitted_files: List[str] = field(default_factory=list)


def _write_json(path: str, obj: Any) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=2, sort_keys=False)
        fh.write("\n")


def build_bundle(manifest: AuditManifest, out_dir: str,
                 copy_historical: bool = False) -> BuildResult:
    os.makedirs(os.path.join(out_dir, "jpegs"), exist_ok=True)
    os.makedirs(os.path.join(out_dir, "historical"), exist_ok=True)

    # 1. Verify every declared source photo (existence + signed hash + frame).
    source_checks: Dict[str, List[Dict[str, Any]]] = {}
    for sid, src in manifest.sources.items():
        source_checks[sid] = [c.to_dict() for c in verify_source(manifest, src)]

    # 2. Verify historical catalog files; only verified ones get zero-cost reuse.
    verified_hist_paths: set[str] = set()
    hist_checks: List[Dict[str, Any]] = []
    for art in manifest.historical:
        resolved = manifest.resolve(art.path)
        rec: Dict[str, Any] = {"id": art.id, "path": art.path, "resolved": resolved}
        if not os.path.isfile(resolved):
            rec["ok"] = False
            rec["detail"] = "historical artifact missing"
        else:
            actual = sha256_file(resolved)
            rec["sha256"] = actual
            if art.sha256 and actual.lower() != str(art.sha256).lower():
                rec["ok"] = False
                rec["detail"] = "historical hash mismatch"
            else:
                rec["ok"] = True
                verified_hist_paths.add(art.path)
                if art.sha256 is None:
                    art.sha256 = actual
        hist_checks.append(rec)

    historical_sigs = build_historical_sigs(manifest, verified_paths=verified_hist_paths)

    # 3. Detect the seeded reversed-corner defect in the ready-made archive.
    defects = detect_existing_defects(manifest)

    # 4. Plan the minimum-file sharing cover.
    p = plan(manifest, historical_sigs=historical_sigs)

    # 5. Materialize every chosen NEW signature as a real verified JPEG.
    new_records: List[Dict[str, Any]] = []
    emitted: List[str] = []
    verify_records: List[Dict[str, Any]] = []
    sig_by_id = p.signatures

    layouts_by_sig: Dict[str, List[str]] = {}
    for a in p.assignments:
        layouts_by_sig.setdefault(a.sig_id, []).append(a.layout_id)

    for sid in p.new_sig_ids:
        sig = sig_by_id[sid]
        source = manifest.sources.get(sig.source_id)
        if source is None:
            raise RuntimeError(f"signature {sid} references unknown source {sig.source_id}")
        source_path = manifest.resolve(source.path)
        source_bytes = open(source_path, "rb").read()

        rect_checks = verify_rect_against_source(manifest, sig.source_id, sig.rect)
        if not all(c.ok for c in rect_checks):
            raise RuntimeError("; ".join(c.detail for c in rect_checks if not c.ok))

        crop_bytes = lossless_crop_jpeg(
            source_bytes, sig.rect.x, sig.rect.y, sig.rect.w, sig.rect.h)
        final_bytes = write_orientation(crop_bytes, sig.orientation)

        fname = safe_filename({
            "source_id": sig.source_id,
            "rect": sig.rect.as_list(),
            "orientation": sig.orientation})
        rel_path = os.path.join("jpegs", fname)
        abs_path = os.path.join(out_dir, rel_path)
        with open(abs_path, "wb") as fh:
            fh.write(final_bytes)
        emitted.append(abs_path)

        checks = verify_emitted_jpeg(
            manifest, sig.source_id, sig.rect, sig.orientation,
            sig.corner_sequence, final_bytes, source_bytes)
        check_dicts = [c.to_dict() for c in checks]
        verify_records.append({"file": rel_path, "checks": check_dicts,
                               "all_ok": all(c.ok for c in checks)})

        new_records.append({
            "file": rel_path,
            "abs_path": abs_path,
            "sha256": hash_bytes(final_bytes),
            "bytes": len(final_bytes),
            "source_id": sig.source_id,
            "source_path": source.path,
            "source_resolved": source_path,
            "source_sha256": source.sha256 or hash_bytes(source_bytes),
            "rect": sig.rect.as_list(),
            "orientation": sig.orientation,
            "corner_sequence": list(sig.corner_sequence),
            "layouts": layouts_by_sig.get(sid, []),
            "sharing_group_size": len(layouts_by_sig.get(sid, [])),
            "engine": "croparchive.jpeg_codec.lossless_crop_jpeg + piexif Orientation",
            "verification_all_ok": all(c.ok for c in checks),
        })

    # 6. Record historical reuse (optionally copy bytes into the bundle).
    hist_records: List[Dict[str, Any]] = []
    for sid in p.historical_sig_ids:
        sig = sig_by_id[sid]
        art = next((h for h in manifest.historical if h.id == sig.historical_id), None)
        rec = {
            "historical_id": sig.historical_id,
            "ref": art.path if art else sig.historical_path,
            "resolved_path": manifest.resolve(art.path) if art else sig.historical_path,
            "sha256": sig.sha256 or (sha256_file(manifest.resolve(art.path)) if art and os.path.isfile(manifest.resolve(art.path)) else None),
            "source_id": sig.source_id,
            "rect": sig.rect.as_list(),
            "orientation": sig.orientation,
            "corner_sequence": list(sig.corner_sequence),
            "layouts": layouts_by_sig.get(sid, []),
            "counts_quota": False,
        }
        if copy_historical and art and os.path.isfile(rec["resolved_path"]):
            dst = os.path.join(out_dir, "historical", os.path.basename(art.path))
            shutil.copy2(rec["resolved_path"], dst)
            rec["bundle_copy"] = os.path.join("historical", os.path.basename(art.path))
        hist_records.append(rec)

    # 7. Provenance per layout.
    provenance: List[Dict[str, Any]] = []
    for a in p.assignments:
        sig = sig_by_id[a.sig_id]
        layout = next((l for l in manifest.layouts if l.id == a.layout_id), None)
        if a.emits_new_file:
            rec = next(r for r in new_records
                       if r["source_id"] == a.source_id
                       and r["rect"] == a.rect
                       and r["orientation"] == a.orientation)
            artifact_ref = {"kind": "new_jpeg", "file": rec["file"],
                            "sha256": rec["sha256"]}
        else:
            rec = next(r for r in hist_records if r["historical_id"] == a.reused_historical)
            artifact_ref = {"kind": "historical_volume", "historical_id": rec["historical_id"],
                            "ref": rec["ref"], "resolved_path": rec["resolved_path"],
                            "sha256": rec["sha256"]}
        provenance.append({
            "layout_id": a.layout_id,
            "book": layout.book if layout else None,
            "page": layout.page if layout else None,
            "title": layout.title if layout else None,
            "source_id": a.source_id,
            "source_sha256": manifest.sources[a.source_id].sha256
                if a.source_id in manifest.sources else None,
            "crop_rect_original_pixels": a.rect,
            "exif_orientation": a.orientation,
            "displayed_corner_sequence": a.corner_sequence,
            "artifact": artifact_ref,
            "quota_counted": a.emits_new_file,
        })

    all_emit_ok = all(r["verification_all_ok"] for r in new_records)
    hard_infeasible = [c for c in p.conflicts if c.kind == "infeasible_layout"]
    ok = p.quota_ok and not hard_infeasible and all_emit_ok

    delivery = {
        "schema": SCHEMA_DELIVERY,
        "generated_at": _utc_now(),
        "audit_manifest": manifest.path,
        "coordinate_space": manifest.coordinate_space,
        "quota_new_jpegs": manifest.quota,
        "release_ok": ok,
        "counts": {
            "layouts": len(manifest.layouts),
            "new_jpegs": len(new_records),
            "historical_reused": len(hist_records),
            "minimum_new_required": p.min_new_count,
        },
        "plan": p.to_dict(),
        "source_checks": source_checks,
        "historical_checks": hist_checks,
        "existing_archive_defects": defects,
        "new_jpegs": new_records,
        "historical_reused": hist_records,
        "verification": verify_records,
        "conflicts": [c.__dict__ for c in p.conflicts],
        "provenance": provenance,
    }

    _write_json(os.path.join(out_dir, "delivery_manifest.json"), delivery)
    _write_json(os.path.join(out_dir, "provenance.json"),
                {"schema": SCHEMA_DELIVERY, "generated_at": _utc_now(),
                 "provenance": provenance})
    _write_json(os.path.join(out_dir, "conflicts.json"),
                 {"quota": manifest.quota, "minimum_new": p.min_new_count,
                  "quota_ok": p.quota_ok, "conflicts": [c.__dict__ for c in p.conflicts]})
    _write_json(os.path.join(out_dir, "verify_report.json"),
                {"generated_at": _utc_now(), "all_emitted_checks_ok": all_emit_ok,
                 "files": verify_records,
                 "source_checks": source_checks,
                 "existing_archive_defects": defects})
    _write_report_md(os.path.join(out_dir, "report.md"), manifest, p, delivery)

    return BuildResult(out_dir=out_dir, plan=p, delivery=delivery, ok=ok,
                       emitted_files=emitted)


def _write_report_md(path: str, manifest: AuditManifest, plan: Plan,
                      delivery: Dict[str, Any]) -> None:
    lines: List[str] = []
    add = lines.append
    add("# 裁片归档交付报告")
    add("")
    add(f"- 生成时间（UTC）：{delivery['generated_at']}")
    add(f"- 审核单：`{manifest.path}`")
    add(f"- 坐标空间：{manifest.coordinate_space}（原 JPEG 存储像素网格）")
    add(f"- 版面数：{delivery['counts']['layouts']}")
    add(f"- 本期新发行实际 JPEG：**{delivery['counts']['new_jpegs']}** "
        f"（理论最少 {delivery['counts']['minimum_new_required']}）")
    add(f"- 复用历史卷（不占额度）：{delivery['counts']['historical_reused']}")
    add(f"- 数量限额：{manifest.quota if manifest.quota is not None else '未设'}；"
        f"限额判定：{'通过' if plan.quota_ok else '**不足**'}")
    add(f"- 交付校验：{'全部通过' if delivery['release_ok'] else '存在未通过项，见 conflicts/verify_report'}")
    add("")

    add("## 共享分组（同一物理档服务的版面）")
    add("")
    for sid, lids in plan.sharing_groups.items():
        sig = plan.signatures.get(sid)
        if sig is None:
            continue
        kind = "历史卷复用" if sig.cost == 0 else "新 JPEG"
        add(f"- `{safe_filename({'source_id': sig.source_id, 'rect': sig.rect.as_list(), 'orientation': sig.orientation})}`"
            f" [{kind}] 源照 `{sig.source_id}` 区域 `{sig.rect.as_list()}` "
            f"EXIF={sig.orientation} 角序 `{list(sig.corner_sequence)}` "
            f"→ 版面 {', '.join(lids)}")
    add("")

    add("## 每个版面的出处")
    add("")
    add("| 版面 | 册/页 | 源照 | 原像素区域 | EXIF | 显示角序 | 归档文件 | 占额度 |")
    add("|---|---|---|---|---|---|---|---|")
    for prov in delivery["provenance"]:
        art = prov["artifact"]
        ref = art.get("file") or art.get("ref") or art.get("historical_id", "")
        add(f"| {prov['layout_id']} | {prov['book'] or ''}/{prov['page'] or ''} | "
            f"{prov['source_id']} | {prov['crop_rect_original_pixels']} | "
            f"{prov['exif_orientation']} | {prov['displayed_corner_sequence']} | "
            f"`{ref}` | {'是' if prov['quota_counted'] else '否（历史）'} |")
    add("")

    defects = delivery.get("existing_archive_defects", [])
    real_defects = [d for d in defects if d.get("defects")]
    add("## 现成档核对（含角次序反转检出）")
    add("")
    if not real_defects:
        add("- 未发现现成档缺陷。")
    for d in real_defects:
        add(f"- `{d['path']}`：")
        for defect in d["defects"]:
            add(f"  - [{defect.get('check')}] {'OK' if defect.get('ok') else '缺陷'}：{defect.get('detail', '')}")
    add("")

    add("## 限额与相冲许可")
    add("")
    conflicts = delivery.get("conflicts", [])
    if not conflicts:
        add("- 无冲突：所有版面可在额度内共同满足。")
    for c in conflicts:
        add(f"- **[{c['kind']}]** {c['message']}")
        if c.get("details", {}).get("non_shareable_pairs"):
            for pair in c["details"]["non_shareable_pairs"]:
                add(f"  - 不可共用：{pair[0]} ↔ {pair[1]}")
    add("")

    add("## 真实性校验")
    add("")
    add("- 每个新 JPEG 均重开核验：真实 EXIF Orientation（piexif 与 Pillow 双读）、"
        "SOF 像素尺寸等于原像素范围、DCT 系数与源照对应 MCU 块逐一相等（无损裁片）、"
        "Pillow 解码区域像素比对、角序重算一致、源照签名哈希不变。")
    add("- 源照压缩字节全程只读不改；后到签票仅影响其关联版面，已发行整照与目录保留可查。")
    add("")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))


def catalog_from_delivery(delivery_path: str, bundle_dir: str) -> List[HistoricalArtifact]:
    """Turn a previous release's delivery manifest into reusable catalog entries."""
    with open(delivery_path, "r", encoding="utf-8") as fh:
        delivery = json.load(fh)
    entries: List[HistoricalArtifact] = []
    for rec in delivery.get("new_jpegs", []):
        entries.append(HistoricalArtifact(
            id=os.path.basename(rec["file"]),
            path=os.path.join(bundle_dir, rec["file"]),
            source_id=rec["source_id"],
            rect=Rect(*rec["rect"]),
            orientation=rec["orientation"],
            layouts_served=tuple(rec.get("layouts", [])),
            sha256=rec["sha256"]))
    return entries
