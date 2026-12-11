"""Versioned store: every publish is atomic, every version is immutable.

A request pins one version (explicitly or the current one at request start)
and all three surfaces — web display, settlement values and the revision
copy — are served from that same immutable snapshot, so downloads
interleaved with correction publishes never mix versions.
"""

import hashlib
import threading

from .approvals import ApprovalRejected, build_revision
from .formatting import render_display
from .model import cell_ref, cells_in_range, parse_range
from .workbook import load_index, read_cells


class Version:
    """One immutable published file version."""

    def __init__(self, number, data):
        self.number = number
        self.data = data
        self.digest = hashlib.sha256(data).hexdigest()
        self.index = load_index(data)

    def info(self):
        return {
            "version": self.number,
            "digest": self.digest,
            "sheet": self.index.sheet_name,
            "merges": len(self.index.merges),
        }


class DiscountStore:
    def __init__(self, workbook_bytes):
        self._lock = threading.Lock()
        self._versions = {}
        first = Version(1, workbook_bytes)
        self._versions[1] = first
        self._current = 1

    @classmethod
    def from_path(cls, path):
        with open(path, "rb") as fh:
            return cls(fh.read())

    def current_version(self):
        return self._current

    def get(self, number=None):
        if number is None:
            number = self._current
        try:
            return self._versions[number]
        except KeyError:
            raise KeyError("unknown version: %r" % (number,))

    def approve(self, payload):
        """Publish a correction as a new version, or reject without publishing."""
        with self._lock:
            current = self._versions[self._current]
            try:
                new_bytes, report = build_revision(current.data, current.index, payload)
            except ApprovalRejected as exc:
                return {
                    "published": False,
                    "reason": str(exc),
                    "version": self._current,
                    "digest": current.digest,
                }
            number = self._current + 1
            version = Version(number, new_bytes)
            self._versions[number] = version
            self._current = number
            result = {"published": True}
            result.update(version.info())
            result.update(report)
            return result

    def window(self, range_text, version=None):
        """Read one narrow window: display strings, numbers and anchors.

        Only the window cells plus the anchors of merges touching the window
        are read from the sheet; no whole-sheet copy is produced.
        """
        version = self.get(version)
        rng = parse_range(range_text)
        cells = cells_in_range(*rng)
        merges = version.index.merges_intersecting(rng)
        needed = set(cells)
        for merge in merges:
            needed.add((merge[0], merge[1]))
        stored, rows_scanned = read_cells(version.data, version.index, needed)
        result = {}
        for row, col in cells:
            ref = cell_ref(row, col)
            merge = version.index.merge_containing(row, col)
            if merge is not None:
                anchor = (merge[0], merge[1])
                value, fmt = stored.get(anchor, (None, "General"))
                result[ref] = {
                    "kind": "merged",
                    "value": value,
                    "display": render_display(value, fmt),
                    "anchor": cell_ref(*anchor),
                }
            elif (row, col) in stored:
                value, fmt = stored[(row, col)]
                result[ref] = {
                    "kind": "value",
                    "value": value,
                    "display": render_display(value, fmt),
                    "anchor": ref,
                }
            else:
                result[ref] = {
                    "kind": "blank",
                    "value": None,
                    "display": None,
                    "anchor": None,
                }
        return {
            "version": version.number,
            "digest": version.digest,
            "range": range_text,
            "rows_scanned": rows_scanned,
            "cells": result,
        }

    def revision_copy(self, version=None):
        """The openable revised workbook (副册) for one version."""
        version = self.get(version)
        return version
