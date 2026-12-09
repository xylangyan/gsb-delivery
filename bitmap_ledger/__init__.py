"""
bitmap_ledger: a versioned, ticket-gated bitmap store.

See README.md in this package directory for the full scenario walkthrough.
"""
from __future__ import annotations

import hashlib
import os

from .encoding import (
    DENSE, SPARSE, encode_chunk, decode_chunk, choose_encoding,
    uleb128_encode,
)
from .tickets import (
    Ticket, TicketError, TicketRejected, CORRECTION, APPEND,
)
from .store import BitmapStore, ChunkRef

__all__ = [
    "BitmapStore",
    "ChunkRef",
    "Ticket",
    "TicketError",
    "TicketRejected",
    "CORRECTION",
    "APPEND",
    "DENSE",
    "SPARSE",
    "encode_chunk",
    "decode_chunk",
    "choose_encoding",
    "open_store",
    "verify_store",
    "load_ticket",
]


def open_store(root: str, chunk_size: int = 4096) -> BitmapStore:
    return BitmapStore(root, chunk_size=chunk_size)


def load_ticket(path_or_dict) -> Ticket:
    if isinstance(path_or_dict, dict):
        return Ticket.from_dict(path_or_dict)
    return Ticket.from_file(path_or_dict)


def verify_store(store: BitmapStore) -> dict:
    """
    Audit every version: chunk hashes, declared endianness/logical length,
    zero padding, ones counts and the commit hash chain.
    """
    report = {"versions": [], "ok": True}
    prev_commit = None
    for commit in store.versions():
        entry = {"version": commit["version"], "errors": []}
        if commit["prev_commit"] != prev_commit:
            entry["errors"].append("commit chain broken")
        length_sum = 0
        ones_sum = 0
        for ref_dict in commit["chunks"]:
            ref = ChunkRef.from_dict(ref_dict)
            path = store._chunk_path(ref.hash)
            if not os.path.exists(path):
                entry["errors"].append("missing chunk %s" % ref.hash)
                report["ok"] = False
                continue
            with open(path, "rb") as fh:
                blob = fh.read()
            digest = hashlib.sha256(blob).hexdigest()
            if digest != ref.hash:
                entry["errors"].append("hash mismatch for chunk %s" % ref.hash)
            chunk = decode_chunk(blob)
            if chunk.endian != ref.endian:
                entry["errors"].append("endian mismatch for chunk %s"
                                       % ref.hash)
            if len(chunk) != ref.length:
                entry["errors"].append("length mismatch for chunk %s"
                                       % ref.hash)
            if chunk.count(1) != ref.ones:
                entry["errors"].append("ones count mismatch for chunk %s"
                                       % ref.hash)
            pad = (-ref.length) % 8
            if pad and ref.encoding == "dense":
                # padding lives in the last raw byte: high bits for little
                # endian, low bits for big endian; it must always be zero
                last_byte = blob[5 + len(uleb128_encode(ref.length)) +
                                 (ref.length + 7) // 8 - 1]
                mask = ((1 << pad) - 1) if ref.endian == "big" \
                    else (((1 << pad) - 1) << (8 - pad)) & 0xFF
                if last_byte & mask:
                    entry["errors"].append("non-zero padding in chunk %s"
                                           % ref.hash)
            length_sum += len(chunk)
            ones_sum += chunk.count(1)
        if length_sum != commit["logical_length"]:
            entry["errors"].append(
                "chunks cover %d bits but logical length is %d"
                % (length_sum, commit["logical_length"]))
        if ones_sum != commit["rank_after"]:
            entry["errors"].append("rank mismatch")
        if entry["errors"]:
            report["ok"] = False
        report["versions"].append(entry)
        prev_commit = commit["commit_hash"]
    return report
