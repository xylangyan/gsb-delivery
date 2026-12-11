# -*- coding: utf-8 -*-
"""Batch archive layout and crash-safe publication.

An archive directory contains:

* ``source.csv``        - byte-exact copy of the received original volume;
* ``source.sha256``      - hash of that copy;
* ``records.jsonl``      - one provenance record per source CSV record with
                          absolute byte spans and note-cell decisions;
* ``defects.jsonl``     - every original-byte defect with coordinates;
* ``blockers.jsonl``    - the cells that block a pending-review batch;
* ``swapped.csv``       - the repair-side deliverable (only when released);
* ``readback.json``     - reopen-and-verify result for the product;
* ``review.json``       - present for batches held for review;
* ``manifest.json``     - authoritative batch manifest, written last.

New products are always written to a temporary file in the same directory and
published with ``os.replace``, so a failure never leaves a half product at the
final path and a previously saved complete file stays readable.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import uuid
from datetime import datetime, timezone
from typing import Any, BinaryIO, Dict, Optional


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def sha256_file(path: str, block_size: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(block_size)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def copy_byte_exact(source: str, destination: str, block_size: int = 1 << 20) -> Dict[str, Any]:
    """Stream-copy a file and return size plus sha256 without loading it.

    The copy lands in a same-directory temporary file and is atomically
    replaced, so a failure never leaves a truncated file at ``destination``.
    """
    directory = os.path.dirname(os.path.abspath(destination))
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        prefix=".source-copy-", suffix=os.path.basename(destination), dir=directory
    )
    digest = hashlib.sha256()
    size = 0
    try:
        with open(source, "rb") as src, os.fdopen(fd, "wb") as dst:
            while True:
                block = src.read(block_size)
                if not block:
                    break
                dst.write(block)
                digest.update(block)
                size += len(block)
            dst.flush()
            os.fsync(dst.fileno())
        os.replace(tmp_path, destination)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return {"bytes": size, "sha256": digest.hexdigest()}


def atomic_write_bytes(path: str, data: bytes) -> None:
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp-", suffix="-" + os.path.basename(path), dir=directory)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def atomic_write_json(path: str, payload: Any) -> None:
    atomic_write_bytes(
        path,
        (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n").encode("utf-8"),
    )


class JsonlSink:
    """Append JSON records one at a time; memory use stays per-record."""

    def __init__(self, path: str):
        self.path = path
        self.handle = open(path, "wb")
        self.count = 0

    def write(self, payload: Dict[str, Any]) -> None:
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.handle.write(line + b"\n")
        self.count += 1

    def flush(self) -> None:
        self.handle.flush()

    def close(self) -> None:
        if not self.handle.closed:
            self.handle.flush()
            os.fsync(self.handle.fileno())
            self.handle.close()

    def __enter__(self) -> "JsonlSink":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


class BatchArchive:
    def __init__(self, path: str):
        self.path = os.path.abspath(path)
        self.source = os.path.join(self.path, "source.csv")
        self.source_hash = os.path.join(self.path, "source.sha256")
        self.records = os.path.join(self.path, "records.jsonl")
        self.defects = os.path.join(self.path, "defects.jsonl")
        self.blockers = os.path.join(self.path, "blockers.jsonl")
        self.swapped = os.path.join(self.path, "swapped.csv")
        self.readback = os.path.join(self.path, "readback.json")
        self.review = os.path.join(self.path, "review.json")
        self.manifest = os.path.join(self.path, "manifest.json")

    def prepare(self, force: bool = False) -> None:
        if os.path.exists(self.path):
            if not force or not os.path.isdir(self.path):
                raise FileExistsError(
                    f"archive already exists: {self.path} (use force=True to refresh)"
                )
        os.makedirs(self.path, exist_ok=True)

    def candidate_product(self) -> str:
        return os.path.join(self.path, f".swapped.tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}.csv")

    def publish_product(self, candidate: str) -> None:
        directory = os.path.dirname(self.swapped)
        os.makedirs(directory, exist_ok=True)
        os.replace(candidate, self.swapped)

    def discard_candidate(self, candidate: Optional[str]) -> None:
        if candidate and os.path.exists(candidate):
            try:
                os.unlink(candidate)
            except OSError:
                pass
        for name in os.listdir(self.path) if os.path.isdir(self.path) else []:
            if name.startswith(".swapped.tmp-"):
                try:
                    os.unlink(os.path.join(self.path, name))
                except OSError:
                    pass

    def write_source_hash(self, digest: str) -> None:
        atomic_write_bytes(self.source_hash, digest.encode("ascii") + b"\n")

    def write_manifest(self, manifest: Dict[str, Any]) -> None:
        atomic_write_json(self.manifest, manifest)

    def write_review(self, review: Dict[str, Any]) -> None:
        atomic_write_json(self.review, review)

    def write_readback(self, readback: Dict[str, Any]) -> None:
        atomic_write_json(self.readback, readback)

    def existing_complete_product(self) -> bool:
        return os.path.isfile(self.swapped) and os.path.isfile(self.manifest)

    def remove_review_marker(self) -> None:
        if os.path.exists(self.review):
            os.unlink(self.review)


def default_archive_path(out_root: str, source_path: str) -> str:
    stem = os.path.splitext(os.path.basename(source_path))[0] or "batch"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    suffix = uuid.uuid4().hex[:8]
    return os.path.join(out_root, f"{stem}-{stamp}-{suffix}")


def remove_path(path: str) -> None:
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path, ignore_errors=True)
    elif os.path.exists(path):
        os.unlink(path)
