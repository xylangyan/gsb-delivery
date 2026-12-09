# Copyright (C) 2012-2025 Ben Kurtovic <ben.kurtovic@gmail.com>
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

"""Section grants: the authorization scope handed to a client tab.

A grant binds a client to a section *identity* (a :class:`.SectionAnchor`),
not to a title. Every edit request carries the grant back; the service
re-locates the anchor on the live document and rejects the request if the
grant's identity no longer matches the section currently sitting under the
same title.
"""

from __future__ import annotations

__all__ = ["Grant", "SectionView"]

from dataclasses import dataclass, field

from .identity import SectionAnchor


@dataclass
class Grant:
    """An authorization to edit one section.

    Grants are immutable from the client's point of view. They serialize to
    plain JSON-safe dicts so that they can travel inside edit requests.
    """

    grant_id: str
    client_id: str
    anchor: SectionAnchor
    issued_revision: int
    revoked: bool = False

    def to_dict(self) -> dict:
        """Serialize the grant to a JSON-safe dict."""
        return {
            "grant_id": self.grant_id,
            "client_id": self.client_id,
            "anchor": self.anchor.to_dict(),
            "issued_revision": self.issued_revision,
            "revoked": self.revoked,
        }

    @classmethod
    def from_dict(cls, data: dict) -> Grant:
        """Rebuild a grant from :meth:`to_dict` output."""
        return cls(
            grant_id=data["grant_id"],
            client_id=data["client_id"],
            anchor=SectionAnchor.from_dict(data["anchor"]),
            issued_revision=data["issued_revision"],
            revoked=data.get("revoked", False),
        )


@dataclass
class SectionView:
    """A detached, read-only snapshot handed to a client tab.

    The snapshot text is parsed independently of the server's node tree, so
    editing the client draft can never mutate a neighboring tab through a
    shared :class:`.ListProxy`. ``node_fingerprints`` lets the client refer to
    draft positions by content identity.
    """

    grant: Grant
    revision: int
    section_text: str
    node_fingerprints: list[str] = field(default_factory=list)
    detached: bool = True

    def to_dict(self) -> dict:
        """Serialize the view to a JSON-safe dict."""
        return {
            "grant": self.grant.to_dict(),
            "revision": self.revision,
            "section_text": self.section_text,
            "node_fingerprints": list(self.node_fingerprints),
            "detached": self.detached,
        }
