# This file is part of pymarc. It is subject to the license terms in the
# LICENSE file found in the top-level directory of this distribution and at
# https://opensource.org/licenses/BSD-2-Clause. pymarc may be copied, modified,
# propagated, or distributed according to the terms contained in the LICENSE
# file.

"""Sort titles and non-filing character handling.

MARC field 245 carries a title and, in its second indicator, the number
of non-filing character positions at the start of the title that are
skipped when building a filing/sort title (initial articles such as
"The " or "L'"). The count is a character count against the title *as
originally recorded*, while sort keys are normally built from a Unicode
normalized form of the title. Normalizing first can move or merge
character boundaries (for example a letter followed by a combining
accent becomes a single precomposed character), so the recorded count
must be applied to the original form before normalization.

The functions here keep those two steps separate: the skipped characters
are first located in the original, displayable field text, and only the
remaining filing portion is normalized (NFC) into a sort key. For legacy
data where it is not known whether the recorded count was measured in
original or normalized characters, both candidates are returned instead
of guessing.
"""

from collections import namedtuple

import unicodedata


__all__ = [
    "ORIGINAL_POLICY",
    "NORMALIZED_POLICY",
    "TitlePosition",
    "SortTitle",
    "field_title_positions",
    "recorded_nonfiling_count",
    "sort_titles_for_field",
]

ORIGINAL_POLICY = "original"
NORMALIZED_POLICY = "normalized"

# where inside a 245 field a title character occurs.
# kind is "indicator" or "subfield"; index is the indicator/subfield
# position, offset the offset inside that indicator/subfield value, and
# char the original character.
TitlePosition = namedtuple("TitlePosition", ["kind", "index", "offset", "char"])


class SortTitle(
    namedtuple(
        "SortTitle",
        [
            "sort_key",
            "nonfiling_count",
            "count_policy",
            "skipped_text",
            "filing_text",
            "skipped_positions",
            "filing_positions",
            "field_index",
            "ambiguous",
        ],
    )
):
    """A filing/sort title derived from a 245 field.

    ``sort_key`` is the Unicode normalized (NFC) filing portion of the
    title, with the non-filing characters removed. ``nonfiling_count`` is
    the count that was applied and ``count_policy`` says whether it was
    measured in the ``original`` recorded characters or in the
    ``normalized`` (NFC) characters.

    ``skipped_text`` is the original text that was not counted as part of
    the title and ``filing_text`` is the original text that was.
    ``skipped_positions`` and ``filing_positions`` locate each of those
    characters back inside the actual 245 field, including combining
    marks and spaces, so an archive can inspect exactly what was excluded
    at cataloging time.

    ``field_index`` is the index of the source 245 field within the
    record, so repeated 245 fields can still be traced to their actual
    occurrence. When the character-count policy is unknown both possible
    filings are returned as separate candidates with ``ambiguous`` set to
    ``True``.
    """

    __slots__ = ()

    def __str__(self):
        return self.sort_key


def field_title_positions(field):
    """Return every character position of a 245 :class:`Field`.

    The result is a list of :class:`TitlePosition` tuples in display
    order, starting with the two indicator positions. Subfield positions
    carry the subfield index and the offset of the character inside that
    subfield's original value, so positions stay valid when a subfield
    code repeats. The field itself is never modified.
    """
    positions = [
        TitlePosition("indicator", 0, 0, field.indicator1),
        TitlePosition("indicator", 1, 0, field.indicator2),
    ]
    for index in range(len(field.subfields) // 2):
        value = field.subfields[index * 2 + 1]
        for offset, char in enumerate(value):
            positions.append(TitlePosition("subfield", index, offset, char))
    return positions


def _subfield_positions(field):
    return [
        position
        for position in field_title_positions(field)
        if position.kind == "subfield"
    ]


def recorded_nonfiling_count(field):
    """Return the non-filing count in indicator 2, or ``None``.

    A single digit 0-9 is returned as an int; a blank or any other
    indicator value means no count was recorded and ``None`` is returned.
    """
    indicator = field.indicator2
    if len(indicator) == 1 and indicator.isdigit():
        return int(indicator)
    return None


def _build_sort_title(field, field_index, count, count_policy, ambiguous, boundary):
    """Build a :class:`SortTitle` split at ``boundary`` title chars."""
    positions = _subfield_positions(field)
    boundary = max(0, min(boundary, len(positions)))
    skipped = positions[:boundary]
    filing = positions[boundary:]
    return SortTitle(
        sort_key=unicodedata.normalize(
            "NFC", "".join(position.char for position in filing)
        ),
        nonfiling_count=count,
        count_policy=count_policy,
        skipped_text="".join(position.char for position in skipped),
        filing_text="".join(position.char for position in filing),
        skipped_positions=list(skipped),
        filing_positions=list(filing),
        field_index=field_index,
        ambiguous=ambiguous,
    )


def _original_boundary(positions, count):
    """Boundary obtained by counting original recorded characters."""
    return max(0, min(count, len(positions)))


def _normalized_boundary(positions, count):
    """Boundary in original characters for a count of NFC characters.

    NFC only composes a starter with the combining marks that follow it,
    so the title is split into starter-led segments whose boundaries are
    preserved by normalization. The requested number of normalized
    characters is accumulated segment by segment; when the count lands
    inside a segment the whole composed unit is consumed, never splitting
    a base character from its combining marks.
    """
    if count <= 0:
        return 0
    segments = []
    segment_start = 0
    for index in range(1, len(positions) + 1):
        if index == len(positions) or (
            unicodedata.combining(positions[index].char) == 0
        ):
            segments.append((segment_start, index))
            segment_start = index

    normalized_seen = 0
    for start, end in segments:
        segment = positions[start:end]
        normalized_len = len(
            unicodedata.normalize(
                "NFC", "".join(position.char for position in segment)
            )
        )
        needed = count - normalized_seen
        if needed >= normalized_len:
            normalized_seen += normalized_len
            if normalized_seen >= count:
                return end
            continue
        for prefix_length in range(1, len(segment) + 1):
            prefix = unicodedata.normalize(
                "NFC",
                "".join(
                    position.char
                    for position in segment[:prefix_length]
                ),
            )
            if len(prefix) >= needed:
                return start + prefix_length
    return len(positions)


def sort_titles_for_field(
    field, field_index=0, nonfiling_count=None, count_policy=ORIGINAL_POLICY
):
    """Build the candidate sort titles for one 245 :class:`Field`.

    ``nonfiling_count`` is the number of non-filing characters; when it is
    ``None`` the count recorded in indicator 2 is used, defaulting to 0
    when indicator 2 is not a digit.

    ``count_policy`` selects how the count is interpreted:

    * ``"original"`` (the MARC default): the count applies to the
      original recorded characters, and one :class:`SortTitle` is
      returned.
    * ``"normalized"``: the count applies to the NFC normalized
      characters; the split is mapped back onto the original characters
      and one :class:`SortTitle` is returned.
    * ``None``: the policy is unknown, as can happen with legacy data.
      Both interpretations are returned as ambiguous candidates; when
      they produce the same split only one candidate is returned.
    """
    if nonfiling_count is None:
        nonfiling_count = recorded_nonfiling_count(field) or 0
    positions = _subfield_positions(field)

    if count_policy is None:
        candidates = [
            _build_sort_title(
                field,
                field_index,
                nonfiling_count,
                ORIGINAL_POLICY,
                True,
                _original_boundary(positions, nonfiling_count),
            ),
            _build_sort_title(
                field,
                field_index,
                nonfiling_count,
                NORMALIZED_POLICY,
                True,
                _normalized_boundary(positions, nonfiling_count),
            ),
        ]
        unique = []
        seen = set()
        for candidate in candidates:
            signature = (
                candidate.nonfiling_count,
                candidate.skipped_text,
                candidate.filing_text,
            )
            if signature not in seen:
                seen.add(signature)
                unique.append(candidate)
        return unique

    if count_policy == ORIGINAL_POLICY:
        boundary = _original_boundary(positions, nonfiling_count)
    elif count_policy == NORMALIZED_POLICY:
        boundary = _normalized_boundary(positions, nonfiling_count)
    else:
        raise ValueError("unknown count_policy: %r" % count_policy)
    return [
        _build_sort_title(
            field,
            field_index,
            nonfiling_count,
            count_policy,
            False,
            boundary,
        )
    ]
