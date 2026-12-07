"""Read the printed URI wording through yarl's two readers.

The legacy end is yarl's WHATWG reader (``URL(text)``, the default mode);
the new end is yarl's RFC 3986 reader (``URL(text, mode="rfc")``).

Grouping is performed with the URL objects themselves as mapping keys, so
the index classes follow ``URL.__eq__`` / ``URL.__hash__`` exactly.  For
persistence across reopenings we derive a signature from the very same
components ``URL.__eq__`` compares; pickling a URL is deliberately not
used because two equal URL objects can carry different internal empty
component masks in their pickle state.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from yarl import URL, Mode

from .model import ReaderMode, Registration

_YARL_MODE: dict[ReaderMode, Mode] = {
    ReaderMode.WHATWG: Mode.WHATWG,
    ReaderMode.RFC: Mode.RFC,
}


def read_url(uri_text: str, mode: ReaderMode) -> URL:
    """Parse the provided local wording with the requested reader.

    No ``urljoin``, no filesystem probing and no network access happens
    here; the string is handed straight to yarl.
    """

    return URL(uri_text, mode=_YARL_MODE[mode])


def equality_basis(url: URL) -> tuple[object, ...]:
    """Return the component tuple used by ``URL.__eq__``.

    ``URL._val`` is ``(scheme, netloc, path, query, fragment)``.  When a
    netloc is present equality compares the stored empty mask; without a
    netloc it compares ``_cmp_empty`` (this is what makes
    ``file:/daily/a`` and ``file:///daily/a`` equal under WHATWG while
    staying distinct under RFC).
    """

    scheme, netloc, path, query, fragment = url._val
    path_for_compare = "/" if not path and netloc else path
    empty_flag = url._empty if netloc else url._cmp_empty
    return (scheme, netloc, path_for_compare, query, fragment, empty_flag)


def equality_signature(url: URL) -> str:
    """Stable textual fingerprint of a URL equality class."""

    basis = repr(equality_basis(url)).encode("utf-8")
    return hashlib.sha256(basis).hexdigest()


@dataclass(frozen=True, slots=True)
class KeyView:
    """Persistent, queryable projection of one URL equality class."""

    signature: str
    key_text: str
    scheme: str
    netloc: str
    path: str
    query: str
    fragment: str
    empty_flag: int

    @classmethod
    def from_url(cls, url: URL) -> "KeyView":
        scheme, netloc, path, query, fragment = url._val
        return cls(
            signature=equality_signature(url),
            key_text=str(url),
            scheme=scheme,
            netloc=netloc,
            path=path,
            query=query,
            fragment=fragment,
            empty_flag=url._empty if netloc else url._cmp_empty,
        )


@dataclass(slots=True)
class KeyGroup:
    """One read key and the actual registrations membering it."""

    view: KeyView
    members: list[Registration]


@dataclass(slots=True)
class ClassifiedGroup:
    """A key group with its verified-file-number verdict.

    ``clean`` means every member confirms the same real file number, so the
    key publishes exactly one entry.  ``conflict`` means members confirm
    different files; the key is reported as a conflict and no side is
    silently chosen.
    """

    view: KeyView
    members: list[Registration]
    file_nos: list[str]

    @property
    def status(self) -> str:
        return "clean" if len(self.file_nos) == 1 else "conflict"

    @property
    def published_file_no(self) -> str | None:
        return self.file_nos[0] if self.status == "clean" else None

    def sides(self) -> list[tuple[str, list[Registration]]]:
        """Members grouped by confirmed file number, in first-seen order."""

        sides: list[tuple[str, list[Registration]]] = []
        index: dict[str, list[Registration]] = {}
        for member in self.members:
            if member.file_no not in index:
                index[member.file_no] = []
                sides.append((member.file_no, index[member.file_no]))
            index[member.file_no].append(member)
        return sides


def classify(group: KeyGroup) -> ClassifiedGroup:
    distinct: list[str] = []
    seen: set[str] = set()
    for member in group.members:
        if member.file_no not in seen:
            seen.add(member.file_no)
            distinct.append(member.file_no)
    return ClassifiedGroup(
        view=group.view, members=list(group.members), file_nos=distinct
    )


def group_records(records: list[Registration], mode: ReaderMode) -> list[KeyGroup]:
    """Group registrations by actual URL-object equality under ``mode``.

    Members keep archive order (the caller passes records in ordinal order)
    and every registration is retained as a real member even when many rows
    print the identical URI wording.
    """

    groups: dict[URL, KeyGroup] = {}
    for record in records:
        url = read_url(record.uri_text, mode)
        group = groups.get(url)
        if group is None:
            group = KeyGroup(view=KeyView.from_url(url), members=[])
            groups[url] = group
        group.members.append(record)
    return list(groups.values())
