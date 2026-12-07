#!/usr/bin/env python3
"""独立重开校验：用 Uproot 打开成品合库与压缩包内副本，逐项核对票/周期/正文。

用法：
    python gsb60167/verify.py [--task-root gsb60167] [--dist gsb60167/dist]

退出码 0 表示全部检查通过；否则非 0。结果写入 ``dist/verification_report.json``，
人类可读输出同时打印到 stdout（可由调用方 tee 为 verify_output.txt）。
"""

from __future__ import annotations

import argparse
import csv
import json
import platform
import shutil
import sys
import tempfile
import datetime as dt
from pathlib import Path

import numpy as np
import uproot

sys.path.insert(0, str(Path(__file__).resolve().parent))

from warehouse import (  # noqa: E402
    BODY_ARCHIVE_NAME,
    CHECKLIST_NAME,
    MANIFEST_NAME,
    MERGED_LIBRARY_NAME,
    QUESTION_ID,
    VERIFICATION_REPORT_NAME,
)
from warehouse.archive import read_archive_member  # noqa: E402
from warehouse.sources import read_stored_payload, sha256_bytes  # noqa: E402
from warehouse.tables import load_approval_table, load_tickets  # noqa: E402


def _marker_of(obj) -> int:
    values = np.asarray(obj.values(), dtype=float)
    if values.size == 0:
        raise AssertionError("直方图没有 bin 内容")
    return int(round(float(values[0])))


class CheckRecorder:
    def __init__(self) -> None:
        self.checks: list[dict] = []

    def add(self, check_id: str, title: str, passed: bool, detail: str) -> bool:
        self.checks.append(
            {"id": check_id, "title": title, "passed": bool(passed), "detail": detail}
        )
        status = "PASS" if passed else "FAIL"
        print(f"[{status}] {check_id} {title} :: {detail}")
        return passed

    @property
    def all_passed(self) -> bool:
        return all(c["passed"] for c in self.checks)


def _open_and_check_placements(library_path: Path, placements: list[dict], rec: CheckRecorder, prefix: str) -> dict:
    """对一个 ROOT 库执行：每票周期串重开 + 同路径裸串最高版联合核对 + 拒绝坐标探测。"""
    reopen_rows: list[dict] = []
    with uproot.open(str(library_path)) as library:
        for placement in placements:
            query = placement["query_cycle"]
            expected = int(placement["content_marker"])
            try:
                obj = library[query]
                observed = _marker_of(obj)
                ok = observed == expected and obj.classname.startswith("TH1")
                rec.add(
                    f"{prefix}-TICK-{placement['ticket_id']}",
                    f"Uproot 重开 {query}",
                    ok,
                    f"class={obj.classname} values={np.asarray(obj.values()).tolist()} "
                    f"marker={observed} expected={expected}",
                )
                reopen_rows.append(
                    {"ticket_id": placement["ticket_id"], "query": query,
                     "classname": obj.classname, "observed_marker": observed,
                     "expected_marker": expected, "passed": ok}
                )
            except Exception as exc:  # noqa: BLE001 - 校验脚本需要记录任何打开失败
                rec.add(f"{prefix}-TICK-{placement['ticket_id']}", f"Uproot 重开 {query}", False,
                        f"{type(exc).__name__}: {exc}")
                reopen_rows.append(
                    {"ticket_id": placement["ticket_id"], "query": query,
                     "passed": False, "error": f"{type(exc).__name__}: {exc}"}
                )

        groups: dict[str, list[dict]] = {}
        for placement in placements:
            groups.setdefault(placement["target_path"], []).append(placement)
        for target_path, peers in groups.items():
            top = max(peers, key=lambda p: int(p["target_cycle"]))
            try:
                bare = library[target_path]
                observed = _marker_of(bare)
                ok = observed == int(top["content_marker"])
                rec.add(
                    f"{prefix}-BARE-{target_path}",
                    f"不带周期最高版核对 {target_path}",
                    ok,
                    f"裸串解析到 ;{top['target_cycle']} marker={observed} "
                    f"expected={top['content_marker']}；实际周期串 {top['query_cycle']}",
                )
            except Exception as exc:  # noqa: BLE001
                rec.add(f"{prefix}-BARE-{target_path}", f"不带周期最高版核对 {target_path}", False,
                        f"{type(exc).__name__}: {exc}")

        return {"reopen_rows": reopen_rows, "library_keys": library.keys(recursive=True, cycle=True)}


def run_verification(task_root: Path, dist: Path) -> dict:
    rec = CheckRecorder()
    manifest_path = dist / MANIFEST_NAME
    if not manifest_path.exists():
        raise FileNotFoundError(f"缺少 {manifest_path}，请先运行 deliver.py")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    selected_option = next(o for o in manifest["plan_selection"]["options"] if o.get("selected"))
    placements = selected_option["placements"]
    placement_by_ticket = {p["ticket_id"]: p for p in placements}

    print("=" * 78)
    print(f"GSB {QUESTION_ID} 交付重开校验")
    print(f"task_root={task_root}")
    print(f"dist={dist}")
    print(f"python={platform.python_version()} uproot={uproot.__version__} {uproot.__file__}")
    print("=" * 78)

    library_path = dist / MERGED_LIBRARY_NAME
    rec.add("C01", "合库文件存在", library_path.exists(),
            f"{library_path} bytes={library_path.stat().st_size if library_path.exists() else 0}")

    core = _open_and_check_placements(library_path, placements, rec, "C02")

    # 未授权坐标必须查不到（题面明确点名 station/h;2）
    with uproot.open(str(library_path)) as library:
        for denied in manifest.get("denied", []):
            forbidden = denied["must_not_exist_in_library_query"]
            try:
                library[forbidden]
                rec.add("C03", f"未授权坐标缺席 {forbidden}", False,
                        "Uproot 居然能打开该键——成品混入了未获批版本")
            except uproot.KeyInFileError as exc:
                rec.add("C03", f"未授权坐标缺席 {forbidden}", True,
                        f"KeyInFileError（{str(exc).splitlines()[0]}）")
            except Exception as exc:  # noqa: BLE001
                rec.add("C03", f"未授权坐标缺席 {forbidden}", False,
                        f"异常类型不符：{type(exc).__name__}: {exc}")

        # 全量键盘点：对象键集合必须恰好是三个规划落点
        all_keys = library.keys(recursive=True, cycle=True)
        object_queries: set[str] = set()
        th1_markers: list[int] = []
        for query in all_keys:
            key = library.key(query)
            if key.fClassName not in ("TDirectory", "TDirectoryFile"):
                object_queries.add(query)
                if key.fClassName.startswith("TH1"):
                    th1_markers.append(_marker_of(key.get()))
        expected_object_queries = {p["query_cycle"] for p in placements}
        rec.add(
            "C04",
            "成品对象键集合与规划完全一致（无多余对象）",
            object_queries == expected_object_queries,
            f"actual={sorted(object_queries)} expected={sorted(expected_object_queries)} "
            f"all_keys={sorted(all_keys)}",
        )
        approved_markers = {int(p["content_marker"]) for p in placements}
        no_denied_content = all(m in approved_markers for m in th1_markers) and 22 not in th1_markers
        rec.add("C05", "全部直方图正文标记均属获批集合且无 22", no_denied_content,
                f"th1_markers={th1_markers} approved={sorted(approved_markers)}")

    # 哈希链：合库键载荷 == 清单来源指纹 == 源库重新抽取
    # 注意 source1/source2 都有 station/h;1，必须按 approval_id 区分来源。
    hash_ok = True
    hash_details: list[str] = []
    approval_rows = load_approval_table(task_root / "inputs" / "approval_table.csv")
    tickets = load_tickets(task_root / "inputs" / "tickets.json")
    marker_by_ticket = {t.ticket_id: t.content_marker for t in tickets}
    source_payload_by_approval: dict[str, bytes] = {}
    with uproot.open(str(task_root / "inputs" / "source1.root")) as src1, \
         uproot.open(str(task_root / "inputs" / "source2.root")) as src2:
        source_dirs = {"source1": src1, "source2": src2}
        for row in approval_rows:
            directory = source_dirs[row.source_directory]
            key = directory.key(row.source_query)
            payload = read_stored_payload(task_root / row.source_file, key)
            source_payload_by_approval[row.approval_id] = payload
            if row.decision == "approved":
                job = next(j for j in manifest["jobs"] if j["approval_id"] == row.approval_id)
                if sha256_bytes(payload) != job["payload_sha256"]:
                    hash_ok = False
                    hash_details.append(f"{row.approval_id} {row.source_file}::{row.source_query}: 源重抽指纹与清单不符")
    with uproot.open(str(library_path)) as library:
        for placement in placements:
            key = library.key(placement["query_cycle"])
            merged_payload = read_stored_payload(library_path, key)
            job = next(j for j in manifest["jobs"] if j["ticket_id"] == placement["ticket_id"])
            matches_manifest = sha256_bytes(merged_payload) == job["payload_sha256"]
            source_payload = source_payload_by_approval.get(job["approval_id"])
            matches_source = source_payload is not None and merged_payload == source_payload
            ok = matches_manifest and matches_source
            hash_ok = hash_ok and ok
            hash_details.append(
                f"{placement['ticket_id']} -> {placement['query_cycle']}: "
                f"merged_sha={sha256_bytes(merged_payload)[:16]}… "
                f"==manifest={matches_manifest} =={job['approval_id']}源字节={matches_source} "
                f"payload_bytes={len(merged_payload)}"
            )
    rec.add("C06", "逐字搬运哈希链（源存储段==合库键载荷==清单指纹）", hash_ok,
            "；".join(hash_details))

    # 压缩正文包：成员哈希 + 包内合库副本重开
    archive_path = dist / BODY_ARCHIVE_NAME
    archive_ok = archive_path.exists()
    archive_detail = f"archive exists={archive_path.exists()}"
    embedded_path: Path | None = None
    try:
        import tarfile

        with tarfile.open(str(archive_path), "r:gz") as tar:
            names = set(tar.getnames())
        required_members = {"checklist.csv", "manifest.json", f"library/{MERGED_LIBRARY_NAME}",
                            "SHA256SUMS", "layout.json"}
        missing = required_members - names
        member_hash_ok = True
        member_details: list[str] = []
        for record in manifest["body_archive"]["body_members"]:
            for member, expected in (
                (record["body_member"], record["body_sha256"]),
                (record["payload_member"], record["payload_sha256"]),
            ):
                data = read_archive_member(archive_path, member)
                actual = sha256_bytes(data)
                if actual != expected:
                    member_hash_ok = False
                member_details.append(f"{member} sha={'ok' if actual == expected else 'MISMATCH'}")
        tmp_dir = Path(tempfile.mkdtemp(prefix="gsb-verify-", dir=str(dist)))
        embedded_path = tmp_dir / MERGED_LIBRARY_NAME
        embedded_path.write_bytes(read_archive_member(archive_path, f"library/{MERGED_LIBRARY_NAME}"))
        embedded_check = _open_and_check_placements(
            embedded_path, placements, rec, "C09-ARCHIVE-LIB"
        )
        with uproot.open(str(embedded_path)) as embedded_lib:
            try:
                embedded_lib["station/h;2"]
                archive_denied_ok = False
            except uproot.KeyInFileError:
                archive_denied_ok = True
        rec.add("C10", "压缩包内合库副本同样查不到未授权 station/h;2", archive_denied_ok,
                "tar 内 library 副本拒绝坐标探测")
        archive_ok = archive_ok and not missing and member_hash_ok and core["reopen_rows"] is not None
        rec.add("C07", "压缩正文包成员齐全且字节指纹一致",
                not missing and member_hash_ok,
                f"missing={sorted(missing)}；" + "；".join(member_details))
        archive_detail = f"members={len(names)} missing={sorted(missing)} member_hash_ok={member_hash_ok}"
    except Exception as exc:  # noqa: BLE001
        rec.add("C07", "压缩正文包校验", False, f"{type(exc).__name__}: {exc}")
        archive_ok = False
    finally:
        if embedded_path is not None and embedded_path.parent.exists():
            shutil.rmtree(embedded_path.parent, ignore_errors=True)
    rec.add("C08", "压缩包文件存在", archive_path.exists(), archive_detail)

    # 原始字节扫描：未授权第2版的存储段不得出现在成品文件任何位置
    raw_library = library_path.read_bytes()
    raw_absent = True
    raw_details: list[str] = []
    for denied in manifest.get("denied", []):
        payload = source_payload_by_approval.get(denied["approval_id"])
        if payload is None:
            raw_absent = False
            raw_details.append(f"{denied['source_query']}: 源载荷未取到")
        elif payload in raw_library:
            raw_absent = False
            raw_details.append(f"{denied['source_query']}: 未授权载荷字节仍出现在合库中")
        else:
            raw_details.append(f"{denied['source_query']}: 未授权载荷 {len(payload)} 字节未出现")
    rec.add("C11", "成品原始字节扫描无未授权版本载荷", raw_absent, "；".join(raw_details))

    # 核对清单与规划一致
    checklist_path = dist / CHECKLIST_NAME
    checklist_ok = False
    checklist_detail = ""
    if checklist_path.exists():
        with open(checklist_path, encoding="utf-8", newline="") as handle:
            checklist_rows = list(csv.DictReader(handle))
        mismatches: list[str] = []
        for row in checklist_rows:
            p = placement_by_ticket.get(row["ticket_id"])
            if p is None:
                mismatches.append(f"清单含未知票 {row['ticket_id']}")
                continue
            if row["target_path"] != p["target_path"] or int(row["target_cycle"]) != int(p["target_cycle"]):
                mismatches.append(f"{row['ticket_id']} 落点不一致")
            if row["reopen_cycle_query"] != p["query_cycle"]:
                mismatches.append(f"{row['ticket_id']} 查询串不一致")
        checklist_ok = len(checklist_rows) == len(placements) and not mismatches
        checklist_detail = f"rows={len(checklist_rows)} mismatches={mismatches}"
        rec.add("C12", "核对清单每张票都有真实成品路径与周期", checklist_ok, checklist_detail)
    else:
        rec.add("C12", "核对清单存在", False, f"缺少 {checklist_path}")

    report = {
        "question_id": QUESTION_ID,
        "verified_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "tooling": {"python": platform.python_version(), "uproot_version": uproot.__version__},
        "task_root": str(task_root),
        "dist": str(dist),
        "overall_passed": rec.all_passed,
        "checks": rec.checks,
        "ticket_reopen": core["reopen_rows"],
        "selected_plan": selected_option,
    }
    (dist / VERIFICATION_REPORT_NAME).write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    print("=" * 78)
    print(f"总体结论: {'ALL CHECKS PASSED' if rec.all_passed else 'VERIFICATION FAILED'} "
          f"({sum(c['passed'] for c in rec.checks)}/{len(rec.checks)} 项通过)")
    print(f"报告已写入: {dist / VERIFICATION_REPORT_NAME}")
    print("=" * 78)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="GSB60167 交付物 Uproot 独立重开校验")
    here = Path(__file__).resolve().parent
    parser.add_argument("--task-root", type=Path, default=here)
    parser.add_argument("--dist", type=Path, default=here / "dist")
    args = parser.parse_args()
    report = run_verification(args.task_root, args.dist)
    return 0 if report["overall_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
