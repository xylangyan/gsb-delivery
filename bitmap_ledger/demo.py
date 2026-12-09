"""
End-to-end walkthrough of the versioned bitmap ledger.

Run with::

    .venv/bin/python -m bitmap_ledger.demo [output_dir]

It reproduces the whole inspection narrative:

1. a sparse-compressed, big-endian old archive is ingested as version 1;
2. a correction crossing a byte boundary reads back at the correct positions;
3. a multi-entry approval ticket whose original value is wrong once is
   rejected atomically (no entry is applied);
4. a short append containing zeros and ones is approved, old version kept;
5. a bit returned to its initial value still traces the newer ticket;
6. a narrow window in a long bitmap reads only the overlapping chunks;
7. the final bitmap is materialized to a real, verified file with a receipt.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile

from bitarray import bitarray
from bitarray.util import deserialize

from bitmap_ledger import BitmapStore, Ticket, TicketRejected, verify_store


def show(title):
    print("\n" + "=" * 72)
    print(title)
    print("=" * 72)


def main(out_dir: str | None = None) -> str:
    if out_dir is None:
        out_dir = tempfile.mkdtemp(prefix="bitmap-ledger-demo-")
    os.makedirs(out_dir, exist_ok=True)
    root = os.path.join(out_dir, "ledger")
    if os.path.exists(root):  # make the demo repeatable
        shutil.rmtree(root)
    print("ledger directory:", root)

    # 1) ingest the sparse-compressed old archive (big endian, long runs) ---
    show("1. Ingest sparse big-endian old archive (ticket T-INIT)")
    old = bitarray("0" * 5000 + "1" * 13 + "0" * 4987, endian="big")
    assert len(old) == 10_000
    store = BitmapStore(root, chunk_size=1024)
    receipt = store.initialize(old, "T-INIT", force_sparse=True)
    info = store.version_info(1)
    print("version 1: endian=%s logical_range=%s logical_length=%d rank=%d"
          % (info["endian"], info["logical_range"],
             info["logical_length"], info["rank"]))
    print("chunks:", [(c["encoding"], c["length"]) for c in info["chunks"][:3]],
          "...")

    # 2) correction across a byte boundary -----------------------------------
    show("2. Byte-boundary correction (ticket T-FIX-07)")
    # positions straddling the byte boundary at index 8
    positions = [7, 8, 9]
    print("before:", {p: store.bit_at(p) for p in positions})
    entries = [{"id": "e%d" % i, "position": p,
                "original": store.bit_at(p), "new": 1 - store.bit_at(p)}
               for i, p in enumerate(positions)]
    store.apply_correction(Ticket.from_dict(
        {"ticket_id": "T-FIX-07", "kind": "correction", "entries": entries}))
    print("after :", {p: store.bit_at(p) for p in positions})
    print("head version now:", store.head_version,
          "| old version 1 still reads:",
      store.read_window(7, 10, version=1).to01(),
          "| new version 2 reads:", store.read_window(7, 10).to01())

    # 3) atomic rejection -----------------------------------------------------
    show("3. Multi-entry ticket with one wrong original value (T-BAD)")
    bad = [
        {"id": "e0", "position": 100, "original": store.bit_at(100),
         "new": 1 - store.bit_at(100)},
        {"id": "e1", "position": 200, "original": 1 - store.bit_at(200),
         "new": store.bit_at(200)},  # original deliberately wrong
    ]
    try:
        store.apply_correction(Ticket.from_dict(
            {"ticket_id": "T-BAD", "kind": "correction", "entries": bad}))
    except TicketRejected as exc:
        print("rejected:", exc)
    print("head version unchanged:", store.head_version,
          "| bit 100 unchanged:", store.bit_at(100))

    # 4) approved short append with zeros and ones ---------------------------
    show("4. Approved short append with zeros and ones (T-ADD-31)")
    length_before = store.logical_length
    store.apply_append(Ticket.from_dict(
        {"ticket_id": "T-ADD-31", "kind": "append", "segment": "00110100"}))
    print("length %d -> %d" % (length_before, store.logical_length))
    print("appended region:",
          store.read_window(length_before, store.logical_length).to01())
    print("version 1 rank still:", store.version_info(1)["rank"])

    # 5) bit returning to its initial value under a new ticket ---------------
    show("5. Revert a bit to its initial value (T-REVERT-02)")
    target = 8
    initial_value = store.bit_at(target, version=1)
    print("initial value at %d: %d; current: %d"
          % (target, initial_value, store.bit_at(target)))
    store.apply_correction(Ticket.from_dict({
        "ticket_id": "T-REVERT-02", "kind": "correction",
        "entries": [{"id": "e0", "position": target,
                     "original": store.bit_at(target),
                     "new": initial_value}],
    }))
    origin = store.provenance(target)
    print("value now matches initial (%d), provenance:" % initial_value,
          json.dumps(origin, sort_keys=True))

    # 6) narrow window in a long bitmap --------------------------------------
    show("6. Narrow window query without loading the whole logical length")

    class TrackingStore(BitmapStore):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.disk_loads = []

        def _load_chunk(self, ref):
            if ref.hash not in self._cache:
                self.disk_loads.append(ref.hash)
            return super()._load_chunk(ref)

    tracked = TrackingStore(root, chunk_size=1024)
    tracked._cache.clear()
    window = tracked.read_window(7000, 7040)
    print("window length:", len(window), "bits:", window.to01())
    print("chunks decoded from disk for this 40-bit window:",
          len(tracked.disk_loads),
          "(logical length is %d bits)" % tracked.logical_length)

    # 7) materialize a real, readable bitmap plus evidence -------------------
    show("7. Materialize final bitmap and write evidence receipt")
    bitmap_path = os.path.join(out_dir, "final-window.bitarray")
    meta = tracked.materialize(bitmap_path, 6996, 7044, endian="little")
    with open(bitmap_path, "rb") as fh:
        read_back = deserialize(fh.read())
    print("artifact:", meta["path"])
    print("read-back verified:", read_back == tracked.read_window(6996, 7044),
          "| endian:", meta["endian"], "| pad_bits:", meta["pad_bits"],
          "| sha256:", meta["file_sha256"][:16], "...")

    report = verify_store(store)
    print("full audit of %d versions ok:" % store.head_version, report["ok"])
    print("receipts on disk:",
          sorted(os.listdir(os.path.join(root, "receipts"))))
    print("\nDONE. All artifacts are under:", out_dir)
    return out_dir


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else None)
