"""Build and verify multiple MRC views that share one physical data body.

Two stations (for example a reconstruction station and an acceptance
station) often need to *group the same source slices differently*: one sees
the volume as ``N`` sections of ``(sy, sx)`` pixels, the other as ``N/k``
sections of ``(k*sy, sx)`` pixels, or reinterprets the same bytes with a
different MRC mode.  Exporting each view separately costs one full data copy
per view, and naive space-saving tricks (such as dropping slices whose
pixels happen to be identical) corrupt the slice numbering of the other
view.

This module delivers several view files that

* each open with the native :mod:`mrcfile` reader (and validator),
* share a single physical data body on disk, using copy-on-write clones
  (APFS ``clonefile(2)``; graceful fallback to a plain copy elsewhere),
* carry truthful headers: each view's real shape, slice order, MRC mode and
  statistics (``dmin``/``dmax``/``dmean``) can be re-checked from its header
  and the *same* shared data body,
* never merge or drop source slice serial numbers, even when two serials
  have pixel-identical content,
* keep previously approved ("frozen") view files bit-for-bit intact, so they
  still verify against their original sign-off after later approved changes.

Layout planning
---------------
:func:`plan_views` checks whether the requested views can coexist over one
shared byte stream.  All views must flatten to the same physical slice
order, use byte-compatible section shapes and agree on one extended-header
size.  When several shared layouts are feasible (for example whether
approved old views can be folded into the share) the plan with the smallest
estimated on-disk footprint is selected.  If the views cannot coexist,
a :class:`ConflictError` is raised carrying a machine-checkable conflict
report (the conflicting groups and serial numbers) instead of writing
anything.

Budgets
-------
Bulk data is streamed through ``os.pread``/``os.pwrite`` in bounded chunks
(default 8 MiB); no mmap of the data body is ever materialised in RAM, so
building or re-opening the views of a several-hundred-megabyte volume adds
only a few tens of MiB of RSS (well under a 96 MiB budget).  Because the
data body is shared, the measured on-disk data for the whole batch stays
within one approved copy plus a few KiB of per-file headers.

Statistics convention
---------------------
``dmin``/``dmax``/``dmean`` are accumulated in float64 over 8 MiB chunks and
stored as float32, per view, using that view's own MRC mode (dtype).  The
same function is used at build and verify time, so header statistics are
exactly reproducible from the shared data body.  For complex data (mode 4)
the MRC "unset" convention is used (``dmin=0, dmax=-1, dmean=-2``), matching
:meth:`mrcfile.mrcobject.MrcObject.update_header_stats`.
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

import numpy as np

from .dtypes import HEADER_DTYPE
from .load_functions import mmap as _mrc_mmap
from .load_functions import new_mmap as _mrc_new_mmap
from .mrcinterpreter import MrcInterpreter
from .utils import dtype_from_mode

__all__ = [
    "ConflictError",
    "Plan",
    "ViewSpec",
    "apply_approved_change",
    "build",
    "main",
    "plan_views",
    "read_source_meta",
    "verify",
]

HEADER_LEN = 1024
FORMAT_ID = "mrcfile-shared-views/1"
DEFAULT_CHUNK_BYTES = 8 * 1024 * 1024
_DISK_BLOCK = 4096


# ---------------------------------------------------------------------------
# Exceptions and data classes
# ---------------------------------------------------------------------------


class ConflictError(Exception):
    """Raised when the requested views cannot share one data body.

    The ``report`` attribute is a JSON-serialisable dict describing every
    conflict found, including the conflicting slice groups and serial
    numbers, so the failure can be reviewed without re-running the build.
    """

    def __init__(self, report: dict):
        """Store the conflict report and render it as the exception message."""
        self.report = report
        super().__init__(json.dumps(report, indent=2, default=str))


@dataclass
class ViewSpec:
    """One station's requested view of the shared source slices.

    Args:
        name: View name (used for the output file and manifest entry).
        groups: Per-section groups of source slice serial numbers, in this
            view's section order.  Mutually exclusive with ``group_size``.
        group_size: Convenience form of ``groups``: consecutive groups of
            this many serials, in serial order.
        mode: MRC mode for this view.  Defaults to the source mode.  A
            different mode reinterprets the same bytes (itemsize must divide
            the section bytes evenly).
        section_shape: ``(ny, nx)`` of one section.  Defaults to
            ``(k*sy, sx)`` for groups of ``k`` serials when the itemsize is
            unchanged; required otherwise.
        axes: ``(mapc, mapr, maps)`` axis labelling for this view's header.
        voxel_size: Voxel size in angstroms; defaults to the source's.
        ispg: Space group number; defaults to the source's.
        exttyp: Extended header type (4 bytes), shared by the whole plan.
        extended_header: This view's extended header bytes (padded/truncated
            to the plan's common ``nsymbt``).
        file: Output file name relative to the output directory.
    """

    name: str
    groups: list[tuple[int, ...]] | None = None
    group_size: int | None = None
    mode: int | None = None
    section_shape: tuple[int, int] | None = None
    axes: tuple[int, int, int] = (1, 2, 3)
    voxel_size: float | None = None
    ispg: int | None = None
    exttyp: bytes | None = None
    extended_header: bytes = b""
    file: str | None = None


@dataclass
class PlannedView:
    spec: ViewSpec
    shape: tuple[int, int, int]  # (nz, ny, nx)
    mode: int
    out_name: str


@dataclass
class Plan:
    """A feasible shared-layout delivery plan.

    Attributes:
        batch: Batch name.
        views: The planned new view files.
        order: Physical source-slice order shared by all views.
        nsymbt: Common extended-header size (data offset is 1024 + nsymbt).
        exttyp: Common extended-header type, if any.
        data_bytes: Size of the shared data body in bytes.
        slice_bytes: Size of one source slice in bytes.
        source: Source volume metadata.
        old_views: Retention plan for approved old views.
        alternatives: Candidate layouts with estimated on-disk bytes; exactly
            one has ``selected`` true (the smallest estimate).
        estimated_disk_bytes: Estimated on-disk footprint of the selected
            layout.
        identity_order: True when the physical order equals the source
            order (the base file can then be a zero-copy clone).
    """

    batch: str
    views: list[PlannedView]
    order: list[int]  # physical slice order shared by all views
    nsymbt: int
    exttyp: bytes | None
    data_bytes: int
    slice_bytes: int
    source: dict
    old_views: list[dict] = field(default_factory=list)
    alternatives: list[dict] = field(default_factory=list)
    estimated_disk_bytes: int = 0
    identity_order: bool = True

    def to_dict(self) -> dict:
        """Return a JSON-serialisable summary of the plan."""
        return {
            "batch": self.batch,
            "order": self.order,
            "identity_order": self.identity_order,
            "nsymbt": self.nsymbt,
            "exttyp": self.exttyp.decode("ascii") if self.exttyp else None,
            "data_bytes": self.data_bytes,
            "slice_bytes": self.slice_bytes,
            "views": [
                {
                    "name": pv.spec.name,
                    "file": pv.out_name,
                    "shape": list(pv.shape),
                    "mode": pv.mode,
                    "axes": list(pv.spec.axes),
                    "groups": [list(g) for g in pv.spec.groups or []],
                }
                for pv in self.views
            ],
            "old_views": self.old_views,
            "alternatives": self.alternatives,
            "estimated_disk_bytes": self.estimated_disk_bytes,
        }


# ---------------------------------------------------------------------------
# Low-level helpers
# ---------------------------------------------------------------------------


def _ceil_block(nbytes: int) -> int:
    return -(-nbytes // _DISK_BLOCK) * _DISK_BLOCK


def _share_file(src: str, dst: str) -> str:
    """Create ``dst`` sharing ``src``'s extents (copy-on-write clone).

    Falls back to a plain copy when cloning is unsupported; returns the
    method actually used (``"clonefile"``, ``"cp -c"`` or ``"copy"``).
    """
    if os.path.exists(dst):
        os.unlink(dst)
    try:
        libc = ctypes.CDLL("libSystem.B.dylib", use_errno=True)
        clonefile = libc.clonefile
    except (OSError, AttributeError):
        clonefile = None
    if clonefile is not None:
        rc = clonefile(os.fsencode(src), os.fsencode(dst), 0)
        if rc == 0:
            return "clonefile"
    try:
        rc = subprocess.run(  # noqa: S603 - fixed trusted arguments
            ["/bin/cp", "-c", src, dst],
            check=False,
            capture_output=True,
        ).returncode
        if rc == 0:
            return "cp -c"
    except OSError:
        pass
    shutil.copyfile(src, dst)
    return "copy"


def _read_chunks(
    path: str, offset: int, nbytes: int, chunk_bytes: int
) -> Iterator[bytes]:
    with open(path, "rb", buffering=0) as f:
        fd = f.fileno()
        pos = offset
        remaining = nbytes
        while remaining > 0:
            want = min(chunk_bytes, remaining)
            buf = os.pread(fd, want, pos)
            if not buf:
                raise OSError(f"short read on {path} at offset {pos}")
            pos += len(buf)
            remaining -= len(buf)
            yield buf


def _write_at(path: str, offset: int, data: bytes) -> None:
    with open(path, "r+b", buffering=0) as f:
        fd = f.fileno()
        view = memoryview(data)
        pos = offset
        while pos < offset + len(data):
            pos += os.pwrite(fd, view[pos - offset :], pos)


def _copy_range(  # noqa: PLR0913
    src_fd: int,
    src_off: int,
    dst_fd: int,
    dst_off: int,
    nbytes: int,
    chunk_bytes: int,
) -> None:
    pos = 0
    while pos < nbytes:
        want = min(chunk_bytes, nbytes - pos)
        buf = os.pread(src_fd, want, src_off + pos)
        if not buf:
            raise OSError("short read during copy")
        written = 0
        while written < len(buf):
            written += os.pwrite(dst_fd, buf[written:], dst_off + pos + written)
        pos += len(buf)


def _hash_order(
    path: str, data_off: int, order: list[int], slice_bytes: int, chunk_bytes: int
) -> tuple[str, list[str | None]]:
    """Hash the data region as a whole and each source serial separately."""
    data_sha = hashlib.sha256()
    serial_sha: list[str | None] = [None] * len(order)
    with open(path, "rb", buffering=0) as f:
        fd = f.fileno()
        for pos, serial in enumerate(order):
            h = hashlib.sha256()
            remaining = slice_bytes
            off = data_off + pos * slice_bytes
            while remaining > 0:
                buf = os.pread(fd, min(chunk_bytes, remaining), off)
                if not buf:
                    raise OSError(f"short read on {path} at offset {off}")
                h.update(buf)
                data_sha.update(buf)
                off += len(buf)
                remaining -= len(buf)
            serial_sha[serial] = h.hexdigest()
    return data_sha.hexdigest(), serial_sha


def _hash_region(path: str, offset: int, nbytes: int, chunk_bytes: int) -> str:
    h = hashlib.sha256()
    for buf in _read_chunks(path, offset, nbytes, chunk_bytes):
        h.update(buf)
    return h.hexdigest()


def _stream_stats(
    path: str, offset: int, nbytes: int, dtype: np.dtype, chunk_bytes: int
) -> dict:
    """Reproducible header statistics for one view of the shared body.

    Accumulated in float64 and rounded to float32 at the end; complex data
    follows the mrcfile "unset" convention.
    """
    if dtype.kind == "c":
        return {"dmin": 0.0, "dmax": -1.0, "dmean": -2.0}
    dmin = None
    dmax = None
    total = 0.0
    count = 0
    for buf in _read_chunks(path, offset, nbytes, chunk_bytes):
        arr = np.frombuffer(buf, dtype=dtype)
        if arr.size == 0:
            continue
        lo = arr.min()
        hi = arr.max()
        dmin = lo if dmin is None else min(dmin, lo)
        dmax = hi if dmax is None else max(dmax, hi)
        total += float(arr.sum(dtype=np.float64))
        count += arr.size
    if count == 0:
        return {"dmin": 0.0, "dmax": -1.0, "dmean": -2.0}
    return {
        "dmin": float(np.float32(dmin)),
        "dmax": float(np.float32(dmax)),
        "dmean": float(np.float32(total / count)),
    }


def _patch_header(  # noqa: PLR0913
    path: str,
    *,
    shape: tuple[int, int, int],
    mode: int,
    axes: tuple[int, int, int],
    stats: dict,
    nsymbt: int,
    exttyp: bytes | None,
    voxel_size: float,
    ispg: int,
) -> None:
    """Rewrite a view file's 1024-byte MRC header in place."""
    nz, ny, nx = shape
    with open(path, "r+b", buffering=0) as f:
        hdr = (
            np.frombuffer(os.pread(f.fileno(), HEADER_LEN, 0), dtype=HEADER_DTYPE)
            .copy()
            .view(np.recarray)
        )
        hdr.nx = nx
        hdr.ny = ny
        hdr.nz = nz
        hdr.mode = mode
        hdr.nxstart = 0
        hdr.nystart = 0
        hdr.nzstart = 0
        hdr.mx = nx
        hdr.my = ny
        hdr.mz = nz
        hdr.mapc = axes[0]
        hdr.mapr = axes[1]
        hdr.maps = axes[2]
        hdr.cella = (nx * voxel_size, ny * voxel_size, nz * voxel_size)
        hdr.cellb = (90.0, 90.0, 90.0)
        hdr.dmin = stats["dmin"]
        hdr.dmax = stats["dmax"]
        hdr.dmean = stats["dmean"]
        hdr.rms = -1
        hdr.ispg = ispg
        hdr.nsymbt = nsymbt
        if exttyp is not None:
            hdr.exttyp = exttyp
        os.pwrite(f.fileno(), hdr.tobytes(), 0)


def _patch_header_stats(path: str, stats: dict) -> None:
    """Update only the statistics fields of a view file's header."""
    with open(path, "r+b", buffering=0) as f:
        hdr = (
            np.frombuffer(os.pread(f.fileno(), HEADER_LEN, 0), dtype=HEADER_DTYPE)
            .copy()
            .view(np.recarray)
        )
        hdr.dmin = stats["dmin"]
        hdr.dmax = stats["dmax"]
        hdr.dmean = stats["dmean"]
        os.pwrite(f.fileno(), hdr.tobytes(), 0)


def _signoff(entry: dict) -> str:
    """Content signature ("sign-off") of a manifest view entry."""
    payload = {k: v for k, v in entry.items() if k != "signoff"}
    canon = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def _files_equal(path_a: str, path_b: str, chunk_bytes: int) -> bool:
    size_a = os.path.getsize(path_a)
    if size_a != os.path.getsize(path_b):
        return False
    offset = 0
    remaining = size_a
    with open(path_a, "rb", buffering=0) as fa, open(path_b, "rb", buffering=0) as fb:
        while remaining > 0:
            want = min(chunk_bytes, remaining)
            ba = os.pread(fa.fileno(), want, offset)
            bb = os.pread(fb.fileno(), want, offset)
            if ba != bb:
                return False
            offset += want
            remaining -= want
    return True


def _regions_equal(  # noqa: PLR0913
    path_a: str,
    off_a: int,
    path_b: str,
    off_b: int,
    nbytes: int,
    chunk_bytes: int,
) -> bool:
    pos = 0
    with open(path_a, "rb", buffering=0) as fa, open(path_b, "rb", buffering=0) as fb:
        while pos < nbytes:
            want = min(chunk_bytes, nbytes - pos)
            if os.pread(fa.fileno(), want, off_a + pos) != os.pread(
                fb.fileno(), want, off_b + pos
            ):
                return False
            pos += want
    return True


# ---------------------------------------------------------------------------
# Source metadata
# ---------------------------------------------------------------------------


def _header_of(mrc: MrcInterpreter) -> np.recarray:
    h = mrc.header
    if h is None:
        raise RuntimeError(f"MRC object for {mrc!r} has no header")
    return h


def read_source_meta(path: str | os.PathLike[str]) -> dict:
    """Read header-only metadata of the source MRC volume."""
    path = str(path)
    with _mrc_mmap(path, "r") as mrc:
        h = _header_of(mrc)
        mode = int(h.mode)
        dtype = dtype_from_mode(mode)
        nx, ny, nz = int(h.nx), int(h.ny), int(h.nz)
        mx = int(h.mx)
        cella_x = float(h.cella.x)
        voxel = cella_x / mx if mx > 0 and cella_x > 0 else 1.0
        return {
            "path": path,
            "serials": nz,
            "slice_shape": (ny, nx),
            "mode": mode,
            "itemsize": dtype.itemsize,
            "slice_bytes": ny * nx * dtype.itemsize,
            "nsymbt": int(h.nsymbt),
            "data_off": HEADER_LEN + int(h.nsymbt),
            "voxel_size": voxel,
            "ispg": int(h.ispg),
        }


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------


def _normalise_groups(spec: ViewSpec, nserials: int) -> list[tuple[int, ...]]:
    if spec.groups is not None:
        return [tuple(int(s) for s in g) for g in spec.groups]
    if spec.group_size is not None:
        k = spec.group_size
        if k <= 0 or nserials % k != 0:
            raise ValueError(f"group_size {k} does not divide {nserials} source slices")
        return [tuple(range(i, i + k)) for i in range(0, nserials, k)]
    raise ValueError(f"view '{spec.name}': either groups or group_size is required")


def plan_views(  # noqa: C901, PLR0912, PLR0915
    source_meta: dict,
    specs: list[ViewSpec],
    old_views: list[dict] | None = None,
    batch: str = "batch",
) -> Plan:
    """Plan a shared-layout delivery, or raise :class:`ConflictError`.

    ``old_views`` is a list of dicts ``{"name": ..., "file": ...,
    "signoff": {...optional...}}`` describing previously approved view files
    that must be retained.  Old views whose data body is byte-identical to
    the new shared body (and whose extended-header size matches) are folded
    into the share; otherwise they are kept as separate files.
    """
    nserials = source_meta["serials"]
    sy, sx = source_meta["slice_shape"]
    src_itemsize = source_meta["itemsize"]
    slice_bytes = source_meta["slice_bytes"]
    conflicts: list[dict] = []

    # -- per-view normalisation and checks --------------------------------
    flats: dict[str, list[int]] = {}
    planned: list[PlannedView] = []
    seen_names: set[str] = set()
    for spec in specs:
        if spec.name in seen_names:
            conflicts.append({"type": "duplicate_view_name", "views": [spec.name]})
            continue
        seen_names.add(spec.name)
        try:
            groups = _normalise_groups(spec, nserials)
        except ValueError as exc:
            conflicts.append(
                {"type": "groups", "views": [spec.name], "detail": str(exc)}
            )
            continue
        spec.groups = groups
        flat = [s for g in groups for s in g]
        flats[spec.name] = flat

        # Every source slice serial must appear exactly once.  In
        # particular, serials must not be dropped or merged because their
        # pixels happen to be identical to another slice's.
        missing = sorted(set(range(nserials)) - set(flat))
        seen: set[int] = set()
        dup_set: set[int] = set()
        for s in flat:
            if s in seen:
                dup_set.add(s)
            seen.add(s)
        dup = sorted(dup_set)
        out_of_range = sorted({s for s in flat if not 0 <= s < nserials})
        if missing or dup or out_of_range:
            conflicts.append(
                {
                    "type": "serial_coverage",
                    "views": [spec.name],
                    "missing_serials": missing,
                    "duplicate_serials": dup,
                    "out_of_range_serials": out_of_range,
                    "detail": (
                        "every source slice serial must appear exactly once; "
                        "serials must not be merged or dropped because their "
                        "pixels are identical"
                    ),
                }
            )
            continue

        mode = spec.mode if spec.mode is not None else source_meta["mode"]
        try:
            itemsize = dtype_from_mode(mode).itemsize
        except ValueError as exc:
            conflicts.append({"type": "mode", "views": [spec.name], "detail": str(exc)})
            continue

        sizes = {len(g) * slice_bytes for g in groups}
        if len(sizes) != 1:
            conflicts.append(
                {
                    "type": "section_size",
                    "views": [spec.name],
                    "detail": "all sections of a view must have the same byte size",
                }
            )
            continue
        sec_bytes = sizes.pop()
        k = len(groups[0])
        if spec.section_shape is None:
            if itemsize != src_itemsize:
                conflicts.append(
                    {
                        "type": "section_shape",
                        "views": [spec.name],
                        "detail": (
                            "section_shape is required when the view mode's "
                            "itemsize differs from the source mode's"
                        ),
                    }
                )
                continue
            section_shape = (k * sy, sx)
        else:
            section_shape = (int(spec.section_shape[0]), int(spec.section_shape[1]))
        ny, nx = section_shape
        if ny <= 0 or nx <= 0 or ny * nx * itemsize != sec_bytes:
            conflicts.append(
                {
                    "type": "section_shape",
                    "views": [spec.name],
                    "detail": (
                        f"section_shape ({ny}, {nx}) with mode {mode} "
                        f"({itemsize} bytes/pixel) does not match the "
                        f"{sec_bytes} bytes of a section group"
                    ),
                }
            )
            continue
        axes = cast("tuple[int, int, int]", tuple(int(a) for a in spec.axes))
        if sorted(axes) != [1, 2, 3]:
            conflicts.append(
                {
                    "type": "axes",
                    "views": [spec.name],
                    "detail": f"axes {axes} must be a permutation of (1, 2, 3)",
                }
            )
            continue
        spec.axes = axes
        shape = (len(groups), ny, nx)
        out_name = spec.file or f"{spec.name}.mrc"
        planned.append(
            PlannedView(spec=spec, shape=shape, mode=mode, out_name=out_name)
        )

    out_names = [pv.out_name for pv in planned]
    if len(set(out_names)) != len(out_names):
        conflicts.append(
            {"type": "output_name", "detail": f"output file names collide: {out_names}"}
        )

    # -- shared physical order ---------------------------------------------
    order: list[int] = []
    identity_order = True
    if planned:
        order = flats[planned[0].spec.name]
        identity_order = order == list(range(nserials))
        for pv in planned[1:]:
            other = flats[pv.spec.name]
            if other != order:
                first = next(i for i, (a, b) in enumerate(zip(order, other)) if a != b)
                sa, sb = order[first], other[first]

                def group_of(
                    spec_groups: list[tuple[int, ...]] | None, serial: int
                ) -> list[int]:
                    for g in spec_groups or []:
                        if serial in g:
                            return list(g)
                    return [serial]

                conflicts.append(
                    {
                        "type": "order_mismatch",
                        "views": [planned[0].spec.name, pv.spec.name],
                        "detail": (
                            "views flatten to different physical slice orders; "
                            "one shared data body cannot serve both"
                        ),
                        "first_differing_position": first,
                        "serials": [sa, sb],
                        "conflicting_groups": {
                            planned[0].spec.name: group_of(planned[0].spec.groups, sa),
                            pv.spec.name: group_of(pv.spec.groups, sb),
                        },
                    }
                )

    # -- common extended header --------------------------------------------
    nsymbt = 0
    exttyp: bytes | None = None
    if planned:
        exts = {len(pv.spec.extended_header) for pv in planned}
        nsymbt = max(exts)
        exttypes = {
            (pv.spec.exttyp or b"CCP4")[:4].ljust(4, b"\0")
            for pv in planned
            if pv.spec.extended_header
        }
        if len(exttypes) > 1:
            conflicts.append(
                {
                    "type": "extended_header",
                    "views": [
                        pv.spec.name for pv in planned if pv.spec.extended_header
                    ],
                    "detail": "views request different extended header types",
                }
            )
        elif nsymbt > 0:
            exttyp = exttypes.pop()

    if conflicts:
        raise ConflictError(
            {
                "status": "conflict",
                "batch": batch,
                "conflicts": conflicts,
                "hint": "no files were written; adjust the view specs and re-plan",
            }
        )

    data_bytes = nserials * slice_bytes

    # -- old approved views --------------------------------------------------
    old_infos: list[dict] = []
    for ov in old_views or []:
        info = {
            "name": ov["name"],
            "file": str(ov["file"]),
            "signoff": ov.get("signoff"),
            "fold": False,
            "note": "",
        }
        if not os.path.exists(info["file"]):
            raise ConflictError(
                {
                    "status": "conflict",
                    "batch": batch,
                    "conflicts": [
                        {
                            "type": "old_view_missing",
                            "views": [ov["name"]],
                            "detail": (
                                f"approved old view file not found: {info['file']}"
                            ),
                        }
                    ],
                }
            )
        with _mrc_mmap(info["file"], "r") as mrc:
            old_nsymbt = int(_header_of(mrc).nsymbt)
        info["fold"] = old_nsymbt == nsymbt
        if not info["fold"]:
            info["note"] = (
                f"extended header size {old_nsymbt} != shared layout {nsymbt}; "
                "kept as a separate file"
            )
        old_infos.append(info)

    # -- candidate layouts, smallest actual storage wins --------------------
    hdr_disk = _ceil_block(HEADER_LEN + nsymbt)
    base_disk = _ceil_block(HEADER_LEN + nsymbt + data_bytes)
    n_new = len(planned)

    def old_full_size(info: dict) -> int:
        return _ceil_block(os.path.getsize(info["file"]))

    alt_shared_fold = (
        base_disk
        + hdr_disk * (n_new - 1)
        + sum(hdr_disk if i["fold"] else old_full_size(i) for i in old_infos)
    )
    alt_shared_keep = (
        base_disk + hdr_disk * (n_new - 1) + sum(old_full_size(i) for i in old_infos)
    )
    alt_separate = base_disk * n_new + sum(old_full_size(i) for i in old_infos)
    alternatives: list[dict[str, Any]] = [
        {
            "id": "shared-fold-old",
            "description": (
                "one shared data body; byte-identical approved old views are "
                "folded into the share via copy-on-write clones"
            ),
            "estimated_disk_bytes": alt_shared_fold,
        },
        {
            "id": "shared-keep-old-separate",
            "description": (
                "one shared data body for the new views; "
                "old views kept as full separate files"
            ),
            "estimated_disk_bytes": alt_shared_keep,
        },
        {
            "id": "separate-exports",
            "description": "baseline: every view exported as its own full file",
            "estimated_disk_bytes": alt_separate,
        },
    ]
    selected = min(alternatives, key=lambda a: a["estimated_disk_bytes"])
    for alt in alternatives:
        alt["selected"] = alt is selected

    return Plan(
        batch=batch,
        views=planned,
        order=order,
        nsymbt=nsymbt,
        exttyp=exttyp,
        data_bytes=data_bytes,
        slice_bytes=slice_bytes,
        source={k: v for k, v in source_meta.items() if k != "path"}
        | {"file": source_meta["path"]},
        old_views=old_infos,
        alternatives=alternatives,
        estimated_disk_bytes=selected["estimated_disk_bytes"],
        identity_order=identity_order,
    )


# ---------------------------------------------------------------------------
# Build
# ---------------------------------------------------------------------------


def _view_entry(  # noqa: PLR0913
    pv: PlannedView,
    *,
    frozen: bool,
    header_sha256: str,
    data_sha256: str,
    serial_sha256: list[str | None] | None,
    stats: dict,
    file_name: str,
) -> dict:
    entry = {
        "name": pv.spec.name,
        "file": file_name,
        "frozen": frozen,
        "shape": list(pv.shape),
        "mode": pv.mode,
        "axes": list(pv.spec.axes),
        "groups": [list(g) for g in pv.spec.groups] if pv.spec.groups else None,
        "stats": stats,
        "header_sha256": header_sha256,
        "data_sha256": data_sha256,
        "serial_sha256": serial_sha256,
    }
    entry["signoff"] = _signoff(entry)
    return entry


def build(  # noqa: C901, PLR0912, PLR0913, PLR0915
    source: str | os.PathLike[str],
    specs: list[ViewSpec],
    out_dir: str | os.PathLike[str],
    *,
    batch: str = "batch",
    old_views: list[dict] | None = None,
    manifest_path: str | os.PathLike[str] | None = None,
    chunk_bytes: int = DEFAULT_CHUNK_BYTES,
) -> dict:
    """Build the shared-layout views and write the batch manifest.

    Returns the manifest dict.  Raises :class:`ConflictError` (nothing is
    written) when the views cannot share one data body.
    """
    source = str(source)
    out_dir = Path(out_dir)
    meta = read_source_meta(source)
    plan = plan_views(meta, specs, old_views, batch)
    out_dir.mkdir(parents=True, exist_ok=True)
    if manifest_path is None:
        manifest_path = out_dir / "shared_views_manifest.json"
    manifest_path = Path(manifest_path)

    data_off = HEADER_LEN + plan.nsymbt
    order = plan.order
    share_methods: dict[str, str] = {}

    # 1. Base view file: clone the source when the physical order and data
    #    offset already match (zero extra data blocks), otherwise create a
    #    new file and stream the slices into place.
    base = plan.views[0]
    base_path = out_dir / base.out_name
    if plan.identity_order and meta["nsymbt"] == plan.nsymbt:
        share_methods[base.out_name] = _share_file(source, str(base_path))
    else:
        mrc = _mrc_new_mmap(
            str(base_path),
            shape=base.shape,
            mrc_mode=base.mode,
            overwrite=True,
            extended_header=(
                np.zeros(plan.nsymbt, dtype=np.uint8) if plan.nsymbt else None
            ),
            exttyp=(plan.exttyp.decode("ascii") if plan.exttyp else None),
        )
        mrc.close()
        with (
            open(source, "rb", buffering=0) as s,
            open(base_path, "r+b", buffering=0) as d,
        ):
            for pos, serial in enumerate(order):
                _copy_range(
                    s.fileno(),
                    meta["data_off"] + serial * plan.slice_bytes,
                    d.fileno(),
                    data_off + pos * plan.slice_bytes,
                    plan.slice_bytes,
                    chunk_bytes,
                )

    # 2. Sibling views: clone the base, then rewrite only their headers
    #    (copy-on-write keeps the data body shared).
    for pv in plan.views[1:]:
        share_methods[pv.out_name] = _share_file(
            str(base_path), str(out_dir / pv.out_name)
        )

    # 3. Hashes and per-mode statistics from the shared body.
    data_hex, serial_hex = _hash_order(
        str(base_path), data_off, order, plan.slice_bytes, chunk_bytes
    )
    stats_by_mode = {}
    for pv in plan.views:
        if pv.mode not in stats_by_mode:
            stats_by_mode[pv.mode] = _stream_stats(
                str(base_path),
                data_off,
                plan.data_bytes,
                dtype_from_mode(pv.mode),
                chunk_bytes,
            )

    # 4. Truthful per-view headers (shape, axes, mode, stats).
    for pv in plan.views:
        path = out_dir / pv.out_name
        _patch_header(
            str(path),
            shape=pv.shape,
            mode=pv.mode,
            axes=pv.spec.axes,
            stats=stats_by_mode[pv.mode],
            nsymbt=plan.nsymbt,
            exttyp=plan.exttyp if plan.nsymbt else None,
            voxel_size=(
                pv.spec.voxel_size
                if pv.spec.voxel_size is not None
                else meta["voxel_size"]
            ),
            ispg=pv.spec.ispg if pv.spec.ispg is not None else meta["ispg"],
        )
        if plan.nsymbt:
            ext = pv.spec.extended_header.ljust(plan.nsymbt, b"\0")[: plan.nsymbt]
            _write_at(str(path), HEADER_LEN, ext)

    # 5. Manifest entries for the new views.
    entries = []
    for pv in plan.views:
        path = out_dir / pv.out_name
        with open(path, "rb", buffering=0) as f:
            hdr_hex = hashlib.sha256(
                os.pread(f.fileno(), HEADER_LEN + plan.nsymbt, 0)
            ).hexdigest()
        entries.append(
            _view_entry(
                pv,
                frozen=False,
                header_sha256=hdr_hex,
                data_sha256=data_hex,
                serial_sha256=list(serial_hex),
                stats=stats_by_mode[pv.mode],
                file_name=pv.out_name,
            )
        )

    # 6. Approved old views: fold byte-identical ones into the share,
    #    otherwise keep them untouched as separate files.
    for info in plan.old_views:
        old_path = Path(info["file"])
        folded = False
        if info["fold"]:
            tmp_path = old_path.with_name(old_path.name + ".fold-tmp")
            share_methods[info["name"]] = _share_file(str(base_path), str(tmp_path))
            with open(old_path, "rb", buffering=0) as f:
                old_hdr = os.pread(f.fileno(), HEADER_LEN + plan.nsymbt, 0)
            _write_at(str(tmp_path), 0, old_hdr)
            if _files_equal(str(tmp_path), str(old_path), chunk_bytes):
                os.replace(tmp_path, old_path)
                folded = True
            else:
                os.unlink(tmp_path)
                info["fold"] = False
                info["note"] = (
                    "data body differs from the shared body; kept as a separate file"
                )
        info["folded"] = folded

        with _mrc_mmap(str(old_path), "r") as omrc:
            h = _header_of(omrc)
            old_shape = (int(h.nz), int(h.ny), int(h.nx))
            old_mode = int(h.mode)
            old_axes = (int(h.mapc), int(h.mapr), int(h.maps))
            old_nsymbt = int(h.nsymbt)
        old_data_off = HEADER_LEN + old_nsymbt
        old_itemsize = dtype_from_mode(old_mode).itemsize
        old_bytes = old_shape[0] * old_shape[1] * old_shape[2] * old_itemsize
        same_body = old_bytes == plan.data_bytes and _regions_equal(
            str(old_path),
            old_data_off,
            str(base_path),
            data_off,
            plan.data_bytes,
            chunk_bytes,
        )
        with open(old_path, "rb", buffering=0) as f:
            old_hdr_hex = hashlib.sha256(
                os.pread(f.fileno(), HEADER_LEN + old_nsymbt, 0)
            ).hexdigest()
        if same_body:
            old_data_hex, old_serial_hex = _hash_order(
                str(old_path), old_data_off, order, plan.slice_bytes, chunk_bytes
            )
        else:
            old_data_hex = _hash_region(
                str(old_path), old_data_off, old_bytes, chunk_bytes
            )
            old_serial_hex = None
            if not info["note"]:
                info["note"] = (
                    "data body differs from the shared body; kept as a separate file"
                )
        old_stats = _stream_stats(
            str(old_path),
            old_data_off,
            old_bytes,
            dtype_from_mode(old_mode),
            chunk_bytes,
        )
        old_spec = ViewSpec(name=info["name"], groups=None)
        old_pv = PlannedView(
            spec=old_spec, shape=old_shape, mode=old_mode, out_name=info["file"]
        )
        old_pv.spec.axes = old_axes
        old_entry = _view_entry(
            old_pv,
            frozen=True,
            header_sha256=old_hdr_hex,
            data_sha256=old_data_hex,
            serial_sha256=old_serial_hex,
            stats=old_stats,
            file_name=os.path.relpath(old_path, manifest_path.parent),
        )
        expected = info.get("signoff")
        if expected:
            mismatches = [
                key
                for key in ("header_sha256", "data_sha256", "serial_sha256", "signoff")
                if key in expected and expected[key] != old_entry.get(key)
            ]
            if mismatches:
                raise ConflictError(
                    {
                        "status": "conflict",
                        "batch": batch,
                        "conflicts": [
                            {
                                "type": "old_view_signoff_mismatch",
                                "views": [info["name"]],
                                "fields": mismatches,
                                "detail": (
                                    "approved old view does not match its "
                                    "recorded sign-off; refusing to deliver"
                                ),
                            }
                        ],
                    }
                )
        entries.append(old_entry)

    shared = all(m != "copy" for m in share_methods.values())
    manifest = {
        "format": FORMAT_ID,
        "batch": batch,
        "created": datetime.now(timezone.utc).isoformat(),
        "source": plan.source,
        "layout": {
            "order": order,
            "identity_order": plan.identity_order,
            "data_bytes": plan.data_bytes,
            "slice_bytes": plan.slice_bytes,
            "nsymbt": plan.nsymbt,
            "exttyp": plan.exttyp.decode("ascii") if plan.exttyp else None,
            "shared": shared,
            "share_methods": share_methods,
            "estimated_disk_bytes": plan.estimated_disk_bytes,
            "alternatives": plan.alternatives,
            "old_views": plan.old_views,
        },
        "views": entries,
        "changes": [],
    }
    manifest_path.write_text(json.dumps(manifest, indent=2))
    return manifest


# ---------------------------------------------------------------------------
# Verify
# ---------------------------------------------------------------------------


def _check(vrep: dict, name: str, *, ok: bool, detail: str = "") -> None:
    vrep["checks"].append({"check": name, "ok": bool(ok), "detail": detail})
    if not ok:
        vrep["ok"] = False


def verify(
    manifest_path: str | os.PathLike[str],
    views: list[str] | None = None,
    chunk_bytes: int = DEFAULT_CHUNK_BYTES,
) -> dict:
    """Re-check view files against the batch manifest.

    Opens every selected view with the native :mod:`mrcfile` reader and
    confirms that the header (shape, mode, axes), the header bytes, the data
    body hash, every per-serial hash, the header statistics and the view's
    sign-off all match the manifest.  Returns a report dict; ``report["ok"]``
    is True only when every check of every selected view passes.
    """
    mpath = Path(manifest_path)
    man = json.loads(mpath.read_text())
    base_dir = mpath.parent
    order = man["layout"]["order"]
    slice_bytes = man["layout"]["slice_bytes"]
    report: dict[str, Any] = {
        "manifest": str(mpath),
        "batch": man["batch"],
        "ok": True,
        "views": [],
    }

    for entry in man["views"]:
        if views and entry["name"] not in views:
            continue
        vrep: dict[str, Any] = {
            "name": entry["name"],
            "frozen": entry["frozen"],
            "ok": True,
            "checks": [],
        }
        path = base_dir / entry["file"]
        try:
            with _mrc_mmap(str(path), "r") as mrc:
                h = _header_of(mrc)
                shape = (int(h.nz), int(h.ny), int(h.nx))
                _check(vrep, "open", ok=True, detail="opens with native mrcfile")
                _check(
                    vrep,
                    "shape",
                    ok=shape == tuple(entry["shape"]),
                    detail=f"header {shape} vs sign-off {tuple(entry['shape'])}",
                )
                _check(
                    vrep,
                    "mode",
                    ok=int(h.mode) == entry["mode"],
                    detail=f"mode {int(h.mode)}",
                )
                _check(
                    vrep,
                    "axes",
                    ok=(int(h.mapc), int(h.mapr), int(h.maps)) == tuple(entry["axes"]),
                    detail=f"mapc/mapr/maps {(int(h.mapc), int(h.mapr), int(h.maps))}",
                )
                if not entry["frozen"]:
                    hdr_stats = {
                        "dmin": float(np.float32(h.dmin)),
                        "dmax": float(np.float32(h.dmax)),
                        "dmean": float(np.float32(h.dmean)),
                    }
                    _check(
                        vrep,
                        "header_stats",
                        ok=hdr_stats == entry["stats"],
                        detail=f"header {hdr_stats} vs sign-off {entry['stats']}",
                    )
                nsymbt = int(h.nsymbt)
        except Exception as exc:  # noqa: BLE001 - report any native-open failure
            _check(vrep, "open", ok=False, detail=str(exc))
            vrep["ok"] = False
            report["views"].append(vrep)
            report["ok"] = False
            continue

        with open(path, "rb", buffering=0) as f:
            hdr_hex = hashlib.sha256(
                os.pread(f.fileno(), HEADER_LEN + nsymbt, 0)
            ).hexdigest()
        _check(vrep, "header_sha256", ok=hdr_hex == entry["header_sha256"])

        data_off = HEADER_LEN + nsymbt
        itemsize = dtype_from_mode(entry["mode"]).itemsize
        nz, ny, nx = entry["shape"]
        nbytes = nz * ny * nx * itemsize
        if entry["serial_sha256"] is not None:
            data_hex, serial_hex = _hash_order(
                str(path), data_off, order, slice_bytes, chunk_bytes
            )
            _check(
                vrep,
                "serials",
                ok=serial_hex == entry["serial_sha256"],
                detail=(
                    "per-serial hashes: slice order preserved, no pixel-based merging"
                ),
            )
        else:
            data_hex = _hash_region(str(path), data_off, nbytes, chunk_bytes)
        _check(vrep, "data_sha256", ok=data_hex == entry["data_sha256"])

        stats = _stream_stats(
            str(path), data_off, nbytes, dtype_from_mode(entry["mode"]), chunk_bytes
        )
        _check(
            vrep,
            "stats",
            ok=stats == entry["stats"],
            detail=f"recomputed {stats} vs header sign-off {entry['stats']}",
        )
        _check(vrep, "signoff", ok=_signoff(entry) == entry["signoff"])

        report["views"].append(vrep)
        report["ok"] = report["ok"] and vrep["ok"]
    return report


# ---------------------------------------------------------------------------
# Late approved change
# ---------------------------------------------------------------------------


def apply_approved_change(  # noqa: C901, PLR0913, PLR0915
    manifest_path: str | os.PathLike[str],
    view: str,
    section: int,
    pixels: np.ndarray,
    *,
    propagate: bool = True,
    change_id: str | None = None,
    chunk_bytes: int = DEFAULT_CHUNK_BYTES,
) -> dict:
    """Apply an approved late change to one section of one view.

    The new pixels are written into the named view's file (copy-on-write
    unshares only the touched blocks).  With ``propagate=True`` (default)
    the same bytes are also written to every other non-frozen view covering
    the affected source serials, so all current views stay consistent.
    Frozen (previously approved) views are never modified, so they still
    verify against their original sign-off.  The manifest is updated and
    re-signed for every affected view.
    """
    mpath = Path(manifest_path)
    man = json.loads(mpath.read_text())
    base_dir = mpath.parent
    entries = {e["name"]: e for e in man["views"]}
    if view not in entries:
        raise ValueError(f"unknown view '{view}'")
    entry = entries[view]
    if entry["frozen"]:
        raise ValueError(f"view '{view}' is frozen (approved) and cannot be changed")
    nz, ny, nx = entry["shape"]
    if not 0 <= section < nz:
        raise ValueError(f"section {section} out of range 0..{nz - 1}")
    dtype = dtype_from_mode(entry["mode"])
    pixels = np.ascontiguousarray(pixels)
    if pixels.shape != (ny, nx):
        raise ValueError(
            f"pixels shape {pixels.shape} does not match section shape {(ny, nx)}"
        )
    if pixels.dtype != dtype:
        raise ValueError(
            f"pixels dtype {pixels.dtype} does not match view mode dtype {dtype}"
        )

    order = man["layout"]["order"]
    slice_bytes = man["layout"]["slice_bytes"]
    data_off = HEADER_LEN + man["layout"]["nsymbt"]
    pos_of_serial = {s: p for p, s in enumerate(order)}
    group = entry["groups"][section]
    new_bytes = pixels.tobytes()
    if len(group) * slice_bytes != len(new_bytes):
        raise ValueError("section byte size mismatch with its serial group")

    # Write the changed view's whole section.
    sec_off = data_off + section * len(new_bytes)
    _write_at(str(base_dir / entry["file"]), sec_off, new_bytes)

    affected = [entry]
    if propagate:
        for other in man["views"]:
            if other["name"] == view or other["frozen"]:
                continue
            if other["serial_sha256"] is None:
                continue
            path = str(base_dir / other["file"])
            for i, serial in enumerate(group):
                _write_at(
                    path,
                    data_off + pos_of_serial[serial] * slice_bytes,
                    new_bytes[i * slice_bytes : (i + 1) * slice_bytes],
                )
            affected.append(other)

    # Re-sign every affected view.
    for ent in affected:
        path = str(base_dir / ent["file"])
        with open(path, "rb", buffering=0) as f:
            hdr = np.frombuffer(
                os.pread(f.fileno(), HEADER_LEN, 0), dtype=HEADER_DTYPE
            ).view(np.recarray)
            nsymbt = int(hdr.nsymbt[0])
        ent_off = HEADER_LEN + nsymbt
        data_hex, serial_hex = _hash_order(
            path, ent_off, order, slice_bytes, chunk_bytes
        )
        stats = _stream_stats(
            path,
            ent_off,
            man["layout"]["data_bytes"],
            dtype_from_mode(ent["mode"]),
            chunk_bytes,
        )
        _patch_header_stats(path, stats)
        ent["stats"] = stats
        ent["data_sha256"] = data_hex
        ent["serial_sha256"] = list(serial_hex)
        with open(path, "rb", buffering=0) as f:
            ent["header_sha256"] = hashlib.sha256(
                os.pread(f.fileno(), HEADER_LEN + nsymbt, 0)
            ).hexdigest()
        ent["signoff"] = _signoff(ent)

    change = {
        "id": change_id or f"change-{len(man['changes']) + 1}",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "view": view,
        "section": section,
        "serials": list(group),
        "propagated_to": [e["name"] for e in affected if e["name"] != view],
        "skipped_frozen": [e["name"] for e in man["views"] if e["frozen"]],
    }
    man["changes"].append(change)
    mpath.write_text(json.dumps(man, indent=2))
    return change


# ---------------------------------------------------------------------------
# Command line interface
# ---------------------------------------------------------------------------


def _spec_from_dict(d: dict) -> ViewSpec:
    groups = d.get("groups")
    section_shape = d.get("section_shape")
    axes = d.get("axes")
    return ViewSpec(
        name=d["name"],
        groups=[tuple(g) for g in groups] if groups is not None else None,
        group_size=d.get("group_size"),
        mode=d.get("mode"),
        section_shape=tuple(section_shape) if section_shape else None,
        axes=tuple(axes) if axes else (1, 2, 3),
        voxel_size=d.get("voxel_size"),
        ispg=d.get("ispg"),
        exttyp=(d["exttyp"].encode("ascii") if d.get("exttyp") else None),
        extended_header=(
            bytes.fromhex(d["extended_header_hex"])
            if d.get("extended_header_hex")
            else b""
        ),
        file=d.get("file"),
    )


def _load_spec(path: str | os.PathLike[str]) -> dict:
    with open(path) as f:
        return json.load(f)


def _emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, indent=2) + "\n")


def main(argv: list[str] | None = None) -> int:
    """Run the ``mrcfile-shared-views`` command line interface."""
    parser = argparse.ArgumentParser(
        prog="mrcfile-shared-views",
        description=(
            "Build, verify and update multiple MRC views that share one "
            "physical data body (see mrcfile.shared_views)."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_plan = sub.add_parser("plan", help="plan a shared layout (no files written)")
    p_plan.add_argument("--source", required=True)
    p_plan.add_argument("--spec", required=True, help="JSON view spec file")

    p_build = sub.add_parser("build", help="build the shared views and manifest")
    p_build.add_argument("--source", required=True)
    p_build.add_argument("--spec", required=True)
    p_build.add_argument("--out-dir", required=True)
    p_build.add_argument("--manifest", default=None)

    p_verify = sub.add_parser("verify", help="verify views against the manifest")
    p_verify.add_argument("--manifest", required=True)
    p_verify.add_argument("--view", action="append", default=None)

    p_change = sub.add_parser("apply-change", help="apply an approved late change")
    p_change.add_argument("--manifest", required=True)
    p_change.add_argument("--view", required=True)
    p_change.add_argument("--section", type=int, required=True)
    p_change.add_argument(
        "--pixels", required=True, help=".npy file with the new section"
    )
    p_change.add_argument("--change-id", default=None)
    p_change.add_argument("--no-propagate", action="store_true")

    args = parser.parse_args(argv)

    if args.command in ("plan", "build"):
        spec = _load_spec(args.spec)
        specs = [_spec_from_dict(d) for d in spec["views"]]
        old_views = spec.get("old_views", [])
        batch = spec.get("batch", "batch")
        try:
            if args.command == "plan":
                meta = read_source_meta(args.source)
                plan = plan_views(meta, specs, old_views, batch)
                _emit(plan.to_dict())
                return 0
            manifest = build(
                args.source,
                specs,
                args.out_dir,
                batch=batch,
                old_views=old_views,
                manifest_path=args.manifest,
            )
        except ConflictError as exc:
            _emit(exc.report)
            return 2
        summary = {
            "status": "ok",
            "manifest": args.manifest
            or str(Path(args.out_dir) / "shared_views_manifest.json"),
            "views": [v["name"] for v in manifest["views"]],
            "shared": manifest["layout"]["shared"],
            "estimated_disk_bytes": manifest["layout"]["estimated_disk_bytes"],
        }
        _emit(summary)
        return 0

    if args.command == "verify":
        report = verify(args.manifest, views=args.view)
        _emit(report)
        return 0 if report["ok"] else 1

    if args.command == "apply-change":
        pixels = np.load(args.pixels)
        change = apply_approved_change(
            args.manifest,
            args.view,
            args.section,
            pixels,
            propagate=not args.no_propagate,
            change_id=args.change_id,
        )
        _emit(change)
        return 0

    return 1  # pragma: no cover


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
