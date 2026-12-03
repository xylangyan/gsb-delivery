'''
Acceptance tests for the GSB1109-PERSONAL-59970 multi-slice archive layer
(``hdrh.archive``).

Every numeric scenario from the task statement is encoded here: the three
required short slices, the [93,99] start window, the third slice's derived
base, equal relative coordinates across slices, BaseTime reset pairs
cross-checked against head-to-tail HistogramLogReader truth, sparse
checkpoint economics, signed corrections/old receipts and identity/position
cache binding, and the concatenated byte-archive round trip.
'''
import hashlib
import os

import pytest

from hdrh.histogram import HdrHistogram
from hdrh.log import HistogramLogReader, HistogramLogWriter
from hdrh.archive import (
    CatalogVersionError,
    CheckpointCache,
    LogArchive,
    ReceiptVerificationError,
    SliceIdentityMismatch,
    sequential_truth,
)

KEY = b"gsb1109-59970-test-key"


# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------

def payload(value):
    histogram = HdrHistogram(1, 10_000_000, 3)
    histogram.record_value(value)
    return histogram.encode().decode("utf-8")


def header_lines(start=None, base=None):
    lines = ["#[Histogram log format version 1.2]"]
    if start is not None:
        lines.append("#[StartTime: %f (seconds since epoch), test]" % float(start))
    if base is not None:
        lines.append("#[BaseTime: %f (seconds since epoch)]" % float(base))
    lines.append('"StartTimestamp","Interval_Length","Interval_Max",'
                 '"Interval_Compressed_Histogram"')
    return lines


def interval(raw, length, value, tag=None):
    prefix = ("Tag=%s," % tag) if tag else ""
    return "%s%f,%f,%f,%s" % (prefix, raw, length, 100.0, payload(value))


def write_log(path, lines):
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
    return path


@pytest.fixture
def short_slices(tmp_path):
    jia = write_log(tmp_path / "jia.log",
                    header_lines(100, 100) + [interval(4, 2, 1234)])
    yi = write_log(tmp_path / "yi.log",
                   header_lines(90, 90) + [interval(4, 2, 4321)])
    bing = write_log(tmp_path / "bing.log",
                     header_lines(1700000000, None) + [interval(4, 2, 7777)])
    reset = write_log(
        tmp_path / "reset.log",
        header_lines(100, 100) + [
            interval(4, 2, 111, tag="before-reset"),
            "#[BaseTime: %f (seconds since epoch)]" % 200.0,
            interval(4, 2, 222, tag="after-reset"),
        ])
    return {"jia": str(jia), "yi": str(yi), "bing": str(bing),
            "reset": str(reset), "dir": str(tmp_path)}


def build_daily(path, start=1_700_000_000.0, rows=600, stride=64):
    lines = header_lines(start, None)
    lines.append(interval(4, 2, 9999, tag="daily-special"))
    for index in range(rows):
        lines.append(interval(1000 + index, 1, 100 + index))
    return write_log(path, lines)


# ---------------------------------------------------------------------------
# Required numeric scenarios
# ---------------------------------------------------------------------------

def test_required_three_slices_windows(short_slices):
    archive = LogArchive.from_log_files(
        [short_slices["jia"], short_slices["yi"], short_slices["bing"]],
        slice_ids=["jia", "yi", "bing"], receipt_key=KEY)

    window = archive.query(93, 99, absolute=True)
    assert len(window) == 1
    hit = window.first()
    assert hit.slice_id == "yi"
    assert (hit.abs_start_sec, hit.abs_end_sec) == (94.0, 96.0)
    assert hit.line_number == 5
    assert hit.base_time_sec == 90.0
    assert hit.base_source == "explicit"
    assert hit.histogram.total_count == 1
    assert hit.histogram.get_max_value() == 4323

    jia = archive.query(104, 104, absolute=True, slice_ids=["jia"]).first()
    assert jia is not None
    assert (jia.abs_start_sec, jia.abs_end_sec) == (104.0, 106.0)
    assert jia.line_number == 5
    assert jia.base_time_sec == 100.0
    assert jia.base_source == "explicit"
    assert jia.histogram.get_max_value() == 1234

    bing = archive.query(1_700_000_004, 1_700_000_004,
                         absolute=True, slice_ids=["bing"]).first()
    assert bing is not None
    assert (bing.abs_start_sec, bing.abs_end_sec) == (
        1_700_000_004.0, 1_700_000_006.0)
    assert bing.base_time_sec == 1_700_000_000.0
    assert bing.base_source == "deduced"
    assert bing.line_number == 4
    assert bing.histogram.get_max_value() == 7779

    # The catalog records each slice's real begin/end extent.
    assert archive.catalog.entries["jia"].real_abs_extent() == (104.0, 106.0)
    assert archive.catalog.entries["yi"].real_abs_extent() == (94.0, 96.0)
    assert archive.catalog.entries["bing"].real_abs_extent() == (
        1_700_000_004.0, 1_700_000_006.0)
    assert archive.catalog.entries["jia"].real_rel_extent() == (4.0, 6.0)


def test_third_slice_does_not_inherit_previous_base(short_slices):
    # Same catalog, jia declared first with BaseTime 100; bing has no BaseTime.
    archive = LogArchive.from_log_files(
        [short_slices["jia"], short_slices["bing"]],
        slice_ids=["jia", "bing"], receipt_key=KEY)

    wrong_window = archive.query(104, 106, absolute=True, slice_ids=["bing"])
    assert len(wrong_window) == 0

    correct = archive.query(1_700_000_004, 1_700_000_004,
                            absolute=True, slice_ids=["bing"])
    assert len(correct) == 1
    assert correct.first().base_time_sec == 1_700_000_000.0

    # A fresh archive containing only bing derives the same base.
    solo = LogArchive.from_log_files([short_slices["bing"]],
                                     slice_ids=["bing"], receipt_key=KEY)
    solo_hit = solo.query(1_700_000_004, 1_700_000_004,
                          absolute=True).first()
    assert solo_hit.base_time_sec == 1_700_000_000.0


def test_equal_relative_values_across_slices(short_slices):
    archive = LogArchive.from_log_files(
        [short_slices["jia"], short_slices["yi"]],
        slice_ids=["jia", "yi"], receipt_key=KEY)
    result = archive.query_relative(4, 4)
    assert {hit.slice_id for hit in result.hits} == {"jia", "yi"}
    for hit in result.hits:
        assert (hit.rel_start_sec, hit.rel_end_sec) == (4.0, 6.0)
    assert {hit.abs_start_sec for hit in result.hits} == {104.0, 94.0}


def test_unsorted_slice_order_does_not_matter(short_slices):
    # Catalog insertion order is jia then yi (absolute ranges 104 vs 94).
    archive = LogArchive.from_log_files(
        [short_slices["jia"], short_slices["yi"]],
        slice_ids=["jia", "yi"], receipt_key=KEY)
    result = archive.query(93, 99, absolute=True)
    assert [h.slice_id for h in result.hits] == ["yi"]
    assert result.stats.slices_considered == 2


def test_directory_open_and_sequential_reader_still_works(short_slices):
    archive = LogArchive.open_directory(short_slices["dir"], receipt_key=KEY)
    basenames = {os.path.basename(e.identity.path or "")
                 for e in archive.catalog.entries.values()}
    assert basenames == {"jia.log", "yi.log", "bing.log", "reset.log"}
    assert all(len(e.checkpoints) >= 1 for e in archive.catalog.entries.values())

    # The untouched HistogramLogReader reads each standalone slice head-to-tail.
    truth = sequential_truth(short_slices["jia"])
    assert len(truth) == 1
    assert (truth[0].abs_start_sec, truth[0].abs_end_sec) == (104.0, 106.0)
    assert truth[0].line_number == 5
    truth_yi = sequential_truth(short_slices["yi"])
    assert (truth_yi[0].abs_start_sec, truth_yi[0].abs_end_sec) == (94.0, 96.0)


# ---------------------------------------------------------------------------
# Provenance / receipts
# ---------------------------------------------------------------------------

def test_reopen_by_line_and_signed_receipt(short_slices):
    archive = LogArchive.from_log_files(
        [short_slices["jia"]], slice_ids=["jia"], receipt_key=KEY)
    hit = archive.query(104, 104, absolute=True).first()
    assert hit.token
    assert hit.line_number == 5
    assert hit.byte_offset > 0
    # The stored offset points at the original interval line start.
    with open(short_slices["jia"], "rb") as handle:
        handle.seek(hit.byte_offset)
        assert handle.readline().startswith(b"4.000000,2.000000")

    reopened = archive.reopen_receipt(hit.token)
    assert reopened.slice_id == "jia"
    assert reopened.line_number == 5
    assert (reopened.abs_start_sec, reopened.abs_end_sec) == (104.0, 106.0)
    assert reopened.histogram.total_count == 1
    assert reopened.histogram.get_max_value() == 1234
    assert reopened.token == hit.token

    by_line = archive.reopen_line("jia", 5)
    assert by_line.line_number == 5
    assert by_line.histogram.get_max_value() == 1234
    assert by_line.abs_start_sec == 104.0


def test_tampered_receipt_and_mutated_line_are_rejected(tmp_path, short_slices):
    archive = LogArchive.from_log_files(
        [short_slices["jia"]], slice_ids=["jia"], receipt_key=KEY)
    token = archive.query(104, 104, absolute=True).first().token
    bad_body = ("B" if token[0] != "B" else "C") + token[1:]
    with pytest.raises(ReceiptVerificationError):
        archive.reopen_receipt(bad_body)

    # Mutate one base64 character of the original interval line in place.
    path = short_slices["jia"]
    original = open(path, encoding="utf-8").read()
    payload_start = original.index("HISTF")
    mutated = original[:payload_start + 20] + \
        ("A" if original[payload_start + 20] != "A" else "B") + \
        original[payload_start + 21:]
    write_log(path, mutated.splitlines())

    fresh = LogArchive.from_log_files([path], slice_ids=["jia"], receipt_key=KEY)
    # Catalog identity changed; an old receipt against the old archive key is
    # still validly signed but its line hash/identity no longer binds.
    with pytest.raises((SliceIdentityMismatch, ReceiptVerificationError)):
        fresh.reopen_receipt(token)


# ---------------------------------------------------------------------------
# BaseTime reset pair vs sequential truth
# ---------------------------------------------------------------------------

def test_reset_pair_windows_match_sequential_truth(short_slices):
    archive = LogArchive.from_log_files(
        [short_slices["reset"]], slice_ids=["reset"],
        checkpoint_stride=64, receipt_key=KEY)
    entry = archive.catalog.entries["reset"]

    rewrite = [cp for cp in entry.checkpoints if cp.line_number == 6]
    assert rewrite, "checkpoint must sit exactly on the BaseTime=200 line"
    cp_rewrite = rewrite[0]
    assert cp_rewrite.state.base_time_sec == 100.0
    with open(short_slices["reset"], "rb") as handle:
        handle.seek(cp_rewrite.byte_offset)
        assert handle.readline().startswith(b"#[BaseTime: 200.000000")
    rewrite_event = [e for e in entry.explicit_base_events
                     if e.value_sec == 200.0][0]
    assert rewrite_event.line_number == 6
    assert rewrite_event.byte_offset == cp_rewrite.byte_offset

    abs_hits = archive.query(0, 10 ** 12, absolute=True).hits
    rel_hits = archive.query_relative(0, 10 ** 12).hits
    assert [(h.line_number, h.base_time_sec) for h in abs_hits] == [
        (5, 100.0), (7, 200.0)]
    assert [(h.abs_start_sec, h.abs_end_sec) for h in abs_hits] == [
        (104.0, 106.0), (204.0, 206.0)]
    assert [(h.rel_start_sec, h.rel_end_sec) for h in rel_hits] == [
        (4.0, 6.0), (104.0, 106.0)]
    assert [h.base_source for h in abs_hits] == ["explicit", "explicit"]
    assert [h.histogram.get_max_value() for h in abs_hits] == [111, 222]
    assert [h.tag for h in abs_hits] == ["before-reset", "after-reset"]
    assert entry.real_abs_extent() == (104.0, 206.0)
    assert entry.real_rel_extent() == (4.0, 106.0)

    truth = sequential_truth(short_slices["reset"], first_start_sec=100.0)
    assert [(t.line_number, t.abs_start_sec, t.abs_end_sec) for t in truth] == [
        (5, 104.0, 106.0), (7, 204.0, 206.0)]
    assert [(t.rel_start_sec, t.rel_end_sec) for t in truth] == [
        (4.0, 6.0), (104.0, 106.0)]
    truth_by_line = {t.line_number: t for t in truth}
    for hit in abs_hits:
        ref = truth_by_line[hit.line_number]
        assert hit.byte_offset == ref.byte_offset
        assert hit.line_number == ref.line_number


# ---------------------------------------------------------------------------
# Sparse checkpoints / query economics
# ---------------------------------------------------------------------------

def test_sparse_checkpoint_point_query_economics(tmp_path):
    path = build_daily(tmp_path / "daily.log", rows=600, stride=64)
    archive = LogArchive.from_log_files([str(path)], slice_ids=["daily"],
                                        checkpoint_stride=64, receipt_key=KEY)
    entry = archive.catalog.entries["daily"]
    assert entry.line_count == 604  # version + StartTime + legend + 601 rows
    assert entry.interval_count == 601
    assert len(entry.checkpoints) < 20
    assert all(cp.end_line_number > cp.line_number for cp in entry.checkpoints)

    result = archive.query(1_700_000_003, 1_700_000_005,
                           absolute=True, slice_ids=["daily"])
    assert len(result) == 1
    assert result.first().line_number == 4
    stats = result.stats
    assert stats.segments_visited == 1
    assert stats.lines_scanned < entry.line_count // 2
    assert stats.payloads_decoded == 1
    assert stats.interval_lines_seen <= 64 + 3


def test_checkpoint_resume_after_rewrite_uses_new_base(tmp_path):
    # Long slice where a stride checkpoint boundary could land near a rewrite;
    # the header-triggered checkpoint on the rewrite line must replay it.
    lines = header_lines(1000, 1000)
    lines.append(interval(10, 1, 1))
    for index in range(200):
        lines.append(interval(20 + index, 1, index))
    lines.append("#[BaseTime: %f (seconds since epoch)]" % 5000.0)
    lines.append(interval(4, 2, 4242))  # same raw 4, new base
    path = write_log(tmp_path / "rewrite-long.log", lines)
    archive = LogArchive.from_log_files([str(path)], slice_ids=["r"],
                                        checkpoint_stride=64, receipt_key=KEY)
    hits = archive.query(0, 10 ** 12, absolute=True, slice_ids=["r"]).hits
    special = [h for h in hits if h.abs_start_sec == 5004.0]
    assert len(special) == 1
    assert special[0].base_time_sec == 5000.0
    assert special[0].histogram.total_count == 1
    assert special[0].histogram.get_mean_value() == pytest.approx(4242.0)


# ---------------------------------------------------------------------------
# Corrections / versions / cache binding
# ---------------------------------------------------------------------------

def test_correction_replace_withdraw_receipts_and_cache_binding(tmp_path):
    path = build_daily(tmp_path / "daily.log", rows=200, stride=64)
    key = KEY
    archive = LogArchive.from_log_files(
        [str(path)], slice_ids=["daily-alpha"], checkpoint_stride=64,
        receipt_key=key, catalog_defaults={"daily-alpha": 1_700_000_000.0})

    v1 = archive.query(1_700_000_003, 1_700_000_005,
                       absolute=True, slice_ids=["daily-alpha"])
    old_hit = v1.first()
    assert old_hit.base_source == "catalog_default"
    assert old_hit.base_time_sec == 1_700_000_000.0
    assert old_hit.catalog_version_id == "v1"
    old_token = old_hit.token

    v2 = archive.apply_correction({"daily-alpha": 1_700_001_000.0},
                                  note="replace default")
    assert v2.version_id == "v2" and v2.signature
    assert archive.verify_current_version_signature()

    v2_hit = archive.query(1_700_001_003, 1_700_001_005,
                           absolute=True, slice_ids=["daily-alpha"]).first()
    assert v2_hit.base_time_sec == 1_700_001_000.0
    assert v2_hit.abs_start_sec == 1_700_001_004.0
    assert v2_hit.catalog_version_id == "v2"

    pinned = archive.query(1_700_000_003, 1_700_000_005,
                          absolute=True, version_id="v1",
                          slice_ids=["daily-alpha"]).first()
    assert pinned.abs_start_sec == 1_700_000_004.0
    assert pinned.catalog_version_id == "v1"

    reopened = archive.reopen_receipt(old_token)
    assert reopened.abs_start_sec == 1_700_000_004.0
    assert reopened.base_time_sec == 1_700_000_000.0
    assert reopened.catalog_version_id == "v1"
    assert reopened.histogram.get_max_value() == 9999

    v3 = archive.apply_correction({"daily-alpha": None}, note="withdraw")
    assert v3.version_id == "v3"
    withdrawn = archive.query(1_700_000_003, 1_700_000_005,
                              absolute=True, slice_ids=["daily-alpha"]).first()
    assert withdrawn.base_source == "deduced"
    assert withdrawn.base_time_sec == 1_700_000_000.0

    # Cache keys bind slice identity + checkpoint position + policy version.
    entry = archive.catalog.entries["daily-alpha"]
    cp = entry.checkpoints[1]
    cache: CheckpointCache = archive.cache
    digest_v1, _ = cache.policy_digest(entry, archive.catalog.versions["v1"])
    digest_v2, _ = cache.policy_digest(entry, archive.catalog.versions["v2"])
    key_v1, _ = cache.key_for(entry, cp, archive.catalog.versions["v1"])
    key_v2, _ = cache.key_for(entry, cp, archive.catalog.versions["v2"])
    assert digest_v1 != digest_v2 and key_v1 != key_v2
    plan_v1 = cache.get(key_v1)
    plan_v2 = cache.get(key_v2)
    assert plan_v1 and plan_v2
    assert plan_v1.abs_range[0] == 1_700_000_004.0
    assert plan_v2.abs_range[0] == 1_700_001_004.0

    with pytest.raises(CatalogVersionError):
        archive.query(0, 1, version_id="does-not-exist")


def test_correction_never_overrides_explicit_base(short_slices):
    archive = LogArchive.from_log_files(
        [short_slices["reset"]], slice_ids=["reset"], receipt_key=KEY,
        catalog_defaults={"reset": 42.0})
    archive.apply_correction({"reset": 7.0})
    hits = archive.query(0, 10 ** 12, absolute=True).hits
    assert [h.base_time_sec for h in hits] == [100.0, 200.0]
    assert all(h.base_source == "explicit" for h in hits)


# ---------------------------------------------------------------------------
# Byte archive + sidecar
# ---------------------------------------------------------------------------

def test_byte_archive_roundtrip_and_sidecar(tmp_path, short_slices):
    archive_path = str(tmp_path / "archive" / "gsb.bin")
    os.makedirs(os.path.dirname(archive_path), exist_ok=True)
    ordered = ["yi", "jia", "bing"]
    built = LogArchive.build_byte_archive(
        archive_path,
        [short_slices[s] for s in ordered],
        slice_ids=ordered, checkpoint_stride=64, receipt_key=KEY,
        catalog_defaults={"bing": 1_700_000_000.0})

    # Each byte range is exactly the original standalone slice bytes.
    for sid in ordered:
        source = built.sources[sid]
        with source.open_binary() as stream:
            ranged_bytes = stream.read()
        with open(short_slices[sid], "rb") as handle:
            original_bytes = handle.read()
        assert ranged_bytes == original_bytes
        assert hashlib.sha256(ranged_bytes).hexdigest() == \
            built.catalog.entries[sid].identity.sha256

    result = built.query(93, 99, absolute=True)
    assert result.first().slice_id == "yi"
    token = result.first().token

    built.apply_correction({"bing": 1_700_001_000.0}, note="byte-archive correction")
    built.save_catalog_sidecar(archive_path)

    reloaded = LogArchive.open_byte_archive(archive_path, receipt_key=KEY)
    assert set(reloaded.catalog.entries) == set(ordered)
    assert reloaded.catalog.current_version_id == "v2"
    assert reloaded.verify_current_version_signature()

    assert reloaded.query(93, 99, absolute=True).first().slice_id == "yi"
    old = reloaded.reopen_receipt(token)
    assert old.slice_id == "yi" and old.abs_start_sec == 94.0

    bing_v2 = reloaded.query(1_700_001_003, 1_700_001_005,
                             absolute=True, slice_ids=["bing"]).first()
    assert bing_v2.abs_start_sec == 1_700_001_004.0
    bing_v1 = reloaded.query(1_700_000_003, 1_700_000_005,
                             absolute=True, version_id="v1",
                             slice_ids=["bing"]).first()
    assert bing_v1.abs_start_sec == 1_700_000_004.0

    direct = reloaded.reopen_line("jia", 5)
    assert direct.abs_start_sec == 104.0


# ---------------------------------------------------------------------------
# The fixed real writer path
# ---------------------------------------------------------------------------

def test_histogram_log_writer_start_time_and_reader_roundtrip(tmp_path):
    path = tmp_path / "written.log"
    histogram = HdrHistogram(1, 10_000_000, 3)
    histogram.record_value(2024)
    with open(path, "w", encoding="utf-8") as handle:
        writer = HistogramLogWriter(handle)
        writer.output_log_format_version()
        writer.output_start_time(100_000)  # 100 seconds in msec
        writer.output_base_time(100_000)
        writer.output_legend()
        writer.output_interval_histogram(histogram,
                                         start_time_stamp_sec=4.0,
                                         end_time_stamp_sec=6.0)
    text = path.read_text(encoding="utf-8")
    assert "#[StartTime: 100.000000" in text
    assert "#[BaseTime: 100.000000" in text

    reader = HistogramLogReader(str(path), HdrHistogram(1, 10_000_000, 3))
    read = reader.get_next_interval_histogram(0.0, float("inf"), absolute=True)
    reader.close()
    assert read is not None
    assert read.get_start_time_stamp() == pytest.approx(104_000.0)
    assert read.get_end_time_stamp() == pytest.approx(106_000.0)
    assert read.get_max_value() == 2024
