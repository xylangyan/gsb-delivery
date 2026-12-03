"""Authorization policy and hop-by-hop link resolution.

An issuance round pairs one immutable HDF5 volume with one approval sheet.
The sheet lists the only path names that may appear in a delivered catalog.
Hard links are judged on the name alone. Soft links are resolved along the
actual links stored in this revision of the volume, and every path visited
during that traversal must itself be authorized for this round: a soft link
is never re-routed to another name merely because it names the same object or
carries identical values.
"""

from __future__ import annotations

import posixpath
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

import h5py


def normalize(path: str) -> str:
    """Normalize an HDF5 absolute path to its canonical ``/a/b`` form."""
    if not path.startswith("/"):
        raise ValueError(f"expected an absolute HDF5 path, got {path!r}")
    return posixpath.normpath(path)


def normalize_link_target(target: str, link_path: str) -> str:
    """Resolve a soft-link target string against the link's directory.

    HDF5 soft links store either an absolute path or a path relative to the
    group that contains the link.
    """
    if target.startswith("/"):
        return posixpath.normpath(target)
    base = posixpath.dirname(link_path)
    return posixpath.normpath(posixpath.join(base, target))


class LinkResolutionError(RuntimeError):
    """Base class for soft-link chains that cannot reach a dataset."""


class DanglingLink(LinkResolutionError):
    pass


class LinkLoop(LinkResolutionError):
    pass


class ExternalLinkUnsupported(LinkResolutionError):
    pass


class GroupTarget(LinkResolutionError):
    pass


@dataclass(frozen=True)
class ObjectIdentity:
    """The in-volume identity of a real HDF5 dataset object.

    Two names share an object exactly when their tokens match. Equal array
    values on different tokens are different objects and must never be treated
    as interchangeable source material.
    """

    fileno: int
    addr: int
    name: str

    @property
    def token(self) -> str:
        return f"{self.fileno}:{self.addr:#x}"

    @classmethod
    def of(cls, dset: h5py.Dataset) -> "ObjectIdentity":
        info = h5py.h5o.get_info(dset.id)
        return cls(fileno=info.fileno, addr=info.addr, name=dset.name)


@dataclass
class Hop:
    """One traversal step through the stored link graph."""

    path: str
    kind: str
    target: Optional[str]
    authorized: bool


@dataclass
class NameDecision:
    """The audit record for one requested display name in one round."""

    name: str
    issued: bool
    present: bool
    reason: str
    link_kind: Optional[str] = None
    target_path: Optional[str] = None
    identity: Optional[ObjectIdentity] = None
    hops: List[Hop] = field(default_factory=list)

    def to_dict(self) -> dict:
        out = {
            "name": self.name,
            "issued": self.issued,
            "present": self.present,
            "reason": self.reason,
            "link_kind": self.link_kind,
            "target_path": self.target_path,
            "identity": None if self.identity is None else self.identity.token,
            "canonical_name": None if self.identity is None else self.identity.name,
            "hops": [
                {
                    "path": hop.path,
                    "kind": hop.kind,
                    "target": hop.target,
                    "authorized": hop.authorized,
                }
                for hop in self.hops
            ],
        }
        return out


def resolve_soft_chain(
    h5f: h5py.File, link_name: str
) -> Tuple[str, List[Hop]]:
    """Walk the stored soft-link chain without opening intermediate objects.

    Returns the final hard-object path and the visited hops. Raises a
    :class:`LinkResolutionError` for dangling links, cycles, external links or
    group targets, so callers can block only outputs that truly depend on them.
    """
    hops: List[Hop] = []
    visited = set()
    current = normalize(link_name)
    while True:
        if current in visited:
            raise LinkLoop(f"soft-link cycle detected at {current}")
        visited.add(current)

        link = h5f.get(current, getlink=True)
        if link is None:
            raise DanglingLink(f"no link found at {current}")
        if isinstance(link, h5py.ExternalLink):
            raise ExternalLinkUnsupported(
                f"external link at {current} is out of scope"
            )
        if isinstance(link, h5py.SoftLink):
            target = normalize_link_target(link.path, current)
            hops.append(Hop(current, "soft", target, authorized=False))
            current = target
            continue
        if isinstance(link, h5py.HardLink):
            obj = h5f[current]
            if isinstance(obj, h5py.Group):
                raise GroupTarget(f"{current} resolves to a group, not a dataset")
            hops.append(Hop(current, "hard", None, authorized=False))
            return current, hops
        raise LinkResolutionError(f"unsupported link type at {current}: {link!r}")


class AuthorizationPolicy:
    """Approval sheet for one issuance round.

    Parameters
    ----------
    approved_paths:
        The complete set of HDF5 path names authorized for this round. Any
        name outside this set is barred from the delivered catalog, and every
        hop of a soft-link chain must be a member of this set.
    label:
        Human-readable round identifier used in audit records.
    """

    DENIED_NOT_APPROVED = "DENIED_NAME_NOT_ON_APPROVAL_SHEET"
    DENIED_MISSING = "DENIED_NAME_ABSENT_FROM_VOLUME"
    DENIED_DANGLING = "DENIED_SOFT_LINK_DANGLING"
    DENIED_LOOP = "DENIED_SOFT_LINK_CYCLE"
    DENIED_EXTERNAL = "DENIED_EXTERNAL_LINK_OUT_OF_SCOPE"
    DENIED_GROUP = "DENIED_TARGET_IS_GROUP"
    DENIED_UNAUTHORIZED_HOP = "DENIED_SOFT_LINK_TRAVERSES_UNAUTHORIZED_PATH"
    ISSUED_HARD = "ISSUED_HARD_LINK_NAME"
    ISSUED_SOFT = "ISSUED_SOFT_LINK_NAME"

    def __init__(self, approved_paths, label: str):
        self.label = label
        self.approved = frozenset(normalize(p) for p in approved_paths)

    def permits(self, path: str) -> bool:
        return normalize(path) in self.approved

    def evaluate(self, h5f: h5py.File, name: str) -> NameDecision:
        """Decide whether one requested name may be issued this round."""
        name = normalize(name)
        if not self.permits(name):
            return NameDecision(
                name=name,
                issued=False,
                present=False,
                reason=self.DENIED_NOT_APPROVED,
            )

        link = h5f.get(name, getlink=True)
        if link is None:
            return NameDecision(
                name=name,
                issued=False,
                present=False,
                reason=self.DENIED_MISSING,
            )

        if isinstance(link, h5py.ExternalLink):
            return NameDecision(
                name=name,
                issued=False,
                present=True,
                link_kind="external",
                reason=self.DENIED_EXTERNAL,
            )

        if isinstance(link, h5py.HardLink):
            obj = h5f[name]
            if isinstance(obj, h5py.Group):
                return NameDecision(
                    name=name,
                    issued=False,
                    present=True,
                    link_kind="hard",
                    reason=self.DENIED_GROUP,
                )
            return NameDecision(
                name=name,
                issued=True,
                present=True,
                link_kind="hard",
                target_path=obj.name,
                identity=ObjectIdentity.of(obj),
                reason=self.ISSUED_HARD,
            )

        if isinstance(link, h5py.SoftLink):
            try:
                final_path, hops = resolve_soft_chain(h5f, name)
            except DanglingLink as exc:
                return NameDecision(
                    name=name,
                    issued=False,
                    present=True,
                    link_kind="soft",
                    reason=self.DENIED_DANGLING,
                    hops=[],
                )
            except LinkLoop:
                return NameDecision(
                    name=name,
                    issued=False,
                    present=True,
                    link_kind="soft",
                    reason=self.DENIED_LOOP,
                )
            except ExternalLinkUnsupported:
                return NameDecision(
                    name=name,
                    issued=False,
                    present=True,
                    link_kind="soft",
                    reason=self.DENIED_EXTERNAL,
                )
            except GroupTarget:
                return NameDecision(
                    name=name,
                    issued=False,
                    present=True,
                    link_kind="soft",
                    reason=self.DENIED_GROUP,
                )

            for hop in hops:
                hop.authorized = self.permits(hop.path)
            blocked = [hop.path for hop in hops if not hop.authorized]
            if blocked:
                return NameDecision(
                    name=name,
                    issued=False,
                    present=True,
                    link_kind="soft",
                    target_path=final_path,
                    reason=f"{self.DENIED_UNAUTHORIZED_HOP}:{blocked[0]}",
                    hops=hops,
                )

            obj = h5f[final_path]
            return NameDecision(
                name=name,
                issued=True,
                present=True,
                link_kind="soft",
                target_path=final_path,
                identity=ObjectIdentity.of(obj),
                reason=self.ISSUED_SOFT,
                hops=hops,
            )

        return NameDecision(
            name=name,
            issued=False,
            present=True,
            reason=f"DENIED_UNKNOWN_LINK_TYPE:{type(link).__name__}",
        )
