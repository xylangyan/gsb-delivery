# bitmap_ledger

A versioned, ticket-gated bitmap store built on top of the
[`bitarray`](https://github.com/ilanschnell/bitarray) library.

It models the inspection scenario described below:

> Inspection bitmaps include sparse-compressed legacy archives.  When a
> correction crosses a byte boundary, newly set bits must read back at their
> own logical positions, never shifted by a day.  Old and new files carry
> their actual bit endianness and logical size.  The entries on an approval
> sheet belong to one ticket: if a single original value does not match, no
> entry of that ticket is approved.

## How each requirement is met

| Requirement | Implementation |
| --- | --- |
| Sparse-compressed old archives | `encoding.py` stores each chunk as dense raw bytes **or** sparse run-length encoding, whichever is smaller; runs always sum to the logical length. |
| Actual bit endianness and logical size travel with the data | Every chunk header (`BLC1`) records endianness and logical length; `BitmapStore.initialize` adopts the archive's endianness instead of assuming a host default. |
| Byte-boundary corrections stay at the right position | All positions are logical `bitarray` indices, independent of storage endianness; `test_correction_across_byte_boundary` pins bits 7/8/9 across the boundary and verifies materialized read-back. |
| One ticket, all-or-nothing approval | `BitmapStore.apply_correction` validates **every** entry against the current bitmap first and raises `TicketRejected` (listing all mismatches) before writing anything; no version, receipt or bit changes. |
| Query actual bit range, logical length, rank and k-th set bit per version | `version_info`, `count_ones`, `rank`, `kth_one`, all accepting an explicit `version`. |
| Genuine empty window vs. all-zero window | `read_window(a, a)` returns a length-0 bitarray (`is_empty_window` in materialized metadata); an all-zero window keeps its real length and is still queryable. |
| Tail storage padding excluded from computation | Logical length is the only source of truth; dense pad bits are forced zero on write, trimmed on read, and checked by `verify_store`. |
| Approved short append with zeros and ones; old version's bits and rank stay available | `apply_append` records zeros/ones counts; versions are immutable files, so version 1 remains fully readable after later appends. |
| A bit returned to its initial value still traces the newer ticket | `provenance(position)` walks the version chain from the head, so the latest ticket (not the equal-valued initial state) is returned. |
| Narrow window in a long bitmap without whole-volume memory | `read_window` decodes only chunks overlapping the window; tests assert at most two chunks are touched for a 40-bit window in a 100k-bit volume. |
| Tail correction never re-reads unrelated early segments | `apply_correction` loads only chunks containing ticket positions; `test_tail_correction_does_not_read_early_chunks` asserts a single chunk load. |
| Real readable bitmap plus evidence receipt | `materialize` writes a `bitarray.util.serialize` file and immediately deserializes it for read-back verification; every commit writes a signed receipt under `receipts/`. |

## Layout

- `encoding.py` — chunk container: magic, endian flag, dense/sparse payloads, ULEB128.
- `tickets.py` — approval ticket parsing and whole-ticket mismatch reporting.
- `store.py` — `BitmapStore`: versions, content-addressed chunks, windowed
  reads, rank/k-th-one, provenance, receipts, materialization.
- `test_ledger.py` — 22 unittest cases covering the full scenario.
- `demo.py` — runnable end-to-end walkthrough.

## Usage

```bash
.venv/bin/python -m unittest bitmap_ledger.test_ledger -v
.venv/bin/python -m bitmap_ledger.demo ./.demo_output
```

```python
from bitarray import bitarray
from bitmap_ledger import BitmapStore, Ticket

store = BitmapStore("./inspection-ledger", chunk_size=1024)
store.initialize(bitarray("0" * 5000 + "1" * 13, endian="big"),
                 ticket_id="T-INIT", force_sparse=True)

store.apply_correction(Ticket.from_dict({
    "ticket_id": "T-FIX-07",
    "kind": "correction",
    "entries": [
        {"id": "e0", "position": 7, "original": 0, "new": 1},
        {"id": "e1", "position": 8, "original": 0, "new": 1},
    ],
}))

store.read_window(7000, 7040)          # narrow window, few chunks decoded
store.rank(1234, version=1)            # rank as of an old version
store.kth_one(4)                       # logical position of 5th set bit
store.provenance(8)                    # ticket that last determined bit 8
store.materialize("./window.bitarray", 6996, 7044)
```

## On-disk structure

```
<root>/
  manifest.json            # head version, logical length, used ticket ids
  chunks/<sha256>.blc      # immutable, content-addressed chunk files
  versions/v000001.json …  # append-only commits with hash-chained pointers
  receipts/<ticket>.json   # evidence receipt per applied ticket
```

A `TicketRejected` ticket never appears in `versions/` or `receipts/`, and a
ticket id can only be applied once.
