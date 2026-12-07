"""Domain model for the offline registry migration.

A :class:`Registration` is one original archive row: the printed file URI
wording (``uri_text``), the original registration number (``reg_id``) and
the physically verified real file number (``file_no``).  The file number
is authoritative for file identity; equal URI printing never substitutes
for it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class ReaderMode(StrEnum):
    """The two reading ends exported side by side."""

    WHATWG = "whatwg"
    RFC = "rfc"


@dataclass(frozen=True, slots=True)
class Registration:
    """One original registration row as printed in the archive."""

    reg_id: str
    uri_text: str
    file_no: str
    segment_id: str = "main"
    line_no: int = 0
    ordinal: int = 0

    def with_position(
        self,
        *,
        segment_id: str | None = None,
        line_no: int | None = None,
        ordinal: int | None = None,
    ) -> "Registration":
        return Registration(
            reg_id=self.reg_id,
            uri_text=self.uri_text,
            file_no=self.file_no,
            segment_id=segment_id if segment_id is not None else self.segment_id,
            line_no=self.line_no if line_no is None else line_no,
            ordinal=self.ordinal if ordinal is None else ordinal,
        )


@dataclass(frozen=True, slots=True)
class Revision:
    """A named-version revision patch.

    A revision only deletes or replaces the named original registrations;
    every other row is untouched.  ``delete`` lists registration numbers
    whose sign-off is withdrawn; ``replace`` carries replacement rows keyed
    by the same registration number.
    """

    version_id: str
    label: str
    note: str = ""
    delete: tuple[str, ...] = ()
    replace: tuple[Registration, ...] = ()


@dataclass(slots=True)
class Segment:
    """A contiguous registration segment of the long day sheet."""

    segment_id: str
    reg_ids: list[str] = field(default_factory=list)


@dataclass(slots=True)
class VersionState:
    """Materialised active registrations for one archive version."""

    version_id: str
    label: str
    parent_version_id: str | None
    records: dict[str, Registration]
    deleted_reg_ids: frozenset[str] = frozenset()
    revision: Revision | None = None
    origin: str = "archive"
