# SPDX-FileCopyrightText: 2026 spdx contributors
#
# SPDX-License-Identifier: Apache-2.0
"""Data model for reconciling legacy, space separated verification-code exclusions."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional, Sequence, Tuple

from spdx_tools.spdx.model import Package


class ReconciliationStatus(str, Enum):
    """Outcome of a reconciliation run."""

    UNIQUE = "unique"
    AMBIGUOUS = "ambiguous"
    CONFLICT = "conflict"
    IMPOSSIBLE = "impossible"


class PathStatus(str, Enum):
    """Per-path status in an ambiguous or conflicting reconciliation."""

    PROVABLE_INCLUDED = "provable_included"
    PROVABLE_EXCLUDED = "provable_excluded"
    MUST_EXCLUDE = "must_exclude"
    MUST_INCLUDE = "must_include"
    UNRESOLVED = "unresolved"


def sha1_of_bytes(content: bytes) -> str:
    return hashlib.sha1(content).hexdigest()


@dataclass(frozen=True)
class PackageFile:
    """One file belonging to a package revision.

    ``content`` is optional. If it is given, the body hash is derived from it.
    Otherwise ``sha1`` must be supplied. This deliberately keeps hashing lazy and
    lets callers provide only the evidence they actually have.
    """

    path: str
    sha1: Optional[str] = None
    content: Optional[bytes] = None
    spdx_id: Optional[str] = None
    file: Optional[object] = None

    def __post_init__(self) -> None:
        if self.content is not None:
            digest = sha1_of_bytes(_as_bytes(self.content))
            if self.sha1 is None:
                object.__setattr__(self, "sha1", digest)
        if self.sha1 is None:
            raise ValueError(f"file {self.path!r} needs either content or a sha1 body hash")
        object.__setattr__(self, "sha1", self.sha1.lower())

    @property
    def body_hash(self) -> str:
        return self.sha1  # type: ignore[return-value]

    @classmethod
    def from_content(cls, path: str, content: str | bytes, **kwargs) -> "PackageFile":
        return cls(path=path, content=_as_bytes(content), **kwargs)


def _as_bytes(content: str | bytes) -> bytes:
    return content.encode("utf-8") if isinstance(content, str) else content


@dataclass
class PackageRevision:
    """Evidence for one version of one package.

    A revision may either carry the complete original line or only the value
    and exclusion text. ``paths`` preserves the order of files in the
    package/directory; that order is part of the signed evidence.
    """

    package_id: str
    files: List[PackageFile]
    verification_code: str
    raw_line: Optional[str] = None
    excluded_text: Optional[str] = None
    exclusion_list_id: Optional[str] = None
    revision: Optional[str] = None
    signed: bool = False
    signed_exclusion_list: Optional[str] = None
    # Paths explicitly confirmed by the ticket/audit evidence to be on (or off)
    # the exclusion list. These are hard constraints, not ambiguity guesses.
    confirmed_excluded: Tuple[str, ...] = ()
    confirmed_included: Tuple[str, ...] = ()
    include_in_output: bool = True
    package: Optional[Package] = None
    creation_info: Optional[object] = None
    metadata: Dict[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.raw_line and self.excluded_text is None:
            self.excluded_text = exclusion_text_from_line(self.raw_line)
        if self.raw_line is None and self.excluded_text is not None:
            self.raw_line = f"PackageVerificationCode: {self.verification_code} (excludes: {self.excluded_text})"
        if self.excluded_text is None:
            self.excluded_text = ""
        self.confirmed_excluded = tuple(self.confirmed_excluded)
        self.confirmed_included = tuple(self.confirmed_included)
        self.verification_code = self.verification_code.lower()

    @property
    def paths(self) -> List[str]:
        return [file.path for file in self.files]

    @property
    def path_to_file(self) -> Dict[str, PackageFile]:
        return {file.path: file for file in self.files}

    def file_for_path(self, path: str) -> Optional[PackageFile]:
        return self.path_to_file.get(path)

    @property
    def source_id(self) -> str:
        """Stable identifier for this revision's material."""
        return self.metadata.get("source_id") or self.package_id  # type: ignore[return-value]


@dataclass(frozen=True)
class ExclusionInterpretation:
    """One legal way to split a space-separated exclusion list."""

    excluded_paths: Tuple[str, ...]

    @property
    def excluded(self) -> Tuple[str, ...]:
        return self.excluded_paths

    @property
    def key(self) -> Tuple[str, ...]:
        return self.excluded_paths

    @property
    def excluded_text(self) -> str:
        return " ".join(self.excluded_paths)

    def __str__(self) -> str:
        return self.excluded_text


@dataclass(frozen=True)
class Resolution:
    """A single package revision's resolved exclusion list."""

    package_id: str
    excluded_paths: Tuple[str, ...]
    included_paths: Tuple[str, ...]
    source_id: str = ""
    revision: Optional[str] = None
    verification_code: Optional[str] = None
    package: Optional[Package] = None
    creation_info: Optional[object] = None

    @property
    def excluded(self) -> Tuple[str, ...]:
        return self.excluded_paths

    @property
    def included(self) -> Tuple[str, ...]:
        return self.included_paths

    @property
    def excluded_text(self) -> str:
        return " ".join(self.excluded_paths)


@dataclass(frozen=True)
class SameOriginal:
    """Evidence that path occurrences in several packages denote one physical original.

    ``occurrences`` is a tuple of ``(package_id, path)`` pairs. All occurrences
    are expected to denote the same original file. At most one occurrence may
    participate (i.e. be included) in the specified packages.
    """

    occurrences: Tuple[Tuple[str, str], ...]
    label: Optional[str] = None
    evidence: Optional[str] = None

    def __post_init__(self) -> None:
        if not self.occurrences:
            raise ValueError("a SameOriginal group needs at least one occurrence")

    @property
    def paths(self) -> Tuple[str, ...]:
        return tuple(path for _, path in self.occurrences)

    @property
    def package_ids(self) -> Tuple[str, ...]:
        return tuple(package_id for package_id, _ in self.occurrences)

    @classmethod
    def for_packages(cls, packages: Sequence[str], path: str, **kwargs) -> "SameOriginal":
        return cls(tuple((package_id, path) for package_id in packages), **kwargs)

    @classmethod
    def from_mapping(cls, occurrences: Dict[str, str], **kwargs) -> "SameOriginal":
        return cls(tuple(occurrences.items()), **kwargs)


@dataclass(frozen=True)
class ParticipationConflict:
    """A path/original that cannot participate exactly once."""

    path: str
    package_ids: Tuple[str, ...]
    included_count: int
    expected_count: int = 1
    reason: str = ""
    original_label: Optional[str] = None

    def __str__(self) -> str:
        return (
            f"{self.path}: included {self.included_count} time(s) across "
            f"{', '.join(self.package_ids)}; expected exactly {self.expected_count}"
        )


@dataclass(frozen=True)
class AmbiguityCause:
    """One group of causes for an ambiguous result."""

    kind: str
    paths: Tuple[str, ...] = ()
    package_ids: Tuple[str, ...] = ()
    message: str = ""

    def to_dict(self) -> Dict[str, object]:
        return {
            "kind": self.kind,
            "paths": list(self.paths),
            "package_ids": list(self.package_ids),
            "message": self.message,
        }


@dataclass
class PathReport:
    """Per-path findings for an ambiguous or conflicting result."""

    provable: Dict[str, Tuple[PathStatus, bool]] = field(default_factory=dict)
    must_exclude: List[str] = field(default_factory=list)
    must_include: List[str] = field(default_factory=list)
    unresolved: List[str] = field(default_factory=list)

    def add(self, path: str, status: PathStatus, included: bool) -> None:
        if path not in self.provable:
            self.provable[path] = (status, included)
        if status == PathStatus.MUST_EXCLUDE and path not in self.must_exclude:
            self.must_exclude.append(path)
        elif status == PathStatus.MUST_INCLUDE and path not in self.must_include:
            self.must_include.append(path)
        elif status == PathStatus.UNRESOLVED and path not in self.unresolved:
            self.unresolved.append(path)

    def to_dict(self) -> Dict[str, object]:
        return {
            "provable": {
                path: {"status": status.value, "included": included}
                for path, (status, included) in self.provable.items()
            },
            "must_exclude": list(self.must_exclude),
            "must_include": list(self.must_include),
            "unresolved": list(self.unresolved),
        }


@dataclass
class ReconciliationResult:
    """Outcome of reconciliation plus the evidence needed for a receipt/document."""

    status: ReconciliationStatus
    revisions: List[PackageRevision] = field(default_factory=list)
    solutions: List[Dict[str, Resolution]] = field(default_factory=list)
    resolutions: Dict[str, Resolution] = field(default_factory=dict)
    conflicts: List[ParticipationConflict] = field(default_factory=list)
    path_report: PathReport = field(default_factory=PathReport)
    causes: Dict[str, List[AmbiguityCause]] = field(
        default_factory=lambda: {"segmentation": [], "identity": []}
    )
    creation_info: Optional[object] = None
    diagnostics: List[str] = field(default_factory=list)

    @property
    def is_unique(self) -> bool:
        return self.status == ReconciliationStatus.UNIQUE

    @property
    def is_ambiguous(self) -> bool:
        return self.status == ReconciliationStatus.AMBIGUOUS

    @property
    def is_conflict(self) -> bool:
        return self.status == ReconciliationStatus.CONFLICT

    @property
    def provable(self) -> Dict[str, object]:
        return self.path_report.provable

    @property
    def must_exclude(self) -> List[str]:
        return self.path_report.must_exclude

    @property
    def must_include(self) -> List[str]:
        return self.path_report.must_include

    @property
    def unresolved(self) -> List[str]:
        return self.path_report.unresolved

    @property
    def conflict_paths(self) -> List[str]:
        return [conflict.path for conflict in self.conflicts]

    @property
    def excluded(self) -> Dict[str, Tuple[str, ...]]:
        """Resolved exclusion paths by package id."""
        return {
            package_id: resolution.excluded_paths
            for package_id, resolution in self.resolutions.items()
        }

    @property
    def exclusions(self) -> Dict[str, Tuple[str, ...]]:
        return self.excluded

    @property
    def must_be_excluded(self) -> List[str]:
        return self.must_exclude

    @property
    def unknown(self) -> List[str]:
        return self.unresolved

    @property
    def cause_groups(self) -> Dict[str, List[AmbiguityCause]]:
        return self.causes

    @property
    def included(self) -> Dict[str, Tuple[str, ...]]:
        """Resolved included paths by package id."""
        return {
            package_id: resolution.included_paths
            for package_id, resolution in self.resolutions.items()
        }

    def excluded_paths(self, package_id: str) -> Tuple[str, ...]:
        resolution = self.resolutions.get(package_id)
        if resolution is None:
            raise KeyError(f"no resolution for package {package_id!r}")
        return resolution.excluded_paths

    def included_paths(self, package_id: str) -> Tuple[str, ...]:
        resolution = self.resolutions.get(package_id)
        if resolution is None:
            raise KeyError(f"no resolution for package {package_id!r}")
        return resolution.included_paths

    def resolve(self, package_id: str) -> Resolution:
        resolution = self.resolutions.get(package_id)
        if resolution is None:
            raise KeyError(f"no resolution for package {package_id!r}")
        return resolution

    def receipt(self) -> Dict[str, object]:
        """A compact receipt suitable for conflicts and ambiguous results."""
        return self.to_dict()

    def to_dict(self) -> Dict[str, object]:
        return {
            "status": self.status.value,
            "resolutions": {
                package_id: {
                    "excluded": list(resolution.excluded_paths),
                    "included": list(resolution.included_paths),
                    "revision": resolution.revision,
                    "verification_code": resolution.verification_code,
                }
                for package_id, resolution in self.resolutions.items()
            },
            "conflicts": [
                {
                    "path": conflict.path,
                    "package_ids": list(conflict.package_ids),
                    "included_count": conflict.included_count,
                    "expected_count": conflict.expected_count,
                    "reason": conflict.reason,
                    "original_label": conflict.original_label,
                }
                for conflict in self.conflicts
            ],
            "provable": self.path_report.to_dict()["provable"],
            "must_exclude": list(self.path_report.must_exclude),
            "must_include": list(self.path_report.must_include),
            "unresolved": list(self.path_report.unresolved),
            "causes": {
                kind: [cause.to_dict() for cause in causes] for kind, causes in self.causes.items()
            },
        }


def exclusion_text_from_line(raw_line: str) -> Optional[str]:
    """Extract the raw text after ``(excludes:`` from a Tag-Value line."""
    marker = "(excludes:"
    position = raw_line.find(marker)
    if position == -1:
        return None
    text = raw_line[position + len(marker) :]
    if text.endswith(")"):
        text = text[:-1]
    return text.strip()

