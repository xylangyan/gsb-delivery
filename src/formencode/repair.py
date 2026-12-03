"""
Repair-transcription correction ledger built on top of a normal
FormEncode :class:`~formencode.schema.Schema`.

The scenario modelled here:

* A repair shop re-copies a web order whose physical controls have
  stable, approved names (``item-2.qty``, ``item-7.confirm`` ...).
* A correction may delete a whole duplicated control row, change one
  or two cells of an existing row, or resubmit a cell as an empty
  string.  Corrections always address the *physical control name* from
  the version they were read against, never the flattened list index.
* Several people may file correction tickets against the same signed
  version.  A round is all-or-nothing: every ticket is merged onto a
  working copy first, the merged candidate is checked by the real
  ``schema.to_python`` call, and only on success is a new version
  signed.  Any conflict or validation error rejects the whole round
  and leaves the previously signed version untouched.

Nothing here replaces FormEncode; the schema is an ordinary schema and
:meth:`RepairFormSchema.to_python` keeps its standard semantics.
"""

from dataclasses import dataclass, field

from formencode import ForEach, Schema, validators
from formencode.api import Invalid, is_empty
from formencode.validators import FieldsMatch, FormValidator
from formencode.variabledecode import variable_decode

__all__ = [
    'ITEM_PREFIX', 'REPETITIONS_KEY', 'CONTROL_KEY',
    'QTY', 'CONFIRM', 'ROW_FIELDS',
    'CellChange', 'WithdrawCell', 'DeleteRow', 'CorrectionTicket',
    'RepairRowSchema', 'RepairFormSchema', 'PaddedForEach',
    'UniqueControlIds',
    'Version', 'SuccessVoucher', 'RejectedRound', 'CorrectionConflict',
    'RepairLedger',
]

ITEM_PREFIX = 'item'
REPETITIONS_KEY = 'item--repetitions'
CONTROL_KEY = '_control'
QTY = 'qty'
CONFIRM = 'confirm'
ROW_FIELDS = (QTY, CONFIRM)


class RepairRowSchema(Schema):
    """One logical row.

    ``qty``/``confirm`` are plain :class:`~formencode.validators.Int`
    fields with ``if_missing=None`` so a withdrawn cell (key absent)
    and an empty-string submission (key present with ``''``) are both
    visible to the engine at the raw level while converting to ``None``
    instead of raising "Missing value".  The default
    :class:`FieldsMatch` stays in ``chained_validators``; its
    ``validate_partial_form`` hook still compares the *raw* strings
    before the Int conversion runs, which is what catches ``'9'`` vs
    ``'09'`` even though both convert to ``9``.
    """

    qty = validators.Int(if_missing=None)
    confirm = validators.Int(if_missing=None)
    allow_extra_fields = True
    filter_extra_fields = True
    chained_validators = [FieldsMatch(QTY, CONFIRM)]


class UniqueControlIds(FormValidator):
    """Whole-form pre rule: physical control ids must not be duplicated.

    It only ever sees the fully merged candidate, because the ledger
    validates once per round rather than once per ticket.
    """

    messages = dict(duplicate='Duplicated physical control id: %(control)s')

    def _convert_to_python(self, value_dict, state):
        seen = set()
        for row in value_dict.get(ITEM_PREFIX, []) or []:
            if not isinstance(row, dict):
                continue
            control = row.get(CONTROL_KEY)
            if control is None:
                continue
            if control in seen:
                raise Invalid(
                    self.message('duplicate', state, control=control),
                    value_dict, state)
            seen.add(control)
        return value_dict


class PaddedForEach(ForEach):
    """A :class:`ForEach` that ignores repetitions padding.

    ``variable_decode`` extends a list with ``''`` entries when the
    ``item--repetitions`` count exceeds the posted controls.  Such
    entries carry no physical control number, so they are dropped
    before the row schema sees them rather than reported as missing
    cells.
    """

    def _convert_to_list(self, value):
        items = super()._convert_to_list(value)
        return [item for item in items if not is_empty(item)]


class RepairFormSchema(Schema):
    """The form as actually posted, decoded by ``variable_decode`` first."""

    item = PaddedForEach(RepairRowSchema())
    allow_extra_fields = True
    filter_extra_fields = True
    pre_validators = [UniqueControlIds()]


@dataclass(frozen=True)
class CellChange:
    """Write ``field`` of physical ``control`` to the raw string ``value``.

    ``value=''`` is a real submission of an empty string, distinct from
    deleting the key.
    """

    control: int
    field_name: str
    value: str

    def __post_init__(self):
        if self.field_name not in ROW_FIELDS:
            raise ValueError('unknown row field: %r' % self.field_name)
        if not isinstance(self.value, str):
            raise TypeError('cell values are raw form strings')

    def flat_key(self):
        return '%s-%s.%s' % (ITEM_PREFIX, self.control, self.field_name)


@dataclass(frozen=True)
class WithdrawCell:
    """Pull one cell back out of the sheet (key absent).

    This is the ``if_missing`` path: the physical control loses that
    field entirely.  Submitting :class:`CellChange` with ``value=''``
    instead keeps the key and exercises the validator's ``if_empty``
    path.
    """

    control: int
    field_name: str

    def __post_init__(self):
        if self.field_name not in ROW_FIELDS:
            raise ValueError('unknown row field: %r' % self.field_name)

    def flat_key(self):
        return '%s-%s.%s' % (ITEM_PREFIX, self.control, self.field_name)


@dataclass(frozen=True)
class DeleteRow:
    """Remove every cell of one physical control row."""

    control: int


@dataclass(frozen=True)
class CorrectionTicket:
    """One person's correction sheet, based on a specific read version."""

    ticket_id: str
    author: str
    base_version: int
    operations: tuple = field(default_factory=tuple)

    def __post_init__(self):
        if not self.operations:
            raise ValueError('ticket %r has no operations' % self.ticket_id)
        for operation in self.operations:
            if not isinstance(
                    operation, (CellChange, WithdrawCell, DeleteRow)):
                raise TypeError('bad operation: %r' % (operation,))


@dataclass(frozen=True)
class Version:
    version_id: int
    flat: dict
    table: tuple
    locations: dict = field(default_factory=dict)


@dataclass(frozen=True)
class SuccessVoucher:
    version_id: int
    flat: dict
    table: tuple
    locations: dict


@dataclass(frozen=True)
class RejectedRound:
    reason: str
    encoded_errors: dict
    errors_by_control: dict
    conflicts: tuple
    retained_version: int


class CorrectionConflict(Exception):
    """Raised when tickets in a round contradict each other.

    The whole round is rejected; nothing is partially applied.
    """

    def __init__(self, conflicts):
        self.conflicts = tuple(conflicts)
        super().__init__('; '.join(conflicts))


def _physical_indices(flat):
    """Sorted physical list indexes that still keep at least one data cell."""
    indices = set()
    prefix = ITEM_PREFIX + '-'
    for key in flat:
        if not key.startswith(prefix) or '.' not in key:
            continue
        head, suffix = key[len(prefix):].split('.', 1)
        if head.isdigit() and suffix in ROW_FIELDS:
            indices.add(int(head))
    return sorted(indices)


def _control_key(control):
    return '%s-%s.%s' % (ITEM_PREFIX, control, CONTROL_KEY)


class RepairLedger:
    """Holds the signed versions and applies atomic correction rounds."""

    def __init__(self, schema=None):
        self.schema = schema or RepairFormSchema()
        self._versions = []

    # ------------------------------------------------------------------
    # read side
    # ------------------------------------------------------------------
    @property
    def versions(self):
        return tuple(self._versions)

    @property
    def current(self):
        if not self._versions:
            raise LookupError('no version has been signed yet')
        return self._versions[-1]

    def locate(self, control, version_id=None):
        """Current flat control names backing physical ``control``.

        Follows the ``_control`` stamp, so after list compression the
        real control 7 is still found even though its keys are now
        ``item-0.*``.
        """
        version = self._get_version(version_id)
        physical_index = None
        for index in _physical_indices(version.flat):
            if version.flat.get(_control_key(index)) == control:
                physical_index = index
                break
        if physical_index is None:
            raise LookupError(
                'control %s not found in version %s'
                % (control, version.version_id))
        return sorted(
            key for key in version.flat
            if key.startswith('%s-%s.' % (ITEM_PREFIX, physical_index))
            and not key.endswith('.' + CONTROL_KEY))

    def physical_order(self, version_id=None):
        """Flattened physical order: ``[(flattened_index, control_id), ...]``.

        Trailing empty padding produced by ``--repetitions`` has no
        control id and therefore never appears here.
        """
        version = self._get_version(version_id)
        result = []
        for flattened_index, physical_index in enumerate(
                _physical_indices(version.flat)):
            control = version.flat.get(_control_key(physical_index))
            result.append((flattened_index, control))
        return result

    def flattened_preview(self, version_id=None):
        """What ``variable_decode`` produces, including trailing '' pads."""
        version = self._get_version(version_id)
        return variable_decode(version.flat).get(ITEM_PREFIX, [])

    # ------------------------------------------------------------------
    # write side
    # ------------------------------------------------------------------
    def sign_original(self, flat):
        """Validate and sign the first effective original sheet.

        Every surviving physical index gets a ``_control`` stamp so
        later rounds can follow a row even after list compression.
        """
        stamped = self._stamp_controls(flat)
        table = self.validate(stamped)
        version = self._make_version(len(self._versions), stamped, table)
        self._versions.append(version)
        return self._voucher(version)

    def submit_round(self, tickets):
        """Apply one ordered, atomic round of correction tickets.

        Returns a :class:`SuccessVoucher` on success or a
        :class:`RejectedRound` on failure; in the failure case the
        previously signed version is retained untouched.
        """
        tickets = tuple(tickets)
        if not tickets:
            raise ValueError('a round needs at least one ticket')
        base = self.current
        for ticket in tickets:
            if ticket.base_version != base.version_id:
                return self._reject(
                    'stale base version', {}, (
                        'ticket %s based on v%s, current is v%s'
                        % (ticket.ticket_id, ticket.base_version,
                           base.version_id),), base.version_id)

        try:
            candidate = self._merge(base, tickets)
        except CorrectionConflict as conflict:
            return self._reject(
                'correction conflict', {}, conflict.conflicts,
                base.version_id)

        try:
            table = self.validate(candidate)
        except Invalid as invalid:
            encoded = invalid.unpack_errors(encode_variables=True)
            return self._reject(
                'schema rejected the merged sheet', encoded,
                (), base.version_id, candidate=candidate)

        version = self._make_version(base.version_id + 1, candidate, table)
        self._versions.append(version)
        return self._voucher(version)

    def validate(self, flat):
        """Run the ordinary ``schema.to_python`` over a flat sheet."""
        converted = self.schema.to_python(variable_decode(flat))
        return tuple(converted.get(ITEM_PREFIX, []) or [])

    def errors_by_control(self, flat, encoded_errors):
        """Map flattened error keys (``item-0.confirm``) back to controls."""
        index_to_control = {
            flattened_index: control
            for flattened_index, control in self._control_map(flat)}
        result = {}
        for key, message in encoded_errors.items():
            parsed = self._parse_item_key(key)
            if parsed is None:
                result.setdefault(None, {})[key] = message
                continue
            flattened_index, field_name = parsed
            control = index_to_control.get(flattened_index)
            result.setdefault(control, {})[field_name] = message
        return result

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------
    def _get_version(self, version_id):
        if version_id is None:
            return self.current
        for version in self._versions:
            if version.version_id == version_id:
                return version
        raise LookupError('unknown version: %s' % version_id)

    def _make_version(self, version_id, flat, table):
        return Version(
            version_id, dict(flat), tuple(table),
            self._locations(flat))

    def _locations(self, flat):
        locations = {}
        for physical_index in _physical_indices(flat):
            control = flat.get(_control_key(physical_index))
            if control is None:
                continue
            locations[control] = sorted(
                key for key in flat
                if key.startswith('%s-%s.' % (ITEM_PREFIX, physical_index))
                and not key.endswith('.' + CONTROL_KEY))
        return locations

    def _voucher(self, version):
        return SuccessVoucher(
            version.version_id, dict(version.flat), version.table,
            dict(version.locations))

    def _control_map(self, flat):
        result = []
        for flattened_index, physical_index in enumerate(
                _physical_indices(flat)):
            result.append(
                (flattened_index, flat.get(_control_key(physical_index))))
        return result

    @staticmethod
    def _parse_item_key(key):
        prefix = ITEM_PREFIX + '-'
        if not key.startswith(prefix) or '.' not in key:
            return None
        head, field_name = key[len(prefix):].split('.', 1)
        if not head.isdigit():
            return None
        return int(head), field_name

    def _merge(self, base, tickets):
        candidate = dict(base.flat)
        # physical control id -> physical list index in the base sheet
        control_to_physical = {}
        for physical_index in _physical_indices(candidate):
            control = candidate.get(_control_key(physical_index))
            if control is not None:
                control_to_physical[control] = physical_index

        deleted = set()
        withdrawn = {}
        cell_writes = {}
        conflicts = []
        for ticket in tickets:
            for operation in ticket.operations:
                control = operation.control
                if control not in control_to_physical:
                    conflicts.append(
                        'ticket %s touches unknown control %s'
                        % (ticket.ticket_id, control))
                    continue
                if isinstance(operation, DeleteRow):
                    if control in deleted or control in cell_writes \
                            or control in withdrawn:
                        conflicts.append(
                            'ticket %s deletes control %s which another '
                            'ticket also modifies'
                            % (ticket.ticket_id, control))
                    deleted.add(control)
                    continue
                if control in deleted:
                    conflicts.append(
                        'ticket %s modifies control %s which another '
                        'ticket deletes'
                        % (ticket.ticket_id, control))
                    continue
                if isinstance(operation, WithdrawCell):
                    slot = withdrawn.setdefault(control, set())
                    if operation.field_name in cell_writes.get(control, {}):
                        conflicts.append(
                            'ticket %s withdraws %s of control %s but '
                            'another ticket writes it'
                            % (ticket.ticket_id, operation.field_name,
                               control))
                        continue
                    slot.add(operation.field_name)
                    continue
                if operation.field_name in withdrawn.get(control, set()):
                    conflicts.append(
                        'ticket %s writes %s of control %s but another '
                        'ticket withdraws it'
                        % (ticket.ticket_id, operation.field_name, control))
                    continue
                slot = cell_writes.setdefault(
                    control, {})
                previous = slot.get(operation.field_name)
                if previous is not None and previous[0] != operation.value:
                    conflicts.append(
                        'ticket %s writes %r to %s of control %s but '
                        'ticket %s already wrote %r'
                        % (ticket.ticket_id, operation.value,
                           operation.field_name, control,
                           previous[1], previous[0]))
                    continue
                slot.setdefault(
                    operation.field_name, (operation.value, ticket.ticket_id))

        if conflicts:
            raise CorrectionConflict(list(dict.fromkeys(conflicts)))

        for control in deleted:
            physical_index = control_to_physical[control]
            for key in [
                '%s-%s.%s' % (ITEM_PREFIX, physical_index, field_name)
                for field_name in ROW_FIELDS
            ] + [_control_key(physical_index)]:
                candidate.pop(key, None)

        for control, fields in withdrawn.items():
            physical_index = control_to_physical[control]
            for field_name in fields:
                candidate.pop(
                    '%s-%s.%s' % (ITEM_PREFIX, physical_index, field_name),
                    None)

        for control, writes in cell_writes.items():
            physical_index = control_to_physical[control]
            for field_name, (value, _ticket_id) in writes.items():
                candidate['%s-%s.%s'
                          % (ITEM_PREFIX, physical_index, field_name)] = value

        remaining = _physical_indices(candidate)
        for physical_index in list(control_to_physical.values()):
            if physical_index not in remaining:
                candidate.pop(_control_key(physical_index), None)
        candidate[REPETITIONS_KEY] = str(len(remaining))
        # Only recompress physical indexes when a row actually
        # disappeared; an edit-only round keeps the approved physical
        # names (e.g. item-7.*) untouched.
        if remaining != sorted(control_to_physical.values()):
            candidate = self._renumber(candidate, remaining)
        return candidate

    def _stamp_controls(self, flat):
        stamped = dict(flat)
        for physical_index in _physical_indices(stamped):
            key = _control_key(physical_index)
            if key not in stamped:
                stamped[key] = physical_index
        return stamped

    def _renumber(self, flat, remaining):
        """Recompress physical indexes so list compression stays consistent."""
        renumbered = dict(flat)
        for new_index, old_index in enumerate(remaining):
            if new_index == old_index:
                continue
            for suffix in ROW_FIELDS + (CONTROL_KEY,):
                old_key = '%s-%s.%s' % (ITEM_PREFIX, old_index, suffix)
                new_key = '%s-%s.%s' % (ITEM_PREFIX, new_index, suffix)
                if old_key in renumbered:
                    renumbered[new_key] = renumbered.pop(old_key)
        return renumbered

    def _reject(self, reason, encoded_errors, conflicts, retained_version,
                candidate=None):
        errors_by_control = {}
        if encoded_errors and candidate is not None:
            errors_by_control = self.errors_by_control(
                candidate, encoded_errors)
        return RejectedRound(
            reason, dict(encoded_errors), errors_by_control,
            tuple(conflicts), retained_version)
