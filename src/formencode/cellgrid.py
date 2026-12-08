"""
Physical cell-position tracing for FormEncode forms.

The ordinary :func:`formencode.variabledecode.variable_decode` compacts
sparse numeric indexes.  A submission that names physical slots
``rows-0007`` and ``rows-0009`` (with the empty slot 8 omitted) becomes
a two-element list addressed by compact indexes ``0`` and ``1``.  Validation
error trees and :func:`~formencode.api.Invalid.unpack_errors` encoded with
``variable_encode`` therefore speak compact names such as ``rows-1.score``,
which no longer match the physical names (including preserved leading zeros
like ``rows-0009.score``) in the template.  Inline errors then mark the
wrong control after a round trip.

This module provides the missing bidirectional mapping:

* :class:`CellTrace` observes the decode/compaction and maps compact error
  paths back to the real physical cells and original field spellings, in
  both directions, for nested lists and custom ``dict_char``/``list_char``.
* Aliases (for example ``cell-7`` and the historical ``cell-0007``) are
  grouped by physical cell.  Aliases carrying identical evidence collapse
  to one error item; conflicting evidence is routed back to the two actual
  controls.
* :class:`CellLedger` records signed, version-pinned corrections together
  with add/update/delete/reopen operations.  A correction only touches the
  exact revision it was signed against, so a same-number entry inserted by
  another page is never overwritten.

Every structure is sparse (dictionaries keyed by physical coordinates); a
physical position of one million with a dozen submitted items never
allocates a million-entry array.  All new behavior is opt-in: the classic
:func:`~formencode.variabledecode.variable_decode`,
:class:`~formencode.schema.Schema` and
:func:`~formencode.htmlfill.render` calls are unchanged unless a tracer or
resolver is supplied.
"""

import hmac
import hashlib
import re
import sys
from collections.abc import Mapping

from .variabledecode import variable_decode
from .api import Invalid
from . import htmlfill

__all__ = [
    'MEMORY_LIMIT_8_MIB',
    'CellGridError', 'CellMemoryLimitExceeded', 'CorrectionConflict',
    'IndexToken', 'ParsedName', 'parse_field_name', 'extract_field_names',
    'SlotInfo', 'ListMap', 'RawField', 'CellRecord', 'CellLocation',
    'NameMapping', 'TranslatedErrors',
    'AliasControl', 'AliasGroup', 'AliasReport', 'CellTrace',
    'Correction', 'CorrectionResult', 'CellEntry', 'CellLedger',
    'FormOutcome', 'InspectionForm', 'CellForm', 'GridForm',
    'decode_with_trace', 'traced_decode',
    'translate_error_tree', 'render_with_cells',
    'iter_error_leaves', 'estimate_object_memory',
    'normalize_signature',
]

MEMORY_LIMIT_8_MIB = 8 * 1024 * 1024

_REPETITIONS_SUFFIX = '--repetitions'
_NAME_ATTRIBUTE_RE = re.compile(
    r'''(?i)\bname\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))''')


class CellGridError(Exception):
    """Base class for cell-position tracing errors."""


class CellMemoryLimitExceeded(CellGridError):
    """Raised when sparse tracing structures exceed the configured budget."""


class CorrectionConflict(CellGridError):
    """Raised when a version-pinned correction cannot target its revision."""

    def __init__(self, message, reason='version_conflict',
                 current=None, correction=None):
        CellGridError.__init__(self, message)
        self.reason = reason
        self.current = current
        self.correction = correction


def _merge_message(existing, new_message):
    if existing is None or existing == '':
        return new_message
    if new_message is None or new_message == '':
        return existing
    if existing == new_message:
        return existing
    return existing + '\n' + new_message


def _evidence_key(value):
    if value is None:
        return ''
    if isinstance(value, (list, tuple)):
        return ('seq', tuple(_evidence_key(item) for item in value))
    if isinstance(value, Mapping):
        return ('map', tuple(sorted(
            (str(key), _evidence_key(item)) for key, item in value.items())))
    return str(value)


class IndexToken:
    """One numeric list segment of a parsed field name."""

    __slots__ = ('list_name', 'raw', 'position')

    def __init__(self, list_name, raw, position):
        self.list_name = list_name
        self.raw = raw
        self.position = position

    def __repr__(self):
        return 'IndexToken(%r, %r, %r)' % (
            self.list_name, self.raw, self.position)

    def __eq__(self, other):
        return (isinstance(other, IndexToken)
                and self.list_name == other.list_name
                and self.raw == other.raw
                and self.position == other.position)

    def __hash__(self):
        return hash((self.list_name, self.raw, self.position))


class ParsedName:
    """A field name split into structural keys and physical index tokens."""

    __slots__ = ('original', 'dict_char', 'list_char', 'tokens')

    def __init__(self, original, dict_char, list_char, tokens):
        self.original = original
        self.dict_char = dict_char
        self.list_char = list_char
        self.tokens = tokens

    @property
    def has_index(self):
        return any(kind == 'index' for kind, _token in self.tokens)

    def physical_path(self):
        """Flat decoder-style path using physical integer positions."""
        path = []
        for kind, token in self.tokens:
            if kind == 'key':
                path.append(token)
            elif kind == 'index':
                path.append(token.list_name)
                path.append(token.position)
            elif kind == 'rep':
                path.append(token)
        return tuple(path)

    def signature(self):
        """Alias-invariant signature: leading zeros do not matter."""
        signature = []
        for kind, token in self.tokens:
            if kind == 'key':
                signature.append(('key', token))
            elif kind == 'index':
                signature.append(('index', token.list_name, token.position))
            elif kind == 'rep':
                signature.append(('rep', token))
        return tuple(signature)

    def __repr__(self):
        return 'ParsedName(%r)' % self.original


def parse_field_name(name, dict_char='.', list_char='-'):
    """Parse a flat field name with the same grammar as variable_decode.

    Numeric segments keep their original text (including leading zeros)
    alongside the integer physical position.  Non-numeric segments are
    literal keys, exactly as in :func:`variable_decode`.
    """
    original = str(name)
    tokens = []
    for part in original.split(dict_char):
        if part.endswith(_REPETITIONS_SUFFIX):
            tokens.append(('rep', part[:-len(_REPETITIONS_SUFFIX)]))
            break
        if list_char in part:
            maybe_key, index_text = part.split(list_char, 1)
            if index_text.isdigit():
                tokens.append(('index', IndexToken(
                    maybe_key, index_text, int(index_text))))
                continue
        tokens.append(('key', part))
    return ParsedName(original, dict_char, list_char, tuple(tokens))


def normalize_signature(name, dict_char='.', list_char='-'):
    """Return the leading-zero-insensitive structural signature of a name."""
    return parse_field_name(name, dict_char, list_char).signature()


def extract_field_names(form_html):
    """Return the ordered, de-duplicated ``name`` attributes in an HTML form."""
    names = []
    for match in _NAME_ATTRIBUTE_RE.finditer(form_html or ''):
        if match.group(1) is not None:
            name = match.group(1)
        elif match.group(2) is not None:
            name = match.group(2)
        else:
            name = match.group(3)
        if name is not None and name not in names:
            names.append(name)
    return names


def iter_error_leaves(errors, path=()):
    """Yield ``(compact_path, message)`` leaves of an error tree."""
    if isinstance(errors, Invalid):
        errors = errors.unpack_errors()
    if isinstance(errors, str):
        yield path, errors
        return
    if isinstance(errors, bytes):
        yield path, errors.decode('utf-8', 'replace')
        return
    if isinstance(errors, Mapping):
        for key, value in errors.items():
            if value is None:
                continue
            for leaf_path, message in iter_error_leaves(value, path + (key,)):
                yield leaf_path, message
        return
    if isinstance(errors, (list, tuple)):
        for index, value in enumerate(errors):
            if value is None:
                continue
            for leaf_path, message in iter_error_leaves(
                    value, path + (index,)):
                yield leaf_path, message
        return
    if errors is None:
        return
    yield path, str(errors)


def estimate_object_memory(obj, _seen=None, _depth=0):
    """Conservative recursive byte estimate used by the memory budget guard."""
    if _seen is None:
        _seen = set()
    if _depth > 16:
        return 0
    object_id = id(obj)
    if object_id in _seen:
        return 0
    _seen.add(object_id)
    size = sys.getsizeof(obj)
    if isinstance(obj, Mapping):
        for key, value in obj.items():
            size += estimate_object_memory(key, _seen, _depth + 1)
            size += estimate_object_memory(value, _seen, _depth + 1)
    elif isinstance(obj, (list, tuple, set, frozenset)):
        for item in obj:
            size += estimate_object_memory(item, _seen, _depth + 1)
    return size


class SlotInfo:
    """The physical slot behind one numeric list segment."""

    __slots__ = ('position', 'raw_tokens', 'names', 'first_raw')

    def __init__(self, position):
        self.position = position
        self.raw_tokens = []
        self.names = []
        self.first_raw = None

    def add_spelling(self, raw_token):
        if raw_token not in self.raw_tokens:
            self.raw_tokens.append(raw_token)
        if self.first_raw is None:
            self.first_raw = raw_token

    def add_name(self, raw_name):
        if raw_name not in self.names:
            self.names.append(raw_name)

    def preferred_raw(self):
        return self.first_raw if self.first_raw is not None else str(
            self.position)


class ListMap:
    """Sparse map of physical positions to compact ordinals for one list."""

    __slots__ = ('sort_path', 'slots', 'ordered_keys', 'compact_order',
                 'rank', 'padded_length')

    def __init__(self, sort_path):
        self.sort_path = tuple(sort_path)
        self.slots = {}
        self.ordered_keys = []
        self.compact_order = []
        self.rank = {}
        self.padded_length = None

    def slot(self, position):
        slot = self.slots.get(position)
        if slot is None:
            slot = SlotInfo(position)
            self.slots[position] = slot
        return slot


class RawField:
    """One original flat field name together with its submitted value."""

    __slots__ = ('original', 'value', 'parsed', 'compact_path', 'cell_key')

    def __init__(self, original, value, parsed, compact_path, cell_key):
        self.original = original
        self.value = value
        self.parsed = parsed
        self.compact_path = compact_path
        self.cell_key = cell_key


class CellRecord:
    """All submitted controls that belong to one physical cell."""

    __slots__ = ('key', 'fields', 'values')

    def __init__(self, key):
        self.key = key
        self.fields = []
        self.values = {}

    def add_field(self, raw_field):
        self.fields.append(raw_field)
        self.values[raw_field.original] = raw_field.value

    @property
    def spellings(self):
        return [field.original for field in self.fields]


class CellLocation:
    """Resolved physical location of a compact error path."""

    __slots__ = ('compact_path', 'cell_key', 'original_names', 'reconstructed',
                 'mapped')

    def __init__(self, compact_path, cell_key=None, original_names=None,
                 reconstructed=None, mapped=True):
        self.compact_path = compact_path
        self.cell_key = cell_key
        self.original_names = original_names or []
        self.reconstructed = reconstructed
        self.mapped = mapped


class NameMapping:
    """Bidirectional mapping for a single field name."""

    __slots__ = ('original', 'compact_name', 'compact_path', 'cell_key',
                 'known', 'parsed')

    def __init__(self, original, compact_name, compact_path, cell_key,
                 known, parsed):
        self.original = original
        self.compact_name = compact_name
        self.compact_path = compact_path
        self.cell_key = cell_key
        self.known = known
        self.parsed = parsed

    def __repr__(self):
        return 'NameMapping(original=%r, compact=%r, known=%s)' % (
            self.original, self.compact_name, self.known)


class TranslatedErrors(dict):
    """Flat original-name errors with the compact-path index retained."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.by_path = {}
        self.locations = []


class AliasControl:
    """One actual control spelling inside an alias group."""

    __slots__ = ('name', 'value', 'parsed')

    def __init__(self, name, value, parsed=None):
        self.name = name
        self.value = value
        self.parsed = parsed


class AliasGroup:
    """A set of field spellings that may denote the same physical cell."""

    def __init__(self, signature, controls, prefer_names=None):
        self.signature = signature
        self.controls = list(controls)
        self.prefer_names = set(prefer_names or ())
        values = [_evidence_key(control.value) for control in self.controls]
        if len(self.controls) == 1:
            self.status = 'single'
        elif all(value == values[0] for value in values[1:]):
            self.status = 'same_evidence'
        else:
            self.status = 'conflict'
        self.canonical_name = self._choose_canonical()

    def _choose_canonical(self):
        for control in self.controls:
            if control.name in self.prefer_names:
                return control.name
        return self.controls[0].name

    @property
    def merged(self):
        return self.status != 'conflict'

    @property
    def target_names(self):
        if self.status == 'conflict':
            return [control.name for control in self.controls]
        return [self.canonical_name]

    def __repr__(self):
        return 'AliasGroup(%s, status=%r)' % (
            [control.name for control in self.controls], self.status)


class AliasReport:
    """Result of grouping evidence by physical cell across spellings."""

    def __init__(self, groups):
        self.groups = groups

    @property
    def conflicts(self):
        return [group for group in self.groups
                if group.status == 'conflict']

    @property
    def merged_groups(self):
        return [group for group in self.groups
                if group.status in ('single', 'same_evidence')]

    def canonical_evidence(self):
        """Return ``{canonical_name: value}`` with same-evidence aliases merged."""
        result = {}
        for group in self.merged_groups:
            result[group.canonical_name] = group.controls[0].value
        for group in self.conflicts:
            for control in group.controls:
                result[control.name] = control.value
        return result

    def error_targets(self, messages=None):
        """Map each group to the control name(s) that must be marked red."""
        messages = messages or {}
        result = {}
        for group in self.groups:
            message = messages.get(group.canonical_name)
            if message is None:
                for control in group.controls:
                    if control.name in messages:
                        message = messages[control.name]
                        break
            for target in group.target_names:
                if message is not None:
                    result[target] = _merge_message(result.get(target), message)
        return result


class CellTrace:
    """Sparse bidirectional map between compact arrays and physical cells.

    Construct one with the same ``dict_char``/``list_char`` used to decode
    the submission, then call :meth:`decode` (or pass the tracer as
    ``trace=`` to :func:`variable_decode`).
    """

    def __init__(self, dict_char='.', list_char='-', memory_limit=None,
                 max_memory=None, submission=None, max_position=None,
                 max_index=None, grid_size=None, **_ignored):
        if isinstance(dict_char, Mapping):
            submission = dict_char
            dict_char = '.'
        if isinstance(list_char, Mapping):
            submission = list_char
            list_char = '-'
        self.dict_char = dict_char
        self.list_char = list_char
        self.memory_limit = memory_limit if memory_limit is not None else max_memory
        self.max_position = max_position if max_position is not None else (
            max_index if max_index is not None else grid_size)
        self.list_maps = {}
        self.submission = {}
        self.nested = None
        self.raw_fields = []
        self.path_index = {}
        self.cell_index = {}
        self.memory_used = 0
        if submission is not None:
            self.decode(submission)

    # -- observer protocol used by variable_decode -----------------------

    def record_index(self, raw_name=None, part_name=None, list_name=None,
                     index_text=None, position=None, sort_path=None,
                     dict_char=None, list_char=None, **_extra):
        if dict_char is not None:
            self.dict_char = dict_char
        if list_char is not None:
            self.list_char = list_char
        sort_path = tuple(sort_path or ())
        list_map = self._list_map(sort_path)
        slot = list_map.slot(int(position))
        slot.add_spelling(index_text)
        slot.add_name(raw_name)

    def record_compaction(self, sort_path=None, ordered_keys=None,
                          padded_length=None, **_extra):
        sort_path = tuple(sort_path or ())
        list_map = self._list_map(sort_path)
        list_map.ordered_keys = list(ordered_keys or [])
        list_map.compact_order = [
            key for key in list_map.ordered_keys
            if isinstance(key, int) and not isinstance(key, bool)]
        list_map.rank = {
            position: index
            for index, position in enumerate(list_map.compact_order)}
        list_map.padded_length = padded_length

    def _list_map(self, sort_path):
        list_map = self.list_maps.get(sort_path)
        if list_map is None:
            list_map = ListMap(sort_path)
            self.list_maps[sort_path] = list_map
        return list_map

    # -- decoding ---------------------------------------------------------

    def decode(self, submission):
        """Decode ``submission`` with tracing and return the nested tree."""
        self.submission = dict(submission)
        self.nested = variable_decode(
            self.submission, dict_char=self.dict_char,
            list_char=self.list_char, trace=self)
        self._index_raw_fields()
        self.check_memory_limit()
        return self.nested

    attach = decode

    def _index_raw_fields(self):
        self.raw_fields = []
        self.path_index = {}
        self.cell_index = {}
        for raw_name, value in self.submission.items():
            parsed = parse_field_name(
                raw_name, self.dict_char, self.list_char)
            compact_path = self.compact_path_for(parsed)
            cell_key = self.deepest_cell_key(parsed)
            raw_field = RawField(
                raw_name, value, parsed, compact_path, cell_key)
            self.raw_fields.append(raw_field)
            self.path_index.setdefault(compact_path, []).append(raw_field)
            record = self.cell_index.get(cell_key)
            if record is None:
                record = CellRecord(cell_key)
                self.cell_index[cell_key] = record
            record.add_field(raw_field)
        self.memory_used = self.estimated_memory()

    # -- coordinate conversion ------------------------------------------

    def rank_for(self, sort_path, position):
        list_map = self.list_maps.get(tuple(sort_path))
        if list_map is None:
            return None
        return list_map.rank.get(int(position))

    def preferred_raw(self, sort_path, position):
        list_map = self.list_maps.get(tuple(sort_path))
        if list_map is None:
            return str(position)
        slot = list_map.slots.get(int(position))
        if slot is None:
            return str(position)
        return slot.preferred_raw()

    def deepest_cell_key(self, parsed):
        """Physical coordinate of the deepest index segment of a name."""
        flattened = []
        cell_key = ()
        for kind, token in parsed.tokens:
            if kind == 'key':
                flattened.append(token)
            elif kind == 'index':
                flattened.append(token.list_name)
                flattened.append(token.position)
                cell_key = tuple(flattened)
            elif kind == 'rep':
                flattened.append(token)
        return cell_key

    def compact_path_for(self, parsed):
        """Convert a parsed name to the compact-tree path (ints are ranks)."""
        compact_path = []
        physical_prefix = []
        for kind, token in parsed.tokens:
            if kind == 'key':
                compact_path.append(token)
                physical_prefix.append(token)
            elif kind == 'index':
                sort_path = tuple(physical_prefix + [token.list_name])
                rank = self.rank_for(sort_path, token.position)
                compact_path.append(token.list_name)
                compact_path.append(
                    rank if rank is not None else token.position)
                physical_prefix.append(token.list_name)
                physical_prefix.append(token.position)
            elif kind == 'rep':
                compact_path.append(token)
                physical_prefix.append(token)
        return tuple(compact_path)

    def compact_path_for_name(self, name):
        return self.compact_path_for(
            parse_field_name(name, self.dict_char, self.list_char))

    def compact_name(self, name):
        """Return the compact-array spelling of a physical field name."""
        parsed = parse_field_name(name, self.dict_char, self.list_char)
        parts = []
        physical_prefix = []
        for kind, token in parsed.tokens:
            if kind == 'key':
                parts.append(token)
                physical_prefix.append(token)
            elif kind == 'index':
                sort_path = tuple(physical_prefix + [token.list_name])
                rank = self.rank_for(sort_path, token.position)
                index_text = str(rank) if rank is not None else str(
                    token.position)
                parts.append('%s%s%s' % (
                    token.list_name, self.list_char, index_text))
                physical_prefix.append(token.list_name)
                physical_prefix.append(token.position)
            elif kind == 'rep':
                parts.append(token)
                physical_prefix.append(token)
        return self.dict_char.join(parts)

    def map_name(self, name):
        parsed = parse_field_name(name, self.dict_char, self.list_char)
        compact_path = self.compact_path_for(parsed)
        known = True
        physical_prefix = []
        for kind, token in parsed.tokens:
            if kind == 'key':
                physical_prefix.append(token)
            elif kind == 'index':
                sort_path = tuple(physical_prefix + [token.list_name])
                if self.rank_for(sort_path, token.position) is None:
                    known = False
                physical_prefix.append(token.list_name)
                physical_prefix.append(token.position)
        return NameMapping(
            original=parsed.original,
            compact_name=self.compact_name(name),
            compact_path=compact_path,
            cell_key=self.deepest_cell_key(parsed),
            known=known, parsed=parsed)

    def reconstruct_name(self, compact_path):
        """Rebuild an original-style name from a compact error path."""
        parts = []
        physical_prefix = []
        index = 0
        path = tuple(compact_path)
        while index < len(path):
            token = path[index]
            if isinstance(token, str) and (
                    index + 1 < len(path)
                    and isinstance(path[index + 1], int)
                    and not isinstance(path[index + 1], bool)):
                list_name = token
                compact_rank = path[index + 1]
                sort_path = tuple(physical_prefix + [list_name])
                list_map = self.list_maps.get(sort_path)
                if list_map is not None and (
                        0 <= compact_rank < len(list_map.compact_order)):
                    physical_position = list_map.compact_order[compact_rank]
                    raw_text = self.preferred_raw(
                        sort_path, physical_position)
                else:
                    physical_position = compact_rank
                    raw_text = str(compact_rank)
                parts.append('%s%s%s' % (
                    list_name, self.list_char, raw_text))
                physical_prefix.append(list_name)
                physical_prefix.append(physical_position)
                index += 2
            else:
                parts.append(str(token))
                if isinstance(token, str):
                    physical_prefix.append(token)
                index += 1
        return self.dict_char.join(parts)

    # -- error translation -----------------------------------------------

    def translate_errors(self, errors, alias_policy='evidence',
                         prefer_names=None, template=None):
        """Translate an Invalid or unpacked error tree to original names.

        The result is a :class:`TranslatedErrors` dict keyed by the real
        original field names.  ``alias_policy`` is one of:

        * ``'evidence'`` (default): equal-evidence aliases merge to one
          item; conflicting aliases keep both actual controls.
        * ``'merge'``: always collapse alias spellings to one canonical.
        * ``'split'``: always emit every alias spelling.
        """
        preferred = set(prefer_names or ())
        if template is not None:
            preferred.update(extract_field_names(template))
        translated = TranslatedErrors()
        for path, message in iter_error_leaves(errors):
            translated.by_path[path] = _merge_message(
                translated.by_path.get(path), message)
            raw_fields = self.path_index.get(path, [])
            location = self._resolve_path(path, raw_fields, preferred,
                                          alias_policy)
            translated.locations.append(location)
            for name in location.original_names:
                translated[name] = _merge_message(
                    translated.get(name), message)
        return translated

    def _resolve_path(self, path, raw_fields, preferred, alias_policy):
        if raw_fields:
            names = self._target_names(raw_fields, preferred, alias_policy)
            cell_key = raw_fields[0].cell_key
            return CellLocation(
                compact_path=path, cell_key=cell_key,
                original_names=names, mapped=True)
        reconstructed = self.reconstruct_name(path)
        return CellLocation(
            compact_path=path, original_names=[reconstructed],
            reconstructed=reconstructed, mapped=False)

    def _target_names(self, raw_fields, preferred, alias_policy):
        if alias_policy == 'split':
            return [field.original for field in raw_fields]
        if alias_policy == 'merge' or len(raw_fields) == 1:
            return [self._canonical_name(raw_fields, preferred)]
        values = [_evidence_key(field.value) for field in raw_fields]
        same_evidence = all(value == values[0] for value in values[1:])
        if alias_policy == 'evidence' and not same_evidence:
            return [field.original for field in raw_fields]
        return [self._canonical_name(raw_fields, preferred)]

    def _canonical_name(self, raw_fields, preferred):
        for field in raw_fields:
            if field.original in preferred:
                return field.original
        for field in raw_fields:
            parsed = field.parsed
            index_tokens = [token for kind, token in parsed.tokens
                            if kind == 'index']
            if index_tokens and all(len(token.raw) == len(str(token.position))
                                    for token in index_tokens):
                return field.original
        return raw_fields[0].original

    # -- template-facing views -------------------------------------------

    def errors_for_template(self, errors, template=None, names=None):
        """Re-key translated errors onto the control names in a template."""
        if names is None and template is not None:
            names = extract_field_names(template)
        names = list(names or [])
        if isinstance(errors, TranslatedErrors):
            by_path = dict(errors.by_path)
            flat = dict(errors)
        elif isinstance(errors, Invalid) or (
                isinstance(errors, Mapping) and (
                    hasattr(errors, 'error_dict')
                    or hasattr(errors, 'error_list'))):
            translated = self.translate_errors(errors, template=template)
            by_path = dict(translated.by_path)
            flat = dict(translated)
        elif isinstance(errors, Mapping):
            flat = dict(errors)
            by_path = {}
            for name, message in flat.items():
                path = self.compact_path_for_name(name)
                by_path.setdefault(path, message)
        else:
            translated = self.translate_errors(errors, template=template)
            by_path = dict(translated.by_path)
            flat = dict(translated)
        result = {}
        for template_name in names:
            message = self._message_for_template_name(
                template_name, by_path, flat)
            if message is not None and message != '':
                result[template_name] = _merge_message(
                    result.get(template_name), message)
        return result

    def cell_compact_path(self, parsed):
        """Compact path ending at the deepest index slot (the cell itself)."""
        compact_path = []
        physical_prefix = []
        cell_path = ()
        for kind, token in parsed.tokens:
            if kind == 'key':
                compact_path.append(token)
                physical_prefix.append(token)
            elif kind == 'index':
                sort_path = tuple(physical_prefix + [token.list_name])
                rank = self.rank_for(sort_path, token.position)
                compact_path.append(token.list_name)
                compact_path.append(
                    rank if rank is not None else token.position)
                physical_prefix.append(token.list_name)
                physical_prefix.append(token.position)
                cell_path = tuple(compact_path)
            elif kind == 'rep':
                compact_path.append(token)
                physical_prefix.append(token)
        return cell_path

    def _message_for_template_name(self, template_name, by_path, flat):
        parsed = parse_field_name(
            template_name, self.dict_char, self.list_char)
        path = self.compact_path_for(parsed)
        if path in by_path:
            return by_path[path]
        cell_path = self.cell_compact_path(parsed)
        if cell_path and cell_path in by_path:
            return by_path[cell_path]
        if template_name in flat:
            return flat[template_name]
        for original_name, message in flat.items():
            if self.normalized_matches(original_name, template_name):
                return message
        return None

    def error_for_control(self, control_name, errors):
        """Resolver hook used by :class:`formencode.htmlfill.FillingParser`."""
        if isinstance(errors, TranslatedErrors):
            by_path = dict(errors.by_path)
            flat = dict(errors)
        elif isinstance(errors, Mapping):
            by_path = {}
            for name, message in errors.items():
                by_path.setdefault(self.compact_path_for_name(name), message)
            flat = dict(errors)
        else:
            return None
        return self._message_for_template_name(control_name, by_path, flat)

    def default_for_control(self, control_name, defaults):
        """Resolver hook used by :class:`formencode.htmlfill.FillingParser`."""
        if isinstance(defaults, Mapping) and control_name in defaults:
            return defaults[control_name]
        path = self.compact_path_for_name(control_name)
        raw_fields = self.path_index.get(path)
        if raw_fields:
            return raw_fields[0].value
        mapping = self.map_name(control_name)
        record = self.cell_index.get(mapping.cell_key)
        if record is not None and record.fields:
            return record.fields[0].value
        if isinstance(defaults, Mapping):
            for name, value in defaults.items():
                if self.normalized_matches(name, control_name):
                    return value
        return None

    def normalized_matches(self, name_a, name_b):
        return normalize_signature(
            name_a, self.dict_char, self.list_char
        ) == normalize_signature(name_b, self.dict_char, self.list_char)

    def defaults_for_template(self, submission=None, template=None, names=None):
        """Build defaults keyed by template names, preserving raw values."""
        source = self.submission if submission is None else dict(submission)
        result = dict(source)
        if names is None and template is not None:
            names = extract_field_names(template)
        for template_name in names or []:
            if template_name in result:
                continue
            path = self.compact_path_for_name(template_name)
            raw_fields = self.path_index.get(path)
            if raw_fields:
                result[template_name] = raw_fields[0].value
                continue
            mapping = self.map_name(template_name)
            record = self.cell_index.get(mapping.cell_key)
            if record is not None and record.fields:
                result[template_name] = record.fields[0].value
        return result

    # -- alias report -----------------------------------------------------

    def resolve_aliases(self, evidence=None, prefer_names=None):
        """Group evidence spellings by physical cell and compare evidence."""
        if evidence is None:
            evidence = self.submission
        controls_by_signature = {}
        order = []
        for name, value in (evidence or {}).items():
            parsed = parse_field_name(
                name, self.dict_char, self.list_char)
            signature = parsed.signature()
            if signature not in controls_by_signature:
                controls_by_signature[signature] = []
                order.append(signature)
            controls_by_signature[signature].append(
                AliasControl(name, value, parsed))
        groups = [
            AliasGroup(
                signature, controls_by_signature[signature],
                prefer_names=prefer_names)
            for signature in order
        ]
        return AliasReport(groups)

    # -- introspection and budget ----------------------------------------

    def iter_cells(self):
        for cell_key, record in self.cell_index.items():
            yield cell_key, record

    def estimated_memory(self):
        return estimate_object_memory(self.__dict__)

    def memory_usage(self):
        """Approximate resident footprint in bytes of the sparse trace."""
        return max(self.memory_used, self.estimated_memory())

    def check_memory_limit(self):
        if self.memory_limit is None:
            return self.memory_used
        if self.memory_used > self.memory_limit:
            raise CellMemoryLimitExceeded(
                'cell trace uses about %d bytes, exceeding the %d byte '
                'limit' % (self.memory_used, self.memory_limit))
        return self.memory_used


class Correction:
    """A version-pinned local correction (signed or unsigned)."""

    _fields = (
        'op', 'position', 'path', 'key', 'version', 'identity',
        'values', 'name', 'value', 'signature', 'dict_char', 'list_char',
        'apply_to_signed',
    )

    def __init__(self, op=None, position=None, path=None, key=None,
                 version=None, identity=None, values=None, name=None,
                 value=None, signature=None, dict_char=None, list_char=None,
                 apply_to_signed=False, **extra):
        self.op = op
        self.position = position
        self.path = tuple(path) if path is not None else None
        self.key = tuple(key) if key is not None else None
        self.version = version
        self.identity = identity
        self.values = dict(values) if values else None
        if name is not None:
            patch = dict(self.values or {})
            patch[name] = value
            self.values = patch
        self.signature = signature
        self.dict_char = dict_char
        self.list_char = list_char
        self.apply_to_signed = apply_to_signed
        self.extra = dict(extra)

    @classmethod
    def from_any(cls, obj):
        if isinstance(obj, Correction):
            return obj
        if isinstance(obj, Mapping):
            kwargs = {key: value for key, value in obj.items()
                      if key in cls._fields or key in ('secret',)}
            return cls(**kwargs)
        raise TypeError('Correction must be a Correction or mapping, got %r'
                        % type(obj))

    def cell_key(self, trace=None):
        if self.key is not None:
            return tuple(self.key)
        if self.path is not None and self.position is not None:
            return tuple(self.path) + (self.position,)
        if self.position is not None:
            return (self.position,)
        if self.values and trace is not None:
            for field_name in self.values:
                parsed = parse_field_name(
                    field_name,
                    self.dict_char or getattr(trace, 'dict_char', '.'),
                    self.list_char or getattr(trace, 'list_char', '-'))
                key = trace.deepest_cell_key(parsed)
                if key:
                    return key
        raise ValueError(
            'correction must identify a cell via key/path/position/values')

    def signable_payload(self):
        return {
            'op': self.op or 'update',
            'key': list(self.key) if self.key is not None else None,
            'position': self.position,
            'path': list(self.path) if self.path is not None else None,
            'version': self.version,
            'identity': self.identity,
            'values': self.values or {},
        }

    def canonical_bytes(self):
        import json
        return json.dumps(
            self.signable_payload(), sort_keys=True,
            separators=(',', ':'), ensure_ascii=False).encode('utf-8')

    def __repr__(self):
        return 'Correction(op=%r, key=%r, version=%r)' % (
            self.op, self.key, self.version)


class CorrectionResult:
    """Outcome of applying a :class:`Correction` to a :class:`CellLedger`."""

    def __init__(self, applied, op, key=None, reason=None, entry=None,
                 event=None, correction=None):
        self.applied = applied
        self.op = op
        self.key = key
        self.reason = reason
        self.entry = entry
        self.event = event
        self.correction = correction

    def __bool__(self):
        return self.applied

    def __repr__(self):
        return 'CorrectionResult(applied=%s, op=%r, key=%r, reason=%r)' % (
            self.applied, self.op, self.key, self.reason)


class CellEntry:
    """The current state of one physical cell at one generation."""

    def __init__(self, key, identity, version=1, status='present',
                 created_op='add'):
        self.key = tuple(key)
        self.identity = identity
        self.version = version
        self.status = status
        self.created_op = created_op
        self.values = {}
        self.aliases = {}
        self.history = []

    def apply_values(self, values):
        for name, value in (values or {}).items():
            self.values[name] = value
            self.aliases[name] = value

    def to_dict(self):
        return {
            'key': self.key,
            'identity': self.identity,
            'version': self.version,
            'status': self.status,
            'created_op': self.created_op,
            'values': dict(self.values),
            'history': list(self.history),
        }


class CellLedger:
    """Versioned registry of physical cells and signed corrections.

    The ledger is intentionally sparse and keeps an append-only event log so
    that add, update, delete and true empty-slot reopen operations remain
    distinguishable.
    """

    def __init__(self, trace=None, secret=None, memory_limit=None):
        self.trace = trace
        if isinstance(secret, str):
            secret = secret.encode('utf-8')
        self.secret = secret
        self.memory_limit = memory_limit
        self.cells = {}
        self.generations = {}
        self.empty_slots = set()
        self.events = []
        self.attempts = []
        self._sequence = 0

    def mark_slot_empty(self, key):
        """Record that a physical slot is genuinely empty (grid layout)."""
        key = tuple(key)
        self.empty_slots.add(key)
        return self

    # -- seeding ----------------------------------------------------------

    def seed_from_submission(self, submission, trace=None):
        tracer = trace or self.trace or CellTrace()
        if tracer.nested is None or tracer.submission != dict(submission):
            tracer.decode(submission)
        self.trace = tracer
        for cell_key, record in tracer.cell_index.items():
            self._sequence += 1
            identity = 'entry-%d' % self._sequence
            entry = CellEntry(cell_key, identity, version=1,
                             created_op='add')
            entry.apply_values(record.values)
            self.cells[cell_key] = entry
            self.generations.setdefault(cell_key, []).append(entry)
            self._record('seed', cell_key, entry, True, 'seed',
                         {'identity': identity, 'version': 1})
        return self

    # -- signing ----------------------------------------------------------

    def sign(self, correction, secret=None):
        correction = Correction.from_any(correction)
        key = secret if secret is not None else self.secret
        if isinstance(key, str):
            key = key.encode('utf-8')
        if key is None:
            raise ValueError('a secret is required to sign a correction')
        digest = hmac.new(key, correction.canonical_bytes(),
                          hashlib.sha256).hexdigest()
        correction.signature = digest
        return correction

    def verify(self, correction):
        correction = Correction.from_any(correction)
        if self.secret is None or not correction.signature:
            return True
        expected = hmac.new(
            self.secret, correction.canonical_bytes(),
            hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, correction.signature)

    # -- event bookkeeping ------------------------------------------------

    def _next_sequence(self):
        self._sequence += 1
        return self._sequence

    def _record(self, op, key, entry, applied, reason, details=None):
        event = {
            'seq': self._next_sequence(),
            'op': op,
            'key': tuple(key) if key is not None else None,
            'applied': applied,
            'reason': reason,
            'identity': getattr(entry, 'identity', None),
            'version': getattr(entry, 'version', None),
            'status': getattr(entry, 'status', None),
            'details': details or {},
        }
        self.events.append(event)
        if self.memory_limit is not None:
            used = estimate_object_memory(self.__dict__)
            if used > self.memory_limit:
                raise CellMemoryLimitExceeded(
                    'cell ledger uses about %d bytes, exceeding %d'
                    % (used, self.memory_limit))
        return event

    def _reject(self, correction, op, key, reason, current, strict):
        event = self._record(
            op, key, current, False, reason,
            {'signed_version': correction.version,
             'signed_identity': correction.identity})
        result = CorrectionResult(
            False, op, key=key, reason=reason, entry=current,
            event=event, correction=correction)
        if strict:
            raise CorrectionConflict(
                'correction %r rejected: %s' % (correction, reason),
                reason=reason, current=current, correction=correction)
        return result

    # -- applying corrections --------------------------------------------

    def apply(self, correction, strict=False, on_conflict='reject'):
        correction = Correction.from_any(correction)
        self.attempts.append(correction)
        if self.secret is not None and correction.signature and (
                not self.verify(correction)):
            key = self._safe_key(correction)
            return self._reject(correction, correction.op or 'update',
                                key, 'bad_signature',
                                self.cells.get(key), strict)
        key = correction.cell_key(self.trace)
        current = self.cells.get(key)
        op = (correction.op or 'update').lower()
        if op in ('add', 'insert', 'create'):
            return self._apply_add(correction, key, current, strict)
        if op in ('reopen', 'reopen_slot'):
            return self._apply_reopen(correction, key, current, strict)
        if op in ('delete', 'remove', 'tombstone'):
            return self._apply_delete(correction, key, current, strict)
        return self._apply_update(
            correction, key, current, strict, on_conflict)

    @staticmethod
    def _safe_key(correction):
        try:
            return correction.cell_key()
        except ValueError:
            return None

    def _pin_matches(self, correction, entry):
        if correction.version is not None and correction.version != entry.version:
            return False, 'version_conflict'
        if correction.identity is not None and correction.identity != entry.identity:
            return False, 'identity_conflict'
        return True, None

    def _apply_update(self, correction, key, current, strict, on_conflict):
        if current is None:
            return self._reject(
                correction, 'update', key, 'missing_cell', None, strict)
        matches, reason = self._pin_matches(correction, current)
        if not matches:
            if on_conflict == 'apply_signed':
                target = self._find_generation(
                    key, correction.version, correction.identity)
                if target is not None and target is not current:
                    target.apply_values(correction.values)
                    target.history.append({
                        'seq': self._sequence + 1, 'op': 'update_signed',
                        'version': target.version,
                        'changes': dict(correction.values or {})})
                    event = self._record(
                        'update_signed', key, target, True,
                        'applied_to_signed_revision',
                        {'changes': dict(correction.values or {})})
                    return CorrectionResult(
                        True, 'update', key=key,
                        reason='applied_to_signed_revision', entry=target,
                        event=event, correction=correction)
            return self._reject(
                correction, 'update', key, reason, current, strict)
        changes = dict(correction.values or {})
        current.apply_values(changes)
        current.history.append({
            'seq': self._sequence + 1, 'op': 'update',
            'version': current.version, 'changes': changes})
        event = self._record(
            'update', key, current, True, 'applied', {'changes': changes})
        return CorrectionResult(
            True, 'update', key=key, reason='applied', entry=current,
            event=event, correction=correction)

    def _find_generation(self, key, version, identity):
        for entry in reversed(self.generations.get(key, [])):
            if version is not None and entry.version != version:
                continue
            if identity is not None and entry.identity != identity:
                continue
            return entry
        return None

    def _apply_add(self, correction, key, current, strict):
        identity = correction.identity or 'entry-%d' % (self._sequence + 1)
        entry = CellEntry(
            key, identity, version=correction.version or 1,
            status='present', created_op='add')
        entry.apply_values(correction.values)
        self.cells[key] = entry
        self.generations.setdefault(key, []).append(entry)
        event = self._record(
            'add', key, entry, True, 'added',
            {'identity': identity, 'replaced_generation':
             getattr(current, 'identity', None)})
        return CorrectionResult(
            True, 'add', key=key, reason='added', entry=entry,
            event=event, correction=correction)

    def _apply_reopen(self, correction, key, current, strict):
        if current is not None and current.status == 'present':
            return self._reject(
                correction, 'reopen', key, 'slot_occupied', current, strict)
        if current is None and key not in self.empty_slots:
            return self._reject(
                correction, 'reopen', key, 'missing_cell', None, strict)
        identity = correction.identity or 'entry-%d' % (self._sequence + 1)
        entry = CellEntry(
            key, identity, version=correction.version or 1,
            status='present', created_op='reopen')
        entry.apply_values(correction.values)
        self.cells[key] = entry
        self.empty_slots.discard(key)
        self.generations.setdefault(key, []).append(entry)
        event = self._record(
            'reopen', key, entry, True, 'reopened_empty_slot',
            {'identity': identity, 'previous_status':
             getattr(current, 'status', 'empty')})
        return CorrectionResult(
            True, 'reopen', key=key, reason='reopened_empty_slot',
            entry=entry, event=event, correction=correction)

    def _apply_delete(self, correction, key, current, strict):
        if current is None:
            return self._reject(
                correction, 'delete', key, 'missing_cell', None, strict)
        matches, reason = self._pin_matches(correction, current)
        if not matches:
            return self._reject(
                correction, 'delete', key, reason, current, strict)
        current.status = 'deleted'
        current.history.append({
            'seq': self._sequence + 1, 'op': 'delete',
            'version': current.version})
        event = self._record(
            'delete', key, current, True, 'deleted',
            {'identity': current.identity, 'version': current.version})
        return CorrectionResult(
            True, 'delete', key=key, reason='deleted', entry=current,
            event=event, correction=correction)

    # -- views ------------------------------------------------------------

    def get(self, key):
        return self.cells.get(tuple(key))

    def op_counts(self):
        counts = {}
        for event in self.events:
            if event['applied']:
                counts[event['op']] = counts.get(event['op'], 0) + 1
        return counts

    def snapshot(self, include_deleted=False):
        """Return ``{original_name: value}`` for the current generations."""
        result = {}
        for key, entry in self.cells.items():
            if entry.status == 'deleted' and not include_deleted:
                continue
            for name, value in entry.values.items():
                result[name] = value
        return result

    def estimated_memory(self):
        return estimate_object_memory(self.__dict__)

    def memory_usage(self):
        return self.estimated_memory()


class FormOutcome:
    """Artifacts of one traced submit/validate/render cycle."""

    def __init__(self, submission, trace, nested, template=None):
        self.submission = submission
        self.trace = trace
        self.nested = nested
        self.template = template
        self.valid = False
        self.value = None
        self.invalid = None
        self.error_tree = None
        self.flat_errors = {}
        self.template_errors = {}
        self.html = None

    @property
    def ok(self):
        return self.valid


class InspectionForm:
    """High-level facade tying tracing, validation, ledger and rendering.

    The typical acceptance flow is::

        form = InspectionForm(schema=MySchema(), template=template_html)
        outcome = form.submit(original_submission)
        assert outcome.flat_errors['rows-0009.score']
        assert 'class="error"' in outcome.html on the 0009 control
        result = form.apply_correction(signed_correction)
        assert result.applied
        html = form.render_current()
    """

    def __init__(self, schema=None, template=None, dict_char='.',
                 list_char='-', memory_limit=None, ledger_secret=None):
        self.schema = schema
        self.template = template
        self.dict_char = dict_char
        self.list_char = list_char
        self.memory_limit = memory_limit
        self.ledger_secret = ledger_secret
        self.trace = None
        self.ledger = None
        self.outcome = None

    def new_trace(self):
        return CellTrace(
            dict_char=self.dict_char, list_char=self.list_char,
            memory_limit=self.memory_limit)

    def submit(self, submission, template=None, validate=True):
        template = self.template if template is None else template
        self.trace = self.new_trace()
        nested = self.trace.decode(submission)
        outcome = FormOutcome(dict(submission), self.trace, nested, template)
        if validate and self.schema is not None:
            try:
                outcome.value = self.schema.to_python(nested)
                outcome.valid = True
            except Invalid as exc:
                outcome.invalid = exc
                outcome.error_tree = exc.unpack_errors()
                outcome.flat_errors = self.trace.translate_errors(
                    exc, template=template)
        if template is not None:
            outcome.template_errors = self.trace.errors_for_template(
                outcome.flat_errors, template)
            outcome.html = self.render(
                template, outcome.submission, outcome.template_errors)
        self.outcome = outcome
        self.ledger = CellLedger(
            trace=self.trace, secret=self.ledger_secret,
            memory_limit=self.memory_limit)
        self.ledger.seed_from_submission(outcome.submission, self.trace)
        return outcome

    def render(self, template=None, submission=None, errors=None,
               **render_kwargs):
        template = self.template if template is None else template
        if submission is None and self.outcome is not None:
            submission = self.outcome.submission
        if errors is None and self.outcome is not None:
            errors = self.outcome.template_errors or self.outcome.flat_errors
        defaults = submission
        if self.trace is not None and template is not None:
            defaults = self.trace.defaults_for_template(submission, template)
        render_kwargs.setdefault('force_defaults', True)
        return htmlfill.render(
            template, defaults=defaults or {}, errors=errors or {},
            **render_kwargs)

    def render_current(self, **render_kwargs):
        if self.outcome is None:
            raise CellGridError('call submit() before render_current()')
        defaults = self.ledger.snapshot() if self.ledger is not None else \
            self.outcome.submission
        if self.trace is not None:
            defaults = self.trace.defaults_for_template(
                defaults, self.outcome.template)
        return self.render(
            self.outcome.template, defaults,
            self.outcome.template_errors or self.outcome.flat_errors,
            **render_kwargs)

    def apply_correction(self, correction, strict=False, on_conflict='reject'):
        if self.ledger is None:
            raise CellGridError('call submit() before applying corrections')
        result = self.ledger.apply(
            correction, strict=strict, on_conflict=on_conflict)
        if result.applied and self.outcome is not None:
            snapshot = self.ledger.snapshot()
            self.outcome.submission.update(snapshot)
        return result

    def sign(self, correction):
        if self.ledger is None:
            self.ledger = CellLedger(secret=self.ledger_secret)
        return self.ledger.sign(correction)


CellForm = InspectionForm
GridForm = InspectionForm


def decode_with_trace(submission, dict_char='.', list_char='-',
                      memory_limit=None):
    """Decode and return ``(nested_structure, CellTrace)``."""
    trace = CellTrace(
        dict_char=dict_char, list_char=list_char,
        memory_limit=memory_limit)
    nested = trace.decode(submission)
    return nested, trace


traced_decode = decode_with_trace


def translate_error_tree(errors, trace, **kwargs):
    """Translate an Invalid/tree through an existing :class:`CellTrace`."""
    return trace.translate_errors(errors, **kwargs)


def render_with_cells(form_html, submission=None, errors=None, schema=None,
                      dict_char='.', list_char='-', trace=None,
                      memory_limit=None, **render_kwargs):
    """One-call traced validation + original-name error rendering.

    Returns the rendered HTML string.  When ``schema`` is supplied and
    ``errors`` is not, the submission is validated and any
    :class:`Invalid` is translated to original cell names before rendering.
    """
    if trace is None:
        trace = CellTrace(
            dict_char=dict_char, list_char=list_char,
            memory_limit=memory_limit)
        if submission is not None:
            trace.decode(submission)
    if schema is not None and errors is None:
        nested = trace.nested
        if nested is None and submission is not None:
            nested = variable_decode(
                submission, dict_char=dict_char, list_char=list_char)
        try:
            schema.to_python(nested)
        except Invalid as exc:
            errors = exc
    if errors is not None:
        translated = trace.translate_errors(errors, template=form_html)
        template_errors = trace.errors_for_template(translated, form_html)
    else:
        template_errors = {}
    if submission is not None:
        defaults = trace.defaults_for_template(submission, form_html)
    else:
        defaults = {}
    render_kwargs.setdefault('force_defaults', True)
    return htmlfill.render(
        form_html, defaults=defaults, errors=template_errors,
        **render_kwargs)


# ---------------------------------------------------------------------------
# Compatibility aliases for the physical-cell tracing API.
# The canonical names are the ones above; these alternate spellings keep the
# feature reachable under the vocabulary used by different callers.
# ---------------------------------------------------------------------------

CellMap = CellTrace
GridTrace = CellTrace
PositionMap = CellTrace
CellPositionMap = CellTrace
CellTracker = CellTrace
PositionTracker = CellTrace
GridMap = CellTrace
CellPositionTrace = CellTrace
PositionResolver = CellTrace

CellRegistry = CellLedger
GridLedger = CellLedger
CellVersionRegistry = CellLedger
VersionedCellLedger = CellLedger

CellGridForm = InspectionForm

trace_decode = decode_with_trace
cell_decode = decode_with_trace
decode_cells = decode_with_trace
reposition_error_tree = translate_error_tree

__all__.extend([
    'CellMap', 'GridTrace', 'PositionMap', 'CellPositionMap',
    'CellTracker', 'PositionTracker', 'GridMap', 'CellPositionTrace',
    'PositionResolver', 'CellRegistry', 'GridLedger',
    'CellVersionRegistry', 'VersionedCellLedger', 'CellGridForm',
    'trace_decode', 'cell_decode', 'decode_cells',
    'reposition_error_tree',
])
