"""Resumable ingestion of candump volumes with XOR checksum recovery.

A bench recorder hands over ``candump`` logs in volumes. Sampled frames
are occasionally missing from a volume, but the same log also carries
checksum frames emitted by the recorder. Each checksum frame states that
the bitwise XOR of the raw values of a set of samples equals a checksum
value. When the checksums plus the directly recorded samples determine a
sample uniquely, it is delivered even though its own frame was never
recorded.

The caller selects, from an existing DBC, the signal column of the
sampled frame and the checksum value signal of the checksum frame. For
every frame the caller supplies the original log line number and the
sample number. Every checksum additionally lists the sample numbers it
covers.

All values of one checksum group in one capture use the same width of
unsigned integer signal, since the checksum is the bitwise XOR of their
raw codes. Published values are converted with the DBC conversion of the
sample's own signal. Captures and checksum groups are accounted for
separately.

The core is :class:`Warehouse`. A submission is atomic: either every
frame in it is accepted, or a :class:`ConflictError` is raised naming the
original log lines which together witness the contradiction, and neither
the resume progress nor any previously delivered result is changed.
"""

from __future__ import annotations

import copy
import enum
import json
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .errors import Error

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from .database import Database
    from .database.can.message import Message
    from .database.can.signal import Signal

__all__ = [
    'ConflictError',
    'FrameRecord',
    'IngestResult',
    'RecoveredValue',
    'SampleRecord',
    'SampleResult',
    'SealedSample',
    'Status',
    'Volume',
    'Warehouse',
    'deliver',
]

STATE_VERSION = 1


class ConflictError(Error):
    """A submission contradicts accepted data or is contradictory itself.

    ``witness_lines`` holds the original log line numbers which together
    prove the contradiction, in ascending order.
    """

    def __init__(self, message: str, witness_lines: Iterable[int]) -> None:
        super().__init__(message)
        self.witness_lines: tuple[int, ...] = tuple(sorted(set(witness_lines)))


class Status(str, enum.Enum):
    """How the value of a sample was obtained."""

    DIRECT = 'direct'
    RECOVERED = 'recovered'
    MISSING = 'missing'


@dataclass(frozen=True)
class FrameRecord:
    """One candump line belonging to a capture.

    ``line_number`` is the original line number in the volume and
    ``data`` is the raw CAN payload.

    For a sampled frame, set ``sample_number`` and leave
    ``checksum_samples`` as ``None``. For a checksum frame, set
    ``checksum_samples`` to the sample numbers the checksum covers;
    ``sample_number`` is then optional bookkeeping for the checksum frame
    itself.
    """

    line_number: int
    data: bytes
    sample_number: int | None = None
    checksum_samples: tuple[int, ...] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, 'data', bytes(self.data))
        if self.checksum_samples is not None:
            object.__setattr__(self, 'checksum_samples',
                               tuple(int(n) for n in self.checksum_samples))

    @property
    def is_checksum(self) -> bool:
        return self.checksum_samples is not None

    @classmethod
    def sample(cls, line_number: int, sample_number: int,
               data: bytes) -> FrameRecord:
        """A directly recorded sample frame."""

        return cls(line_number=line_number,
                   data=data,
                   sample_number=sample_number)

    @classmethod
    def checksum(cls, line_number: int, data: bytes,
                 covers: Iterable[int]) -> FrameRecord:
        """A checksum frame covering ``covers`` sample numbers."""

        return cls(line_number=line_number,
                   data=data,
                   checksum_samples=tuple(covers))


@dataclass(frozen=True)
class Volume:
    """One delivery of a capture, identified by its delivery number."""

    capture: str
    delivery_number: int
    frames: tuple[FrameRecord, ...]
    group: str = 'default'

    def __post_init__(self) -> None:
        object.__setattr__(self, 'frames', tuple(self.frames))


@dataclass(frozen=True)
class SampleRecord:
    """A sampled frame after decoding through the sample signal."""

    sample_number: int
    raw_value: int
    line_number: int


@dataclass(frozen=True)
class ChecksumRecord:
    """A checksum frame after decoding through the checksum signal."""

    line_number: int
    checksum_value: int
    sample_numbers: tuple[int, ...]


@dataclass(frozen=True)
class RecoveredValue:
    """One original line supporting a delivered sample value.

    ``line_number`` is a sample line when ``sample_number`` is not
    ``None`` and a checksum line otherwise. ``raw_value`` is the direct
    raw reading or the checksum value.
    """

    line_number: int
    sample_number: int | None
    raw_value: int | None
    status: Status


@dataclass(frozen=True)
class SampleResult:
    """The delivered state of one sample."""

    sample_number: int
    status: Status
    line_number: int | None
    raw_value: int | None
    value: int | float | None
    provenance: tuple[int, ...] = ()
    evidence: tuple[RecoveredValue, ...] = ()

    def __post_init__(self) -> None:
        # Provide the vocabulary the storefront uses, without a second
        # source of truth for the values.
        if self.status is Status.RECOVERED:
            object.__setattr__(self, 'source', 'checksum')
        elif self.status is Status.DIRECT:
            object.__setattr__(self, 'source', 'direct')
        else:
            object.__setattr__(self, 'source', 'sealed')

    @property
    def direct(self) -> bool:
        return self.status is Status.DIRECT

    @property
    def recovered(self) -> bool:
        return self.status is Status.RECOVERED

    @property
    def missing(self) -> bool:
        return self.status is Status.MISSING

    @property
    def lines(self) -> tuple[int, ...]:
        """The original lines needed to re-check this sample."""

        return self.provenance


@dataclass(frozen=True)
class SealedSample:
    """A sample made final by sealing up to a sample number."""

    sample_number: int
    status: Status
    line_number: int | None
    raw_value: int | None
    value: int | float | None
    provenance: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        if self.status is Status.RECOVERED:
            object.__setattr__(self, 'source', 'checksum')
        elif self.status is Status.DIRECT:
            object.__setattr__(self, 'source', 'direct')
        else:
            object.__setattr__(self, 'source', 'sealed')

    @property
    def direct(self) -> bool:
        return self.status is Status.DIRECT

    @property
    def recovered(self) -> bool:
        return self.status is Status.RECOVERED

    @property
    def missing(self) -> bool:
        return self.status is Status.MISSING

    @property
    def lines(self) -> tuple[int, ...]:
        return self.provenance


@dataclass(frozen=True)
class IngestResult:
    """The outcome of an accepted submission."""

    capture: str
    delivery_number: int
    group: str = 'default'
    replayed: bool = False
    changed: tuple[SampleResult, ...] = ()
    sealed: tuple[SealedSample, ...] = ()

    @property
    def results(self) -> tuple[SampleResult, ...]:
        return self.changed


def deliver(result: IngestResult) -> tuple[SampleResult, ...]:
    """Return the changed samples of an accepted submission."""

    return result.changed


def _require_uint(signal: Signal, what: str) -> None:
    if signal.is_signed or signal.is_float:
        raise ValueError(f'{what} signal "{signal.name}" must be an unsigned '
                         f'integer signal')


class _Group:
    """All accepted facts about one capture/checksum group."""

    def __init__(self,
                 sample_message: Message,
                 sample_signal: Signal,
                 checksum_message: Message,
                 checksum_signal: Signal,
                 capture: str = '',
                 group: str = 'default') -> None:
        _require_uint(sample_signal, 'Sample')
        _require_uint(checksum_signal, 'Checksum')
        if sample_signal.length != checksum_signal.length:
            raise ValueError(
                f'Sample signal "{sample_signal.name}" and checksum signal '
                f'"{checksum_signal.name}" must have the same width, not '
                f'{sample_signal.length} and {checksum_signal.length} bits')

        self.capture = capture
        self.group = group
        self.sample_message = sample_message
        self.sample_signal = sample_signal
        self.checksum_message = checksum_message
        self.checksum_signal = checksum_signal
        self.width = sample_signal.length
        self.mask = (1 << self.width) - 1

        self.samples: dict[int, SampleRecord] = {}
        self.checksums: dict[int, ChecksumRecord] = {}
        self.sealed: dict[int, SealedSample] = {}
        self.sealed_through: int | None = None
        self.last_delivery_number: int | None = None
        self.last_delivery_digest: str | None = None

    def _sample_lines(self) -> set[int]:
        return {record.line_number for record in self.samples.values()}

    def _checksum_lines(self) -> set[int]:
        return set(self.checksums)

    # %% Decoding

    def _decode_value(self, message: Message, signal: Signal,
                      data: bytes, what: str) -> int:
        decoded = message.decode(data,
                                 decode_choices=False,
                                 scaling=False,
                                 allow_truncated=False,
                                 allow_excess=False)
        if not isinstance(decoded, dict):
            raise ValueError(f'{what} frame must be a simple message')

        value = decoded.get(signal.name)
        if value is None:
            raise ValueError(f'Signal "{signal.name}" is missing from the '
                             f'decoded {what.lower()} frame')
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f'Signal "{signal.name}" decoded to a '
                             f'non-numeric value')
        if int(value) != value:
            raise ValueError(f'Signal "{signal.name}" decoded to a '
                             f'non-integer value')

        raw = int(value)
        if raw < 0 or raw > self.mask:
            raise ValueError(
                f'Signal "{signal.name}" decoded to {raw}, outside the '
                f'unsigned {self.width}-bit range')
        return raw

    def decode_sample(self, data: bytes) -> int:
        return self._decode_value(self.sample_message,
                                  self.sample_signal,
                                  data,
                                  'Sample')

    def decode_checksum(self, data: bytes) -> int:
        return self._decode_value(self.checksum_message,
                                  self.checksum_signal,
                                  data,
                                  'Checksum')

    def publish(self, raw_value: int) -> int | float:
        value = self.sample_signal.conversion.raw_to_scaled(
            raw_value, decode_choices=False)
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise ValueError(
                f'Sample signal "{self.sample_signal.name}" published a '
                f'non-numeric value')
        return value

    # %% Solving

    def solve(self) -> _Solution:
        return _solve(self.samples.values(),
                      self.checksums.values(),
                      self.sealed.values(),
                      self.mask)

    def _evidence(self,
                  provenance: Iterable[int]) -> tuple[RecoveredValue, ...]:
        by_line = {record.line_number: record
                   for record in self.samples.values()}
        result = []
        for line_number in provenance:
            record = by_line.get(line_number)
            if record is not None:
                result.append(RecoveredValue(line_number,
                                             record.sample_number,
                                             record.raw_value,
                                             Status.DIRECT))
                continue
            checksum = self.checksums.get(line_number)
            if checksum is not None:
                result.append(RecoveredValue(line_number,
                                             None,
                                             checksum.checksum_value,
                                             Status.RECOVERED))
        return tuple(result)

    def result(self, sample_number: int,
               solution: _Solution | None = None) -> SampleResult | None:
        """Return the delivered value of a sample, if determined."""

        sealed = self.sealed.get(sample_number)
        if sealed is not None:
            return SampleResult(sample_number=sealed.sample_number,
                                status=sealed.status,
                                line_number=sealed.line_number,
                                raw_value=sealed.raw_value,
                                value=sealed.value,
                                provenance=sealed.provenance,
                                evidence=self._evidence(sealed.provenance))

        if solution is None:
            solution = self.solve()

        determined = solution.values.get(sample_number)
        if determined is None:
            return None

        raw_value, provenance = determined
        direct = self.samples.get(sample_number)
        status = Status.DIRECT if direct is not None else Status.RECOVERED
        line_number = (direct.line_number if direct is not None
                       else (provenance[0] if provenance else None))

        return SampleResult(sample_number=sample_number,
                            status=status,
                            line_number=line_number,
                            raw_value=raw_value,
                            value=self.publish(raw_value),
                            provenance=provenance,
                            evidence=self._evidence(provenance))

    # %% Queries

    def sample_numbers(self) -> set[int]:
        numbers = set(self.samples)
        for checksum in self.checksums.values():
            numbers.update(checksum.sample_numbers)
        numbers.update(self.sealed)
        return numbers

    def results(self) -> tuple[SampleResult, ...]:
        solution = self.solve()
        result = []

        for sample_number in sorted(self.sample_numbers()):
            value = self.result(sample_number, solution)
            if value is not None:
                result.append(value)

        return tuple(result)

    def sealed_results(self) -> tuple[SealedSample, ...]:
        return tuple(self.sealed[n] for n in sorted(self.sealed))

    # %% Sealing

    def seal(self, through: int) -> tuple[SealedSample, ...]:
        if through < 0:
            raise ValueError('The seal sample number must be non-negative')

        if self.sealed_through is not None and through <= self.sealed_through:
            return ()

        solution = self.solve()
        new: list[SealedSample] = []

        for sample_number in sorted(self.sample_numbers()):
            if sample_number > through or sample_number in self.sealed:
                continue

            direct = self.samples.get(sample_number)
            determined = solution.values.get(sample_number)

            if determined is None:
                sealed = SealedSample(sample_number=sample_number,
                                      status=Status.MISSING,
                                      line_number=None,
                                      raw_value=None,
                                      value=None)
            else:
                raw_value, provenance = determined
                sealed = SealedSample(
                    sample_number=sample_number,
                    status=(Status.DIRECT if direct is not None
                            else Status.RECOVERED),
                    line_number=(direct.line_number if direct is not None
                                 else (provenance[0] if provenance else None)),
                    raw_value=raw_value,
                    value=self.publish(raw_value),
                    provenance=provenance)

            self.sealed[sample_number] = sealed
            new.append(sealed)

        self.sealed_through = through
        self.prune()
        return tuple(new)

    # %% Pruning

    def prune(self) -> None:
        """Drop facts which cannot affect an open sample.

        A checksum is retained exactly when it belongs to a connected
        component, linked through shared samples, which contains a sample
        beyond the seal. Such a checksum may still constrain an open
        sample even if all of its own samples are sealed, which is what
        keeps a checksum received before the seal effective afterwards.
        Direct readings in a retained component are kept; readings which
        only belonged to settled components are dropped. Deliveries are
        reduced to the last accepted number and its digest. The resume
        state therefore does not grow with volumes which have already
        been settled and are unrelated to open samples.
        """

        if self.sealed_through is None:
            return

        open_samples = {n for n in self.sample_numbers()
                        if n > self.sealed_through}

        sample_to_lines: dict[int, list[int]] = {}
        for checksum in self.checksums.values():
            for sample_number in checksum.sample_numbers:
                sample_to_lines.setdefault(sample_number, []).append(
                    checksum.line_number)

        relevant_lines: set[int] = set()
        relevant_samples: set[int] = set(open_samples)
        queue = [line_number
                 for sample_number in open_samples
                 for line_number in sample_to_lines.get(sample_number, ())]

        while queue:
            line_number = queue.pop()
            if line_number in relevant_lines:
                continue
            relevant_lines.add(line_number)
            checksum = self.checksums[line_number]
            for sample_number in checksum.sample_numbers:
                if sample_number in relevant_samples:
                    continue
                relevant_samples.add(sample_number)
                queue.extend(sample_to_lines.get(sample_number, ()))

        relevant_samples.update(open_samples)

        self.checksums = {
            line_number: checksum
            for line_number, checksum in self.checksums.items()
            if line_number in relevant_lines
        }
        self.samples = {
            sample_number: record
            for sample_number, record in self.samples.items()
            if sample_number in relevant_samples
        }

    # %% Persistence

    def to_dict(self) -> dict[str, Any]:
        return {
            'capture': self.capture,
            'group': self.group,
            'sample_message': self.sample_message.name,
            'sample_signal': self.sample_signal.name,
            'checksum_message': self.checksum_message.name,
            'checksum_signal': self.checksum_signal.name,
            'samples': [
                {
                    'sample_number': record.sample_number,
                    'raw_value': record.raw_value,
                    'line_number': record.line_number,
                }
                for record in self.samples.values()
            ],
            'checksums': [
                {
                    'line_number': record.line_number,
                    'checksum_value': record.checksum_value,
                    'sample_numbers': list(record.sample_numbers),
                }
                for record in self.checksums.values()
            ],
            'sealed': [
                {
                    'sample_number': sealed.sample_number,
                    'status': sealed.status.value,
                    'line_number': sealed.line_number,
                    'raw_value': sealed.raw_value,
                    'value': sealed.value,
                    'provenance': list(sealed.provenance),
                }
                for sealed in self.sealed.values()
            ],
            'sealed_through': self.sealed_through,
            'last_delivery_number': self.last_delivery_number,
            'last_delivery_digest': self.last_delivery_digest,
        }

    @classmethod
    def from_dict(cls, database: Database,
                  data: Mapping[str, Any]) -> _Group:
        sample_message = database.get_message_by_name(data['sample_message'])
        checksum_message = database.get_message_by_name(
            data['checksum_message'])
        group = cls(sample_message,
                    sample_message.get_signal_by_name(data['sample_signal']),
                    checksum_message,
                    checksum_message.get_signal_by_name(
                        data['checksum_signal']),
                    capture=data['capture'],
                    group=data['group'])

        for item in data['samples']:
            sample_record = SampleRecord(
                sample_number=int(item['sample_number']),
                raw_value=int(item['raw_value']),
                line_number=int(item['line_number']))
            group.samples[sample_record.sample_number] = sample_record

        for item in data['checksums']:
            checksum_record = ChecksumRecord(
                line_number=int(item['line_number']),
                checksum_value=int(item['checksum_value']),
                sample_numbers=tuple(int(n) for n in item['sample_numbers']))
            group.checksums[checksum_record.line_number] = checksum_record

        for item in data['sealed']:
            sealed = SealedSample(
                sample_number=int(item['sample_number']),
                status=Status(item['status']),
                line_number=item['line_number'],
                raw_value=item['raw_value'],
                value=item['value'],
                provenance=tuple(int(n) for n in item.get('provenance', ())))
            group.sealed[sealed.sample_number] = sealed

        group.sealed_through = data['sealed_through']
        group.last_delivery_number = data['last_delivery_number']
        group.last_delivery_digest = data['last_delivery_digest']
        return group


class _Row:
    __slots__ = ('coefficients', 'evidence', 'rhs')

    def __init__(self, coefficients: set[int], rhs: int,
                 evidence: set[int]) -> None:
        self.coefficients = coefficients
        self.rhs = rhs
        self.evidence = evidence


class _Solution:
    def __init__(self) -> None:
        self.values: dict[int, tuple[int, tuple[int, ...]]] = {}
        self.direct_lines: set[int] = set()
        self.contradiction: tuple[tuple[int, ...], str] | None = None


def _solve(samples: Iterable[SampleRecord],
           checksums: Iterable[ChecksumRecord],
           sealed: Iterable[SealedSample],
           mask: int) -> _Solution:
    """Solve the XOR constraint system over GF(2).

    Each sample is a variable holding an unsigned integer of the group's
    width; each direct reading, each checksum, and each sealed value with
    a known raw value is an equation over the XOR of the covered
    variables. Gaussian elimination yields every variable all solutions
    agree on, together with the original line numbers needed to re-check
    it. A row reducing to ``0 = nonzero`` is a contradiction; the lines
    accumulated into it are the witness.
    """

    solution = _Solution()
    equations: list[tuple[int, set[int], int, set[int]]] = []

    for record in samples:
        equations.append((record.line_number,
                          {record.sample_number},
                          record.raw_value,
                          {record.line_number}))
        solution.direct_lines.add(record.line_number)

    for checksum_record in checksums:
        equations.append((checksum_record.line_number,
                          set(checksum_record.sample_numbers),
                          checksum_record.checksum_value,
                          {checksum_record.line_number}))

    for sealed_record in sealed:
        if sealed_record.raw_value is None:
            continue
        evidence = set(sealed_record.provenance)
        if sealed_record.line_number is not None:
            evidence.add(sealed_record.line_number)
        if not evidence:
            evidence = {sealed_record.sample_number}
        equations.append((min(evidence),
                          {sealed_record.sample_number},
                          sealed_record.raw_value,
                          evidence))

    equations.sort(key=lambda equation: equation[0])

    rows: dict[int, _Row] = {}

    for _, coefficients, rhs, evidence in equations:
        row = _Row(set(coefficients), rhs & mask, set(evidence))

        # Reduce against the existing row echelon basis. Eliminating a
        # pivot may introduce a lower pivot, so repeat until stable.
        while True:
            pivot = next((p for p in sorted(row.coefficients)
                          if p in rows), None)
            if pivot is None:
                break
            existing = rows[pivot]
            row.coefficients = row.coefficients.symmetric_difference(
                existing.coefficients)
            row.rhs ^= existing.rhs
            row.evidence.update(existing.evidence)

        if not row.coefficients:
            if row.rhs != 0:
                lines = tuple(sorted(row.evidence))
                solution.contradiction = (
                    lines,
                    'Conflicting readings on original lines '
                    + ', '.join(str(n) for n in lines))
                return solution
            continue

        pivot = min(row.coefficients)
        rows[pivot] = row

    # Back-substitute to reduced row echelon form. A variable is
    # determined exactly when its row holds no further pivot after its
    # own, i.e. no other row refers to it with a non-zero coefficient.
    for pivot in sorted(rows, reverse=True):
        row = rows[pivot]
        for other_pivot, other in rows.items():
            if other_pivot == pivot:
                continue
            if pivot in other.coefficients:
                other.coefficients = other.coefficients.symmetric_difference(
                    row.coefficients)
                other.rhs ^= row.rhs
                other.evidence.update(row.evidence)

    for pivot, row in rows.items():
        if len(row.coefficients) == 1:
            solution.values[pivot] = (row.rhs & mask,
                                      tuple(sorted(row.evidence)))

    return solution


def _digest(volume: Volume) -> str:
    payload = {
        'capture': volume.capture,
        'group': volume.group,
        'delivery_number': volume.delivery_number,
        'frames': [
            {
                'line_number': frame.line_number,
                'sample_number': frame.sample_number,
                'data': frame.data.hex(),
                'checksum_samples': (None if frame.checksum_samples is None
                                     else list(frame.checksum_samples)),
            }
            for frame in volume.frames
        ],
    }
    return json.dumps(payload, sort_keys=True)


class Warehouse:
    """A resumable warehouse for candump volumes.

    A warehouse is bound to a database, the sampled message and signal
    names, and the checksum message and signal names. ``path`` makes it
    persistent; the database itself is not stored, so it must be supplied
    again when the warehouse is reopened. The sealed volume files are not
    needed after sealing.

    Captures and checksum groups are accounted separately. ``group``
    defaults to ``'default'`` and may be selected per volume and per
    query.
    """

    def __init__(self,
                 database: Database,
                 sample_message: str,
                 sample_signal: str,
                 checksum_message: str,
                 checksum_signal: str,
                 path: str | os.PathLike[str] | None = None) -> None:
        self._database = database
        self._sample_message_name = sample_message
        self._sample_signal_name = sample_signal
        self._checksum_message_name = checksum_message
        self._checksum_signal_name = checksum_signal
        self._path = os.fspath(path) if path is not None else None
        self._groups: dict[tuple[str, str], _Group] = {}
        # Validate the selected columns eagerly, even before the first
        # volume arrives.
        self._new_group('', 'default')
        if self._path is not None and os.path.exists(self._path):
            self.load()

    @property
    def path(self) -> str | None:
        return self._path

    @property
    def captures(self) -> tuple[str, ...]:
        return tuple(sorted({capture for capture, _ in self._groups}))

    def _new_group(self, capture: str, group: str) -> _Group:
        sample_message = self._database.get_message_by_name(
            self._sample_message_name)
        checksum_message = self._database.get_message_by_name(
            self._checksum_message_name)
        return _Group(sample_message,
                      sample_message.get_signal_by_name(
                          self._sample_signal_name),
                      checksum_message,
                      checksum_message.get_signal_by_name(
                          self._checksum_signal_name),
                      capture=capture,
                      group=group)

    def _group(self, capture: str, group: str = 'default') -> _Group:
        try:
            return self._groups[(capture, group)]
        except KeyError:
            raise KeyError(f'Unknown capture "{capture}" group "{group}"') \
                from None

    def _resolve_group(self, capture: str,
                       group: str = 'default') -> _Group:
        key = (capture, group)
        if key not in self._groups:
            self._groups[key] = self._new_group(capture, group)
        return self._groups[key]

    # %% Persistence

    def load(self) -> None:
        if self._path is None:
            raise ValueError('Warehouse has no path')

        with open(self._path, encoding='utf-8') as fin:
            data = json.load(fin)

        if data.get('version') != STATE_VERSION:
            raise ValueError(f'Unsupported resume state version '
                             f'{data.get("version")!r}')

        groups: dict[tuple[str, str], _Group] = {}
        for capture, capture_data in data['captures'].items():
            for group, group_data in capture_data['groups'].items():
                loaded = _Group.from_dict(self._database, group_data)
                groups[(capture, group)] = loaded

        self._groups = groups

    def save(self) -> None:
        if self._path is None:
            raise ValueError('Warehouse has no path')

        captures: dict[str, dict[str, Any]] = {}
        for (capture, group), state in self._groups.items():
            captures.setdefault(capture, {'groups': {}})
            captures[capture]['groups'][group] = state.to_dict()

        data = {'version': STATE_VERSION, 'captures': captures}

        directory = os.path.dirname(self._path)
        if directory:
            os.makedirs(directory, exist_ok=True)

        tmp_path = self._path + '.tmp'
        with open(tmp_path, 'w', encoding='utf-8') as fout:
            json.dump(data, fout, indent=2, sort_keys=True)
            fout.write('\n')
        os.replace(tmp_path, self._path)

    # %% Queries

    def results(self, capture: str,
                group: str = 'default') -> tuple[SampleResult, ...]:
        """Return every delivered sample of a capture/group."""

        return self._group(capture, group).results()

    def sealed(self, capture: str,
               group: str = 'default') -> tuple[SealedSample, ...]:
        """Return the sealed records of a capture/group."""

        return self._group(capture, group).sealed_results()

    def values(self, capture: str,
               group: str = 'default') -> dict[int, int | float | None]:
        """Return the published value of every delivered sample."""

        return {result.sample_number: result.value
                for result in self.results(capture, group)}

    # %% Submission

    def submit(self,
               volume: Volume | str,
               delivery_number: int | None = None,
               frames: Iterable[FrameRecord] | None = None,
               group: str = 'default') -> IngestResult:
        """Submit one volume atomically.

        May be called with a :class:`Volume` or with ``capture``,
        ``delivery_number`` and ``frames`` separately.

        Deliveries of a capture/group must arrive in increasing delivery
        number order. Re-submitting the last accepted delivery number with
        identical contents changes nothing and returns ``replayed=True``.

        A contradiction raises :class:`ConflictError` and changes neither
        the resume progress nor any delivered result.
        """

        if isinstance(volume, Volume):
            if delivery_number is not None or frames is not None:
                raise TypeError('Pass either a Volume or a capture, delivery '
                                'number and frames, not both')
            request = volume
        else:
            if delivery_number is None or frames is None:
                raise TypeError('delivery_number and frames are required')
            request = Volume(capture=volume,
                             delivery_number=delivery_number,
                             frames=tuple(frames),
                             group=group)

        state = self._groups.get((request.capture, request.group))
        if state is None:
            state = self._new_group(request.capture, request.group)

        digest = _digest(request)

        if state.last_delivery_number is not None:
            if request.delivery_number <= state.last_delivery_number:
                if request.delivery_number == state.last_delivery_number and \
                        digest != state.last_delivery_digest:
                    raise ValueError(
                        f'Delivery {request.delivery_number} of capture '
                        f'"{request.capture}" was already accepted with '
                        f'other contents')
                # Deliveries are submitted in increasing order, so any
                # lower number can only be a retry of an accepted
                # delivery. Remembering a digest per settled delivery
                # would make the resume state grow with volumes which no
                # longer touch an open sample.
                return IngestResult(capture=request.capture,
                                    delivery_number=request.delivery_number,
                                    group=request.group,
                                    replayed=True)

        pending_samples, pending_checksums = _validate_and_decode(state,
                                                                   request)
        trial = _stage(state, pending_samples, pending_checksums)
        _raise_if_contradictory(trial)

        before = _snapshot(state)
        after = _snapshot(trial)

        changed = []
        for sample_number in sorted(set(before) | set(after)):
            if sample_number in trial.sealed:
                continue
            new = after.get(sample_number)
            if new is not None and _meaningfully_different(
                    before.get(sample_number), new):
                changed.append(new)

        # Commit only after every check has passed.
        state.samples = trial.samples
        state.checksums = trial.checksums
        state.last_delivery_number = request.delivery_number
        state.last_delivery_digest = digest
        state.prune()
        self._groups[(request.capture, request.group)] = state

        if self._path is not None:
            self.save()

        return IngestResult(capture=request.capture,
                            delivery_number=request.delivery_number,
                            group=request.group,
                            replayed=False,
                            changed=tuple(changed))

    def ingest(self, volume: Volume | str,
               delivery_number: int | None = None,
               frames: Iterable[FrameRecord] | None = None,
               group: str = 'default') -> IngestResult:
        """Alias for :meth:`submit`."""

        return self.submit(volume, delivery_number, frames, group)

    # %% Sealing

    def seal(self, capture: str, through: int,
             group: str = 'default') -> tuple[SealedSample, ...]:
        """Seal every sample up to and including ``through``.

        A sealed sample is final: a sample without a determined value
        stays recorded as missing, and later volumes may only concern
        larger sample numbers. Checksums accepted before the seal remain
        in force for the still-open samples.
        """

        state = self._resolve_group(capture, group)
        sealed = state.seal(through)

        if self._path is not None:
            self.save()

        return sealed


def _validate_and_decode(
        state: _Group,
        volume: Volume) -> tuple[dict[int, SampleRecord],
                                 dict[int, ChecksumRecord]]:
    pending_samples: dict[int, SampleRecord] = {}
    pending_checksums: dict[int, ChecksumRecord] = {}
    seen_lines: set[int] = set()

    for frame in volume.frames:
        if frame.line_number in seen_lines:
            raise ConflictError(
                f'Original line {frame.line_number} occurs more than once in '
                f'the same delivery',
                (frame.line_number,))
        seen_lines.add(frame.line_number)

        if frame.is_checksum:
            covers = frame.checksum_samples
            assert covers is not None

            if not covers:
                raise ValueError('A checksum must cover at least one sample')
            if len(set(covers)) != len(covers):
                raise ValueError('A checksum must not cover a sample twice')
            if any(n < 0 for n in covers):
                raise ValueError('Sample numbers must be non-negative')

            if state.sealed_through is not None:
                late = [n for n in covers if n <= state.sealed_through]
                own = (frame.sample_number is not None and
                       frame.sample_number <= state.sealed_through)
                if late or own:
                    earliest = min(late) if late else frame.sample_number
                    raise ValueError(
                        f'Checksum on line {frame.line_number} concerns '
                        f'sealed sample {earliest}; new volumes may only '
                        f'concern larger sample numbers')

            if frame.line_number in state.samples:
                raise ConflictError(
                    f'Original line {frame.line_number} already carries a '
                    f'sampled reading',
                    (frame.line_number,))

            checksum_record = ChecksumRecord(
                line_number=frame.line_number,
                checksum_value=state.decode_checksum(frame.data),
                sample_numbers=covers)

            existing_checksum = state.checksums.get(frame.line_number)
            if existing_checksum is not None:
                if existing_checksum != checksum_record:
                    raise ConflictError(
                        f'Original line {frame.line_number} carries another '
                        f'checksum than it did before',
                        (frame.line_number,))
                continue

            if frame.line_number in state._sample_lines():
                raise ConflictError(
                    f'Original line {frame.line_number} already carries a '
                    f'sampled reading',
                    (frame.line_number,))

            pending_checksums[frame.line_number] = checksum_record
        else:
            sample_number = frame.sample_number
            if sample_number is None:
                raise ValueError(
                    f'Original line {frame.line_number} has no sample number')
            if sample_number < 0:
                raise ValueError('Sample numbers must be non-negative')

            if state.sealed_through is not None and \
                    sample_number <= state.sealed_through:
                raise ValueError(
                    f'Sample {sample_number} is sealed; new volumes may '
                    f'only concern larger sample numbers')

            if frame.line_number in state._checksum_lines():
                raise ConflictError(
                    f'Original line {frame.line_number} already carries a '
                    f'checksum',
                    (frame.line_number,))

            raw = state.decode_sample(frame.data)
            sample_record = SampleRecord(sample_number=sample_number,
                                         raw_value=raw,
                                         line_number=frame.line_number)

            existing_sample = state.samples.get(sample_number)
            if existing_sample is not None:
                if existing_sample.raw_value != raw:
                    raise ConflictError(
                        f'Sample {sample_number} has contradictory direct '
                        f'readings',
                        (existing_sample.line_number, frame.line_number))
                continue

            pending_sample = pending_samples.get(sample_number)
            if pending_sample is not None:
                if pending_sample.raw_value != raw:
                    raise ConflictError(
                        f'Sample {sample_number} has contradictory direct '
                        f'readings',
                        (pending_sample.line_number, frame.line_number))
                continue

            pending_samples[sample_number] = sample_record

    accepted_lines = state._sample_lines() | state._checksum_lines()
    for record in pending_samples.values():
        if record.line_number in accepted_lines:
            raise ConflictError(
                f'Original line {record.line_number} already carries another '
                f'reading',
                (record.line_number,))

    pending_lines = {record.line_number for record in pending_samples.values()}
    for checksum_record in pending_checksums.values():
        if checksum_record.line_number in pending_lines:
            raise ConflictError(
                f'Original line {checksum_record.line_number} occurs more '
                f'than once in the same delivery',
                (checksum_record.line_number,))

    return pending_samples, pending_checksums


def _stage(state: _Group,
           pending_samples: Mapping[int, SampleRecord],
           pending_checksums: Mapping[int, ChecksumRecord]) -> _Group:
    trial = copy.copy(state)
    trial.samples = {**state.samples, **pending_samples}
    trial.checksums = {**state.checksums, **pending_checksums}
    trial.sealed = dict(state.sealed)
    return trial


def _raise_if_contradictory(state: _Group) -> None:
    solution = state.solve()
    if solution.contradiction is not None:
        lines, message = solution.contradiction
        raise ConflictError(message, lines)


def _snapshot(state: _Group) -> dict[int, SampleResult]:
    solution = state.solve()
    result = {}
    for sample_number in state.sample_numbers():
        value = state.result(sample_number, solution)
        if value is not None:
            result[sample_number] = value
    return result


def _meaningfully_different(old: SampleResult | None,
                            new: SampleResult) -> bool:
    if old is None:
        return True
    return (old.status != new.status or
            old.line_number != new.line_number or
            old.raw_value != new.raw_value or
            old.value != new.value)
