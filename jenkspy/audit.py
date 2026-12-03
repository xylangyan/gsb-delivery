# -*- coding: utf-8 -*-
"""
Sealed-break inspection ledger (验货台盘点).

The training day already produced the signed (sealed) Jenks natural breaks with
``JenksNaturalBreaks.fit``.  Later batches must never retrain: every audit below
dispatches readings through the sealed inner breaks only, using the exact same
``<=`` lower-bin rule as :meth:`JenksNaturalBreaks.get_label_` (a value equal to
an inner break stays in the lower bin, and finite values outside the training
range fall through to the first/last bin exactly like ``predict``).

The module provides:

* :class:`BreakSeal` -- the signed break set with a stable fingerprint that is
  embedded in every audit result so a result can be traced back to its break
  signature;
* :class:`StationLedger` / :class:`InspectionDesk` -- register a whole station
  batch once, query arbitrary 1-based original-sample intervals repeatedly, and
  apply sporadic point corrections addressed by original number plus a
  per-observation increasing revision number.  Range audits are served by a
  persistent segment tree of numerically stable (parallel-Welford) summaries, so
  a query costs ``O(n_classes * log n)`` instead of re-bucketing the interval;
* station-global monotonically increasing submission sequences with persistent
  roots, enabling monthly reverse queries at any historical revision point
  without copying a whole batch per point;
* :class:`HandoffExcerpt` -- a frozen, fingerprinted copy of a current result,
  distinct from later live (current) results;
* :class:`CountedBatch` and access meters used to record the actually visited
  sample scale for registration, single-point resend and historical query.

The explained ratio is exactly
``(window_total_ss - sum_of_bin_within_ss) / window_total_ss`` where every sum
of squared deviations is computed around the *actual* mean of the values that
fall in that bin/window inside the queried interval.  Empty windows and constant
windows return ``ratio is None`` with separate reason codes -- never ``NaN``.
"""
from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Sequence as SequenceABC
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from .core import JenksNaturalBreaks

Number = Union[int, float]

RATIO_OK = "ok"
RATIO_EMPTY = "empty_window"
RATIO_CONSTANT = "constant_window"

MODE_CURRENT = "current"
MODE_HISTORICAL = "historical"
MODE_DIRECT = "direct"


class AuditError(Exception):
    """Base class for audit-ledger errors."""


class StationNotFound(AuditError):
    """Raised when an operation references an unknown station id."""


class StationAlreadyRegistered(AuditError):
    """Raised when a station id is registered twice."""


class RevisionConflict(AuditError):
    """Raised when the same original number + revision carries a different value."""


class StaleRevision(AuditError):
    """Raised when a correction revision is not greater than the last seen one."""


class UnknownSequence(AuditError):
    """Raised when a historical query asks for a submission sequence that does not exist."""


def _float(value: Number) -> float:
    return float(value)


def _require_finite(value: Number, context: str = "reading") -> float:
    converted = float(value)
    if not math.isfinite(converted):
        raise ValueError(f"all readings must be finite numbers; got non-finite {context}: {value!r}")
    return converted


def _canonical_number(value: float) -> str:
    return repr(float(value))


def stable_sum_squared_deviations(values: Sequence[Number]) -> Tuple[float, float]:
    """
    Return ``(mean, sum of squared deviations about the mean)`` using Welford's
    online algorithm.

    This stays accurate for readings with a very large common offset: unlike
    ``sum(x*x) - n*mean**2`` it never cancels a nonzero spread to zero (or to a
    huge negative number) when the offset dwarfs the small variations.
    """
    count = 0
    mean = 0.0
    m2 = 0.0
    for raw in values:
        value = float(raw)
        count += 1
        delta = value - mean
        mean += delta / count
        m2 += delta * (value - mean)
    return mean, m2


class StableMoment:
    """
    Mergeable count/mean/sum-of-squared-deviations summary.

    Merging two summaries uses the parallel (Chan) Welford formula, which keeps
    the within-group sum of squares numerically stable under large common
    offsets and lets segment-tree nodes be combined without revisiting samples.
    """

    __slots__ = ("count", "mean", "m2")

    def __init__(self, count: int = 0, mean: float = 0.0, m2: float = 0.0) -> None:
        self.count = int(count)
        self.mean = float(mean)
        self.m2 = float(m2)

    @classmethod
    def one(cls, value: Number) -> "StableMoment":
        return cls(1, float(value), 0.0)

    def copy(self) -> "StableMoment":
        return StableMoment(self.count, self.mean, self.m2)

    def add(self, value: Number) -> "StableMoment":
        """Add one observation with the Welford update (mutates and returns self)."""
        x = float(value)
        if self.count == 0:
            self.count = 1
            self.mean = x
            self.m2 = 0.0
            return self
        self.count += 1
        delta = x - self.mean
        self.mean += delta / self.count
        self.m2 += delta * (x - self.mean)
        return self

    def merged(self, other: "StableMoment") -> "StableMoment":
        """Return the summary of the union of this summary and ``other``."""
        if self.count == 0:
            return other.copy()
        if other.count == 0:
            return self.copy()
        total_count = self.count + other.count
        delta = other.mean - self.mean
        mean = self.mean + delta * (other.count / total_count)
        m2 = (
            self.m2
            + other.m2
            + (self.count * other.count / total_count) * delta * delta
        )
        return StableMoment(total_count, mean, m2)

    @property
    def ss(self) -> float:
        """Sum of squared deviations around this summary's own mean."""
        return self.m2

    def to_dict(self) -> Dict[str, Any]:
        return {"count": self.count, "mean": self.mean, "ss": self.m2}

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "StableMoment":
        return cls(data.get("count", 0), data.get("mean", 0.0), data.get("ss", 0.0))

    def __repr__(self) -> str:
        return f"StableMoment(count={self.count}, mean={self.mean!r}, ss={self.m2!r})"


class BreakSeal:
    """
    The signed (sealed) break set produced by a training-day ``JenksNaturalBreaks.fit``.

    A seal is immutable: audits and corrections never recompute breaks.  The
    ``signature`` is a stable SHA-256 fingerprint of ``n_classes`` and the exact
    break values; every :class:`AuditReport` carries the full seal so a result
    can be traced back to its breakpoint signature.
    """

    def __init__(
        self,
        n_classes: int,
        inner_breaks: Sequence[Number],
        breaks: Optional[Sequence[Number]] = None,
        seal_id: Optional[str] = None,
        signature: Optional[str] = None,
        source: str = "explicit",
    ) -> None:
        if isinstance(n_classes, float) and int(n_classes) == n_classes:
            n_classes = int(n_classes)
        if not isinstance(n_classes, int) or n_classes < 1:
            raise ValueError("n_classes must be a positive integer")
        self.n_classes = n_classes
        self.inner_breaks: Tuple[float, ...] = tuple(float(b) for b in inner_breaks)
        if len(self.inner_breaks) != n_classes - 1:
            raise ValueError(
                f"expected {n_classes - 1} inner breaks for {n_classes} classes, "
                f"got {len(self.inner_breaks)}"
            )
        if breaks is None:
            self.breaks: Tuple[float, ...] = ()
        else:
            self.breaks = tuple(float(b) for b in breaks)
            if len(self.breaks) != n_classes + 1:
                raise ValueError(
                    f"expected {n_classes + 1} break bounds for {n_classes} classes, "
                    f"got {len(self.breaks)}"
                )
        self.source = source
        self.signature = signature or self._compute_signature()
        self.seal_id = seal_id or f"SEAL-{n_classes}C-{self.signature[:10].upper()}"

    @classmethod
    def from_jnb(cls, jnb: JenksNaturalBreaks, seal_id: Optional[str] = None) -> "BreakSeal":
        """Seal the breaks of an already fitted :class:`JenksNaturalBreaks`."""
        if not hasattr(jnb, "inner_breaks_") or not hasattr(jnb, "breaks_"):
            raise AttributeError(
                "JenksNaturalBreaks instance has no breaks_: call fit() on the "
                "training data before creating a BreakSeal"
            )
        return cls(
            n_classes=jnb.n_classes,
            inner_breaks=jnb.inner_breaks_,
            breaks=jnb.breaks_,
            seal_id=seal_id,
            source="JenksNaturalBreaks.fit",
        )

    @classmethod
    def from_breaks(cls, breaks: Sequence[Number], seal_id: Optional[str] = None) -> "BreakSeal":
        """Build a seal from a full break list (min bound ... max bound)."""
        breaks_tuple = tuple(breaks)
        return cls(
            n_classes=len(breaks_tuple) - 1,
            inner_breaks=breaks_tuple[1:-1],
            breaks=breaks_tuple,
            seal_id=seal_id,
            source="breaks",
        )

    def _canonical_payload(self) -> Dict[str, Any]:
        return {
            "n_classes": self.n_classes,
            "breaks": [_canonical_number(b) for b in self.breaks],
            "inner_breaks": [_canonical_number(b) for b in self.inner_breaks],
        }

    def _compute_signature(self) -> str:
        canonical = json.dumps(
            self._canonical_payload(), sort_keys=True, separators=(",", ":")
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def verify(self) -> bool:
        """Recompute the fingerprint and report whether the seal is intact."""
        return self._compute_signature() == self.signature

    def label_of(self, value: Number) -> int:
        """
        Dispatch one finite value to a bin label using the sealed inner breaks.

        Mirrors ``JenksNaturalBreaks.get_label_`` exactly: ``value <= break``
        enters the lower bin (so a value equal to an inner break stays low),
        and a value above every inner break falls through to the last bin.
        With one class there are no inner breaks and every value is label 0.
        """
        x = float(value)
        for idx, break_value in enumerate(self.inner_breaks):
            if x <= break_value:
                return idx
        return len(self.inner_breaks)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "seal_id": self.seal_id,
            "signature": self.signature,
            "signature_algorithm": "sha256-canonical-json-v1",
            "n_classes": self.n_classes,
            "breaks": list(self.breaks),
            "inner_breaks": list(self.inner_breaks),
            "source": self.source,
            "verified": self.verify(),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "BreakSeal":
        return cls(
            n_classes=data["n_classes"],
            inner_breaks=data.get("inner_breaks", []),
            breaks=data.get("breaks") or None,
            seal_id=data.get("seal_id"),
            signature=data.get("signature"),
            source=data.get("source", "serialized"),
        )

    def __repr__(self) -> str:
        return (
            f"BreakSeal(seal_id={self.seal_id!r}, n_classes={self.n_classes}, "
            f"inner_breaks={list(self.inner_breaks)!r}, signature={self.signature[:12]}...)"
        )


# A few vocabulary aliases for the sealed break signature.
BreaksSignature = BreakSeal
SealedBreaks = BreakSeal
BreakSignature = BreakSeal
Seal = BreakSeal


@dataclass
class BinAudit:
    """Audit statistics for one bin inside a queried interval."""

    index: int
    count: int
    mean: Optional[float]
    ss: float
    first_original_no: Optional[int]
    original_numbers: Optional[Tuple[int, ...]] = None

    @property
    def within_ss(self) -> float:
        return self.ss

    def to_dict(self) -> Dict[str, Any]:
        return {
            "bin": self.index,
            "label": self.index,
            "count": self.count,
            "mean": self.mean,
            "within_group_ss": self.ss,
            "ss": self.ss,
            "first_original_no": self.first_original_no,
            "original_numbers": None if self.original_numbers is None else list(self.original_numbers),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "BinAudit":
        members = data.get("original_numbers")
        return cls(
            index=data.get("bin", data.get("label", 0)),
            count=int(data["count"]),
            mean=data.get("mean"),
            ss=float(data.get("within_group_ss", data.get("ss", 0.0))),
            first_original_no=data.get("first_original_no"),
            original_numbers=None if members is None else tuple(members),
        )


class AuditReport:
    """
    The immutable result of auditing one original-sample interval.

    Carries the break seal (signature + break values), the requested and
    effective interval, every audited original number, per-bin counts / within
    sums of squares / first original number, the window total sum of squares and
    the explained ratio (``None`` with a reason when it is undefined).
    """

    def __init__(
        self,
        *,
        station_id: str,
        seal: BreakSeal,
        requested_start: int,
        requested_end: int,
        effective_start: Optional[int],
        effective_end: Optional[int],
        audited_original_numbers: Tuple[int, ...],
        mode: str,
        seq: int,
        as_of_seq: Optional[int],
        bins: List[BinAudit],
        total_count: int,
        total_ss: float,
        within_ss: float,
        explained_ss: float,
        ratio: Optional[float],
        ratio_fraction: Optional[Tuple[int, int]],
        ratio_status: str,
        ratio_reason: Optional[str],
        access: Optional[Dict[str, Any]] = None,
        report_id: Optional[str] = None,
    ) -> None:
        self.station_id = str(station_id)
        self.seal = seal
        self.requested_start = int(requested_start)
        self.requested_end = int(requested_end)
        self.effective_start = None if effective_start is None else int(effective_start)
        self.effective_end = None if effective_end is None else int(effective_end)
        self.audited_original_numbers = tuple(audited_original_numbers)
        self.mode = mode
        self.seq = int(seq)
        self.as_of_seq = None if as_of_seq is None else int(as_of_seq)
        self.bins: Tuple[BinAudit, ...] = tuple(bins)
        self.total_count = int(total_count)
        self.total_ss = float(total_ss)
        self.within_ss = float(within_ss)
        self.explained_ss = float(explained_ss)
        self.ratio = ratio
        self.ratio_fraction = ratio_fraction
        self.ratio_status = ratio_status
        self.ratio_reason = ratio_reason
        self.access = dict(access or {})
        self.report_id = report_id

    @property
    def interval(self) -> Tuple[int, int]:
        """The interval as requested by the caller (1-based inclusive)."""
        return (self.requested_start, self.requested_end)

    @property
    def counts(self) -> Tuple[int, ...]:
        return tuple(bin_audit.count for bin_audit in self.bins)

    @property
    def within_group_ss(self) -> Tuple[float, ...]:
        return tuple(bin_audit.ss for bin_audit in self.bins)

    @property
    def first_original_numbers(self) -> Tuple[Optional[int], ...]:
        return tuple(bin_audit.first_original_no for bin_audit in self.bins)

    @property
    def ratio_available(self) -> bool:
        return self.ratio is not None

    @property
    def ratio_exact(self) -> Optional[Fraction]:
        """Exact rational ratio when the squared-deviation totals are integral."""
        if self.ratio_fraction is None:
            return None
        numerator, denominator = self.ratio_fraction
        return Fraction(numerator, denominator)

    def verify_seal(self) -> bool:
        return self.seal.verify()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema": "jenkspy.audit.AuditReport/v1",
            "report_id": self.report_id,
            "station_id": self.station_id,
            "mode": self.mode,
            "seq": self.seq,
            "as_of_seq": self.as_of_seq,
            "seal": self.seal.to_dict(),
            "interval": {
                "start": self.requested_start,
                "end": self.requested_end,
                "numbering": "1-based-inclusive",
            },
            "effective_interval": (
                None
                if self.effective_start is None
                else {"start": self.effective_start, "end": self.effective_end}
            ),
            "audited_original_numbers": list(self.audited_original_numbers),
            "total_count": self.total_count,
            "bins": [bin_audit.to_dict() for bin_audit in self.bins],
            "total_ss": self.total_ss,
            "within_group_ss_sum": self.within_ss,
            "explained_ss": self.explained_ss,
            "explained_ratio": self.ratio,
            "ratio_fraction": (
                None
                if self.ratio_fraction is None
                else f"{self.ratio_fraction[0]}/{self.ratio_fraction[1]}"
            ),
            "ratio_status": self.ratio_status,
            "ratio_reason": self.ratio_reason,
            "access_scale": self.access,
        }

    def to_json(self, indent: Optional[int] = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent, sort_keys=False)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AuditReport":
        fraction_text = data.get("ratio_fraction")
        ratio_fraction = None
        if isinstance(fraction_text, str) and "/" in fraction_text:
            num, den = fraction_text.split("/", 1)
            ratio_fraction = (int(num), int(den))
        effective = data.get("effective_interval") or None
        interval = data.get("interval") or {}
        return cls(
            station_id=data["station_id"],
            seal=BreakSeal.from_dict(data["seal"]),
            requested_start=interval.get("start", 0),
            requested_end=interval.get("end", 0),
            effective_start=None if effective is None else effective.get("start"),
            effective_end=None if effective is None else effective.get("end"),
            audited_original_numbers=tuple(data.get("audited_original_numbers", [])),
            mode=data.get("mode", MODE_DIRECT),
            seq=data.get("seq", 0),
            as_of_seq=data.get("as_of_seq"),
            bins=[BinAudit.from_dict(item) for item in data.get("bins", [])],
            total_count=data.get("total_count", 0),
            total_ss=data.get("total_ss", 0.0),
            within_ss=data.get("within_group_ss_sum", 0.0),
            explained_ss=data.get("explained_ss", 0.0),
            ratio=data.get("explained_ratio"),
            ratio_fraction=ratio_fraction,
            ratio_status=data.get("ratio_status", RATIO_OK),
            ratio_reason=data.get("ratio_reason"),
            access=data.get("access_scale") or {},
            report_id=data.get("report_id"),
        )

    def format_text(self) -> str:
        lines = [
            f"盘点结果 station={self.station_id} mode={self.mode} seq={self.seq}"
            + (f" as_of_seq={self.as_of_seq}" if self.as_of_seq is not None else ""),
            f"断点签章 seal_id={self.seal.seal_id} signature={self.seal.signature[:16]}… "
            f"inner_breaks={list(self.seal.inner_breaks)}",
            f"区间 原号 {self.requested_start}..{self.requested_end} "
            f"(实际核到 {self.total_count} 个: {list(self.audited_original_numbers)})",
        ]
        for bin_audit in self.bins:
            lines.append(
                f"  档{bin_audit.index}: 人数={bin_audit.count} "
                f"组内平方差={bin_audit.ss!r} 均值={bin_audit.mean!r} "
                f"首个实际原号={bin_audit.first_original_no}"
            )
        lines.append(
            f"全窗平方差={self.total_ss!r} 各档组内合计={self.within_ss!r} "
            f"解释平方差={self.explained_ss!r}"
        )
        if self.ratio is None:
            lines.append(f"解释比例: 无定义（{self.ratio_status}）-- {self.ratio_reason}")
        elif self.ratio_fraction is not None:
            lines.append(
                f"解释比例={self.ratio} (精确 {self.ratio_fraction[0]}/{self.ratio_fraction[1]})"
            )
        else:
            lines.append(f"解释比例={self.ratio}")
        return "\n".join(lines)

    def __repr__(self) -> str:
        return (
            f"AuditReport(station={self.station_id!r}, interval={self.interval}, "
            f"counts={self.counts}, ratio={self.ratio}, status={self.ratio_status!r})"
        )

    def __str__(self) -> str:
        return self.format_text()


class HandoffExcerpt:
    """
    A frozen handoff (交接摘录) copy of an :class:`AuditReport`.

    The embedded report dictionary is a deep, JSON-safe snapshot taken at save
    time; later corrections and live audits never mutate it.  The fingerprint
    binds the excerpt id, station and payload so tampering can be detected.
    """

    def __init__(
        self,
        excerpt_id: str,
        station_id: str,
        saved_seq: int,
        report_dict: Dict[str, Any],
        fingerprint: str,
        label: Optional[str] = None,
    ) -> None:
        self.excerpt_id = excerpt_id
        self.station_id = str(station_id)
        self.saved_seq = int(saved_seq)
        self.label = label
        self._report_dict = json.loads(json.dumps(report_dict, ensure_ascii=False))
        self.fingerprint = fingerprint

    @property
    def report(self) -> AuditReport:
        """A detached :class:`AuditReport` reconstructed from the frozen snapshot."""
        return AuditReport.from_dict(self._report_dict)

    @property
    def report_dict(self) -> Dict[str, Any]:
        return json.loads(json.dumps(self._report_dict, ensure_ascii=False))

    def _fingerprint_payload(self) -> Dict[str, Any]:
        return {
            "excerpt_id": self.excerpt_id,
            "station_id": self.station_id,
            "saved_seq": self.saved_seq,
            "label": self.label,
            "report": self._report_dict,
        }

    def compute_fingerprint(self) -> str:
        canonical = json.dumps(
            self._fingerprint_payload(), sort_keys=True, ensure_ascii=False, separators=(",", ":")
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def verify(self) -> bool:
        return self.compute_fingerprint() == self.fingerprint

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema": "jenkspy.audit.HandoffExcerpt/v1",
            "excerpt_id": self.excerpt_id,
            "station_id": self.station_id,
            "saved_seq": self.saved_seq,
            "label": self.label,
            "fingerprint": self.fingerprint,
            "report": self._report_dict,
        }

    def to_json(self, indent: Optional[int] = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "HandoffExcerpt":
        excerpt = cls(
            excerpt_id=data["excerpt_id"],
            station_id=data["station_id"],
            saved_seq=data.get("saved_seq", 0),
            report_dict=data["report"],
            fingerprint=data.get("fingerprint", ""),
            label=data.get("label"),
        )
        return excerpt

    @classmethod
    def from_json(cls, text: str) -> "HandoffExcerpt":
        return cls.from_dict(json.loads(text))

    def __repr__(self) -> str:
        return f"HandoffExcerpt(excerpt_id={self.excerpt_id!r}, station={self.station_id!r}, saved_seq={self.saved_seq})"


@dataclass
class CorrectionSubmission:
    """A single-point correction addressed by original number and revision."""

    station_id: str
    original_no: int
    value: Number
    revision: Optional[int] = None
    submission_id: Optional[str] = None

    def key(self) -> Tuple[str, int, int]:
        if self.revision is None:
            raise AuditError("revision is required for an idempotent correction key")
        return (str(self.station_id), int(self.original_no), int(self.revision))


@dataclass
class CorrectionReceipt:
    """Outcome of applying (or recognising a resend of) a correction."""

    station_id: str
    seq: int
    original_no: int
    revision: Optional[int]
    submission_id: Optional[str]
    old_value: float
    new_value: float
    old_bin: int
    new_bin: int
    crossed_bin: bool
    first_before: Tuple[Optional[int], ...]
    first_after: Tuple[Optional[int], ...]
    bins_first_changed: Tuple[int, ...]
    duplicate: bool = False

    @property
    def changed_first_bins(self) -> Tuple[int, ...]:
        return self.bins_first_changed

    def to_dict(self) -> Dict[str, Any]:
        return {
            "station_id": self.station_id,
            "seq": self.seq,
            "original_no": self.original_no,
            "revision": self.revision,
            "submission_id": self.submission_id,
            "old_value": self.old_value,
            "new_value": self.new_value,
            "old_bin": self.old_bin,
            "new_bin": self.new_bin,
            "crossed_bin": self.crossed_bin,
            "first_before": list(self.first_before),
            "first_after": list(self.first_after),
            "bins_first_changed": list(self.bins_first_changed),
            "duplicate": self.duplicate,
        }

    def __repr__(self) -> str:
        kind = "resend-duplicate" if self.duplicate else "applied"
        return (
            f"CorrectionReceipt({kind}, station={self.station_id!r}, seq={self.seq}, "
            f"original_no={self.original_no}, rev={self.revision}, "
            f"bin {self.old_bin}->{self.new_bin}, first_changed={self.bins_first_changed})"
        )


@dataclass
class SubmissionRecord:
    """One entry in a station's global, monotonically increasing submission log."""

    seq: int
    kind: str
    station_id: str
    original_no: Optional[int] = None
    revision: Optional[int] = None
    submission_id: Optional[str] = None
    detail: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "seq": self.seq,
            "kind": self.kind,
            "station_id": self.station_id,
            "original_no": self.original_no,
            "revision": self.revision,
            "submission_id": self.submission_id,
            "detail": self.detail,
        }


class CountedBatch(SequenceABC):
    """
    Sequence wrapper that counts indexed sample reads.

    Pass a :class:`CountedBatch` as the batch to
    :meth:`InspectionDesk.register_station` to record the actually visited
    sample scale of first registration.  The ledger reads positions with explicit
    integer indexing (never a bulk ``list(...)``/``np.asarray``), so every
    ``batch[i]`` access is counted.
    """

    def __init__(self, values: Sequence[Number]) -> None:
        self._values: List[Any] = list(values)
        self.reads = 0
        self.indexes_read: List[int] = []

    def __getitem__(self, index: Any) -> Any:
        self.reads += 1
        if isinstance(index, int):
            self.indexes_read.append(index)
        return self._values[index]

    def __len__(self) -> int:
        return len(self._values)

    def reset_reads(self) -> None:
        self.reads = 0
        self.indexes_read.clear()

    def read_scale(self) -> int:
        return self.reads

    def __repr__(self) -> str:
        return f"CountedBatch(n={len(self._values)}, reads={self.reads})"


class AccessMeter:
    """Records the sample/ tree access scale of each ledger operation."""

    def __init__(self, station_id: str) -> None:
        self.station_id = station_id
        self.events: List[Dict[str, Any]] = []
        self.totals: Dict[str, int] = {
            "registration_samples_read": 0,
            "correction_slot_accesses": 0,
            "resend_duplicates": 0,
            "audit_window_samples_direct": 0,
            "audit_tree_nodes_visited": 0,
            "historical_audit_tree_nodes_visited": 0,
        }

    def record(self, operation: str, **scale: Any) -> Dict[str, Any]:
        event = {"operation": operation, **scale}
        self.events.append(event)
        for key, value in scale.items():
            if isinstance(value, int) and key in self.totals:
                self.totals[key] += value
        if operation == "register":
            self.totals["registration_samples_read"] += int(scale.get("samples", 0))
        elif operation == "correct":
            self.totals["correction_slot_accesses"] += int(scale.get("slot_accesses", 0))
        elif operation == "resend":
            self.totals["resend_duplicates"] += 1
        elif operation == "audit_current":
            self.totals["audit_tree_nodes_visited"] += int(scale.get("tree_nodes_visited", 0))
        elif operation == "audit_historical":
            self.totals["historical_audit_tree_nodes_visited"] += int(
                scale.get("tree_nodes_visited", 0)
            )
        return event

    def summary(self) -> Dict[str, Any]:
        return {"station_id": self.station_id, "totals": dict(self.totals), "events": list(self.events)}


class _Node:
    __slots__ = ("left", "right", "length", "label", "total", "bins", "first")

    def __init__(
        self,
        left: Optional["_Node"],
        right: Optional["_Node"],
        length: int,
        label: Optional[int],
        total: StableMoment,
        bins: Tuple[StableMoment, ...],
        first: Tuple[Optional[int], ...],
    ) -> None:
        self.left = left
        self.right = right
        self.length = length
        self.label = label
        self.total = total
        self.bins = bins
        self.first = first


def _make_leaf(position: int, value: Number, label: int, n_classes: int) -> _Node:
    bins = [StableMoment() for _ in range(n_classes)]
    bins[label] = StableMoment.one(value)
    first: List[Optional[int]] = [None] * n_classes
    first[label] = position
    return _Node(
        left=None,
        right=None,
        length=1,
        label=label,
        total=StableMoment.one(value),
        bins=tuple(bins),
        first=tuple(first),
    )


def _join_nodes(left: _Node, right: _Node, n_classes: int) -> _Node:
    bins = tuple(left.bins[idx].merged(right.bins[idx]) for idx in range(n_classes))
    first: List[Optional[int]] = []
    for idx in range(n_classes):
        left_first = left.first[idx]
        right_first = right.first[idx]
        if left_first is None:
            first.append(right_first)
        elif right_first is None:
            first.append(left_first)
        else:
            first.append(min(left_first, right_first))
    return _Node(
        left=left,
        right=right,
        length=left.length + right.length,
        label=None,
        total=left.total.merged(right.total),
        bins=bins,
        first=tuple(first),
    )


def _build_tree(
    values: Sequence[float], labels: Sequence[int], lo: int, hi: int, n_classes: int
) -> Optional[_Node]:
    if lo > hi:
        return None
    if lo == hi:
        return _make_leaf(lo, values[lo - 1], labels[lo - 1], n_classes)
    mid = (lo + hi) // 2
    left = _build_tree(values, labels, lo, mid, n_classes)
    right = _build_tree(values, labels, mid + 1, hi, n_classes)
    return _join_nodes(left, right, n_classes)


def _persistent_update(
    node: _Node, lo: int, hi: int, position: int, value: Number, label: int, n_classes: int
) -> _Node:
    if lo == hi:
        return _make_leaf(position, value, label, n_classes)
    mid = (lo + hi) // 2
    if position <= mid:
        new_left = _persistent_update(node.left, lo, mid, position, value, label, n_classes)
        return _join_nodes(new_left, node.right, n_classes)
    new_right = _persistent_update(node.right, mid + 1, hi, position, value, label, n_classes)
    return _join_nodes(node.left, new_right, n_classes)


class _Summary:
    """Accumulated range summary (tree nodes or brute-force leaves)."""

    __slots__ = ("bins", "first", "total", "count", "nodes_visited", "canonical_blocks")

    def __init__(self, n_classes: int) -> None:
        self.bins: List[StableMoment] = [StableMoment() for _ in range(n_classes)]
        self.first: List[Optional[int]] = [None] * n_classes
        self.total = StableMoment()
        self.count = 0
        self.nodes_visited = 0
        self.canonical_blocks = 0

    def add_position(self, position: int, value: Number, label: int) -> None:
        self.bins[label].add(value)
        self.total.add(value)
        self.count += 1
        current = self.first[label]
        if current is None or position < current:
            self.first[label] = position

    def absorb_node(self, node: _Node, n_classes: int) -> None:
        for idx in range(n_classes):
            self.bins[idx] = self.bins[idx].merged(node.bins[idx])
            node_first = node.first[idx]
            if node_first is not None:
                current = self.first[idx]
                if current is None or node_first < current:
                    self.first[idx] = node_first
        self.total = self.total.merged(node.total)
        self.count += node.length
        self.canonical_blocks += 1


def _query_tree(
    node: Optional[_Node],
    lo: int,
    hi: int,
    query_lo: int,
    query_hi: int,
    n_classes: int,
    summary: _Summary,
) -> None:
    if node is None or query_hi < lo or hi < query_lo:
        return
    summary.nodes_visited += 1
    if query_lo <= lo and hi <= query_hi:
        summary.absorb_node(node, n_classes)
        return
    mid = (lo + hi) // 2
    _query_tree(node.left, lo, mid, query_lo, query_hi, n_classes, summary)
    _query_tree(node.right, mid + 1, hi, query_lo, query_hi, n_classes, summary)


def _collect_leaves(
    node: Optional[_Node],
    lo: int,
    hi: int,
    query_lo: int,
    query_hi: int,
    sink: List[Tuple[int, int, float]],
) -> None:
    if node is None or query_hi < lo or hi < query_lo:
        return
    if lo == hi:
        if query_lo <= lo <= query_hi and node.label is not None:
            sink.append((lo, node.label, node.total.mean))
        return
    mid = (lo + hi) // 2
    _collect_leaves(node.left, lo, mid, query_lo, query_hi, sink)
    _collect_leaves(node.right, mid + 1, hi, query_lo, query_hi, sink)


def _ratio_parts(total_ss: float, within_ss: float, total_count: int) -> Tuple[
    Optional[float], Optional[Tuple[int, int]], str, Optional[str], float
]:
    if total_count == 0:
        reason = "区间与登记的原采样号范围没有交集，全窗无值，平方差分母为 0，无法定义解释比例。"
        return None, None, RATIO_EMPTY, reason, 0.0
    if total_ss == 0.0:
        reason = "区间内实际读数完全恒定（全窗平方差为 0），解释比例无定义；此处不输出 NaN。"
        return None, None, RATIO_CONSTANT, reason, 0.0
    explained = total_ss - within_ss
    tolerance = 1e-12 * max(1.0, abs(total_ss))
    if explained < 0.0 and explained >= -tolerance:
        explained = 0.0
    if explained < 0.0:
        explained = 0.0
    ratio = explained / total_ss
    if ratio < 0.0:
        ratio = 0.0
    elif ratio > 1.0 and ratio <= 1.0 + 1e-12:
        ratio = 1.0
    fraction: Optional[Tuple[int, int]] = None
    if math.isfinite(total_ss) and math.isfinite(within_ss):
        total_integer = round(total_ss) if total_ss == int(total_ss) else None
        within_integer = round(within_ss) if within_ss == int(within_ss) else None
        if total_integer is not None and within_integer is not None:
            explained_integer = total_integer - within_integer
            if explained_integer >= 0:
                divisor = math.gcd(explained_integer, total_integer) or 1
                fraction = (explained_integer // divisor, total_integer // divisor)
    return ratio, fraction, RATIO_OK, None, explained


def _build_report_from_summary(
    *,
    station_id: str,
    seal: BreakSeal,
    requested_start: int,
    requested_end: int,
    effective_start: Optional[int],
    effective_end: Optional[int],
    mode: str,
    seq: int,
    as_of_seq: Optional[int],
    summary: _Summary,
    access: Dict[str, Any],
    members_by_bin: Optional[List[List[int]]] = None,
    report_id: Optional[str] = None,
) -> AuditReport:
    n_classes = seal.n_classes
    bin_audits: List[BinAudit] = []
    for idx in range(n_classes):
        moment = summary.bins[idx]
        members = None
        if members_by_bin is not None:
            members = tuple(members_by_bin[idx])
        bin_audits.append(
            BinAudit(
                index=idx,
                count=moment.count,
                mean=None if moment.count == 0 else moment.mean,
                ss=moment.m2,
                first_original_no=summary.first[idx],
                original_numbers=members,
            )
        )
    total_ss = summary.total.m2
    within_ss = math.fsum(bin_audit.ss for bin_audit in bin_audits)
    ratio, fraction, status, reason, explained = _ratio_parts(
        total_ss, within_ss, summary.count
    )
    audited_numbers: Tuple[int, ...] = ()
    if effective_start is not None and effective_end is not None:
        audited_numbers = tuple(range(effective_start, effective_end + 1))
    return AuditReport(
        station_id=station_id,
        seal=seal,
        requested_start=requested_start,
        requested_end=requested_end,
        effective_start=effective_start,
        effective_end=effective_end,
        audited_original_numbers=audited_numbers,
        mode=mode,
        seq=seq,
        as_of_seq=as_of_seq,
        bins=bin_audits,
        total_count=summary.count,
        total_ss=total_ss,
        within_ss=within_ss,
        explained_ss=explained,
        ratio=ratio,
        ratio_fraction=fraction,
        ratio_status=status,
        ratio_reason=reason,
        access=access,
        report_id=report_id,
    )


def audit_window(
    seal_or_jnb: Union[BreakSeal, JenksNaturalBreaks],
    values: Sequence[Number],
    start: int = 1,
    end: Optional[int] = None,
    *,
    station_id: str = "window",
) -> AuditReport:
    """
    Brute-force audit of one interval directly from ``values`` (1-based inclusive).

    This is the reference semantics for the inventory calculation and the
    simplest standalone entry point: it assigns every value in the interval with
    the sealed breaks and computes each bin's sum of squared deviations around
    that bin's own actual mean.  The :class:`StationLedger` path provides the
    incremental/sublinear version used for repeated queries and corrections.
    """
    seal = _coerce_seal(seal_or_jnb)
    total_length = len(values)
    requested_start = int(start)
    requested_end = int(total_length if end is None else end)
    effective_start = max(1, requested_start)
    effective_end = min(total_length, requested_end)

    summary = _Summary(seal.n_classes)
    raw_reads = 0
    if effective_start <= effective_end and total_length > 0:
        for position in range(effective_start, effective_end + 1):
            raw_reads += 1
            value = _require_finite(values[position - 1], f"original_no {position}")
            summary.add_position(position, value, seal.label_of(value))
    access = {
        "compute": "direct_scan",
        "window_length": summary.count,
        "raw_sample_reads": raw_reads,
        "tree_nodes_visited": 0,
        "canonical_blocks": 0,
    }
    return _build_report_from_summary(
        station_id=station_id,
        seal=seal,
        requested_start=requested_start,
        requested_end=requested_end,
        effective_start=effective_start if summary.count else None,
        effective_end=effective_end if summary.count else None,
        mode=MODE_DIRECT,
        seq=0,
        as_of_seq=None,
        summary=summary,
        access=access,
    )


# Vocabulary aliases for the standalone window audit.
inspect_window = audit_window
inventory_window = audit_window
evaluate_window = audit_window
audit_interval = audit_window


def _coerce_seal(seal_or_jnb: Union[BreakSeal, JenksNaturalBreaks]) -> BreakSeal:
    if isinstance(seal_or_jnb, BreakSeal):
        return seal_or_jnb
    if isinstance(seal_or_jnb, JenksNaturalBreaks):
        return BreakSeal.from_jnb(seal_or_jnb)
    raise TypeError(
        "expected a BreakSeal or a fitted JenksNaturalBreaks instance, "
        f"got {type(seal_or_jnb).__name__}"
    )


def _resolve_seal_optional(
    seal: Optional[BreakSeal] = None,
    jnb: Optional[JenksNaturalBreaks] = None,
    breaks: Optional[Sequence[Number]] = None,
) -> Optional[BreakSeal]:
    if seal is not None:
        return seal
    if jnb is not None:
        return BreakSeal.from_jnb(jnb)
    if breaks is not None:
        return BreakSeal.from_breaks(breaks)
    return None


def _parse_ledger_arguments(
    first: Any,
    second: Any,
    third: Optional[Sequence[Number]],
    *,
    station_id: Optional[str],
    seal: Optional[BreakSeal],
    jnb: Optional[JenksNaturalBreaks],
) -> Tuple[str, BreakSeal, Sequence[Number]]:
    """
    Accept several natural construction forms:

    * ``StationLedger(station_id, seal, values)`` (canonical);
    * ``StationLedger(seal_or_jnb, values)`` (station id defaults to ``"station"``);
    * ``StationLedger(station_id, values, seal=...)`` / ``jnb=...`` keyword form.
    """
    keyword_seal = _resolve_seal_optional(seal=seal, jnb=jnb)

    if third is not None:
        sid = str(station_id if station_id is not None else first)
        batch_values = third
        resolved_seal = keyword_seal
        if resolved_seal is None and isinstance(second, (BreakSeal, JenksNaturalBreaks)):
            resolved_seal = _coerce_seal(second)
        if resolved_seal is None:
            resolved_seal = _coerce_seal(second)
    elif isinstance(first, (BreakSeal, JenksNaturalBreaks)):
        resolved_seal = keyword_seal or _coerce_seal(first)
        batch_values = second
        sid = str(station_id or "station")
    else:
        sid = str(station_id if station_id is not None else (first if first is not None else "station"))
        batch_values = second
        resolved_seal = keyword_seal
        if resolved_seal is None and isinstance(second, (BreakSeal, JenksNaturalBreaks)):
            resolved_seal = _coerce_seal(second)
        if resolved_seal is None:
            raise TypeError(
                "a sealed break set is required (BreakSeal or fitted JenksNaturalBreaks); "
                "the ledger never retrains breaks"
            )
    if batch_values is None:
        raise TypeError("a batch sequence of readings is required")
    return sid, resolved_seal, batch_values


def _resolve_interval_bounds(
    start: Optional[int],
    end: Optional[int],
    interval: Optional[Sequence[int]],
    window: Optional[Sequence[int]],
) -> Tuple[int, int]:
    bounds = interval if interval is not None else window
    if bounds is not None:
        if len(bounds) != 2:
            raise ValueError("interval/window must be a (start, end) pair of 1-based numbers")
        return int(bounds[0]), int(bounds[1])
    if start is None or end is None:
        raise TypeError("audit requires (start, end) or an interval=(start, end) argument")
    return int(start), int(end)


class StationLedger:
    """
    One station's registered batch, sealed bins, current state and revision
    history.  Original sample numbers are 1-based and restart at 1 for every
    station; each station keeps its own globally increasing submission sequence.
    """

    def __init__(
        self,
        station_id_or_seal: Any = None,
        seal_or_values: Any = None,
        values: Optional[Sequence[Number]] = None,
        *,
        station_id: Optional[str] = None,
        seal: Optional[BreakSeal] = None,
        jnb: Optional[JenksNaturalBreaks] = None,
    ) -> None:
        sid, resolved_seal, batch_values = _parse_ledger_arguments(
            station_id_or_seal, seal_or_values, values,
            station_id=station_id, seal=seal, jnb=jnb,
        )
        seal = resolved_seal
        self.station_id = sid
        self.seal = seal
        self.n_classes = seal.n_classes
        self.access = AccessMeter(self.station_id)

        stored_values: List[float] = []
        if hasattr(batch_values, "__len__") and hasattr(batch_values, "__getitem__"):
            for index in range(len(batch_values)):
                stored_values.append(_require_finite(batch_values[index], f"original_no {index + 1}"))
        else:
            for index, raw in enumerate(batch_values, start=1):
                stored_values.append(_require_finite(raw, f"original_no {index}"))
        self.values: List[float] = stored_values
        self.n = len(self.values)
        self.labels: List[int] = [seal.label_of(value) for value in self.values]

        self._root: Optional[_Node] = (
            _build_tree(self.values, self.labels, 1, self.n, self.n_classes)
            if self.n > 0
            else None
        )
        self._roots: Dict[int, Optional[_Node]] = {1: self._root}
        self.seq = 1
        self.submissions: List[SubmissionRecord] = [
            SubmissionRecord(
                seq=1,
                kind="register",
                station_id=self.station_id,
                detail={
                    "n_samples": self.n,
                    "seal_id": seal.seal_id,
                    "signature": seal.signature,
                },
            )
        ]
        self.point_revision: Dict[int, Tuple[int, float, int]] = {}
        self._revision_receipts: Dict[Tuple[int, int], CorrectionReceipt] = {}
        self.access.record("register", samples=self.n, raw_sample_reads=self.n)

    # ------------------------------------------------------------------ queries
    def audit(
        self,
        start: Optional[int] = None,
        end: Optional[int] = None,
        *,
        interval: Optional[Sequence[int]] = None,
        window: Optional[Sequence[int]] = None,
        as_of_seq: Optional[int] = None,
        include_members: bool = False,
    ) -> AuditReport:
        requested_start, requested_end = _resolve_interval_bounds(
            start, end, interval, window
        )
        if as_of_seq is None:
            seq = self.seq
            root = self._root
            mode = MODE_CURRENT
            history_seq: Optional[int] = None
            operation = "audit_current"
        else:
            history_seq = int(as_of_seq)
            if history_seq not in self._roots:
                raise UnknownSequence(
                    f"station {self.station_id!r} has no submission sequence "
                    f"{history_seq}; available: {sorted(self._roots)}"
                )
            seq = history_seq
            root = self._roots[history_seq]
            mode = MODE_HISTORICAL
            operation = "audit_historical"

        effective_start = max(1, requested_start)
        effective_end = min(self.n, requested_end)
        has_window = self.n > 0 and effective_start <= effective_end

        summary = _Summary(self.n_classes)
        members_by_bin: Optional[List[List[int]]] = (
            [[] for _ in range(self.n_classes)] if include_members and has_window else None
        )
        if has_window and root is not None:
            _query_tree(
                root, 1, self.n, effective_start, effective_end, self.n_classes, summary
            )
            if members_by_bin is not None:
                leaves: List[Tuple[int, int, float]] = []
                _collect_leaves(
                    root, 1, self.n, effective_start, effective_end, leaves
                )
                for position, label, _value in leaves:
                    members_by_bin[label].append(position)
                for bucket in members_by_bin:
                    bucket.sort()

        access = {
            "compute": "persistent_segment_tree",
            "window_length": summary.count,
            "raw_sample_reads": 0,
            "tree_nodes_visited": summary.nodes_visited,
            "canonical_blocks": summary.canonical_blocks,
            "access_scale": summary.nodes_visited,
        }
        self.access.record(
            operation,
            window_length=summary.count,
            tree_nodes_visited=summary.nodes_visited,
            canonical_blocks=summary.canonical_blocks,
            raw_sample_reads=0,
        )
        return _build_report_from_summary(
            station_id=self.station_id,
            seal=self.seal,
            requested_start=requested_start,
            requested_end=requested_end,
            effective_start=effective_start if has_window else None,
            effective_end=effective_end if has_window else None,
            mode=mode,
            seq=seq,
            as_of_seq=history_seq,
            summary=summary,
            access=access,
            members_by_bin=members_by_bin,
        )

    def history(self) -> List[SubmissionRecord]:
        return list(self.submissions)

    def available_sequences(self) -> Tuple[int, ...]:
        return tuple(sorted(self._roots))

    def state_root(self, seq: Optional[int] = None) -> Optional[_Node]:
        if seq is None:
            return self._root
        return self._roots.get(int(seq))

    # -------------------------------------------------------------- corrections
    def correct(
        self,
        original_no: int,
        value: Number,
        revision: Optional[int] = None,
        *,
        submission_id: Optional[str] = None,
    ) -> CorrectionReceipt:
        """Apply a single-point correction (idempotent on same no+revision+value)."""
        original_no = int(original_no)
        if not 1 <= original_no <= self.n:
            raise IndexError(
                f"original_no {original_no} is outside station {self.station_id!r} "
                f"registered range 1..{self.n}"
            )
        new_value = _require_finite(value, f"correction at original_no {original_no}")
        if revision is None:
            previous = self.point_revision.get(original_no)
            revision = (previous[0] + 1) if previous is not None else 1
        revision = int(revision)

        dedup_key = (original_no, revision)
        existing = self._revision_receipts.get(dedup_key)
        if existing is not None:
            if existing.new_value != new_value:
                raise RevisionConflict(
                    f"station {self.station_id!r} original_no {original_no} revision "
                    f"{revision} already submitted with value {existing.new_value!r}, "
                    f"got {new_value!r}"
                )
            self.access.record("resend", original_no=original_no, revision=revision)
            return CorrectionReceipt(
                station_id=self.station_id,
                seq=existing.seq,
                original_no=original_no,
                revision=revision,
                submission_id=submission_id or existing.submission_id,
                old_value=existing.old_value,
                new_value=existing.new_value,
                old_bin=existing.old_bin,
                new_bin=existing.new_bin,
                crossed_bin=existing.crossed_bin,
                first_before=existing.first_before,
                first_after=existing.first_after,
                bins_first_changed=existing.bins_first_changed,
                duplicate=True,
            )

        previous_revision = self.point_revision.get(original_no)
        if previous_revision is not None and revision <= previous_revision[0]:
            raise StaleRevision(
                f"station {self.station_id!r} original_no {original_no} has revision "
                f"{previous_revision[0]}; revision {revision} is not increasing"
            )

        old_value = self.values[original_no - 1]
        old_bin = self.labels[original_no - 1]
        new_bin = self.seal.label_of(new_value)
        first_before = self._root.first if self._root is not None else tuple(
            [None] * self.n_classes
        )

        if self.n > 0 and self._root is not None:
            new_root = _persistent_update(
                self._root, 1, self.n, original_no, new_value, new_bin, self.n_classes
            )
        else:
            new_root = _make_leaf(original_no, new_value, new_bin, self.n_classes)

        self.seq += 1
        self._roots[self.seq] = new_root
        self._root = new_root
        self.values[original_no - 1] = new_value
        self.labels[original_no - 1] = new_bin

        first_after = new_root.first
        bins_first_changed = tuple(
            idx
            for idx in range(self.n_classes)
            if first_before[idx] != first_after[idx]
        )

        receipt = CorrectionReceipt(
            station_id=self.station_id,
            seq=self.seq,
            original_no=original_no,
            revision=revision,
            submission_id=submission_id,
            old_value=old_value,
            new_value=new_value,
            old_bin=old_bin,
            new_bin=new_bin,
            crossed_bin=old_bin != new_bin,
            first_before=first_before,
            first_after=first_after,
            bins_first_changed=bins_first_changed,
            duplicate=False,
        )
        self._revision_receipts[dedup_key] = receipt
        self.point_revision[original_no] = (revision, new_value, self.seq)
        self.submissions.append(
            SubmissionRecord(
                seq=self.seq,
                kind="correction",
                station_id=self.station_id,
                original_no=original_no,
                revision=revision,
                submission_id=submission_id,
                detail=receipt.to_dict(),
            )
        )
        self.access.record(
            "correct",
            original_no=original_no,
            revision=revision,
            slot_accesses=1,
            tree_path_nodes=max(1, self._tree_depth()),
        )
        return receipt

    def submit(self, submission: CorrectionSubmission) -> CorrectionReceipt:
        return self.correct(
            submission.original_no,
            submission.value,
            revision=submission.revision,
            submission_id=submission.submission_id,
        )

    def _tree_depth(self) -> int:
        depth = 0
        node = self._root
        while node is not None and node.left is not None:
            depth += 1
            node = node.left
        return depth + 1

    def access_summary(self) -> Dict[str, Any]:
        return self.access.summary()


class InspectionDesk:
    """
    The inspection desk (验货台): registers stations against a sealed break set,
    serves interval audits, accepts corrections and stores frozen handoff
    excerpts.  All station state is keyed by ``station_id`` so adjacent stations
    whose original numbers both start at 1 never share corrections or bins.
    """

    def __init__(
        self,
        seal: Optional[Union[BreakSeal, JenksNaturalBreaks]] = None,
        *,
        jnb: Optional[JenksNaturalBreaks] = None,
    ) -> None:
        self.stations: Dict[str, StationLedger] = {}
        self.seals: Dict[str, BreakSeal] = {}
        self.excerpts: Dict[str, HandoffExcerpt] = {}
        self._excerpt_counter = 0
        self._submission_ids: Dict[str, CorrectionReceipt] = {}
        self.default_seal: Optional[BreakSeal] = None
        if seal is not None or jnb is not None:
            self.default_seal = _coerce_seal(seal or jnb)
            self.add_seal(self.default_seal)

    def add_seal(self, seal: BreakSeal) -> BreakSeal:
        self.seals[seal.seal_id] = seal
        return seal

    @staticmethod
    def resolve_seal(
        seal: Optional[BreakSeal] = None,
        jnb: Optional[JenksNaturalBreaks] = None,
        breaks: Optional[Sequence[Number]] = None,
    ) -> BreakSeal:
        resolved = _resolve_seal_optional(seal=seal, jnb=jnb, breaks=breaks)
        if resolved is not None:
            return resolved
        raise TypeError(
            "a sealed break set is required: pass a BreakSeal, a fitted "
            "JenksNaturalBreaks (after fit on training data), or the break list; "
            "the inspection ledger never retrains breaks on later batches"
        )

    def register_station(
        self,
        station_id: str,
        values: Sequence[Number],
        *,
        seal: Optional[BreakSeal] = None,
        jnb: Optional[JenksNaturalBreaks] = None,
        breaks: Optional[Sequence[Number]] = None,
    ) -> StationLedger:
        station_key = str(station_id)
        if station_key in self.stations:
            raise StationAlreadyRegistered(
                f"station {station_key!r} is already registered; each station is "
                "registered once and corrected afterwards"
            )
        try:
            resolved_seal = self.resolve_seal(seal=seal, jnb=jnb, breaks=breaks)
        except TypeError:
            if self.default_seal is None:
                raise
            resolved_seal = self.default_seal
        self.seals.setdefault(resolved_seal.seal_id, resolved_seal)
        ledger = StationLedger(station_key, resolved_seal, values)
        self.stations[station_key] = ledger
        return ledger

    def register(self, station_id: str, values: Sequence[Number], **kwargs: Any) -> StationLedger:
        """Alias for :meth:`register_station`."""
        return self.register_station(station_id, values, **kwargs)

    def get_station(self, station_id: str) -> StationLedger:
        station_key = str(station_id)
        try:
            return self.stations[station_key]
        except KeyError:
            raise StationNotFound(f"no station registered with id {station_key!r}") from None

    def get_seal(self, seal_id: str) -> BreakSeal:
        return self.seals[str(seal_id)]

    def audit(
        self,
        station_id: str,
        start: Optional[int] = None,
        end: Optional[int] = None,
        *,
        interval: Optional[Sequence[int]] = None,
        window: Optional[Sequence[int]] = None,
        as_of_seq: Optional[int] = None,
        include_members: bool = False,
    ) -> AuditReport:
        return self.get_station(station_id).audit(
            start, end,
            interval=interval,
            window=window,
            as_of_seq=as_of_seq,
            include_members=include_members,
        )

    def inspect(self, station_id: str, *args: Any, **kwargs: Any) -> AuditReport:
        """Alias for :meth:`audit`."""
        return self.audit(station_id, *args, **kwargs)

    def check(self, station_id: str, *args: Any, **kwargs: Any) -> AuditReport:
        """Alias for :meth:`audit`."""
        return self.audit(station_id, *args, **kwargs)

    def inventory(self, station_id: str, *args: Any, **kwargs: Any) -> AuditReport:
        """Alias for :meth:`audit`."""
        return self.audit(station_id, *args, **kwargs)

    def correct(
        self,
        station_id: str,
        original_no: int,
        value: Number,
        revision: Optional[int] = None,
        *,
        submission_id: Optional[str] = None,
    ) -> CorrectionReceipt:
        station = self.get_station(station_id)
        if submission_id is not None and submission_id in self._submission_ids:
            original = self._submission_ids[submission_id]
            if (
                original.station_id == str(station_id)
                and original.original_no == int(original_no)
                and original.new_value == float(value)
            ):
                return CorrectionReceipt(
                    station_id=original.station_id,
                    seq=original.seq,
                    original_no=original.original_no,
                    revision=original.revision,
                    submission_id=submission_id,
                    old_value=original.old_value,
                    new_value=original.new_value,
                    old_bin=original.old_bin,
                    new_bin=original.new_bin,
                    crossed_bin=original.crossed_bin,
                    first_before=original.first_before,
                    first_after=original.first_after,
                    bins_first_changed=original.bins_first_changed,
                    duplicate=True,
                )
        receipt = station.correct(
            original_no, value, revision=revision, submission_id=submission_id
        )
        if submission_id is not None and not receipt.duplicate:
            self._submission_ids[submission_id] = receipt
        return receipt

    def submit(self, submission: CorrectionSubmission) -> CorrectionReceipt:
        return self.correct(
            submission.station_id,
            submission.original_no,
            submission.value,
            revision=submission.revision,
            submission_id=submission.submission_id,
        )

    def save_handoff(
        self,
        station_id: str,
        start: int,
        end: int,
        *,
        as_of_seq: Optional[int] = None,
        label: Optional[str] = None,
        include_members: bool = False,
    ) -> HandoffExcerpt:
        report = self.audit(
            station_id,
            start,
            end,
            as_of_seq=as_of_seq,
            include_members=include_members,
        )
        self._excerpt_counter += 1
        excerpt_id = f"HX-{str(station_id)}-{self._excerpt_counter:04d}"
        excerpt = HandoffExcerpt(
            excerpt_id=excerpt_id,
            station_id=str(station_id),
            saved_seq=report.seq,
            report_dict=report.to_dict(),
            fingerprint="",
            label=label,
        )
        excerpt.fingerprint = excerpt.compute_fingerprint()
        self.excerpts[excerpt_id] = excerpt
        return excerpt

    def get_handoff(self, excerpt_id: str) -> HandoffExcerpt:
        try:
            return self.excerpts[str(excerpt_id)]
        except KeyError:
            raise AuditError(f"no handoff excerpt with id {excerpt_id!r}") from None

    def list_handoffs(self) -> Tuple[HandoffExcerpt, ...]:
        return tuple(self.excerpts.values())

    def station_history(self, station_id: str) -> List[SubmissionRecord]:
        return self.get_station(station_id).history()

    def access_report(self) -> Dict[str, Any]:
        return {
            station_id: station.access_summary()
            for station_id, station in self.stations.items()
        }


# Convenience functional facade mirroring the story's "验货台" vocabulary.
InspectionDeskAlias = InspectionDesk
AuditDesk = InspectionDesk
InventoryDesk = InspectionDesk
CountingDesk = InspectionDesk
JenksAuditDesk = InspectionDesk
CounterInspection = InspectionDesk
JenksInventory = InspectionDesk
AcceptanceDesk = InspectionDesk
CheckpointDesk = InspectionDesk
InspectionLedger = StationLedger
AuditLedger = StationLedger
CounterLedger = StationLedger
BreakAuditLedger = StationLedger
AuditResult = AuditReport
WindowAudit = AuditReport
BinResult = BinAudit
HandoffRecord = HandoffExcerpt
HandoverExcerpt = HandoffExcerpt

# Chinese vocabulary aliases (Python identifiers may be Unicode).
验货台 = InspectionDesk
盘点台 = InspectionDesk
签章 = BreakSeal
交接摘录 = HandoffExcerpt
盘点窗口 = audit_window


__all__ = [
    "StableMoment",
    "BreakSeal",
    "BreaksSignature",
    "SealedBreaks",
    "BreakSignature",
    "Seal",
    "BinAudit",
    "BinResult",
    "AuditReport",
    "AuditResult",
    "WindowAudit",
    "HandoffExcerpt",
    "HandoffRecord",
    "HandoverExcerpt",
    "CorrectionSubmission",
    "CorrectionReceipt",
    "SubmissionRecord",
    "CountedBatch",
    "AccessMeter",
    "StationLedger",
    "InspectionLedger",
    "AuditLedger",
    "CounterLedger",
    "BreakAuditLedger",
    "InspectionDesk",
    "AuditDesk",
    "InventoryDesk",
    "CountingDesk",
    "JenksAuditDesk",
    "CounterInspection",
    "JenksInventory",
    "AcceptanceDesk",
    "CheckpointDesk",
    "audit_window",
    "inspect_window",
    "inventory_window",
    "evaluate_window",
    "audit_interval",
    "stable_sum_squared_deviations",
    "AuditError",
    "StationNotFound",
    "StationAlreadyRegistered",
    "RevisionConflict",
    "StaleRevision",
    "UnknownSequence",
    "RATIO_OK",
    "RATIO_EMPTY",
    "RATIO_CONSTANT",
    "MODE_CURRENT",
    "MODE_HISTORICAL",
    "MODE_DIRECT",
    "验货台",
    "盘点台",
    "签章",
    "交接摘录",
    "盘点窗口",
]
