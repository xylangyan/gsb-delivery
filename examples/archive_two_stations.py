"""Reproduce the two-station acceptance scenario.

Run with the repository root on ``sys.path``::

    python examples/archive_two_stations.py
"""

from __future__ import annotations

import tempfile

import msgpack

from msgpack.archive import Archive, IncompleteBatchError, ItemConflictError, SealNotReadyError


def report(items):
    packer = msgpack.Packer(use_bin_type=False)
    return packer.pack([[time, original_id, body] for time, original_id, body in items])


def main() -> None:
    with tempfile.TemporaryDirectory() as root:
        archive = Archive(root, stations=["B", "A"])

        archive.ingest("A", report([(2, "A-2", "two"), (6, "A-6", "six")]), confirm_to=6)
        archive.ingest("B", report([]), confirm_to=1)
        try:
            archive.seal_until(2)
        except SealNotReadyError as exc:
            print("seal blocked:", exc.missing)

        truncated = report([(2, "B-2", "two"), (5, "B-5", {"n": [1, 2, 3]})])[:-3]
        try:
            archive.ingest("B", truncated, confirm_to=5)
        except IncompleteBatchError:
            print("truncated batch rejected; B confirmation:", archive.confirmation("B"))

        batch_b = report([(2, "B-2", "two"), (5, "B-5", {"n": [1, 2, 3]})])
        archive.ingest("B", batch_b, confirm_to=5)

        first = archive.seal_until(2)
        print("volume 1:", [(entry.station, entry.original_id) for entry in first.entries])

        archive.close()
        archive = Archive(root, stations=["B", "A"])
        redelivery = archive.ingest("B", batch_b, confirm_to=5)
        print("redelivered duplicates:", redelivery.duplicate_count)

        conflicting = b"\x91\x93\x02\xa3B-2\xa7changed"
        try:
            archive.ingest("B", conflicting)
        except ItemConflictError as exc:
            print("conflict on sealed item:", exc.conflict.sealed)

        archive.confirm("B", 6)
        second = archive.seal_until(6)
        print("volume 2:", [(entry.station, entry.original_id) for entry in second.entries])
        print("verify:", archive.verify())
        entry = archive.get("A", "A-6")
        print("ranges:", entry.original_range.as_dict(), entry.volume_range.as_dict())


if __name__ == "__main__":
    main()
