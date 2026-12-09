"""Receipt record model and typed JSON value helpers."""
from __future__ import annotations
import copy
from decimal import Decimal
import hashlib
import json

from pypyr.receiving.errors import InvalidFieldValue, SpecError

FORMAL_KINDS = ('completion', 'attempt', 'skip', 'withdrawal')
SETTLING_KIND = 'completion'
PLAIN_VALUE = 'value'
NULL_VALUE = 'null'
MISSING = 'missing'


def canonical_json(value):
    """Serialize value as canonical JSON with stable key order.

    JSON type and value are preserved: 1, "1" and True do not collide.

    Raises:
        InvalidFieldValue: value is not JSON-serializable.
    """
    try:
        return json.dumps(value,
                          sort_keys=True,
                          separators=(',', ':'),
                          ensure_ascii=False,
                          allow_nan=False)
    except (TypeError, ValueError) as err:
        raise InvalidFieldValue(
            f"value {value!r} is not a JSON scalar/object/array.") from err


def ensure_json(value, path='field'):
    """Return a deep copy of value after checking JSON compatibility."""
    try:
        canonical_json(value)
    except InvalidFieldValue as err:
        raise InvalidFieldValue(f"{path}: {err}") from None
    return copy.deepcopy(value)


def field_presence(fields, field):
    """Return (presence, value) for one field.

    A missing key and an explicit JSON null are distinct presences.
    """
    if field not in fields:
        return MISSING, None
    value = fields[field]
    if value is None:
        return NULL_VALUE, None
    return PLAIN_VALUE, value


def _normalized_json(value):
    """Normalize one JSON number for equality.

    JSON has a single number type, so 1 and 1.0 are the same value while 1,
    "1" and true are three different types. Integral floats normalize to int
    so they compare equal to the equivalent integer.
    """
    if isinstance(value, bool):
        return ('bool', value)
    if isinstance(value, int):
        return ('number', Decimal(value))
    if isinstance(value, float):
        return ('number', Decimal(value))
    if isinstance(value, list):
        return ('array', tuple(_normalized_json(item) for item in value))
    if isinstance(value, dict):
        return ('object',
                sorted((key, _normalized_json(item))
                       for key, item in value.items()))
    if isinstance(value, str):
        return ('string', value)
    if value is None:
        return ('null', None)
    return ('other', value)


def json_equal(first, second):
    """True when two values are equal by JSON type and value.

    Uses Python equality for JSON scalars after normalizing numbers, so JSON
    object key order never matters. A string "1" never equals the number 1.
    """
    return _normalized_json(first) == _normalized_json(second)


def _content_identity(record):
    """Content that identifies a formal record independent of id and time."""
    return {
        'kind': record.kind,
        'work_order': record.work_order,
        'step': record.step,
        'branch': record.branch,
        'outcome': record.outcome,
        'fields': record.fields,
        'material': record.material,
        'revision': record.revision,
        'actor': record.actor,
        'source': record.source,
        'swallowed': record.swallowed,
    }


def receipt_fingerprint(record):
    """Content sha256 that ignores receipt id, write time and sequence.

    Two submissions describing the same formal outcome share this fingerprint,
    which is how a resubmission dedupes even if a retry invented a new id.
    """
    encoded = canonical_json(_content_identity(record)).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def receipt_digest(record):
    """Stable sha256 over the formal record content, including its id."""
    payload = dict(_content_identity(record))
    payload['receipt_id'] = record.receipt_id
    encoded = canonical_json(payload).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


class Receipt:
    """A formal record for one stable (work order, step) identity.

    Attributes:
        receipt_id: unique, caller-supplied id of this receipt.
        kind: 'completion' is the only kind that settles a step as done.
            'attempt' records a try that did not settle. 'skip' records a
            deliberate bypass and leaves the step not done. 'withdrawal'
            retires a whole approved branch group.
        work_order: stable work order identity.
        step: stable step identity inside the work order. For a withdrawal
            this is the withdrawal group id.
        branch: branch identity. For a withdrawal this is the group id.
        outcome: free-form outcome for completion/attempt/skip records.
        fields: mapping branch field to typed JSON value.
        material: display material. Never used for lookup or identity.
        revision: formal revision this record belongs to.
        actor: who performed the action.
        source: provenance of the receipt.
        swallowed: True when this attempt's failure was swallowed.
        seq: store-assigned monotonically increasing journal sequence.
    """

    __slots__ = ['receipt_id', 'kind', 'work_order', 'step', 'branch',
                 'outcome', 'fields', 'material', 'revision', 'actor',
                 'source', 'swallowed', 'seq', 'written_at', 'digest_value']

    def __init__(self, receipt_id, work_order, step, kind='completion',
                 branch='main', outcome=None, fields=None, material=None,
                 revision=1, actor=None, source=None, swallowed=False,
                 seq=0, written_at=None):
        """Create a receipt record in memory. Validation happens on append."""
        self.receipt_id = receipt_id
        self.work_order = work_order
        self.step = step
        self.kind = kind
        self.branch = branch
        self.outcome = outcome
        self.fields = fields or {}
        self.material = material
        self.revision = revision
        self.actor = actor
        self.source = source
        self.swallowed = swallowed
        self.seq = seq
        self.written_at = written_at
        # Frozen at validation/write time so later mutation cannot move it.
        self.digest_value = None

    @property
    def identity(self):
        """Stable identity tuple: (work order, step)."""
        return (self.work_order, self.step)

    @property
    def digest(self):
        """Content digest that excludes write time."""
        if self.digest_value:
            return self.digest_value
        return receipt_digest(self)

    @property
    def fingerprint(self):
        """Content hash independent of receipt_id and write time."""
        return receipt_fingerprint(self)

    def to_json(self):
        """Serialize to a JSON-safe dict for the journal."""
        return {
            'receipt_id': self.receipt_id,
            'kind': self.kind,
            'work_order': self.work_order,
            'step': self.step,
            'branch': self.branch,
            'outcome': self.outcome,
            'fields': copy.deepcopy(self.fields),
            'material': copy.deepcopy(self.material),
            'revision': self.revision,
            'actor': self.actor,
            'source': self.source,
            'swallowed': self.swallowed,
            'seq': self.seq,
            'written_at': self.written_at,
            'digest': self.digest,
            'fingerprint': self.fingerprint,
        }

    @classmethod
    def from_json(cls, payload):
        """Rehydrate from journal JSON."""
        record = cls(receipt_id=payload['receipt_id'],
                     work_order=payload['work_order'],
                     step=payload['step'],
                     kind=payload.get('kind', 'completion'),
                     branch=payload.get('branch', 'main'),
                     outcome=payload.get('outcome'),
                     fields=payload.get('fields') or {},
                     material=payload.get('material'),
                     revision=payload.get('revision', 1),
                     actor=payload.get('actor'),
                     source=payload.get('source'),
                     swallowed=payload.get('swallowed', False),
                     seq=payload.get('seq', 0),
                     written_at=payload.get('written_at'))
        record.digest_value = payload.get('digest')
        return record

    def __repr__(self):
        """Diagnostic repr without exposing material."""
        return (f"{type(self).__name__}(receipt_id={self.receipt_id!r}, "
                f"work_order={self.work_order!r}, step={self.step!r}, "
                f"kind={self.kind!r}, branch={self.branch!r}, "
                f"seq={self.seq!r})")

    def validate(self):
        """Validate record identity and JSON field types.

        Raises:
            SpecError: missing mandatory identity fields, bad kind or bad
                scalar attributes.
            InvalidFieldValue: a field value is not JSON-compatible.
        """
        for label in ('receipt_id', 'work_order', 'step', 'branch'):
            value = getattr(self, label)
            if not isinstance(value, str) or not value:
                raise SpecError(
                    f"receipt {label} must be a non-empty string.")

        if self.kind not in FORMAL_KINDS:
            raise SpecError(
                f"receipt kind must be one of {FORMAL_KINDS}, got "
                f"{self.kind!r}.")

        if not isinstance(self.fields, dict):
            raise SpecError('receipt fields must be a mapping.')

        self.fields = ensure_json(self.fields, 'receipt.fields')

        if self.material is not None:
            self.material = ensure_json(self.material, 'receipt.material')

        for label in ('outcome', 'actor', 'source'):
            value = getattr(self, label)
            if value is not None and not isinstance(value, str):
                raise SpecError(f"receipt {label} must be a string or null.")

        if not isinstance(self.swallowed, bool):
            raise SpecError('receipt swallowed must be a bool.')

        if isinstance(self.revision, bool) or not isinstance(
                self.revision, int):
            raise SpecError('receipt revision must be an integer.')
        if self.revision < 1:
            raise SpecError('receipt revision must be >= 1.')

        if isinstance(self.seq, bool) or not isinstance(self.seq, int):
            raise SpecError('receipt seq must be an integer.')
        if self.seq < 0:
            raise SpecError('receipt seq must be >= 0.')

        return self
