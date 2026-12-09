# Copyright (C) 2012-2025 Ben Kurtovic@gmail.com>
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in
# all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

"""Typed edit requests exchanged between clients and the service.

Every request carries the client's :class:`.Grant` (section identity plus
authorization scope) and the revision the draft was based on. Requests
serialize to plain JSON-safe dicts, which is also what gets written to the
durable journal and compared on idempotent replay.
"""

from __future__ import annotations

__all__ = [
    "EditRequest",
    "AppendRequest",
    "InsertRequest",
    "ReplaceNodeRequest",
    "RemoveNodeRequest",
    "SetHeadingLevelRequest",
    "MoveSectionRequest",
    "request_from_dict",
]

from dataclasses import dataclass, field

from .grant import Grant


@dataclass
class EditRequest:
    """Common envelope for every section edit.

    ``base_revision`` is the revision the client draft was opened against.
    The service rejects envelopes aimed at a non-current revision without
    mutating the document, so clients re-open the moved section and retry.
    """

    request_id: str
    client_id: str
    grant: Grant
    base_revision: int
    op: str = field(default="edit")

    def base_dict(self) -> dict:
        """Return the envelope fields shared by every request type."""
        return {
            "request_id": self.request_id,
            "client_id": self.client_id,
            "grant": self.grant.to_dict(),
            "base_revision": self.base_revision,
            "op": self.op,
        }

    @classmethod
    def read_base(cls, data: dict) -> dict:
        """Parse and validate the common envelope fields."""
        return {
            "request_id": data["request_id"],
            "client_id": data["client_id"],
            "grant": Grant.from_dict(data["grant"]),
            "base_revision": data["base_revision"],
        }


@dataclass
class AppendRequest(EditRequest):
    """Append wikicode text at the end of the granted section."""

    text: str = ""
    op: str = field(default="append")

    def to_dict(self) -> dict:
        data = self.base_dict()
        data["text"] = self.text
        return data


@dataclass
class InsertRequest(EditRequest):
    """Insert wikicode text immediately before or after a marked node.

    The marker is a node fingerprint from the section view; it must resolve
    inside the granted section, otherwise a boundary error naming the
    offending index is raised.
    """

    marker_fp: str = ""
    text: str = ""
    before: bool = False
    op: str = field(default="insert")

    def to_dict(self) -> dict:
        data = self.base_dict()
        data.update(
            marker_fp=self.marker_fp, text=self.text, before=self.before
        )
        return data


@dataclass
class ReplaceNodeRequest(EditRequest):
    """Replace one node (identified by fingerprint) with new wikicode."""

    node_fp: str = ""
    text: str = ""
    op: str = field(default="replace_node")

    def to_dict(self) -> dict:
        data = self.base_dict()
        data.update(node_fp=self.node_fp, text=self.text)
        return data


@dataclass
class RemoveNodeRequest(EditRequest):
    """Remove one node (identified by fingerprint) from the section."""

    node_fp: str = ""
    op: str = field(default="remove_node")

    def to_dict(self) -> dict:
        data = self.base_dict()
        data["node_fp"] = self.node_fp
        return data


@dataclass
class SetHeadingLevelRequest(EditRequest):
    """Promote or demote the section's own heading.

    The heading node is replaced, but the section anchor's registry entry is
    repointed at the replacement so tabs opened under the old revision keep
    working and read back the renamed/promoted heading.
    """

    level: int = 0
    op: str = field(default="set_heading_level")

    def to_dict(self) -> dict:
        data = self.base_dict()
        data["level"] = self.level
        return data


@dataclass
class MoveSectionRequest(EditRequest):
    """Move the whole granted section next to another section.

    ``target_grant`` is the grant covering the destination section; a move
    may only land on a section boundary (a heading position or document end),
    never inside another section's body.
    """

    target_grant: Grant | None = None
    before: bool = False
    op: str = field(default="move_section")

    def to_dict(self) -> dict:
        data = self.base_dict()
        data["target_grant"] = (
            self.target_grant.to_dict() if self.target_grant else None
        )
        data["before"] = self.before
        return data


_TYPES = {
    "append": AppendRequest,
    "insert": InsertRequest,
    "replace_node": ReplaceNodeRequest,
    "remove_node": RemoveNodeRequest,
    "set_heading_level": SetHeadingLevelRequest,
    "move_section": MoveSectionRequest,
}


def request_from_dict(data: dict) -> EditRequest:
    """Rebuild a typed request from its JSON-safe dict form."""
    op = data["op"]
    try:
        cls = _TYPES[op]
    except KeyError:
        raise ValueError(f"unknown edit operation {op!r}") from None
    fields_ = cls.read_base(data)
    if op == "append":
        return AppendRequest(text=data["text"], **fields_)
    if op == "insert":
        return InsertRequest(
            marker_fp=data["marker_fp"],
            text=data["text"],
            before=data.get("before", False),
            **fields_,
        )
    if op == "replace_node":
        return ReplaceNodeRequest(
            node_fp=data["node_fp"], text=data["text"], **fields_
        )
    if op == "remove_node":
        return RemoveNodeRequest(node_fp=data["node_fp"], **fields_)
    if op == "set_heading_level":
        return SetHeadingLevelRequest(level=data["level"], **fields_)
    return MoveSectionRequest(
        target_grant=(
            Grant.from_dict(data["target_grant"])
            if data.get("target_grant")
            else None
        ),
        before=data.get("before", False),
        **fields_,
    )
