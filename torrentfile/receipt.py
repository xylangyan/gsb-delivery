#! /usr/bin/python3
# -*- coding: utf-8 -*-

"""
Per-chunk integrity receipts for v1 torrent offline copies.

The ReceiptChecker audits a local, read-only copy of v1 torrent content
against the signed manifest (the info dictionary) and produces a per-chunk
receipt.  Each chunk is reported as one of:

- ``verified``         : assembled bytes match the signed piece hash.
- ``digest-mismatch``  : full-length bytes exist for every segment but no
                         combination reproduces the signed piece hash.
- ``missing``          : at least one segment has no full-length source.

Segments inside a chunk are classified as ``real-bytes`` (read from a local
file) or ``declared-padding`` (manifest entry carrying ``attr=p``; verified
as zeros without touching the disk).  Missing portions of regular files are
never zero-filled to force a pass.

When a manifest file has several backup candidates, every candidate is
evaluated as a stand-in for the *entire* declared length of that file.  A
file only passes when a single candidate witnesses every chunk the file
touches; otherwise the receipt states that no usable copy exists, even if
each chunk individually matched some candidate.  Candidates longer than the
declared length are truncated to the declared prefix: chunk boundaries come
from the signed manifest and never shift.
"""

import os
import json
import logging
from hashlib import sha1  # nosec
from itertools import product
from pathlib import Path

import pyben

from torrentfile.utils import ArgumentError

SHA1 = 20
MAX_COMBINATIONS = 512

VERIFIED = "verified"
DIGEST_MISMATCH = "digest-mismatch"
MISSING = "missing"
REAL_BYTES = "real-bytes"
DECLARED_PADDING = "declared-padding"

logger = logging.getLogger(__name__)


class ReceiptChecker:
    """
    Audit a v1 torrent offline copy and build a per-chunk receipt.

    Parameters
    ----------
    metafile : str
        Path to a v1 ".torrent" file (the signed manifest).
    path : str
        Path to the content root, its parent, or the content file itself.
    candidates : dict, optional
        Mapping of manifest file paths (``/`` separated) to lists of
        alternate local file paths that may stand in for that file.  The
        default on-disk location is always tried first.

    Example
    -------
        >> checker = ReceiptChecker("vol.torrent", "/copy",
        ..                          {"B": ["/backups/B1", "/backups/B2"]})
        >> receipt = checker.results()
    """

    def __init__(self, metafile: str, path: str, candidates: dict = None):
        """
        Construct the ReceiptChecker and parse the signed manifest.
        """
        if not os.path.exists(metafile):
            raise FileNotFoundError(metafile)
        if os.path.isdir(metafile):
            raise ArgumentError(
                "The <metafile> must be a .torrent file. Not a directory")
        self.metafile = metafile
        self.meta = pyben.load(metafile)
        self.info = self.meta["info"]
        if "meta version" in self.info or "pieces" not in self.info:
            raise ArgumentError(
                "ReceiptChecker only supports v1 torrent files")
        self.name = self.info["name"]
        self.piece_length = self.info["piece length"]
        self.pieces = self.info["pieces"]
        self.extra = candidates or {}
        self.root = self.find_root(path)
        self._cache = {}
        self.entries = self.collect_entries()
        self.chunks = self.plan_chunks()
        self._receipt = None

    def find_root(self, path: str) -> Path:
        """
        Locate the content root without modifying anything on disk.

        Parameters
        ----------
        path : str
            content path, its parent directory, or the content file itself

        Returns
        -------
        Path
            absolute path to the torrent content root
        """
        if not os.path.exists(path):
            raise FileNotFoundError(path)
        root = Path(path)
        if root.is_file():
            return root
        if root.name == self.name:
            return root
        if self.name in os.listdir(root):
            return root / self.name
        raise FileNotFoundError(path)

    def collect_entries(self) -> list:
        """
        Collect the signed file entries in manifest order.

        Returns
        -------
        list
            ordered manifest entries with offsets and candidates
        """
        entries = []
        if "length" in self.info:
            entries.append({
                "relpath": self.name,
                "parts": [self.name],
                "length": self.info["length"],
                "attr": None,
                "pad": False,
            })
        else:
            for item in self.info["files"]:
                attr = item.get("attr") or None
                entries.append({
                    "relpath": "/".join(item["path"]),
                    "parts": item["path"],
                    "length": item["length"],
                    "attr": attr,
                    "pad": bool(attr and "p" in attr),
                })
        offset = 0
        for entry in entries:
            entry["offset"] = offset
            offset += entry["length"]
            entry["candidates"] = self.entry_candidates(entry)
            entry["qualified"] = [
                cand for cand in entry["candidates"]
                if self.qualifies(cand, entry["length"])
            ]
            entry["chunks"] = []
        self.total = offset
        return entries

    def entry_candidates(self, entry: dict) -> list:
        """
        Build the ordered candidate list for a manifest entry.

        The default on-disk path always comes first; declared padding
        entries never get candidates because they are verified as zeros
        without any disk lookup.

        Parameters
        ----------
        entry : dict
            the manifest entry

        Returns
        -------
        list
            ordered candidate paths
        """
        if entry["pad"]:
            return []
        if "length" in self.info and self.root.is_file():
            default = str(self.root)
        else:
            default = str(self.root.joinpath(*entry["parts"]))
        candidates = [default]
        for extra in self.extra.get(entry["relpath"], []):
            extra = str(extra)
            if extra not in candidates:
                candidates.append(extra)
        return candidates

    @staticmethod
    def qualifies(candidate: str, length: int) -> bool:
        """
        Check that a candidate can stand in for the full declared length.

        A candidate must be a regular file at least ``length`` bytes long.
        Trailing bytes beyond the declared length are ignored so chunk
        boundaries taken from the signed manifest never shift.

        Parameters
        ----------
        candidate : str
            path to the candidate file
        length : int
            declared length from the signed manifest

        Returns
        -------
        bool
            True when the candidate covers the full declared length
        """
        return (os.path.isfile(candidate)
                and os.path.getsize(candidate) >= length)

    def plan_chunks(self) -> list:
        """
        Slice the signed byte stream into piece-length chunks.

        Returns
        -------
        list
            chunk plans with segment mappings back to manifest entries
        """
        chunks = []
        start = 0
        index = 0
        while start < self.total or (self.total == 0 and index == 0):
            end = min(start + self.piece_length, self.total)
            segments = []
            for eidx, entry in enumerate(self.entries):
                lo = max(start, entry["offset"])
                hi = min(end, entry["offset"] + entry["length"])
                if lo < hi:
                    segments.append({
                        "entry": eidx,
                        "file_offset": lo - entry["offset"],
                        "length": hi - lo,
                    })
                    if index not in entry["chunks"]:
                        entry["chunks"].append(index)
            chunks.append({
                "index": index,
                "offset": start,
                "length": end - start,
                "expected": self.pieces[index * SHA1:(index + 1) * SHA1],
                "segments": segments,
                "witness": None,
            })
            start = end
            index += 1
            if self.total == 0:
                break
        return chunks

    def read_segment(self, source: str, offset: int, length: int) -> bytes:
        """
        Read a segment from a local candidate file (read-only, cached).

        Parameters
        ----------
        source : str
            candidate file path
        offset : int
            byte offset inside the candidate file
        length : int
            number of bytes to read

        Returns
        -------
        bytes
            the requested bytes
        """
        key = (source, offset, length)
        if key not in self._cache:
            with open(source, "rb") as data:
                data.seek(offset)
                self._cache[key] = data.read(length)
        return self._cache[key]

    def segment_bytes(self, segment: dict, source) -> bytes:
        """
        Return the byte content of one segment from the given source.

        Parameters
        ----------
        segment : dict
            the chunk segment
        source : str | None
            candidate path, or None for declared padding

        Returns
        -------
        bytes
            zeros for declared padding, file bytes otherwise
        """
        if source is None:
            return bytes(segment["length"])
        return self.read_segment(source, segment["file_offset"],
                                 segment["length"])

    def verify_chunks(self):
        """
        Search every chunk for a candidate assembly matching its hash.

        A chunk passes when one combination of segment sources reproduces
        the signed piece hash.  Every (entry, candidate) pair taking part
        in a matching assembly is recorded as a witness for that chunk.
        Regular files without a full-length source are reported missing;
        their bytes are never synthesized.
        """
        self.witnesses = {}
        for chunk in self.chunks:
            source_lists = []
            for segment in chunk["segments"]:
                entry = self.entries[segment["entry"]]
                if entry["pad"]:
                    source_lists.append([None])
                else:
                    source_lists.append(list(entry["qualified"]))
            chunk["sources"] = source_lists
            if any(not sources for sources in source_lists):
                continue
            combos = 1
            for sources in source_lists:
                combos *= len(sources)
            if combos > MAX_COMBINATIONS:
                raise ArgumentError(
                    "Too many candidate combinations for chunk "
                    f"{chunk['index']}: {combos}")
            for combo in product(*source_lists):
                data = b"".join(
                    self.segment_bytes(seg, src)
                    for seg, src in zip(chunk["segments"], combo))
                if sha1(data).digest() == chunk["expected"]:  # nosec
                    if chunk["witness"] is None:
                        chunk["witness"] = combo
                    for seg, src in zip(chunk["segments"], combo):
                        if src is not None:
                            key = (seg["entry"], src)
                            self.witnesses.setdefault(key, set()).add(
                                chunk["index"])

    def resolve_files(self):
        """
        Choose one candidate per file covering every chunk it touches.

        A file passes only when a single candidate witnesses all of its
        chunks.  When adjacent chunks match different candidates the file
        is reported as unresolvable: no single usable copy exists.
        """
        for eidx, entry in enumerate(self.entries):
            if entry["pad"]:
                entry["status"] = "pad"
                entry["chosen"] = None
                continue
            if entry["length"] == 0:
                entry["status"] = "ok"
                entry["chosen"] = (entry["qualified"][0]
                                   if entry["qualified"] else None)
                continue
            needed = set(entry["chunks"])
            covering = [
                cand for cand in entry["qualified"]
                if needed <= self.witnesses.get((eidx, cand), set())
            ]
            if covering:
                entry["status"] = "ok"
                entry["chosen"] = covering[0]
            elif entry["qualified"]:
                entry["status"] = "unresolvable"
                entry["chosen"] = None
            else:
                entry["status"] = "missing"
                entry["chosen"] = None

    def chunk_status(self, chunk: dict) -> str:
        """
        Determine the receipt status of a single chunk.

        Parameters
        ----------
        chunk : dict
            the chunk plan after verification

        Returns
        -------
        str
            verified | digest-mismatch | missing
        """
        if chunk["witness"] is not None:
            return VERIFIED
        if any(not sources for sources in chunk["sources"]):
            return MISSING
        return DIGEST_MISMATCH

    def segment_source(self, chunk: dict, segment: dict, combo):
        """
        Pick the reported source for one segment of a chunk.

        Resolved files report their single chosen candidate so the whole
        volume tells one consistent story; unresolved files fall back to
        the per-chunk witness (if any), exposing the conflicting copies.

        Parameters
        ----------
        chunk : dict
            the chunk plan
        segment : dict
            the segment inside the chunk
        combo : tuple | None
            the witness combination for this chunk, when one exists

        Returns
        -------
        str | None
            source path, or None for declared padding / no source
        """
        entry = self.entries[segment["entry"]]
        if entry["pad"]:
            return None
        if entry["status"] == "ok" and entry["chosen"]:
            return entry["chosen"]
        if combo is not None:
            position = chunk["segments"].index(segment)
            return combo[position]
        if entry["qualified"]:
            return entry["qualified"][0]
        return None

    def build_receipt(self) -> dict:
        """
        Assemble the full per-chunk receipt for the offline copy.

        Returns
        -------
        dict
            JSON-serializable receipt with chunk, segment, file and
            volume-level evidence
        """
        self.verify_chunks()
        self.resolve_files()
        chunks = []
        for chunk in self.chunks:
            status = self.chunk_status(chunk)
            combo = chunk["witness"]
            segments = []
            assembled = []
            complete_sources = True
            for segment in chunk["segments"]:
                entry = self.entries[segment["entry"]]
                source = self.segment_source(chunk, segment, combo)
                if entry["pad"]:
                    kind = DECLARED_PADDING
                    seg_status = VERIFIED
                elif source is None:
                    kind = REAL_BYTES
                    seg_status = MISSING
                    complete_sources = False
                else:
                    kind = REAL_BYTES
                    seg_status = (VERIFIED if status == VERIFIED else
                                  "present-unverified")
                segments.append({
                    "file": entry["relpath"],
                    "file_offset": segment["file_offset"],
                    "length": segment["length"],
                    "kind": kind,
                    "source": source,
                    "status": seg_status,
                })
                if source is not None or entry["pad"]:
                    assembled.append(self.segment_bytes(segment, source))
            actual = None
            if complete_sources and assembled:
                actual = sha1(b"".join(assembled)).hexdigest()  # nosec
            chunks.append({
                "index": chunk["index"],
                "offset": chunk["offset"],
                "length": chunk["length"],
                "status": status,
                "expected": chunk["expected"].hex(),
                "actual": actual,
                "segments": segments,
            })
        files = []
        for eidx, entry in enumerate(self.entries):
            record = {
                "path": entry["relpath"],
                "length": entry["length"],
                "attr": entry["attr"],
                "chunks": entry["chunks"],
                "status": entry["status"],
                "source": entry["chosen"],
            }
            if entry["status"] == "unresolvable":
                record["reason"] = (
                    "no single candidate covers every chunk of this file")
                record["candidates"] = [{
                    "path": cand,
                    "chunks": sorted(self.witnesses.get((eidx, cand), set())),
                } for cand in entry["qualified"]]
            files.append(record)
        complete = (all(c["status"] == VERIFIED for c in chunks) and all(
            f["status"] in ("ok", "pad") for f in files))
        return {
            "metafile": self.metafile,
            "name": self.name,
            "piece_length": self.piece_length,
            "total": self.total,
            "complete": complete,
            "chunks": chunks,
            "files": files,
        }

    def results(self) -> dict:
        """
        Generate the receipt once and cache it for future calls.

        Returns
        -------
        dict
            the per-chunk integrity receipt
        """
        if self._receipt is None:
            self._receipt = self.build_receipt()
            verdict = "complete" if self._receipt["complete"] else "incomplete"
            self.log_msg("Receipt for %s: %s", self.metafile, verdict)
        return self._receipt

    @staticmethod
    def log_msg(*args):
        """
        Log a formatted message about the receipt outcome.
        """
        message = args[0]
        if len(args) > 1:
            message = message % tuple(args[1:])
        logger.info(message)

    def to_json(self, indent: int = 2) -> str:
        """
        Serialize the receipt as JSON evidence.

        Parameters
        ----------
        indent : int
            indentation level for the JSON document

        Returns
        -------
        str
            the receipt as a JSON string
        """
        return json.dumps(self.results(), indent=indent)
