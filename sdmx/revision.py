"""Stage-revision intake ledger for an SDMX publication library.

This module implements the receiving side of the staged SDMX revision workflow
described by the GSB1109-PERSONAL-60128 handover:

* A :class:`Handover` (交接单) carries the SDMX ``DataSet.action`` (one of
  :data:`~sdmx.model.common.ActionType` members ``append`` / ``replace`` /
  ``delete`` / ``information``), the **structure version** (结构版本), the
  official **issue number** (正式签发号 / 发布号) that determines replay order,
  and the **complete dimension scope** (允许作用的完整维度范围) the sheet is
  permitted to act on.
* ``append`` only adds observations whose *complete* key (series key plus
  observation-level dimensions, see :attr:`sdmx.model.common.BaseObservation.key`)
  is not already effective.  A conflict with an effective key rejects the whole
  sheet atomically — nothing from it is booked.
* ``replace`` overwrites the permitted scope with the observations re-received in
  the sheet.  Keys that were effective inside the scope but are omitted by the new
  sheet are recorded as explicit :class:`Withdrawal` records with a reason.
* ``delete`` withdraws either the complete keys listed on the sheet or every key
  matched by an explicitly selected series range (an empty payload plus a scope
  expresses a range deletion).
* ``information`` sheets are kept in a separate review area (审校区) and never
  change published values or version replay.
* Accepted sheets are immutable receipts.  Every version is reconstructed by
  replaying the published receipts in **issue-number order** (not arrival
  order), so a late-arriving sheet carrying an older issue number is placed at
  its canonical position and can never resurrect a key withdrawn by a later
  issue's ``replace``/``delete``.
* Identity always uses the full dimension tuple.  A report that hides a dimension
  (for example a page showing only ``TIME``) therefore keeps distinct records
  that display identically, each with its full key and series provenance.

All stored and reconstructed observations are ordinary
:class:`sdmx.model.v21.Observation` instances inside
:class:`sdmx.model.v21.DataSet` objects, so every version and withdrawal can be
re-inspected with the original SDMX model (and converted with
:func:`sdmx.to_pandas` or serialized with :func:`sdmx.to_xml`).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any

from sdmx.model import v21
from sdmx.model.common import (
    ActionType,
    BaseDataSet,
    BaseObservation,
    Key,
    SeriesKey,
)

__all__ = [
    "BatchNotReady",
    "BatchState",
    "CanonicalKey",
    "Handover",
    "IssueOrder",
    "ProjectedView",
    "PublicationLibrary",
    "Provenance",
    "Rejection",
    "RejectionReason",
    "Receipt",
    "ReviewArea",
    "RevisionError",
    "RevisionLedger",
    "Scope",
    "SegmentPoint",
    "SegmentView",
    "SheetRejected",
    "Version",
    "ViewRow",
    "Withdrawal",
    "WithdrawalReason",
    "build_dataset",
    "build_observation",
    "canonical_key",
    "format_key",
    "make_series_key",
    "render_audit_report",
]

#: A canonical, hashable full key: sorted ``(dimension id, normalized value)``
#: pairs covering both the series key and the observation dimensions.
CanonicalKey = tuple[tuple[str, str], ...]


# ---------------------------------------------------------------------------
# Key identity helpers
# ---------------------------------------------------------------------------


def _canonical_value(value: Any) -> str:
    """Normalize a dimension value (code, number, string) to a stable string."""
    if value is None:
        return ""
    code_id = getattr(value, "id", None)
    if code_id is not None and not isinstance(value, (str, int, float, bool)):
        return str(code_id)
    return str(value)


def canonical_key(key: Key | BaseObservation | Mapping[str, Any]) -> CanonicalKey:
    """Return the canonical full-key tuple for a :class:`Key`, observation or mapping.

    For an observation the complete key is ``observation.key``, i.e. the series
    key combined with the observation-level dimension key.
    """
    if isinstance(key, BaseObservation):
        return canonical_key(key.key)
    if isinstance(key, Mapping):
        return tuple(
            sorted((str(name), _canonical_value(value)) for name, value in key.items())
        )
    pairs = [
        (str(key_value.id), _canonical_value(key_value.value))
        for key_value in key.values.values()
    ]
    return tuple(sorted(pairs))


def format_key(key: CanonicalKey | Key | Mapping[str, Any]) -> str:
    """Render a full key as ``SERIES=N, TIME=2`` for audit output."""
    if not isinstance(key, tuple):
        key = canonical_key(key)
    return ", ".join(f"{name}={value}" for name, value in key)


def make_series_key(series: Mapping[str, Any] | None = None) -> SeriesKey:
    """Build a :class:`~sdmx.model.common.SeriesKey` from dimension values."""
    result = SeriesKey()
    for name, value in (series or {}).items():
        result[str(name)] = value
    return result


def build_observation(
    value: Any,
    series: Mapping[str, Any] | None = None,
    dimension: Mapping[str, Any] | None = None,
) -> v21.Observation:
    """Build an SDMX observation with its series key and observation dimensions.

    The series key and the observation-level dimension key are kept separate on
    the model object; :attr:`~sdmx.model.common.BaseObservation.key` combines
    them into the complete identity used by the ledger.
    """
    series_key = make_series_key(series)
    dimension_key = Key(
        **{str(name): value for name, value in (dimension or {}).items()}
    )
    return v21.Observation(series_key=series_key, dimension=dimension_key, value=value)


def build_dataset(
    observations: Iterable[BaseObservation],
    action: ActionType | str | None = None,
    structured_by: Any | None = None,
) -> v21.DataSet:
    """Build a :class:`~sdmx.model.v21.DataSet` containing ``observations``."""
    dataset = v21.DataSet(
        action=ActionType[action] if isinstance(action, str) else action,
        structured_by=structured_by,
    )
    dataset.add_obs(list(observations))
    return dataset


# ---------------------------------------------------------------------------
# Issue numbers and ordering
# ---------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"\d+|[^\d]+")


def natural_sort_key(value: Any) -> tuple[tuple[int, Any], ...]:
    """Ordering key that compares numbers numerically and text case-insensitively.

    ``"R-2"`` sorts before ``"R-10"`` and integer ``2`` sorts like the numeric
    token ``2`` in ``"2026-02-01"``.
    """
    text = _canonical_value(value)
    tokens: list[tuple[int, Any]] = []
    for token in _TOKEN_RE.findall(text):
        if token.isdigit():
            tokens.append((0, int(token)))
        else:
            tokens.append((1, token.casefold()))
    return tuple(tokens)


@dataclass(frozen=True)
class IssueOrder:
    """An official issue number (正式签发号) normalized for total ordering."""

    value: Any
    sort_key: tuple[tuple[int, Any], ...] = field(compare=False)
    label: str = ""

    @classmethod
    def coerce(cls, value: Any) -> IssueOrder | None:
        if value is None or isinstance(value, IssueOrder):
            return value
        return cls(
            value=value, sort_key=natural_sort_key(value), label=_canonical_value(value)
        )

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, IssueOrder):
            return NotImplemented
        return self.sort_key < other.sort_key

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, IssueOrder):
            return NotImplemented
        return self.sort_key == other.sort_key

    def __le__(self, other: object) -> bool:
        return self == other or self < other

    def __gt__(self, other: object) -> bool:
        return not self <= other

    def __ge__(self, other: object) -> bool:
        return not self < other


# ---------------------------------------------------------------------------
# Scope (允许作用的完整维度范围)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ScopeRule:
    """One conjunctive dimension constraint inside a :class:`Scope`.

    A constraint maps a dimension id to either a frozen set of allowed
    canonical values or ``None`` meaning the dimension is unrestricted.  A
    rule matches a full key when every constrained dimension is present with an
    allowed value.
    """

    constraints: tuple[tuple[str, frozenset[str] | None], ...]
    label: str = ""

    def matches(self, key: CanonicalKey) -> bool:
        values = dict(key)
        for dimension, allowed in self.constraints:
            if dimension not in values:
                return False
            if allowed is not None and values[dimension] not in allowed:
                return False
        return True

    def describe(self) -> str:
        parts = []
        for dimension, allowed in self.constraints:
            if allowed is None:
                parts.append(f"{dimension}=*")
            else:
                parts.append(f"{dimension}∈{{{', '.join(sorted(allowed))}}}")
        return " & ".join(parts) if parts else "ALL DIMENSIONS"


@dataclass(frozen=True)
class Scope:
    """The complete dimension range a handover is allowed to act on.

    A scope is a union of :class:`ScopeRule` alternatives.  Typical forms:

    * :meth:`everything` — the whole dataflow;
    * :meth:`exact` — one or more enumerated complete keys;
    * :meth:`series` — explicitly selected series ranges (series dimensions
      fixed, observation dimensions unrestricted);
    * :meth:`patterns` — arbitrary dimension-value conjunctions, e.g.
      ``Scope.patterns({"SERIES": ["N", "S"], "TIME": ["1", "2"]})``.
    """

    rules: tuple[ScopeRule, ...] = ()
    description: str = ""

    def contains(
        self, key: CanonicalKey | Key | BaseObservation | Mapping[str, Any]
    ) -> bool:
        canonical = key if isinstance(key, tuple) else canonical_key(key)
        return any(rule.matches(canonical) for rule in self.rules)

    def covers(self, observation: BaseObservation) -> bool:
        return self.contains(canonical_key(observation))

    def describe(self) -> str:
        if self.description:
            return self.description
        return " OR ".join(rule.describe() for rule in self.rules) or "EMPTY SCOPE"

    @classmethod
    def everything(cls, description: str = "全部维度范围") -> Scope:
        return cls(rules=(ScopeRule(()),), description=description)

    @staticmethod
    def _constraint_value(value: Any) -> frozenset[str] | None:
        if value is None:
            return None
        if isinstance(value, str):
            return frozenset({_canonical_value(value)})
        if isinstance(value, Mapping):
            return frozenset({_canonical_value(value.get("id", value))})
        try:
            return frozenset(_canonical_value(item) for item in value)
        except TypeError:
            return frozenset({_canonical_value(value)})

    @classmethod
    def patterns(
        cls,
        *patterns: Mapping[str, Any],
        description: str = "",
    ) -> Scope:
        """Build a scope from one or more dimension-value mappings (OR of rules)."""
        rules = []
        for pattern in patterns:
            constraints = tuple(
                sorted(
                    (str(name), cls._constraint_value(allowed))
                    for name, allowed in pattern.items()
                )
            )
            rules.append(ScopeRule(constraints=constraints))
        return cls(rules=tuple(rules), description=description)

    @classmethod
    def exact(cls, keys: Iterable[Key | BaseObservation | Mapping[str, Any]]) -> Scope:
        """Scope containing exactly the enumerated complete keys."""
        rules = []
        for key in keys:
            canonical = canonical_key(key)
            constraints = tuple(
                (name, frozenset({value})) for name, value in sorted(canonical)
            )
            rules.append(
                ScopeRule(constraints=constraints, label=format_key(canonical))
            )
        return cls(rules=tuple(rules), description="完整键枚举范围")

    @classmethod
    def series(cls, series_keys: Iterable[Key | Mapping[str, Any]]) -> Scope:
        """Scope selecting series ranges by series-level keys.

        Observation-level dimensions (for example ``TIME``) are left
        unrestricted, so a ``SeriesKey(SERIES="N")`` selects every observation
        of the North series across all dates.
        """
        rules = []
        for series_key in series_keys:
            canonical = canonical_key(series_key)
            constraints = tuple(
                (name, frozenset({value})) for name, value in sorted(canonical)
            )
            rules.append(
                ScopeRule(
                    constraints=constraints, label=f"series {format_key(canonical)}"
                )
            )
        return cls(rules=tuple(rules), description="明确选定的系列范围")

    def union(self, other: Scope) -> Scope:
        return Scope(rules=self.rules + other.rules)


# ---------------------------------------------------------------------------
# Withdrawals and rejections
# ---------------------------------------------------------------------------


class WithdrawalReason(str, Enum):
    """Why an effective observation was withdrawn."""

    REPLACE_OMITTED = "replace_scope_omitted"
    DELETE_COMPLETE_KEY = "delete_complete_key"
    DELETE_SERIES_RANGE = "delete_series_range"

    @property
    def chinese(self) -> str:
        return {
            WithdrawalReason.REPLACE_OMITTED: "replace 整单覆盖许可范围时，该在范围键本次被省略，按撤回处理",
            WithdrawalReason.DELETE_COMPLETE_KEY: "delete 单上列明的完整键撤回",
            WithdrawalReason.DELETE_SERIES_RANGE: "delete 按明确选定的系列范围撤回",
        }[self]


class RejectionReason(str, Enum):
    """Machine-readable reason a whole handover was not booked."""

    UNKNOWN_ACTION = "unknown_action"
    MISSING_ACTION = "missing_action"
    MISSING_ISSUE_NO = "missing_issue_no"
    EMPTY_DATASET = "empty_dataset"
    MISSING_KEY = "missing_complete_key"
    DUPLICATE_KEY_IN_SHEET = "duplicate_key_in_sheet"
    SCOPE_VIOLATION = "scope_violation"
    APPEND_KEY_CONFLICT = "append_key_conflict"
    DUPLICATE_SHEET_ID = "duplicate_sheet_id"


REJECTION_TEXT = {
    RejectionReason.UNKNOWN_ACTION: "无法识别的 DataSet.action",
    RejectionReason.MISSING_ACTION: "交接单缺少 DataSet.action",
    RejectionReason.MISSING_ISSUE_NO: "非 information 交接单必须写明正式签发号",
    RejectionReason.EMPTY_DATASET: "交接单不含任何观测（delete 系列范围单除外）",
    RejectionReason.MISSING_KEY: "存在无法组成完整键的观测（系列键与观察维度均缺失）",
    RejectionReason.DUPLICATE_KEY_IN_SHEET: "同一张单内存在重复完整键",
    RejectionReason.SCOPE_VIOLATION: "许可作用范围外混入了内容，整张单不入账",
    RejectionReason.APPEND_KEY_CONFLICT: "append 与当前生效完整键冲突，整张单退回",
    RejectionReason.DUPLICATE_SHEET_ID: "交接单号已存在，拒绝重复收件",
}


@dataclass(frozen=True)
class Withdrawal:
    """An explicit withdrawal record for one complete key."""

    wid: str
    key: CanonicalKey
    key_text: str
    reason: WithdrawalReason
    detail: str
    receipt_id: str
    issue_label: str | None
    arrival_seq: int
    previous_value: Any = None
    previous_receipt_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "wid": self.wid,
            "key": dict(self.key),
            "key_text": self.key_text,
            "reason": self.reason.value,
            "reason_chinese": self.reason.chinese,
            "detail": self.detail,
            "source_sheet": self.receipt_id,
            "issue_no": self.issue_label,
            "arrival_seq": self.arrival_seq,
            "previous_value": self.previous_value,
            "previous_sheet": self.previous_receipt_id,
        }


@dataclass
class Rejection:
    """Record of a handover rejected atomically (never booked)."""

    sheet_id: str | None
    action: str | None
    issue_no: Any
    reason: RejectionReason
    message: str
    offending: list[dict[str, Any]] = field(default_factory=list)
    arrived_at: datetime = field(default_factory=datetime.now)
    handover: Handover | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "sheet_id": self.sheet_id,
            "action": self.action,
            "issue_no": self.issue_no,
            "reason": self.reason.value,
            "message": self.message,
            "offending": self.offending,
            "arrived_at": self.arrived_at.isoformat(),
        }


class RevisionError(Exception):
    """Base class for revision ledger errors."""


class SheetRejected(RevisionError):
    """Raised when a handover fails intake validation; the sheet is not booked."""

    def __init__(self, rejection: Rejection):
        self.rejection = rejection
        super().__init__(f"[{rejection.reason.value}] {rejection.message}")


class BatchNotReady(RevisionError):
    """Raised when a correction batch cannot be released because sheets are missing."""


# ---------------------------------------------------------------------------
# Handover and receipt
# ---------------------------------------------------------------------------


@dataclass
class Handover:
    """A stage-revision handover (交接单).

    Parameters
    ----------
    dataset :
        The received SDMX :class:`~sdmx.model.v21.DataSet`; its ``action`` is
        used when ``action`` is not given explicitly.
    scope :
        The complete dimension range this sheet is allowed to act on.
    issue_no :
        Official issue/release number (正式签发号).  Any orderable value is
        accepted; strings use natural ordering.  Required for published
        actions; ``information`` drafts may omit it.
    action :
        Override for ``dataset.action``.
    sheet_id :
        Stable handover/receipt identifier; assigned automatically when omitted.
    structure_version :
        Structure version (结构版本) the sheet conforms to, e.g. ``"1.0"``.
    dataflow_id :
        Dataflow identifier used by :class:`PublicationLibrary` routing.
    batch :
        Correction batch id (更正批次) for the “all correction sheets arrived
        before a new version is accepted” gate.
    """

    dataset: BaseDataSet
    scope: Scope
    issue_no: Any = None
    action: ActionType | str | None = None
    sheet_id: str | None = None
    structure_version: str | None = None
    structure_id: str | None = None
    dataflow_id: str | None = None
    batch: str | None = None
    note: str | None = None
    arrived_at: datetime | None = None

    def resolve_action(self) -> ActionType:
        raw = self.action if self.action is not None else self.dataset.action
        if raw is None:
            raise _IntakeError(
                RejectionReason.MISSING_ACTION, "交接单未声明 DataSet.action"
            )
        if isinstance(raw, ActionType):
            return raw
        try:
            return ActionType[str(raw)]
        except KeyError:
            raise _IntakeError(
                RejectionReason.UNKNOWN_ACTION,
                f"DataSet.action={raw!r} 不是 append/replace/delete/information 之一",
            ) from None

    @classmethod
    def create(
        cls,
        action: ActionType | str,
        observations: Iterable[BaseObservation],
        scope: Scope,
        issue_no: Any = None,
        *,
        sheet_id: str | None = None,
        structure_version: str | None = None,
        structure_id: str | None = None,
        dataflow_id: str | None = None,
        batch: str | None = None,
        note: str | None = None,
        structured_by: Any | None = None,
        arrived_at: datetime | None = None,
    ) -> Handover:
        """Construct a handover from plain observations and a scope."""
        dataset = build_dataset(
            observations, action=action, structured_by=structured_by
        )
        return cls(
            dataset=dataset,
            scope=scope,
            issue_no=issue_no,
            action=action,
            sheet_id=sheet_id,
            structure_version=structure_version,
            structure_id=structure_id,
            dataflow_id=dataflow_id,
            batch=batch,
            note=note,
            arrived_at=arrived_at,
        )


class _IntakeError(Exception):
    def __init__(
        self, reason: RejectionReason, message: str, offending: list | None = None
    ):
        self.reason = reason
        self.message = message
        self.offending = offending or []
        super().__init__(message)


def _action_label(raw: ActionType | str | None) -> str | None:
    if raw is None:
        return None
    return raw.name if isinstance(raw, ActionType) else str(raw)


@dataclass
class Receipt:
    """An accepted, immutable handover as recorded by the library."""

    sheet_id: str
    action: ActionType
    issue_order: IssueOrder | None
    issue_label: str | None
    structure_version: str | None
    scope: Scope
    dataset: BaseDataSet
    arrival_seq: int
    arrived_at: datetime
    batch: str | None
    review_only: bool
    key_obs: dict[CanonicalKey, BaseObservation]
    note: str | None = None
    dataflow_id: str | None = None

    @property
    def keys(self) -> tuple[CanonicalKey, ...]:
        return tuple(self.key_obs)


# ---------------------------------------------------------------------------
# Reconstructed views
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Provenance:
    """Series proof for one observation: full key plus the receipt that supplied it."""

    key: CanonicalKey
    key_text: str
    value: Any
    series_dimensions: dict[str, str]
    observation_dimensions: dict[str, str]
    source_sheet: str
    issue_no: str | None
    action: str
    structure_version: str | None
    arrival_seq: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "full_key": self.key_text,
            "series_dimensions": self.series_dimensions,
            "observation_dimensions": self.observation_dimensions,
            "value": self.value,
            "source_sheet": self.source_sheet,
            "issue_no": self.issue_no,
            "action": self.action,
            "structure_version": self.structure_version,
            "arrival_seq": self.arrival_seq,
        }


@dataclass
class Entry:
    """One effective observation in a replay state."""

    key: CanonicalKey
    observation: BaseObservation
    source_sheet: str
    issue_label: str | None
    action: ActionType

    def provenance(self, arrival_seq: int, structure_version: str | None) -> Provenance:
        series_pairs = canonical_key(self.observation.series_key or Key())
        dimension_pairs = canonical_key(self.observation.dimension or Key())
        return Provenance(
            key=self.key,
            key_text=format_key(self.key),
            value=self.observation.value,
            series_dimensions=dict(series_pairs),
            observation_dimensions=dict(dimension_pairs),
            source_sheet=self.source_sheet,
            issue_no=self.issue_label,
            action=self.action.name,
            structure_version=structure_version,
            arrival_seq=arrival_seq,
        )


@dataclass
class Version:
    """A reconstructed version checkpoint after one issue-ordered receipt."""

    seq: int
    version_id: str
    receipt: Receipt
    dataset: v21.DataSet
    withdrawals: list[Withdrawal]
    entries: dict[CanonicalKey, Entry]

    @property
    def issue_no(self) -> Any:
        return self.receipt.issue_order.value if self.receipt.issue_order else None

    @property
    def issue_label(self) -> str | None:
        return self.receipt.issue_label

    @property
    def observations(self) -> list[BaseObservation]:
        return list(self.dataset.obs)

    @property
    def keys(self) -> tuple[CanonicalKey, ...]:
        return tuple(sorted(self.entries))

    def get_entry(
        self, key: Key | BaseObservation | Mapping[str, Any] | CanonicalKey
    ) -> Entry | None:
        canonical = key if isinstance(key, tuple) else canonical_key(key)
        return self.entries.get(canonical)

    def provenance(
        self, key: Key | BaseObservation | Mapping[str, Any] | CanonicalKey
    ) -> Provenance | None:
        canonical = key if isinstance(key, tuple) else canonical_key(key)
        entry = self.entries.get(canonical)
        if entry is None:
            return None
        return entry.provenance(
            self.receipt.arrival_seq, self.receipt.structure_version
        )

    def to_pandas(self) -> Any:
        import sdmx

        return sdmx.to_pandas(self.dataset)


@dataclass
class ReplayResult:
    versions: list[Version]
    withdrawals: list[Withdrawal]
    state: dict[CanonicalKey, Entry]
    notes: list[str]
    ordered_receipts: list[Receipt]


@dataclass
class ViewRow:
    """One row of a dimension-projected report, retaining full-key identity."""

    display: dict[str, str]
    full_key: CanonicalKey
    key_text: str
    value: Any
    observation: BaseObservation
    provenance: Provenance
    hidden_dimensions: dict[str, str]


@dataclass
class ProjectedView:
    """A report that projects onto a subset of dimensions.

    Rows whose projected display values coincide but whose complete keys differ
    are all retained; :attr:`collisions` groups exactly those ambiguous display
    keys so a hidden dimension can never make two originals look like one.
    """

    projected_dimensions: tuple[str, ...]
    rows: list[ViewRow]
    collisions: dict[tuple[tuple[str, str], ...], list[ViewRow]]

    def rows_for(self, **display: Any) -> list[ViewRow]:
        wanted = tuple(
            sorted((name, _canonical_value(value)) for name, value in display.items())
        )
        return [
            row for row in self.rows if tuple(sorted(row.display.items())) == wanted
        ]

    def records(self) -> list[dict[str, Any]]:
        return [
            {
                "display": dict(row.display),
                "full_key": row.key_text,
                "value": row.value,
                "source_sheet": row.provenance.source_sheet,
                "issue_no": row.provenance.issue_no,
                "series": row.provenance.series_dimensions,
                "observation_dimensions": row.provenance.observation_dimensions,
            }
            for row in self.rows
        ]

    def to_pandas(self) -> Any:
        import pandas as pd

        rows = []
        for row in self.rows:
            record = {
                dimension: row.display.get(dimension)
                for dimension in self.projected_dimensions
            }
            record["value"] = row.value
            record["full_key"] = row.key_text
            record["source_sheet"] = row.provenance.source_sheet
            record["issue_no"] = row.provenance.issue_no
            rows.append(record)
        return pd.DataFrame(
            rows,
            columns=[
                *self.projected_dimensions,
                "value",
                "full_key",
                "source_sheet",
                "issue_no",
            ],
        )


@dataclass
class SegmentPoint:
    """One observation in a queried segment, including boundary neighbors."""

    key: CanonicalKey
    key_text: str
    dimension_value: str
    value: Any
    role: str  # "segment" | "before_neighbor" | "after_neighbor"
    distance_from_boundary: int
    entry: Entry


@dataclass
class SegmentView:
    """A segment of one series plus the adjacent splice points."""

    series_selector: dict[str, str]
    dimension: str
    start: Any
    end: Any
    points: list[SegmentPoint]
    before_splice: SegmentPoint | None
    after_splice: SegmentPoint | None

    @property
    def segment_points(self) -> list[SegmentPoint]:
        return [point for point in self.points if point.role == "segment"]

    def dataset(self) -> v21.DataSet:
        return build_dataset(
            (point.entry.observation for point in self.points),
            action=ActionType.information,
        )

    def records(self) -> list[dict[str, Any]]:
        return [
            {
                "key": point.key_text,
                f"{self.dimension}": point.dimension_value,
                "value": point.value,
                "role": point.role,
                "source_sheet": point.entry.source_sheet,
                "issue_no": point.entry.issue_label,
            }
            for point in self.points
        ]


@dataclass
class ReviewArea:
    """The 审校区 holding ``information`` sheets; never affects published state."""

    receipts: list[Receipt]

    @property
    def observations(self) -> list[BaseObservation]:
        return [
            observation
            for receipt in self.receipts
            for observation in receipt.dataset.obs
        ]

    @property
    def datasets(self) -> list[BaseDataSet]:
        return [receipt.dataset for receipt in self.receipts]

    def filter(
        self,
        key: Key | BaseObservation | Mapping[str, Any] | CanonicalKey | None = None,
        sheet_id: str | None = None,
    ) -> list[Receipt]:
        wanted = (
            None
            if key is None
            else (key if isinstance(key, tuple) else canonical_key(key))
        )
        result = []
        for receipt in self.receipts:
            if sheet_id is not None and receipt.sheet_id != sheet_id:
                continue
            if wanted is not None and wanted not in receipt.key_obs:
                continue
            result.append(receipt)
        return result

    def as_dataset(self) -> v21.DataSet:
        observations = self.observations
        return build_dataset(observations, action=ActionType.information)


@dataclass
class BatchState:
    """A correction batch (更正批次) with arrival/completeness tracking."""

    batch_id: str
    expected_sheet_ids: frozenset[str] | None
    expected_count: int | None
    version_label: str | None
    gated: bool
    receipts: list[Receipt] = field(default_factory=list)
    released: bool = False

    @property
    def arrived_ids(self) -> frozenset[str]:
        return frozenset(receipt.sheet_id for receipt in self.receipts)

    @property
    def ready(self) -> bool:
        if self.released:
            return True
        if self.expected_sheet_ids is not None:
            return self.expected_sheet_ids.issubset(self.arrived_ids)
        if self.expected_count is not None:
            return len(self.receipts) >= self.expected_count
        return bool(self.receipts)


# ---------------------------------------------------------------------------
# Ledger
# ---------------------------------------------------------------------------


class RevisionLedger:
    """Event-sourced revision ledger for one SDMX dataflow.

    The ledger accepts :class:`Handover` sheets, applies the four SDMX actions
    with the scoping and atomicity rules above, and reconstructs every version
    by replaying accepted published receipts in official-issue order.
    """

    def __init__(
        self,
        dataflow_id: str | None = None,
        structure_version: str | None = None,
        *,
        clock: Any = datetime.now,
    ) -> None:
        self.dataflow_id = dataflow_id
        self.structure_version = structure_version
        self._clock = clock
        self._arrival_seq = 0
        self._published: list[Receipt] = []
        self._review: list[Receipt] = []
        self.rejections: list[Rejection] = []
        self.batches: dict[str, BatchState] = {}
        self.stop_issue: IssueOrder | None = None
        self.stop_reason: str = ""
        self._result: ReplayResult | None = None

    # -- intake -------------------------------------------------------------

    def try_receive(self, handover: Handover) -> Receipt | Rejection:
        """Receive a handover, returning either the :class:`Receipt` or a :class:`Rejection`."""
        try:
            return self.receive(handover)
        except SheetRejected as exc:
            return exc.rejection

    def receive(self, handover: Handover) -> Receipt:
        """Validate and book a handover.

        Raises :class:`SheetRejected` (and records a :class:`Rejection`) when
        the whole sheet must not be booked.  On rejection the ledger state and
        all version history are left untouched.
        """
        arrival_seq = self._next_arrival_seq()
        arrived_at = handover.arrived_at or self._clock()

        action: ActionType | None = None
        try:
            action = handover.resolve_action()
            self._validate(handover, action)
        except _IntakeError as error:
            rejection = Rejection(
                sheet_id=handover.sheet_id,
                action=_action_label(action if action is not None else handover.action)
                or _action_label(handover.dataset.action),
                issue_no=handover.issue_no,
                reason=error.reason,
                message=error.message,
                offending=error.offending,
                arrived_at=arrived_at,
                handover=handover,
            )
            self.rejections.append(rejection)
            self._arrival_seq -= 1  # rejected attempts do not consume receipt sequence
            raise SheetRejected(rejection) from None

        sheet_id = (
            handover.sheet_id
            or f"{self.dataflow_id or 'dataflow'}-receipt-{arrival_seq:05d}"
        )
        if any(receipt.sheet_id == sheet_id for receipt in self._all_receipts()):
            rejection = Rejection(
                sheet_id=sheet_id,
                action=action.name,
                issue_no=handover.issue_no,
                reason=RejectionReason.DUPLICATE_SHEET_ID,
                message=REJECTION_TEXT[RejectionReason.DUPLICATE_SHEET_ID],
                arrived_at=arrived_at,
                handover=handover,
            )
            self.rejections.append(rejection)
            self._arrival_seq -= 1
            raise SheetRejected(rejection)

        key_obs: dict[CanonicalKey, BaseObservation] = {}
        for observation in handover.dataset.obs:
            key_obs[canonical_key(observation)] = observation

        issue_order = IssueOrder.coerce(handover.issue_no)
        receipt = Receipt(
            sheet_id=sheet_id,
            action=action,
            issue_order=issue_order,
            issue_label=None if issue_order is None else issue_order.label,
            structure_version=handover.structure_version or self.structure_version,
            scope=handover.scope,
            dataset=handover.dataset,
            arrival_seq=arrival_seq,
            arrived_at=arrived_at,
            batch=handover.batch,
            review_only=action is ActionType.information,
            key_obs=key_obs,
            note=handover.note,
            dataflow_id=handover.dataflow_id or self.dataflow_id,
        )

        batch = self.batches.get(handover.batch) if handover.batch else None
        if batch is not None and batch.gated and not batch.released:
            batch.receipts.append(receipt)
        elif receipt.review_only:
            self._review.append(receipt)
        else:
            self._published.append(receipt)
        self._result = None
        return receipt

    def _all_receipts(self) -> list[Receipt]:
        result = list(self._published) + list(self._review)
        for batch in self.batches.values():
            result.extend(batch.receipts)
        return result

    def _next_arrival_seq(self) -> int:
        self._arrival_seq += 1
        return self._arrival_seq

    def _validate(self, handover: Handover, action: ActionType) -> None:
        if action is not ActionType.information and handover.issue_no is None:
            raise _IntakeError(
                RejectionReason.MISSING_ISSUE_NO,
                REJECTION_TEXT[RejectionReason.MISSING_ISSUE_NO],
            )

        observations = list(handover.dataset.obs)
        if not observations:
            if action is ActionType.delete and handover.scope.rules:
                return  # range deletion expressed by scope with an empty payload
            raise _IntakeError(
                RejectionReason.EMPTY_DATASET,
                REJECTION_TEXT[RejectionReason.EMPTY_DATASET],
            )

        keyed = self._check_keys_and_scope(handover, observations)
        if action is ActionType.append:
            self._check_append_conflicts(handover, keyed)

    @staticmethod
    def _check_keys_and_scope(
        handover: Handover, observations: list[BaseObservation]
    ) -> dict[CanonicalKey, BaseObservation]:
        keyed: dict[CanonicalKey, BaseObservation] = {}
        duplicates: list[dict[str, Any]] = []
        out_of_scope: list[dict[str, Any]] = []
        for observation in observations:
            full_key = canonical_key(observation)
            if not full_key:
                raise _IntakeError(
                    RejectionReason.MISSING_KEY,
                    REJECTION_TEXT[RejectionReason.MISSING_KEY],
                )
            if full_key in keyed:
                duplicates.append(
                    {"key": format_key(full_key), "reason": "duplicate within sheet"}
                )
                continue
            keyed[full_key] = observation
            if not handover.scope.contains(full_key):
                out_of_scope.append(
                    {
                        "key": format_key(full_key),
                        "value": observation.value,
                        "scope": handover.scope.describe(),
                        "reason": "outside permitted complete-dimension scope",
                    }
                )

        if duplicates:
            raise _IntakeError(
                RejectionReason.DUPLICATE_KEY_IN_SHEET,
                f"{REJECTION_TEXT[RejectionReason.DUPLICATE_KEY_IN_SHEET]}: "
                + "; ".join(item["key"] for item in duplicates),
                duplicates,
            )
        if out_of_scope:
            raise _IntakeError(
                RejectionReason.SCOPE_VIOLATION,
                f"{REJECTION_TEXT[RejectionReason.SCOPE_VIOLATION]}（{len(out_of_scope)} 条越界）",
                out_of_scope,
            )
        return keyed

    def _check_append_conflicts(
        self,
        handover: Handover,
        keyed: dict[CanonicalKey, BaseObservation],
    ) -> None:
        base_receipts = list(self._published)
        if (
            handover.batch
            and (batch := self.batches.get(handover.batch)) is not None
            and batch.gated
        ):
            base_receipts.extend(batch.receipts)
        base_state = self._replay_receipts(base_receipts).state
        conflicts = []
        for full_key, observation in keyed.items():
            existing = base_state.get(full_key)
            if existing is None:
                continue
            conflicts.append(
                {
                    "key": format_key(full_key),
                    "incoming_value": observation.value,
                    "effective_value": existing.observation.value,
                    "effective_sheet": existing.source_sheet,
                }
            )
        if conflicts:
            raise _IntakeError(
                RejectionReason.APPEND_KEY_CONFLICT,
                f"{REJECTION_TEXT[RejectionReason.APPEND_KEY_CONFLICT]}："
                + "; ".join(
                    f"{item['key']}（现 {item['effective_value']}）"
                    for item in conflicts
                ),
                conflicts,
            )

    # -- batch gate ---------------------------------------------------------

    def register_batch(
        self,
        batch_id: str,
        *,
        expected_sheet_ids: Iterable[str] | None = None,
        expected_count: int | None = None,
        version_label: str | None = None,
        gate: bool = True,
    ) -> BatchState:
        """Register a correction batch and its completeness requirement.

        With ``gate=True`` (default), sheets arriving under the batch are
        validated and stored but stay pending until :meth:`release_batch`; the
        new version becomes part of the replayed published history only when
        every expected correction sheet has arrived.
        """
        if batch_id in self.batches:
            raise RevisionError(f"批次 {batch_id!r} 已登记")
        batch = BatchState(
            batch_id=batch_id,
            expected_sheet_ids=frozenset(expected_sheet_ids)
            if expected_sheet_ids is not None
            else None,
            expected_count=expected_count,
            version_label=version_label,
            gated=gate,
        )
        self.batches[batch_id] = batch
        return batch

    def release_batch(self, batch_id: str) -> list[Version]:
        """Promote a complete gated batch into the published replay log."""
        batch = self.batches.get(batch_id)
        if batch is None:
            raise RevisionError(f"未知更正批次 {batch_id!r}")
        if not batch.ready:
            missing: list[str] = []
            if batch.expected_sheet_ids is not None:
                missing = sorted(batch.expected_sheet_ids - batch.arrived_ids)
            raise BatchNotReady(
                f"更正批次 {batch_id} 尚未到齐（已到 {len(batch.receipts)} 张；缺 {missing or batch.expected_count}）"
            )
        if not batch.released:
            batch.released = True
            self._published.extend(batch.receipts)
            self._result = None
        batch_sheet_ids = {receipt.sheet_id for receipt in batch.receipts}
        return [
            version
            for version in self.versions
            if version.receipt.sheet_id in batch_sheet_ids
        ]

    def stop_publication(
        self, issue_no: Any, reason: str = "停止发布"
    ) -> IssueOrder | None:
        """Record the publication-stop cutoff (audit anchor for late sheets)."""
        self.stop_issue = IssueOrder.coerce(issue_no)
        self.stop_reason = reason
        return self.stop_issue

    def is_before_stop(self, issue_no: Any) -> bool:
        if self.stop_issue is None:
            return True
        order = IssueOrder.coerce(issue_no)
        return order is not None and order < self.stop_issue

    # -- replay -------------------------------------------------------------

    def _ensure_result(self) -> ReplayResult:
        if self._result is None:
            self._result = self._replay_receipts(self._published)
        return self._result

    @property
    def result(self) -> ReplayResult:
        return self._ensure_result()

    @property
    def versions(self) -> list[Version]:
        return self._ensure_result().versions

    @property
    def withdrawals(self) -> list[Withdrawal]:
        return self._ensure_result().withdrawals

    @property
    def review(self) -> ReviewArea:
        return ReviewArea(list(self._review))

    @property
    def receipts(self) -> list[Receipt]:
        """All booked receipts (published and review/information) in arrival order."""
        return sorted(
            self._published + self._review, key=lambda receipt: receipt.arrival_seq
        )

    @property
    def published_receipts(self) -> list[Receipt]:
        """Published (non-information) receipts in arrival order."""
        return list(self._published)

    def current_state(self) -> dict[CanonicalKey, Entry]:
        return self._ensure_result().state

    def current_dataset(self) -> v21.DataSet:
        result = self._ensure_result()
        if not result.versions:
            return v21.DataSet(action=ActionType.replace)
        return result.versions[-1].dataset

    def current_observations(self) -> list[BaseObservation]:
        return [entry.observation for _, entry in sorted(self.current_state().items())]

    def current_value(
        self, key: Key | BaseObservation | Mapping[str, Any] | CanonicalKey
    ) -> Any:
        canonical = key if isinstance(key, tuple) else canonical_key(key)
        entry = self.current_state().get(canonical)
        return None if entry is None else entry.observation.value

    def _replay_receipts(self, receipts: list[Receipt]) -> ReplayResult:
        ordered = sorted(
            receipts,
            key=lambda receipt: (
                receipt.issue_order.sort_key if receipt.issue_order is not None else (),
                receipt.arrival_seq,
            ),
        )
        state: dict[CanonicalKey, Entry] = {}
        withdrawals: list[Withdrawal] = []
        versions: list[Version] = []
        notes: list[str] = []
        withdrawal_seq = 0

        for seq, receipt in enumerate(ordered, start=1):
            introduced: list[Withdrawal] = []
            if receipt.action is ActionType.append:
                self._apply_append(state, receipt, notes)
            elif receipt.action is ActionType.replace:
                withdrawal_seq = self._apply_replace(
                    state, receipt, seq, introduced, withdrawals, withdrawal_seq
                )
            elif receipt.action is ActionType.delete:
                withdrawal_seq = self._apply_delete(
                    state, receipt, introduced, withdrawals, withdrawal_seq
                )
            else:
                notes.append(
                    f"receipt {receipt.sheet_id}: information sheet excluded from published replay"
                )
                continue

            snapshot_entries = dict(state)
            versions.append(
                Version(
                    seq=seq,
                    version_id=f"V{seq:02d}",
                    receipt=receipt,
                    dataset=self._dataset_from_entries(receipt, snapshot_entries),
                    withdrawals=introduced,
                    entries=snapshot_entries,
                )
            )

        return ReplayResult(
            versions=versions,
            withdrawals=withdrawals,
            state=state,
            notes=notes,
            ordered_receipts=ordered,
        )

    @staticmethod
    def _apply_append(
        state: dict[CanonicalKey, Entry],
        receipt: Receipt,
        notes: list[str],
    ) -> None:
        for full_key, observation in receipt.key_obs.items():
            if full_key in state:
                notes.append(
                    f"receipt {receipt.sheet_id}: append key {format_key(full_key)} "
                    "already effective at this issue position; SDMX append keeps the existing value"
                )
                continue
            state[full_key] = Entry(
                key=full_key,
                observation=observation,
                source_sheet=receipt.sheet_id,
                issue_label=receipt.issue_label,
                action=receipt.action,
            )

    def _apply_replace(
        self,
        state: dict[CanonicalKey, Entry],
        receipt: Receipt,
        replay_seq: int,
        introduced: list[Withdrawal],
        withdrawals: list[Withdrawal],
        withdrawal_seq: int,
    ) -> int:
        incoming = receipt.key_obs
        for full_key, entry in list(state.items()):
            if not receipt.scope.contains(full_key) or full_key in incoming:
                continue
            withdrawal_seq += 1
            detail = (
                f"第 {replay_seq} 个签发位置的 replace 单 {receipt.sheet_id} "
                f"许可范围（{receipt.scope.describe()}）内未重报该键"
            )
            withdrawal = self._build_withdrawal(
                withdrawal_seq,
                receipt,
                full_key,
                entry,
                WithdrawalReason.REPLACE_OMITTED,
                detail,
            )
            introduced.append(withdrawal)
            withdrawals.append(withdrawal)
            del state[full_key]
        for full_key, observation in incoming.items():
            state[full_key] = Entry(
                key=full_key,
                observation=observation,
                source_sheet=receipt.sheet_id,
                issue_label=receipt.issue_label,
                action=receipt.action,
            )
        return withdrawal_seq

    def _apply_delete(
        self,
        state: dict[CanonicalKey, Entry],
        receipt: Receipt,
        introduced: list[Withdrawal],
        withdrawals: list[Withdrawal],
        withdrawal_seq: int,
    ) -> int:
        if receipt.key_obs:
            targets = set(receipt.key_obs)
            reason = WithdrawalReason.DELETE_COMPLETE_KEY
            detail_prefix = "delete 单上列明的完整键"
        else:
            targets = {
                full_key for full_key in state if receipt.scope.contains(full_key)
            }
            reason = WithdrawalReason.DELETE_SERIES_RANGE
            detail_prefix = f"delete 按明确选定的系列范围（{receipt.scope.describe()}）"
        for full_key in sorted(targets):
            entry = state.get(full_key)
            if entry is None:
                continue
            withdrawal_seq += 1
            detail = f"{detail_prefix}撤回；原取值 {entry.observation.value!r} 来自 {entry.source_sheet}"
            withdrawal = self._build_withdrawal(
                withdrawal_seq, receipt, full_key, entry, reason, detail
            )
            introduced.append(withdrawal)
            withdrawals.append(withdrawal)
            del state[full_key]
        return withdrawal_seq

    @staticmethod
    def _build_withdrawal(
        withdrawal_seq: int,
        receipt: Receipt,
        full_key: CanonicalKey,
        entry: Entry,
        reason: WithdrawalReason,
        detail: str,
    ) -> Withdrawal:
        return Withdrawal(
            wid=f"W{withdrawal_seq:04d}:{receipt.sheet_id}:{dict(full_key)}",
            key=full_key,
            key_text=format_key(full_key),
            reason=reason,
            detail=detail,
            receipt_id=receipt.sheet_id,
            issue_label=receipt.issue_label,
            arrival_seq=receipt.arrival_seq,
            previous_value=entry.observation.value,
            previous_receipt_id=entry.source_sheet,
        )

    @staticmethod
    def _dataset_from_entries(
        receipt: Receipt, entries: dict[CanonicalKey, Entry]
    ) -> v21.DataSet:
        structured_by: Any = receipt.dataset.structured_by
        dataset = v21.DataSet(action=receipt.action, structured_by=structured_by)
        for full_key in sorted(entries):
            dataset.add_obs([entries[full_key].observation])
        return dataset

    # -- version and provenance queries ------------------------------------

    def version(self, ref: int | str | IssueOrder | Version) -> Version:
        """Fetch a version by replay sequence (1-based), issue number, sheet id or version id."""
        if isinstance(ref, Version):
            return ref
        versions = self.versions
        if isinstance(ref, int) and not isinstance(ref, bool):
            if 1 <= ref <= len(versions):
                return versions[ref - 1]
            raise KeyError(f"没有第 {ref} 个版本（共 {len(versions)} 个）")
        order = IssueOrder.coerce(ref)
        for version in versions:
            if version.version_id == ref or version.receipt.sheet_id == ref:
                return version
            if order is not None and version.receipt.issue_order == order:
                return version
            if version.issue_no == ref or version.receipt.issue_label == ref:
                return version
        raise KeyError(f"找不到版本: {ref!r}")

    def dataset_at(self, ref: int | str | IssueOrder) -> v21.DataSet:
        return self.version(ref).dataset

    def observations_at(
        self, ref: int | str | IssueOrder | Version
    ) -> list[BaseObservation]:
        return self.version(ref).observations

    def withdrawals_for(
        self, key: Key | BaseObservation | Mapping[str, Any] | CanonicalKey
    ) -> list[Withdrawal]:
        canonical = key if isinstance(key, tuple) else canonical_key(key)
        return [
            withdrawal for withdrawal in self.withdrawals if withdrawal.key == canonical
        ]

    def provenance(
        self,
        key: Key | BaseObservation | Mapping[str, Any] | CanonicalKey,
        *,
        version: int | str | IssueOrder | Version | None = None,
    ) -> Provenance | None:
        canonical = key if isinstance(key, tuple) else canonical_key(key)
        target = self.version(version) if version is not None else None
        if target is not None:
            return target.provenance(canonical)
        entry = self.current_state().get(canonical)
        if entry is None:
            return None
        receipt = next(
            (
                receipt
                for receipt in self.result.ordered_receipts
                if receipt.sheet_id == entry.source_sheet
            ),
            None,
        )
        arrival_seq = receipt.arrival_seq if receipt is not None else 0
        structure_version = (
            receipt.structure_version if receipt is not None else self.structure_version
        )
        return entry.provenance(arrival_seq, structure_version)

    # -- report projections -------------------------------------------------

    def project(
        self,
        dimensions: Iterable[str],
        *,
        version: int | str | IssueOrder | Version | None = None,
    ) -> ProjectedView:
        """Project current (or a given version's) observations onto ``dimensions``.

        Full keys and per-series provenance are retained; projected collisions
        are reported rather than collapsed.
        """
        projected = tuple(dimensions)
        target = self.version(version) if version is not None else None
        entries = target.entries if target is not None else self.current_state()
        receipt_by_sheet = {
            receipt.sheet_id: receipt for receipt in self.result.ordered_receipts
        }

        rows: list[ViewRow] = []
        groups: dict[tuple[tuple[str, str], ...], list[ViewRow]] = {}
        for full_key, entry in sorted(entries.items()):
            pairs = dict(full_key)
            display = {dimension: pairs.get(dimension, "") for dimension in projected}
            hidden = {
                name: value for name, value in pairs.items() if name not in projected
            }
            receipt = receipt_by_sheet.get(entry.source_sheet)
            provenance = entry.provenance(
                receipt.arrival_seq if receipt else 0,
                receipt.structure_version if receipt else self.structure_version,
            )
            row = ViewRow(
                display=display,
                full_key=full_key,
                key_text=format_key(full_key),
                value=entry.observation.value,
                observation=entry.observation,
                provenance=provenance,
                hidden_dimensions=hidden,
            )
            rows.append(row)
            groups.setdefault(tuple(sorted(display.items())), []).append(row)

        collisions = {
            display_key: group
            for display_key, group in groups.items()
            if len({row.full_key for row in group}) > 1
        }
        return ProjectedView(
            projected_dimensions=projected, rows=rows, collisions=collisions
        )

    def segment(
        self,
        series: Mapping[str, Any] | Key | None = None,
        *,
        dimension: str = "TIME",
        start: Any = None,
        end: Any = None,
        neighbors: int = 1,
        version: int | str | IssueOrder | Version | None = None,
    ) -> SegmentView:
        """Query one segment of a (possibly very long) series.

        Returns the observations between ``start`` and ``end`` on ``dimension``
        plus up to ``neighbors`` points on each side of the segment's splice
        boundaries.  Only the selected per-key entries are read; unrelated
        series are never rewritten.
        """
        target = self.version(version) if version is not None else None
        entries = target.entries if target is not None else self.current_state()
        selector = dict(canonical_key(series)) if series is not None else {}

        candidates = self._segment_candidates(entries, selector, dimension)
        start_key = natural_sort_key(start) if start is not None else None
        end_key = natural_sort_key(end) if end is not None else None
        selected = [
            index
            for index, candidate in enumerate(candidates)
            if (start_key is None or candidate[0] >= start_key)
            and (end_key is None or candidate[0] <= end_key)
        ]
        empty_view = SegmentView(selector, dimension, start, end, [], None, None)
        if not selected:
            return empty_view

        first, last = selected[0], selected[-1]
        left = max(0, first - neighbors)
        right = min(len(candidates), last + 1 + neighbors)
        points = self._segment_points(candidates, first, last, left, right)
        before_splice = next(
            (
                point
                for point in points
                if point.role == "before_neighbor" and point.distance_from_boundary == 1
            ),
            None,
        )
        after_splice = next(
            (
                point
                for point in points
                if point.role == "after_neighbor" and point.distance_from_boundary == 1
            ),
            None,
        )
        return SegmentView(
            series_selector=selector,
            dimension=dimension,
            start=start,
            end=end,
            points=points,
            before_splice=before_splice,
            after_splice=after_splice,
        )

    @staticmethod
    def _segment_candidates(
        entries: dict[CanonicalKey, Entry],
        selector: dict[str, str],
        dimension: str,
    ) -> list[tuple[tuple[tuple[int, Any], ...], str, CanonicalKey, Entry]]:
        candidates = []
        for full_key, entry in entries.items():
            pairs = dict(full_key)
            if any(pairs.get(name) != value for name, value in selector.items()):
                continue
            if dimension not in pairs:
                continue
            dimension_value = pairs[dimension]
            candidates.append(
                (natural_sort_key(dimension_value), dimension_value, full_key, entry)
            )
        candidates.sort(key=lambda item: item[0])
        return candidates

    @staticmethod
    def _segment_points(
        candidates: list[tuple[tuple[tuple[int, Any], ...], str, CanonicalKey, Entry]],
        first: int,
        last: int,
        left: int,
        right: int,
    ) -> list[SegmentPoint]:
        points: list[SegmentPoint] = []
        for index in range(left, right):
            _, dimension_value, full_key, entry = candidates[index]
            if first <= index <= last:
                role, distance = "segment", 0
            elif index < first:
                role, distance = "before_neighbor", first - index
            else:
                role, distance = "after_neighbor", index - last
            points.append(
                SegmentPoint(
                    key=full_key,
                    key_text=format_key(full_key),
                    dimension_value=str(dimension_value),
                    value=entry.observation.value,
                    role=role,
                    distance_from_boundary=distance,
                    entry=entry,
                )
            )
        return points


# ---------------------------------------------------------------------------
# Library routing across dataflows
# ---------------------------------------------------------------------------


class PublicationLibrary:
    """A publication library holding one :class:`RevisionLedger` per dataflow."""

    def __init__(self) -> None:
        self.ledgers: dict[str, RevisionLedger] = {}

    def ledger(
        self,
        dataflow_id: str,
        structure_version: str | None = None,
    ) -> RevisionLedger:
        if dataflow_id not in self.ledgers:
            self.ledgers[dataflow_id] = RevisionLedger(
                dataflow_id=dataflow_id,
                structure_version=structure_version,
            )
        ledger = self.ledgers[dataflow_id]
        if structure_version is not None and ledger.structure_version is None:
            ledger.structure_version = structure_version
        return ledger

    def receive(self, handover: Handover) -> Receipt:
        dataflow_id = handover.dataflow_id or "default-dataflow"
        ledger = self.ledger(dataflow_id, handover.structure_version)
        return ledger.receive(handover)

    def try_receive(self, handover: Handover) -> Receipt | Rejection:
        dataflow_id = handover.dataflow_id or "default-dataflow"
        ledger = self.ledger(dataflow_id, handover.structure_version)
        return ledger.try_receive(handover)

    def render_report(self) -> str:
        sections = [render_audit_report(ledger) for ledger in self.ledgers.values()]
        return "\n\n".join(sections)


# ---------------------------------------------------------------------------
# Human-readable audit report (also the scenario demo output)
# ---------------------------------------------------------------------------


def render_audit_report(ledger: RevisionLedger) -> str:
    """Render every version's observations and withdrawal reasons for review."""
    lines: list[str] = []
    lines.append("=" * 78)
    lines.append(
        f"出版库修订复查报告  dataflow={ledger.dataflow_id or '-'} "
        f"structure_version={ledger.structure_version or '-'}"
    )
    if ledger.stop_issue is not None:
        lines.append(
            f"停止发布签发号界限: {ledger.stop_issue.label}（{ledger.stop_reason}）"
        )
    _append_receipt_ledger(lines, ledger)
    _append_rejections(lines, ledger)
    _append_versions(lines, ledger)
    _append_review_area(lines, ledger)
    if ledger.result.notes:
        lines.append("-" * 78)
        lines.append("重放备注:")
        lines.extend(f"  - {note}" for note in ledger.result.notes)
    lines.append("=" * 78)
    return "\n".join(lines)


def _append_receipt_ledger(lines: list[str], ledger: RevisionLedger) -> None:
    lines.append("-" * 78)
    lines.append("收件台账（按到货顺序）:")
    for receipt in sorted(ledger._all_receipts(), key=lambda item: item.arrival_seq):
        kind = "审校(information)" if receipt.review_only else receipt.action.name
        lines.append(
            f"  #{receipt.arrival_seq:02d} [{kind:11s}] sheet={receipt.sheet_id} "
            f"issue={receipt.issue_label or '-'} scope={receipt.scope.describe()} "
            f"obs={len(receipt.key_obs)}"
        )


def _append_rejections(lines: list[str], ledger: RevisionLedger) -> None:
    if not ledger.rejections:
        return
    lines.append("-" * 78)
    lines.append("整单退回（未入账）:")
    for rejection in ledger.rejections:
        lines.append(
            f"  sheet={rejection.sheet_id or '-'} reason={rejection.reason.value} "
            f"message={rejection.message}"
        )


def _append_versions(lines: list[str], ledger: RevisionLedger) -> None:
    lines.append("-" * 78)
    lines.append("各版观察（按正式签发号重放，可用 sdmx 原模型复查）:")
    for version in ledger.versions:
        receipt = version.receipt
        lines.append(
            f"  {version.version_id} issue={receipt.issue_label or '-'} "
            f"sheet={receipt.sheet_id} action={receipt.action.name} "
            f"structure={receipt.structure_version or '-'}"
        )
        for full_key in version.keys:
            entry = version.entries[full_key]
            lines.append(
                f"      {format_key(full_key):28s} = {str(entry.observation.value):>4s} "
                f"<- {entry.source_sheet} (issue {entry.issue_label or '-'})"
            )
        for withdrawal in version.withdrawals:
            lines.append(
                f"      [撤回] {withdrawal.key_text} 原因={withdrawal.reason.value} "
                f"({withdrawal.reason.chinese})；原取值={withdrawal.previous_value!r} "
                f"原单={withdrawal.previous_receipt_id}；单据={withdrawal.receipt_id}"
            )


def _append_review_area(lines: list[str], ledger: RevisionLedger) -> None:
    review = ledger.review
    lines.append("-" * 78)
    lines.append(
        f"审校区（information，不动已发值）: {len(review.receipts)} 张单 / "
        f"{len(review.observations)} 条观察"
    )
    for receipt in review.receipts:
        for full_key, observation in receipt.key_obs.items():
            lines.append(
                f"      [审校] {format_key(full_key):28s} = {str(observation.value):>4s} "
                f"<- {receipt.sheet_id} (draft issue={receipt.issue_label or '-'})"
            )
