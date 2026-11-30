"""Volume file layout.

A volume is a MessagePack array of the original item bytes::

    array header
    member 0 original bytes
    member 1 original bytes
    ...

No member is re-encoded, so non-shortest integer encodings and original map
key order survive byte for byte.  ``manifest.json`` beside the volume records
the exact ranges.  The directory is:

    <root>/
      state.sqlite3
      reports/<sha256>.report
      volumes/000000000001.msgpack
      volumes/000000000001.manifest.json
      spool/...
"""

from __future__ import annotations

import hashlib
import json
import os
import struct
import tempfile
from typing import BinaryIO

from .errors import VolumeCorruptError


def member_header(count: int, *, force_wide: bool = False) -> bytes:
    if count < 0:
        raise ValueError("negative member count")
    if not force_wide and count <= 0x0F:
        return struct.pack("B", 0x90 + count)
    if count <= 0xFFFF:
        return struct.pack(">BH", 0xDC, count)
    if count <= 0xFFFFFFFF:
        return struct.pack(">BI", 0xDD, count)
    raise ValueError("too many volume members")


def write_array_header(fp: BinaryIO, count: int, *, force_wide: bool = False) -> int:
    data = member_header(count, force_wide=force_wide)
    fp.write(data)
    return len(data)


def volume_paths(root: str, volume_id: int) -> tuple[str, str]:
    name = f"{volume_id:012d}"
    volume = os.path.join(root, "volumes", name + ".msgpack")
    manifest = os.path.join(root, "volumes", name + ".manifest.json")
    return volume, manifest


def spool_path(root: str, volume_id: int) -> str:
    return os.path.join(root, "spool", f"volume-{volume_id:012d}.part")


def volume_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fp:
        while True:
            chunk = fp.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def validate_header(data: bytes, member_count: int) -> bool:
    if len(data) == 1 and 0x90 <= data[0] <= 0x9F:
        return (data[0] & 0x0F) == member_count
    if len(data) == 3 and data[0] == 0xDC:
        return struct.unpack(">H", data[1:])[0] == member_count
    if len(data) == 5 and data[0] == 0xDD:
        return struct.unpack(">I", data[1:])[0] == member_count
    return False


def write_manifest(path: str, manifest: dict) -> None:
    directory = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(prefix="manifest-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            json.dump(manifest, fp, sort_keys=True, indent=1)
            fp.write("\n")
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def read_manifest(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as fp:
            return json.load(fp)
    except (OSError, ValueError) as exc:
        raise VolumeCorruptError(f"cannot read volume manifest {path!r}") from exc
