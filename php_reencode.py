# -*- coding: utf-8 -*-
r"""
    php_reencode
    ~~~~~~~~~~~~

    Auditable re-encapsulation of legacy PHP serialized inventories.

    The tooling in this module never executes PHP, object methods or user
    code.  It only walks value trees produced by :mod:`phpserialize` (basic
    values, nested arrays and plain ``phpobject`` data objects) and writes
    them back through the ordinary :func:`phpserialize.dumps` entry point.
    The produced blob is a normal PHP value that this machine can read again
    with ``loads(..., decode_strings=False)``.

    Text slots designated by the intake manifest are decoded from their real
    source encoding and re-emitted as UTF-8.  Binary slots keep their exact
    original bytes, and numeric values keep their original type.  Every slot
    gets a report entry recording its original position, the encoding that
    actually decoded it, any granted alias and how index references point.

    Two distinct byte keys inside one parent array may normalize to the same
    real PHP key.  The intake desk resolves this by granting an alias to a
    specific original key, or by pinning a key to its original bytes.  A
    duplicate literal produced without an explicit merge alias is reported as
    a conflict; unrelated records in the queue are still processed.
"""
from collections import OrderedDict

import phpserialize


class ReencodeError(Exception):
    """Base class for every failure raised by this module."""


class EncodingError(ReencodeError):
    """A text slot could not be decoded with any allowed encoding."""


class SignedFixMismatch(ReencodeError):
    """A previously signed correction does not match the decoded text."""


class KeyConflictError(ReencodeError):
    """Two keys resolved to the same output literal without a merge alias."""


class BindingError(ReencodeError):
    """An index binding is invalid or contradicts another decision."""


def key_loc(container_path, raw_key):
    """Location of an array/object key on the input blob."""
    return ('key', tuple(container_path), raw_key)


def value_loc(container_path, member_key):
    """Location of an array/object member value on the input blob."""
    return ('value', tuple(container_path), member_key)


def name_loc(container_path):
    """Location of a PHP object class name on the input blob."""
    return ('name', tuple(container_path))


class Manifest(object):
    """Intake instructions for one source document.

    Parameters
    ----------
    default_encodings:
        encodings tried in order for text slots without an explicit rule,
        first successful decode wins.
    text_slots:
        ``{(container_path, member_key): (encoding, ...)}`` designates value
        slots as text and constrains their allowed encodings.
    binary_slots:
        ``{(container_path, member_key)}`` value slots whose bytes must be
        preserved verbatim, even when the bytes happen to be valid text.
    key_encodings:
        ``{(container_path, raw_key): (encoding, ...)}`` allowed encodings
        for text array/object keys.
    binary_keys:
        ``{(container_path, raw_key)}`` keys kept as raw bytes.
    pinned_keys:
        ``{(container_path, raw_key)}`` signed-off text keys frozen on their
        original byte literal.  The text identity is still decoded, but the
        finished literal keeps the original bytes and the key cannot be
        redirected by a binding.
    fixed_values:
        ``{(container_path, member_key): expected_text}`` signed corrections
        for text values; decoded text must equal this, or it replaces
        undecodable garble authoritatively.
    fixed_keys:
        ``{(container_path, raw_key): expected_text}`` signed assertions on
        the decoded text of a key.
    aliases:
        ``{(container_path, raw_key): alias_text}`` approval to emit this
        original key under the given alias literal in the finished blob.
    bindings:
        ``{source_location: key_location}`` text indices that must follow the
        final literal of the referenced original key.  Build locations with
        :func:`key_loc` and :func:`value_loc`.
    name_encoding:
        encoding of PHP object class names.
    """

    def __init__(self, default_encodings=('utf-8', 'latin-1'),
                 text_slots=None, binary_slots=None, key_encodings=None,
                 binary_keys=None, pinned_keys=None, fixed_values=None,
                 fixed_keys=None, aliases=None, bindings=None,
                 name_encoding='utf-8'):
        self.default_encodings = tuple(default_encodings)
        self.text_slots = dict(text_slots or {})
        self.binary_slots = set(binary_slots or ())
        self.key_encodings = dict(key_encodings or {})
        self.binary_keys = set(binary_keys or ())
        self.pinned_keys = set(pinned_keys or ())
        self.fixed_values = dict(fixed_values or {})
        self.fixed_keys = dict(fixed_keys or {})
        self.aliases = dict(aliases or {})
        self.bindings = dict(bindings or {})
        self.name_encoding = name_encoding

    def value_rule(self, path, key):
        """Return ``('text', encodings)`` or ``('binary', None)``."""
        identity = (tuple(path), key)
        if identity in self.binary_slots:
            return 'binary', None
        if identity in self.text_slots:
            return 'text', tuple(self.text_slots[identity])
        return 'text', self.default_encodings

    def key_rule(self, path, raw_key):
        """Return ``('text', encodings)`` or ``('binary', None)``."""
        identity = (tuple(path), raw_key)
        if identity in self.binary_keys:
            return 'binary', None
        if identity in self.key_encodings:
            return 'text', tuple(self.key_encodings[identity])
        return 'text', self.default_encodings


class SlotReport(object):
    """Audit record for one original slot (key, value or object name)."""

    __slots__ = ('phase', 'path', 'position', 'kind', 'raw', 'encoding',
                 'decoded', 'output', 'alias', 'pinned', 'fixed',
                 'outgoing', 'incoming')

    def __init__(self, phase, path, position, kind, raw=None, encoding=None,
                 decoded=None, output=None, alias=None, pinned=False,
                 fixed=None):
        self.phase = phase
        self.path = tuple(path)
        self.position = position
        self.kind = kind
        self.raw = raw
        self.encoding = encoding
        self.decoded = decoded
        self.output = output
        self.alias = alias
        self.pinned = pinned
        self.fixed = fixed
        self.outgoing = []
        self.incoming = []

    @property
    def location(self):
        if self.phase == 'key':
            return key_loc(self.path, self.raw)
        if self.phase == 'name':
            return name_loc(self.path)
        return value_loc(self.path, self.raw)

    def as_dict(self):
        return {
            'phase': self.phase,
            'path': self.path,
            'position': self.position,
            'kind': self.kind,
            'raw': self.raw,
            'encoding': self.encoding,
            'decoded': self.decoded,
            'output': self.output,
            'alias': self.alias,
            'pinned': self.pinned,
            'fixed': self.fixed,
            'outgoing': list(self.outgoing),
            'incoming': list(self.incoming),
        }

    def __repr__(self):
        return '<SlotReport %s %r pos=%r kind=%s enc=%r>' % (
            self.phase, self.path, self.position, self.kind, self.encoding)


def _decode_text(raw, encodings, location):
    last_error = None
    for encoding in encodings:
        try:
            return raw.decode(encoding), encoding
        except UnicodeDecodeError as exc:
            last_error = exc
    raise EncodingError('no allowed encoding decodes %r at %r (%s)'
                        % (raw, location, last_error))


def _try_decode(raw, encodings):
    """Best-effort decode used only for semantic identity comparisons."""
    for encoding in encodings:
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return None


def _literal_bytes(literal):
    if isinstance(literal, str):
        return literal.encode('utf-8')
    return literal


class ReencodeRecord(object):
    """One source document, its transformation result and audit trail."""

    def __init__(self, record_id, raw, manifest):
        self.record_id = record_id
        self.raw = raw
        self.manifest = manifest
        self.tree = None
        self.output_tree = None
        self.output = None
        self.status = 'pending'
        self.error = None
        self.slots = []
        self._key_registry = {}
        self._slot_index = {}

    # -- inspection -----------------------------------------------------

    def slot(self, location):
        """Return the report for an exact slot location."""
        return self._slot_index[location]

    def key_slot(self, container_path, raw_key):
        return self._slot_index[key_loc(container_path, raw_key)]

    def value_slot(self, container_path, member_key):
        return self._slot_index[value_loc(container_path, member_key)]

    def key_final(self, container_path, raw_key):
        """Final literal (``str`` text or ``bytes`` binary) of a key."""
        return self._key_registry[(tuple(container_path), raw_key)]['literal']

    def targets_of(self, location):
        """Outgoing index references from one slot."""
        return list(self._slot_index[location].outgoing)

    def sources_to(self, location):
        """Slots whose index reference lands on this slot."""
        return list(self._slot_index[location].incoming)

    def report(self):
        """Serializable audit report."""
        return {
            'record_id': self.record_id,
            'status': self.status,
            'error': None if self.error is None else repr(self.error),
            'slots': [slot.as_dict() for slot in self.slots],
        }

    # -- pipeline -------------------------------------------------------

    def run(self):
        try:
            self.tree = phpserialize.loads(
                self.raw, decode_strings=False,
                object_hook=phpserialize.phpobject,
                array_hook=OrderedDict)
            self._resolve_keys(self.tree, ())
            self._resolve_bindings()
            self._check_container_collisions()
            self._finalize_key_outputs()
            self.output_tree = self._transform(self.tree, ())
            self.output = phpserialize.dumps(self.output_tree)
            verify_serialized_lengths(self.output)
            self._verify_roundtrip()
        except ReencodeError as exc:
            self.status = 'conflict' if isinstance(exc, KeyConflictError) \
                else 'error'
            self.error = exc
        else:
            self.status = 'ok'
        return self

    # -- phase A: decode every key and propose its literal --------------

    def _resolve_keys(self, node, path):
        if isinstance(node, phpserialize.phpobject):
            node = node.__php_vars__
        if not isinstance(node, dict):
            return
        for position, (raw_key, value) in enumerate(node.items()):
            if isinstance(raw_key, int):
                self._key_registry[(path, raw_key)] = {
                    'literal': raw_key, 'report': None,
                    'origin': (path, raw_key)}
            else:
                report = self._decode_key(path, raw_key, position)
                self.slots.append(report)
                self._slot_index[report.location] = report
                self._key_registry[(path, raw_key)] = {
                    'literal': self._propose_literal(path, raw_key, report),
                    'report': report, 'origin': (path, raw_key)}
            if isinstance(value, (dict, phpserialize.phpobject)):
                self._resolve_keys(value, path + (raw_key,))

    def _decode_key(self, path, raw_key, position):
        identity = (tuple(path), raw_key)
        pinned = identity in self.manifest.pinned_keys
        kind, encodings = self.manifest.key_rule(path, raw_key)
        fixed = self.manifest.fixed_keys.get(identity)
        report = SlotReport('key', path, position, kind, raw=raw_key,
                            pinned=pinned, fixed=fixed)
        if kind == 'binary':
            report.output = raw_key
            return report
        decoded, encoding = _decode_text(
            raw_key, encodings, key_loc(path, raw_key))
        report.encoding = encoding
        report.decoded = decoded
        if fixed is not None and decoded != fixed:
            raise SignedFixMismatch(
                'signed key fix at %r expects %r but %r decodes to %r'
                % (key_loc(path, raw_key), fixed, raw_key, decoded))
        return report

    def _propose_literal(self, path, raw_key, report):
        identity = (tuple(path), raw_key)
        if report.kind == 'binary':
            return raw_key
        if report.pinned:
            # signed freeze: the text identity is known but the finished
            # literal must stay on its original bytes
            return raw_key
        if identity in self.manifest.aliases:
            alias = self.manifest.aliases[identity]
            if not isinstance(alias, str):
                raise BindingError('alias for %r must be text' % (identity,))
            report.alias = alias
            return alias
        return report.decoded

    # -- phase B: bindings redirect indices before the tree is built ----

    def _resolve_bindings(self):
        for source, target in self.manifest.bindings.items():
            if target[0] != 'key':
                raise BindingError(
                    'binding target %r must be a key location' % (target,))
            target_entry = self._key_registry.get((target[1], target[2]))
            if target_entry is None:
                raise BindingError(
                    'binding target %r does not exist' % (target,))
            if target_entry['report'] is None:
                raise BindingError(
                    'binding target %r is an integer key, not a text index'
                    % (target,))
            if source[0] == 'value':
                self._assert_value_exists(source)
                continue
            self._bind_key_source(source, target_entry)

    def _assert_value_exists(self, location):
        path, member_key = location[1], location[2]
        node = self.tree
        for element in path:
            if isinstance(node, phpserialize.phpobject):
                node = node.__php_vars__
            node = node[element]
        if isinstance(node, phpserialize.phpobject):
            node = node.__php_vars__
        if not isinstance(node, dict) or member_key not in node:
            raise BindingError(
                'binding source %r does not exist' % (location,))

    def _bind_key_source(self, source, target_entry):
        source_report = self._slot_index.get(source)
        if source_report is None:
            raise BindingError(
                'binding source %r does not exist' % (source,))
        if source_report.pinned:
            raise BindingError(
                'pinned slot %r cannot be redirected by a binding'
                % (source,))
        self._check_binding_semantics(source_report, target_entry,
                                      source, self._target_loc(target_entry))
        self._rebind_key(source, target_entry)
        source_report.outgoing.append(self._target_loc(target_entry))
        target_entry['report'].incoming.append(source)

    def _target_loc(self, target_entry):
        path, raw_key = target_entry['origin']
        return key_loc(path, raw_key)

    def _rebind_key(self, source, target_entry):
        source_path, source_raw = source[1], source[2]
        entry = self._key_registry[(source_path, source_raw)]
        report = entry['report']
        target_literal = target_entry['literal']
        if entry['literal'] == target_literal:
            return
        if isinstance(target_literal, str) and report.decoded is None:
            raise BindingError('binary key %r cannot follow text alias %r'
                               % (source, target_literal))
        entry['literal'] = target_literal
        if isinstance(target_literal, str):
            report.alias = target_literal

    def _key_semantic_text(self, entry):
        report = entry['report']
        if report is None:
            return None
        if report.decoded is not None:
            return report.decoded
        fixed = self.manifest.fixed_keys.get(
            (tuple(report.path), report.raw))
        if fixed is not None:
            return fixed
        if report.kind == 'binary':
            return None
        return _try_decode(report.raw, self.manifest.default_encodings)

    def _source_semantic_text(self, report):
        if report.decoded is not None:
            return report.decoded
        if report.fixed is not None:
            return report.fixed
        if report.kind == 'binary':
            return None
        if report.raw is not None and isinstance(report.raw, bytes):
            return _try_decode(report.raw, self.manifest.default_encodings)
        return None

    def _check_binding_semantics(self, source_report, target_entry,
                                 source, target):
        target_literal = target_entry['literal']
        source_text = self._source_semantic_text(source_report)
        target_text = self._key_semantic_text(target_entry)
        if source_text is not None and target_text is not None:
            if source_text != target_text:
                raise BindingError(
                    'binding %r -> %r links different text: %r != %r'
                    % (source, target, source_text, target_text))
            return
        source_bytes = source_report.raw
        if source_text is not None:
            source_bytes = source_text.encode('utf-8')
        if source_bytes != _literal_bytes(target_literal):
            raise BindingError(
                'binding %r -> %r crosses opaque bytes: %r != %r'
                % (source, target, source_bytes,
                   _literal_bytes(target_literal)))

    def _check_container_collisions(self):
        containers = {}
        for (path, raw_key), entry in self._key_registry.items():
            containers.setdefault(path, []).append(entry)
        for path, entries in containers.items():
            seen = {}
            for entry in entries:
                literal = entry['literal']
                if literal in seen:
                    self._raise_or_mark_collision(seen[literal], entry, path)
                seen[literal] = entry

    def _raise_or_mark_collision(self, first, second, path):
        literal = second['literal']
        first_alias = self.manifest.aliases.get(first['origin'])
        second_alias = self.manifest.aliases.get(second['origin'])
        explicit_merge = (
            (second_alias is not None
             and _literal_bytes(second_alias) == _literal_bytes(literal))
            or (first_alias is not None
                and _literal_bytes(first_alias) == _literal_bytes(literal))
            or self._binding_merges(first, second)
        )
        if not explicit_merge:
            raise KeyConflictError(
                'keys %r and %r in container %r both resolve to %r without '
                'an explicit merge alias'
                % (first['origin'][1], second['origin'][1], path, literal))
        if second['report'] is not None:
            second['report'].kind = 'merged-key'

    def _binding_merges(self, first, second):
        first_loc = key_loc(*first['origin'])
        second_loc = key_loc(*second['origin'])
        return self.manifest.bindings.get(first_loc) == second_loc or \
            self.manifest.bindings.get(second_loc) == first_loc

    def _finalize_key_outputs(self):
        for entry in self._key_registry.values():
            report = entry['report']
            if report is None:
                continue
            report.output = _literal_bytes(entry['literal'])

    # -- phase C: build the output tree ---------------------------------

    def _transform(self, node, path):
        if node is None or isinstance(node, (bool, int, float)):
            return node
        if isinstance(node, bytes):
            return self._transform_bytes_value(node, (), None, 0)[1]
        if isinstance(node, phpserialize.phpobject):
            return self._transform_object(node, path)
        if isinstance(node, dict):
            return self._transform_array(node, path)
        raise ReencodeError('unsupported value type %r at %r'
                            % (type(node), path))

    def _transform_object(self, node, path):
        name = node.__name__
        if isinstance(name, bytes):
            decoded, encoding = _decode_text(
                name, (self.manifest.name_encoding,), name_loc(path))
            report = SlotReport('name', path, -1, 'text', raw=name,
                                encoding=encoding, decoded=decoded,
                                output=decoded.encode('utf-8'))
            self.slots.append(report)
            self._slot_index[report.location] = report
            name = decoded
        members = OrderedDict()
        for position, (raw_key, value) in enumerate(node.__php_vars__.items()):
            literal = self._key_registry[(path, raw_key)]['literal']
            members[literal] = self._transform_value(
                value, path, raw_key, position)
        return phpserialize.phpobject(name, members)

    def _transform_array(self, node, path):
        result = OrderedDict()
        for position, (raw_key, value) in enumerate(node.items()):
            literal = self._key_registry[(path, raw_key)]['literal']
            result[literal] = self._transform_value(
                value, path, raw_key, position)
        return result

    def _transform_value(self, value, path, raw_key, position):
        location = value_loc(path, raw_key)
        if location in self.manifest.bindings and not isinstance(value, bytes):
            raise BindingError(
                'binding source %r is not a text slot' % (location,))
        if isinstance(value, (dict, phpserialize.phpobject)):
            return self._transform(value, path + (raw_key,))
        if value is None or isinstance(value, (bool, int, float)):
            kind = {bool: 'bool', int: 'int', float: 'float',
                    type(None): 'null'}[type(value)]
            report = SlotReport('value', path, position, kind, raw=value,
                                output=value)
            self.slots.append(report)
            self._slot_index[value_loc(path, raw_key)] = report
            return value
        if isinstance(value, bytes):
            report, transformed = self._transform_bytes_value(
                value, path, raw_key, position)
            return transformed
        raise ReencodeError('unsupported value type %r at %r'
                            % (type(value), path + (raw_key,)))

    def _transform_bytes_value(self, value, path, raw_key, position):
        location = value_loc(path, raw_key)
        kind, encodings = self.manifest.value_rule(path, raw_key)
        fixed = self.manifest.fixed_values.get((tuple(path), raw_key))
        report = SlotReport('value', path, position, kind, raw=value,
                            fixed=fixed)
        self.slots.append(report)
        self._slot_index[location] = report

        if location in self.manifest.bindings:
            target = self.manifest.bindings[location]
            target_entry = self._key_registry[(target[1], target[2])]
            if report.pinned or kind == 'binary':
                raise BindingError(
                    'binary or pinned slot %r cannot be redirected by a '
                    'binding' % (location,))
            self._check_binding_semantics(
                report, target_entry, location, target)
            bound_bytes = _literal_bytes(target_entry['literal'])
            report.encoding = _matching_encoding(
                value, encodings, self.manifest.default_encodings)
            report.decoded = self._source_semantic_text(report)
            report.output = bound_bytes
            report.kind = 'bound-index'
            report.outgoing.append(target)
            target_entry['report'].incoming.append(location)
            return report, bound_bytes

        if kind == 'binary':
            report.output = value
            return report, value

        decoded, encoding = self._decode_with_fix(
            value, encodings, fixed, location)
        report.encoding = encoding
        report.decoded = decoded
        report.output = decoded.encode('utf-8')
        return report, decoded

    def _decode_with_fix(self, raw, encodings, fixed, location):
        try:
            decoded, encoding = _decode_text(raw, encodings, location)
        except EncodingError:
            if fixed is None:
                raise
            return fixed, None
        if fixed is not None and decoded != fixed:
            raise SignedFixMismatch(
                'signed value fix at %r expects %r but got %r'
                % (location, fixed, decoded))
        return decoded, encoding

    # -- verification ----------------------------------------------------

    def _verify_roundtrip(self):
        reloaded = phpserialize.loads(
            self.output, decode_strings=False,
            object_hook=phpserialize.phpobject, array_hook=OrderedDict)
        _assert_trees_match(self.output_tree, reloaded)


def _matching_encoding(raw, encodings, default_encodings):
    for encoding in tuple(encodings) + tuple(default_encodings):
        try:
            raw.decode(encoding)
        except UnicodeDecodeError:
            continue
        return encoding
    return None


def _assert_trees_match(expected, actual):
    if isinstance(expected, phpserialize.phpobject):
        if not isinstance(actual, phpserialize.phpobject):
            raise ReencodeError('roundtrip lost an object')
        if _expected_bytes(expected.__name__) != actual.__name__:
            raise ReencodeError('object name changed on roundtrip')
        if len(expected.__php_vars__) != len(actual.__php_vars__):
            raise ReencodeError('object member count changed on roundtrip')
        for key, value in expected.__php_vars__.items():
            actual_key = _expected_bytes(key)
            if actual_key not in actual.__php_vars__:
                raise ReencodeError(
                    'missing output object key %r on roundtrip' % actual_key)
            _assert_trees_match(value, actual.__php_vars__[actual_key])
        return
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            raise ReencodeError('roundtrip lost an array')
        if len(expected) != len(actual):
            raise ReencodeError('array size changed on roundtrip')
        for key, value in expected.items():
            actual_key = _expected_bytes(key)
            if actual_key not in actual:
                raise ReencodeError(
                    'missing output key %r on roundtrip' % actual_key)
            _assert_trees_match(value, actual[actual_key])
        return
    if isinstance(expected, str):
        if expected.encode('utf-8') != actual:
            raise ReencodeError('text bytes changed on roundtrip')
        return
    if type(expected) is not type(actual):
        raise ReencodeError('type changed on roundtrip: %r != %r'
                            % (type(expected), type(actual)))
    if expected != actual:
        raise ReencodeError('value changed on roundtrip: %r != %r'
                            % (expected, actual))


def _expected_bytes(literal):
    return literal.encode('utf-8') if isinstance(literal, str) else literal


def verify_serialized_lengths(blob):
    """Audit every ``s:<n>:"...";`` length against the bytes written.

    The length prefix of a re-encoded long string must count the final UTF-8
    bytes, otherwise the next slot starts at the wrong offset.  Raises
    :class:`ValueError` on the first mismatch and returns the list of
    ``(offset, declared_length)`` pairs otherwise.
    """
    seen = []
    position = 0

    def read_until(delim):
        nonlocal position
        end = blob.index(delim, position)
        chunk = blob[position:end]
        position = end + 1
        return chunk

    def expect(position, token):
        if blob[position:position + len(token)] != token:
            raise ValueError(
                'expected %r at offset %d' % (token, position))
        return position + len(token)

    def scan_one():
        nonlocal position
        opcode = blob[position:position + 1]
        position += 1
        if opcode == b'N':
            position = expect(position, b';')
        elif opcode in (b'i', b'd', b'b'):
            position += 1
            read_until(b';')
        elif opcode == b's':
            offset = position
            position += 1
            length = int(read_until(b':'))
            position = expect(position, b'"')
            payload = blob[position:position + length]
            if len(payload) != length:
                raise ValueError(
                    'string at offset %d declares %d bytes but only %d '
                    'remain' % (offset, length, len(payload)))
            position += length
            position = expect(position, b'"')
            position = expect(position, b';')
            seen.append((offset, length))
        elif opcode == b'a':
            position += 1
            count = int(read_until(b':')) * 2
            position = expect(position, b'{')
            for _ in range(count):
                scan_one()
            position = expect(position, b'}')
        elif opcode == b'O':
            position += 1
            name_length = int(read_until(b':'))
            position = expect(position, b'"')
            position += name_length
            position = expect(position, b'":')
            count = int(read_until(b':')) * 2
            position = expect(position, b'{')
            for _ in range(count):
                scan_one()
            position = expect(position, b'}')
        else:
            raise ValueError('unexpected opcode %r at %d'
                             % (opcode, position - 1))

    scan_one()
    if position != len(blob):
        raise ValueError('trailing bytes after serialized value')
    return seen


class ReencodeQueue(object):
    """Processes source documents one record at a time.

    A conflict or error in one record is captured on that record instead of
    tearing down the queue, so independent objects keep their results.
    """

    def __init__(self):
        self.records = []
        self._by_id = {}

    def add(self, record_id, raw, manifest):
        if record_id in self._by_id:
            raise ValueError('duplicate record id %r' % record_id)
        record = ReencodeRecord(record_id, raw, manifest).run()
        self.records.append(record)
        self._by_id[record_id] = record
        return record

    def get(self, record_id):
        return self._by_id[record_id]

    @property
    def conflicts(self):
        return [r for r in self.records if r.status == 'conflict']

    @property
    def errors(self):
        return [r for r in self.records if r.status == 'error']

    def outputs(self):
        return OrderedDict(
            (r.record_id, r.output) for r in self.records if r.status == 'ok')

    def summary(self):
        return OrderedDict((
            ('total', len(self.records)),
            ('ok', sum(1 for r in self.records if r.status == 'ok')),
            ('conflict', len(self.conflicts)),
            ('error', len(self.errors)),
        ))

    def report(self):
        return [record.report() for record in self.records]


def reencode(raw, manifest):
    """Convenience wrapper: re-encapsulate one blob, return bytes + record."""
    record = ReencodeRecord(None, raw, manifest).run()
    if record.status != 'ok':
        raise record.error
    return record.output, record
