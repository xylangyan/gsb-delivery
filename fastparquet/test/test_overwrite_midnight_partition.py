"""
Acceptance tests for midnight-timestamp partition replacement in
``fastparquet.writer.overwrite``.

The scenario is a Hive-style local dataset whose partition column is a UTC
midnight timestamp (e.g. ``2026-04-02 00:00:00``). The original writer
creates ISO-style physical directories (``ts=2026-04-02T00:00:00``), while
pandas prints/stringifies the same value with a space (or trims the
midnight time). Overwrite scope must therefore be derived from the physical
partition directories recorded in the existing metadata and encoded with
the writer's own path convention - never by reverse-engineering the
DataFrame's printed time separators.

The module also covers crash/failure atomicity, reader safety at the two
commit checkpoints, batch replay idempotency/conflict handling, and the
continued availability of simple writes and plain append.
"""
import builtins
import json
import os
import threading

import pandas as pd
import pytest

from fastparquet import write, ParquetFile
from fastparquet.writer import (
    overwrite,
    transactional_overwrite,
    BatchConflictError,
    JOURNAL_FILENAME,
    STAGING_DIRNAME,
    data_partition_dirs,
)
from .util import tempdir


APR2 = "2026-04-02 00:00:00"
APR3 = "2026-04-03 00:00:00"
APR4 = "2026-04-04 00:00:00"
ISO_APR2 = "ts=2026-04-02T00:00:00"
ISO_APR3 = "ts=2026-04-03T00:00:00"
ISO_APR4 = "ts=2026-04-04T00:00:00"


def _ts(values, tz=None):
    result = pd.to_datetime(list(values))
    if tz is not None:
        result = result.tz_localize(tz)
    return pd.Series(result)


def _initial_table(path, tz=None):
    df = pd.DataFrame({"ts": _ts([APR2, APR3], tz), "reading": [1, 2]})
    write(path, df, file_scheme="hive", partition_on=["ts"],
          write_index=False, row_group_offsets=0)
    return df


def _replacement_apr2_and_apr4(tz=None):
    """Two new readings for the same UTC Apr-2 midnight plus a new Apr-4."""
    apr2 = pd.DataFrame(
        {"ts": _ts([APR2, APR2], tz), "reading": [10, 11]})
    apr4 = pd.DataFrame({"ts": _ts([APR4], tz), "reading": [4]})
    return pd.concat([apr2, apr4], ignore_index=True)


def _two_partition_replacement(tz=None):
    return pd.DataFrame(
        {"ts": _ts([APR2, APR3], tz), "reading": [20, 30]})


def _day_counts(df):
    days = pd.to_datetime(pd.Series(df["ts"].astype(str)))
    return days.dt.strftime("%Y-%m-%d").value_counts().sort_index().to_dict()


def _values(df):
    return sorted(int(v) for v in df["reading"].tolist())


def _row_group_paths(pf):
    return [rg.columns[0].file_path for rg in pf.row_groups]


def _binary_open_double(fail_predicate=None):
    """Return an ``open_with`` double that delegates to builtins.open.

    ``fail_predicate(path, mode)`` may raise (or return True to raise an
    ``OSError``) to simulate a controlled local file-write failure.
    """
    real_open = builtins.open

    def open_double(path, mode="rb", *args, **kwargs):
        if fail_predicate is not None:
            decision = fail_predicate(str(path), mode)
            if decision is True or (isinstance(decision, BaseException)):
                if isinstance(decision, BaseException):
                    raise decision
                raise OSError("controllable file double failure: %s" % path)
        return real_open(path, mode, *args, **kwargs)

    return open_double


# ---------------------------------------------------------------------------
# 1. The reported scenario: midnight timestamp partition, same-day resubmit
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("tz", [None, "UTC"])
def test_midnight_utc_partition_same_day_replacement(tempdir, tz):
    _initial_table(tempdir, tz=tz)
    batch = _replacement_apr2_and_apr4(tz=tz)
    suffix = "+00:00" if tz == "UTC" else ""
    iso_apr2 = ISO_APR2 + suffix
    iso_apr3 = ISO_APR3 + suffix
    iso_apr4 = ISO_APR4 + suffix

    # Default (legacy) overwrite entry used by the job.
    overwrite(tempdir, batch, row_group_offsets=0)

    reopened = ParquetFile(tempdir)
    result = reopened.to_pandas()
    assert _day_counts(result) == {
        "2026-04-02": 2, "2026-04-03": 1, "2026-04-04": 1}
    # New Apr-2 rows (10, 11), untouched old Apr-3 (2), new Apr-4 (4):
    # the old Apr-2 row (1) must not survive as a third copy.
    assert _values(result) == [2, 4, 10, 11]
    # Row-group order follows the original partition positions: the replaced
    # Apr-2 group continues at the first slot, then the untouched Apr-3 group
    # keeps its position, then the new Apr-4 partition is appended.
    assert result["reading"].tolist() == [10, 11, 2, 4]

    paths = _row_group_paths(reopened)
    assert any(p.startswith(iso_apr2 + "/") for p in paths)
    assert any(p.startswith(iso_apr3 + "/") for p in paths)
    assert any(p.startswith(iso_apr4 + "/") for p in paths)
    # Exactly one row group (two rows) for the replaced Apr-2 partition.
    apr2_rgs = [rg for rg in reopened.row_groups
                if rg.columns[0].file_path.startswith(iso_apr2 + "/")]
    assert len(apr2_rgs) == 1
    assert apr2_rgs[0].num_rows == 2

    # The old Apr-3 physical file is still readable and holds the old value.
    # The legacy merge path may align part file ids with global row-group
    # positions, so resolve the physical file through the real metadata.
    apr3_rgs = [rg for rg in reopened.row_groups
                if rg.columns[0].file_path.startswith(iso_apr3 + "/")]
    assert len(apr3_rgs) == 1
    apr3_file = reopened.row_group_filename(apr3_rgs[0])
    assert os.path.exists(apr3_file)
    assert ParquetFile(apr3_file).to_pandas()["reading"].tolist() == [2]

    # The on-disk directory name is the ISO style the real writer used;
    # nothing may have been created using the DataFrame print separators.
    assert os.path.isdir(os.path.join(tempdir, iso_apr2))
    assert os.path.isdir(os.path.join(tempdir, iso_apr3))
    assert os.path.isdir(os.path.join(tempdir, iso_apr4))
    for root, dirs, _files in os.walk(tempdir):
        for name in dirs:
            if name.startswith("ts="):
                assert " " not in name
                assert "T00:00:00" in name


@pytest.mark.parametrize("tz", [None, "UTC"])
def test_same_scenario_via_write_append_overwrite(tempdir, tz):
    _initial_table(tempdir, tz=tz)
    batch = _replacement_apr2_and_apr4(tz=tz)

    write(tempdir, batch, append="overwrite", row_group_offsets=0)

    result = ParquetFile(tempdir).to_pandas()
    assert _day_counts(result) == {
        "2026-04-02": 2, "2026-04-03": 1, "2026-04-04": 1}
    assert _values(result) == [2, 4, 10, 11]


def test_partition_scope_uses_physical_iso_encoding(tempdir):
    """The new-data keys must encode to the exact existing physical dirs."""
    _initial_table(tempdir)
    pf = ParquetFile(tempdir)
    existing_dirs = {
        rg.columns[0].file_path.rsplit("/", 1)[0] for rg in pf.row_groups}
    assert existing_dirs == {ISO_APR2, ISO_APR3}

    batch = _replacement_apr2_and_apr4()
    target_dirs = data_partition_dirs(batch, list(pf.cats))
    assert target_dirs == {ISO_APR2, ISO_APR4}
    # The broken pandas stringification must not be used as the address.
    assert "ts=2026-04-02" not in target_dirs
    assert "ts=2026-04-02 00:00:00" not in target_dirs
    assert ISO_APR2 in existing_dirs and ISO_APR2 in target_dirs


def test_adjacent_prefix_partition_is_not_deleted(tempdir):
    """Exact directory matching must not remove a neighbouring partition."""
    df = pd.DataFrame({
        "day": ["2026-04-02", "2026-04-02", "2026-04-02-late"],
        "v": [1, 2, 3],
    })
    write(tempdir, df, file_scheme="hive", partition_on=["day"],
          write_index=False, row_group_offsets=0)
    # Replace only the exact ``day=2026-04-02`` partition.
    replacement = pd.DataFrame({"day": ["2026-04-02"], "v": [99]})
    overwrite(tempdir, replacement, row_group_offsets=0)

    result = ParquetFile(tempdir).to_pandas()
    by_day = dict(zip(result["day"].astype(str), result["v"].tolist()))
    assert by_day["2026-04-02"] == 99
    assert by_day["2026-04-02-late"] == 3
    assert os.path.isdir(os.path.join(tempdir, "day=2026-04-02-late"))
    late_rgs = [rg for rg in ParquetFile(tempdir).row_groups
                if rg.columns[0].file_path.startswith("day=2026-04-02-late/")]
    assert len(late_rgs) == 1
    late_file = ParquetFile(tempdir).row_group_filename(late_rgs[0])
    assert os.path.exists(late_file)
    assert ParquetFile(late_file).to_pandas()["v"].tolist() == [3]


# ---------------------------------------------------------------------------
# 2. Other time indexes / plain writes and appends keep working
# ---------------------------------------------------------------------------

def test_datetime_index_and_plain_append_and_simple_scheme(tempdir):
    # A DataFrame with a datetime INDEX (not a partition column) written to
    # a Hive directory round-trips as before; the overwrite fix does not
    # touch index handling.
    idx = pd.date_range("2026-04-02", periods=3, freq="D", tz="UTC")
    df = pd.DataFrame({"reading": [1, 2, 3]}, index=idx)
    df.index.name = "event_time"
    write(tempdir, df, file_scheme="hive", row_group_offsets=0)
    back = ParquetFile(tempdir).to_pandas()
    assert back.index.name == "event_time"
    assert pd.DatetimeIndex(back.index).tz is not None
    assert list(pd.to_datetime(back.index, utc=True)) == list(
        df.index.tz_convert("UTC"))
    assert back["reading"].tolist() == [1, 2, 3]

    # Ordinary single-file (simple scheme) write with a datetime index and
    # plain append keep working.
    simple_fn = os.path.join(tempdir, "simple_index.parquet")
    sdf = pd.DataFrame(
        {"reading": [7, 8]},
        index=pd.date_range("2026-04-02", periods=2, freq="D", tz="UTC"))
    sdf.index.name = "event_time"
    write(simple_fn, sdf, file_scheme="simple")
    extra = pd.DataFrame(
        {"reading": [9]},
        index=pd.date_range("2026-04-05", periods=1, freq="D", tz="UTC"))
    extra.index.name = "event_time"
    write(simple_fn, extra, append=True)
    appended = ParquetFile(simple_fn).to_pandas()
    assert sorted(appended["reading"].tolist()) == [7, 8, 9]
    assert len(appended.index) == 3

    # Simple-scheme write of a timestamp column (no index) also still works.
    simple_col = os.path.join(tempdir, "simple_column.parquet")
    write(simple_col, pd.DataFrame({"ts": _ts([APR2, APR3]), "v": [7, 8]}),
          file_scheme="simple", write_index=False)
    assert ParquetFile(simple_col).to_pandas()["v"].tolist() == [7, 8]


# ---------------------------------------------------------------------------
# 3. Two-partition batch where the later new row-group write fails
# ---------------------------------------------------------------------------

def _run_failing_two_partition_batch(tempdir, use_engine=True, batch_id="BFAIL"):
    _initial_table(tempdir)
    two = _two_partition_replacement()
    real_open = builtins.open

    def fail_predicate(path, mode):
        # The second target partition (Apr-3) new artifact fails to write.
        return ("w" in mode and ISO_APR3 in path
                and (STAGING_DIRNAME in path or use_engine is False))

    double = _binary_open_double(fail_predicate)
    kwargs = dict(row_group_offsets=0, open_with=double)
    if use_engine:
        kwargs.update(batch_id=batch_id)
    with pytest.raises(OSError, match="file double failure"):
        overwrite(tempdir, two, **kwargs)


def test_two_partition_write_failure_leaves_previous_version(tempdir):
    _run_failing_two_partition_batch(tempdir, use_engine=True)

    # The reopenable formal table is still the complete previous version.
    result = ParquetFile(tempdir).to_pandas()
    assert _values(result) == [1, 2]
    assert _day_counts(result) == {"2026-04-02": 1, "2026-04-03": 1}

    # The Apr-3 physical file of the previous version is readable.
    apr3_file = os.path.join(tempdir, ISO_APR3, "part.0.parquet")
    assert os.path.exists(apr3_file)
    assert ParquetFile(apr3_file).to_pandas()["reading"].tolist() == [2]

    # The journal plus the actual staging files show which submission did
    # not land: Apr-2's artifact is present, Apr-3's is missing.
    journal_path = os.path.join(tempdir, JOURNAL_FILENAME)
    assert os.path.exists(journal_path)
    journal = json.load(open(journal_path, encoding="utf-8"))
    record = journal["batches"]["BFAIL"]
    assert record["status"] == "failed"
    staged_partitions = {item["partition"] for item in record["staged_files"]}
    assert staged_partitions == {ISO_APR2}
    staging_root = os.path.join(tempdir, STAGING_DIRNAME, "BFAIL")
    leftover = []
    for root, _dirs, files in os.walk(staging_root):
        for name in files:
            leftover.append(os.path.relpath(os.path.join(root, name), tempdir))
    assert any(ISO_APR2 in p for p in leftover)
    assert not any(ISO_APR3 in p for p in leftover)


def test_legacy_overwrite_failure_with_file_double_is_atomic(tempdir):
    # Same guarantee through the original merge path (no batch/hooks): the
    # formal _metadata is only rewritten after all new groups are written.
    _run_failing_two_partition_batch(tempdir, use_engine=False)

    result = ParquetFile(tempdir).to_pandas()
    assert _values(result) == [1, 2]
    apr3_file = os.path.join(tempdir, ISO_APR3, "part.0.parquet")
    assert ParquetFile(apr3_file).to_pandas()["reading"].tolist() == [2]

    # The first group's new artifact may be on disk as an orphan, but the
    # old Apr-2 file and both old metadata versions remain consistent.
    assert os.path.exists(os.path.join(tempdir, ISO_APR2, "part.0.parquet"))
    metadata = ParquetFile(tempdir)
    assert sorted(metadata.to_pandas()["reading"].tolist()) == [1, 2]


# ---------------------------------------------------------------------------
# 4. Replacement action: interruption at the two commit checkpoints
# ---------------------------------------------------------------------------

class _Interrupt(Exception):
    pass


@pytest.mark.parametrize("checkpoint", ["first_group", "before_metadata"])
def test_interruption_keeps_old_reader_and_complete_versions(
        tempdir, checkpoint):
    _initial_table(tempdir)
    two = _two_partition_replacement()

    # A reader holding the old metadata before the replacement starts.
    old_reader = ParquetFile(tempdir)

    phases_seen = []

    def hook(phase, context):
        phases_seen.append(phase)
        if checkpoint == "first_group" and phase == "group_staged" \
                and context["group_index"] == 0:
            # Right after the first replacement group's new file landed,
            # before any metadata switch or old-file removal.
            raise _Interrupt("interrupt after first group")
        if checkpoint == "before_metadata" and phase == "before_metadata_publish":
            # New metadata is staged; the atomic _metadata switch has not
            # happened yet.
            raise _Interrupt("interrupt before metadata publish")

    with pytest.raises(_Interrupt):
        overwrite(tempdir, two, row_group_offsets=0,
                  batch_id="BINT-" + checkpoint, hooks=hook)

    # The reader holding old metadata still reads the complete old table.
    assert sorted(old_reader.to_pandas()["reading"].tolist()) == [1, 2]

    # A fresh reopen sees exactly the complete previous version.
    reopened = ParquetFile(tempdir).to_pandas()
    assert _values(reopened) == [1, 2]
    assert _day_counts(reopened) == {"2026-04-02": 1, "2026-04-03": 1}

    # No committed batch record exists; staging evidence remains.
    journal = json.load(open(os.path.join(tempdir, JOURNAL_FILENAME),
                              encoding="utf-8"))
    record = journal["batches"]["BINT-" + checkpoint]
    assert record["status"] != "committed"
    assert os.path.isdir(os.path.join(tempdir, STAGING_DIRNAME,
                                      record["token"]))

    # The interrupted batch can be retried with the same id and content and
    # then commits the complete new table.
    overwrite(tempdir, two, row_group_offsets=0,
              batch_id="BINT-" + checkpoint)
    final = ParquetFile(tempdir)
    assert _values(final.to_pandas()) == [20, 30]
    assert _row_group_paths(final) == [
        ISO_APR2 + "/part.0.parquet", ISO_APR3 + "/part.0.parquet"]


def test_old_metadata_reader_reads_full_old_table_while_writer_blocked(tempdir):
    """Concurrency-style check: block the writer after group 1 lands and let
    an old-metadata reader read the whole old table before releasing it."""
    _initial_table(tempdir)
    two = _two_partition_replacement()
    old_reader = ParquetFile(tempdir)

    entered = threading.Event()
    release = threading.Event()
    errors = []

    def hook(phase, context):
        if phase == "group_staged" and context["group_index"] == 0:
            entered.set()
            if not release.wait(timeout=15):
                errors.append("hook timed out")

    def run():
        try:
            overwrite(tempdir, two, row_group_offsets=0,
                      batch_id="BCONC", hooks=hook)
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert entered.wait(timeout=10)
        # Writer is paused between the first new file and metadata switch;
        # the old reader must still see the complete previous table.
        assert sorted(old_reader.to_pandas()["reading"].tolist()) == [1, 2]
    finally:
        release.set()
        worker.join(timeout=30)
    assert not worker.is_alive()
    assert not errors, errors

    final = ParquetFile(tempdir)
    assert final.to_pandas()["reading"].tolist() == [20, 30]
    assert _row_group_paths(final) == [
        ISO_APR2 + "/part.0.parquet", ISO_APR3 + "/part.0.parquet"]


def test_successful_two_partition_replacement_keeps_physical_paths_and_order(
        tempdir):
    _initial_table(tempdir)
    two = _two_partition_replacement()
    result_pf = transactional_overwrite(
        tempdir, two, row_group_offsets=0, batch_id="BTWO")

    pf = ParquetFile(tempdir)
    # Both replaced partitions occupy the same physical addresses as the
    # original submission (per-partition part.0 names in ISO directories).
    assert _row_group_paths(pf) == [
        ISO_APR2 + "/part.0.parquet", ISO_APR3 + "/part.0.parquet"]
    # Row-group order follows the original partition positions; values are
    # the new submission in that order.
    assert pf.to_pandas()["reading"].tolist() == [20, 30]
    assert result_pf is not None

    # No staging tree or journal tmp leftovers; journal marks committed.
    assert not os.path.exists(os.path.join(tempdir, STAGING_DIRNAME))
    journal = json.load(open(os.path.join(tempdir, JOURNAL_FILENAME),
                              encoding="utf-8"))
    assert journal["batches"]["BTWO"]["status"] == "committed"


# ---------------------------------------------------------------------------
# 5. Caller batch number: replay idempotency and same-id/different-content
# ---------------------------------------------------------------------------

def _snapshot_files(path):
    snapshot = {}
    for root, _dirs, files in os.walk(path):
        for name in files:
            full = os.path.join(root, name)
            snapshot[os.path.relpath(full, path)] = builtins.open(
                full, "rb").read()
    return snapshot


def test_batch_replay_same_id_same_content_is_noop(tempdir):
    _initial_table(tempdir)
    batch = _replacement_apr2_and_apr4()

    overwrite(tempdir, batch, row_group_offsets=0, batch_id="BATCH-1")
    before = _snapshot_files(tempdir)
    rows_before = len(ParquetFile(tempdir).to_pandas())

    # Replay through the public write(append='overwrite') entry as well.
    write(tempdir, batch, append="overwrite", row_group_offsets=0,
          batch_id="BATCH-1")

    after = _snapshot_files(tempdir)
    assert before == after
    assert len(ParquetFile(tempdir).to_pandas()) == rows_before == 4
    assert _values(ParquetFile(tempdir).to_pandas()) == [2, 4, 10, 11]


def test_batch_same_id_different_content_is_conflict(tempdir):
    _initial_table(tempdir)
    batch = _replacement_apr2_and_apr4()
    overwrite(tempdir, batch, row_group_offsets=0, batch_id="BATCH-2")
    before = _snapshot_files(tempdir)

    changed = batch.copy()
    changed["reading"] = changed["reading"] + 1000
    with pytest.raises(BatchConflictError, match="different input content"):
        overwrite(tempdir, changed, row_group_offsets=0, batch_id="BATCH-2")

    # The committed table and every file are untouched by the rejected batch.
    assert _snapshot_files(tempdir) == before
    assert _values(ParquetFile(tempdir).to_pandas()) == [2, 4, 10, 11]


def test_batch_id_alias_and_explicit_hash(tempdir):
    _initial_table(tempdir)
    batch = _two_partition_replacement()
    # ``batch`` is an alias for ``batch_id``; explicit content hash is honoured.
    overwrite(tempdir, batch, row_group_offsets=0, batch="ALIAS-1",
              content_hash="caller-supplied-hash")
    journal = json.load(open(os.path.join(tempdir, JOURNAL_FILENAME),
                              encoding="utf-8"))
    assert journal["batches"]["ALIAS-1"]["content_hash"] == \
        "caller-supplied-hash"
    assert _values(ParquetFile(tempdir).to_pandas()) == [20, 30]
    # Same alias + same explicit hash replays as a no-op.
    overwrite(tempdir, batch, row_group_offsets=0, batch="ALIAS-1",
              content_hash="caller-supplied-hash")
    assert _values(ParquetFile(tempdir).to_pandas()) == [20, 30]
