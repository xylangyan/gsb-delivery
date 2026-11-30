"""Acquisition volume: ingest sign-off sheets and reassemble a parseable roll.

Design points driven by the task:

* Substreams are fixed length. Each submission hands back the complete
  substream bytes through the runtime's existing write-back path
  (``KaitaiStream.WriteBackHandler`` writing into the root in-memory roll).
* Only approved bits are authoritative. Unapproved bits echoed back in the
  payload stay archive background and never overwrite the original roll.
* An approval is keyed by the true parent-roll byte and bit range. Signing a
  value equal to the original is still a valid, retained approval.
* Same position + same value approvals are co-accepted and keep every source.
* Same position + different values produce two conflicting original
  sign-offs: the original roll stays readable and the group must be
  re-ticketed before it can be committed.
* Write-back records crossing a substream's declared boundary are never
  applied; they become pending reviews with concrete parent positions and a
  preview.
"""

from kaitaistruct import KaitaiStream

from acquisition.model import (
    STATUS_COMMITTED,
    STATUS_DRAFT,
    STATUS_PENDING_REVIEW,
    STATUS_PREVIEW,
    STATUS_REJECTED,
    Approval,
    Submission,
    WriteBackRecord,
)
from acquisition.parsers import FixedSubstreamView, GaugeRoll


class SubstreamSpec:
    def __init__(self, substream_id, length, parent_offset, nested_in):
        self.substream_id = substream_id
        self.length = length
        self.parent_offset = parent_offset
        self.nested_in = nested_in
        self.abs_start = None


class LedgerEntry:
    """One recorded sign-off, located on the true parent-roll byte."""

    def __init__(self, approval, submission_id, abs_byte):
        self.approval = approval
        self.submission_id = submission_id
        self.source = approval.source
        self.abs_byte = abs_byte
        self.low = approval.bit_range.low
        self.high = approval.bit_range.high
        self.mask = approval.mask
        self.bits = approval.bits
        self.field_value = approval.field_value
        self.superseded_by = None

    @property
    def key(self):
        return (self.abs_byte, self.low, self.high)

    @property
    def active(self):
        return self.superseded_by is None


class Conflict:
    def __init__(self, key, entries):
        self.key = key
        self.entries = list(entries)
        self.resolution = None

    @property
    def values(self):
        return sorted({entry.field_value for entry in self.active_entries})

    @property
    def active_entries(self):
        return [entry for entry in self.entries if entry.active]


class BoundaryReview:
    """Preview of a write-back record that crosses its declared window."""

    def __init__(self, record, substream_id, touched, preview, outside_roll):
        self.record = record
        self.substream_id = substream_id
        self.touched = touched
        self.preview = preview
        self.outside_roll = outside_roll
        self.dismissed = False


class ConflictError(RuntimeError):
    pass


class PendingReviewError(RuntimeError):
    pass


class AcquisitionVolume:
    def __init__(self, original):
        self.original = bytes(original)
        self.roll = GaugeRoll.from_bytes(self.original)
        self.specs = {}
        self.submissions = {}
        self.ledger = []
        self.conflicts = {}
        self.reviews = {}
        self.output = None
        self.status = STATUS_DRAFT

    # region Substream declaration and position resolution

    def declare_substream(self, substream_id, length, parent_offset, nested_in=None):
        if nested_in is not None and nested_in not in self.specs:
            msg = f"unknown parent substream {nested_in!r}"
            raise KeyError(msg)
        spec = SubstreamSpec(substream_id, length, parent_offset, nested_in)
        if nested_in is None:
            spec.abs_start = parent_offset
        else:
            spec.abs_start = self.specs[nested_in].abs_start + parent_offset
        if spec.abs_start + length > len(self.original):
            msg = (
                f"substream {substream_id!r} window "
                f"[{spec.abs_start}, {spec.abs_start + length}) exceeds roll "
                f"size {len(self.original)}"
            )
            raise ValueError(msg)
        self.specs[substream_id] = spec
        return spec

    def _resolve_view(self, spec):
        """Open the read view, creating SubIO nesting for nested substreams."""
        if spec.nested_in is None:
            parent_struct = self.roll
            local_offset = spec.abs_start
        else:
            parent_struct = self._resolve_view(self.specs[spec.nested_in])
            local_offset = spec.parent_offset
        return FixedSubstreamView(parent_struct, local_offset, spec.length)

    # endregion

    # region Ingest and write-back

    def ingest(self, submission):
        if not isinstance(submission, Submission):
            msg = "ingest() expects a Submission"
            raise TypeError(msg)
        if submission.substream_id not in self.specs:
            msg = f"undeclared substream {submission.substream_id!r}"
            raise KeyError(msg)
        spec = self.specs[submission.substream_id]
        if submission.parent_offset != spec.parent_offset:
            msg = (
                f"submission {submission.substream_id!r} declares parent offset "
                f"{submission.parent_offset}, substream is registered at "
                f"{spec.parent_offset}"
            )
            raise ValueError(msg)
        if submission.nested_in is not None and submission.nested_in != spec.nested_in:
            msg = (
                f"submission {submission.substream_id!r} declares nesting "
                f"{submission.nested_in!r}, substream is nested in "
                f"{spec.nested_in!r}"
            )
            raise ValueError(msg)
        if len(submission.payload) != spec.length:
            msg = (
                f"substream {spec.substream_id!r} is fixed to {spec.length} "
                f"bytes, got {len(submission.payload)}"
            )
            raise ValueError(msg)

        view = self._resolve_view(spec)
        for approval in submission.approvals:
            self._validate_approval(spec, submission, approval)

        self._write_back_full_payload(spec, view, submission.payload)
        self.submissions[submission.substream_id] = submission
        new_entries = self._record_approvals(spec, submission)
        self.status = STATUS_PREVIEW
        return new_entries

    def _validate_approval(self, spec, submission, approval):
        local = approval.local_byte_pos
        if not 0 <= local < spec.length:
            msg = (
                f"approval byte {local} outside substream "
                f"{spec.substream_id!r} of length {spec.length}"
            )
            raise ValueError(msg)
        # The sign-off certifies bits in the handed-back payload, not in the
        # original roll (the view still exposes the original as background).
        observed = submission.payload[local]
        if observed & approval.mask != approval.bits:
            msg = (
                f"approval {approval!r} does not match handed-back byte "
                f"0x{observed:02X} at local position {local} in submission "
                f"{submission.substream_id!r}"
            )
            raise ValueError(msg)

    def _write_back_full_payload(self, spec, view, payload):
        """Hand the complete substream bytes back via the runtime mechanism.

        The read view may be nested several levels deep through read-only
        ``SubIO`` children. Writing goes the other way: the same KaitaiStream
        is re-hooked directly onto the root stream with a handler positioned at
        the resolved absolute parent-roll byte, so nested sign-offs land on the
        true parent byte rather than a nested view's relative offset.
        """
        io = view._io
        root_stream = self.roll._io

        def detach_all(stream):
            for child in list(stream.child_streams):
                detach_all(child)
            stream.child_streams.clear()

        # _resolve_view() registered the whole (possibly nested) transient view
        # tree for reading; writing needs only the target stream, so detach the
        # read-only intermediates before hooking the write-back handler.
        detach_all(root_stream)

        def handler(parent, data=bytes(payload)):
            parent.write_bytes(data)

        io.write_back_handler = KaitaiStream.WriteBackHandler(spec.abs_start, handler)
        root_stream.add_child_stream(io)
        root_stream.write_back_child_streams()

    def _record_approvals(self, spec, submission):
        new_entries = []
        for approval in submission.approvals:
            abs_byte = spec.abs_start + approval.local_byte_pos
            entry = LedgerEntry(approval, submission.substream_id, abs_byte)
            self.ledger.append(entry)
            new_entries.append(entry)
        self._recompute_conflicts()
        return new_entries

    def _recompute_conflicts(self):
        groups = {}
        for entry in self.ledger:
            if entry.active:
                groups.setdefault(entry.key, []).append(entry)
        self.conflicts = {
            key: Conflict(key, entries)
            for key, entries in groups.items()
            if len({entry.field_value for entry in entries}) > 1
        }
        if self.conflicts:
            self.status = STATUS_REJECTED

    # endregion

    # region Ledger queries

    def entries_at(self, abs_byte, low, high):
        key = (abs_byte, low, high)
        return [entry for entry in self.ledger if entry.key == key]

    def effective_approvals(self):
        """One active approval per field key, with all co-signed sources."""
        groups = {}
        for entry in self.ledger:
            if entry.active:
                groups.setdefault(entry.key, []).append(entry)
        result = []
        for key in sorted(groups):
            entries = groups[key]
            values = {entry.field_value for entry in entries}
            if len(values) > 1:
                continue
            result.append(entries)
        return result

    def signed_fields(self, submission_id):
        spec = self.specs[submission_id]
        result = []
        for entry in self.ledger:
            if entry.submission_id != submission_id:
                continue
            result.append(
                {
                    "substream_id": submission_id,
                    "local_byte_pos": entry.abs_byte - spec.abs_start,
                    "parent_byte_pos": entry.abs_byte,
                    "low": entry.low,
                    "high": entry.high,
                    "mask": entry.mask,
                    "field_value": entry.field_value,
                    "source": entry.source,
                }
            )
        return result

    def working_bytes(self):
        return self.roll.to_bytes()

    # endregion

    # region Conflict re-ticketing

    def resolve_conflict(self, abs_byte, low, high, value, source):
        """Re-ticket a conflicted field. Original sign-offs stay on record."""
        key = (abs_byte, low, high)
        if key not in self.conflicts:
            msg = f"no open conflict at {key}"
            raise KeyError(msg)
        conflict = self.conflicts[key]
        decision = Approval(
            abs_byte, low, high, value, f"reticket:{source}"
        )
        entry = LedgerEntry(decision, None, abs_byte)
        for old in conflict.entries:
            old.superseded_by = entry
        self.ledger.append(entry)
        conflict.resolution = entry
        self._recompute_conflicts()
        if not self.conflicts and self.status == STATUS_REJECTED:
            self.status = STATUS_PREVIEW
        return entry

    # endregion

    # region Out-of-bounds write-back records

    def review_write_back_record(self, record):
        if not isinstance(record, WriteBackRecord):
            msg = "expected a WriteBackRecord"
            raise TypeError(msg)
        spec = self.specs[record.substream_id]
        start = spec.abs_start + record.target_offset
        touched = list(range(start, start + len(record.data)))
        declared_end = spec.abs_start + spec.length
        preview = {
            pos: record.data[pos - start]
            for pos in touched
            if pos < len(self.original)
        }
        outside_roll = [pos for pos in touched if pos >= len(self.original)]
        out_of_window = [pos for pos in touched if pos >= declared_end]
        review = BoundaryReview(
            record, record.substream_id, touched, preview, outside_roll
        )
        review.out_of_window = out_of_window
        self.reviews[record.record_id] = review
        self.status = STATUS_PENDING_REVIEW
        return review

    def dismiss_review(self, record_id):
        self.reviews[record_id].dismissed = True
        if all(review.dismissed for review in self.reviews.values()):
            self.status = STATUS_PREVIEW if not self.conflicts else STATUS_REJECTED

    # endregion

    # region Commit and re-parse verification

    def commit(self):
        if self.conflicts:
            key = next(iter(self.conflicts))
            msg = f"unresolved conflict at parent byte {key[0]} bits {key[1]}..{key[2]}"
            raise ConflictError(msg)
        blocking = [
            review.record.record_id
            for review in self.reviews.values()
            if not review.dismissed
        ]
        if blocking:
            msg = f"undismissed boundary reviews: {blocking}"
            raise PendingReviewError(msg)

        result = bytearray(self.original)
        for entries in self.effective_approvals():
            entry = entries[0]
            result[entry.abs_byte] = (
                result[entry.abs_byte] & ~entry.mask
            ) | entry.bits
        self.output = bytes(result)
        self.status = STATUS_COMMITTED
        return self.output

    def reparse(self, buf=None):
        if buf is None:
            buf = self.output if self.output is not None else self.working_bytes()
        return GaugeRoll.from_bytes(buf)

    def open_substream_view(self, substream_id, buf=None):
        if buf is None:
            buf = self.output if self.output is not None else self.working_bytes()
        spec = self.specs[substream_id]
        root = GaugeRoll.from_bytes(buf)
        if spec.nested_in is None:
            return FixedSubstreamView(root, spec.abs_start, spec.length)
        parent_spec = self.specs[spec.nested_in]
        parent_view = FixedSubstreamView(root, parent_spec.abs_start, parent_spec.length)
        return FixedSubstreamView(
            parent_view, spec.parent_offset, spec.length
        )

    # endregion
