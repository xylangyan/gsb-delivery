#!/usr/bin/env python3
'''
GSB1109-PERSONAL-59970 acceptance driver.

Builds the required short HdrHistogram log slices and one concatenated byte
archive, then runs the complete acceptance protocol from the task statement:

  * 甲 (jia):  BaseTime=100, StartTime=100, first raw line time=4, len=2
               -> absolute interval [104, 106)
  * 乙 (yi):   BaseTime=StartTime=90, raw=4, len=2
               -> absolute interval [94, 96)
  * window [93, 99] on start coordinates: 甲 out of range, 乙 still hit
  * 丙 (bing): only StartTime=1700000000, no BaseTime, raw=4
               -> base genuinely derived by the real reading port
                  (one-year rule) = 1700000000 -> [1700000004, 1700000006)
  * reset slice: two lines with identical raw start 4 separated by a
    #[BaseTime:] rewrite 100 -> 200; compare absolute and fixed-first-StartTime
    relative windows against head-to-tail HistogramLogReader truth
  * long daily slice with sparse checkpoints and a signed directory-default
    base correction (replace, then withdraw); old signed receipts keep their
    original interpretation; cache/receipt bindings are identity+position
  * byte archive round-trip through its prescanned catalog sidecar

Run:
    .venv/bin/python examples/archive_acceptance.py
    .venv/bin/python examples/archive_acceptance.py --out /some/dir
'''
from __future__ import annotations

import argparse
import io
import os
import sys
from dataclasses import dataclass
from typing import List, Optional

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from hdrh.histogram import HdrHistogram  # noqa: E402
from hdrh.log import HistogramLogReader  # noqa: E402
from hdrh.archive import (  # noqa: E402
    CheckpointCache,
    LogArchive,
    SliceCatalogEntry,
    sequential_truth,
)

# Stable key so receipts/version signatures survive a sidecar reopen.
ACCEPTANCE_KEY = b"gsb1109-personal-59970-acceptance-key"

JIA_START = JIA_BASE = 100.0
YI_START = YI_BASE = 90.0
BING_START = 1_700_000_000.0
DAILY_START = 1_700_000_000.0
DAILY_DEFAULT_V1 = DAILY_START
DAILY_DEFAULT_V2 = DAILY_START + 1_000.0

YEAR = 365 * 24 * 3600.0


# ---------------------------------------------------------------------------
# Fixture construction
# ---------------------------------------------------------------------------

def make_payload(recorded_value: int) -> str:
    histogram = HdrHistogram(1, 10_000_000, 3)
    histogram.record_value(recorded_value)
    return histogram.encode().decode("utf-8")


def header_lines(start_sec: Optional[float],
                 base_sec: Optional[float]) -> List[str]:
    lines = ["#[Histogram log format version 1.2]"]
    if start_sec is not None:
        lines.append("#[StartTime: %f (seconds since epoch), acceptance]"
                     % float(start_sec))
    if base_sec is not None:
        lines.append("#[BaseTime: %f (seconds since epoch)]" % float(base_sec))
    lines.append('"StartTimestamp","Interval_Length","Interval_Max",'
                 '"Interval_Compressed_Histogram"')
    return lines


def interval_line(raw_start_sec: float,
                  length_sec: float,
                  recorded_value: int,
                  max_reported: float = 100.0,
                  tag: Optional[str] = None) -> str:
    prefix = ("Tag=%s," % tag) if tag else ""
    return "%s%f,%f,%f,%s" % (prefix, raw_start_sec, length_sec,
                              max_reported, make_payload(recorded_value))


def write_slice(path: str, lines: List[str]) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
    return path


def build_fixtures(out_dir: str) -> dict:
    slices_dir = os.path.join(out_dir, "slices")
    archive_dir = os.path.join(out_dir, "archive")
    os.makedirs(slices_dir, exist_ok=True)
    os.makedirs(archive_dir, exist_ok=True)

    paths = {}

    paths["jia"] = write_slice(
        os.path.join(slices_dir, "jia.log"),
        header_lines(JIA_START, JIA_BASE) + [interval_line(4.0, 2.0, 1234)])

    paths["yi"] = write_slice(
        os.path.join(slices_dir, "yi.log"),
        header_lines(YI_START, YI_BASE) + [interval_line(4.0, 2.0, 4321)])

    # 丙: explicit StartTime only; the base must be deduced by the real port.
    paths["bing"] = write_slice(
        os.path.join(slices_dir, "bing.log"),
        header_lines(BING_START, None) + [interval_line(4.0, 2.0, 7777)])

    # Reset slice: identical raw start 4 on both sides of a BaseTime rewrite.
    reset_lines = header_lines(100.0, 100.0)
    reset_lines.append(interval_line(4.0, 2.0, 111, tag="before-reset"))
    reset_lines.append("#[BaseTime: %f (seconds since epoch)]" % 200.0)
    reset_lines.append(interval_line(4.0, 2.0, 222, tag="after-reset"))
    paths["reset"] = write_slice(os.path.join(slices_dir, "reset.log"),
                                 reset_lines)

    # Long read-only daily slice: no explicit BaseTime, ~1200 interval lines,
    # sparse checkpoint stride 128; the distinguished record is raw time 4.
    daily_lines = header_lines(DAILY_START, None)
    daily_lines.append(interval_line(4.0, 2.0, 9999, tag="daily-special"))
    for index in range(1200):
        daily_lines.append(interval_line(1000.0 + index, 1.0, 100 + index))
    paths["daily-alpha"] = write_slice(
        os.path.join(slices_dir, "daily-alpha.log"), daily_lines)

    # One concatenated byte archive; ingestion order is deliberately not
    # sorted by absolute time (bing's 1.7e9 slice is spliced before reset's
    # 204-second rewrite slice).
    archive_path = os.path.join(archive_dir, "gsb-59970.bin")
    ordered_ids = ["yi", "jia", "bing", "reset", "daily-alpha"]
    archive = LogArchive.build_byte_archive(
        archive_path,
        [paths[sid] for sid in ordered_ids],
        slice_ids=ordered_ids,
        checkpoint_stride=128,
        receipt_key=ACCEPTANCE_KEY,
        archive_id="gsb1109-59970-byte-archive",
        catalog_defaults={"daily-alpha": DAILY_DEFAULT_V1})
    archive.save_catalog_sidecar(archive_path)
    return {"paths": paths, "archive_path": archive_path, "archive": archive}


# ---------------------------------------------------------------------------
# Reporting / assertions
# ---------------------------------------------------------------------------

@dataclass
class Report:
    lines: List[str]

    def __init__(self) -> None:
        self.lines = []
        self.failures: List[str] = []

    def section(self, title: str) -> None:
        self.lines.append("")
        self.lines.append("=" * 78)
        self.lines.append(title)
        self.lines.append("=" * 78)

    def text(self, message: str = "") -> None:
        self.lines.append(message)
        print(message)

    def check(self, condition: bool, label: str, detail: str = "") -> None:
        status = "PASS" if condition else "FAIL"
        line = "[%s] %s%s" % (status, label, (" -- " + detail) if detail else "")
        self.lines.append(line)
        print(line)
        if not condition:
            self.failures.append(label)

    def histogram_block(self, hit) -> str:
        hist = hit.histogram
        buf = io.BytesIO()
        try:
            hist.output_percentile_distribution(buf, 1.0, ticks_per_half_distance=5)
            distribution = buf.getvalue().decode("utf-8").rstrip()
        except Exception as exc:  # pragma: no cover - reporting best effort
            distribution = "(percentile table unavailable: %s)" % exc
        return (
            "    histogram payload : %s\n"
            "    total_count       : %d\n"
            "    min/max recorded  : %d / %d\n"
            "    mean              : %.6f\n"
            "    p50/p90/p99       : %.3f / %.3f / %.3f\n"
            "    tag               : %r\n"
            "    percentile table  :\n%s"
            % (hist.encode().decode("utf-8"),
               hist.total_count, hist.get_min_value(), hist.get_max_value(),
               hist.get_mean_value(),
               hist.get_value_at_percentile(50),
               hist.get_value_at_percentile(90),
               hist.get_value_at_percentile(99),
               hist.get_tag(),
               "\n".join("      " + row for row in distribution.splitlines())))


def hit_report(report: Report, label: str, hit) -> None:
    report.text(
        "%s\n"
        "  slice=%s  original_line=%d  byte_offset=%d\n"
        "  raw_start=%s sec  interval_length=%s sec\n"
        "  base_used=%.6f sec  source=%s  catalog_version=%s\n"
        "  absolute window [%.6f, %.6f) sec  (ms stamps %.3f..%.3f)\n"
        "  slice-relative window [%.6f, %.6f) sec "
        "(anchor first explicit StartTime=%.6f)"
        % (label, hit.slice_id, hit.line_number, hit.byte_offset,
           hit.raw_start_sec, hit.interval_length_sec,
           hit.base_time_sec, hit.base_source, hit.catalog_version_id,
           hit.abs_start_sec, hit.abs_end_sec,
           hit.histogram.get_start_time_stamp(),
           hit.histogram.get_end_time_stamp(),
           hit.rel_start_sec, hit.rel_end_sec,
           hit.first_start_time_sec))
    report.text(report.histogram_block(hit))
    report.text("  receipt token: %s" % (hit.token or "")[:120] + " ...")


# ---------------------------------------------------------------------------
# Acceptance protocol
# ---------------------------------------------------------------------------

def run_acceptance(out_dir: str) -> int:
    report = Report()
    report.text("GSB1109-PERSONAL-59970 archive acceptance")
    report.text("output directory: %s" % out_dir)

    fixtures = build_fixtures(out_dir)
    paths = fixtures["paths"]
    archive_path = fixtures["archive_path"]
    archive = fixtures["archive"]

    # ---- 1. The three required short slices via the byte archive ----------
    report.section("1. Required short slices (queried through the byte archive)")
    report.text("catalog prescan: real per-slice extents and sparse checkpoints")
    for sid, entry in archive.catalog.entries.items():
        report.text(
            "  slice=%-11s lines=%4d intervals=%4d checkpoints=%2d "
            "firstStartTime=%s explicit=%s explicitBase=%s deducedBase=%s"
            % (sid, entry.line_count, entry.interval_count,
               len(entry.checkpoints), entry.first_start_time_sec,
               entry.first_start_explicit, entry.has_explicit_base,
               entry.deduced_base_sec))
        report.text(
            "    real absolute extent [%.6f, %.6f)  "
            "slice-relative extent [%.6f, %.6f)"
            % (entry.abs_begin_sec, entry.abs_end_sec,
               entry.rel_begin_sec, entry.rel_end_sec))

    window_result = archive.query(93.0, 99.0, absolute=True)
    report.text("query absolute start window [93, 99] -> %d hit(s): %s"
                % (len(window_result),
                   [(h.slice_id, h.line_number, h.abs_start_sec)
                    for h in window_result.hits]))
    report.check(len(window_result) == 1,
                 "window [93,99] returns exactly one record",
                 "got %r" % [(h.slice_id, h.abs_start_sec) for h in window_result])
    yi_hit = window_result.first()
    report.check(yi_hit is not None and yi_hit.slice_id == "yi",
                 "[93,99] after 甲 is out of range still finds 乙",
                 "got %s" % (yi_hit.slice_id if yi_hit else None))
    if yi_hit:
        hit_report(report, "HIT 乙 (yi) in [93,99]:", yi_hit)
        report.check(yi_hit.abs_start_sec == 94.0 and yi_hit.abs_end_sec == 96.0,
                     "乙 absolute window is [94,96)",
                     "[%s,%s)" % (yi_hit.abs_start_sec, yi_hit.abs_end_sec))
        report.check(yi_hit.line_number == 5 and yi_hit.base_time_sec == 90.0
                     and yi_hit.base_source == "explicit",
                     "乙 provenance: line 5, explicit BaseTime 90")

    jia_result = archive.query(104.0, 104.0, absolute=True, slice_ids=["jia"])
    jia_hit = jia_result.first()
    report.check(jia_hit is not None, "甲 record found at absolute start 104")
    if jia_hit:
        hit_report(report, "HIT 甲 (jia) at its exact start point:", jia_hit)
        report.check(jia_hit.abs_start_sec == 104.0 and jia_hit.abs_end_sec == 106.0,
                     "甲 absolute window is [104,106)",
                     "[%s,%s)" % (jia_hit.abs_start_sec, jia_hit.abs_end_sec))
        report.check(jia_hit.line_number == 5 and jia_hit.base_time_sec == 100.0
                     and jia_hit.base_source == "explicit",
                     "甲 provenance: line 5, explicit BaseTime 100")

    bing_result = archive.query(BING_START + 4.0, BING_START + 4.0,
                                absolute=True, slice_ids=["bing"])
    bing_hit = bing_result.first()
    report.check(bing_hit is not None,
                 "丙 record found from its own derived base")
    if bing_hit:
        hit_report(report, "HIT 丙 (bing) -- no in-file BaseTime:", bing_hit)
        report.check(bing_hit.base_time_sec == BING_START
                     and bing_hit.base_source == "deduced",
                     "丙 base is the port-derived StartTime (one-year rule), "
                     "not inherited from 甲's BaseTime 100",
                     "base=%s source=%s" % (bing_hit.base_time_sec,
                                            bing_hit.base_source))
        report.check(bing_hit.abs_start_sec == BING_START + 4.0
                     and bing_hit.abs_end_sec == BING_START + 6.0,
                     "丙 absolute window is [1700000004,1700000006)",
                     "[%s,%s)" % (bing_hit.abs_start_sec, bing_hit.abs_end_sec))
        report.check(bing_hit.line_number == 4,
                     "丙 first interval is original line 4 "
                     "(version comment, StartTime, legend then record)")

    # Same relative value across different slices.
    rel = archive.query_relative(4.0, 4.0, slice_ids=["jia", "yi"])
    report.check(len(rel) == 2 and {h.slice_id for h in rel.hits} == {"jia", "yi"},
                 "equal relative start 4 in different slices returns both",
                 str([(h.slice_id, h.rel_start_sec) for h in rel.hits]))

    # ---- 2. Plain sequential reading via the real reader -----------------
    report.section("2. Plain sequential HistogramLogReader reading (unchanged port)")
    for sid in ("jia", "yi", "bing"):
        reader = HistogramLogReader(paths[sid], HdrHistogram(1, 10_000_000, 3))
        seen = []
        while True:
            hist = reader.get_next_interval_histogram(
                0.0, float(sys.maxsize), absolute=True)
            if hist is None:
                break
            seen.append((hist.get_start_time_stamp() / 1000.0,
                         hist.get_end_time_stamp() / 1000.0,
                         hist.total_count, hist.get_max_value()))
        reader.close()
        report.text("HistogramLogReader head read %s -> %r" % (sid, seen))
        report.check(len(seen) == 1 and seen[0][2] == 1,
                     "real reader reads %s standalone slice" % sid)

    # ---- 3. BaseTime reset pair vs sequential truth ---------------------
    report.section("3. Reset pair: same raw start 4, base rewrite 100 -> 200")
    reset_entry: SliceCatalogEntry = archive.catalog.entries["reset"]
    rewrite_cps = [cp for cp in reset_entry.checkpoints
                   if any(e.line_number == cp.line_number
                          and e.kind == "BaseTime" and e.value_sec == 200.0
                          for e in reset_entry.explicit_base_events)]
    report.check(len(rewrite_cps) == 1,
                 "a formal checkpoint sits exactly on the BaseTime=200 rewrite line",
                 "checkpoint line=%s offset=%s pre-state base=%s"
                 % ((rewrite_cps[0].line_number if rewrite_cps else None),
                    (rewrite_cps[0].byte_offset if rewrite_cps else None),
                    (rewrite_cps[0].state.base_time_sec if rewrite_cps else None)))

    abs_hits = archive.query(0.0, 10 ** 12, absolute=True, slice_ids=["reset"])
    rel_hits = archive.query(0.0, 10 ** 12, absolute=False, slice_ids=["reset"])
    report.text("archive absolute hits: %s"
                 % [(h.line_number, h.base_time_sec, h.abs_start_sec,
                     h.abs_end_sec, h.base_source) for h in abs_hits.hits])
    report.text("archive relative hits: %s"
                % [(h.line_number, h.rel_start_sec, h.rel_end_sec)
                   for h in rel_hits.hits])
    if len(abs_hits) == 2:
        before, after = sorted(abs_hits.hits, key=lambda h: h.line_number)
        hit_report(report, "RESET row before rewrite (original line %d):"
                   % before.line_number, before)
        hit_report(report, "RESET row after rewrite (original line %d):"
                   % after.line_number, after)
        report.check((before.abs_start_sec, before.abs_end_sec) == (104.0, 106.0),
                     "reset before-row absolute window [104,106)")
        report.check((after.abs_start_sec, after.abs_end_sec) == (204.0, 206.0),
                     "reset after-row absolute window [204,206)")
        report.check((before.rel_start_sec, before.rel_end_sec) == (4.0, 6.0),
                     "reset before-row slice-relative window [4,6)")
        report.check((after.rel_start_sec, after.rel_end_sec) == (104.0, 106.0),
                     "reset after-row slice-relative window [104,106) "
                     "(fixed first StartTime=100)")
        report.check(before.base_time_sec == 100.0 and after.base_time_sec == 200.0,
                     "internal base reset is reported per row (100 then 200)")
        report.check(before.histogram.get_max_value() == 111
                     and after.histogram.get_max_value() == 222,
                     "the two reset histograms are the distinct recorded payloads")

    truth = sequential_truth(paths["reset"], first_start_sec=100.0)
    report.text("sequential HistogramLogReader truth from archive head: %s"
                % [(t.line_number, t.abs_start_sec, t.abs_end_sec,
                    t.rel_start_sec, t.base_time_sec) for t in truth])
    truth_map = {t.line_number: t for t in truth}
    match = True
    for hit in abs_hits.hits:
        ref = truth_map.get(hit.line_number)
        if ref is None or (ref.abs_start_sec, ref.abs_end_sec) != \
                (hit.abs_start_sec, hit.abs_end_sec):
            match = False
        if ref is not None and abs(ref.rel_start_sec - hit.rel_start_sec) > 1e-9:
            match = False
        if ref is not None and ref.byte_offset != hit.byte_offset:
            match = False
    report.check(match and len(truth) == len(abs_hits.hits) == 2,
                 "archive checkpoint query matches head-to-tail sequential truth "
                 "(windows, relative windows, line/offset)")

    # ---- 4. Sparse checkpoint point-query economics ----------------------
    report.section("4. Sparse checkpoints and point-query read economics")
    daily_entry = archive.catalog.entries["daily-alpha"]
    report.text("daily-alpha: lines=%d interval_rows=%d checkpoints=%d stride=%d"
                % (daily_entry.line_count, daily_entry.interval_count,
                   len(daily_entry.checkpoints), 128))
    report.check(len(daily_entry.checkpoints) < daily_entry.line_count // 4,
                 "checkpoints are sparse (no per-line directory)")
    narrow = archive.query(DAILY_START + 3.0, DAILY_START + 5.0,
                           absolute=True, slice_ids=["daily-alpha"])
    st = narrow.stats
    report.text("narrow query stats: %s" % st.to_dict())
    report.check(len(narrow) == 1 and narrow.first().line_number == 4,
                 "narrow window hits only the special raw=4 row at line 4")
    report.check(st.segments_visited == 1,
                 "point query touches exactly one checkpoint segment")
    report.check(st.lines_scanned < daily_entry.line_count // 2,
                 "query does not re-read the slice from its head "
                 "(scanned %d of %d lines)" % (st.lines_scanned,
                                               daily_entry.line_count))
    report.check(st.payloads_decoded == len(narrow.hits) == 1,
                 "only hit payloads are decoded (%d decoded)"
                 % st.payloads_decoded)

    # ---- 5. Signed catalog correction + old receipts ----------------------
    report.section("5. Directory default-base correction, versions and receipts")
    daily_v1_hit = narrow.first()
    old_token = daily_v1_hit.token
    report.check(daily_v1_hit.base_source == "catalog_default"
                 and daily_v1_hit.base_time_sec == DAILY_DEFAULT_V1
                 and daily_v1_hit.catalog_version_id == "v1",
                 "v1 catalog default base applies to the no-explicit-BaseTime "
                 "daily slice",
                 "base=%s" % daily_v1_hit.base_time_sec)

    v2 = archive.apply_correction(
        {"daily-alpha": DAILY_DEFAULT_V2},
        note="correction: replace directory default base for daily-alpha")
    archive.save_catalog_sidecar(archive_path)
    report.check(v2.version_id == "v2" and bool(v2.signature)
                 and archive.verify_current_version_signature(),
                 "correction v2 is signed")
    v2_result = archive.query(DAILY_DEFAULT_V2 + 3.0, DAILY_DEFAULT_V2 + 5.0,
                              absolute=True, slice_ids=["daily-alpha"])
    v2_hit = v2_result.first()
    report.check(v2_hit is not None and v2_hit.base_time_sec == DAILY_DEFAULT_V2
                 and v2_hit.abs_start_sec == DAILY_DEFAULT_V2 + 4.0
                 and v2_hit.catalog_version_id == "v2",
                 "v2 replacement default shifts the same raw row to "
                 "[%s,%s)" % (DAILY_DEFAULT_V2 + 4.0, DAILY_DEFAULT_V2 + 6.0))

    pinned_v1 = archive.query(DAILY_START + 3.0, DAILY_START + 5.0,
                              absolute=True, version_id="v1",
                              slice_ids=["daily-alpha"])
    report.check(pinned_v1.first() is not None
                 and pinned_v1.first().abs_start_sec == DAILY_START + 4.0
                 and pinned_v1.first().catalog_version_id == "v1",
                 "catalog v1 remains queryable after correction v2")

    reopened_old = archive.reopen_receipt(old_token)
    report.check(reopened_old.abs_start_sec == DAILY_START + 4.0
                 and reopened_old.base_time_sec == DAILY_DEFAULT_V1
                 and reopened_old.catalog_version_id == "v1",
                 "old signed receipt reopens its original v1 interpretation")
    report.check(reopened_old.histogram.get_max_value() == 9999,
                 "reopened receipt decodes the original hit histogram")

    v3 = archive.apply_correction(
        {"daily-alpha": None},
        note="correction: withdraw directory default for daily-alpha")
    archive.save_catalog_sidecar(archive_path)
    v3_result = archive.query(DAILY_START + 3.0, DAILY_START + 5.0,
                              absolute=True, slice_ids=["daily-alpha"])
    v3_hit = v3_result.first()
    report.check(v3_hit is not None and v3_hit.base_source == "deduced"
                 and v3_hit.base_time_sec == DAILY_START,
                 "withdrawn default falls back to the real reader deduction")

    # Cache keys bind identity+position+policy version.
    cache: CheckpointCache = archive.cache
    cp_for_key = daily_entry.checkpoints[1]
    digest_v1, tag_v1 = cache.policy_digest(daily_entry,
                                            archive.catalog.versions["v1"])
    digest_v2, tag_v2 = cache.policy_digest(daily_entry,
                                            archive.catalog.versions["v2"])
    key_v1, _tag_key_v1 = cache.key_for(daily_entry, cp_for_key,
                                        archive.catalog.versions["v1"])
    key_v2, _tag_key_v2 = cache.key_for(daily_entry, cp_for_key,
                                        archive.catalog.versions["v2"])
    report.check(key_v1 != key_v2 and digest_v1 != digest_v2,
                 "checkpoint cache keys/digests differ across base-policy versions",
                 "v1 digest=%s tag=%s | v2 digest=%s tag=%s"
                 % (digest_v1, tag_v1, digest_v2, tag_v2))
    plan_v1 = cache.get(key_v1)
    plan_v2 = cache.get(key_v2)
    report.check(plan_v1 is not None and plan_v2 is not None
                 and plan_v1.abs_range[0] != plan_v2.abs_range[0],
                 "cached routing ranges keep the corrected bases separate "
                 "(v1 segment start=%s, v2 segment start=%s)"
                 % (plan_v1.abs_range[0] if plan_v1 else None,
                    plan_v2.abs_range[0] if plan_v2 else None))

    # Tampered receipt is rejected.
    tampered = old_token[:-4] + ("0000" if not old_token.endswith("0000") else "1111")
    try:
        archive.reopen_receipt(tampered)
        report.check(False, "tampered receipt rejected")
    except Exception:
        report.check(True, "tampered receipt rejected with verification error")

    # ---- 6. Reopen byte archive from sidecar in a fresh archive instance ---
    report.section("6. Byte archive + sidecar reopen (fresh LogArchive)")
    reloaded = LogArchive.open_byte_archive(archive_path,
                                            receipt_key=ACCEPTANCE_KEY)
    report.check(set(reloaded.catalog.entries) ==
                 {"yi", "jia", "bing", "reset", "daily-alpha"},
                 "sidecar catalog restores all five slice identities/ranges")
    reloaded_hit = reloaded.query(93.0, 99.0, absolute=True).first()
    report.check(reloaded_hit is not None and reloaded_hit.slice_id == "yi"
                 and reloaded_hit.abs_start_sec == 94.0,
                 "reopened byte archive answers [93,99] -> 乙")
    reloaded_receipt = reloaded.reopen_receipt(old_token)
    report.check(reloaded_receipt.abs_start_sec == DAILY_START + 4.0
                 and reloaded_receipt.catalog_version_id == "v1",
                 "old receipt verifies and reopens after sidecar reload")
    report.check(reloaded.verify_current_version_signature(),
                 "reloaded signed correction v3 verifies with the key")

    # Direct reopen by original slice + original line via checkpoints.
    direct = reloaded.reopen_line("jia", 5)
    report.check(direct.abs_start_sec == 104.0
                 and direct.histogram.get_max_value() == 1234,
                 "reopen by original slice id + original line 5 -> 甲 histogram")

    # ---- Summary ----------------------------------------------------------
    report.section("ACCEPTANCE SUMMARY")
    if report.failures:
        report.text("RESULT: %d CHECK(S) FAILED: %s"
                    % (len(report.failures), report.failures))
        return 1
    report.text("RESULT: ALL ACCEPTANCE CHECKS PASSED")
    report_path = os.path.join(out_dir, "ACCEPTANCE_REPORT.txt")
    with open(report_path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(report.lines) + "\n")
    print("\nReport written to %s" % report_path)
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default=os.path.join(ROOT, "fixtures", "gsb59970"),
                        help="directory for fixtures and the report")
    args = parser.parse_args(argv)
    return run_acceptance(args.out)


if __name__ == "__main__":
    raise SystemExit(main())
