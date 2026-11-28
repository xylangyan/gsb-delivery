"""
Local window auditing of Bruker processed data from archive manifests.

This module provides :func:`audit_pdata_window`, a local accounting entry
point which reconciles the absorption-component areas of two processed
Bruker volumes over a chemical-shift window of a single row.  It does not
replace :func:`nmrglue.fileio.bruker.read_pdata`, which keeps reading
processed data exactly as before; instead it consumes *archive manifests*
describing approved exports of the same acquisition and returns a receipt
with the absorption areas of both volumes in the window and their
difference (A - B).

Manifest format
---------------
A manifest is a dictionary describing one volume::

    {
        "acquisition": "A",             # identity of the original acquisition
        "cells": [[100, 101], [101, 102], [102, 103], [103, 104]],
        "dir": "/path/to/archive",      # optional base directory for files
        "exports": [
            {
                "id": "a-coarse-2rr",   # manifest source label
                "acquisition": "A",     # original acquisition of this export
                "component": "2rr",     # component name ("2rr" or "2ri")
                "file": "volA/2rr",     # binary file (absolute or relative
                                        # to the manifest "dir")
                "SI": [2, 4],           # row/column layout
                "XDIM": [2, 1],         # sub-block layout
                "BYTORDP": 1,           # 1 big-endian, 0 little-endian
                "DTYPP": 0,             # 0 int32, 2 float64
                "NC_proc": 0,           # data scaled by 2 ** NC_proc
                "blocks": [0, 1, 2, 3], # approved file range of blocks
                "samples": [
                    {"range": [100, 102], "column": 0, "c": 1, "s": 0},
                    ...
                ],
            },
            ...
        ],
    }

``cells`` lists the fine-cell boundaries of the volume under the common
reference phase (``cell_edges`` may be given instead).  Each approved
sample point covers one or more complete fine cells and carries its
covered shift range, its file column, and the cosine ``c`` / sine ``s``
of its phase relative to the reference phase.  The scaled ``2rr`` value
of a sample is the width-weighted average over the covered cells of
``c * absorption - s * dispersion``; ``2ri`` averages
``s * absorption + c * dispersion``.  Only sample points explicitly
listed in the manifest with the volume's own acquisition identity provide
observations; exports of another acquisition, unapproved components and
unreadable blocks are ignored.

Receipt
-------
The returned receipt reports, for each volume, one of three states:

* ``"determined"``   - the window absorption area is fixed by the
  approved observations; ``area`` gives the exact value and ``evidence``
  lists the supporting components, file ranges and manifest sources.
* ``"undetermined"`` - the evidence admits several answers; no value is
  reported (never zero or an approximation).
* ``"conflict"``     - approved observations contradict each other;
  ``values`` and ``conflicting`` identify the disagreeing sources.

The ``difference`` entry combines both volumes (A - B) and is withheld
whenever either side is undetermined or in conflict.
"""

import os
import struct
from fractions import Fraction

__all__ = ["audit_pdata_window"]

# components for which the manifest certifies absorption/dispersion
# relations, as (absorption coeff, dispersion coeff) in units of (c, s)
_COMPONENTS = ("2rr", "2ri")


def _frac(x):
    """Convert a manifest number (int, float, str or Fraction) to Fraction."""
    if isinstance(x, Fraction):
        return x
    if isinstance(x, bool):
        raise TypeError("boolean is not a valid manifest number")
    if isinstance(x, int):
        return Fraction(x)
    if isinstance(x, float):
        return Fraction(x)
    if isinstance(x, str):
        return Fraction(x)
    raise TypeError("cannot interpret %r as an exact number" % (x,))


def _cells_of(manifest):
    """Return the fine cells of a manifest as a list of (lo, hi) Fractions."""
    if "cells" in manifest:
        return [(_frac(lo), _frac(hi)) for lo, hi in manifest["cells"]]
    if "cell_edges" in manifest:
        edges = [_frac(e) for e in manifest["cell_edges"]]
        return list(zip(edges[:-1], edges[1:]))
    raise ValueError("manifest provides neither 'cells' nor 'cell_edges'")


def _covered_cells(cells, lo, hi):
    """
    Indices of the fine cells exactly tiling [lo, hi).

    Raises ValueError if the range does not align with cell boundaries.
    """
    cov = [i for i, (clo, chi) in enumerate(cells) if lo <= clo and chi <= hi]
    if not cov:
        raise ValueError("range [%s, %s) covers no complete fine cell"
                         % (lo, hi))
    if cov != list(range(cov[0], cov[-1] + 1)):
        raise ValueError("range [%s, %s) covers non-contiguous fine cells"
                         % (lo, hi))
    if cells[cov[0]][0] != lo or cells[cov[-1]][1] != hi:
        raise ValueError("range [%s, %s) does not align with fine-cell "
                         "boundaries" % (lo, hi))
    return cov


# exact rational linear algebra helpers

def _rref(mat):
    """Reduced row echelon form of a matrix of Fractions."""
    m = [row[:] for row in mat]
    nrows = len(m)
    ncols = len(m[0]) if m else 0
    pivots = []
    r = 0
    for c in range(ncols):
        piv = None
        for i in range(r, nrows):
            if m[i][c] != 0:
                piv = i
                break
        if piv is None:
            continue
        m[r], m[piv] = m[piv], m[r]
        inv = Fraction(1) / m[r][c]
        m[r] = [x * inv for x in m[r]]
        for i in range(nrows):
            if i != r and m[i][c] != 0:
                f = m[i][c]
                m[i] = [x - f * y for x, y in zip(m[i], m[r])]
        pivots.append(c)
        r += 1
        if r == nrows:
            break
    return m, pivots


def _solve(mat, rhs, ncols=None):
    """
    One exact solution of mat x = rhs, or None if inconsistent.

    Free variables are set to zero.
    """
    if ncols is None:
        ncols = len(mat[0]) if mat else 0
    aug = [row[:] + [b] for row, b in zip(mat, rhs)]
    rref, pivots = _rref(aug)
    for row in rref:
        if all(x == 0 for x in row[:ncols]) and row[ncols] != 0:
            return None
    sol = [Fraction(0)] * ncols
    for i, c in enumerate(pivots):
        if c < ncols:
            sol[c] = rref[i][ncols]
    return sol


def _transpose(mat, ncols):
    if not mat:
        return [[] for _ in range(ncols)]
    return [list(col) for col in zip(*mat)]


def _dot(u, v):
    return sum((x * y for x, y in zip(u, v)), Fraction(0))


def _conflict_witness(A, b, rows):
    """
    Find nu supported on the given equation rows with nu.A = 0 and
    nu.b != 0, proving the rows are mutually inconsistent.  None if the
    rows are consistent.
    """
    rows = list(rows)
    ncols = len(A[0]) if A else 0
    mat = [[A[j][c] for j in rows] for c in range(ncols)]
    mat.append([b[j] for j in rows])
    rhs = [Fraction(0)] * ncols + [Fraction(1)]
    sol = _solve(mat, rhs, ncols=len(rows))
    if sol is None:
        return None
    nu = [Fraction(0)] * len(A)
    for k, j in enumerate(rows):
        nu[j] = sol[k]
    return nu


def _shrink_to_consistent(A, b, lam):
    """
    Given a lift lam (lam.A = target), remove equations until the support
    of lam is a consistent set of rows.  Returns (lam, value).
    """
    lam = lam[:]
    while True:
        supp = [i for i, x in enumerate(lam) if x != 0]
        nu = _conflict_witness(A, b, supp)
        if nu is None:
            return lam, _dot(lam, b)
        i0 = next(i for i in supp if nu[i] != 0)
        factor = lam[i0] / nu[i0]
        lam = [l - factor * n for l, n in zip(lam, nu)]


def _maximal_consistent_subsets(A, b):
    """
    All maximal (by inclusion) consistent sets of equation row indices.
    """
    m = len(A)
    full = tuple(range(m))
    if _conflict_witness(A, b, full) is None:
        return [full]
    leaves = []
    visited = set()

    def rec(rows):
        if rows in visited:
            return
        visited.add(rows)
        nu = _conflict_witness(A, b, rows)
        if nu is None:
            leaves.append(rows)
            return
        for i in rows:
            if nu[i] != 0:
                rec(tuple(j for j in rows if j != i))

    rec(full)
    result = []
    for rows in leaves:
        maximal = all(
            _conflict_witness(A, b, rows + (e,)) is not None
            for e in full if e not in rows)
        if maximal and rows not in result:
            result.append(rows)
    return result


def _minimize_support(A, b, q, value, supp):
    """
    Greedily reduce a consistent support deriving q = value to a minimal
    one (for a readable receipt).
    """
    supp = list(supp)
    i = 0
    while i < len(supp):
        trial = supp[:i] + supp[i + 1:]
        At = [A[j] for j in trial]
        lam = _solve(_transpose(At, len(q)), q, ncols=len(trial))
        if lam is not None and _dot(lam, [b[j] for j in trial]) == value:
            supp = trial
        else:
            i += 1
    return supp


def _analyze(A, b, q):
    """
    Determine what the equation system A x = b says about the linear
    quantity q.x.

    Returns a dict with "status" in {"undetermined", "determined",
    "conflict"}.  "determined" adds "value" and "support" (equation
    indices of a minimal consistent derivation).  "conflict" adds
    "values" (two contradictory derivable values) and "supports" (the
    equation indices deriving each).
    """
    ncols = len(q)
    if not A:
        return {"status": "undetermined"}
    lam = _solve(_transpose(A, ncols), q, ncols=len(A))
    if lam is None:
        return {"status": "undetermined"}
    lam, value = _shrink_to_consistent(A, b, lam)
    supp = [i for i, x in enumerate(lam) if x != 0]
    supp = _minimize_support(A, b, q, value, supp)
    if _conflict_witness(A, b, range(len(A))) is None:
        return {"status": "determined", "value": value, "support": supp}
    # the system is inconsistent: the quantity is determined only if
    # every maximal consistent subset that fixes it agrees on the value
    for rows in _maximal_consistent_subsets(A, b):
        Am = [A[j] for j in rows]
        bm = [b[j] for j in rows]
        lam_m = _solve(_transpose(Am, ncols), q, ncols=len(rows))
        if lam_m is None:
            continue
        value_m = _dot(lam_m, bm)
        if value_m != value:
            supp_m = [rows[i] for i, x in enumerate(lam_m) if x != 0]
            supp_m = _minimize_support(A, b, q, value_m, supp_m)
            return {"status": "conflict",
                    "values": [value, value_m],
                    "supports": [supp, supp_m]}
    return {"status": "determined", "value": value, "support": supp}


# reading of approved sample points

def _read_sample(base, export, row, sample):
    """
    Read and decode one approved sample point.

    Returns (value, location) where location is a dict with the byte
    range and block index, or (None, None) if the block cannot be read.
    """
    path = export["file"]
    if not os.path.isabs(path):
        path = os.path.join(base, path)
    si_rows, si_cols = int(export["SI"][0]), int(export["SI"][1])
    xd_rows, xd_cols = int(export["XDIM"][0]), int(export["XDIM"][1])
    column = int(sample["column"])
    if not (0 <= row < si_rows and 0 <= column < si_cols):
        return None, None
    if xd_rows <= 0 or xd_cols <= 0:
        return None, None
    if si_rows % xd_rows != 0 or si_cols % xd_cols != 0:
        return None, None
    blocks_per_row = si_cols // xd_cols
    block_index = (row // xd_rows) * blocks_per_row + (column // xd_cols)
    in_block = (row % xd_rows) * xd_cols + (column % xd_cols)
    isfloat = int(export.get("DTYPP", 0)) == 2
    itemsize = 8 if isfloat else 4
    element = block_index * xd_rows * xd_cols + in_block
    offset = element * itemsize
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            raw = f.read(itemsize)
    except OSError:
        return None, None
    if len(raw) != itemsize:
        return None, None
    big = int(export.get("BYTORDP", 0)) == 1
    if isfloat:
        value = Fraction(struct.unpack(">d" if big else "<d", raw)[0])
    else:
        value = Fraction(int.from_bytes(raw, "big" if big else "little",
                                        signed=True))
    nc_proc = int(export.get("NC_proc", 0))
    value *= Fraction(2) ** nc_proc
    location = {"block": block_index, "bytes": (offset, offset + itemsize)}
    return value, location


# volume auditing

def _export_key(export):
    return (str(export.get("id", "")), str(export.get("component", "")),
            str(export.get("file", "")))


def _sample_key(item):
    export, index, sample, covered = item
    return (_export_key(export), _frac(sample["range"][0]),
            _frac(sample["range"][1]), int(sample["column"]))


def _source_dict(export, sample, value, location):
    return {
        "export": export.get("id"),
        "component": export.get("component"),
        "file": export.get("file"),
        "blocks": export.get("blocks"),
        "sample_range": [sample["range"][0], sample["range"][1]],
        "column": int(sample["column"]),
        "c": sample.get("c", 1),
        "s": sample.get("s", 0),
        "value": value,
        "block": location["block"],
        "bytes": location["bytes"],
    }


def _audit_volume(manifest, row, window):
    """Audit one volume.  Returns the per-volume section of the receipt."""
    cells = _cells_of(manifest)
    wlo, whi = _frac(window[0]), _frac(window[1])
    window_cells = _covered_cells(cells, wlo, whi)
    base = manifest.get("dir", ".")
    acquisition = manifest.get("acquisition")

    skipped = []
    candidates = []
    exports = sorted(manifest.get("exports", []), key=_export_key)
    for export in exports:
        eid = export.get("id")
        if export.get("acquisition") != acquisition:
            skipped.append({"export": eid, "reason": "acquisition_mismatch"})
            continue
        if export.get("component") not in _COMPONENTS:
            skipped.append({"export": eid, "reason": "unsupported_component"})
            continue
        for index, sample in enumerate(export.get("samples", [])):
            lo, hi = _frac(sample["range"][0]), _frac(sample["range"][1])
            covered = _covered_cells(cells, lo, hi)
            candidates.append((export, index, sample, covered))

    candidates.sort(key=_sample_key)

    # unknowns: absorption and dispersion of every touched fine cell
    touched = set(window_cells)
    for _, _, _, covered in candidates:
        touched.update(covered)
    unknown = {}
    for kind in ("a", "d"):
        for i in sorted(touched):
            unknown[(kind, i)] = len(unknown)
    n_unknowns = len(unknown)

    # equation structures (coefficients known without reading any file)
    equations = []
    for export, index, sample, covered in candidates:
        c = _frac(sample.get("c", 1))
        s = _frac(sample.get("s", 0))
        widths = {i: cells[i][1] - cells[i][0] for i in covered}
        total = sum(widths.values())
        coeffs = {}
        if export["component"] == "2rr":
            for i in covered:
                coeffs[unknown[("a", i)]] = c * widths[i]
                coeffs[unknown[("d", i)]] = -s * widths[i]
        else:  # "2ri"
            for i in covered:
                coeffs[unknown[("a", i)]] = s * widths[i]
                coeffs[unknown[("d", i)]] = c * widths[i]
        equations.append({"coeffs": coeffs, "total": total,
                          "export": export, "sample": sample,
                          "index": index})

    # relevance: equations connected to the window absorption unknowns,
    # directly or through shared unknowns, may change the conclusion;
    # everything else is left unread
    relevant_unknowns = {unknown[("a", i)] for i in window_cells}
    relevant = set()
    changed = True
    while changed:
        changed = False
        for k, eq in enumerate(equations):
            if k in relevant:
                continue
            keys = set(eq["coeffs"])
            if keys & relevant_unknowns:
                relevant.add(k)
                relevant_unknowns |= keys
                changed = True

    # read the relevant approved sample points and build the system
    A, b, sources = [], [], []
    for k, eq in enumerate(equations):
        if k not in relevant:
            skipped.append({"export": eq["export"].get("id"),
                            "sample": eq["index"],
                            "reason": "not_required_for_window"})
            continue
        value, location = _read_sample(base, eq["export"], row, eq["sample"])
        if value is None:
            skipped.append({"export": eq["export"].get("id"),
                            "sample": eq["index"],
                            "reason": "unreadable"})
            continue
        rowvec = [Fraction(0)] * n_unknowns
        for idx, coeff in eq["coeffs"].items():
            rowvec[idx] = coeff
        A.append(rowvec)
        b.append(value * eq["total"])
        sources.append(_source_dict(eq["export"], eq["sample"], value,
                                    location))

    # target quantity: absorption area of the window
    q = [Fraction(0)] * n_unknowns
    for i in window_cells:
        q[unknown[("a", i)]] = cells[i][1] - cells[i][0]

    answer = _analyze(A, b, q)
    result = {"skipped": skipped}
    if answer["status"] == "determined":
        result["status"] = "determined"
        result["area"] = answer["value"]
        result["evidence"] = [sources[i] for i in answer["support"]]
    elif answer["status"] == "conflict":
        result["status"] = "conflict"
        result["values"] = list(answer["values"])
        result["conflicting"] = [[sources[i] for i in supp]
                                 for supp in answer["supports"]]
    else:
        result["status"] = "undetermined"
    return result


def audit_pdata_window(manifest_a, manifest_b, row, window):
    """
    Audit the absorption areas of two processed Bruker volumes over a
    chemical-shift window of one row, from their archive manifests.

    Parameters
    ----------
    manifest_a, manifest_b : dict
        Archive manifests of the two volumes (see module docstring).
    row : int
        Row number to account.
    window : tuple
        Chemical-shift window [lo, hi); both endpoints must fall on
        fine-cell boundaries of each manifest.

    Returns
    -------
    receipt : dict
        Receipt with keys "row", "window", "A", "B" and "difference".
        Each volume section carries a "status" of "determined",
        "undetermined" or "conflict"; determined sections report the
        exact "area" and its "evidence" (component, file range and
        manifest source of every supporting observation), conflict
        sections report contradictory "values" and the "conflicting"
        sources.  "difference" reports A - B under "value" when both
        sides are determined, and is otherwise marked "undetermined" or
        "conflict" without a value.  Undetermined and conflict states
        are never replaced by zero or approximate values.
    """
    window = (window[0], window[1])
    result_a = _audit_volume(manifest_a, row, window)
    result_b = _audit_volume(manifest_b, row, window)

    status_a = result_a["status"]
    status_b = result_b["status"]
    if "conflict" in (status_a, status_b):
        difference = {"status": "conflict"}
    elif "undetermined" in (status_a, status_b):
        difference = {"status": "undetermined"}
    else:
        difference = {
            "status": "determined",
            "value": result_a["area"] - result_b["area"],
            "evidence": {"A": result_a["evidence"],
                         "B": result_b["evidence"]},
        }

    return {"row": row, "window": window,
            "A": result_a, "B": result_b, "difference": difference}
