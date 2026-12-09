"""
Versioned bitmap store.

The store keeps an append-only series of *versions*.  Each version points at
immutable, content-addressed chunk files; correcting a bit writes a new chunk
(and a new version) while every old chunk and version stays readable.

Memory behaviour:

* a windowed read only decodes the chunks overlapping the window -- never a
  bitmap the size of the whole logical length;
* rank/count queries use per-chunk ones counts stored in version metadata,
  so fully covered chunks are not even read;
* a correction touching the tail only loads the affected tail chunks.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass
from typing import Any, Iterator

from bitarray import bitarray
from bitarray.util import serialize, deserialize

from . import encoding as enc
from .tickets import (
    Ticket, TicketRejected, ticket_hash, CORRECTION, APPEND,
)

MANIFEST = "manifest.json"
CHUNK_DIR = "chunks"
VERSION_DIR = "versions"
RECEIPT_DIR = "receipts"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical(data: dict[str, Any]) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode()


@dataclass
class ChunkRef:
    """Pointer to one immutable chunk, as recorded in version metadata."""
    hash: str
    start: int
    length: int
    endian: str
    encoding: str
    ones: int

    def to_dict(self) -> dict[str, Any]:
        return {"hash": self.hash, "start": self.start, "length": self.length,
                "endian": self.endian, "encoding": self.encoding,
                "ones": self.ones}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ChunkRef":
        return cls(d["hash"], d["start"], d["length"], d["endian"],
                   d["encoding"], d["ones"])


class BitmapStore:
    def __init__(self, root: str, chunk_size: int = 4096):
        self.root = root
        self.chunk_size = chunk_size
        os.makedirs(os.path.join(root, CHUNK_DIR), exist_ok=True)
        os.makedirs(os.path.join(root, VERSION_DIR), exist_ok=True)
        os.makedirs(os.path.join(root, RECEIPT_DIR), exist_ok=True)
        self._cache: dict[str, bitarray] = {}
        manifest_path = os.path.join(root, MANIFEST)
        if os.path.exists(manifest_path):
            with open(manifest_path, "rb") as fh:
                self.manifest = json.loads(fh.read())
            if self.manifest["chunk_size"] != chunk_size:
                raise ValueError("chunk_size mismatch: store was created "
                                 "with %d" % self.manifest["chunk_size"])
        else:
            self.manifest = {
                "endian": "little",
                "chunk_size": chunk_size,
                "logical_length": 0,
                "head_version": 0,
                "head_commit": None,
                "used_tickets": [],
            }
            self._flush_manifest()

    # ------------------------------------------------------------------ utils
    @property
    def endian(self) -> str:
        return self.manifest["endian"]

    @property
    def logical_length(self) -> int:
        return self.manifest["logical_length"]

    @property
    def head_version(self) -> int:
        return self.manifest["head_version"]

    def _flush_manifest(self) -> None:
        path = os.path.join(self.root, MANIFEST)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.manifest, fh, indent=2, sort_keys=True)
        os.replace(tmp, path)

    def _chunk_path(self, digest: str) -> str:
        return os.path.join(self.root, CHUNK_DIR, digest + ".blc")

    def _version_path(self, number: int) -> str:
        return os.path.join(self.root, VERSION_DIR,
                            "v%06d.json" % number)

    def _write_chunk(self, ba: bitarray,
                     forced_encoding: int | None = None) -> ChunkRef:
        blob = enc.encode_chunk(ba, forced_encoding)
        digest = _sha256(blob)
        path = self._chunk_path(digest)
        if not os.path.exists(path):
            tmp = path + ".tmp"
            with open(tmp, "wb") as fh:
                fh.write(blob)
            os.replace(tmp, path)
        self._cache[digest] = ba
        kind = "sparse" if (blob[4] >> 1) & 0x3 == enc.SPARSE else "dense"
        return ChunkRef(digest, 0, len(ba), ba.endian, kind, ba.count(1))

    def _load_chunk(self, ref: ChunkRef) -> bitarray:
        cached = self._cache.get(ref.hash)
        if cached is not None:
            return cached
        with open(self._chunk_path(ref.hash), "rb") as fh:
            ba = enc.decode_chunk(fh.read())
        if len(ba) != ref.length or ba.endian != ref.endian:
            raise ValueError("chunk %s metadata disagrees with its bytes"
                             % ref.hash)
        self._cache[ref.hash] = ba
        return ba

    def _head_refs(self) -> list[ChunkRef]:
        if self.head_version == 0:
            return []
        commit = self.read_commit(self.head_version)
        return [ChunkRef.from_dict(d) for d in commit["chunks"]]

    def _locate(self, refs: list[ChunkRef], position: int) -> int:
        """Index of the chunk holding logical position `position`."""
        for index, ref in enumerate(refs):
            if position < ref.start + ref.length:
                return index
        raise IndexError("position %d outside logical length %d"
                         % (position, self.logical_length))

    # ------------------------------------------------------------- initialize
    def initialize(self, bitmap: bitarray, ticket_id: str,
                   force_sparse: bool = False) -> dict[str, Any]:
        """Create version 1 from an initial bitmap (the "old archive")."""
        if self.head_version != 0:
            raise RuntimeError("store already initialized at version %d"
                               % self.head_version)
        if self._ticket_used(ticket_id):
            raise ValueError("ticket %s already applied" % ticket_id)

        # The archive's actual bit endianness is a property of the data:
        # adopt it instead of silently converting it to a host default.
        self.manifest["endian"] = bitmap.endian
        normalised = bitarray(endian=bitmap.endian)
        normalised.extend(bitmap)
        refs = self._split_into_chunks(normalised, 0, force_sparse)
        commit = self._commit(
            kind="initial", ticket_id=ticket_id,
            ticket_hash=None, refs=refs,
            length_before=0, length_after=len(normalised),
            rank_before=0, entries=[], segment=None,
        )
        self._finish_commit(commit, ticket_id)
        return self.write_receipt(commit, extra={"initial_bits": len(bitmap)})

    def _split_into_chunks(self, ba: bitarray, base: int,
                           force_sparse: bool) -> list[ChunkRef]:
        refs: list[ChunkRef] = []
        size = self.chunk_size
        for offset in range(0, len(ba), size):
            part = ba[offset:offset + size]
            forced = enc.SPARSE if force_sparse else None
            ref = self._write_chunk(part, forced)
            ref.start = base + offset
            refs.append(ref)
        return refs

    # ------------------------------------------------------------ corrections
    def apply_correction(self, ticket: Ticket) -> dict[str, Any]:
        if ticket.kind != CORRECTION:
            raise ValueError("expected a correction ticket")
        self._guard_new_ticket(ticket)
        refs = self._head_refs()

        affected: dict[int, bitarray] = {}
        for entry in ticket.entries:
            if entry["position"] >= self.logical_length:
                raise IndexError("entry %s position %d outside logical "
                                 "length %d" % (entry["id"], entry["position"],
                                                self.logical_length))
            idx = self._locate(refs, entry["position"])
            if idx not in affected:
                affected[idx] = self._load_chunk(refs[idx]).copy()

        # Whole-ticket validation: collect every mismatch before touching
        # anything, so one bad original value rejects the entire ticket.
        mismatches = []
        for entry in ticket.entries:
            idx = self._locate(refs, entry["position"])
            local = entry["position"] - refs[idx].start
            current = int(affected[idx][local])
            if current != entry["original"]:
                mismatches.append({"entry": entry["id"],
                                   "position": entry["position"],
                                   "original": entry["original"],
                                   "current": current})
        if mismatches:
            raise TicketRejected(ticket.ticket_id, mismatches)

        rank_before = sum(ref.ones for ref in refs)
        applied = []
        for entry in ticket.entries:
            idx = self._locate(refs, entry["position"])
            local = entry["position"] - refs[idx].start
            chunk = affected[idx]
            before = int(chunk[local])
            chunk[local] = entry["new"]
            applied.append({"entry": entry["id"],
                            "position": entry["position"],
                            "original": entry["original"],
                            "before": before,
                            "new": entry["new"],
                            "changed": before != entry["new"]})

        new_refs = list(refs)
        for idx, chunk in affected.items():
            ref = self._write_chunk(chunk)
            ref.start = refs[idx].start
            new_refs[idx] = ref
        rank_after = sum(ref.ones for ref in new_refs)

        commit = self._commit(
            kind=CORRECTION, ticket_id=ticket.ticket_id,
            ticket_hash=ticket.digest, refs=new_refs,
            length_before=self.logical_length,
            length_after=self.logical_length,
            rank_before=rank_before, entries=applied, segment=None,
        )
        self._finish_commit(commit, ticket.ticket_id)
        return self.write_receipt(commit)

    # ---------------------------------------------------------------- appends
    def apply_append(self, ticket: Ticket) -> dict[str, Any]:
        if ticket.kind != APPEND:
            raise ValueError("expected an append ticket")
        self._guard_new_ticket(ticket)
        refs = self._head_refs()

        segment = bitarray(endian=self.endian)
        segment.extend(bitarray(ticket.segment))  # zeros and ones both kept
        length_before = self.logical_length
        rank_before = sum(ref.ones for ref in refs)

        cursor = length_before
        new_refs: list[ChunkRef] = []
        remainder = segment

        if refs and refs[-1].length < self.chunk_size:
            # Only the tail chunk is read; earlier chunks are never opened.
            tail = self._load_chunk(refs[-1]).copy()
            room = self.chunk_size - len(tail)
            head, remainder = remainder[:room], remainder[room:]
            tail.extend(head)
            refs = refs[:-1]
            ref = self._write_chunk(tail)
            ref.start = length_before - (len(tail) - len(head))
            new_refs.append(ref)
            cursor = ref.start + ref.length

        for offset in range(0, len(remainder), self.chunk_size):
            part = remainder[offset:offset + self.chunk_size]
            ref = self._write_chunk(part)
            ref.start = cursor + offset
            new_refs.append(ref)

        all_refs = refs + new_refs
        rank_after = sum(ref.ones for ref in all_refs)
        commit = self._commit(
            kind=APPEND, ticket_id=ticket.ticket_id,
            ticket_hash=ticket.digest, refs=all_refs,
            length_before=length_before,
            length_after=length_before + len(segment),
            rank_before=rank_before, entries=[],
            segment={"length": len(segment),
                     "ones": segment.count(1),
                     "zeros": segment.count(0)},
        )
        self._finish_commit(commit, ticket.ticket_id)
        return self.write_receipt(commit)

    # --------------------------------------------------------------- commits
    def _commit(self, kind: str, ticket_id: str, ticket_hash: str | None,
                refs: list[ChunkRef], length_before: int, length_after: int,
                rank_before: int, entries: list[dict[str, Any]],
                segment: dict[str, Any] | None) -> dict[str, Any]:
        number = self.head_version + 1
        body = {
            "version": number,
            "kind": kind,
            "ticket_id": ticket_id,
            "ticket_hash": ticket_hash,
            "endian": self.endian,
            "logical_length": length_after,
            "length_before": length_before,
            "length_after": length_after,
            "rank_before": rank_before,
            "rank_after": sum(ref.ones for ref in refs),
            "chunks": [ref.to_dict() for ref in refs],
            "entries": entries,
            "segment": segment,
            "prev_commit": self.manifest["head_commit"],
            "timestamp": time.time(),
        }
        body["commit_hash"] = _sha256(_canonical(body))
        return body

    def _finish_commit(self, commit: dict[str, Any],
                       ticket_id: str) -> None:
        number = commit["version"]
        path = self._version_path(number)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(commit, fh, indent=2, sort_keys=True)
        os.replace(tmp, path)

        self.manifest["logical_length"] = commit["logical_length"]
        self.manifest["head_version"] = number
        self.manifest["head_commit"] = commit["commit_hash"]
        used = self.manifest.setdefault("used_tickets", [])
        used.append(ticket_id)
        self._flush_manifest()

    def read_commit(self, number: int) -> dict[str, Any]:
        if not 1 <= number <= self.head_version:
            raise KeyError("unknown version %d" % number)
        with open(self._version_path(number), "rb") as fh:
            return json.loads(fh.read())

    def versions(self) -> Iterator[dict[str, Any]]:
        for number in range(1, self.head_version + 1):
            yield self.read_commit(number)

    def _ticket_used(self, ticket_id: str) -> bool:
        return ticket_id in self.manifest.get("used_tickets", [])

    def _guard_new_ticket(self, ticket: Ticket) -> None:
        if self.head_version == 0:
            raise RuntimeError("store has no initial version yet")
        if self._ticket_used(ticket.ticket_id):
            raise ValueError("ticket %s already applied" % ticket.ticket_id)

    # ------------------------------------------------------------- receipts
    def write_receipt(self, commit: dict[str, Any],
                      extra: dict[str, Any] | None = None) -> dict[str, Any]:
        refs = [ChunkRef.from_dict(d) for d in commit["chunks"]]
        receipt = {
            "ticket_id": commit["ticket_id"],
            "ticket_hash": commit["ticket_hash"],
            "version": commit["version"],
            "kind": commit["kind"],
            "endian": commit["endian"],
            "logical_length": commit["logical_length"],
            "length_before": commit["length_before"],
            "length_after": commit["length_after"],
            "rank_before": commit["rank_before"],
            "rank_after": commit["rank_after"],
            "storage_nbytes": sum((r.length + 7) // 8 for r in refs),
            "pad_bits": sum((-r.length) % 8 for r in refs),
            "chunks": commit["chunks"],
            "entries": commit["entries"],
            "segment": commit["segment"],
            "prev_commit": commit["prev_commit"],
            "commit_hash": commit["commit_hash"],
            "timestamp": commit["timestamp"],
        }
        if extra:
            receipt.update(extra)
        path = os.path.join(self.root, RECEIPT_DIR,
                            commit["ticket_id"] + ".json")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(receipt, fh, indent=2, sort_keys=True)
        os.replace(tmp, path)
        return receipt

    def read_receipt(self, ticket_id: str) -> dict[str, Any]:
        path = os.path.join(self.root, RECEIPT_DIR, ticket_id + ".json")
        with open(path, "rb") as fh:
            return json.loads(fh.read())

    # -------------------------------------------------------- windowed reads
    def _refs_for(self, version: int | None) -> list[ChunkRef]:
        number = self.head_version if version is None else version
        commit = self.read_commit(number)
        return [ChunkRef.from_dict(d) for d in commit["chunks"]]

    @staticmethod
    def _normalize(start: int | None, stop: int | None,
                   length: int) -> tuple[int, int]:
        start = 0 if start is None else start
        stop = length if stop is None else stop
        if start < 0 or stop < 0:
            raise ValueError("negative window bounds are not supported")
        if stop < start:
            raise ValueError("window stop (%d) < start (%d)" % (stop, start))
        return start, min(stop, length)

    def read_window(self, start: int | None = None,
                    stop: int | None = None,
                    version: int | None = None) -> bitarray:
        """Read a logical window, decoding only overlapping chunks."""
        refs = self._refs_for(version)
        length = self.logical_length if version is None else \
            self.read_commit(version)["logical_length"]
        start, stop = self._normalize(start, stop, length)
        if start == stop:
            # A genuine empty window: length 0, distinct from all-zero bits.
            return bitarray(endian=self.endian)

        result = bitarray(endian=self.endian)
        for ref in refs:
            overlap_start = max(start, ref.start)
            overlap_stop = min(stop, ref.start + ref.length)
            if overlap_start >= overlap_stop:
                continue
            chunk = self._load_chunk(ref)
            result.extend(chunk[overlap_start - ref.start:
                                overlap_stop - ref.start])
        return result

    def bit_at(self, position: int, version: int | None = None) -> int:
        refs = self._refs_for(version)
        idx = self._locate(refs, position)
        ref = refs[idx]
        chunk = self._load_chunk(ref)  # one chunk only
        return int(chunk[position - ref.start])

    def count_ones(self, start: int | None = None,
                   stop: int | None = None,
                   version: int | None = None) -> int:
        """Count set bits in a window without loading whole chunks."""
        refs = self._refs_for(version)
        length = self.logical_length if version is None else \
            self.read_commit(version)["logical_length"]
        start, stop = self._normalize(start, stop, length)
        total = 0
        for ref in refs:
            cstart, cstop = ref.start, ref.start + ref.length
            if cstop <= start or cstart >= stop:
                continue
            if start <= cstart and cstop <= stop:
                total += ref.ones  # metadata; chunk not read
                continue
            chunk = self._load_chunk(ref)
            total += chunk.count(1, max(0, start - cstart),
                                 min(ref.length, stop - cstart))
        return total

    def rank(self, position: int, version: int | None = None) -> int:
        """Number of set bits in logical positions [0, position)."""
        return self.count_ones(0, position, version)

    def kth_one(self, k: int, version: int | None = None) -> int:
        """Logical position of the k-th set bit (k is 0-based)."""
        if k < 0:
            raise ValueError("k must be non-negative")
        refs = self._refs_for(version)
        seen = 0
        for ref in refs:
            if seen + ref.ones <= k:
                seen += ref.ones
                continue
            chunk = self._load_chunk(ref)  # only the containing chunk
            target = k - seen
            for local, value in enumerate(chunk):
                if value:
                    if target == 0:
                        return ref.start + local
                    target -= 1
            raise AssertionError("chunk ones metadata inconsistent")
        raise IndexError("only %d ones in this version" % seen)

    # ------------------------------------------------------------ inspection
    def version_info(self, version: int | None = None) -> dict[str, Any]:
        """Actual bit range, logical length and set-bit source for a version."""
        number = self.head_version if version is None else version
        commit = self.read_commit(number)
        refs = [ChunkRef.from_dict(d) for d in commit["chunks"]]
        logical_length = commit["logical_length"]
        nbytes = sum((r.length + 7) // 8 for r in refs)
        return {
            "version": number,
            "kind": commit["kind"],
            "ticket_id": commit["ticket_id"],
            "ticket_hash": commit["ticket_hash"],
            "endian": commit["endian"],
            "logical_length": logical_length,
            "logical_range": [0, logical_length],
            "storage_nbytes": nbytes,
            "pad_bits": (-logical_length) % 8,
            "rank": commit["rank_after"],
            "chunks": commit["chunks"],
            "commit_hash": commit["commit_hash"],
            "prev_commit": commit["prev_commit"],
        }

    def provenance(self, position: int) -> dict[str, Any]:
        """Latest ticket that determined the bit at `position`."""
        if not 0 <= position < self.logical_length:
            raise IndexError(position)
        for commit in reversed(list(self.versions())):
            if commit["kind"] == APPEND:
                if position >= commit["length_before"]:
                    return {"version": commit["version"],
                            "ticket_id": commit["ticket_id"],
                            "ticket_hash": commit["ticket_hash"],
                            "kind": APPEND, "position": position}
            elif commit["kind"] == CORRECTION:
                for entry in commit["entries"]:
                    if entry["position"] == position:
                        return {"version": commit["version"],
                                "ticket_id": commit["ticket_id"],
                                "ticket_hash": commit["ticket_hash"],
                                "kind": CORRECTION, "position": position,
                                "before": entry["before"],
                                "new": entry["new"]}
        initial = self.read_commit(1)
        return {"version": 1, "ticket_id": initial["ticket_id"],
                "ticket_hash": initial["ticket_hash"],
                "kind": "initial", "position": position}

    # ------------------------------------------------------- materialization
    def materialize(self, path: str, start: int | None = None,
                    stop: int | None = None, version: int | None = None,
                    endian: str | None = None) -> dict[str, Any]:
        """Write a real, readable bitarray file for the requested window."""
        window = self.read_window(start, stop, version)
        if endian is not None and endian != window.endian:
            converted = bitarray(endian=endian)
            converted.extend(window)
            window = converted
        blob = serialize(window)
        with open(path, "wb") as fh:
            fh.write(blob)
        back = deserialize(blob)  # prove the artifact really reads back
        if back != window:
            raise AssertionError("materialized bitmap failed read-back check")
        number = self.head_version if version is None else version
        return {
            "path": os.path.abspath(path),
            "version": number,
            "window_start": 0 if start is None else start,
            "window_stop": len(window) + (0 if start is None else start),
            "logical_length": len(window),
            "endian": window.endian,
            "pad_bits": window.padbits,
            "ones": window.count(1),
            "zeros": window.count(0),
            "is_empty_window": len(window) == 0,
            "file_sha256": _sha256(blob),
            "readback_verified": True,
        }
