#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# Copyright (C) 2015-2020 Richard Hughes <richard@hughsie.com>
#
# SPDX-License-Identifier: LGPL-2.1+
#
# pylint: disable=protected-access,too-few-public-methods

"""Selective extraction from MS Cabinet archives.

The normal :class:`cabarchive.CabArchive` parser decompresses every CFDATA
block of every folder before a single CFFILE can be returned.  Cold storage
deployments instead hand out the cabinet directory and CFDATA headers up
front and only provide a block body when the local proxy still has read
quota for that physical block.

This module parses nothing but the header, CFFOLDER/CFFILE directory and
CFDATA headers, and then fetches block bodies (or pre-stamped fragments of
already decompressed blocks) through a caller supplied :class:`BlockReader`.

Each returned file carries a receipt describing which CFDATA block
contributed which bytes, which other blocks had to be read purely to make
decompression possible, and which stamped fragments were consumed.  Files
that cannot be proven complete are withheld together with an exact list of
the missing in-block ranges.
"""

import struct
import zlib

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from cabarchive.deflate import decode_with_origins
from cabarchive.errors import CorruptionError, NotSupportedError
from cabarchive.utils import (
    FMT_CFHEADER,
    FMT_CFHEADER_RESERVE,
    FMT_CFFOLDER,
    FMT_CFFILE,
    FMT_CFDATA,
    _checksum_compute,
)

COMPRESSION_MASK_TYPE = 0x000F
COMPRESSION_TYPE_NONE = 0x0000
COMPRESSION_TYPE_MSZIP = 0x0001

# one origin entry: ("block", block index, in-block position) or
# ("dict", target block index, dictionary position inside that block)
Origin = Tuple[str, int, int]


@dataclass(frozen=True, order=True)
class BlockKey:
    """A physical CFDATA block, identified by folder and block index."""

    folder: int
    block: int


@dataclass(frozen=True)
class BlockContribution:
    """One contiguous stretch of a delivered file.

    The file bytes in ``[file_start, file_end)`` were produced from
    decompressed block ``block`` positions ``[source_start, source_end)``.
    """

    block: int
    file_start: int
    file_end: int
    source_start: int
    source_end: int


@dataclass(frozen=True)
class StampUse:
    """A stamped fragment consumed from an earlier decompressed block."""

    folder: int
    block: int
    start: int
    end: int


@dataclass(frozen=True)
class Shortage:
    """An outstanding requirement for a withheld file.

    ``ranges`` lists the exact half-open in-block offsets still required;
    a full block body request shows the whole block as one range.
    """

    folder: int
    block: int
    ranges: List[Tuple[int, int]]


@dataclass
class FileReceipt:
    """Provenance for a file that could be delivered in full."""

    filename: str
    folder: int
    offset: int
    size: int
    buf: bytes
    contributions: List[BlockContribution] = field(default_factory=list)
    blocks_read: List[int] = field(default_factory=list)
    stamps_used: List[StampUse] = field(default_factory=list)


@dataclass
class SelectiveResult:
    """Outcome of a selective read request.

    ``delivered`` and ``pending`` are keyed by CFFILE name.  ``blocks_read``
    and ``stamps_read`` are the deduplicated physical fetches the whole
    request performed, in deterministic order.
    """

    delivered: Dict[str, FileReceipt] = field(default_factory=dict)
    pending: Dict[str, List[Shortage]] = field(default_factory=dict)
    blocks_read: List[BlockKey] = field(default_factory=list)
    stamps_read: List[StampUse] = field(default_factory=list)


class BlockReader:
    """Interface a local storage proxy must implement.

    Every method returns ``None`` when the requested data is not currently
    available (no quota, fragment never stamped, ...).
    """

    def read_block_body(self, key: BlockKey) -> Optional[bytes]:
        """Return the full CFDATA body (compressed bytes, including any
        ``CK`` signature) of one physical block."""
        raise NotImplementedError

    def read_stamped(
        self, key: BlockKey, start: int, end: int
    ) -> Optional[Tuple[int, int, bytes]]:
        """Return one stamped, already decompressed fragment intersecting
        the half-open range ``[start, end)`` of block ``key``.

        The result is a ``(fragment_start, fragment_end, bytes)`` triple;
        ``None`` means no stamped fragment exists at or after ``start``.
        Only previously stamped bytes are ever returned.
        """
        raise NotImplementedError


class FullBufferReader(BlockReader):
    """Reader over a complete in-memory cabinet blob.

    Block bodies are sliced straight from the buffer.  Stamped fragments
    are served from blocks the selector has already decoded, which keeps
    full-cabinet round trips on the native path.
    """

    def __init__(self, buf: bytes, directory: "DirectoryParser"):
        self._buf = buf
        self._directory = directory
        self._stamps: Dict[BlockKey, bytes] = {}

    def add_stamp(self, key: BlockKey, decoded: bytes) -> None:
        self._stamps[key] = decoded

    def read_block_body(self, key: BlockKey) -> Optional[bytes]:
        try:
            block = self._directory.folders[key.folder].blocks[key.block]
        except IndexError:
            return None
        return self._buf[block.body_offset : block.body_offset + block.comp_size]

    def read_stamped(
        self, key: BlockKey, start: int, end: int
    ) -> Optional[Tuple[int, int, bytes]]:
        decoded = self._stamps.get(key)
        if decoded is None or start >= end or start >= len(decoded):
            return None
        return start, min(end, len(decoded)), decoded[start:min(end, len(decoded))]


@dataclass
class _BlockMeta:
    header_offset: int
    body_offset: int
    comp_size: int
    uncomp_size: int
    checksum: int


@dataclass
class _FolderMeta:
    index: int
    compression: int
    blocks: List[_BlockMeta]


@dataclass
class _FileMeta:
    filename: str
    folder: int
    offset: int
    size: int


@dataclass
class _BlockState:
    """Per-block decoding knowledge inside one MSZIP folder run."""

    uncomp_size: int
    data: List[Optional[int]]
    origins: List[Optional[Origin]]
    body: Optional[bytes] = None
    body_read: bool = False
    native_verified: bool = False
    stamp_registered: bool = False


class DirectoryParser:
    """Parse cabinet metadata only; CFDATA bodies are never touched."""

    def __init__(self) -> None:
        self.buf: bytes = b""
        self.folders: List[_FolderMeta] = []
        self.files: Dict[str, _FileMeta] = {}
        self.set_id: int = 0
        self._rsvd_block = 0

    def parse(self, buf: bytes) -> None:
        self.buf = buf
        try:
            (
                signature,
                size,
                off_cffile,
                version_minor,
                version_major,
                nr_folders,
                nr_files,
                flags,
                set_id,
                idx_cabinet,
            ) = struct.unpack_from(FMT_CFHEADER, buf, 0)
        except struct.error as e:
            raise CorruptionError from e
        offset = struct.calcsize(FMT_CFHEADER)

        if signature != b"MSCF":
            raise NotSupportedError("Data is not application/vnd.ms-cab-compressed")
        if size > len(buf):
            raise CorruptionError(
                "File size 0x{:x} does not match header 0x{:x}".format(
                    len(buf), size
                )
            )
        if version_major != 1 or version_minor != 3:
            raise NotSupportedError(
                f"Version {version_major}.{version_minor} not supported"
            )
        if idx_cabinet != 0:
            raise NotSupportedError("Chained cab file not supported")
        if nr_files == 0:
            raise CorruptionError("The cab file is empty")
        if off_cffile > len(buf):
            raise CorruptionError("Cab file corrupt")

        rsvd_folder = 0
        if flags & 0x0004:
            try:
                (rsvd_hdr, rsvd_folder, rsvd_block) = struct.unpack_from(
                    FMT_CFHEADER_RESERVE, buf, offset
                )
            except struct.error as e:
                raise CorruptionError from e
            offset += struct.calcsize(FMT_CFHEADER_RESERVE) + rsvd_hdr
            self._rsvd_block = rsvd_block

        self.set_id = set_id
        for folder_index in range(nr_folders):
            self._parse_folder(folder_index, offset)
            offset += struct.calcsize(FMT_CFFOLDER) + rsvd_folder

        self._parse_files(off_cffile, nr_files)

    def _parse_folder(self, folder_index: int, offset: int) -> None:
        try:
            (data_offset, ndatab, compression) = struct.unpack_from(
                FMT_CFFOLDER, self.buf, offset
            )
        except struct.error as e:
            raise CorruptionError from e
        compression &= COMPRESSION_MASK_TYPE
        if compression not in (COMPRESSION_TYPE_NONE, COMPRESSION_TYPE_MSZIP):
            raise NotSupportedError(
                f"Compression type 0x{compression:x} not supported"
            )
        if ndatab == 0:
            raise CorruptionError("No CFDATA blocks")

        blocks: List[_BlockMeta] = []
        cursor = data_offset
        hdr_sz = struct.calcsize(FMT_CFDATA) + self._rsvd_block
        for _ in range(ndatab):
            try:
                (checksum, comp_size, uncomp_size) = struct.unpack_from(
                    FMT_CFDATA, self.buf, cursor
                )
            except struct.error as e:
                raise CorruptionError from e
            if (
                compression == COMPRESSION_TYPE_NONE
                and comp_size != uncomp_size
            ):
                raise CorruptionError("Mismatched data %i != %i" % (
                    comp_size, uncomp_size
                ))
            blocks.append(
                _BlockMeta(
                    header_offset=cursor,
                    body_offset=cursor + hdr_sz,
                    comp_size=comp_size,
                    uncomp_size=uncomp_size,
                    checksum=checksum,
                )
            )
            cursor += hdr_sz + comp_size
        self.folders.append(
            _FolderMeta(index=folder_index, compression=compression, blocks=blocks)
        )

    def _parse_files(self, off_cffile: int, nr_files: int) -> None:
        offset = off_cffile
        for _ in range(nr_files):
            try:
                (usize, uoffset, folder_index, date, time, fattr) = (
                    struct.unpack_from(FMT_CFFILE, self.buf, offset)
                )
            except struct.error as e:
                raise CorruptionError from e
            del date, time, fattr
            name_start = offset + struct.calcsize(FMT_CFFILE)
            try:
                name_end = self.buf.index(b"\x00", name_start)
            except ValueError as e:
                raise CorruptionError("unterminated CFFILE filename") from e
            filename = self.buf[name_start:name_end].decode()
            if folder_index >= len(self.folders):
                raise CorruptionError(f"CFFILE {filename} references bad folder")
            self.files[filename] = _FileMeta(
                filename=filename,
                folder=folder_index,
                offset=uoffset,
                size=usize,
            )
            offset = name_end + 1


def _merge_ranges(positions: Sequence[int]) -> List[Tuple[int, int]]:
    if not positions:
        return []
    ranges: List[Tuple[int, int]] = []
    start = prev = positions[0]
    for pos in positions[1:]:
        if pos == prev + 1:
            prev = pos
            continue
        ranges.append((start, prev + 1))
        start = prev = pos
    ranges.append((start, prev + 1))
    return ranges


class SelectiveReader:
    """Drives selective CFFILE extraction against a :class:`BlockReader`."""

    def __init__(self, directory: DirectoryParser, reader: BlockReader):
        self._dir = directory
        self._reader = reader
        self._blocks_read: List[BlockKey] = []
        self._stamps_read: List[StampUse] = []
        # successfully fetched bodies stay cached across requests; a key in
        # _denied is only remembered for the duration of one read() call so
        # newly granted quota is retried next time
        self._body_cache: Dict[BlockKey, bytes] = {}
        self._denied: set = set()
        # folder index -> block index -> state, reused across requests
        self._mszip_state: Dict[int, Dict[int, _BlockState]] = {}

    def read(self, filenames: Sequence[str]) -> SelectiveResult:
        self._denied = set()
        result = SelectiveResult()
        read_before = set(self._blocks_read)
        stamps_before = set(self._stamps_read)

        requested: List[_FileMeta] = []
        for name in filenames:
            meta = self._dir.files.get(name)
            if meta is None:
                raise KeyError(name)
            requested.append(meta)

        by_folder: Dict[int, List[_FileMeta]] = {}
        for meta in requested:
            by_folder.setdefault(meta.folder, []).append(meta)

        for folder_index in sorted(by_folder):
            folder = self._dir.folders[folder_index]
            if folder.compression == COMPRESSION_TYPE_NONE:
                self._read_uncompressed(folder, by_folder[folder_index], result)
            else:
                self._read_mszip(folder, by_folder[folder_index], result)

        result.blocks_read = [k for k in self._blocks_read if k not in read_before]
        result.stamps_read = [
            s for s in self._stamps_read if s not in stamps_before
        ]
        return result

    # ------------------------------------------------------------------ none
    def _read_uncompressed(
        self,
        folder: _FolderMeta,
        metas: List[_FileMeta],
        result: SelectiveResult,
    ) -> None:
        boundaries = self._boundaries(folder)
        for meta in metas:
            start_block = self._block_for(boundaries, meta.offset)
            end_block = self._block_for(boundaries, meta.offset + meta.size - 1)
            shortages: List[Shortage] = []
            bodies: Dict[int, bytes] = {}
            for block_index in range(start_block, end_block + 1):
                key = BlockKey(folder.index, block_index)
                block_meta = folder.blocks[block_index]
                body = self._fetch_body(key, block_meta)
                if body is None:
                    base = boundaries[block_index]
                    lo = max(meta.offset, base) - base
                    hi = min(meta.offset + meta.size, base + block_meta.uncomp_size)
                    hi -= base
                    shortages.append(Shortage(folder.index, block_index, [(lo, hi)]))
                    continue
                bodies[block_index] = body
            if shortages:
                result.pending[meta.filename] = shortages
                continue
            result.delivered[meta.filename] = self._assemble_uncompressed(
                meta, folder, boundaries, bodies
            )

    def _assemble_uncompressed(
        self,
        meta: _FileMeta,
        folder: _FolderMeta,
        boundaries: List[int],
        bodies: Dict[int, bytes],
    ) -> FileReceipt:
        chunks: List[bytes] = []
        contributions: List[BlockContribution] = []
        file_cursor = 0
        start_block = self._block_for(boundaries, meta.offset)
        end_block = self._block_for(boundaries, meta.offset + meta.size - 1)
        for block_index in range(start_block, end_block + 1):
            block_base = boundaries[block_index]
            src_lo = max(meta.offset, block_base) - block_base
            src_hi = min(
                meta.offset + meta.size, block_base + len(bodies[block_index])
            ) - block_base
            piece = bodies[block_index][src_lo:src_hi]
            chunks.append(piece)
            contributions.append(
                BlockContribution(
                    block=block_index,
                    file_start=file_cursor,
                    file_end=file_cursor + len(piece),
                    source_start=src_lo,
                    source_end=src_hi,
                )
            )
            file_cursor += len(piece)
        return FileReceipt(
            filename=meta.filename,
            folder=folder.index,
            offset=meta.offset,
            size=meta.size,
            buf=b"".join(chunks),
            contributions=contributions,
            blocks_read=sorted(bodies),
        )

    # ----------------------------------------------------------------- mszip
    def _read_mszip(
        self,
        folder: _FolderMeta,
        metas: List[_FileMeta],
        result: SelectiveResult,
    ) -> None:
        states = self._mszip_state.setdefault(folder.index, {})
        boundaries = self._boundaries(folder)
        max_block = max(
            self._block_for(boundaries, meta.offset + meta.size - 1)
            for meta in metas
        )
        direct_blocks = set()
        for meta in metas:
            lo_block = self._block_for(boundaries, meta.offset)
            hi_block = self._block_for(boundaries, meta.offset + meta.size - 1)
            direct_blocks.update(range(lo_block, hi_block + 1))

        # blocks directly holding requested bytes get first call on bodies;
        # blocks only needed as MSZIP dictionaries start empty and are fed
        # from stamped fragments before any whole body is requested
        for block_index in range(max_block + 1):
            if block_index in states:
                continue
            block_meta = folder.blocks[block_index]
            if block_index not in direct_blocks:
                states[block_index] = self._empty_state(block_meta)
                continue
            key = BlockKey(folder.index, block_index)
            body = self._fetch_body(key, block_meta)
            if body is None:
                states[block_index] = self._empty_state(block_meta)
                continue
            states[block_index] = self._decode_mszip_block(
                folder, block_index, body, states
            )

        self._propagate(max_block, states)
        self._fill_with_stamps(folder, max_block, metas, states, boundaries)
        self._propagate(max_block, states)
        self._fetch_remaining_bodies(folder, max_block, metas, states, boundaries)
        self._propagate(max_block, states)
        self._verify_completed_blocks(max_block, states)
        for block_index, state in states.items():
            self._register_stamp(folder.index, block_index, state)

        for meta in metas:
            self._finish_mszip_file(meta, folder, states, boundaries, result)

    @staticmethod
    def _empty_state(block_meta: _BlockMeta) -> _BlockState:
        return _BlockState(
            uncomp_size=block_meta.uncomp_size,
            data=[None] * block_meta.uncomp_size,
            origins=[None] * block_meta.uncomp_size,
        )

    def _fetch_remaining_bodies(
        self,
        folder: _FolderMeta,
        max_block: int,
        metas: List[_FileMeta],
        states: Dict[int, _BlockState],
        boundaries: List[int],
    ) -> None:
        """Last resort for dictionary-only blocks stamps cannot provide.

        A block that produced at least one stamped fragment is backed by a
        stamp-only location, so its whole body is never requested; blocks
        with no stamps at all may still be fetched through the body quota.
        """
        stamped_blocks = {
            stamp.block
            for stamp in self._stamps_read
            if stamp.folder == folder.index
        }
        wanted = self._collect_wanted_positions(
            max_block, metas, states, boundaries
        )
        for block_index in range(max_block + 1):
            state = states[block_index]
            if state.body_read or block_index in stamped_blocks:
                continue
            positions = wanted.get(block_index, set())
            if not positions or all(
                state.data[pos] is not None for pos in positions
            ):
                continue
            block_meta = folder.blocks[block_index]
            body = self._fetch_body(
                BlockKey(folder.index, block_index), block_meta
            )
            if body is None:
                continue
            states[block_index] = self._decode_mszip_block(
                folder, block_index, body, states
            )

    def _verify_completed_blocks(
        self,
        max_block: int,
        states: Dict[int, _BlockState],
    ) -> None:
        """Re-run the native zlib check once a full dictionary is known."""
        for block_index in range(max_block + 1):
            state = states.get(block_index)
            if state is None or state.native_verified or state.body is None:
                continue
            prev_state = states.get(block_index - 1)
            if prev_state is not None and any(
                byte is None for byte in prev_state.data
            ):
                continue
            zdict = b"" if prev_state is None else bytes(prev_state.data)
            self._native_verify(block_index, state.body, zdict, state.data)
            state.native_verified = True

    def _decode_mszip_block(
        self,
        folder: _FolderMeta,
        block_index: int,
        body: bytes,
        states: Dict[int, _BlockState],
    ) -> _BlockState:
        if body[:2] != b"CK":
            raise CorruptionError(
                f"Compression header invalid {body[:2].decode(errors='replace')}"
            )
        prev_state = states.get(block_index - 1)
        prev_complete = prev_state is None or all(
            byte is not None for byte in prev_state.data
        )
        if prev_state is None:
            zdict = b""
        else:
            zdict = bytes(
                (byte if byte is not None else 0) for byte in prev_state.data
            )

        traced, traced_origins = decode_with_origins(body[2:], zdict)
        expected = folder.blocks[block_index].uncomp_size
        if len(traced) != expected:
            raise CorruptionError(
                "decompressor result invalid, expected {:x}, got {:x}".format(
                    expected, len(traced)
                )
            )

        # rewrite dict origins to name their concrete predecessor block and
        # invalidate bytes whose dictionary source has not been provided yet
        data: List[Optional[int]] = list(traced)
        origins: List[Optional[Origin]] = []
        for pos, origin in enumerate(traced_origins):
            kind, _idx, dict_pos = origin
            if kind == "dict":
                if prev_state is None:
                    raise CorruptionError("MSZIP block references empty dictionary")
                origins.append(("dict", block_index - 1, dict_pos))
                if prev_state.data[dict_pos] is None:
                    data[pos] = None
            else:
                origins.append(("block", block_index, dict_pos))

        # once the complete predecessor is known, keep the native zlib path
        # so ordinary full-block reads retain their original byte semantics;
        # blocks decoded against a partial dictionary are re-checked later
        if prev_complete:
            self._native_verify(block_index, body, zdict, data)
        state = _BlockState(
            uncomp_size=expected,
            data=data,
            origins=origins,
            body=body,
            body_read=True,
            native_verified=prev_complete,
        )
        self._register_stamp(folder.index, block_index, state)
        return state

    def _register_stamp(
        self, folder_index: int, block_index: int, state: _BlockState
    ) -> None:
        if not hasattr(self._reader, "add_stamp"):
            return
        if state.stamp_registered or any(
            byte is None for byte in state.data
        ):
            return
        self._reader.add_stamp(
            BlockKey(folder_index, block_index), bytes(state.data)
        )
        state.stamp_registered = True

    def _native_verify(
        self,
        block_index: int,
        body: bytes,
        zdict: bytes,
        data: List[Optional[int]],
    ) -> None:
        decompress = zlib.decompressobj(-zlib.MAX_WBITS, zdict=zdict)
        try:
            native = decompress.decompress(body[2:])
            native += decompress.flush()
        except zlib.error as e:
            raise CorruptionError("Failed to decompress") from e
        for pos, byte in enumerate(data):
            if byte is not None and native[pos] != byte:
                raise CorruptionError(
                    f"MSZIP decompression mismatch at block {block_index}"
                )

    def _propagate(
        self,
        max_block: int,
        states: Dict[int, _BlockState],
    ) -> None:
        """Resolve dictionary origins and copy newly available bytes until
        no further progress can be made."""
        changed = True
        while changed:
            changed = False
            for block_index in range(max_block + 1):
                state = states.get(block_index)
                if state is None:
                    continue
                for pos, origin in enumerate(state.origins):
                    if origin is None or origin[0] != "dict":
                        continue
                    target = states.get(origin[1])
                    if target is None:
                        continue
                    target_origin = target.origins[origin[2]]
                    if target_origin is not None and target_origin[0] == "block":
                        state.origins[pos] = target_origin
                        changed = True
                    if state.data[pos] is None and target.data[origin[2]] is not None:
                        state.data[pos] = target.data[origin[2]]
                        changed = True

    def _fill_with_stamps(
        self,
        folder: _FolderMeta,
        max_block: int,
        metas: List[_FileMeta],
        states: Dict[int, _BlockState],
        boundaries: List[int],
    ) -> None:
        wanted = self._collect_wanted_positions(
            max_block, metas, states, boundaries
        )
        for block_index in range(max_block + 1):
            state = states[block_index]
            if state.body_read:
                continue
            positions = wanted.get(block_index, set())
            if not positions:
                continue
            key = BlockKey(folder.index, block_index)
            for start, end in _merge_ranges(sorted(positions)):
                self._request_stamp_range(key, state, start, end)

    def _request_stamp_range(
        self,
        key: BlockKey,
        state: _BlockState,
        start: int,
        end: int,
    ) -> None:
        """Collect every stamped fragment intersecting [start, end)."""
        cursor = start
        while cursor < end:
            fragment = self._reader.read_stamped(key, cursor, end)
            if fragment is None:
                return
            frag_start, frag_end, frag_bytes = fragment
            if frag_start < cursor or frag_end > end or frag_end <= frag_start:
                raise CorruptionError("stamped fragment outside requested range")
            if len(frag_bytes) != frag_end - frag_start:
                raise CorruptionError("stamped fragment has wrong length")
            stamp = StampUse(key.folder, key.block, frag_start, frag_end)
            if stamp not in self._stamps_read:
                self._stamps_read.append(stamp)
            for offset, byte in enumerate(frag_bytes):
                pos = frag_start + offset
                state.data[pos] = byte
                state.origins[pos] = ("block", key.block, pos)
            cursor = frag_end

    def _collect_wanted_positions(
        self,
        max_block: int,
        metas: List[_FileMeta],
        states: Dict[int, _BlockState],
        boundaries: List[int],
    ) -> Dict[int, set]:
        wanted: Dict[int, set] = {}
        for meta in metas:
            lo_block = self._block_for(boundaries, meta.offset)
            hi_block = self._block_for(boundaries, meta.offset + meta.size - 1)
            for block_index in range(lo_block, hi_block + 1):
                base = boundaries[block_index]
                lo = max(meta.offset, base) - base
                hi = min(
                    meta.offset + meta.size, base + states[block_index].uncomp_size
                ) - base
                wanted.setdefault(block_index, set()).update(range(lo, hi))
        # dictionary positions referenced but still withheld
        for block_index in range(max_block + 1):
            state = states[block_index]
            for origin in state.origins:
                if origin is not None and origin[0] == "dict":
                    target = states.get(origin[1])
                    if target is None or target.data[origin[2]] is None:
                        wanted.setdefault(origin[1], set()).add(origin[2])
        return wanted

    def _finish_mszip_file(
        self,
        meta: _FileMeta,
        folder: _FolderMeta,
        states: Dict[int, _BlockState],
        boundaries: List[int],
        result: SelectiveResult,
    ) -> None:
        start_block = self._block_for(boundaries, meta.offset)
        end_block = self._block_for(boundaries, meta.offset + meta.size - 1)

        missing: Dict[int, set] = {}
        for block_index in range(start_block, end_block + 1):
            base = boundaries[block_index]
            lo = max(meta.offset, base) - base
            hi = min(
                meta.offset + meta.size, base + states[block_index].uncomp_size
            ) - base
            for pos in range(lo, hi):
                if states[block_index].data[pos] is not None:
                    continue
                ultimate = self._ultimate_missing(states, block_index, pos)
                missing.setdefault(ultimate[0], set()).add(ultimate[1])

        if missing:
            result.pending[meta.filename] = [
                Shortage(folder.index, block_index, _merge_ranges(sorted(positions)))
                for block_index, positions in sorted(missing.items())
            ]
            return

        buf = bytearray()
        for block_index in range(start_block, end_block + 1):
            base = boundaries[block_index]
            lo = max(meta.offset, base) - base
            hi = min(
                meta.offset + meta.size, base + states[block_index].uncomp_size
            ) - base
            buf.extend(states[block_index].data[pos] for pos in range(lo, hi))

        contributions = self._mszip_contributions(
            meta, states, boundaries, start_block, end_block
        )
        blocks_read = sorted(
            block_index
            for block_index, state in states.items()
            if state.body_read and block_index <= end_block
        )
        stamps_used = [
            stamp
            for stamp in self._stamps_read
            if stamp.folder == folder.index
            and any(
                stamp.block == contribution.block
                and stamp.start < contribution.source_end
                and stamp.end > contribution.source_start
                for contribution in contributions
            )
        ]
        result.delivered[meta.filename] = FileReceipt(
            filename=meta.filename,
            folder=folder.index,
            offset=meta.offset,
            size=meta.size,
            buf=bytes(buf),
            contributions=contributions,
            blocks_read=blocks_read,
            stamps_used=stamps_used,
        )

    def _ultimate_missing(
        self,
        states: Dict[int, _BlockState],
        block_index: int,
        pos: int,
    ) -> Tuple[int, int]:
        """Follow dictionary origins to the actual withheld (block, pos)."""
        origin = states[block_index].origins[pos]
        while origin is not None and origin[0] == "dict":
            target_block = origin[1]
            target_pos = origin[2]
            target = states.get(target_block)
            if target is None or target.data[target_pos] is None:
                return target_block, target_pos
            origin = target.origins[target_pos]
            block_index = target_block
            pos = target_pos
        return block_index, pos

    def _mszip_contributions(
        self,
        meta: _FileMeta,
        states: Dict[int, _BlockState],
        boundaries: List[int],
        start_block: int,
        end_block: int,
    ) -> List[BlockContribution]:
        segments: List[Tuple[int, int, int]] = []
        file_pos = 0
        for block_index in range(start_block, end_block + 1):
            base = boundaries[block_index]
            lo = max(meta.offset, base) - base
            hi = min(
                meta.offset + meta.size, base + states[block_index].uncomp_size
            ) - base
            for pos in range(lo, hi):
                origin = states[block_index].origins[pos]
                if origin is None:
                    origin = ("block", block_index, pos)
                segments.append((file_pos, origin[1], origin[2]))
                file_pos += 1

        contributions: List[BlockContribution] = []
        if not segments:
            return contributions
        run_file_start = 0
        run_block = segments[0][1]
        run_src_start = segments[0][2]
        run_src_prev = segments[0][2]
        for idx in range(1, len(segments)):
            file_pos, origin_block, src_pos = segments[idx]
            if origin_block == run_block and src_pos == run_src_prev + 1:
                run_src_prev = src_pos
                continue
            contributions.append(
                BlockContribution(
                    block=run_block,
                    file_start=run_file_start,
                    file_end=file_pos,
                    source_start=run_src_start,
                    source_end=run_src_prev + 1,
                )
            )
            run_file_start = file_pos
            run_block = origin_block
            run_src_start = src_pos
            run_src_prev = src_pos
        contributions.append(
            BlockContribution(
                block=run_block,
                file_start=run_file_start,
                file_end=len(segments),
                source_start=run_src_start,
                source_end=run_src_prev + 1,
            )
        )
        return contributions

    # ------------------------------------------------------------- utilities
    def _fetch_body(
        self, key: BlockKey, block_meta: _BlockMeta
    ) -> Optional[bytes]:
        if key in self._body_cache:
            return self._body_cache[key]
        if key in self._denied:
            return None
        body = self._reader.read_block_body(key)
        if body is None:
            self._denied.add(key)
            return None
        if len(body) != block_meta.comp_size:
            raise CorruptionError("CFDATA body has wrong length")
        if block_meta.checksum != 0:
            checksum = _checksum_compute(body)
            hdr = struct.pack(
                "<HH", block_meta.comp_size, block_meta.uncomp_size
            )
            checksum = _checksum_compute(hdr, checksum)
            if checksum != block_meta.checksum:
                raise CorruptionError("Invalid CFDATA checksum")
        self._body_cache[key] = body
        if key not in self._blocks_read:
            self._blocks_read.append(key)
        return body

    @staticmethod
    def _boundaries(folder: _FolderMeta) -> List[int]:
        boundaries = [0]
        for block in folder.blocks[:-1]:
            boundaries.append(boundaries[-1] + block.uncomp_size)
        return boundaries

    @staticmethod
    def _block_for(boundaries: List[int], offset: int) -> int:
        for index in range(len(boundaries) - 1, -1, -1):
            if offset >= boundaries[index]:
                return index
        raise CorruptionError("offset outside folder")


def parse_directory(buf: bytes) -> DirectoryParser:
    """Parse cabinet directory and block headers without touching bodies."""
    directory = DirectoryParser()
    directory.parse(buf)
    return directory
