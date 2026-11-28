import json
import os
import struct
import tempfile
from pathlib import Path

import numpy as np

from npy_append_array import (
    NpyAppendArray,
    PairedBatchWriter,
    BatchRecoveryError,
    recover_pair,
    open_published_view,
    list_published,
    inspect_npy,
)

tmpdir = Path(tempfile.mkdtemp(prefix="npaa-batch-"))
feature_path = tmpdir / "features.npy"
source_path = tmpdir / "sources.npy"
journal_path = Path(str(feature_path) + ".journal.json")
view_path = Path(str(feature_path) + ".view.json")

FEATURE_COLS = 3
SOURCE_ROWS = 2
ID_COLUMN = 0


def make_batch(item_ids, seed=0):
    count = len(item_ids)
    features = np.zeros((count, FEATURE_COLS), dtype=np.int64)
    features[:, ID_COLUMN] = item_ids
    features[:, 1:] = np.arange(
        seed, seed + count * (FEATURE_COLS - 1)
    ).reshape(count, FEATURE_COLS - 1)

    sources = np.zeros((SOURCE_ROWS, count), dtype=np.int64)
    sources[ID_COLUMN, :] = item_ids
    sources[1, :] = 1000 + np.arange(count)
    return features, np.asfortranarray(sources)


def writer(auto_recover=False):
    return PairedBatchWriter(
        feature_path,
        source_path,
        journal_path=journal_path,
        view_path=view_path,
        feature_id_column=ID_COLUMN,
        source_id_column=ID_COLUMN,
        auto_recover=auto_recover,
    )


def physical_id_offset(path, item_index):
    info = inspect_npy(path)
    return info["header_size"] + item_index * info["item_bytes"]


def patch_physical_id(path, item_index, new_id):
    with open(path, "r+b") as fp:
        fp.seek(physical_id_offset(path, item_index))
        fp.write(struct.pack("<q", int(new_id)))
        fp.flush()
        os.fsync(fp.fileno())


# ---------------------------------------------------------------------------
# batch zero: four items, confirmed on both sides
# ---------------------------------------------------------------------------
features, sources = make_batch([11, 12, 13, 14], seed=100)
with writer() as w:
    w.begin_batch("P0", features, sources, [11, 12, 13, 14])
    for _ in range(4):
        w.write_item()
    w.commit()

assert not journal_path.exists()
assert np.load(feature_path).shape == (4, FEATURE_COLS)
assert np.load(source_path).shape == (SOURCE_ROWS, 4)
assert inspect_npy(feature_path)["fortran_order"] is False
assert inspect_npy(source_path)["fortran_order"] is True

published = list_published(view_path)
assert [entry["batch_id"] for entry in published] == ["P0"]
assert published[0]["items"] == 4

view = open_published_view(
    feature_path, source_path, view_path=view_path
)
assert view.items == 4
assert view.item_ids == [11, 12, 13, 14]
assert view.features[3, 0] == 14
assert view.sources[0, 3] == 14
view.close()

# ---------------------------------------------------------------------------
# batch P: items 5 and 6 features complete, source item 6 only half written
# ---------------------------------------------------------------------------
features, sources = make_batch([21, 22], seed=200)
w = writer()
w.begin_batch("P", features, sources, [21, 22])
w.write_item()  # item 5 complete on both sides
w.write_item()  # item 6 features complete, source fully written first ...

# ... then a power loss leaves the source half of item 6 unreadable
source_info = inspect_npy(source_path)
half_item = source_info["item_bytes"] // 2
os.truncate(source_path, os.path.getsize(source_path) - half_item)
w.simulate_power_loss()

# old readers keep seeing the published four items while the batch is in flight
assert np.load(feature_path).shape[0] == 4
assert np.load(source_path).shape[-1] == 4

dry_report = recover_pair(
    feature_path, source_path,
    journal_path=journal_path, view_path=view_path, dry_run=True,
)
assert dry_report["decision"] == "incomplete"
assert dry_report["dry_run"] is True
landed = {entry["index"]: entry for entry in dry_report["items"]}
assert landed[0]["feature_landed"] and landed[0]["source_landed"]
assert landed[1]["feature_landed"] and not landed[1]["source_landed"]
assert dry_report["actual"]["feature"]["fortran_order"] is False
assert dry_report["actual"]["source"]["fortran_order"] is True
assert dry_report["item_ids"] == [21, 22]

size_before = (
    os.path.getsize(feature_path), os.path.getsize(source_path)
)
report = recover_pair(
    feature_path, source_path,
    journal_path=journal_path, view_path=view_path,
)
assert report["decision"] == "rolled_back"
assert report["item_ids"] == [21, 22]
assert not journal_path.exists()

# only unconfirmed tails were rewritten, the four confirmed items stay intact
actions = {entry["action"] for entry in report["rewritten_bytes"]}
assert "truncated_unconfirmed_tail" in actions
assert "header_restored_to_baseline" in actions
assert np.load(feature_path).shape[0] == 4
assert np.load(source_path).shape[-1] == 4
assert np.load(feature_path)[:, 0].tolist() == [11, 12, 13, 14]

# the dry run changed nothing before the real recovery ran
assert size_before[0] > os.path.getsize(feature_path)
assert size_before[1] > os.path.getsize(source_path)

# new readers can still only see the four published items
view = open_published_view(
    feature_path, source_path, view_path=view_path
)
assert view.items == 4 and view.item_ids == [11, 12, 13, 14]
view.close()

# ---------------------------------------------------------------------------
# foreign source Q: same size, but another source id in physical slot 5
# ---------------------------------------------------------------------------
features, sources = make_batch([31, 32], seed=300)
w = writer()
w.begin_batch("Q-batch", features, sources, [31, 32])
w.write_item()
w.write_item()
# identical feature *values* would not help: the id itself belongs to source Q
patch_physical_id(feature_path, item_index=4, new_id=999)
w.simulate_power_loss()

report = recover_pair(
    feature_path, source_path,
    journal_path=journal_path, view_path=view_path,
)
assert report["decision"] == "rolled_back"
foreign = [
    entry for entry in report["item_report"] if entry["index"] == 0
][0]
assert foreign["feature_actual_id"] == 999
assert foreign["source_actual_id"] == 31
assert np.load(feature_path).shape[0] == 4
assert np.load(source_path).shape[-1] == 4
assert not journal_path.exists()

# an id mismatch embedded in the input arrays is rejected before writing
bad_features, good_sources = make_batch([41, 42], seed=400)
bad_features[0, 0] = 999
w = writer()
try:
    w.begin_batch("rejected", bad_features, good_sources, [41, 42])
except ValueError:
    pass
else:
    raise AssertionError("embedded id mismatch must be rejected")
w.close()
assert not journal_path.exists()

# ---------------------------------------------------------------------------
# both sides fully written, but never confirmed: publish from the same list
# ---------------------------------------------------------------------------
features, sources = make_batch([51, 52], seed=500)
w = writer()
w.begin_batch("P1", features, sources, [51, 52])
w.write_remaining()
w.simulate_power_loss()

report = recover_pair(
    feature_path, source_path,
    journal_path=journal_path, view_path=view_path,
)
assert report["decision"] == "committed"
assert not journal_path.exists()
assert np.load(feature_path).shape == (6, FEATURE_COLS)
assert np.load(source_path).shape == (SOURCE_ROWS, 6)
assert np.load(source_path)[0, :].tolist() == [11, 12, 13, 14, 51, 52]

# recovery is idempotent: a second reopen must not append anything again
second = recover_pair(
    feature_path, source_path,
    journal_path=journal_path, view_path=view_path,
)
assert second["decision"] == "clean"
assert np.load(feature_path).shape[0] == 6
assert np.load(source_path).shape[-1] == 6

# new readers now align on the sixth item only because both sides carry P1 ids
view = open_published_view(
    feature_path, source_path, view_path=view_path
)
assert view.items == 6
assert view.item_ids == [11, 12, 13, 14, 51, 52]
# the view is a zero-copy slice of the memory map, not a rebuilt array
assert view.features.base is not None
assert view.features.shape == (6, FEATURE_COLS)
old_view = open_published_view(
    feature_path, source_path, view_path=view_path, batch_id="P0"
)
assert old_view.items == 4
assert old_view.item_ids == [11, 12, 13, 14]
assert old_view.features.shape[0] == 4
assert old_view.sources.shape[-1] == 4
view.close()
old_view.close()

# ---------------------------------------------------------------------------
# crash after the committed marker was written but before journal removal
# ---------------------------------------------------------------------------
import npy_append_array.batch as batch_mod

features, sources = make_batch([71, 72], seed=700)
w = writer()
w.begin_batch("P3", features, sources, [71, 72])
w.write_remaining()

# keep the committed journal on disk as if unlink were lost in a power loss
real_remove = batch_mod._remove_if_exists
batch_mod._remove_if_exists = lambda path: None
try:
    w.commit()
finally:
    batch_mod._remove_if_exists = real_remove
w.close()

assert journal_path.exists()
assert json.loads(journal_path.read_text())["state"] == "committed"

report = recover_pair(
    feature_path, source_path,
    journal_path=journal_path, view_path=view_path,
)
assert report["decision"] == "reconciled"
assert not journal_path.exists()
assert np.load(feature_path).shape[0] == 8
assert np.load(source_path).shape[-1] == 8
assert np.load(feature_path)[:, 0].tolist() == [
    11, 12, 13, 14, 51, 52, 71, 72
]

# ---------------------------------------------------------------------------
# auto recovery inside a new writer and the context manager
# ---------------------------------------------------------------------------

# crash between the two header updates during publish: headers disagree, but
# the prepared journal and fully landed data still allow a clean publish
features, sources = make_batch([83, 84], seed=830)
w = writer()
w.begin_batch("P3b", features, sources, [83, 84])
w.write_remaining()
# emulate updating only the feature header, then losing the process
w._writer_for(w.feature_path).update_header()
w.simulate_power_loss()
assert inspect_npy(feature_path)["items"] == 10
assert inspect_npy(source_path)["items"] == 8  # stale header

auto = PairedBatchWriter(
    feature_path, source_path,
    journal_path=journal_path, view_path=view_path,
    auto_recover=True,
)
assert auto.last_recovery_report["decision"] == "committed"
assert inspect_npy(feature_path)["items"] == 10
assert inspect_npy(source_path)["items"] == 10
assert np.load(source_path)[0, :].tolist() == [
    11, 12, 13, 14, 51, 52, 71, 72, 83, 84
]
auto.close()

features, sources = make_batch([81, 82], seed=800)
w = writer()
w.begin_batch("P4", features, sources, [81, 82])
w.write_item()
w.simulate_power_loss()

auto = PairedBatchWriter(
    feature_path, source_path,
    journal_path=journal_path, view_path=view_path,
    auto_recover=True,
)
assert auto.last_recovery_report["decision"] == "rolled_back"
assert np.load(feature_path).shape[0] == 10
auto.close()

features, sources = make_batch([91, 92], seed=900)
try:
    with writer() as w:
        w.begin_batch("P5", features, sources, [91, 92])
        w.write_item()
        raise RuntimeError("boom")
except RuntimeError:
    pass
# rollback ran automatically, no open batch remains
assert not journal_path.exists()
assert np.load(feature_path).shape[0] == 10
assert np.load(source_path).shape[-1] == 10

# ---------------------------------------------------------------------------
# plain per-file NpyAppendArray keeps working unchanged
# ---------------------------------------------------------------------------

# damage that reaches into the confirmed region must fail loudly, never be
# silently zero-filled
features, sources = make_batch([93, 94], seed=930)
w = writer()
w.begin_batch("P6", features, sources, [93, 94])
w.write_remaining()
w.simulate_power_loss()
confirmed_end = inspect_npy(feature_path)["header_size"] + 10 * inspect_npy(
    feature_path
)["item_bytes"]
os.truncate(feature_path, confirmed_end - 8)  # eat one confirmed value
try:
    recover_pair(
        feature_path, source_path,
        journal_path=journal_path, view_path=view_path,
    )
except BatchRecoveryError:
    pass
else:
    raise AssertionError("truncation into confirmed data must raise")
# restore the eaten byte so later states stay consistent
with open(feature_path, "r+b") as fp:
    fp.seek(confirmed_end - 8)
    fp.write(b"\0" * 8)
recover_pair(
    feature_path, source_path,
    journal_path=journal_path, view_path=view_path,
)

plain = tmpdir / "plain.npy"
with NpyAppendArray(plain, delete_if_exists=True) as npaa:
    npaa.append(np.arange(6).reshape(2, 3))
    npaa.append(np.arange(6, 12).reshape(2, 3))
assert np.load(plain).tolist() == np.arange(12).reshape(4, 3).tolist()
plain.unlink()

print("test_batch: all assertions passed")
