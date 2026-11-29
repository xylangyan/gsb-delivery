# Copyright (C) 2026  Mutagen contributors
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.

"""Preflight, planning and step execution for a roster edition change.

The publisher keeps no private state.  Every call re-reads the manifest,
the node dictionaries, the audio files and the pending list; the next
action is derived from those inputs alone, which makes the process safe to
interrupt and restart at any step boundary.

A step is exactly one of:

* atomically replacing the ROSTER value of one audio file, or
* replacing one node's formal dictionary or temporary registration.

The manifest is a JSON object::

    {
      "editions": {
        "old": {"edition": "2026-a", "dictionary": {"@a": ["Li/An"]}},
        "new": {"edition": "2026-b", "dictionary": {"@b": ["Li/An"]}}
      },
      "items": [
        {
          "id": "jia",
          "file": "jia.mp3",
          "old_alias": "@a",
          "new_alias": "@b",
          "staging": "@dock",
          "names": ["Li/An"]
        }
      ]
    }

``staging`` is optional.  ``@dock`` is the only permitted temporary alias.
"""

import json
import os
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from ._id3 import ROSTER_DESC, RosterConflictError, RosterError, \
    RosterFormatError, check_preserved, inspect_audio, parse_names, \
    rewrite_roster_value, serialize_names
from ._store import TEMP_ALIAS, Node, NodeError, PendingList, \
    install_dictionary, load_node, load_pending, lookup_alias, \
    register_temporary, save_node, withdraw_temporary


class MigrationError(RosterError):
    """The manifest or the observed state cannot be migrated."""


@dataclass(frozen=True)
class Edition:
    name: str
    dictionary: Dict[str, List[str]]


@dataclass(frozen=True)
class Item:
    item_id: str
    file: str
    names: List[str]
    old_alias: str
    new_alias: str
    staging: Optional[str]

    @property
    def direct_value(self) -> str:
        return serialize_names(self.names)

    def transition_candidates(self) -> List[str]:
        """Values which use no edition alias and are safe on both editions.

        The direct roster list is preferred.  ``@dock`` is the only
        permitted temporary alias and is a last-resort fallback for files
        whose remaining padding cannot hold the list, whether or not the
        manifest names it explicitly.
        """

        values = [self.direct_value]
        if self.staging is not None and self.staging not in values:
            values.append(self.staging)
        if TEMP_ALIAS not in values:
            values.append(TEMP_ALIAS)
        return values


@dataclass
class Manifest:
    path: str
    old: Edition
    new: Edition
    items: List[Item]

    def item(self, item_id: str) -> Item:
        for item in self.items:
            if item.item_id == item_id:
                return item
        raise MigrationError("unknown item %r" % item_id)


@dataclass(frozen=True)
class FileState:
    item: Item
    value: Optional[str]
    staged: bool
    target: bool


@dataclass(frozen=True)
class NodeState:
    name: str
    path: str
    node: Node


@dataclass(frozen=True)
class Action:
    """One atomic publisher step."""

    kind: str
    description: str
    reason: str
    item_id: Optional[str] = None
    node_name: Optional[str] = None
    value: Optional[str] = None
    temporary_alias: Optional[str] = None
    temporary_names: Optional[List[str]] = None
    target_dictionary: Optional[Dict[str, List[str]]] = None


class Feasibility:
    """Result of a preflight check.

    ``kind`` is one of ``ready``, ``waiting`` or ``conflict``.  A waiting
    result is not a data conflict: completing the named requests and
    calling :func:`assess_feasibility` again resumes the migration.
    """

    ready = "ready"
    waiting = "waiting"
    conflict = "conflict"

    def __init__(self, kind: str, reason: Optional[str] = None,
                 involved: Sequence[str] = (),
                 missing: Optional[Dict[str, str]] = None,
                 waiting_requests: Sequence[str] = ()):
        self.kind = kind
        self.reason = reason
        self.involved = tuple(involved)
        self.missing = dict(missing or {})
        self.waiting_requests = tuple(waiting_requests)

    @property
    def feasible(self) -> bool:
        return self.kind == self.ready

    def __bool__(self) -> bool:
        return self.feasible

    def __repr__(self) -> str:
        return "<Feasibility %s %r>" % (self.kind, self.reason)


def _load_json(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except OSError as exc:
        raise MigrationError("cannot read %r: %s" % (path, exc))
    except ValueError as exc:
        raise MigrationError("invalid JSON in %r: %s" % (path, exc))
    if not isinstance(data, dict):
        raise MigrationError("%r must contain a JSON object" % path)
    return data


def _clean_names(value, label: str) -> List[str]:
    if not isinstance(value, list) or \
            any(not isinstance(name, str) for name in value):
        raise MigrationError("%s must be a list of strings" % label)
    return list(value)


def load_manifest(path: str) -> Manifest:
    data = _load_json(path)
    try:
        editions = data["editions"]
        old_data = editions["old"]
        new_data = editions["new"]
        items_data = data["items"]
    except (KeyError, TypeError) as exc:
        raise MigrationError("invalid manifest: %s" % exc)

    def edition(key: str, value) -> Edition:
        if not isinstance(value, dict):
            raise MigrationError("edition %r must be an object" % key)
        name = value.get("edition", key)
        dictionary = value.get("dictionary")
        if not isinstance(name, str):
            raise MigrationError("edition %r name must be a string" % key)
        if not isinstance(dictionary, dict):
            raise MigrationError(
                "edition %r dictionary must be an object" % key)
        cleaned = {}
        for alias, names in dictionary.items():
            if not isinstance(alias, str):
                raise MigrationError("edition aliases must be strings")
            cleaned[alias] = _clean_names(
                names, "edition %r alias %r" % (key, alias))
        return Edition(name=name, dictionary=cleaned)

    if not isinstance(items_data, list):
        raise MigrationError("manifest items must be a list")

    manifest_dir = os.path.dirname(os.path.abspath(path))
    items = []
    seen_ids = set()
    for raw in items_data:
        if not isinstance(raw, dict):
            raise MigrationError("manifest item must be an object")
        try:
            item_id = raw["id"]
            filename = raw["file"]
            old_alias = raw["old_alias"]
            new_alias = raw["new_alias"]
        except KeyError as exc:
            raise MigrationError("manifest item missing %s" % exc)
        if not isinstance(item_id, str) or item_id in seen_ids:
            raise MigrationError("duplicate or invalid item id %r" % item_id)
        seen_ids.add(item_id)
        if not isinstance(filename, str):
            raise MigrationError("item %r file must be a string" % item_id)
        if not isinstance(old_alias, str) or \
                not isinstance(new_alias, str):
            raise MigrationError(
                "item %r aliases must be strings" % item_id)
        names = _clean_names(raw.get("names"), "item %r names" % item_id)
        staging = raw.get("staging")
        if staging is not None and staging != TEMP_ALIAS:
            raise MigrationError(
                "item %r uses %r; only %r is permitted as a temporary "
                "alias" % (item_id, staging, TEMP_ALIAS))
        file_path = filename
        if not os.path.isabs(file_path):
            file_path = os.path.join(manifest_dir, file_path)
        items.append(Item(
            item_id=item_id,
            file=file_path,
            names=names,
            old_alias=old_alias,
            new_alias=new_alias,
            staging=staging,
        ))

    return Manifest(
        path=path,
        old=edition("old", old_data),
        new=edition("new", new_data),
        items=items,
    )


def _resolve_on(value: str, edition: Edition,
                states: Sequence[NodeState]) -> List[str]:
    """Resolve ``value`` as it would appear on the given edition."""

    if value == TEMP_ALIAS:
        found = []
        for state in states:
            names = state.node.entries.get(TEMP_ALIAS)
            if names is not None:
                found.append(list(names))
        if not found:
            raise MigrationError(
                "temporary alias %r is not registered on any node" % value)
        if any(names != found[0] for names in found[1:]):
            raise MigrationError(
                "temporary alias %r has conflicting meanings on the "
                "nodes" % value)
        return found[0]
    if value.startswith("@"):
        try:
            return list(edition.dictionary[value])
        except KeyError:
            raise MigrationError(
                "edition %r has no alias %r" % (edition.name, value))
    return parse_names(value)


def _resolves_everywhere(value: str, edition: Edition,
                         states: Sequence[NodeState], item: Item) -> bool:
    """Whether ``value`` resolves correctly on every node.

    For ``@dock`` this additionally requires the temporary entry to be
    present on every node; a partially registered alias must not be
    treated as safe during a restart.
    """

    if value == TEMP_ALIAS:
        return bool(states) and all(
            state.node.entries.get(TEMP_ALIAS) == item.names
            for state in states)
    return _resolves_to(value, edition, states, item)


def _resolves_to(value: str, edition: Edition,
                 states: Sequence[NodeState], item: Item) -> bool:
    try:
        return _resolve_on(value, edition, states) == item.names
    except (MigrationError, RosterFormatError):
        return False


def _recognized_value(item: Item, value: str) -> bool:
    """Whether a ROSTER value is one of the forms this migration writes."""

    if value == TEMP_ALIAS:
        return True
    if value in (item.old_alias, item.new_alias):
        return True
    try:
        return parse_names(value) == item.names
    except RosterFormatError:
        return False


def _read_file_state(item: Item, manifest: Manifest,
                     states: Sequence[NodeState]) -> FileState:
    info = inspect_audio(item.file)
    expected = tuple(
        part for name in item.names for part in name.split("/"))
    if info.tpe1_groups != expected:
        raise MigrationError(
            "item %r TPE1 groups %r do not match its names %r" %
            (item.item_id, info.tpe1_groups, item.names))
    if info.roster_text is None:
        return FileState(item=item, value=None, staged=False, target=False)
    value = info.roster_text
    target = value == item.new_alias and \
        _resolves_to(value, manifest.new, states, item)
    staged = _resolves_everywhere(value, manifest.old, states, item) and \
        _resolves_everywhere(value, manifest.new, states, item)
    if not (target or staged or _recognized_value(item, value)):
        raise MigrationError(
            "item %r has unexpected ROSTER value %r" %
            (item.item_id, value))
    if target:
        staged = True
    return FileState(item=item, value=value, staged=staged, target=target)


def _node_state(path: str) -> NodeState:
    node = load_node(path)
    return NodeState(name=node.name, path=path, node=node)


def _current_states(manifest: Manifest,
                    node_paths: Sequence[str]) -> List[NodeState]:
    states = [_node_state(path) for path in node_paths]
    if not states:
        raise MigrationError("at least one node is required")
    names = [state.name for state in states]
    if len(set(names)) != len(names):
        raise MigrationError("node names must be unique")
    return states


def _fits(value: str, current: str, padding: int,
          has_roster: bool = True) -> bool:
    if has_roster:
        needed = len(value.encode("latin-1")) - \
            len(current.encode("latin-1"))
    else:
        # A new frame adds a 10 byte header, the Latin-1 encoding byte, a
        # NUL terminated description and a NUL terminated value.
        needed = 10 + 1 + len(ROSTER_DESC) + 1 + \
            len(value.encode("latin-1")) + 1
    return needed <= padding


def _transition_choice(item: Item, info) -> Optional[str]:
    current = info.roster_text or ""
    has_roster = info.roster_frame is not None
    for value in item.transition_candidates():
        if _fits(value, current, info.padding, has_roster):
            return value
    return None


def _missing_description(item: Item, info) -> str:
    """Explain which representation the file lacks and by how much."""

    current = info.roster_text or ""
    direct = item.direct_value
    needed = len(direct.encode("latin-1")) - len(current.encode("latin-1"))
    if needed > info.padding:
        return (
            "the direct roster %s needs %d more byte(s) of padding "
            "(needs %d, has %d)" % (direct, needed - info.padding,
                                    needed, info.padding))
    if item.staging is not None:
        needed = len(item.staging.encode("latin-1")) - \
            len(current.encode("latin-1"))
        if needed > info.padding:
            return (
                "the temporary alias %s needs %d more byte(s) of padding "
                "(needs %d, has %d)" % (item.staging, needed - info.padding,
                                        needed, info.padding))
    return "no permitted representation fits the remaining padding"


def assess_feasibility(manifest: Manifest, node_paths: Sequence[str],
                       pending: Optional[PendingList] = None) -> Feasibility:
    """Preflight the whole batch without changing any file or node.

    Returns a :class:`Feasibility`.  When it is not ``ready`` nothing has
    been modified, so the caller can fix the data or complete the named
    pending requests and try again.
    """

    if pending is not None:
        open_requests = pending.open_requests()
        if open_requests:
            ids = sorted({request.request_id for request in open_requests})
            waiting = Feasibility(
                Feasibility.waiting,
                reason="waiting for request(s) %s to complete before the "
                       "publisher can continue" % ", ".join(ids),
                waiting_requests=ids,
                involved=ids,
            )
        else:
            waiting = None
    else:
        waiting = None

    try:
        states = _current_states(manifest, node_paths)
    except (MigrationError, NodeError) as exc:
        return Feasibility(Feasibility.conflict, reason=str(exc))

    for alias in (TEMP_ALIAS,):
        for state in states:
            names = state.node.entries.get(alias)
            if names is not None and not isinstance(names, list):
                return Feasibility(
                    Feasibility.conflict,
                    reason="node %r has an invalid %s entry" %
                           (state.name, alias))

    # The two editions must describe the aliases the manifest names.
    for item in manifest.items:
        if manifest.old.dictionary.get(item.old_alias) != item.names:
            return Feasibility(
                Feasibility.conflict,
                reason="old edition maps %r to %r, but item %r expects %r" %
                       (item.old_alias,
                        manifest.old.dictionary.get(item.old_alias),
                        item.item_id, item.names),
                involved=(item.item_id,))
        if manifest.new.dictionary.get(item.new_alias) != item.names:
            return Feasibility(
                Feasibility.conflict,
                reason="new edition maps %r to %r, but item %r expects %r" %
                       (item.new_alias,
                        manifest.new.dictionary.get(item.new_alias),
                        item.item_id, item.names),
                involved=(item.item_id,))

    infos = {}
    for item in manifest.items:
        try:
            info = inspect_audio(item.file)
        except RosterError as exc:
            return Feasibility(
                Feasibility.conflict, reason=str(exc),
                involved=(item.item_id,))
        expected = tuple(
            part for name in item.names for part in name.split("/"))
        if info.tpe1_groups != expected:
            return Feasibility(
                Feasibility.conflict,
                reason="item %r TPE1 groups %r do not match names %r" %
                       (item.item_id, info.tpe1_groups, item.names),
                involved=(item.item_id,))
        infos[item.item_id] = info

    # Work out whether each file already has a cross-edition value, can
    # use its direct roster list, or must fall back to the temporary alias.
    temporary_requirements: Dict[str, Dict[Tuple[str, ...], List[str]]] = {}
    missing: Dict[str, str] = {}
    for item in manifest.items:
        state = _read_file_state(item, manifest, states)
        if state.staged:
            continue
        choice = _transition_choice(item, infos[item.item_id])
        if choice is None:
            missing[item.item_id] = _missing_description(
                item, infos[item.item_id])
            continue
        if choice == TEMP_ALIAS:
            group = temporary_requirements.setdefault(TEMP_ALIAS, {})
            group.setdefault(tuple(item.names), []).append(item.item_id)

    if missing:
        involved = tuple(missing)
        details = "; ".join(
            "%r %s" % (item_id, missing[item_id]) for item_id in involved)
        return Feasibility(
            Feasibility.conflict,
            reason="no cross-edition representation fits: %s" % details,
            involved=involved,
            missing=missing,
        )

    # After staging, every item must still be able to hold its target alias.
    target_missing = {}
    for item in manifest.items:
        state = _read_file_state(item, manifest, states)
        info = infos[item.item_id]
        if state.target:
            continue
        staging = state.value if state.staged else \
            _transition_choice(item, info)
        if staging is None:
            continue
        staged_padding = info.padding - (
            len(staging.encode("latin-1")) -
            len((info.roster_text or "").encode("latin-1")))
        target_growth = len(item.new_alias.encode("latin-1")) - \
            len(staging.encode("latin-1"))
        if target_growth > staged_padding:
            target_missing[item.item_id] = (
                "after staging as %s only %d byte(s) of padding remain, but "
                "the target alias %s needs %d more" %
                (staging, staged_padding, item.new_alias, target_growth))
    if target_missing:
        return Feasibility(
            Feasibility.conflict,
            reason="target alias does not fit: %s" %
                   "; ".join("%r %s" % (item_id, text)
                             for item_id, text in target_missing.items()),
            involved=tuple(target_missing),
            missing=target_missing,
        )

    # The same temporary alias can only carry one meaning.  This is the
    # 8-byte-padding case: two different name lists both need @dock.
    for alias, groups in temporary_requirements.items():
        if len(groups) <= 1:
            continue
        involved = tuple(
            item_id for ids in groups.values() for item_id in ids)
        details = []
        for names, ids in groups.items():
            for item_id in ids:
                details.append(
                    "%r has no direct roster for %r (%s) and would need "
                    "%s to mean %r" %
                    (item_id, list(names),
                     _missing_description(manifest.item(item_id),
                                          infos[item_id]),
                     alias, list(names)))
        return Feasibility(
            Feasibility.conflict,
            reason="items %s cannot cross the edition gap together "
                   "because they need %s to mean different name lists: %s" %
                   (" and ".join(repr(item_id) for item_id in involved),
                    alias, "; ".join(details)),
            involved=involved,
            missing={item_id: _missing_description(
                manifest.item(item_id), infos[item_id])
                for item_id in involved},
        )

    # A node may already carry a conflicting temporary registration.
    for alias, groups in temporary_requirements.items():
        for names, ids in groups.items():
            for state in states:
                existing = state.node.entries.get(alias)
                if existing is not None and existing != list(names):
                    return Feasibility(
                        Feasibility.conflict,
                        reason="node %r already maps %s to %r, but items %s "
                               "need %r" %
                               (state.name, alias, existing, ids, list(names)),
                        involved=tuple(ids),
                    )

    return waiting if waiting is not None else Feasibility(Feasibility.ready)


def plan(manifest: Manifest, node_paths: Sequence[str],
         pending: Optional[PendingList] = None) -> List[Action]:
    """Return the ordered list of remaining publisher steps."""

    if pending is None:
        pending = PendingList(path="", requests=[])
    states = _current_states(manifest, node_paths)
    file_states = [_read_file_state(item, manifest, states)
                   for item in manifest.items]

    actions: List[Action] = []

    # Phase 1: give every file a value which is valid on both editions.
    # A file which already carries @dock may still need another node to
    # register the temporary entry, so inspect the nodes separately.
    unstaged = [state for state in file_states if not state.staged]
    temporary_items = []
    choices = {}
    for state in file_states:
        info = inspect_audio(state.item.file)
        if state.value == TEMP_ALIAS or \
                (not state.staged and _transition_choice(
                    state.item, info) == TEMP_ALIAS):
            temporary_items.append(state.item)
        if state in unstaged:
            choice = _transition_choice(state.item, info)
            if choice is None:
                raise RosterConflictError(
                    "item %r has no cross-edition value that fits its "
                    "padding" % state.item.item_id)
            choices[state.item.item_id] = choice

    if temporary_items:
        names = {tuple(item.names) for item in temporary_items}
        if len(names) != 1:
            raise RosterConflictError(
                "the temporary alias %s would need conflicting "
                "meanings" % TEMP_ALIAS)
        needed = list(next(iter(names)))
        for state in states:
            if state.node.entries.get(TEMP_ALIAS) == needed:
                continue
            existing = state.node.entries.get(TEMP_ALIAS)
            if existing is not None and existing != needed:
                raise RosterConflictError(
                    "node %r already maps %s to %r, not %r" %
                    (state.name, TEMP_ALIAS, existing, needed))
            actions.append(Action(
                kind="register-temporary",
                description="register %s on node %r" %
                            (TEMP_ALIAS, state.name),
                reason="a file's remaining padding only fits the "
                       "temporary alias",
                node_name=state.name,
                temporary_alias=TEMP_ALIAS,
                temporary_names=needed,
            ))

    for state in unstaged:
        value = choices[state.item.item_id]
        actions.append(Action(
            kind="file",
            description="write %r to %s" %
                        (value, os.path.basename(state.item.file)),
            reason="file must resolve to %r on both editions" %
                   (state.item.names,),
            item_id=state.item.item_id,
            value=value,
        ))

    if actions:
        return actions

    # Phase 2: change node dictionaries, gated by pending requests whose
    # already-taken alias would stop resolving to their names.
    for state in states:
        if state.node.dictionary == manifest.new.dictionary:
            continue
        blockers = _dictionary_blockers(state, manifest, pending)
        if blockers:
            return actions + [Action(
                kind="blocked",
                description="node %r cannot change yet" % state.name,
                reason="waiting for request(s) %s" % ", ".join(blockers),
                node_name=state.name,
                target_dictionary=manifest.new.dictionary,
            )]
        actions.append(Action(
            kind="dictionary",
            description="install edition %r on node %r" %
                        (manifest.new.name, state.name),
            reason="all files are staged and no pending request needs the "
                   "old dictionary",
            node_name=state.name,
            target_dictionary=manifest.new.dictionary,
        ))

    # Phase 3: advance every staged file to its declared target alias.
    for state in file_states:
        if state.value == state.item.new_alias:
            continue
        actions.append(Action(
            kind="file",
            description="write %r to %s" %
                        (state.item.new_alias,
                         os.path.basename(state.item.file)),
            reason="the target edition is installed on every node",
            item_id=state.item.item_id,
            value=state.item.new_alias,
        ))

    # Phase 4: withdraw temporary aliases once no pending request needs
    # them and no file references them.
    for state in states:
        if TEMP_ALIAS not in state.node.temporary:
            continue
        users = _temporary_blockers(pending)
        if users:
            actions.append(Action(
                kind="blocked",
                description="temporary alias %s must stay on node %r" %
                            (TEMP_ALIAS, state.name),
                reason="waiting for request(s) %s" % ", ".join(users),
                node_name=state.name,
                temporary_alias=TEMP_ALIAS,
            ))
            continue
        actions.append(Action(
            kind="withdraw-temporary",
            description="withdraw %s from node %r" %
                        (TEMP_ALIAS, state.name),
            reason="every pending request which used the temporary alias "
                   "has completed",
            node_name=state.name,
            temporary_alias=TEMP_ALIAS,
        ))

    return actions


def _dictionary_blockers(state: NodeState, manifest: Manifest,
                         pending: PendingList) -> List[str]:
    """Requests which would break if this node adopted the new edition.

    A request blocks the swap when the alias it already took would no
    longer resolve to the request's names after the dictionary is
    replaced.  A temporary registration survives the replacement and
    therefore never blocks it.
    """

    blockers = []
    for request in pending.open_requests():
        # A direct list needs no node and is unaffected.
        if not request.alias.startswith("@"):
            continue
        if request.alias == TEMP_ALIAS:
            # Temporary registrations survive a dictionary replacement.
            continue
        if manifest.new.dictionary.get(request.alias) == request.names:
            continue
        blockers.append(request.request_id)
    return blockers


def _temporary_blockers(pending: PendingList) -> List[str]:
    return [request.request_id for request in pending.open_requests()
            if request.alias == TEMP_ALIAS]


def execute_action(manifest: Manifest, node_paths: Sequence[str],
                   action: Action) -> None:
    """Perform one action.  Callers should re-plan afterwards."""

    if action.kind == "file":
        assert action.item_id is not None and action.value is not None
        item = manifest.item(action.item_id)
        before = inspect_audio(item.file)
        after = rewrite_roster_value(item.file, action.value)
        check_preserved(before, after)
    elif action.kind == "register-temporary":
        assert action.node_name is not None
        path = _node_path(node_paths, action.node_name)
        node = load_node(path, name=action.node_name)
        alias = action.temporary_alias or TEMP_ALIAS
        names = action.temporary_names
        if names is None:
            names = _temporary_names(manifest, alias)
        save_node(path, register_temporary(node, alias, names))
    elif action.kind == "dictionary":
        assert action.node_name is not None
        assert action.target_dictionary is not None
        path = _node_path(node_paths, action.node_name)
        node = load_node(path, name=action.node_name)
        save_node(path, install_dictionary(node, action.target_dictionary))
    elif action.kind == "withdraw-temporary":
        assert action.node_name is not None
        path = _node_path(node_paths, action.node_name)
        node = load_node(path, name=action.node_name)
        save_node(path, withdraw_temporary(
            node, action.temporary_alias or TEMP_ALIAS))
    elif action.kind == "blocked":
        raise MigrationError(action.reason)
    else:
        raise MigrationError("unknown action kind %r" % action.kind)


def _node_path(node_paths: Sequence[str], name: str) -> str:
    for path in node_paths:
        if load_node(path).name == name:
            return path
    raise MigrationError("unknown node %r" % name)


def _temporary_names(manifest: Manifest, alias: str) -> List[str]:
    if alias != TEMP_ALIAS:
        raise MigrationError(
            "%r is not an approved temporary alias" % alias)
    candidates = set()
    for item in manifest.items:
        info = inspect_audio(item.file)
        choice = _transition_choice(item, info)
        if choice == alias:
            candidates.add(tuple(item.names))
    if len(candidates) != 1:
        raise MigrationError(
            "temporary alias %r must be tied to exactly one name list" %
            alias)
    return list(next(iter(candidates)))


class RosterMigration:
    """Stepwise, restart-safe roster migration entry point.

    ``RosterMigration(manifest, nodes, pending=None)`` takes paths to the
    manifest, one or more node JSON files and an optional pending list.

    The publisher never stores state of its own.  Constructing a new
    instance after a crash is enough to resume.
    """

    def __init__(self, manifest_path: str, node_paths: Sequence[str],
                 pending_path: Optional[str] = None):
        self.manifest_path = manifest_path
        self.node_paths = list(node_paths)
        self.pending_path = pending_path

    def manifest(self) -> Manifest:
        return load_manifest(self.manifest_path)

    def pending(self) -> Optional[PendingList]:
        if self.pending_path is None:
            return None
        return load_pending(self.pending_path)

    def preflight(self) -> Feasibility:
        return assess_feasibility(
            self.manifest(), self.node_paths, self.pending())

    def next_actions(self) -> List[Action]:
        return plan(self.manifest(), self.node_paths, self.pending())

    def next_action(self) -> Optional[Action]:
        for action in self.next_actions():
            if action.kind != "blocked":
                return action
        return None

    def step(self) -> Optional[Action]:
        """Execute exactly one allowed step, or return ``None``."""

        action = self.next_action()
        if action is None:
            return None
        execute_action(self.manifest(), self.node_paths, action)
        return action

    def run(self, max_steps: Optional[int] = None) -> List[str]:
        executed = []
        while max_steps is None or len(executed) < max_steps:
            action = self.step()
            if action is None:
                break
            executed.append(action.description)
        return executed

    def status(self) -> dict:
        return status(self.manifest_path, self.node_paths,
                      self.pending_path)

    def resolve(self, query: str) -> List[str]:
        nodes = [load_node(path) for path in self.node_paths]
        return resolve_query(query, nodes)

    def register_request(self, request_id: str, alias: str,
                         names: List[str]) -> None:
        pending = self.pending()
        if pending is None:
            raise MigrationError("no pending list is configured")
        pending.register(request_id, alias, names)

    def resolve_request(self, request_id: str) -> List[str]:
        """Resolve a pending request's recorded alias as of right now."""

        pending = self.pending()
        if pending is None:
            raise MigrationError("no pending list is configured")
        request = pending.get(request_id)
        return self.resolve(request.alias)

    def complete_request(self, request_id: str) -> None:
        """Complete a request after verifying its alias still answers it."""

        pending = self.pending()
        if pending is None:
            raise MigrationError("no pending list is configured")
        request = pending.get(request_id)
        names = self.resolve(request.alias)
        if names != request.names:
            raise MigrationError(
                "request %r took alias %r expecting %r, but it currently "
                "resolves to %r" %
                (request_id, request.alias, request.names, names))
        pending.complete(request_id)

    def is_complete(self) -> bool:
        if self.next_action() is not None:
            return False
        manifest = self.manifest()
        nodes = [load_node(path) for path in self.node_paths]
        if any(node.dictionary != manifest.new.dictionary for node in nodes):
            return False
        for item in manifest.items:
            info = inspect_audio(item.file)
            if info.roster_text != item.new_alias:
                return False
        if any(TEMP_ALIAS in node.temporary for node in nodes):
            return False
        pending = self.pending()
        return pending is None or not pending.open_requests()

    def report(self) -> dict:
        manifest = self.manifest()
        return {
            "complete": self.is_complete(),
            "old_edition": {
                "name": manifest.old.name,
                "dictionary": manifest.old.dictionary,
            },
            "new_edition": {
                "name": manifest.new.name,
                "dictionary": manifest.new.dictionary,
            },
            "files": [{
                "id": item.item_id,
                "file": item.file,
                "names": item.names,
                "old_alias": item.old_alias,
                "new_alias": item.new_alias,
                "staging": item.staging,
                "value": inspect_audio(item.file).roster_text,
                "tpe1_groups": list(inspect_audio(item.file).tpe1_groups),
            } for item in manifest.items],
            "nodes": [load_node(path).to_json()
                      for path in self.node_paths],
            "pending": (self.pending().to_json()
                        if self.pending() is not None else {"requests": []}),
            "next_actions": [{
                "kind": action.kind,
                "description": action.description,
                "reason": action.reason,
            } for action in self.next_actions()],
        }


def resolve_query(query: str, nodes: Sequence[Node]) -> List[str]:
    """Resolve a query that may be an alias or a direct JSON list."""

    if query.startswith("@"):
        return lookup_alias(list(nodes), query)
    return parse_names(query)


def run(manifest_path: str, node_paths: Sequence[str],
        pending_path: Optional[str] = None,
        max_steps: Optional[int] = None) -> List[str]:
    """Execute steps until no action is left or a step blocks."""

    return RosterMigration(
        manifest_path, node_paths, pending_path).run(max_steps=max_steps)


def status(manifest_path: str, node_paths: Sequence[str],
           pending_path: Optional[str] = None) -> dict:
    """Return the current state without changing anything."""

    return RosterMigration(manifest_path, node_paths, pending_path).report()


def preflight_roster_migration(manifest_path: str,
                               node_paths: Sequence[str],
                               pending_path: Optional[str] = None) \
        -> Feasibility:
    """Check a migration without changing any file or node."""

    pending = load_pending(pending_path) if pending_path else None
    return assess_feasibility(
        load_manifest(manifest_path), node_paths, pending)
