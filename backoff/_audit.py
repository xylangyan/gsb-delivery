# coding:utf-8
"""Optional audit records for :func:`backoff.on_predicate`.

Regular event handlers receive the same mutable details mapping as before.
The audit trail is a separate set of snapshots taken when the target returns,
when each handler is entered and left, and when the call finally ends.
"""

import copy
import itertools
import threading


_MISSING = object()


# ---------------------------------------------------------------------------
# Snapshot values
# ---------------------------------------------------------------------------


class Origin(object):
    """The logical identity of a JSON container seen by the audit trail."""

    __slots__ = ("serial",)

    def __init__(self, serial):
        self.serial = serial

    def __repr__(self):
        return "<origin %s>" % (self.serial,)


class _Node(object):
    __slots__ = ()


class _ListSnapshot(_Node):
    __slots__ = ("origin", "items", "source")

    def __init__(self, origin, source=None):
        self.origin = origin
        self.items = []
        self.source = source

    def __getitem__(self, index):
        return self.items[index]

    def __len__(self):
        return len(self.items)


class _MapSnapshot(_Node):
    __slots__ = ("origin", "items", "source")

    def __init__(self, origin, source=None):
        self.origin = origin
        self.items = {}
        self.source = source

    def __getitem__(self, key):
        return self.items[key]

    def __contains__(self, key):
        return key in self.items

    def __iter__(self):
        return iter(self.items)

    def __len__(self):
        return len(self.items)


class _ScalarSnapshot(_Node):
    __slots__ = ("origin", "value")

    def __init__(self, value, strict=True):
        self.origin = None
        self.value = _json_scalar(value, strict)


_PLAIN_SCALARS = (str, int, float, bool, type(None))


def _json_scalar(value, strict=True):
    if isinstance(value, _PLAIN_SCALARS):
        return value
    if isinstance(value, tuple):
        return tuple(_json_scalar(item, strict) for item in value)
    if not strict:
        return repr(value)
    raise TypeError(
        "audit values must be plain JSON data; got %r" % type(value).__name__
    )


def _clone(value):
    try:
        return copy.deepcopy(value)
    except Exception:
        return value


class _SnapshotBuilder(object):
    def __init__(self, audit, strict=True):
        self._audit = audit
        self._seen = {}
        self._visiting = set()
        self._strict = strict

    def _origin(self, value):
        if self._audit is None:
            return None
        return self._audit._origin(value)

    def build(self, value):
        if isinstance(value, list):
            key = id(value)
            existing = self._seen.get(key)
            if existing is not None and existing.source is value:
                if key in self._visiting:
                    raise TypeError(
                        "audit values must be acyclic plain JSON data"
                    )
                return existing
            node = _ListSnapshot(self._origin(value), value)
            self._seen[key] = node
            self._visiting.add(key)
            try:
                for item in value:
                    node.items.append(self.build(item))
            finally:
                self._visiting.discard(key)
            return node

        if isinstance(value, dict):
            key = id(value)
            existing = self._seen.get(key)
            if existing is not None and existing.source is value:
                if key in self._visiting:
                    raise TypeError(
                        "audit values must be acyclic plain JSON data"
                    )
                return existing
            node = _MapSnapshot(self._origin(value), value)
            self._seen[key] = node
            self._visiting.add(key)
            try:
                for key_, item in value.items():
                    if not isinstance(key_, str):
                        raise TypeError(
                            "audit mappings must use string keys; got %r"
                            % type(key_).__name__
                        )
                    node.items[key_] = self.build(item)
            finally:
                self._visiting.discard(key)
            return node

        return _ScalarSnapshot(_clone(value), self._strict)


def _materialise(node, memo=None):
    if memo is None:
        memo = {}
    if isinstance(node, _ListSnapshot):
        key = id(node)
        if key in memo:
            return memo[key]
        result = []
        memo[key] = result
        result.extend(_materialise(item, memo) for item in node.items)
        return result
    if isinstance(node, _MapSnapshot):
        key = id(node)
        if key in memo:
            return memo[key]
        result = {}
        memo[key] = result
        for key_, item in node.items.items():
            result[key_] = _materialise(item, memo)
        return result
    return _clone(node.value)


def _resolve(node, path):
    for part in _path_parts(path):
        index = _list_index(part) if isinstance(node, _ListSnapshot) else None
        if index is not None:
            node = node.items[index]
        elif isinstance(node, _MapSnapshot) and part in node.items:
            node = node.items[part]
        else:
            raise KeyError("path segment %r not present in observation" % (part,))
    return node


def _path_parts(path):
    if path is None:
        return ()
    if isinstance(path, PathRef):
        return path.path
    if isinstance(path, str):
        if "/" in path:
            return tuple(path.split("/"))
        if "." in path:
            return tuple(path.split("."))
        return (path,)
    if isinstance(path, int):
        return (path,)
    return tuple(path)


def _path_key(path):
    return tuple(_path_parts(path))


def _list_index(part):
    if isinstance(part, int):
        return part
    if isinstance(part, str):
        try:
            return int(part)
        except ValueError:
            return None
    return None


def _termination_root(record, boundary=_MISSING):
    root = _MapSnapshot(None)
    root.items["outcome"] = _ScalarSnapshot(record.outcome)
    root.items["reason"] = _ScalarSnapshot(record.reason)
    root.items["stopped_at"] = _ScalarSnapshot(record.stopped_at)
    root.items["tries"] = _ScalarSnapshot(record.tries)
    if record.result is not None:
        root.items["value"] = record.result._root
    if boundary is not _MISSING:
        builder = _SnapshotBuilder(record._audit, strict=False)
        root.items["boundary"] = builder.build(boundary)
    return root


class Observation(object):
    """An immutable snapshot of a JSON value at one audit boundary."""

    __slots__ = ("_root", "kind", "label", "_audit")

    def __init__(self, root, kind, label, audit):
        self._root = root
        self.kind = kind
        self.label = label
        self._audit = audit

    @property
    def value(self):
        """A fresh plain-JSON copy of the value at this boundary."""
        return _materialise(self._root)

    @property
    def snapshot(self):
        return self.value

    @property
    def data(self):
        return self.value

    def reopen(self, path=None):
        """Return a fresh, independently mutable replay of this boundary."""
        return _materialise(_resolve(self._root, path))

    def node(self, path=None):
        return _resolve(self._root, path)

    def has(self, path=None):
        try:
            _resolve(self._root, path)
        except (KeyError, IndexError, TypeError):
            return False
        return True

    def shares(self, path_a, path_b):
        """Whether two paths came from the same original object."""
        return _resolve(self._root, path_a) is _resolve(self._root, path_b)

    def origin(self, path=None):
        return _resolve(self._root, path).origin

    def handoff(self, allow=None, deny=None, name=None, paths=None):
        if paths is not None:
            if allow is not None:
                raise TypeError("allow and paths cannot both be supplied")
            allow = paths
        return Handover.build(self, allow=allow, deny=deny, name=name)

    handover = handoff
    copy = handoff
    projection = handoff

    def grant(self, allow=None, deny=None, name=None, paths=None):
        return self.handoff(allow=allow, deny=deny, name=name, paths=paths)

    def __getitem__(self, path):
        return self.reopen(path)

    def get(self, path=None, default=None):
        try:
            return self.reopen(path)
        except (KeyError, IndexError, TypeError):
            return default

    def as_dict(self):
        return {
            "kind": self.kind,
            "label": self.label,
            "value": _jsonify(self.value),
        }

    def __repr__(self):
        return "<Observation %s %r>" % (self.kind, self.value)


class HandlerEvent(object):
    """One actual invocation of one event handler."""

    __slots__ = (
        "kind", "handler", "handler_name", "index",
        "entry", "exit", "status", "error", "_audit",
    )

    def __init__(self, kind, handler, index, entry, audit):
        self.kind = kind
        self.handler = handler
        self.handler_name = _callable_name(handler)
        self.index = index
        self.entry = entry
        self.exit = None
        self.status = None
        self.error = None
        self._audit = audit

    @property
    def details(self):
        return self.entry.value

    @property
    def entered(self):
        return self.entry

    @property
    def exited(self):
        return self.exit

    @property
    def finished(self):
        return self.exit

    @property
    def has_value(self):
        return "value" in self.entry.node()

    @property
    def fields_visible(self):
        return self.entry.node().items

    @property
    def received(self):
        return self.entry.value

    @property
    def visible(self):
        return self.entry.value

    def value(self, key="value"):
        if not "value" in self.entry.node():
            return _MISSING
        return self.entry.reopen((key,))

    def value_at_exit(self, key="value"):
        if self.exit is None or not "value" in self.exit.node():
            return _MISSING
        return self.exit.reopen((key,))

    def field(self, key):
        return self.value(key)

    def __getitem__(self, key):
        return self.value(key)

    def fields(self):
        return list(self.entry.node().items)

    def as_dict(self):
        result = {
            "event": self.kind,
            "handler": self.handler_name,
            "index": self.index,
            "status": self.status,
            "details": _jsonify(self.entry.value),
        }
        if self.exit is not None:
            result["exit"] = _jsonify(self.exit.value)
        if self.error is not None:
            result["error"] = _jsonify_error(self.error)
        return result

    def __repr__(self):
        return "<HandlerEvent %s[%d] %s>" % (self.kind, self.index, self.status)


class CallRecord(object):
    """The audit receipt for one native call of a decorated predicate."""

    _counter = itertools.count(1)
    _counter_lock = threading.Lock()

    __slots__ = (
        "record_id", "target", "args", "kwargs", "attempts", "handlers",
        "outcome", "reason", "result", "termination", "error", "stopped_at",
        "_audit", "_finished",
    )

    def __init__(self, target, args, kwargs, audit):
        with self._counter_lock:
            self.record_id = next(self._counter)
        self.target = target
        self.args = args
        self.kwargs = kwargs
        self.attempts = []
        self.handlers = []
        self.outcome = None
        self.reason = None
        self.result = None
        self.termination = None
        self.error = None
        self.stopped_at = None
        self._audit = audit
        self._finished = False

    @property
    def tries(self):
        return len(self.attempts)

    @property
    def returns(self):
        return self.attempts

    @property
    def returned(self):
        return self.result

    @property
    def final(self):
        return self.result

    @property
    def handed_back(self):
        return self.returned_value

    @property
    def status(self):
        return self.outcome

    @property
    def events(self):
        return self.handlers

    @property
    def returned_value(self):
        return None if self.result is None else self.result.value

    @property
    def final_value(self):
        return self.returned_value

    def observe_return(self, value):
        builder = _SnapshotBuilder(self._audit)
        label = "attempt-%d" % (len(self.attempts) + 1)
        self.attempts.append(
            Observation(builder.build(value), "target", label, self._audit)
        )

    def begin_handler(self, kind, handler, index, details):
        builder = _SnapshotBuilder(self._audit, strict=False)
        label = "%s[%d]" % (kind, index)
        entry = Observation(builder.build(details), "handler-entry", label, self._audit)
        event = HandlerEvent(kind, handler, index, entry, self._audit)
        self.handlers.append(event)
        return event

    def end_handler(self, event, status, details=None, error=None):
        if event.exit is None:
            if details is None:
                details = event.entry.value
            builder = _SnapshotBuilder(self._audit, strict=False)
            label = event.entry.label
            event.exit = Observation(
                builder.build(details), "handler-exit", label, self._audit
            )
        event.status = status
        event.error = error

    def finish(self, outcome, result=_MISSING, error=None, stopped_at=None,
               reason=None, boundary=_MISSING):
        if self._finished:
            return self
        self._finished = True
        self.outcome = outcome
        self.reason = reason
        self.error = error
        self.stopped_at = stopped_at
        if result is not _MISSING:
            builder = _SnapshotBuilder(self._audit)
            self.result = Observation(
                builder.build(result), "result", "returned", self._audit
            )
        self.termination = Observation(
            _termination_root(self, boundary), "termination", "stopped",
            self._audit,
        )
        self._audit._record_finished(self)
        return self

    def reopen(self, path=None):
        if self.result is None:
            raise ValueError("this call has no returned value")
        return self.result.reopen(path)

    def shares(self, path_a, path_b):
        if self.result is None:
            return False
        return self.result.shares(path_a, path_b)

    def handoff(self, allow=None, deny=None, name=None, paths=None):
        if paths is not None:
            if allow is not None:
                raise TypeError("allow and paths cannot both be supplied")
            allow = paths
        return Handover.build(
            self.termination, allow=allow, deny=deny, name=name,
        )

    handover = handoff
    copy = handoff
    projection = handoff

    def grant(self, allow=None, deny=None, name=None, paths=None):
        return self.handoff(allow=allow, deny=deny, name=name, paths=paths)

    def __getitem__(self, key):
        return self.as_dict()[key]

    def as_dict(self):
        result = {
            "record_id": self.record_id,
            "target": _callable_name(self.target),
            "args": _jsonify(self.args),
            "kwargs": _jsonify(self.kwargs),
            "tries": self.tries,
            "attempts": [_jsonify(item.value) for item in self.attempts],
            "handlers": [event.as_dict() for event in self.handlers],
            "outcome": self.outcome,
            "reason": self.reason,
            "result": None if self.result is None else _jsonify(self.result.value),
            "stopped_at": _jsonify(self.stopped_at),
        }
        if self.error is not None:
            result["error"] = _jsonify_error(self.error)
        return result

    def __repr__(self):
        return "<CallRecord %d %s tries=%d>" % (
            self.record_id, self.outcome, self.tries,
        )


class PathRef(object):
    """A reference to one path inside an observation."""

    __slots__ = ("observation", "path")

    def __init__(self, observation, path=None):
        self.observation = observation
        self.path = _path_parts(path)

    def __iter__(self):
        yield self.observation
        yield self.path

    def __repr__(self):
        return "<PathRef %r %r>" % (self.observation, self.path)


def ref(observation, path=None):
    return PathRef(observation, path)


class AuditLog(object):
    """Collects one audit receipt per native call.

    Pass an instance as ``audit=`` to :func:`backoff.on_predicate`.  A callable,
    a list, or ``True`` are also accepted; they receive finished receipts.
    """

    def __init__(self, on_record=None, track_identity=True):
        self.records = []
        self.on_record = on_record
        self.track_identity = track_identity
        self._lock = threading.RLock()
        self._origins = {}
        self._origin_serial = itertools.count(1)

    @property
    def calls(self):
        return self.records

    @property
    def receipts(self):
        return self.records

    def __len__(self):
        return len(self.records)

    def __iter__(self):
        return iter(self.records)

    def __getitem__(self, index):
        return self.records[index]

    def __repr__(self):
        return "<AuditLog records=%d>" % (len(self.records),)

    def _origin(self, value):
        if not self.track_identity:
            return None
        key = id(value)
        with self._lock:
            entry = self._origins.get(key)
            if entry is not None and entry[0] is value:
                return entry[1]
            origin = Origin(next(self._origin_serial))
            self._origins[key] = (value, origin)
            return origin

    def begin_call(self, target, args, kwargs):
        record = CallRecord(target, args, kwargs, self)
        with self._lock:
            self.records.append(record)
        return record

    def _record_finished(self, record):
        callback = self.on_record
        if callback is not None:
            callback(record)

    def observations(self):
        result = []
        for record in self.records:
            result.extend(record.attempts)
            result.extend(event.entry for event in record.handlers)
            result.extend(event.exit for event in record.handlers if event.exit)
            if record.result is not None:
                result.append(record.result)
        return result

    def origin(self, observation_or_ref, path=None):
        observation, actual_path = _as_observation(observation_or_ref, path)
        if observation is None:
            raise ValueError("this call has no returned value")
        return observation.origin(actual_path)

    def shares(self, ref_a, ref_b):
        """Whether two recorded paths came from the same original object."""
        obs_a, path_a = _as_observation(ref_a, None)
        obs_b, path_b = _as_observation(ref_b, None)
        origin_a = obs_a.origin(path_a)
        origin_b = obs_b.origin(path_b)
        return origin_a is not None and origin_a is origin_b

    shared = shares

    def reopen(self, observation_or_ref, path=None):
        observation, actual_path = _as_observation(observation_or_ref, path)
        return observation.reopen(actual_path)

    def handoffs(self, shared):
        """All recorded path pairs that came from the same original object."""
        first, second = shared
        obs_a, path_a = _as_observation(first, None)
        obs_b, path_b = _as_observation(second, None)
        return self.shares((obs_a, path_a), (obs_b, path_b))


Auditor = AuditLog
AuditRecorder = AuditLog
Audit = AuditLog
Recorder = AuditLog
AuditRecord = CallRecord
Receipt = CallRecord


def _as_observation(observation_or_ref, path):
    if isinstance(observation_or_ref, PathRef):
        if path is not None:
            raise TypeError("path supplied twice")
        return observation_or_ref.observation, observation_or_ref.path
    if isinstance(observation_or_ref, Observation):
        return observation_or_ref, _path_parts(path)
    if isinstance(observation_or_ref, tuple) and len(observation_or_ref) == 2:
        observation, explicit_path = observation_or_ref
        if isinstance(observation, Observation):
            return observation, _path_parts(explicit_path)
    if isinstance(observation_or_ref, HandlerEvent):
        return _as_observation(observation_or_ref.entry, path)
    if isinstance(observation_or_ref, CallRecord):
        return _as_observation(observation_or_ref.result, path)
    raise TypeError("expected an Observation, PathRef, or (Observation, path)")


# ---------------------------------------------------------------------------
# Permissioned handoff copies
# ---------------------------------------------------------------------------


class Permission(object):
    """A set of allowed and denied field paths for a handoff copy."""

    __slots__ = ("allow", "deny", "name")

    def __init__(self, allow=None, deny=None, name=None):
        self.allow = allow
        self.deny = deny
        self.name = name

    def handoff(self, observation, name=None):
        return Handover.build(
            observation,
            allow=self.allow,
            deny=self.deny,
            name=name if name is not None else self.name,
        )

    apply = handoff
    copy = handoff
    projection = handoff

    def __repr__(self):
        return "<Permission allow=%r deny=%r>" % (self.allow, self.deny)


Grant = Permission
Permit = Permission


def permit(observation, allow=None, deny=None, name=None):
    return Handover.build(observation, allow=allow, deny=deny, name=name)


def handoff(observation, allow=None, deny=None, name=None):
    return Handover.build(observation, allow=allow, deny=deny, name=name)


class _AllowTrie(object):
    __slots__ = ("terminal", "children")

    def __init__(self, terminal=False):
        self.terminal = terminal
        self.children = {}


class _DenyTrie(object):
    __slots__ = ("terminal", "children")

    def __init__(self, terminal=False):
        self.terminal = terminal
        self.children = {}


_OMIT = object()


def _allow_paths(allow):
    if allow is None:
        return None
    if isinstance(allow, Permission):
        return _allow_paths(allow.allow)
    if isinstance(allow, (str, int, PathRef)):
        return [allow]
    paths = []
    for item in allow:
        if isinstance(item, PathRef):
            paths.append(item.path)
        elif isinstance(item, str):
            if "/" in item:
                paths.append(tuple(item.split("/")))
            elif "." in item:
                paths.append(tuple(item.split(".")))
            else:
                paths.append((item,))
        elif isinstance(item, int):
            paths.append((item,))
        else:
            paths.append(tuple(item))
    return paths


def _deny_paths(deny):
    return _allow_paths(deny)


def _build_trie(paths, allow):
    if paths is None:
        return None
    root = _AllowTrie() if allow else _DenyTrie()
    for path in paths:
        node = root
        for part in _path_key(path):
            child = node.children.get(part)
            if child is None:
                child = _AllowTrie() if allow else _DenyTrie()
                node.children[part] = child
            node = child
        node.terminal = True
    return root


def _allow_for(trie, part):
    if trie is None:
        return None
    if trie.terminal:
        return None
    child = trie.children.get(part)
    if child is None:
        return _OMIT
    if child.terminal:
        return None
    return child


def _deny_for(trie, part):
    if trie is None:
        return None, False
    child = trie.children.get(part)
    if child is None:
        return None, False
    if child.terminal:
        return None, True
    return child, False


def _allow_signature(trie):
    if trie is None or trie.terminal:
        return "*"
    items = sorted(trie.children.items(), key=lambda item: repr(item[0]))
    return "{" + ",".join(
        repr(key) + ":" + _allow_signature(value) for key, value in items
    ) + "}"


def _deny_signature(trie):
    if trie is None:
        return ""
    if trie.terminal:
        return "#"
    items = sorted(trie.children.items(), key=lambda item: repr(item[0]))
    return "{" + ",".join(
        repr(key) + ":" + _deny_signature(value) for key, value in items
    ) + "}"


class _ProjectedNode(object):
    __slots__ = ("origin",)


class _ProjectedList(_ProjectedNode):
    __slots__ = ("origin", "items", "source")

    def __init__(self, origin, source=None):
        self.origin = origin
        self.items = []
        self.source = source


class _ProjectedMap(_ProjectedNode):
    __slots__ = ("origin", "items", "source")

    def __init__(self, origin, source=None):
        self.origin = origin
        self.items = {}
        self.source = source


class _ProjectedScalar(_ProjectedNode):
    __slots__ = ("origin", "value")

    def __init__(self, value):
        self.origin = None
        self.value = value


def _materialise_projected(node, memo=None):
    if memo is None:
        memo = {}
    if isinstance(node, _ProjectedList):
        key = id(node)
        if key in memo:
            return memo[key]
        result = []
        memo[key] = result
        result.extend(_materialise_projected(item, memo) for item in node.items)
        return result
    if isinstance(node, _ProjectedMap):
        key = id(node)
        if key in memo:
            return memo[key]
        result = {}
        memo[key] = result
        for key_, item in node.items.items():
            result[key_] = _materialise_projected(item, memo)
        return result
    return _clone(node.value)


class _Projector(object):
    def __init__(self):
        self._memo = {}
        self._path_nodes = {}

    def project(self, node, allow, deny, path=()):
        if isinstance(node, _ListSnapshot) or isinstance(node, _MapSnapshot):
            signature = (_allow_signature(allow), _deny_signature(deny))
            if node.origin is not None:
                memo_key = (node.origin, signature)
            else:
                memo_key = (id(node), signature)
            projected = self._memo.get(memo_key)
            if projected is None:
                if isinstance(node, _ListSnapshot):
                    projected = _ProjectedList(node.origin, node.source)
                else:
                    projected = _ProjectedMap(node.origin, node.source)
                self._memo[memo_key] = projected
                if isinstance(node, _ListSnapshot):
                    for index, item in enumerate(node.items):
                        child_allow = _allow_for(allow, index)
                        child_deny, denied = _deny_for(deny, index)
                        if child_allow is _OMIT or denied:
                            projected.items.append(_ProjectedScalar(None))
                        else:
                            projected.items.append(
                                self.project(
                                    item, child_allow, child_deny, path + (index,)
                                )
                            )
                else:
                    for key, item in node.items.items():
                        child_allow = _allow_for(allow, key)
                        child_deny, denied = _deny_for(deny, key)
                        if child_allow is _OMIT or denied:
                            continue
                        projected.items[key] = self.project(
                            item, child_allow, child_deny, path + (key,)
                        )
            self._path_nodes[path] = projected
            return projected

        scalar = _ProjectedScalar(_clone(node.value))
        self._path_nodes[path] = scalar
        return scalar


class Handover(object):
    """A permissioned, independently mutable copy of an observation."""

    __slots__ = ("_root", "_path_nodes", "name", "_audit", "allow", "deny",
                 "_live")

    def __init__(self, root, path_nodes, name, audit, allow=None, deny=None):
        self._root = root
        self._path_nodes = path_nodes
        self.name = name
        self._audit = audit
        self.allow = allow
        self.deny = deny
        self._live = None

    @classmethod
    def build(cls, observation, allow=None, deny=None, name=None):
        if isinstance(allow, Permission):
            if deny is None:
                deny = allow.deny
            allow = allow.allow
        allow_trie = _build_trie(_allow_paths(allow), allow=True)
        deny_trie = _build_trie(_deny_paths(deny), allow=False)
        projector = _Projector()
        root = projector.project(
            observation._root, allow_trie, deny_trie, ()
        )
        return cls(
            root, projector._path_nodes, name, observation._audit,
            allow=allow, deny=deny,
        )

    @classmethod
    def from_value(cls, value, allow=None, deny=None, name=None, audit=None):
        if isinstance(allow, Permission):
            if deny is None:
                deny = allow.deny
            allow = allow.allow
        allow_trie = _build_trie(_allow_paths(allow), allow=True)
        deny_trie = _build_trie(_deny_paths(deny), allow=False)
        projector = _Projector()
        root = projector.project(
            _SnapshotBuilder(audit).build(value), allow_trie, deny_trie, ()
        )
        return cls(
            root, projector._path_nodes, name, audit, allow=allow, deny=deny,
        )

    @property
    def value(self):
        """A fresh rendering of the approved copy."""
        return _materialise_projected(self._root)

    @property
    def snapshot(self):
        return self.value

    def fresh(self, path=None):
        """A fresh, isolated rendering of the approved value."""
        return _materialise_projected(self._node(path))

    def reopen(self, path=None):
        """Open the approved copy at *path*.

        Read ports within one handoff share the live approved copy: paths
        granted the same visibility and derived from the same original object
        refer to one live container, while paths with different permissions
        have separate outer containers.  Use :meth:`fresh` for an isolated
        deep copy instead.
        """
        return self._live_for_path(path)

    def _live_root(self):
        if self._live is None:
            self._live = _materialise_projected(self._root)
        return self._live

    def _live_for_path(self, path):
        node = self._live_root()
        for part in _path_key(path):
            index = _list_index(part) if isinstance(node, list) else None
            if index is not None:
                node = node[index]
            elif isinstance(node, dict) and part in node:
                node = node[part]
            else:
                raise KeyError("path segment %r not present in handoff" % (part,))
        return node

    def path(self, path=None):
        return self._node(path)

    def has(self, path=None):
        try:
            self._node(path)
        except (KeyError, IndexError, TypeError):
            return False
        return True

    def _node(self, path):
        key = _path_key(path)
        if key in self._path_nodes:
            node = self._path_nodes[key]
            if node is not None:
                return node
        node = self._root
        for part in key:
            index = _list_index(part) if isinstance(node, _ProjectedList) else None
            if index is not None:
                node = node.items[index]
            elif isinstance(node, _ProjectedMap) and part in node.items:
                node = node.items[part]
            else:
                raise KeyError("path segment %r not present in handoff" % (part,))
        return node

    def shares(self, path_a, path_b):
        """Whether both paths are the same projected object in this copy."""
        node_a = self._node(path_a)
        node_b = self._node(path_b)
        return node_a is node_b and isinstance(
            node_a, (_ProjectedList, _ProjectedMap)
        )

    def original_shares(self, path_a, path_b):
        """Whether both paths came from the same original object."""
        origin_a = self.origin(path_a)
        origin_b = self.origin(path_b)
        return origin_a is not None and origin_a is origin_b

    original_shared = original_shares

    def origin(self, path=None):
        return self._node(path).origin

    def as_dict(self):
        return _jsonify(self.value)

    def __getitem__(self, path):
        return self.reopen(path)

    def __repr__(self):
        return "<Handover %r>" % (self.value,)


Handoff = Handover
Projection = Handover


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _callable_name(value):
    name = getattr(value, "__qualname__", None)
    if name is None:
        name = getattr(value, "__name__", None)
    if name is None:
        name = getattr(value, "func", None)
        if name is not None:
            return _callable_name(name)
        name = repr(value)
    return name


def _jsonify(value):
    if isinstance(value, dict):
        return {str(key): _jsonify(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonify(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return repr(value)


def _jsonify_error(error):
    return {
        "type": type(error).__name__,
        "message": str(error),
    }


def _handler_name(handler):
    return _callable_name(handler)
