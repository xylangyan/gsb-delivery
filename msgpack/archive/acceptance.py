"""Acceptance helpers for volumes.

These helpers use only the pure Python reader (``msgpack.fallback``) to check
that a sealed volume can be read as one MessagePack array, that every member
is byte-identical to the originally submitted member, and that the recorded
volume ranges point at the same members.
"""

from __future__ import annotations

from typing import Iterator

from msgpack import fallback

from .errors import ArchiveCorruptError


def iter_volume_members(path: str, *, max_buffer_size: int = 0) -> Iterator[tuple[int, int, object]]:
    """Yield ``(start, end, value)`` for each member of a volume.

    The first element of the volume array is the array header itself, which the
    unpacker consumes before the loop.  Ranges therefore begin after the
    header, exactly like the ranges stored by :meth:`Archive.seal_until`.
    """

    with open(path, "rb") as fp:
        unpacker = fallback.Unpacker(
            fp,
            raw=True,
            use_list=True,
            strict_map_key=False,
            max_buffer_size=max_buffer_size,
        )
        header = unpacker.read_array_header()
        for _ in range(header):
            start = unpacker.tell()
            value = unpacker.unpack()
            end = unpacker.tell()
            yield start, end, value


def check_volume(archive, volume_id: int) -> bool:
    """Cross-check a volume through the pure Python streaming reader.

    Checks member order, both recorded ranges, and original member bytes.
    """

    volume = archive.volume(volume_id)
    entries = list(archive.entries(volume_id=volume_id))
    station_rank = {name: index for index, name in enumerate(archive.stations)}
    previous_key = None
    for position, entry in enumerate(entries):
        key = (
            entry.time,
            station_rank[entry.station],
            _id_key(entry.original_id),
        )
        if previous_key is not None and key < previous_key:
            raise ArchiveCorruptError(
                f"volume {volume_id} member {position} is out of order"
            )
        previous_key = key
        if entry.original_range.start < 0 or entry.original_range.length <= 0:
            raise ArchiveCorruptError("entry has an invalid original range")
        if entry.volume_range is None:
            raise ArchiveCorruptError("volume entry lost its range")

    seen = iter(iter_volume_members(volume.path))
    for entry in entries:
        try:
            start, end, _value = next(seen)
        except StopIteration:
            raise ArchiveCorruptError("volume has fewer members than expected") from None
        if (start, end) != (entry.volume_range.start, entry.volume_range.end):
            raise ArchiveCorruptError(
                f"pure-python reader disagrees about member range for "
                f"{entry.station}/{entry.original_id!r}"
            )
        with open(volume.path, "rb") as fp:
            fp.seek(start)
            member = fp.read(end - start)
        original = archive.read_original(entry)
        if member != original:
            raise ArchiveCorruptError("member bytes differ from the original")
    try:
        next(seen)
    except StopIteration:
        return True
    raise ArchiveCorruptError("volume has more members than expected")


def _id_key(value):
    if isinstance(value, int) and not isinstance(value, bool):
        return (0, value, b"")
    if isinstance(value, str):
        return (1, 0, value.encode("utf-8"))
    if isinstance(value, bytes):
        return (2, 0, value)
    raise ArchiveCorruptError(f"invalid original id {value!r}")
