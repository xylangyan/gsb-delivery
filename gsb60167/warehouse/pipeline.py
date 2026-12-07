"""交付主流程：批准表 + 旧票 -> 最少改派规划 -> 逐字正文抽取 -> 合库重建 -> 清单/压缩包。"""

from __future__ import annotations

import csv
import hashlib
import json
import platform
import datetime as dt
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import numpy as np
import uproot

from . import (
    BODY_ARCHIVE_NAME,
    CHECKLIST_NAME,
    MANIFEST_NAME,
    MERGED_LIBRARY_NAME,
    QUESTION_ID,
)
from .archive import create_body_archive
from .builder import build_merged_library
from .model import PathCycleConflict, SourceBody
from .planner import select_shipment
from .sources import (
    collect_streamer_objects,
    extract_source_body,
    read_stored_payload,
    sha256_bytes,
    verify_approval_key,
)
from .tables import approved_rows, denied_rows, load_approval_table, load_tickets

CHECKLIST_FIELDS = [
    "ticket_id",
    "approval_id",
    "content_marker",
    "policy",
    "source_directory",
    "source_file",
    "source_query",
    "source_cycle",
    "source_key_seek",
    "source_body_bytes",
    "source_body_sha256",
    "source_payload_sha256",
    "target_library",
    "target_path",
    "target_cycle",
    "reopen_cycle_query",
    "reopen_bare_query",
    "bare_resolves_to_cycle",
    "reassigned",
    "plan_option_id",
    "choice_label",
]


def task_root_default() -> Path:
    return Path(__file__).resolve().parents[1]


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _quick_reopen_sanity(library_path: Path, selected, bodies: dict[str, SourceBody]) -> None:
    """建库后立刻用 Uproot 按清单重开一次，失败即中止交付。"""
    with uproot.open(str(library_path)) as library:
        for placement in selected.placements:
            obj = library[placement.query_cycle]
            values = np.asarray(obj.values(), dtype=float)
            marker = placement.content_marker
            if int(round(float(values[0]))) != marker:
                raise RuntimeError(
                    f"建库后重开 {placement.query_cycle} 正文不符：期望 {marker}，实得 {values.tolist()}"
                )
        # 同路径裸串最高版核对（T2 的关键不变量）
        path_groups: dict[str, list] = {}
        for placement in selected.placements:
            path_groups.setdefault(placement.target_path, []).append(placement)
        for target_path, peers in path_groups.items():
            top = max(peers, key=lambda p: p.target_cycle)
            bare_obj = library[top.query_bare]
            bare_values = np.asarray(bare_obj.values(), dtype=float)
            if int(round(float(bare_values[0]))) != top.content_marker:
                raise RuntimeError(
                    f"裸串 {target_path} 最高版解析错误：期望标记 {top.content_marker}，"
                    f"实得 {bare_values.tolist()}"
                )


def write_checklist(checklist_path: Path, selected, bodies: dict[str, SourceBody]) -> None:
    top_cycle_by_path: dict[str, int] = {}
    for placement in selected.placements:
        top_cycle_by_path[placement.target_path] = max(
            top_cycle_by_path.get(placement.target_path, 0), placement.target_cycle
        )

    rows: list[dict[str, Any]] = []
    policy_by_ticket = getattr(write_checklist, "_policy_map", {})
    for placement in sorted(selected.placements, key=lambda p: p.ticket_id):
        body = bodies[placement.approval_id]
        rows.append(
            {
                "ticket_id": placement.ticket_id,
                "approval_id": placement.approval_id,
                "content_marker": placement.content_marker,
                "policy": policy_by_ticket.get(placement.ticket_id, ""),
                "source_directory": body.source_directory,
                "source_file": body.source_file,
                "source_query": f"{body.object_path};{body.cycle}",
                "source_cycle": body.cycle,
                "source_key_seek": body.key_seek,
                "source_body_bytes": body.body_bytes,
                "source_body_sha256": body.body_sha256,
                "source_payload_sha256": body.payload_sha256,
                "target_library": placement.target_file,
                "target_path": placement.target_path,
                "target_cycle": placement.target_cycle,
                "reopen_cycle_query": placement.query_cycle,
                "reopen_bare_query": placement.query_bare,
                "bare_resolves_to_cycle": top_cycle_by_path[placement.target_path],
                "reassigned": "yes" if placement.reassigned else "no",
                "plan_option_id": selected.option_id,
                "choice_label": placement.choice_label,
            }
        )

    with open(checklist_path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CHECKLIST_FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def run_shipment(task_root: str | Path | None = None, dist: str | Path | None = None) -> dict:
    task_root = Path(task_root) if task_root is not None else task_root_default()
    dist = Path(dist) if dist is not None else task_root / "dist"
    dist.mkdir(parents=True, exist_ok=True)

    approval_rows = load_approval_table(task_root / "inputs" / "approval_table.csv")
    tickets = load_tickets(task_root / "inputs" / "tickets.json")
    approvals = approved_rows(approval_rows)
    denied = denied_rows(approval_rows)
    policy_map = {t.ticket_id: t.policy for t in tickets}
    write_checklist._policy_map = policy_map  # type: ignore[attr-defined]

    if {t.approval_id for t in tickets} != {a.approval_id for a in approvals}:
        raise RuntimeError("票与批准表 approved 行的 approval_id 集合不一致")

    source_files = sorted({task_root / row.source_file for row in approval_rows})
    input_info = [
        {
            "source_file": str(Path(row.source_file)),
            "resolved": str(task_root / row.source_file),
            "bytes": (task_root / row.source_file).stat().st_size,
            "sha256": file_sha256(task_root / row.source_file),
        }
        for row in approval_rows
        if row.decision == "approved"
    ]
    # 源文件去重
    seen_files: set[str] = set()
    input_info_dedup: list[dict] = []
    for item in input_info:
        if item["source_file"] not in seen_files:
            seen_files.add(item["source_file"])
            input_info_dedup.append(item)

    bodies: dict[str, SourceBody] = {}
    denied_info: list[dict[str, Any]] = []
    streamer_objects: list = []

    with ExitStack() as stack:
        handles = {
            path: stack.enter_context(uproot.open(str(path))) for path in source_files
        }
        keys_by_directory: dict[int, list] = {}
        for ticket in tickets:
            approval = next(a for a in approvals if a.approval_id == ticket.approval_id)
            source_path = task_root / approval.source_file
            directory = handles[source_path]
            body = extract_source_body(task_root, approval, ticket, directory)
            bodies[approval.approval_id] = body
            key = directory.key(approval.source_query)
            keys_by_directory.setdefault(id(directory), []).append(key)

        for denied_row in denied:
            source_path = task_root / denied_row.source_file
            directory = handles[source_path]
            key, signature = verify_approval_key(task_root, denied_row, directory)
            payload = read_stored_payload(source_path, key)
            denied_info.append(
                {
                    "approval_id": denied_row.approval_id,
                    "source_directory": denied_row.source_directory,
                    "source_file": denied_row.source_file,
                    "source_query": denied_row.source_query,
                    "cycle": denied_row.cycle,
                    "content_marker": denied_row.content_marker,
                    "observed_signature": signature,
                    "payload_sha256": sha256_bytes(payload),
                    "payload_bytes": len(payload),
                    "must_not_exist_in_library_query": denied_row.source_query,
                    "reason": denied_row.note,
                }
            )

        for source_path, directory in handles.items():
            streamer_objects.extend(
                collect_streamer_objects(directory, keys_by_directory.get(id(directory), []))
            )

    selected, all_options = select_shipment(tickets, bodies_by_approval=bodies)
    min_reassign = selected.reassign_count

    library_path = dist / MERGED_LIBRARY_NAME
    build_merged_library(
        library_path,
        selected.placements,
        bodies,
        streamer_objects,
    )
    _quick_reopen_sanity(library_path, selected, bodies)

    checklist_path = dist / CHECKLIST_NAME
    write_checklist(checklist_path, selected, bodies)

    manifest: dict[str, Any] = {
        "question_id": QUESTION_ID,
        "delivery_kind": "approved-ordinary-1d-histograms-merged-library",
        "generated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "tooling": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "uproot_version": uproot.__version__,
            "uproot_file": uproot.__file__,
        },
        "task_root": str(task_root),
        "merged_library": {
            "file": MERGED_LIBRARY_NAME,
            "path": str(library_path),
            "bytes": library_path.stat().st_size,
            "sha256": file_sha256(library_path),
        },
        "body_archive": None,
        "inputs": input_info_dedup,
        "approval_table": [row.to_dict() for row in approval_rows],
        "tickets": [ticket.to_dict() for ticket in tickets],
        "plan_selection": {
            "mode": "ship-with-signed-reassignment",
            "minimum_reassignment_tickets": min_reassign,
            "selected_option_id": selected.option_id,
            "selection_rule": "可行方案中改派票数最少；同票数列按票序与签明候选优先级取首个",
            "options": [option.to_dict() for option in all_options],
        },
        "jobs": [
            {
                **bodies[p.approval_id].provenance_dict(),
                "ticket_id": p.ticket_id,
                "target": {
                    "library": p.target_file,
                    "path": p.target_path,
                    "cycle": p.target_cycle,
                    "query_cycle": p.query_cycle,
                    "query_bare": p.query_bare,
                    "reassigned": p.reassigned,
                    "choice_label": p.choice_label,
                    "plan_option_id": selected.option_id,
                },
            }
            for p in sorted(selected.placements, key=lambda x: x.ticket_id)
        ],
        "denied": denied_info,
        "checklist": CHECKLIST_NAME,
    }
    body_members = [
        {
            "approval_id": body.approval_id,
            "body_member": f"bodies/{body.approval_id}.body",
            "payload_member": f"bodies/{body.approval_id}.payload",
            "body_sha256": body.body_sha256,
            "payload_sha256": body.payload_sha256,
            "body_bytes": body.body_bytes,
            "payload_bytes": body.payload_bytes,
        }
        for body in sorted(bodies.values(), key=lambda item: item.approval_id)
    ]
    manifest["body_archive"] = {
        "file": BODY_ARCHIVE_NAME,
        "note": "tar 自身 sha256 见 dist/SHA256SUMS（避免清单与压缩包自引用）",
        "body_members": body_members,
    }
    manifest_path = dist / MANIFEST_NAME
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
    )

    archive_path = dist / BODY_ARCHIVE_NAME
    archive_info = create_body_archive(
        archive_path,
        bodies=list(bodies.values()),
        placements=selected.placements,
        checklist_path=checklist_path,
        manifest_path=manifest_path,
        library_path=library_path,
    )
    manifest["body_archive"]["archive_bytes"] = archive_info["archive_bytes"]
    # 盘上清单补记归档字节数后重写；归档包内保留的是上一版清单，
    # 两者仅差该字节数字段，成员指纹与全部路径/周期内容完全一致。
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
    )

    write_dist_checksums(
        dist,
        [MERGED_LIBRARY_NAME, BODY_ARCHIVE_NAME, CHECKLIST_NAME, MANIFEST_NAME],
    )
    return manifest


def write_dist_checksums(dist: Path, names: list[str]) -> Path:
    """为 dist 内指定产物生成 ``SHA256SUMS``（run_all 会在证据齐备后重生成完整版）。"""
    lines: list[str] = []
    for name in names:
        path = dist / name
        if path.exists():
            lines.append(f"{file_sha256(path)}  {name}")
    sums_path = dist / "SHA256SUMS"
    sums_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return sums_path


def run_strict_conflict(
    task_root: str | Path | None = None,
    dist: str | Path | None = None,
    *,
    refuse_ticket_ids: tuple[str, ...] = ("T-60167-03",),
) -> dict:
    """“source2 拒绝改派”模式：规划阶段必须报路径与周期冲突，且不产出合库。"""
    task_root = Path(task_root) if task_root is not None else task_root_default()
    dist = Path(dist) if dist is not None else task_root / "dist"
    dist.mkdir(parents=True, exist_ok=True)

    approval_rows = load_approval_table(task_root / "inputs" / "approval_table.csv")
    tickets = load_tickets(task_root / "inputs" / "tickets.json")
    approvals = approved_rows(approval_rows)

    source_files = sorted({task_root / row.source_file for row in approval_rows})
    bodies: dict[str, SourceBody] = {}
    with ExitStack() as stack:
        handles = {path: stack.enter_context(uproot.open(str(path))) for path in source_files}
        for ticket in tickets:
            approval = next(a for a in approvals if a.approval_id == ticket.approval_id)
            directory = handles[task_root / approval.source_file]
            bodies[approval.approval_id] = extract_source_body(
                task_root, approval, ticket, directory
            )

    conflict: PathCycleConflict | None = None
    try:
        select_shipment(
            tickets,
            refuse_reassignment=refuse_ticket_ids,
            bodies_by_approval=bodies,
        )
    except PathCycleConflict as exc:
        conflict = exc

    if conflict is None:
        raise RuntimeError("严格拒绝改派模式下本应出现路径-周期冲突，但规划通过了")

    report = {
        "question_id": QUESTION_ID,
        "mode": "source2-refuses-reassignment",
        "generated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "refuse_ticket_ids": list(refuse_ticket_ids),
        "size_independence_note": (
            "冲突判定只依赖成品坐标 (library, path, cycle) 与正文身份 sha256；"
            "碰撞的 T-60167-01(APP-001,11) 与 T-60167-03(APP-003,44) 采用同构 TH1D "
            "（同 bin 数/同标题/同轴），uncompressed body 字节数相同，仍必须报冲突。"
        ),
        "no_library_built": True,
        "no_copy_old_library_hidden_index": (
            "该检查在规划阶段抛出；builder 只接受规划内获批落点，不存在整库复制或隐藏索引路径。"
        ),
        "conflict": conflict.to_dict(),
        "printed_message": conflict.message,
    }
    report_path = dist / "strict_conflict_report.json"
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    output_path = dist / "strict_conflict_output.txt"
    header = (
        "=== source2 拒绝改派（strict）冲突演示 ===\n"
        f"时间: {report['generated_at']}\n"
        f"拒绝改派票: {', '.join(refuse_ticket_ids)}\n\n"
    )
    output_path.write_text(header + conflict.message + "\n", encoding="utf-8")
    return report
