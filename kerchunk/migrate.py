"""Audit and rewrite kerchunk references against an approved migration map.

When a legacy archive of small objects is consolidated into fewer, larger
objects, readers keep opening the original reference set (the "directory")
to reach the same zarr keys. This module rewrites the byte-range
references in such a directory against an asset-management-approved
migration map and produces a per-key inventory of what was decided.

Each mapping entry (rule) describes a half-open byte range of one legacy
object::

    {
        "old_path": "s3://legacy/obj-a.bin",  # exactly as it appears in refs
        "old_start": 0,                        # half-open range start
        "old_end": 4096,                       # half-open range end
        "new_path": "s3://archive/big.bin",    # consolidated object
        "new_offset": 1048576,                 # start offset in new object
        "mode": "direct",                      # see below
        "id": "am-0001"                        # optional approval id
    }

``mode`` is one of:

- ``"direct"``: the range may be referenced in place in the new object.
- ``"materialize"``: the range moved but may only be re-materialized
  (copied out); it must not be referenced directly.
- ``"keep"``: the asset is explicitly declared as *not* handed over; the
  original reference stays valid and is linked as-is.

Rules are matched by exact ``old_path`` equality only - a new object whose
path merely *looks like* an old one is never treated as migrated.

Per reference key, the inventory reports one of:

- ``converted``: fully covered by direct rules; rewritten to a single
  ``[new_path, offset, size]`` reference. A reference spanning two rules
  is folded into one only when the pieces land adjacently in the same new
  object.
- ``kept``: covered by explicit no-handover (``keep``) declarations; the
  original reference is left untouched.
- ``inline``: the value is inlined data, not a remote reference; never
  touched.
- ``unresolved``: cannot be issued as a single direct reference. The
  report carries the minimal old-object byte ranges that block direct
  issuance (unmapped assets, gaps, conflicting approvals, materialize-only
  ranges, or the parts that cannot fold into the main run).
- ``unknown_size``: a whole-file ``[path]`` reference. The audit is
  strictly read-only: it never fetches or stats remote bytes to guess
  sizes or fill in missing mappings.
"""

import dataclasses
from typing import Union

import fsspec
import ujson

DIRECT = "direct"
MATERIALIZE = "materialize"
KEEP = "keep"

RULE_MODES = (DIRECT, MATERIALIZE, KEEP)


@dataclasses.dataclass(frozen=True)
class Rule:
    """One approved migration mapping for a half-open old-object byte range"""

    old_path: str
    old_start: int
    old_end: int
    new_path: Union[str, None] = None
    new_offset: Union[int, None] = None
    mode: str = DIRECT
    id: Union[str, None] = None

    @classmethod
    def from_dict(cls, d):
        rule = cls(
            old_path=d["old_path"],
            old_start=int(d["old_start"]),
            old_end=int(d["old_end"]),
            new_path=d.get("new_path"),
            new_offset=None if d.get("new_offset") is None else int(d["new_offset"]),
            mode=d.get("mode", DIRECT),
            id=d.get("id"),
        )
        if rule.old_end <= rule.old_start:
            raise ValueError(f"Rule range must be half-open and non-empty: {d}")
        if rule.mode not in RULE_MODES:
            raise ValueError(f"Unknown rule mode {rule.mode!r} in {d}")
        if rule.mode != KEEP and (rule.new_path is None or rule.new_offset is None):
            raise ValueError(f"Rule mode {rule.mode!r} needs new_path/new_offset: {d}")
        return rule

    def maps_to(self, pos):
        """(new_path, new_offset, mode) implied by this rule at old offset ``pos``"""
        offset = None if self.new_offset is None else self.new_offset + pos - self.old_start
        return (self.new_path, offset, self.mode)


def load_migration_map(obj, storage_options=None):
    """Load an approved migration map.

    Parameters
    ----------
    obj : str | list | dict
        Path/URL of a JSON file containing a list of rules (or a mapping
        with a ``"mappings"`` list), or the already-parsed list/dict.
    storage_options : dict | None
        Passed to fsspec when ``obj`` is a path.

    Returns
    -------
    list of Rule
    """
    if isinstance(obj, (str, bytes)):
        with fsspec.open(obj, "rt", **(storage_options or {})) as f:
            obj = ujson.load(f)
    if isinstance(obj, dict):
        obj = obj["mappings"]
    return [r if isinstance(r, Rule) else Rule.from_dict(r) for r in obj]


def _walk(rules, start, end):
    """Walk the old-object range [start, end) against the rules for its path.

    Returns (segments, problems) where segments are
    (start, end, new_path, new_offset, mode, ids) tuples with contiguous,
    consistently-approved coverage, and problems are
    (start, end, reason, detail) tuples.
    """
    segments = []
    problems = []
    pos = start
    while pos < end:
        covering = [r for r in rules if r.old_start <= pos < r.old_end]
        if not covering:
            nxt = min((r.old_start for r in rules if r.old_start > pos), default=end)
            stop = min(nxt, end)
            problems.append((pos, stop, "gap", "no approved mapping covers this range"))
            pos = stop
            continue
        stop = min(min(r.old_end for r in covering), end)
        implied = {r.maps_to(pos) for r in covering}
        if len(implied) > 1:
            detail = [
                {
                    "id": r.id,
                    "new_path": r.new_path,
                    "new_offset": r.maps_to(pos)[1],
                    "mode": r.mode,
                }
                for r in covering
            ]
            problems.append((pos, stop, "conflict", detail))
        else:
            new_path, new_offset, mode = next(iter(implied))
            ids = tuple(r.id for r in covering)
            segments.append((pos, stop, new_path, new_offset, mode, ids))
        pos = stop
    return segments, problems


def _problem_dict(start, end, reason, detail=None):
    out = {"start": int(start), "end": int(end), "reason": reason}
    if detail is not None:
        out["detail"] = detail
    return out


def _fold_runs(segments):
    """Group contiguous direct segments into runs adjacent in the same new object"""
    runs = []
    for seg in segments:
        start, end, new_path, new_offset, _, _ = seg
        if runs:
            p_start, p_end, p_path, p_offset, _, _ = runs[-1][-1]
            if p_path == new_path and p_offset + (p_end - p_start) == new_offset:
                runs[-1].append(seg)
                continue
        runs.append([seg])
    return runs


def _audit_value(key, value, by_path):
    """Produce the inventory conclusion for one reference"""
    entry = {"key": key, "reference": value, "action": None}
    if not isinstance(value, (list, tuple)):
        entry["action"] = "inline"
        return entry
    if len(value) < 3:
        entry["action"] = "unknown_size"
        entry["unresolved"] = [
            _problem_dict(
                0,
                -1,
                "unknown_size",
                "whole-file reference; read-only audit does not stat remote bytes",
            )
        ]
        return entry
    path, offset, size = value[0], int(value[1]), int(value[2])
    if size <= 0:
        entry["action"] = "kept"
        return entry
    rules = by_path.get(path, [])
    if not rules:
        entry["action"] = "unresolved"
        entry["unresolved"] = [
            _problem_dict(
                offset,
                offset + size,
                "unmapped",
                f"no approved migration declared for {path!r}; "
                "path similarity is not proof of handover",
            )
        ]
        return entry

    segments, problems = _walk(rules, offset, offset + size)
    if problems:
        entry["action"] = "unresolved"
        entry["unresolved"] = [
            _problem_dict(s, e, r, d) for s, e, r, d in problems
        ]
        return entry

    modes = {seg[4] for seg in segments}
    if modes == {KEEP}:
        entry["action"] = "kept"
        return entry
    if KEEP in modes:
        entry["action"] = "unresolved"
        entry["unresolved"] = [
            _problem_dict(s, e, "mixed_keep", list(ids))
            for s, e, _, _, m, ids in segments
            if m == KEEP
        ]
        return entry
    if MATERIALIZE in modes:
        entry["action"] = "unresolved"
        entry["unresolved"] = [
            _problem_dict(s, e, "materialize", list(ids))
            for s, e, _, _, m, ids in segments
            if m == MATERIALIZE
        ]
        return entry

    # all direct: fold adjacent segments that land contiguously in one new object
    runs = _fold_runs(segments)
    if len(runs) == 1:
        first = segments[0]
        entry["action"] = "converted"
        entry["replacement"] = [first[2], int(first[3]), size]
        if len(segments) > 1:
            entry["folded_from"] = len(segments)
        return entry

    # cannot fold: the longest run is directly issuable, the remaining
    # (minimal) byte ranges are not
    main = max(range(len(runs)), key=lambda i: (runs[i][-1][1] - runs[i][0][0], -i))
    entry["action"] = "unresolved"
    entry["unresolved"] = [
        _problem_dict(
            run[0][0],
            run[-1][1],
            "split",
            "lands in a different object or non-adjacent offset than the main run",
        )
        for i, run in enumerate(runs)
        if i != main
    ]
    return entry


def _normalize_refs(refs):
    if isinstance(refs, dict) and "refs" in refs:
        return refs["refs"]
    return refs


def _normalize_rules(rules):
    if isinstance(rules, (str, bytes, dict)):
        return load_migration_map(rules)
    return [r if isinstance(r, Rule) else Rule.from_dict(r) for r in rules]


def inventory(refs, rules):
    """Audit a reference set against an approved migration map.

    Parameters
    ----------
    refs : dict
        Reference set, either a simple ``{key: value}`` dict or a
        ``{"version": 1, "refs": {...}}`` structure. Values may be lists
        (remote byte-range references) or str/bytes (inlined data).
    rules : list | str | dict
        Approved migration rules (see :func:`load_migration_map`).

    Returns
    -------
    dict
        ``{key: conclusion}`` where each conclusion has an ``action`` and,
        for unresolved keys, the minimal blocking byte ranges.
    """
    refs = _normalize_refs(refs)
    rules = _normalize_rules(rules)
    by_path = {}
    for r in rules:
        by_path.setdefault(r.old_path, []).append(r)
    return {k: _audit_value(k, v, by_path) for k, v in refs.items()}


def migrate_refs(refs, rules):
    """Rewrite a reference set against an approved migration map.

    Convertible references are replaced by a single ``[new_path, offset,
    size]`` reference acceptable to existing readers; everything else
    (inlined data, kept no-handover assets, unresolved keys) is left
    untouched. The input is not modified and no remote bytes are read.

    Parameters
    ----------
    refs : dict
        Reference set (simple or version-1 style).
    rules : list | str | dict
        Approved migration rules.

    Returns
    -------
    new_refs : dict
        ``{"version": 1, "refs": {...}}`` with converted references.
    report : dict
        The per-key inventory, as produced by :func:`inventory`.
    """
    refs = _normalize_refs(refs)
    report = inventory(refs, rules)
    out = {}
    for k, v in refs.items():
        conclusion = report[k]
        if conclusion["action"] == "converted":
            out[k] = conclusion["replacement"]
        else:
            out[k] = v
    return {"version": 1, "refs": out}, report
