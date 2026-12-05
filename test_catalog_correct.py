#!/usr/bin/env python3
"""catalog_correct 的核对测试。

运行：
    python3 -m unittest test_catalog_correct -v
或：
    python3 test_catalog_correct.py

覆盖：
- 题面短卷三分支的精确实位（5 / 5 / 9，第二标记 10→14）与原生 pack/unpack；
- 分段计划落盘、journal 断点续跑、旧签单查询仍返回旧偏移；
- 非零填充字节“照原配置”保留；
- 更正串内嵌 NUL 被拒；
- 数百万等步段只合记 O(变更区间) 条索引，并可重建正确新卷。
"""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import rawutil as ru

import catalog_correct as cc


class CanonicalShortVolumeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp(prefix="catalog-test-short-"))
        cls.manifest_path = cc.build_canonical_short_case(cls.tmp / "case")
        cls.case = cc.Case.load(cls.manifest_path)

    def test_selftest_all_checks_pass(self) -> None:
        report = cc.run_selftest()
        self.assertTrue(report["ok"], msg=json.dumps(report, ensure_ascii=False, indent=2))
        self.assertGreaterEqual(len(report["checks"]), 40)

    def test_combined_repositioning_exact_offsets(self) -> None:
        result = cc.run_whole_plan(self.case, "combined", write=False)
        rows = {row["index_id"]: row for row in result["repositioning"]}
        self.assertEqual(rows["IDX-G1-N1"]["old"]["offset"], 1)
        self.assertEqual(rows["IDX-G1-N1"]["new"]["offset"], 1)
        self.assertEqual(rows["IDX-G1-N1"]["new"]["length"], 3)
        self.assertEqual(rows["IDX-G1-N2"]["old"]["offset"], 3)
        self.assertEqual(rows["IDX-G1-N2"]["new"]["offset"], 4)
        self.assertEqual(rows["IDX-G1-TAG"]["old"]["offset"], 5)
        self.assertEqual(rows["IDX-G1-TAG"]["new"]["offset"], 9)
        self.assertEqual(rows["IDX-TAIL-N"]["old"]["offset"], 6)
        self.assertEqual(rows["IDX-TAIL-N"]["new"]["offset"], 10)
        self.assertEqual(rows["IDX-TAIL-TAG"]["old"]["offset"], 10)
        self.assertEqual(rows["IDX-TAIL-TAG"]["new"]["offset"], 14)
        self.assertEqual(rows["IDX-TAIL-TAG"]["delta_offset"], 4)

    def test_single_branch_markers_stay_at_five(self) -> None:
        branch_a = cc.run_whole_plan(self.case, "branch-a", write=False)
        rows_a = {row["index_id"]: row for row in branch_a["repositioning"]}
        self.assertEqual(rows_a["IDX-G1-TAG"]["new"]["offset"], 5)
        self.assertEqual(rows_a["IDX-TAIL-TAG"]["new"]["offset"], 10)
        branch_e = cc.run_whole_plan(self.case, "branch-empty", write=False)
        rows_e = {row["index_id"]: row for row in branch_e["repositioning"]}
        self.assertEqual(rows_e["IDX-G1-TAG"]["new"]["offset"], 5)
        self.assertEqual(rows_e["IDX-TAIL-TAG"]["new"]["offset"], 10)

    def test_alignment_references_are_the_adopted_ones(self) -> None:
        result = cc.run_whole_plan(self.case, "combined", write=False)
        group_a = next(row for row in result["alignments"]
                       if row["old"]["base_abs"] == 1 and row["token_text"] == "4a")
        self.assertEqual(group_a["old"]["base_kind"], "scope-start")
        self.assertEqual((group_a["old"]["rel_before"], group_a["old"]["pad_count"]), (3, 1))
        self.assertEqual((group_a["new"]["rel_before"], group_a["new"]["pad_count"]), (5, 3))
        tail_a = next(row for row in result["alignments"] if row["old"]["base_abs"] == 6)
        self.assertEqual(tail_a["old"]["base_kind"], "bar")
        self.assertEqual((tail_a["old"]["rel_before"], tail_a["old"]["pad_count"]), (2, 2))
        self.assertEqual(tail_a["new"]["base_abs"], 10)
        self.assertEqual((tail_a["new"]["rel_before"], tail_a["new"]["pad_count"]), (2, 2))

    def test_segment_chain_tiles_native_new_blob(self) -> None:
        result = cc.run_whole_plan(self.case, "combined", write=False)
        rebuilt = bytearray()
        for seg in result["plan"]["segments"]:
            if seg["kind"] == "copy":
                s0, s1 = seg["source_range"]
                rebuilt += result["old_blob"][s0:s1]
            elif seg["kind"] == "repack":
                rebuilt += bytes.fromhex(seg["bytes_hex"])
        self.assertEqual(bytes(rebuilt), result["new_blob"])
        self.assertEqual(len(result["new_blob"]), 15)
        self.assertEqual(result["new_blob"][9], 0xA5)
        self.assertEqual(result["new_blob"][14], 0x5A)

    def test_apply_verification_and_legacy_query(self) -> None:
        result = cc.run_whole_plan(self.case, "combined", write=True)
        verification = cc.verify_whole_outputs(self.case, "combined", result)
        self.assertTrue(verification["ok"],
                        msg=json.dumps(verification["checks"], ensure_ascii=False, indent=2))
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cc.main(["query-old", "--manifest", str(self.manifest_path),
                          "--id", "IDX-TAIL-TAG"])
        self.assertEqual(rc, 0)
        answer = json.loads(buf.getvalue())
        self.assertEqual(answer["old_actual_offset"], 10)

    def test_resume_after_partial_segment(self) -> None:
        result = cc.run_whole_plan(self.case, "combined", write=False)
        plan = result["plan"]
        segments = plan["segments"]
        journal = self.tmp / "resume-journal.jsonl"
        dest = self.tmp / "resume-new.bin"
        # 模拟只完成 seq=0（首个 copy 段 [0,1)）后中断
        first = segments[0]
        self.assertEqual(first["kind"], "copy")
        dest.write_bytes(result["old_blob"][first["source_range"][0]:first["source_range"][1]])
        journal.write_text(json.dumps({
            "seq": first["seq"], "kind": first["kind"],
            "dest_range": first["dest_range"], "length": first["length"],
            "sha256": first["sha256"]}) + "\n", encoding="utf-8")
        exec_info = cc.execute_segments(segments, result["old_blob"], dest,
                                        resume=True, journal_path=journal)
        self.assertTrue(exec_info["resumed"])
        self.assertEqual(dest.read_bytes(), result["new_blob"])

    def test_embedded_nul_correction_rejected(self) -> None:
        case = cc.Case.load(self.manifest_path)
        case.corrections["BAD-NUL"] = {
            "id": "BAD-NUL", "target": "IDX-G1-N1", "value": "a\x00b"}
        case.scenarios["bad-nul"] = ["BAD-NUL"]
        with self.assertRaises(cc.CatalogError):
            cc.run_whole_plan(case, "bad-nul", write=False)

    def test_nonzero_padding_byte_follows_original_config(self) -> None:
        case_dir = self.tmp / "padcase"
        manifest_path = cc.build_canonical_short_case(case_dir)
        manifest = json.loads((case_dir / "manifest.json").read_text(encoding="utf-8"))
        manifest["padding_byte"] = None
        (case_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        st = ru.Struct(cc.CANONICAL_FORMAT)
        padded_original = st.pack(0x01, [b"a", b"", 0xA5], b"z", 0x5A, padding_byte=0xCD)
        (case_dir / "volumes" / "short-orig.bin").write_bytes(padded_original)

        case = cc.Case.load(manifest_path)
        self.assertIsNone(case.padding_byte)
        result = cc.run_whole_plan(case, "combined", write=True)
        self.assertEqual(result["plan"]["padding_byte"], 0xCD)
        expected_new = st.pack(0x01, [b"ab", b"b", 0xA5], b"z", 0x5A, padding_byte=0xCD)
        self.assertEqual(result["new_blob"], expected_new)
        written = Path(result["plan"]["target"]["path"]).read_bytes()
        self.assertEqual(written, expected_new)
        # 新对齐填充段全部使用原配置的 0xCD，且没有把填充误当测量
        self.assertIn(b"\xcd\xcd\xcd", expected_new)  # 组内 3 个新填充
        verification = cc.verify_whole_outputs(case, "combined", result)
        self.assertTrue(verification["ok"],
                        msg=json.dumps(verification["checks"], ensure_ascii=False))


class MillionRunCoalescingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp(prefix="catalog-test-long-"))
        cls.manifest_path = cc.build_canonical_short_case(cls.tmp / "case")
        cls.case = cc.Case.load(cls.manifest_path)

    def test_two_million_run_coalesces_to_six_records(self) -> None:
        frames = 2_000_000
        frame = b"f\x00\x00\x00\x7e"  # <n 4a B>: f\0 + 2 pad + B@4
        self.assertEqual(len(frame), 5)
        blob = frame * frames  # 10 MB 等步长卷，秒级构造
        run = cc.FrameRun(
            run_id="BIG", volume_id="short", base=0, step=5, count=frames,
            frame_format="<n 4a B",
            entries=[{"id": "NAME", "local_offset": 0, "role": "field-header"},
                     {"id": "TAG", "local_offset": 4, "role": "signed-marker"}],
            corrections=[{"occurrence": 1_000_000, "node": "root/T0/n", "value": "abcd"}])
        result = cc.plan_frame_run(self.case, run, blob)
        self.assertEqual(result["logical_index_count"], frames * 2)
        self.assertEqual(result["coalesced_record_count"], 6)
        self.assertEqual(result["frame_changes"]["1000000"]["delta"], 4)

        records = result["coalesced_index"]
        tag_prefix = next(r for r in records if r["type"] == "step-run"
                          and r["index_id"] == "TAG" and r["occurrence_range"] == [0, 999999])
        tag_suffix = next(r for r in records if r["type"] == "step-run"
                          and r["index_id"] == "TAG" and r["occurrence_range"] == [1000001, 1999999])
        tag_corrected = next(r for r in records if r["type"] == "item"
                             and r["index_id"] == "TAG" and r["occurrence"] == 1_000_000)
        self.assertEqual(tag_prefix["base"], 4)
        self.assertEqual(tag_prefix["count"], 1_000_000)
        self.assertEqual(tag_suffix["base"], 5_000_013)
        self.assertEqual(tag_suffix["step"], 5)
        self.assertEqual(tag_suffix["count"], 999_999)
        last_tag = tag_suffix["base"] + (tag_suffix["count"] - 1) * tag_suffix["step"]
        self.assertEqual(last_tag, 10_000_003)
        self.assertEqual(tag_corrected["offset"], 5_000_008)
        self.assertEqual(tag_corrected["old_offset"], 5_000_004)
        self.assertEqual(tag_corrected["delta"], 4)

        # 用合记计划的段链重建新卷并原生核对关键标记
        dest = self.tmp / "big-corrected.bin"
        cc.execute_segments(result["segments"], blob, dest)
        new_blob = dest.read_bytes()
        self.assertEqual(len(new_blob), len(blob) + 4)
        self.assertEqual(new_blob[5_000_008], 0x7E)    # 被改帧标记（帧内重排到本地 8）
        self.assertEqual(new_blob[10_000_003], 0x7E)    # 末帧标记随 +4 顺延
        # 被改帧原生 unpack 复核
        values, endptr = ru.unpack_from("<n 4a B", new_blob, offset=5_000_000, getptr=True)
        self.assertEqual(values, [b"abcd", 0x7E])
        self.assertEqual(endptr - 5_000_000, 9)

    def test_long_demo_cli_small(self) -> None:
        out = self.tmp / "demo"
        rc = cc.main(["long-demo", "--frames", "3000", "--out", str(out)])
        self.assertEqual(rc, 0)
        summary = json.loads((out / "long-demo-summary.json").read_text(encoding="utf-8"))
        self.assertTrue(summary["verified_native_markers"])
        self.assertEqual(summary["coalesced_index_records"], 6)
        self.assertLess(summary["coalesced_index_records"], summary["logical_index_items"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
