"""Build authorization-filtered Kerchunk catalogs for one HDF5 volume.

The flow for an issuance round is:

1. Translate the immutable HDF5 volume once with ``SingleHdf5ToZarr`` using
   ``inline_threshold=0``, so every dataset keeps a remote block reference
   (URI, offset, size) instead of having its bytes copied into the catalog.
2. Evaluate every requested display name against the round's
   :class:`AuthorizationPolicy`.
3. For each issued name, remap the canonical object's metadata and chunk
   references under the approved display name. Names pointing at the same
   object therefore emit the identical block references - no physical content
   is copied a second time.
4. Emit the read-only reference catalog plus a decision audit record. The
   serialized catalog is scanned to prove no unauthorized path name leaks into
   keys, attributes or block references.
"""

from __future__ import annotations

import json
import warnings
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence

import h5py

from kerchunk.hdf import (
    Hdf5FeatureNotSupported,
    SingleHdf5ToZarr,
    has_visititems_links,
)
from kerchunk.utils import _encode_for_JSON, translate_refs_serializable

from .policy import AuthorizationPolicy, NameDecision, ObjectIdentity, normalize

_ZGROUP = json.dumps({"zarr_format": 2})
_ZATTRS_EMPTY = json.dumps({})


@dataclass
class IssuedCatalog:
    """The artifacts of one issuance round."""

    label: str
    volume_path: str
    refs: dict
    audit: List[NameDecision]
    identities: Dict[str, ObjectIdentity]
    denied: List[NameDecision] = field(default_factory=list)

    @property
    def issued_names(self) -> List[str]:
        return [decision.name for decision in self.audit if decision.issued]

    def write(self, catalog_path: str, audit_path: Optional[str] = None) -> None:
        with open(catalog_path, "w") as handle:
            json.dump(self.refs, handle, indent=2, sort_keys=True)
        if audit_path is not None:
            with open(audit_path, "w") as handle:
                json.dump(
                    {
                        "round": self.label,
                        "volume": self.volume_path,
                        "decisions": [d.to_dict() for d in self.audit],
                    },
                    handle,
                    indent=2,
                    sort_keys=True,
                )


def _group_keys(path: str) -> List[str]:
    parts = [p for p in path.strip("/").split("/") if p]
    keys = []
    prefix = ""
    for part in parts[:-1]:
        prefix = f"{prefix}/{part}" if prefix else part
        keys.append(prefix)
    return keys


class AuthorizedCatalogIssuer:
    """Issue Kerchunk catalogs constrained by an approval sheet."""

    def __init__(self, volume_path: str, policy: AuthorizationPolicy):
        self.volume_path = volume_path
        self.policy = policy
        self._base_refs: Optional[dict] = None

    def _translate_volume(self) -> dict:
        if self._base_refs is None:
            if not has_visititems_links():
                raise Hdf5FeatureNotSupported(
                    "authorization-aware issuance requires h5py 3.11+ "
                    "(visititems_links)"
                )
            translator = SingleHdf5ToZarr(
                self.volume_path,
                url=self.volume_path,
                inline_threshold=0,
                error="warn",
            )
            try:
                # Emit every linked name so each approved alias can remap the
                # shared object's metadata and block references. Broken chains
                # only warn during this pass; the policy records their real
                # decision (dangling/cycle) in the audit instead.
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", UserWarning)
                    self._base_refs = translator.translate(
                        preserve_linked_dsets=True
                    )["refs"]
            finally:
                translator.close()
        return self._base_refs

    def issue(self, requested_names: Sequence[str]) -> IssuedCatalog:
        base_refs = self._translate_volume()
        out_refs: Dict[str, object] = {
            ".zgroup": _ZGROUP,
            ".zattrs": _ZATTRS_EMPTY,
        }
        decisions: List[NameDecision] = []
        identities: Dict[str, ObjectIdentity] = {}
        seen_names = set()

        with h5py.File(self.volume_path, mode="r") as h5f:
            for raw_name in requested_names:
                name = normalize(raw_name)
                if name in seen_names:
                    continue
                seen_names.add(name)
                decision = self.policy.evaluate(h5f, name)
                decisions.append(decision)
                if not decision.issued:
                    continue

                canonical = decision.identity.name.lstrip("/")
                display = name.lstrip("/")
                identities[name] = decision.identity

                for group_key in _group_keys(name):
                    out_refs.setdefault(f"{group_key}/.zgroup", _ZGROUP)
                    out_refs.setdefault(f"{group_key}/.zattrs", _ZATTRS_EMPTY)

                prefix = f"{canonical}/"
                for key, value in base_refs.items():
                    if key == canonical or not key.startswith(prefix):
                        continue
                    suffix = key[len(prefix):]
                    out_refs[f"{display}/{suffix}"] = value

        catalog = {"version": 1, "refs": out_refs}
        translate_refs_serializable(out_refs)
        _encode_for_JSON(out_refs)

        result = IssuedCatalog(
            label=self.policy.label,
            volume_path=self.volume_path,
            refs=catalog,
            audit=decisions,
            identities=identities,
            denied=[d for d in decisions if not d.issued],
        )
        self._assert_no_unauthorized_leak(result)
        return result

    def _assert_no_unauthorized_leak(self, catalog: IssuedCatalog) -> None:
        """No path name outside the approval sheet may appear in the catalog."""
        approved = self.policy.approved
        permitted_paths = set()
        for approved_name in approved:
            parts = approved_name.lstrip("/").split("/")
            for depth in range(1, len(parts) + 1):
                permitted_paths.add("/".join(parts[:depth]))

        def key_path(key: str) -> str:
            for suffix in ("/.zgroup", "/.zattrs", "/.zarray"):
                if key.endswith(suffix):
                    return key[: -len(suffix)].rstrip("/")
            return key.rsplit("/", 1)[0] if "/" in key else ""

        for key in catalog.refs["refs"]:
            if key.startswith("."):
                continue
            if key_path(key) not in permitted_paths:
                raise AssertionError(
                    f"unauthorized key {key!r} reached the catalog"
                )

        serialized = json.dumps(catalog.refs)
        with h5py.File(self.volume_path, mode="r") as h5f:
            all_names: List[str] = []
            h5f.visititems(lambda n, _: all_names.append(normalize(f"/{n}")))
        # Leaf dataset paths are the sensitive names. Parent groups are allowed
        # whenever they are a prefix of an approved name (checked structurally
        # above), so the content scan only tests full dataset paths.
        sensitive = {
            name
            for name in all_names
            if not any(
                other != name and other.startswith(name.rstrip("/") + "/")
                for other in all_names
            )
        }
        for stored_name in sensitive:
            if stored_name in approved:
                continue
            if stored_name in serialized:
                raise AssertionError(
                    f"unauthorized path {stored_name!r} leaked into catalog"
                )
