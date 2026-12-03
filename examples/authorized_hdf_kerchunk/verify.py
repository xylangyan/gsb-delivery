"""End-to-end checks for the issued catalogs.

Every catalog is opened through the ordinary Kerchunk/FSSpec entry point
(``fsspec.filesystem("reference", fo=refs)``, the same reference filesystem
that :func:`kerchunk.utils.refs_as_store` wraps, followed by
``zarr.open_group``) and compared with the real HDF5 object read straight from
the immutable volume. The checks cover:

* values and attributes match the source dataset behind each issued name;
* names sharing one object carry byte-identical block references and the
  physical block is read at most once per catalog;
* equal-valued but distinct objects (A versus B) get distinct block
  references and are never substituted for one another;
* denied names, broken chains and cycles are absent and unreadable;
* no unauthorized path name appears anywhere in the serialized catalog,
  including attributes and block-reference URIs;
* re-reading a block any number of times returns the same result.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Dict, List

import fsspec
import h5py
import numpy as np
import zarr

from .policy import ObjectIdentity, normalize
from .scenario import (
    AUDIT_A,
    METER_BROKEN,
    METER_CURRENT,
    METER_LOOP,
    RAW_T,
    SECRET,
    RoundSpec,
)


@dataclass
class CheckReport:
    label: str
    passed: List[str]
    failures: List[str]

    @property
    def ok(self) -> bool:
        return not self.failures


def open_catalog(refs: dict) -> zarr.Group:
    # A synchronous reference filesystem avoids spinning up a dedicated async
    # event-loop thread per catalog (the asynchronous default in
    # ``refs_as_store`` accumulates those loops when many catalogs are opened
    # in one process). It is the same fsspec "reference" entry point.
    fs = fsspec.filesystem(
        "reference",
        fo=refs,
        fs=fsspec.filesystem("file"),
        asynchronous=False,
    )
    return zarr.open_group(fs.get_mapper(), mode="r", zarr_format=2)


def _chunk_refs(refs: dict, name: str) -> Dict[str, list]:
    """Map chunk-index suffix (e.g. ``"0"``) to the remote block reference."""
    prefix = name.lstrip("/") + "/"
    out = {}
    for key, value in refs["refs"].items():
        if key.startswith(prefix) and not key.endswith((".zarray", ".zattrs")):
            if not isinstance(value, list):
                raise AssertionError(
                    f"{key} was inlined ({type(value).__name__}); block must stay "
                    "a remote reference"
                )
            out[key[len(prefix):]] = value
    if not out:
        raise AssertionError(f"no remote chunk references found for {name}")
    return out


def _all_block_refs(refs: dict) -> List[list]:
    return [v for v in refs["refs"].values() if isinstance(v, list)]


def verify_round(
    spec: RoundSpec,
    catalog,
    volume_path: str,
) -> CheckReport:
    passed: List[str] = []
    failures: List[str] = []

    def check(condition: bool, message: str) -> None:
        (passed if condition else failures).append(message)

    refs = catalog.refs
    zroot = open_catalog(refs)
    serialized = json.dumps(refs["refs"], sort_keys=True)

    decisions = {d.name: d for d in catalog.audit}
    for name, expected_prefix in spec.expected_reasons.items():
        actual = decisions.get(normalize(name))
        check(
            actual is not None and actual.reason.startswith(expected_prefix),
            f"decision reason for {name}: expected {expected_prefix}, "
            f"got {None if actual is None else actual.reason}",
        )

    check(
        sorted(catalog.issued_names) == sorted(spec.expected_issued),
        f"issued set {catalog.issued_names} == {spec.expected_issued}",
    )

    with h5py.File(volume_path, mode="r") as h5f:
        token_a = ObjectIdentity.of(h5f[AUDIT_A]).token
        token_b = (
            ObjectIdentity.of(h5f[RAW_T]).token if RAW_T in h5f else None
        )
        for name in spec.expected_issued:
            zarr_path = name.lstrip("/")
            try:
                arr = zroot[zarr_path][:]
            except Exception as exc:  # pragma: no cover - reported below
                failures.append(f"cannot read issued name {name}: {exc}")
                continue
            source = h5f[name][:]
            check(
                np.array_equal(arr, source),
                f"values at {name} match real HDF5 object",
            )
            check(
                dict(zroot[zarr_path].attrs).get("origin")
                == h5f[name].attrs.get("origin"),
                f"attributes at {name} match real HDF5 object",
            )
            check(
                np.array_equal(arr, zroot[zarr_path][:]),
                f"repeated reads of {name} are identical",
            )
            check(
                bool(_chunk_refs(refs, name)),
                f"{name} keeps remote block references (no byte copy)",
            )

    blocked_names = [
        name
        for name in (SECRET, METER_BROKEN, METER_LOOP, METER_CURRENT, RAW_T)
        if name not in spec.expected_issued
    ]
    for denied in blocked_names:
        check(
            denied.lstrip("/") not in serialized
            and denied not in serialized,
            f"blocked path {denied} absent from serialized catalog",
        )
        try:
            zroot[denied.lstrip("/")]
            failures.append(f"blocked name {denied} is readable")
        except KeyError:
            passed.append(f"blocked name {denied} is not readable")

    if METER_CURRENT in spec.expected_issued:
        current_refs = _chunk_refs(refs, METER_CURRENT)
        target_decision = decisions[normalize(METER_CURRENT)]
        target_refs = _chunk_refs(refs, target_decision.target_path)
        check(
            current_refs == target_refs,
            "soft-linked /meter/current shares block refs with its actual target "
            f"{target_decision.target_path}",
        )

    by_token: Dict[str, List[str]] = {}
    for name, identity in catalog.identities.items():
        by_token.setdefault(identity.token, []).append(name)
    for token, names in by_token.items():
        if len(names) < 2:
            continue
        reference = _chunk_refs(refs, names[0])
        for other in names[1:]:
            check(
                _chunk_refs(refs, other) == reference,
                f"names of one object ({token}) share block refs: {names}",
            )
    if len(by_token) > 1:
        token_sets = [
            {tuple(v) for v in _chunk_refs(refs, names[0]).values()}
            for names in by_token.values()
        ]
        check(
            all(left != right for i, left in enumerate(token_sets)
                for right in token_sets[i + 1:]),
            "distinct objects keep disjoint block references",
        )

    if METER_CURRENT not in spec.expected_issued:
        check(
            not any(
                k.startswith(METER_CURRENT.lstrip("/") + "/")
                for k in refs["refs"]
            ),
            "blocked soft link leaves no /meter/current entries behind",
        )

    blocks = _all_block_refs(refs)
    check(
        all(isinstance(b, list) and len(b) == 3 for b in blocks),
        "every physical block reference is a [uri, offset, size] triple",
    )
    chunks_per_name = len(blocks) // max(len(spec.expected_issued), 1)
    distinct_objects = len(
        {identity.token for identity in catalog.identities.values()}
    )
    check(
        len({json.dumps(b) for b in blocks})
        == distinct_objects * chunks_per_name,
        "aliases of one object reuse its block refs; distinct objects keep theirs",
    )

    unapproved = [
        normalize(p)
        for p in (RAW_T, AUDIT_A, METER_CURRENT, SECRET)
        if normalize(p) not in spec.approved
    ]
    for path in unapproved:
        check(
            path not in serialized and path.lstrip("/") not in serialized,
            f"unapproved path {path} does not occur in serialized catalog",
        )

    if spec.label.startswith("round3"):
        check(token_b is not None and token_a != token_b,
              "A and B are distinct HDF5 objects")
        a_refs = _chunk_refs(refs, AUDIT_A)
        b_refs = _chunk_refs(refs, RAW_T)
        check(
            set(map(tuple, a_refs.values()))
            != set(map(tuple, b_refs.values())),
            "equal-valued A and B keep distinct block references",
        )
        with h5py.File(volume_path, mode="r") as h5f:
            check(
                np.array_equal(h5f[AUDIT_A][:], h5f[RAW_T][:]),
                "A and B hold equal values despite distinct identities",
            )
        meter_refs = _chunk_refs(refs, METER_CURRENT)
        check(
            meter_refs == b_refs,
            "round3 /meter/current follows the actual path to B, never A",
        )

    return CheckReport(spec.label, passed, failures)


def verify_all(results, volume_path_by_label: Dict[str, str]) -> List[CheckReport]:
    reports = []
    for spec, catalog, _, _ in results:
        reports.append(
            verify_round(spec, catalog, volume_path_by_label[spec.label])
        )
    return reports
