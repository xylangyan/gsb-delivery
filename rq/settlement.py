"""Purpose-aware acceptance ledger for RQ daily-settlement reports.

This module implements the explicit *per-purpose acceptance mode* that can be
attached to RQ's existing dependency entry point
(``rq.job.Dependency(..., acceptance=PurposeAcceptance(...))``).

The domain is a daily settlement pipeline:

* Store files / upstream items are identified by a **stable prerequisite
  original number** (``original_id``, e.g. ``A``, ``B``, ``C``).
* Every report column is identified by a **column purpose** (``purpose``,
  e.g. ``p``, ``q``).  A requirement is the pair ``(original_id, purpose)``.
* A requirement is accepted in one of two modes:

  - ``AcceptanceMode.SUCCESS_SIGN``: the column must receive the genuine
    **successful warehouse-entry sign** (成功入仓原件签).  A normal RQ job
    finishing successfully (data fetch returned) is **not** enough.
  - ``AcceptanceMode.TERMINAL_FAILURE_BLANK``: the column may be left blank
    against a supervisor-issued **confirmed terminal-failure sign**
    (已确认终败凭据).  A successful warehouse sign also satisfies it (the
    column is then filled from the real original).

Only a sign recorded as ``SignKind.TERMINAL_FAILURE`` counts as a terminal
failure.  Downtime (停机), cancellation (取消), pending retries (还要重试) and
unqueryable status (状态查不到) are recorded as observations but never satisfy
a blank-on-terminal-failure requirement.

All state lives in Redis behind a small key layout, so two processes checking
the same report concurrently observe a single atomic claim (``SET NX``) and
the claim receipt pins the exact immutable sign version(s) that established
eligibility.  Seal batches (封批报表) additionally consume shift-specific team
lead blank-fill tokens (组长补空签); the seal decision maximises the number of
whole reports released, breaks ties by work-order order and is committed and
read back idempotently.

The module only depends on ``redis`` for the ``WatchError`` type; the ledger
talks to any ``redis.Redis``-compatible connection (including the in-process
test double shipped with the test-suite helpers).
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, fields, is_dataclass
from enum import Enum
from itertools import combinations
from typing import Any

from redis.exceptions import WatchError

from .defaults import RQ_KEY_PREFIX

__all__ = [
    'AcceptanceMode',
    'SignKind',
    'OutcomeState',
    'TokenStatus',
    'ReportState',
    'BlockReason',
    'SettlementError',
    'UnknownReportError',
    'UnknownTokenError',
    'InvalidSignCredentialError',
    'SignOff',
    'TokenScope',
    'PurposeRequirement',
    'PurposeAcceptance',
    'ReportSpec',
    'BlankToken',
    'SignUsage',
    'TokenUse',
    'TokenAssignment',
    'BlockedPurpose',
    'ClaimReceipt',
    'ReportAllocation',
    'SealDecision',
    'Evaluation',
    'CheckResult',
    'SealResult',
    'SelectionPlan',
    'ReconciliationReport',
    'SettlementLedger',
    'Ledger',
    'ReportGate',
    'SettlementCoordinator',
    'PurposeLedger',
    'purpose_dependency',
    'solve_seal',
]


# ---------------------------------------------------------------------------
# Enumerations
# ---------------------------------------------------------------------------


class AcceptanceMode(str, Enum):
    """How a ``(original, column purpose)`` requirement is accepted."""

    SUCCESS_SIGN = 'success_sign'
    """Strict: only a genuine successful warehouse-entry sign qualifies."""

    TERMINAL_FAILURE_BLANK = 'terminal_failure_blank'
    """Blank allowed only against a confirmed terminal-failure sign."""


# Readable aliases matching the Chinese domain vocabulary.
REQUIRED_WAREHOUSE_SIGN = AcceptanceMode.SUCCESS_SIGN
BLANK_ON_CONFIRMED_TERMINAL_FAILURE = AcceptanceMode.TERMINAL_FAILURE_BLANK


class SignKind(str, Enum):
    WAREHOUSE_SUCCESS = 'warehouse_success'
    """Supervisor credential for a successful warehouse entry (成功入仓签)."""

    TERMINAL_FAILURE = 'terminal_failure'
    """Supervisor credential for a confirmed terminal failure (已终败签)."""


class OutcomeState(str, Enum):
    """Raw outcome states observed for a prerequisite original."""

    WAREHOUSE_SUCCESS = 'warehouse_success'
    TERMINAL_FAILURE = 'terminal_failure'
    STOPPED = 'stopped'
    """停机 — never a terminal failure for blank-fill."""

    CANCELED = 'canceled'
    """取消 — never a terminal failure for blank-fill."""

    RETRYING = 'retrying'
    """还要重试 — not terminal yet."""

    UNKNOWN = 'unknown'
    """状态已经查不到 — cannot be treated as terminal failure."""


NON_TERMINAL_STATES: frozenset[OutcomeState] = frozenset(
    {OutcomeState.STOPPED, OutcomeState.CANCELED, OutcomeState.RETRYING, OutcomeState.UNKNOWN}
)


class TokenStatus(str, Enum):
    AVAILABLE = 'available'
    ASSIGNED = 'assigned'


class ReportState(str, Enum):
    REGISTERED = 'registered'
    DEFERRED = 'deferred'
    CLAIMED = 'claimed'


class BlockReason(str, Enum):
    MISSING_WAREHOUSE_SIGN = 'missing_warehouse_sign'
    MISSING_TERMINAL_FAILURE = 'missing_terminal_failure'
    MISSING_BLANK_TOKEN = 'missing_blank_token'
    TOKEN_SCOPE_MISMATCH = 'token_scope_mismatch'
    ALREADY_CLAIMED = 'already_claimed'


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class SettlementError(Exception):
    """Base class for settlement ledger errors."""


class UnknownReportError(SettlementError):
    pass


class UnknownTokenError(SettlementError):
    pass


class InvalidSignCredentialError(SettlementError):
    """Raised when a claimed terminal-failure credential is not a confirmed
    terminal failure (e.g. it reports stop/cancel/retry/unknown)."""


# ---------------------------------------------------------------------------
# Serialization helpers
# ---------------------------------------------------------------------------


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=_json_default)


def _json_default(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value):
        return value.to_dict()  # type: ignore[attr-defined]
    if isinstance(value, (set, frozenset)):
        return sorted(value, key=str)
    raise TypeError(f'Object of type {type(value).__name__} is not JSON serializable')


def _loads(raw: Any) -> Any:
    if raw is None:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode('utf-8')
    if isinstance(raw, str):
        return json.loads(raw)
    return raw


def _text(raw: Any) -> str:
    if isinstance(raw, bytes):
        return raw.decode('utf-8')
    return str(raw)


@dataclass(frozen=True)
class SignOff:
    """An immutable, versioned supervisor sign document (固定签单).

    The pair ``(sign_id, version)`` identifies the exact fixed version that a
    claim receipt pins.  Re-registering the same ``sign_id`` is a no-op and
    returns the stored record, so retries never create a second version.
    """

    sign_id: str
    original_id: str
    kind: SignKind
    credential: str
    version: int = 1
    issued_by: str = 'supervisor'
    issued_at: float = 0.0
    detail: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.sign_id:
            raise ValueError('sign_id is required')
        if not self.original_id:
            raise ValueError('original_id is required')
        if not self.credential or not str(self.credential).strip():
            raise InvalidSignCredentialError(
                f'{self.kind.value} sign for original {self.original_id!r} requires an exact credential'
            )
        if self.kind is SignKind.TERMINAL_FAILURE:
            state = self.detail.get('state')
            if state is not None and OutcomeState(state) not in (
                OutcomeState.TERMINAL_FAILURE,
            ):
                raise InvalidSignCredentialError(
                    f'credential for {self.original_id!r} reports non-terminal state {state!r}; '
                    'only a confirmed terminal failure may blank a column'
                )
            if self.detail.get('confirmed') is False:
                raise InvalidSignCredentialError(
                    f'credential for {self.original_id!r} is not confirmed as terminal failure'
                )

    @property
    def is_success(self) -> bool:
        return self.kind is SignKind.WAREHOUSE_SUCCESS

    @property
    def is_terminal_failure(self) -> bool:
        return self.kind is SignKind.TERMINAL_FAILURE

    def to_dict(self) -> dict[str, Any]:
        return {
            'sign_id': self.sign_id,
            'original_id': self.original_id,
            'kind': self.kind.value,
            'credential': self.credential,
            'version': self.version,
            'issued_by': self.issued_by,
            'issued_at': self.issued_at,
            'detail': self.detail,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SignOff:
        return cls(
            sign_id=data['sign_id'],
            original_id=data['original_id'],
            kind=SignKind(data['kind']),
            credential=data['credential'],
            version=int(data.get('version', 1)),
            issued_by=data.get('issued_by', 'supervisor'),
            issued_at=float(data.get('issued_at', 0.0) or 0.0),
            detail=dict(data.get('detail') or {}),
        )

    def to_json(self) -> str:
        return _dumps(self.to_dict())


@dataclass(frozen=True)
class TokenScope:
    """The exact ``(original, report, column purpose)`` a blank token may
    be assigned to."""

    original_id: str
    report_id: str
    purpose: str

    def matches(self, original_id: str, report_id: str, purpose: str) -> bool:
        return (
            self.original_id == original_id
            and self.report_id == report_id
            and self.purpose == purpose
        )

    def to_dict(self) -> dict[str, str]:
        return {
            'original_id': self.original_id,
            'report_id': self.report_id,
            'purpose': self.purpose,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, str]) -> TokenScope:
        return cls(
            original_id=data['original_id'],
            report_id=data['report_id'],
            purpose=data['purpose'],
        )


@dataclass(frozen=True)
class PurposeRequirement:
    """One report column use against one stable prerequisite original."""

    original_id: str
    purpose: str
    acceptance: AcceptanceMode = AcceptanceMode.TERMINAL_FAILURE_BLANK
    rq_job_id: str | None = None
    requires_blank_token: bool = False

    def slot_key(self) -> tuple[str, str]:
        return (self.original_id, self.purpose)

    def to_dict(self) -> dict[str, Any]:
        return {
            'original_id': self.original_id,
            'purpose': self.purpose,
            'acceptance': self.acceptance.value,
            'rq_job_id': self.rq_job_id,
            'requires_blank_token': self.requires_blank_token,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PurposeRequirement:
        return cls(
            original_id=data['original_id'],
            purpose=data['purpose'],
            acceptance=AcceptanceMode(data.get('acceptance', AcceptanceMode.TERMINAL_FAILURE_BLANK.value)),
            rq_job_id=data.get('rq_job_id'),
            requires_blank_token=bool(data.get('requires_blank_token', False)),
        )


@dataclass(frozen=True)
class PurposeAcceptance:
    """Serializable per-purpose acceptance plan attached to an RQ
    ``Dependency``.

    This is the explicit mode on the existing dependency entry point.  When a
    job carries one, RQ keeps it deferred and the settlement ledger decides
    eligibility from signed evidence instead of raw RQ job status.
    """

    requirements: tuple[PurposeRequirement, ...]
    namespace: str = 'default'
    report_id: str | None = None
    batch_id: str | None = None
    queue: str | None = None
    job_id: str | None = None
    order: int = 0
    key_prefix: str | None = None
    job_serializer: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            'requirements': [r.to_dict() for r in self.requirements],
            'namespace': self.namespace,
            'report_id': self.report_id,
            'batch_id': self.batch_id,
            'queue': self.queue,
            'job_id': self.job_id,
            'order': self.order,
            'key_prefix': self.key_prefix,
            'job_serializer': self.job_serializer,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PurposeAcceptance:
        if isinstance(data, str):
            data = json.loads(data)
        return cls(
            requirements=tuple(PurposeRequirement.from_dict(r) for r in data.get('requirements', [])),
            namespace=data.get('namespace', 'default'),
            report_id=data.get('report_id'),
            batch_id=data.get('batch_id'),
            queue=data.get('queue'),
            job_id=data.get('job_id'),
            order=int(data.get('order', 0) or 0),
            key_prefix=data.get('key_prefix'),
            job_serializer=data.get('job_serializer'),
        )


@dataclass(frozen=True)
class ReportSpec:
    """A registered report candidate (报表) with its ordered column uses."""

    report_id: str
    order: int
    requirements: tuple[PurposeRequirement, ...]
    batch_id: str | None = None
    queue: str | None = None
    job_id: str | None = None
    title: str | None = None
    job_serializer: str | None = None

    def token_slots(self) -> tuple[PurposeRequirement, ...]:
        return tuple(r for r in self.requirements if r.requires_blank_token)

    def to_dict(self) -> dict[str, Any]:
        return {
            'report_id': self.report_id,
            'order': self.order,
            'requirements': [r.to_dict() for r in self.requirements],
            'batch_id': self.batch_id,
            'queue': self.queue,
            'job_id': self.job_id,
            'title': self.title,
            'job_serializer': self.job_serializer,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ReportSpec:
        return cls(
            report_id=data['report_id'],
            order=int(data['order']),
            requirements=tuple(PurposeRequirement.from_dict(r) for r in data.get('requirements', [])),
            batch_id=data.get('batch_id'),
            queue=data.get('queue'),
            job_id=data.get('job_id'),
            title=data.get('title'),
            job_serializer=data.get('job_serializer'),
        )

    def to_json(self) -> str:
        return _dumps(self.to_dict())


@dataclass(frozen=True)
class BlankToken:
    """A shift-specific team-lead blank-fill sign (组长补空签).

    One token can be核给 (assigned to) exactly one ``(original, report,
    purpose)`` scope listed in ``allowed_scopes``.
    """

    token_id: str
    allowed_scopes: tuple[TokenScope, ...]
    shift: str = ''
    issued_by: str = 'team_lead'
    credential: str = ''
    batch_id: str | None = None

    def __post_init__(self) -> None:
        if not self.token_id:
            raise ValueError('token_id is required')
        if not self.allowed_scopes:
            raise ValueError(f'blank token {self.token_id!r} must declare at least one allowed scope')

    def allows(self, original_id: str, report_id: str, purpose: str) -> bool:
        return any(s.matches(original_id, report_id, purpose) for s in self.allowed_scopes)

    def to_dict(self) -> dict[str, Any]:
        return {
            'token_id': self.token_id,
            'allowed_scopes': [s.to_dict() for s in self.allowed_scopes],
            'shift': self.shift,
            'issued_by': self.issued_by,
            'credential': self.credential,
            'batch_id': self.batch_id,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BlankToken:
        return cls(
            token_id=data['token_id'],
            allowed_scopes=tuple(TokenScope.from_dict(s) for s in data.get('allowed_scopes', [])),
            shift=data.get('shift', ''),
            issued_by=data.get('issued_by', 'team_lead'),
            credential=data.get('credential', ''),
            batch_id=data.get('batch_id'),
        )

    def to_json(self) -> str:
        return _dumps(self.to_dict())


@dataclass(frozen=True)
class SignUsage:
    """The exact fixed sign version that satisfied one column purpose."""

    original_id: str
    purpose: str
    acceptance: str
    sign_id: str
    sign_version: int
    kind: str
    credential: str
    via: str

    def to_dict(self) -> dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SignUsage:
        return cls(**{f.name: data[f.name] for f in fields(cls)})


@dataclass(frozen=True)
class TokenUse:
    """A blank token assigned to one purpose inside a claim/decision."""

    token_id: str
    original_id: str
    report_id: str
    purpose: str
    decision_id: str

    def to_dict(self) -> dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TokenUse:
        return cls(**{f.name: data[f.name] for f in fields(cls)})


# Backwards-readable alias.
TokenAssignment = TokenUse


@dataclass(frozen=True)
class BlockedPurpose:
    original_id: str
    purpose: str
    acceptance: str
    reason: str
    detail: str = ''
    observed_states: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            'original_id': self.original_id,
            'purpose': self.purpose,
            'acceptance': self.acceptance,
            'reason': self.reason,
            'detail': self.detail,
            'observed_states': list(self.observed_states),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BlockedPurpose:
        return cls(
            original_id=data['original_id'],
            purpose=data['purpose'],
            acceptance=data['acceptance'],
            reason=data['reason'],
            detail=data.get('detail', ''),
            observed_states=tuple(data.get('observed_states', [])),
        )


@dataclass(frozen=True)
class ClaimReceipt:
    """The idempotent claim receipt (领取回条) for one report.

    ``usages`` pins the exact sign versions that made every purpose eligible;
    ``token_uses`` records the blank tokens consumed by a sealed batch.
    """

    receipt_id: str
    report_id: str
    sequence: int
    created_at: float
    usages: tuple[SignUsage, ...]
    token_uses: tuple[TokenUse, ...] = ()
    decision_id: str | None = None
    rq_job_id: str | None = None
    namespace: str = 'default'
    version: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            'receipt_id': self.receipt_id,
            'report_id': self.report_id,
            'sequence': self.sequence,
            'created_at': self.created_at,
            'usages': [u.to_dict() for u in self.usages],
            'token_uses': [t.to_dict() for t in self.token_uses],
            'decision_id': self.decision_id,
            'rq_job_id': self.rq_job_id,
            'namespace': self.namespace,
            'version': self.version,
        }

    def to_json(self) -> str:
        return _dumps(self.to_dict())

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ClaimReceipt:
        return cls(
            receipt_id=data['receipt_id'],
            report_id=data['report_id'],
            sequence=int(data['sequence']),
            created_at=float(data.get('created_at', 0.0) or 0.0),
            usages=tuple(SignUsage.from_dict(u) for u in data.get('usages', [])),
            token_uses=tuple(TokenUse.from_dict(t) for t in data.get('token_uses', [])),
            decision_id=data.get('decision_id'),
            rq_job_id=data.get('rq_job_id'),
            namespace=data.get('namespace', 'default'),
            version=int(data.get('version', 1)),
        )


@dataclass(frozen=True)
class ReportAllocation:
    report_id: str
    order: int
    receipt: ClaimReceipt

    def to_dict(self) -> dict[str, Any]:
        return {'report_id': self.report_id, 'order': self.order, 'receipt': self.receipt.to_dict()}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ReportAllocation:
        return cls(
            report_id=data['report_id'],
            order=int(data['order']),
            receipt=ClaimReceipt.from_dict(data['receipt']),
        )


@dataclass(frozen=True)
class SealDecision:
    """The immutable result of one batch seal (封批决定)."""

    decision_id: str
    batch_id: str
    sequence: int
    sealed_at: float
    selected: tuple[str, ...]
    allocations: tuple[ReportAllocation, ...]
    assignments: tuple[TokenUse, ...]
    candidate_count: int
    tie_break: str = 'max_whole_reports_then_work_order'

    def to_dict(self) -> dict[str, Any]:
        return {
            'decision_id': self.decision_id,
            'batch_id': self.batch_id,
            'sequence': self.sequence,
            'sealed_at': self.sealed_at,
            'selected': list(self.selected),
            'allocations': [a.to_dict() for a in self.allocations],
            'assignments': [a.to_dict() for a in self.assignments],
            'candidate_count': self.candidate_count,
            'tie_break': self.tie_break,
        }

    def to_json(self) -> str:
        return _dumps(self.to_dict())

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SealDecision:
        return cls(
            decision_id=data['decision_id'],
            batch_id=data['batch_id'],
            sequence=int(data['sequence']),
            sealed_at=float(data.get('sealed_at', 0.0) or 0.0),
            selected=tuple(data.get('selected', [])),
            allocations=tuple(ReportAllocation.from_dict(a) for a in data.get('allocations', [])),
            assignments=tuple(TokenUse.from_dict(a) for a in data.get('assignments', [])),
            candidate_count=int(data.get('candidate_count', 0)),
            tie_break=data.get('tie_break', 'max_whole_reports_then_work_order'),
        )


@dataclass
class Evaluation:
    report_id: str
    ready: bool
    blocked: list[BlockedPurpose]
    usages: list[SignUsage] = field(default_factory=list)
    token_uses: list[TokenUse] = field(default_factory=list)
    receipt: ClaimReceipt | None = None

    @property
    def blocking_purposes(self) -> list[BlockedPurpose]:
        return self.blocked


@dataclass
class CheckResult:
    report_id: str
    ready: bool
    receipt: ClaimReceipt | None
    blocked: list[BlockedPurpose]
    already_claimed: bool = False

    @property
    def blocking_purposes(self) -> list[BlockedPurpose]:
        return self.blocked


@dataclass(frozen=True)
class SlotAssignment:
    requirement: PurposeRequirement
    token: BlankToken


@dataclass(frozen=True)
class SelectionPlan:
    """Solver output: the chosen reports (work-order order) and the exact
    token assignment for every token-backed purpose."""

    selected: tuple[ReportSpec, ...]
    assignments: Mapping[str, tuple[SlotAssignment, ...]]
    feasible_subset_size: int

    def assignment_for(self, report_id: str) -> tuple[SlotAssignment, ...]:
        return self.assignments.get(report_id, ())


@dataclass
class SealResult:
    batch_id: str
    decision: SealDecision | None
    created: bool
    plan: SelectionPlan | None = None
    reason: str = ''


@dataclass
class ReconciliationReport:
    namespace: str
    decisions: int = 0
    claims: int = 0
    tokens_assigned: int = 0
    reports: int = 0
    issues: list[str] = field(default_factory=list)
    promoted: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.issues

    def to_dict(self) -> dict[str, Any]:
        return {
            'namespace': self.namespace,
            'decisions': self.decisions,
            'claims': self.claims,
            'tokens_assigned': self.tokens_assigned,
            'reports': self.reports,
            'issues': self.issues,
            'promoted': self.promoted,
            'ok': self.ok,
        }


# ---------------------------------------------------------------------------
# Allocation solver
# ---------------------------------------------------------------------------


def _bipartite_match(
    slots: Sequence[tuple[ReportSpec, PurposeRequirement]], tokens: Sequence[BlankToken]
) -> dict[int, int] | None:
    """Match each slot (left) to a distinct token (right) whose scope covers
    the slot.  Returns ``{slot_index: token_index}`` or ``None``."""
    # Edges slot -> token indexes.
    edges: list[list[int]] = []
    for report, requirement in slots:
        edge = [
            ti
            for ti, token in enumerate(tokens)
            if token.allows(requirement.original_id, report.report_id, requirement.purpose)
        ]
        if not edge:
            return None
        edges.append(edge)

    match_token_to_slot: dict[int, int] = {}

    def augment(slot_index: int, seen: set[int]) -> bool:
        for token_index in edges[slot_index]:
            if token_index in seen:
                continue
            seen.add(token_index)
            owner = match_token_to_slot.get(token_index)
            if owner is None or augment(owner, seen):
                match_token_to_slot[token_index] = slot_index
                return True
        return False

    for slot_index in range(len(slots)):
        if not augment(slot_index, set()):
            return None

    return {slot_index: token_index for token_index, slot_index in match_token_to_slot.items()}


def solve_seal(candidates: Sequence[ReportSpec], tokens: Sequence[BlankToken]) -> SelectionPlan:
    """Choose the feasible group releasing the most whole reports.

    A report is selectable only when every one of its token-backed column
    uses can be matched injectively to a blank token whose scope explicitly
    covers ``(original, report, purpose)``.  Non-token requirements are
    assumed already evidence-satisfied by the caller (see
    :meth:`SettlementLedger.seal_batch`).

    Tie breaking: equal-sized feasible groups are compared by work-order
    order; candidates are sorted by ``(order, report_id)`` and subsets are
    enumerated in lexicographic index order from largest size downward, so
    the first feasible subset is the required winner.
    """
    ordered = sorted(candidates, key=lambda r: (r.order, r.report_id))
    token_list = list(tokens)
    n = len(ordered)

    for size in range(n, -1, -1):
        for combo in combinations(range(n), size):
            chosen = [ordered[i] for i in combo]
            slots: list[tuple[ReportSpec, PurposeRequirement]] = []
            for report in chosen:
                for requirement in report.token_slots():
                    slots.append((report, requirement))
            matching = _bipartite_match(slots, token_list) if slots else {}
            if matching is None:
                continue
            assignments: dict[str, list[SlotAssignment]] = {r.report_id: [] for r in chosen}
            for slot_index, token_index in matching.items():
                report, requirement = slots[slot_index]
                assignments[report.report_id].append(
                    SlotAssignment(requirement=requirement, token=token_list[token_index])
                )
            return SelectionPlan(
                selected=tuple(chosen),
                assignments={rid: tuple(items) for rid, items in assignments.items()},
                feasible_subset_size=size,
            )

    # size == 0 always reaches here with an empty plan.
    return SelectionPlan(selected=(), assignments={}, feasible_subset_size=0)


# ---------------------------------------------------------------------------
# Ledger
# ---------------------------------------------------------------------------


class SettlementLedger:
    """Redis-backed purpose acceptance ledger.

    Args:
        connection: A ``redis.Redis`` (or compatible) connection.  The ledger
            only uses simple string/hash/set/zset/list commands plus
            ``WATCH/MULTI/EXEC`` pipelines.
        namespace: Logical ledger name; all keys are scoped so multiple
            ledgers can share one Redis database.
        key_prefix: RQ key prefix (defaults to ``rq`` / ``RQ_KEY_PREFIX``).
        clock: Zero-argument callable returning epoch seconds (tests inject
            a fixed clock).
    """

    def __init__(
        self,
        connection: Any,
        namespace: str = 'default',
        key_prefix: str | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.conn = connection
        self.namespace = namespace
        self.key_prefix = key_prefix or RQ_KEY_PREFIX
        self._clock = clock
        self._base = f'{self.key_prefix}:settlement:{namespace}'

    # -- key layout -------------------------------------------------------

    def k(self, *parts: str) -> str:
        return ':'.join((self._base, *parts))

    def _seq_key(self) -> str:
        return self.k('seq')

    def _events_key(self) -> str:
        return self.k('events')

    def _report_key(self, report_id: str) -> str:
        return self.k('report', report_id)

    def _report_tokens_key(self, report_id: str) -> str:
        return self.k('report-tokens', report_id)

    def _reports_order_key(self) -> str:
        return self.k('reports:order')

    def _claim_key(self, report_id: str) -> str:
        return self.k('claim', report_id)

    def _history_key(self, report_id: str) -> str:
        return self.k('history:report', report_id)

    def _original_signs_key(self, original_id: str) -> str:
        return self.k('original', original_id, 'signs')

    def _original_history_key(self, original_id: str) -> str:
        return self.k('history:original', original_id)

    def _outcomes_key(self, original_id: str) -> str:
        return self.k('outcomes', original_id)

    def _signs_hash_key(self) -> str:
        return self.k('signs')

    def _token_key(self, token_id: str) -> str:
        return self.k('token', token_id)

    def _batch_key(self, batch_id: str) -> str:
        return self.k('batch', batch_id)

    def _batch_reports_key(self, batch_id: str) -> str:
        return self.k('batch', batch_id, 'reports')

    def _batch_tokens_key(self, batch_id: str) -> str:
        return self.k('batch', batch_id, 'tokens')

    def _batch_history_key(self, batch_id: str) -> str:
        return self.k('history:batch', batch_id)

    def _token_account_key(self, batch_id: str) -> str:
        return self.k('token-account', batch_id)

    def _decision_key(self, batch_id: str) -> str:
        return self.k('decision', batch_id)

    def _batches_index_key(self) -> str:
        return self.k('batches:index')

    def _rq_sequence_key(self, job_id: str) -> str:
        return self.k('rq-sequence', job_id)

    # -- events / sequence ------------------------------------------------

    def _next_sequence(self) -> int:
        return int(self.conn.incr(self._seq_key()))

    def _make_event(self, kind: str, **data: Any) -> dict[str, Any]:
        return {'seq': self._next_sequence(), 'at': self._clock(), 'kind': kind, **data}

    def _append_event(
        self,
        event: Mapping[str, Any],
        *,
        report_id: str | None = None,
        original_id: str | None = None,
        batch_id: str | None = None,
        job_id: str | None = None,
        pipeline: Any = None,
    ) -> dict[str, Any]:
        payload = _dumps(dict(event))
        conn = pipeline if pipeline is not None else self.conn
        conn.rpush(self._events_key(), payload)
        if report_id is not None:
            conn.rpush(self._history_key(report_id), payload)
        if original_id is not None:
            conn.rpush(self._original_history_key(original_id), payload)
        if batch_id is not None:
            conn.rpush(self._batch_history_key(batch_id), payload)
        if job_id is not None:
            conn.rpush(self._rq_sequence_key(job_id), payload)
        return dict(event)

    def history(self, report_id: str) -> list[dict[str, Any]]:
        """Return the ordered audit timeline for one report."""
        return [_loads(raw) for raw in self.conn.lrange(self._history_key(report_id), 0, -1)]

    def original_history(self, original_id: str) -> list[dict[str, Any]]:
        return [_loads(raw) for raw in self.conn.lrange(self._original_history_key(original_id), 0, -1)]

    def batch_history(self, batch_id: str) -> list[dict[str, Any]]:
        return [_loads(raw) for raw in self.conn.lrange(self._batch_history_key(batch_id), 0, -1)]

    def rq_sequence(self, job_id: str) -> list[dict[str, Any]]:
        """Return the recorded RQ-side lifecycle sequence for a linked job.

        Ledger claim events routed to the same job key are excluded; only
        ``rq.event`` observations (created/deferred/queued/started/...) are
        returned, in recorded sequence order.
        """
        return [
            event
            for raw in self.conn.lrange(self._rq_sequence_key(job_id), 0, -1)
            if (event := _loads(raw)) is not None and event.get('kind') == 'rq.event'
        ]

    def events(self) -> list[dict[str, Any]]:
        return [_loads(raw) for raw in self.conn.lrange(self._events_key(), 0, -1)]

    def record_rq_event(
        self,
        job_id: str,
        stage: str,
        *,
        report_id: str | None = None,
        status: str | None = None,
        detail: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record an actual RQ lifecycle observation (created/deferred/queued/
        started/finished/failed/...) into the audit sequence."""
        event = self._make_event(
            'rq.event',
            job_id=job_id,
            stage=stage,
            status=status,
            detail=dict(detail or {}),
        )
        return self._append_event(event, report_id=report_id, job_id=job_id)

    # -- signs / evidence -------------------------------------------------

    def register_sign(self, sign: SignOff) -> SignOff:
        """Persist an immutable fixed sign.  Same ``sign_id`` returns the
        already-stored version unchanged."""
        existing_raw = self.conn.hget(self._signs_hash_key(), sign.sign_id)
        if existing_raw is not None:
            return SignOff.from_dict(_loads(existing_raw))

        self.conn.hset(self._signs_hash_key(), sign.sign_id, sign.to_json())
        self.conn.sadd(self._original_signs_key(sign.original_id), sign.sign_id)
        event = self._make_event(
            'sign.registered',
            sign_id=sign.sign_id,
            original_id=sign.original_id,
            sign_kind=sign.kind.value,
            version=sign.version,
            credential=sign.credential,
            issued_by=sign.issued_by,
        )
        self._append_event(event, original_id=sign.original_id)
        # Fan the same fixed event (same sequence/payload) into the timeline
        # of every registered report that has a column use on this original,
        # so each report's history shows the exact signs it consumed.
        payload = _dumps(event)
        for spec in self.list_reports():
            if any(requirement.original_id == sign.original_id for requirement in spec.requirements):
                self.conn.rpush(self._history_key(spec.report_id), payload)
        return sign

    def record_warehouse_sign(
        self,
        original_id: str,
        credential: str | Mapping[str, Any],
        *,
        sign_id: str | None = None,
        version: int | None = None,
        issued_by: str = 'supervisor',
        detail: Mapping[str, Any] | None = None,
    ) -> SignOff:
        """Register the supervisor's exact successful warehouse-entry sign
        (成功入仓原件签) for a prerequisite original."""
        credential_text = credential if isinstance(credential, str) else _dumps(dict(credential))
        sign = SignOff(
            sign_id=sign_id or f'WH-SIGN-{original_id}-{uuid.uuid4().hex[:10]}',
            original_id=original_id,
            kind=SignKind.WAREHOUSE_SUCCESS,
            credential=credential_text,
            version=self._next_version(original_id) if version is None else version,
            issued_by=issued_by,
            issued_at=self._clock(),
            detail=dict(detail or {}),
        )
        return self.register_sign(sign)

    def record_terminal_failure(
        self,
        original_id: str,
        credential: str | Mapping[str, Any],
        *,
        sign_id: str | None = None,
        version: int | None = None,
        issued_by: str = 'supervisor',
        detail: Mapping[str, Any] | None = None,
    ) -> SignOff:
        """Register the supervisor's exact *confirmed terminal-failure*
        credential (已终败凭据).

        Credentials carrying a non-terminal state (stopped/canceled/
        retrying/unknown) or ``confirmed=False`` are rejected.
        """
        credential_text = credential if isinstance(credential, str) else _dumps(dict(credential))
        merged_detail = dict(detail or {})
        if isinstance(credential, Mapping):
            merged_detail.setdefault('state', credential.get('state', OutcomeState.TERMINAL_FAILURE.value))
            merged_detail.setdefault('confirmed', credential.get('confirmed', True))
        else:
            merged_detail.setdefault('state', OutcomeState.TERMINAL_FAILURE.value)
            merged_detail.setdefault('confirmed', True)
        sign = SignOff(
            sign_id=sign_id or f'TF-SIGN-{original_id}-{uuid.uuid4().hex[:10]}',
            original_id=original_id,
            kind=SignKind.TERMINAL_FAILURE,
            credential=credential_text,
            version=self._next_version(original_id) if version is None else version,
            issued_by=issued_by,
            issued_at=self._clock(),
            detail=merged_detail,
        )
        return self.register_sign(sign)

    def record_outcome(
        self,
        original_id: str,
        state: OutcomeState | str,
        *,
        credential: str | Mapping[str, Any] | None = None,
        observed_by: str = 'supervisor',
        detail: Mapping[str, Any] | None = None,
    ) -> SignOff | None:
        """Record a raw outcome observation.

        ``warehouse_success`` / ``terminal_failure`` create the matching fixed
        sign; every non-terminal state (停机/取消/重试中/查不到) is only kept
        as an observation and can never satisfy a blank-fill requirement.
        """
        outcome = OutcomeState(state)
        payload_detail = dict(detail or {})
        if credential is not None and isinstance(credential, Mapping):
            payload_detail.update({k: v for k, v in credential.items() if k in ('state', 'confirmed', 'receipt_no')})
        event = self._make_event(
            'outcome.observed',
            original_id=original_id,
            state=outcome.value,
            observed_by=observed_by,
            credential=(
                credential
                if isinstance(credential, str)
                else (_dumps(dict(credential)) if credential else None)
            ),
            detail=payload_detail,
        )
        self.conn.hset(
            self._outcomes_key(original_id),
            mapping={outcome.value: _dumps(event)},
        )
        self._append_event(event, original_id=original_id)

        if outcome is OutcomeState.WAREHOUSE_SUCCESS:
            if credential is None:
                raise InvalidSignCredentialError(
                    f'warehouse success outcome for {original_id!r} requires the exact entry credential'
                )
            return self.record_warehouse_sign(
                original_id, credential, issued_by=observed_by, detail=payload_detail
            )
        if outcome is OutcomeState.TERMINAL_FAILURE:
            if credential is None:
                raise InvalidSignCredentialError(
                    f'terminal failure outcome for {original_id!r} requires the exact failure credential'
                )
            return self.record_terminal_failure(
                original_id, credential, issued_by=observed_by, detail=payload_detail
            )
        return None

    def record_non_terminal_outcome(
        self,
        original_id: str,
        state: OutcomeState | str,
        *,
        detail: Mapping[str, Any] | None = None,
        credential: str | None = None,
    ) -> None:
        """Explicitly record 停机/取消/还要重试/状态查不到 for an original."""
        outcome = OutcomeState(state)
        if outcome not in NON_TERMINAL_STATES:
            raise ValueError(f'{outcome.value} is a terminal state; use record_outcome/record_*_sign')
        self.record_outcome(original_id, outcome, credential=credential, detail=detail)

    def _next_version(self, original_id: str) -> int:
        signs = self.signs_for(original_id)
        return max((s.version for s in signs), default=0) + 1

    def signs_for(self, original_id: str) -> list[SignOff]:
        raw_ids = self.conn.smembers(self._original_signs_key(original_id))
        sign_ids = {_text(raw) for raw in raw_ids}
        if not sign_ids:
            return []
        raws = self.conn.hmget(self._signs_hash_key(), *sign_ids)
        signs = [SignOff.from_dict(_loads(raw)) for raw in raws if raw is not None]
        signs.sort(key=lambda s: (s.version, s.sign_id))
        return signs

    def outcome_states(self, original_id: str) -> list[str]:
        raw = self.conn.hgetall(self._outcomes_key(original_id))
        return sorted(_text(k) for k in raw.keys())

    def qualifying_sign(self, requirement: PurposeRequirement) -> tuple[SignOff, str] | None:
        """Return the fixed sign that satisfies a requirement and the route.

        Strict mode only accepts a warehouse-success sign.  Blank mode accepts
        a warehouse-success sign first (real data fills the column), otherwise
        the latest confirmed terminal-failure sign (column left blank).
        """
        signs = self.signs_for(requirement.original_id)
        success = [s for s in signs if s.kind is SignKind.WAREHOUSE_SUCCESS]
        if requirement.acceptance is AcceptanceMode.SUCCESS_SIGN:
            return (success[-1], 'warehouse_success') if success else None

        if success:
            return success[-1], 'warehouse_success'
        failures = [s for s in signs if s.kind is SignKind.TERMINAL_FAILURE]
        if failures:
            return failures[-1], 'terminal_failure_blank'
        return None

    # -- reports ----------------------------------------------------------

    def register_report(self, spec: ReportSpec) -> ReportSpec:
        existing = self.get_report(spec.report_id)
        if existing is not None:
            return existing
        self.conn.hset(
            self._report_key(spec.report_id),
            mapping={
                'spec': spec.to_json(),
                'state': ReportState.DEFERRED.value,
                'order': str(spec.order),
            },
        )
        self.conn.zadd(self._reports_order_key(), {spec.report_id: float(spec.order)})
        if spec.batch_id:
            self.conn.sadd(self._batch_reports_key(spec.batch_id), spec.report_id)
        event = self._make_event(
            'report.registered',
            report_id=spec.report_id,
            order=spec.order,
            batch_id=spec.batch_id,
            requirements=[r.to_dict() for r in spec.requirements],
        )
        self._append_event(event, report_id=spec.report_id, batch_id=spec.batch_id)
        return spec

    def get_report(self, report_id: str) -> ReportSpec | None:
        raw = self.conn.hget(self._report_key(report_id), 'spec')
        if raw is None:
            return None
        return ReportSpec.from_dict(_loads(raw))

    def require_report(self, report_id: str) -> ReportSpec:
        spec = self.get_report(report_id)
        if spec is None:
            raise UnknownReportError(f'Unknown report {report_id!r} in ledger {self.namespace!r}')
        return spec

    def list_reports(self, batch_id: str | None = None) -> list[ReportSpec]:
        members = [_text(m) for m in self.conn.zrange(self._reports_order_key(), 0, -1)]
        reports = [spec for rid in members if (spec := self.get_report(rid)) is not None]
        if batch_id is not None:
            reports = [r for r in reports if r.batch_id == batch_id]
        return reports

    def report_state(self, report_id: str) -> str | None:
        raw = self.conn.hget(self._report_key(report_id), 'state')
        return _text(raw) if raw is not None else None

    # -- tokens -----------------------------------------------------------

    def register_token(self, token: BlankToken) -> BlankToken:
        if self.conn.hget(self._token_key(token.token_id), 'spec') is not None:
            return token
        self.conn.hset(
            self._token_key(token.token_id),
            mapping={'spec': token.to_json(), 'status': TokenStatus.AVAILABLE.value},
        )
        if token.batch_id:
            self.conn.sadd(self._batch_tokens_key(token.batch_id), token.token_id)
        event = self._make_event(
            'token.registered',
            token_id=token.token_id,
            shift=token.shift,
            scopes=[s.to_dict() for s in token.allowed_scopes],
            batch_id=token.batch_id,
        )
        self._append_event(event, batch_id=token.batch_id)
        return token

    def get_token(self, token_id: str) -> BlankToken | None:
        raw = self.conn.hget(self._token_key(token_id), 'spec')
        if raw is None:
            return None
        return BlankToken.from_dict(_loads(raw))

    def token_state(self, token_id: str) -> dict[str, str]:
        data = self.conn.hgetall(self._token_key(token_id))
        return {_text(key): _text(value) for key, value in data.items()}

    def list_tokens(self, batch_id: str) -> list[BlankToken]:
        ids = {_text(t) for t in self.conn.smembers(self._batch_tokens_key(batch_id))}
        tokens = [self.get_token(tid) for tid in ids]
        return [t for t in tokens if t is not None]

    def _token_assignment(self, report_id: str, purpose: str) -> TokenUse | None:
        raw = self.conn.hget(self._report_tokens_key(report_id), purpose)
        return TokenUse.from_dict(_loads(raw)) if raw is not None else None

    # -- evaluation & claim ----------------------------------------------

    def evaluate(self, spec: ReportSpec) -> Evaluation:
        """Pure acceptance evaluation against current ledger evidence."""
        blocked: list[BlockedPurpose] = []
        usages: list[SignUsage] = []
        token_uses: list[TokenUse] = []

        for requirement in spec.requirements:
            qualified = self.qualifying_sign(requirement)
            if qualified is None:
                if requirement.acceptance is AcceptanceMode.SUCCESS_SIGN:
                    reason = BlockReason.MISSING_WAREHOUSE_SIGN.value
                    detail = 'strict column requires the genuine successful warehouse-entry sign'
                else:
                    reason = BlockReason.MISSING_TERMINAL_FAILURE.value
                    detail = 'no confirmed terminal-failure sign (non-terminal states do not count)'
                blocked.append(
                    BlockedPurpose(
                        original_id=requirement.original_id,
                        purpose=requirement.purpose,
                        acceptance=requirement.acceptance.value,
                        reason=reason,
                        detail=detail,
                        observed_states=tuple(self.outcome_states(requirement.original_id)),
                    )
                )
                continue

            sign, via = qualified
            usage = SignUsage(
                original_id=requirement.original_id,
                purpose=requirement.purpose,
                acceptance=requirement.acceptance.value,
                sign_id=sign.sign_id,
                sign_version=sign.version,
                kind=sign.kind.value,
                credential=sign.credential,
                via=via,
            )
            # The sign evidence is independently satisfied and is always
            # recorded; the blank token is a separate authorization gate.
            usages.append(usage)

            if requirement.requires_blank_token:
                assignment = self._token_assignment(spec.report_id, requirement.purpose)
                if assignment is None:
                    blocked.append(
                        BlockedPurpose(
                            original_id=requirement.original_id,
                            purpose=requirement.purpose,
                            acceptance=requirement.acceptance.value,
                            reason=BlockReason.MISSING_BLANK_TOKEN.value,
                            detail='sealed-batch blank purpose needs an assigned team-lead blank token',
                        )
                    )
                    continue
                token_uses.append(assignment)

        existing = self.get_claim(spec.report_id)
        ready = not blocked
        return Evaluation(
            report_id=spec.report_id,
            ready=ready,
            blocked=blocked,
            usages=usages,
            token_uses=token_uses,
            receipt=existing if ready else None,
        )

    def get_claim(self, report_id: str) -> ClaimReceipt | None:
        raw = self.conn.get(self._claim_key(report_id))
        return ClaimReceipt.from_dict(_loads(raw)) if raw is not None else None

    def _write_claim(
        self,
        spec: ReportSpec,
        usages: Sequence[SignUsage],
        token_uses: Sequence[TokenUse],
        *,
        decision_id: str | None,
    ) -> tuple[ClaimReceipt, bool]:
        """Atomically create the report claim via ``SET NX``.

        Returns ``(receipt, created)``; when a racing caller won, the stored
        receipt is returned with ``created=False`` and no state is rewritten.
        """
        sequence = self._next_sequence()
        receipt = ClaimReceipt(
            receipt_id=f'RCP-{spec.report_id}-{sequence}',
            report_id=spec.report_id,
            sequence=sequence,
            created_at=self._clock(),
            usages=tuple(usages),
            token_uses=tuple(token_uses),
            decision_id=decision_id,
            rq_job_id=spec.job_id,
            namespace=self.namespace,
        )
        claim_key = self._claim_key(spec.report_id)
        won = self.conn.set(claim_key, receipt.to_json(), nx=True)
        if not won:
            return self.get_claim(spec.report_id), False  # type: ignore[return-value]

        self.conn.hset(
            self._report_key(spec.report_id),
            mapping={
                'state': ReportState.CLAIMED.value,
                'claim_seq': str(sequence),
                'decision_id': decision_id or '',
            },
        )
        event = self._make_event(
            'report.claimed',
            report_id=spec.report_id,
            receipt_id=receipt.receipt_id,
            sequence=sequence,
            decision_id=decision_id,
            rq_job_id=spec.job_id,
            signs=[u.to_dict() for u in receipt.usages],
            tokens=[t.to_dict() for t in receipt.token_uses],
        )
        self._append_event(event, report_id=spec.report_id, batch_id=spec.batch_id, job_id=spec.job_id)
        return receipt, True

    def check_report(self, report_id: str, *, promote: bool = True) -> CheckResult:
        """Check one report against the ledger and atomically claim it when
        eligible.

        Concurrent calls for the same ``report_id`` produce at most one claim
        receipt/task; losers read back the winner's receipt.  Blocked checks
        are appended to the audit timeline with the exact stuck purposes.
        """
        spec = self.require_report(report_id)

        existing = self.get_claim(report_id)
        if existing is not None:
            return CheckResult(report_id, True, existing, [], already_claimed=True)

        evaluation = self.evaluate(spec)
        if not evaluation.ready:
            event = self._make_event(
                'check.blocked',
                report_id=report_id,
                blocked=[b.to_dict() for b in evaluation.blocked],
            )
            self._append_event(event, report_id=report_id, batch_id=spec.batch_id)
            return CheckResult(report_id, False, None, evaluation.blocked)

        receipt, created = self._write_claim(
            spec, evaluation.usages, evaluation.token_uses, decision_id=None
        )
        if created and promote and spec.job_id:
            self.promote_rq_job(spec, receipt)
        return CheckResult(report_id, True, receipt, [], already_claimed=not created)

    # Semantic alias used by callers that think of the operation as a claim.
    def claim_report(self, report_id: str, *, promote: bool = True) -> CheckResult:
        return self.check_report(report_id, promote=promote)

    def advance_due(
        self,
        batch_id: str | None = None,
        report_ids: Sequence[str] | None = None,
        *,
        promote: bool = True,
    ) -> list[CheckResult]:
        """Re-evaluate waiting reports after evidence/sign arrival and advance
        every now-eligible (non-seal) report.  Seal-batch reports are driven
        by :meth:`seal_batch`; already-claimed reports are read back."""
        if report_ids is None:
            specs = self.list_reports(batch_id=batch_id)
            report_ids = [s.report_id for s in specs]
        results: list[CheckResult] = []
        for report_id in report_ids:
            spec = self.get_report(report_id)
            if spec is None:
                continue
            if spec.batch_id is not None and not self.get_claim(report_id):
                # Sealed-batch reports move only through an atomic seal decision.
                results.append(
                    CheckResult(
                        report_id,
                        False,
                        None,
                        [
                            BlockedPurpose(
                                original_id='',
                                purpose='',
                                acceptance='',
                                reason=BlockReason.MISSING_BLANK_TOKEN.value,
                                detail='seal batch reports are advanced by seal_batch()',
                            )
                        ],
                    )
                )
                continue
            results.append(self.check_report(report_id, promote=promote))
        return results

    def check_acceptance(self, plan: PurposeAcceptance, job: Any | None = None) -> CheckResult:
        """Ledger-side predicate used by ``Job.dependencies_are_met`` for
        purpose-aware dependencies.  Auto-registers a transient report spec
        so plan-only usage still produces an auditable timeline."""
        report_id = plan.report_id or (getattr(job, 'id', None) if job is not None else None)
        if not report_id:
            raise SettlementError('PurposeAcceptance requires report_id or a linked Job')
        spec = self.get_report(report_id)
        if spec is None:
            origin = getattr(job, 'origin', None) if job is not None else None
            spec = ReportSpec(
                report_id=report_id,
                order=plan.order,
                requirements=tuple(plan.requirements),
                batch_id=plan.batch_id,
                queue=plan.queue or origin,
                job_id=plan.job_id or (getattr(job, 'id', None) if job is not None else None),
                job_serializer=plan.job_serializer,
            )
            self.register_report(spec)
        return self.check_report(report_id, promote=False)

    # -- RQ job promotion --------------------------------------------------

    def promote_rq_job(self, spec: ReportSpec, receipt: ClaimReceipt) -> str:
        """Move the linked RQ report job from DEFERRED through the RQ Ready
        registry onto its queue exactly once.

        Returns a short status string.  All RQ state transitions use RQ's own
        WATCH/MULTI machinery and job-status guards, so repeated calls and
        concurrent callers cannot push duplicate queue entries.
        """
        job_id = spec.job_id or receipt.rq_job_id
        if not job_id:
            return 'no_linked_job'

        from rq.job import Job, JobStatus
        from rq.registry import ReadyJobRegistry

        try:
            job = Job.fetch(job_id, connection=self.conn, serializer=spec.job_serializer)
        except Exception as exc:  # NoSuchJobError / connection issues
            self._append_event(
                self._make_event('rq.promote_error', job_id=job_id, error=type(exc).__name__, detail=str(exc)),
                report_id=spec.report_id,
                job_id=job_id,
            )
            return f'job_missing:{type(exc).__name__}'

        status = job.get_status(refresh=False)
        qname = spec.queue or job.origin or 'default'

        if status in (
            JobStatus.QUEUED,
            JobStatus.STARTED,
            JobStatus.FINISHED,
            JobStatus.FAILED,
            JobStatus.CANCELED,
            JobStatus.STOPPED,
            JobStatus.SCHEDULED,
            JobStatus.RATE_LIMITED,
        ):
            if status is JobStatus.QUEUED:
                self._clear_rq_dependent_links(job)
            self.record_rq_event(
                job_id, f'rq.{status.value}', report_id=spec.report_id, status=status.value
            )
            return f'already_{status.value}'

        if status == JobStatus.DEFERRED:
            self._move_deferred_to_ready(job, qname, spec)
            self.record_rq_event(
                job_id, 'rq.ready_to_enqueue', report_id=spec.report_id, status=JobStatus.READY_TO_ENQUEUE.value
            )

        ready_registry = ReadyJobRegistry(
            name=qname,
            connection=self.conn,
            job_class=type(job),
            serializer=spec.job_serializer or job.serializer,
        )
        enqueued = ready_registry.enqueue_jobs([job_id])
        if enqueued:
            self._clear_rq_dependent_links(job)
            self.record_rq_event(job_id, 'rq.enqueued', report_id=spec.report_id, status=JobStatus.QUEUED.value)
            return 'promoted'

        self.record_rq_event(job_id, 'rq.ready_staged', report_id=spec.report_id)
        return 'ready_staged'

    def _clear_rq_dependent_links(self, job: Any) -> None:
        """Remove the promoted report from its RQ fetch jobs' dependents sets.

        Ledger acceptance (sign arrival/seal) drives promotion for purpose
        jobs, not RQ parent completion.  Clearing the reverse dependency
        links mirrors what ``Queue.move_dependents_to_ready`` does when it
        moves a dependent, so a later sweep of a linked fetch job cannot
        re-stage the already-queued report.  The Job-side status guard in
        ``Job._purpose_acceptance_is_met`` is the second line of defense.
        """
        from rq.job import Job

        for dependency_id in getattr(job, '_dependency_ids', []) or []:
            try:
                self.conn.srem(Job.dependents_key_for(dependency_id), job.id)
            except Exception:  # noqa: BLE001 - cleanup must not fail a claim
                pass

    def _move_deferred_to_ready(self, job: Any, qname: str, spec: ReportSpec) -> None:
        from rq.job import JobStatus
        from rq.registry import DeferredJobRegistry, ReadyJobRegistry

        deferred = DeferredJobRegistry(
            name=qname, connection=self.conn, job_class=type(job), serializer=job.serializer
        )
        ready = ReadyJobRegistry(
            name=qname, connection=self.conn, job_class=type(job), serializer=job.serializer
        )
        while True:
            try:
                with self.conn.pipeline() as pipe:
                    pipe.watch(deferred.key, ready.key, job.key)
                    current = pipe.hget(job.key, 'status')
                    current_status = JobStatus(_text(current)) if current else None
                    if current_status != JobStatus.DEFERRED:
                        pipe.unwatch()
                        return
                    pipe.multi()
                    deferred.remove(job, pipeline=pipe)
                    job.set_status(JobStatus.READY_TO_ENQUEUE, pipeline=pipe)
                    ready.add(job, pipeline=pipe)
                    pipe.execute()
                return
            except WatchError:
                continue

    # -- seal batches ------------------------------------------------------

    def register_batch(self, batch_id: str, *, meta: Mapping[str, Any] | None = None) -> None:
        self.conn.sadd(self._batches_index_key(), batch_id)
        self.conn.hset(
            self._batch_key(batch_id),
            mapping={'batch_id': batch_id, 'state': 'open', 'meta': _dumps(dict(meta or {}))},
        )
        event = self._make_event('batch.registered', batch_id=batch_id, meta=dict(meta or {}))
        self._append_event(event, batch_id=batch_id)

    def get_decision(self, batch_id: str) -> SealDecision | None:
        raw = self.conn.get(self._decision_key(batch_id))
        return SealDecision.from_dict(_loads(raw)) if raw is not None else None

    def seal_batch(
        self,
        batch_id: str,
        *,
        token_ids: Sequence[str] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> SealResult:
        """Run (or read back) the atomic seal decision for a batch.

        Repeated or concurrent calls return the already-committed decision
        without consuming tokens or creating duplicate claims/tasks.
        """
        existing = self.get_decision(batch_id)
        if existing is not None:
            return SealResult(batch_id=batch_id, decision=existing, created=False)

        self.conn.sadd(self._batches_index_key(), batch_id)

        specs = self.list_reports(batch_id=batch_id)
        if token_ids is None:
            token_ids = [_text(t) for t in self.conn.smembers(self._batch_tokens_key(batch_id))]
        tokens: list[BlankToken] = []
        for token_id in token_ids:
            token = self.get_token(token_id)
            if token is None:
                raise UnknownTokenError(f'Unknown blank token {token_id!r} for batch {batch_id!r}')
            tokens.append(token)

        evaluations: dict[str, Evaluation] = {}
        candidates: list[ReportSpec] = []
        blocked_summary: dict[str, list[BlockedPurpose]] = {}
        for spec in specs:
            evaluation = self.evaluate(spec)
            evaluations[spec.report_id] = evaluation
            evidence_blocked = [b for b in evaluation.blocked if b.reason != BlockReason.MISSING_BLANK_TOKEN.value]
            if evidence_blocked:
                blocked_summary[spec.report_id] = evidence_blocked
                event = self._make_event(
                    'batch.candidate_blocked',
                    batch_id=batch_id,
                    report_id=spec.report_id,
                    blocked=[b.to_dict() for b in evidence_blocked],
                )
                self._append_event(event, report_id=spec.report_id, batch_id=batch_id)
            else:
                candidates.append(spec)

        plan = solve_seal(candidates, tokens)
        if not plan.selected:
            event = self._make_event(
                'batch.seal_empty',
                batch_id=batch_id,
                candidates=[r.report_id for r in candidates],
                blocked={rid: [b.to_dict() for b in blocks] for rid, blocks in blocked_summary.items()},
            )
            self._append_event(event, batch_id=batch_id)
            return SealResult(
                batch_id=batch_id,
                decision=None,
                created=False,
                plan=plan,
                reason='no_feasible_whole_report',
            )

        try:
            decision, created = self._commit_seal(
                batch_id, plan, evaluations, candidate_count=len(specs), clock=clock
            )
        except WatchError:
            # A concurrent sealer committed first; read back its decision.
            existing = self.get_decision(batch_id)
            if existing is not None:
                return SealResult(batch_id=batch_id, decision=existing, created=False)
            raise

        if not created:
            return SealResult(batch_id=batch_id, decision=decision, created=False, plan=plan)

        # Promote linked RQ jobs after the decision is durable.  Promotion is
        # idempotent and reconciled later by reconcile().
        for allocation in decision.allocations:
            spec = next(r for r in plan.selected if r.report_id == allocation.report_id)
            if spec.job_id:
                self.promote_rq_job(spec, allocation.receipt)

        return SealResult(batch_id=batch_id, decision=decision, created=True, plan=plan)

    def _commit_seal(
        self,
        batch_id: str,
        plan: SelectionPlan,
        evaluations: Mapping[str, Evaluation],
        *,
        candidate_count: int,
        clock: Callable[[], float] | None = None,
    ) -> tuple[SealDecision, bool]:
        now = (clock or self._clock)()
        decision_sequence = self._next_sequence()
        decision_id = f'DEC-{batch_id}-{decision_sequence}'

        # Allocate claim/event sequences before the watched transaction so the
        # committed records carry stable monotonic numbers.
        claim_sequences = {spec.report_id: self._next_sequence() for spec in plan.selected}

        assignments: list[TokenUse] = []
        allocations: list[ReportAllocation] = []
        claim_payloads: dict[str, tuple[ClaimReceipt, str]] = {}
        event_payloads: list[tuple[dict[str, Any], list[str]]] = []

        for spec in plan.selected:
            slot_assignments = plan.assignment_for(spec.report_id)
            evaluation = evaluations[spec.report_id]
            token_uses: list[TokenUse] = []
            for slot_assignment in slot_assignments:
                requirement = slot_assignment.requirement
                token = slot_assignment.token
                use = TokenUse(
                    token_id=token.token_id,
                    original_id=requirement.original_id,
                    report_id=spec.report_id,
                    purpose=requirement.purpose,
                    decision_id=decision_id,
                )
                token_uses.append(use)
                assignments.append(use)

            sequence = claim_sequences[spec.report_id]
            receipt = ClaimReceipt(
                receipt_id=f'RCP-{spec.report_id}-{sequence}',
                report_id=spec.report_id,
                sequence=sequence,
                created_at=now,
                usages=tuple(evaluation.usages),
                token_uses=tuple(token_uses),
                decision_id=decision_id,
                rq_job_id=spec.job_id,
                namespace=self.namespace,
            )
            claim_payloads[spec.report_id] = (receipt, receipt.to_json())
            allocations.append(ReportAllocation(report_id=spec.report_id, order=spec.order, receipt=receipt))

            claimed_event = {
                'seq': self._next_sequence(),
                'at': now,
                'kind': 'report.claimed',
                'report_id': spec.report_id,
                'receipt_id': receipt.receipt_id,
                'sequence': sequence,
                'decision_id': decision_id,
                'rq_job_id': spec.job_id,
                'signs': [u.to_dict() for u in receipt.usages],
                'tokens': [t.to_dict() for t in receipt.token_uses],
            }
            event_payloads.append((claimed_event, [self._history_key(spec.report_id), self._events_key()]))

        seal_event = {
            'seq': self._next_sequence(),
            'at': now,
            'kind': 'batch.sealed',
            'batch_id': batch_id,
            'decision_id': decision_id,
            'sequence': decision_sequence,
            'selected': [r.report_id for r in plan.selected],
            'assignments': [a.to_dict() for a in assignments],
            'candidate_count': candidate_count,
        }
        event_payloads.append(
            (seal_event, [self._batch_history_key(batch_id), self._events_key()])
        )

        decision = SealDecision(
            decision_id=decision_id,
            batch_id=batch_id,
            sequence=decision_sequence,
            sealed_at=now,
            selected=tuple(r.report_id for r in plan.selected),
            allocations=tuple(allocations),
            assignments=tuple(assignments),
            candidate_count=candidate_count,
        )

        decision_key = self._decision_key(batch_id)
        watched = [decision_key]
        for use in assignments:
            watched.append(self._token_key(use.token_id))
        for spec in plan.selected:
            watched.append(self._claim_key(spec.report_id))
            watched.append(self._report_key(spec.report_id))

        with self.conn.pipeline() as pipe:
            pipe.watch(*watched)
            if pipe.get(decision_key) is not None:
                pipe.unwatch()
                existing = self.get_decision(batch_id)
                assert existing is not None
                return existing, False
            for spec in plan.selected:
                if pipe.get(self._claim_key(spec.report_id)) is not None:
                    pipe.unwatch()
                    raise WatchError(f'claim for {spec.report_id} appeared while sealing {batch_id}')

            pipe.multi()
            pipe.set(decision_key, decision.to_json())
            pipe.hset(
                self._batch_key(batch_id),
                mapping={'state': 'sealed', 'decision_id': decision_id, 'sealed_at': str(now)},
            )
            for use in assignments:
                token_key = self._token_key(use.token_id)
                pipe.hset(
                    token_key,
                    mapping={
                        'status': TokenStatus.ASSIGNED.value,
                        'assigned_report': use.report_id,
                        'assigned_purpose': use.purpose,
                        'assigned_original': use.original_id,
                        'decision_id': decision_id,
                    },
                )
                pipe.hset(self._token_account_key(batch_id), use.token_id, _dumps(use.to_dict()))
                pipe.hset(
                    self._report_tokens_key(use.report_id),
                    use.purpose,
                    _dumps(use.to_dict()),
                )
            for report_id, (receipt, payload) in claim_payloads.items():
                pipe.set(self._claim_key(report_id), payload)
                pipe.hset(
                    self._report_key(report_id),
                    mapping={
                        'state': ReportState.CLAIMED.value,
                        'claim_seq': str(receipt.sequence),
                        'decision_id': decision_id,
                    },
                )
            for event, target_keys in event_payloads:
                payload = _dumps(event)
                for target_key in target_keys:
                    pipe.rpush(target_key, payload)
            pipe.execute()

        return decision, True

    # -- reconciliation ---------------------------------------------------

    def all_batch_ids(self) -> list[str]:
        return [_text(b) for b in self.conn.smembers(self._batches_index_key())]

    def reconcile(self, batch_id: str | None = None, *, promote: bool = True) -> ReconciliationReport:
        """Cross-check decisions, claim receipts, token accounts and RQ jobs.

        When ``promote`` is true, claimed reports whose linked RQ job never
        reached the queue are promoted through the idempotent RQ path.
        """
        report = ReconciliationReport(namespace=self.namespace)
        batch_ids = [batch_id] if batch_id else self.all_batch_ids()
        seen_claims: set[str] = set()
        seen_token_assignments: dict[str, str] = {}

        for bid in batch_ids:
            decision = self.get_decision(bid)
            if decision is None:
                continue
            report.decisions += 1
            for use in decision.assignments:
                report.tokens_assigned += 1
                if use.token_id in seen_token_assignments:
                    report.issues.append(
                        f'token {use.token_id} assigned twice: '
                        f'{seen_token_assignments[use.token_id]} and {decision.decision_id}'
                    )
                seen_token_assignments[use.token_id] = decision.decision_id

                token_raw = self.conn.hget(self._token_key(use.token_id), 'status')
                if _text(token_raw) != TokenStatus.ASSIGNED.value:
                    report.issues.append(f'token {use.token_id} ledger status is not assigned')
                account_raw = self.conn.hget(self._token_account_key(bid), use.token_id)
                if account_raw is None:
                    report.issues.append(f'token account missing assignment for {use.token_id}')
                else:
                    account_use = TokenUse.from_dict(_loads(account_raw))
                    if account_use != use:
                        report.issues.append(f'token account mismatch for {use.token_id}')

            for allocation in decision.allocations:
                rid = allocation.report_id
                claim = self.get_claim(rid)
                if claim is None:
                    report.issues.append(f'decision {decision.decision_id} selected {rid} without claim receipt')
                    continue
                if claim.receipt_id != allocation.receipt.receipt_id:
                    report.issues.append(f'{rid} claim receipt does not match decision allocation')
                if claim.decision_id != decision.decision_id:
                    report.issues.append(f'{rid} claim decision_id {claim.decision_id} != {decision.decision_id}')
                if rid in seen_claims:
                    report.issues.append(f'report {rid} has claims in multiple decisions')
                seen_claims.add(rid)

        for spec in self.list_reports():
            report.reports += 1
            claim = self.get_claim(spec.report_id)
            if claim is not None:
                report.claims += 1
                if promote and spec.job_id:
                    status = self._rq_job_status(spec.job_id)
                    if status in ('deferred', 'ready_to_enqueue', None):
                        try:
                            action = self.promote_rq_job(spec, claim)
                            report.promoted.append(f'{spec.report_id}:{action}')
                        except Exception as exc:  # noqa: BLE001
                            report.issues.append(f'promote {spec.report_id} failed: {type(exc).__name__}: {exc}')

        return report

    def _rq_job_status(self, job_id: str) -> str | None:
        try:
            from rq.job import Job

            job = Job.fetch(job_id, connection=self.conn)
            return job.get_status(refresh=False).value
        except Exception:  # noqa: BLE001
            return None

    # -- vocabulary aliases ----------------------------------------------

    def evaluate_report(self, report_id: str) -> Evaluation:
        """Evaluate a registered report by id (see :meth:`evaluate`)."""
        return self.evaluate(self.require_report(report_id))

    def audit_trail(self, report_id: str) -> list[dict[str, Any]]:
        """Alias for :meth:`history`."""
        return self.history(report_id)

    def add_sign(self, sign: SignOff) -> SignOff:
        """Alias for :meth:`register_sign`."""
        return self.register_sign(sign)


# Short alias for callers that think of the component as the ledger itself.
Ledger = SettlementLedger

# Domain-oriented aliases for the same Redis-backed acceptance coordinator.
ReportGate = SettlementLedger
SettlementCoordinator = SettlementLedger
PurposeLedger = SettlementLedger


def purpose_dependency(
    requirements: Sequence[PurposeRequirement],
    *,
    namespace: str = 'default',
    report_id: str | None = None,
    jobs: Sequence[Any] = (),
    batch_id: str | None = None,
    queue: str | None = None,
    job_id: str | None = None,
    order: int = 0,
    key_prefix: str | None = None,
    job_serializer: str | None = None,
    **dependency_kwargs: Any,
) -> Any:
    """Build the existing RQ ``Dependency`` entry with the purpose-acceptance
    mode enabled.

    ``jobs`` optionally links classic RQ fetch jobs (their sequence is recorded
    for audit); the acceptance decision itself always comes from the ledger.
    """
    from .job import Dependency

    plan = PurposeAcceptance(
        requirements=tuple(requirements),
        namespace=namespace,
        report_id=report_id,
        batch_id=batch_id,
        queue=queue,
        job_id=job_id,
        order=order,
        key_prefix=key_prefix,
        job_serializer=job_serializer,
    )
    return Dependency(jobs=list(jobs), acceptance=plan, **dependency_kwargs)

