"""
Offline correction ledgers for archived STOMP extension notes.

An archive keeps original frames whose preambles may reference *shared
header pieces*: one stored piece (identified by a piece id) can back the
same header line of several frames.  The same byte sequence may live in
different pieces, so a header line always carries the piece id it
actually came from -- equal bytes do not imply equal provenance.

Correction ledgers ("errata volumes") only apply to extension-note
headers.  Ordinary protocol headers and frame bodies are reopened
byte-for-byte unchanged.  Two licence kinds can be purchased:

* a *whole-volume* licence retires one shared piece for every frame that
  references it;
* a *frame-only* licence severs the reference of one specific frame to a
  piece, leaving every other reference intact.

The :func:`plan_errata` planner finds the cheapest ledger that makes
every frame reopen with the required effective header values and the
required provenance.  When no ledger works, :class:`UnresolvableCorrection`
distinguishes a frame that still reads the wrong value
(``VALUE_FAILURE``) from a frame whose value is right but comes from the
wrong piece (``PROVENANCE_FAILURE``).

Planning works on archive metadata only: no piece or body byte is read
from storage while candidate ledgers are compared.  Store reads happen
once, at final emission time, and are counted by :class:`ArchiveStore`.
"""

from dataclasses import dataclass, field
from itertools import combinations


VALUE_FAILURE = "value-failure"
PROVENANCE_FAILURE = "provenance-failure"

WHOLE_VOLUME = "whole-volume"
FRAME_ONLY = "frame-only"


@dataclass(frozen=True)
class HeaderLine:
    """One original header line of an archived frame.

    :param name: header name, without the separating colon
    :param value: original header value bytes
    :param source: id of the piece backing this line, or ``None`` for a
        line stored inline with the frame itself
    :param position: original 0-based position of the line inside the
        frame header block (kept so reopen order is provably preserved)
    """

    name: bytes
    value: bytes
    source: str | None
    position: int


@dataclass(frozen=True)
class ArchivedFrame:
    """An original frame: full body plus every header line's provenance."""

    frame_id: str
    command: bytes
    header_lines: list[HeaderLine]
    body: bytes = b""


@dataclass(frozen=True)
class HeaderRequirement:
    """What one frame must read after the errata volume is applied.

    :param ordinal: occurrence of ``name`` in the effective header block,
        0-based; ``-1`` means the last occurrence
    :param expected_source: required piece id, or ``None`` if any source
        (including an inline line) is acceptable
    """

    name: bytes
    ordinal: int
    expected_value: bytes
    expected_source: str | None = None


@dataclass(frozen=True)
class Licence:
    """A purchasable correction licence."""

    licence_id: str
    kind: str
    cost: int
    piece: str
    frame: str | None = None


@dataclass(frozen=True)
class Failure:
    """One requirement that a ledger cannot satisfy for one frame."""

    requirement: HeaderRequirement
    reason: str
    actual_value: bytes | None
    actual_source: str | None


@dataclass(frozen=True)
class ErrataLedger:
    """The chosen minimum-cost set of licences."""

    licence_ids: tuple[str, ...]
    cost: int
    retired_pieces: frozenset[str]
    severed: frozenset[tuple[str, str]]

    def touches(self, line: HeaderLine, frame_id: str) -> bool:
        """Return whether this ledger removes ``line`` from ``frame_id``."""
        if line.source is None:
            return False
        if line.source in self.retired_pieces:
            return True
        if (frame_id, line.source) in self.severed:
            return True
        return False


@dataclass(frozen=True)
class ReopenedFrame:
    """A frame as reopened from an errata ledger."""

    frame_id: str
    command: bytes
    header_lines: list[HeaderLine]
    body: bytes


class UnresolvableCorrection(Exception):
    """Raised when no combination of licences satisfies every frame.

    :param baseline: per-frame failures with no licence applied
    :param candidate_reports: failures under every whole-volume retirement
        set that was considered, keyed by the frozenset of retirement
        licence ids (each frame paired with its best frame-only subset)
    """

    def __init__(self, baseline, candidate_reports):
        self.baseline = baseline
        self.candidate_reports = candidate_reports
        super().__init__("no errata ledger satisfies every frame")


class ArchiveStore:
    """Byte storage for shared pieces and frame bodies, with read metering.

    Every read is counted so that the claim "planning reads no bytes and
    emission reads each body at most once" can be verified.
    """

    def __init__(self, pieces: dict[str, bytes], bodies: dict[str, bytes]):
        self._pieces = dict(pieces)
        self._bodies = dict(bodies)
        self.piece_reads: dict[str, int] = {}
        self.body_reads: dict[str, int] = {}

    def read_piece(self, piece_id: str) -> bytes:
        self.piece_reads[piece_id] = self.piece_reads.get(piece_id, 0) + 1
        return self._pieces[piece_id]

    def read_body(self, frame_id: str) -> bytes:
        self.body_reads[frame_id] = self.body_reads.get(frame_id, 0) + 1
        return self._bodies[frame_id]

    def total_piece_reads(self) -> int:
        return sum(self.piece_reads.values())

    def total_body_reads(self) -> int:
        return sum(self.body_reads.values())


def effective_lines(frame: ArchivedFrame, ledger: ErrataLedger | None) -> list[HeaderLine]:
    """Return the header lines a frame still shows under ``ledger``.

    Order and original positions are preserved; only lines whose backing
    piece was retired or severed drop out.  Inline lines can never drop.
    """
    if ledger is None:
        return list(frame.header_lines)
    return [
        line
        for line in frame.header_lines
        if not ledger.touches(line, frame.frame_id)
    ]


def _lookup(lines: list[HeaderLine], name: bytes, ordinal: int) -> HeaderLine | None:
    matching = [line for line in lines if line.name == name]
    if not matching:
        return None
    if ordinal == -1:
        return matching[-1]
    if ordinal >= len(matching):
        return None
    return matching[ordinal]


def evaluate_frame(
    frame: ArchivedFrame,
    requirements: list[HeaderRequirement],
    ledger: ErrataLedger | None,
) -> list[Failure]:
    """Return every requirement of ``frame`` that ``ledger`` fails to meet."""
    lines = effective_lines(frame, ledger)
    failures = []
    for requirement in requirements:
        line = _lookup(lines, requirement.name, requirement.ordinal)
        if line is None:
            failures.append(Failure(requirement, VALUE_FAILURE, None, None))
        elif line.value != requirement.expected_value:
            failures.append(Failure(requirement, VALUE_FAILURE, line.value, line.source))
        elif (
            requirement.expected_source is not None
            and line.source != requirement.expected_source
        ):
            failures.append(
                Failure(requirement, PROVENANCE_FAILURE, line.value, line.source)
            )
    return failures


def _frame_only_licences(
    frame: ArchivedFrame, licences: list[Licence]
) -> list[Licence]:
    referenced = {line.source for line in frame.header_lines if line.source is not None}
    return [
        licence
        for licence in licences
        if licence.kind == FRAME_ONLY
        and licence.frame == frame.frame_id
        and licence.piece in referenced
    ]


def _build_ledger(
    chosen_frame_only: list[Licence],
    retired_pieces: frozenset[str],
    retirement_by_piece: dict[str, Licence],
) -> ErrataLedger:
    severed = frozenset((licence.frame, licence.piece) for licence in chosen_frame_only)
    chosen = list(chosen_frame_only)
    chosen.extend(retirement_by_piece[piece] for piece in sorted(retired_pieces))
    ids = tuple(sorted(licence.licence_id for licence in chosen))
    cost = sum(licence.cost for licence in chosen)
    return ErrataLedger(ids, cost, retired_pieces, severed)


def _frame_candidates(
    frame: ArchivedFrame,
    requirements: list[HeaderRequirement],
    frame_only: list[Licence],
):
    """Yield (subset, failures, needed retirement pieces, invalid) per subset."""
    for size in range(len(frame_only) + 1):
        for subset in combinations(frame_only, size):
            subset = list(subset)
            severed = {(frame.frame_id, licence.piece) for licence in subset}
            probe = ErrataLedger(
                tuple(sorted(licence.licence_id for licence in subset)),
                sum(licence.cost for licence in subset),
                frozenset(),
                frozenset(severed),
            )
            failures = evaluate_frame(frame, requirements, probe)
            needed = set()
            invalid = False
            lines = effective_lines(frame, probe)
            for requirement in requirements:
                line = _lookup(lines, requirement.name, requirement.ordinal)
                if line is None:
                    # A required occurrence vanished; retiring more pieces
                    # can only remove lines, never bring it back.
                    invalid = True
                elif (
                    line.value != requirement.expected_value
                    or (
                        requirement.expected_source is not None
                        and line.source != requirement.expected_source
                    )
                ):
                    if line.source is None:
                        # Inline lines are immutable and carry no licence.
                        invalid = True
                    else:
                        needed.add(line.source)
            yield subset, failures, frozenset(needed), invalid


def plan_errata(
    frames: list[ArchivedFrame],
    requirements: dict[str, list[HeaderRequirement]],
    licences: list[Licence],
) -> ErrataLedger:
    """Find the minimum-cost errata ledger for the archived frames.

    Ties on total cost are broken by the lexicographically smallest tuple
    of selected licence ids.

    :raises UnresolvableCorrection: if no licence combination works
    """
    retirement_by_piece: dict[str, Licence] = {}
    for licence in licences:
        if licence.kind == WHOLE_VOLUME:
            if licence.piece in retirement_by_piece:
                raise ValueError(
                    f"duplicate whole-volume licence for piece {licence.piece!r}"
                )
            retirement_by_piece[licence.piece] = licence
        elif licence.kind != FRAME_ONLY:
            raise ValueError(f"unknown licence kind {licence.kind!r}")

    per_frame_options: dict[str, list] = {}
    for frame in frames:
        frame_requirements = requirements.get(frame.frame_id, [])
        frame_only = _frame_only_licences(frame, licences)
        options = []
        for subset, _failures, needed, invalid in _frame_candidates(
            frame, frame_requirements, frame_only
        ):
            if invalid:
                continue
            options.append((subset, needed))
        if not options:
            options = [([], frozenset())]
        per_frame_options[frame.frame_id] = options

    best: ErrataLedger | None = None
    best_key = None

    def combine(index: int, chosen: list[Licence], needed: frozenset[str]):
        nonlocal best, best_key
        if index == len(frames):
            retired = frozenset(
                piece for piece in needed if piece in retirement_by_piece
            )
            unlicensed = needed - retired
            if unlicensed:
                return
            ledger = _build_ledger(chosen, retired, retirement_by_piece)
            for frame in frames:
                if evaluate_frame(
                    frame, requirements.get(frame.frame_id, []), ledger
                ):
                    return
            key = (ledger.cost, ledger.licence_ids)
            if best_key is None or key < best_key:
                best_key = key
                best = ledger
            return
        frame = frames[index]
        for subset, subset_needed in per_frame_options[frame.frame_id]:
            combine(
                index + 1,
                chosen + subset,
                needed | subset_needed,
            )

    combine(0, [], frozenset())

    if best is not None:
        return best

    baseline = {}
    for frame in frames:
        failures = evaluate_frame(
            frame, requirements.get(frame.frame_id, []), None
        )
        if failures:
            baseline[frame.frame_id] = failures

    candidate_reports = {}
    retirement_sets = [frozenset()]
    for piece in sorted(retirement_by_piece):
        retirement_sets.append(frozenset([piece]))
    for retired in retirement_sets:
        report = {}
        for frame in frames:
            frame_requirements = requirements.get(frame.frame_id, [])
            frame_only = _frame_only_licences(frame, licences)
            best_subset = None
            best_subset_key = None
            for subset, _failures, _needed, invalid in _frame_candidates(
                frame, frame_requirements, frame_only
            ):
                if invalid:
                    continue
                probe = _build_ledger(list(subset), retired, retirement_by_piece)
                failures = evaluate_frame(frame, frame_requirements, probe)
                subset_key = (
                    len(failures),
                    probe.cost,
                    probe.licence_ids,
                )
                if best_subset_key is None or subset_key < best_subset_key:
                    best_subset_key = subset_key
                    best_subset = (probe, failures)
            if best_subset is not None and best_subset[1]:
                report[frame.frame_id] = best_subset[1]
        licence_ids = frozenset(
            retirement_by_piece[piece].licence_id for piece in retired
        )
        candidate_reports[licence_ids] = report

    raise UnresolvableCorrection(baseline, candidate_reports)


def reopen_frame(frame: ArchivedFrame, ledger: ErrataLedger) -> ReopenedFrame:
    """Reopen one frame under ``ledger`` without touching any byte store.

    The body is passed through from the archive; header lines keep their
    original position values so the retained order is verifiable.
    """
    return ReopenedFrame(
        frame.frame_id,
        frame.command,
        effective_lines(frame, ledger),
        frame.body,
    )


def emit_corrected_archive(
    frames: list[ArchivedFrame], ledger: ErrataLedger, store: ArchiveStore
) -> list[ReopenedFrame]:
    """Produce the final corrected archive and meter every storage read.

    Each frame body is read exactly once.  Each surviving piece is read at
    most once (reads are cached) and its bytes are checked against the
    archived header line.  Retired or severed pieces are never read.
    """
    piece_cache: dict[str, bytes] = {}
    emitted = []
    for frame in frames:
        reopened = reopen_frame(frame, ledger)
        for line in reopened.header_lines:
            if line.source is None:
                continue
            if line.source not in piece_cache:
                piece_cache[line.source] = store.read_piece(line.source)
            if piece_cache[line.source] != line.name + b":" + line.value:
                raise ValueError(
                    f"piece {line.source!r} bytes no longer match the archive "
                    f"for frame {frame.frame_id!r}"
                )
        body = store.read_body(frame.frame_id)
        if body != frame.body:
            raise ValueError(
                f"body of frame {frame.frame_id!r} changed underneath the archive"
            )
        emitted.append(
            ReopenedFrame(
                frame.frame_id, frame.command, reopened.header_lines, body
            )
        )
    return emitted
