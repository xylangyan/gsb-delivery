# Copyright (C) 2026  Mutagen contributors
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.

"""Persistent lookup nodes and the directory service's pending list.

A node is a JSON object with a ``generation`` counter and a ``dictionary``
mapping aliases to name lists.  Updating a node with a new formal edition
replaces the whole dictionary, so aliases which are not part of the new
edition disappear unless they are temporary entries (currently only
``@dock``).

The pending list is a JSON object with a ``requests`` list.  Every request
has an id, the alias that was already taken from a file, the names it must
resolve to and a ``completed`` flag.  The list is rewritten atomically so a
publisher that is restarted sees a consistent snapshot.
"""

import json
import os
import stat
import tempfile
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from ._id3 import RosterError, parse_names


TEMP_ALIAS = "@dock"
"""The only temporary alias permitted by this migration."""


class NodeError(RosterError):
    """A node store is missing or malformed."""


@dataclass
class Node:
    name: str
    generation: int
    dictionary: Dict[str, List[str]]
    temporary: Dict[str, List[str]] = field(default_factory=dict)
    layout: str = "flat"

    @property
    def entries(self) -> Dict[str, List[str]]:
        result = dict(self.dictionary)
        result.update(self.temporary)
        return result

    def lookup(self, alias: str) -> List[str]:
        try:
            return list(self.entries[alias])
        except KeyError:
            raise NodeError(
                "node %r has no alias %r" % (self.name, alias))

    def to_json(self):
        if self.layout == "structured":
            return {
                "name": self.name,
                "generation": self.generation,
                "dictionary": self.dictionary,
                "temporary": self.temporary,
            }
        result = dict(self.dictionary)
        result.update(self.temporary)
        return result


def _read_json(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except OSError as exc:
        raise NodeError("cannot read %r: %s" % (path, exc))
    except ValueError as exc:
        raise NodeError("invalid JSON in %r: %s" % (path, exc))
    if not isinstance(data, dict):
        raise NodeError("%r must contain a JSON object" % path)
    return data


def _atomic_json_write(path: str, data: dict) -> None:
    text = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True)
    text += "\n"
    directory = os.path.dirname(os.path.abspath(path))
    fd, temp_path = tempfile.mkstemp(
        prefix=".mutagen-roster-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            mode = stat.S_IMODE(os.stat(path).st_mode)
        except OSError:
            mode = None
        if mode is not None:
            os.chmod(temp_path, mode)
        os.replace(temp_path, path)
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


def load_node(path: str, name: Optional[str] = None) -> Node:
    data = _read_json(path)
    if "dictionary" in data or "generation" in data or "name" in data:
        try:
            node_name = data.get("name", name)
            generation = int(data.get("generation", 0))
            dictionary = data["dictionary"]
            temporary = data.get("temporary", {})
        except (KeyError, TypeError, ValueError) as exc:
            raise NodeError("invalid node %r: %s" % (path, exc))
        if node_name is None:
            raise NodeError("node %r has no name" % path)
        if not isinstance(dictionary, dict) or \
                not isinstance(temporary, dict):
            raise NodeError("node dictionaries must be objects")
        cleaned = _clean_dictionary(dictionary)
        cleaned_temporary = _clean_dictionary(temporary)
        # @dock is a temporary registration even when a producer stores it
        # beside the formal aliases.  Moving it here means a whole
        # dictionary replacement preserves it as required.
        if TEMP_ALIAS in cleaned:
            existing = cleaned.pop(TEMP_ALIAS)
            if TEMP_ALIAS in cleaned_temporary and \
                    cleaned_temporary[TEMP_ALIAS] != existing:
                raise NodeError(
                    "node %r has conflicting %s entries" %
                    (node_name, TEMP_ALIAS))
            cleaned_temporary.setdefault(TEMP_ALIAS, existing)
        return Node(
            name=node_name,
            generation=generation,
            dictionary=cleaned,
            temporary=cleaned_temporary,
            layout="structured",
        )

    # A bare alias dictionary is also accepted.  Its name is its file name
    # stem unless the caller supplies one.  ``@dock`` is recognised as a
    # temporary registration even though it shares the same map; that is
    # what keeps it alive across a dictionary replacement.
    if name is None:
        name = os.path.splitext(os.path.basename(path))[0]
    cleaned = _clean_dictionary(data)
    temporary = {}
    if TEMP_ALIAS in cleaned:
        temporary[TEMP_ALIAS] = cleaned.pop(TEMP_ALIAS)
    return Node(
        name=name,
        generation=0,
        dictionary=cleaned,
        temporary=temporary,
        layout="flat",
    )


def _clean_dictionary(value: dict) -> Dict[str, List[str]]:
    result = {}
    for alias, names in value.items():
        if not isinstance(alias, str):
            raise NodeError("node aliases must be strings")
        if not isinstance(names, list):
            raise NodeError("node alias values must be lists")
        if any(not isinstance(name, str) for name in names):
            raise NodeError("node alias values must contain strings")
        result[alias] = list(names)
    return result


def save_node(path: str, node: Node) -> None:
    _atomic_json_write(path, node.to_json())


def install_dictionary(node: Node, dictionary: Dict[str, List[str]]) -> Node:
    """Replace the formal dictionary and keep registered temporary entries."""

    return Node(
        name=node.name,
        generation=node.generation + 1,
        dictionary=_clean_dictionary(dictionary),
        temporary=dict(node.temporary),
        layout=node.layout,
    )


def register_temporary(node: Node, alias: str, names: List[str]) -> Node:
    if alias != TEMP_ALIAS:
        raise NodeError(
            "%r is not an approved temporary alias" % alias)
    temporary = dict(node.temporary)
    existing = temporary.get(alias)
    if existing is not None and existing != list(names):
        raise NodeError(
            "node %r already registers %r as %r, not %r" %
            (node.name, alias, existing, list(names)))
    temporary[alias] = list(names)
    return Node(
        name=node.name,
        generation=node.generation + 1,
        dictionary=dict(node.dictionary),
        temporary=temporary,
        layout=node.layout,
    )


def withdraw_temporary(node: Node, alias: str) -> Node:
    temporary = dict(node.temporary)
    if alias not in temporary:
        raise NodeError("%r is not registered on node %r" %
                        (alias, node.name))
    del temporary[alias]
    return Node(
        name=node.name,
        generation=node.generation + 1,
        dictionary=dict(node.dictionary),
        temporary=temporary,
        layout=node.layout,
    )


@dataclass
class PendingRequest:
    request_id: str
    alias: str
    names: List[str]
    state: str = "open"

    @property
    def completed(self) -> bool:
        return self.state == "completed"

    def to_json(self):
        data = {
            "id": self.request_id,
            "alias": self.alias,
            "names": self.names,
        }
        if self.state != "open":
            data["state"] = self.state
        else:
            data["completed"] = False
        return data


@dataclass
class PendingList:
    path: str
    requests: List[PendingRequest]

    def open_requests(self) -> List[PendingRequest]:
        return [request for request in self.requests if not request.completed]

    def get(self, request_id: str) -> PendingRequest:
        for request in self.requests:
            if request.request_id == request_id:
                return request
        raise NodeError("unknown request id %r" % request_id)

    def register(self, request_id: str, alias: str,
                 names: List[str]) -> PendingRequest:
        if any(request.request_id == request_id for request in self.requests):
            raise NodeError("request %r is already registered" % request_id)
        request = PendingRequest(
            request_id=request_id, alias=alias, names=list(names))
        self.requests.append(request)
        self.save()
        return request

    def complete(self, request_id: str) -> PendingRequest:
        """Mark a request completed.

        Completed requests stay in the list with ``state="completed"``
        (or the older ``completed=true`` field) so the publisher can audit
        which aliases are still guaranteed for the session.
        """

        request = self.get(request_id)
        if request.completed:
            return request
        request.state = "completed"
        self.save()
        return request

    def save(self) -> None:
        _atomic_json_write(self.path, {
            "requests": [request.to_json() for request in self.requests],
        })

    def to_json(self) -> dict:
        return {"requests": [
            request.to_json() for request in self.requests]}


def load_pending(path: str) -> PendingList:
    data = _read_json(path)
    raw_requests = data.get("requests", [])
    if not isinstance(raw_requests, list):
        raise NodeError("pending requests must be a list")
    requests = []
    for item in raw_requests:
        try:
            request_id = item["id"]
            alias = item["alias"]
            names = item["names"]
        except (KeyError, TypeError) as exc:
            raise NodeError("invalid pending request: %s" % exc)
        if not isinstance(request_id, str) or not isinstance(alias, str):
            raise NodeError("pending request id and alias must be strings")
        if not isinstance(names, list) or \
                any(not isinstance(name, str) for name in names):
            raise NodeError("pending request names must be strings")
        state = item.get("state")
        if state is None:
            state = "completed" if item.get("completed", False) else "open"
        if state not in ("open", "completed"):
            raise NodeError("invalid request state %r" % state)
        requests.append(PendingRequest(
            request_id=request_id,
            alias=alias,
            names=list(names),
            state=state,
        ))
    return PendingList(path=path, requests=requests)


def save_pending(pending: PendingList) -> None:
    pending.save()


def lookup_alias(nodes: List[Node], alias: str) -> List[str]:
    found = []
    for node in nodes:
        if alias in node.entries:
            found.append(node.lookup(alias))
    if not found:
        raise NodeError(
            "no node knows alias %r" % alias)
    if any(names != found[0] for names in found[1:]):
        raise NodeError(
            "nodes disagree about alias %r: %r" % (alias, found))
    return found[0]
