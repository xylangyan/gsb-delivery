"""Audit raw label text for mixed writing systems.

This module works on the *raw* codepoints of a label, before any
transliteration or Unicode compatibility decomposition.  It is meant for
identifiers such as part numbers, where a Latin ``O`` and a Cyrillic ``О``
look alike but belong to different writing systems.

The audit is declarative: a caller supplies one or more *profiles*, each
mapping a field role (``"sku"``, ``"brand"``, ...) to the script tags that
are acceptable for that role.  A whole submission may only use a single
profile, but a profile may allow several scripts for a role.  A word is
accepted by a profile when all of its script-bearing letters can jointly
select one allowed script.

Only :func:`normality.scripts.char_tags` is used to determine script
affiliation.  Digits, punctuation, symbols and whitespace do not determine a
script and are kept in place.  Combining marks inherit the position of the
letter they follow and never add a script of their own; a mark without a
preceding letter is reported at its original codepoint offset.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from typing import Collection, Mapping, Optional, Sequence, Union

from normality.scripts import (
    ABJAD,
    ABUGIDA,
    ALPHABET,
    ARABIC,
    CJK,
    CYRILLIC,
    FUNKY,
    GREEK,
    HANGUL,
    HISTORIC,
    LATIN,
    SYLLABARY,
    UNKNOWN,
    char_tags,
)

Script = int
ScriptSet = frozenset[int]
ScriptSpec = Union[int, str]
RoleScripts = Union[ScriptSpec, Collection[ScriptSpec]]
Profile = Mapping[str, RoleScripts]

_WORD_RE = re.compile(r"\S+", re.UNICODE)

# ``char_tags`` mixes particular writing systems with typological properties.
# Only the former may decide whether two letters belong together: a Latin and
# a Cyrillic letter share ``ALPHABET`` but are not the same script.
_CONCRETE_SCRIPTS = frozenset((LATIN, CYRILLIC, GREEK, ARABIC, CJK, HANGUL))
_TYPOLOGY_TAGS = frozenset(
    (ALPHABET, ABJAD, ABUGIDA, SYLLABARY, HISTORIC, FUNKY, UNKNOWN)
)

_SCRIPT_ALIASES: Mapping[str, int] = {
    "alphabet": ALPHABET,
    "alphabetic": ALPHABET,
    "latin": LATIN,
    "roman": LATIN,
    "cyrillic": CYRILLIC,
    "cyrilic": CYRILLIC,
    "greek": GREEK,
    "arabic": ARABIC,
    "cjk": CJK,
    "han": CJK,
    "hangul": HANGUL,
    "korean": HANGUL,
    "abjad": ABJAD,
    "abugida": ABUGIDA,
    "syllabary": SYLLABARY,
    "historic": HISTORIC,
    "funky": FUNKY,
    "unknown": UNKNOWN,
}

# A profile may name a typology, which then covers the concrete scripts that
# use it.  When a block carries no concrete tag at all, the typology tag
# itself acts as the script identity (Armenian is just "alphabet", Hebrew is
# just "abjad"), so it stays in the expansion.
_PROFILE_EXPANSIONS: Mapping[int, ScriptSet] = {
    ALPHABET: frozenset((ALPHABET, LATIN, CYRILLIC, GREEK)),
    ABJAD: frozenset((ABJAD, ARABIC)),
    ABUGIDA: frozenset((ABUGIDA,)),
    SYLLABARY: frozenset((SYLLABARY,)),
    HISTORIC: frozenset((HISTORIC,)),
    FUNKY: frozenset((FUNKY,)),
    UNKNOWN: frozenset((UNKNOWN,)),
}


def _script_id(spec: ScriptSpec) -> int:
    """Resolve a script tag given as an integer or a friendly name."""
    if isinstance(spec, bool):
        raise TypeError("script tags must be integers or names, not bool")
    if isinstance(spec, int):
        return spec
    if isinstance(spec, str):
        key = spec.strip().lower()
        for separator in ("-", "_", " "):
            key = key.replace(separator, "")
        try:
            return _SCRIPT_ALIASES[key]
        except KeyError:
            raise ValueError(f"unknown script tag: {spec!r}") from None
    raise TypeError(f"script tags must be integers or names, not {type(spec)!r}")


def _expand_script(script: int) -> ScriptSet:
    return _PROFILE_EXPANSIONS.get(script, frozenset((script,)))


def _script_set(specs: RoleScripts) -> ScriptSet:
    if isinstance(specs, bool):
        raise TypeError("script tags must be integers or names, not bool")
    if isinstance(specs, (int, str)):
        return frozenset((_script_id(specs),))
    return frozenset(_script_id(spec) for spec in specs)


@lru_cache(maxsize=8192)
def _letter_scripts(char: str) -> ScriptSet:
    """Concrete scripts a letter can belong to; typology alone if need be."""
    tags = frozenset(char_tags(char))
    concrete = tags & _CONCRETE_SCRIPTS
    if concrete:
        return concrete
    return tags & _TYPOLOGY_TAGS


@lru_cache(maxsize=8192)
def _category(char: str) -> str:
    return unicodedata.category(char)


def _normalise_profile(profile: Profile) -> Mapping[str, ScriptSet]:
    if not isinstance(profile, Mapping):
        raise TypeError("each script profile must be a mapping of role to scripts")
    result: dict[str, ScriptSet] = {}
    for role, specs in profile.items():
        if not isinstance(role, str):
            raise TypeError("script profile roles must be strings")
        allowed: set[int] = set()
        for script in _script_set(specs):
            allowed.update(_expand_script(script))
        result[role] = frozenset(allowed)
    return result


def _normalise_fields(
    fields: Union[str, Mapping[str, str], Sequence[tuple[str, str]]],
    role: Optional[str],
    profiles: Sequence[Mapping[str, ScriptSet]],
) -> tuple[tuple[str, str], ...]:
    if isinstance(fields, str):
        if role is None:
            roles = {name for profile in profiles for name in profile}
            if len(roles) != 1:
                raise ValueError(
                    "role is required when the profile has more than one role"
                )
            role = next(iter(roles))
        return ((role, fields),)
    if isinstance(fields, Mapping):
        pairs: Sequence[tuple[str, str]] = tuple(fields.items())
    else:
        pairs = tuple(fields)
    result: list[tuple[str, str]] = []
    for pair in pairs:
        if isinstance(pair, str) or len(pair) != 2:
            raise TypeError("fields must contain (role, value) pairs")
        field_role, value = pair
        if not isinstance(field_role, str):
            raise TypeError("field roles must be strings")
        if not isinstance(value, str):
            raise TypeError("field values must be strings")
        result.append((field_role, value))
    return tuple(result)


@dataclass(frozen=True)
class ScriptError:
    """A structural error found at a raw codepoint position."""

    field: str
    field_index: int
    index: int
    end: int
    text: str
    kind: str
    message: str


@dataclass(frozen=True)
class WordAudit:
    """Intrinsic evidence for one raw word, independent of any profile.

    ``scripts`` contains every script tag shared by all script-bearing
    letters in the word.  It therefore keeps all jointly selectable scripts;
    it is not reduced to a single choice.  ``scripts`` is empty when the word
    is unconstrained (only digits, punctuation, marks, ...) or when its
    letters have no script in common; ``constrained`` distinguishes the two.
    """

    field: str
    field_index: int
    word_index: int
    start: int
    end: int
    text: str
    scripts: ScriptSet
    constrained: bool
    consistent: bool
    errors: tuple[ScriptError, ...]


@dataclass(frozen=True)
class WordChoice:
    """How one word fares under one profile."""

    field: str
    field_index: int
    word_index: int
    scripts: ScriptSet
    constrained: bool
    ok: bool


@dataclass(frozen=True)
class ScriptViolation:
    """The shortest raw codepoint range proving a profile impossible.

    ``start`` and ``end`` are codepoint offsets within the field value and
    are inclusive/exclusive.  When several ranges of the same length prove
    the same violation, the earliest one is kept.
    """

    profile_index: int
    field: str
    field_index: int
    word_index: int
    start: int
    end: int
    text: str
    reason: str

    @property
    def length(self) -> int:
        return self.end - self.start


def _shortest_violation(
    violations: Sequence[ScriptViolation],
) -> Optional[ScriptViolation]:
    return min(
        violations,
        key=lambda v: (v.length, v.field_index, v.start, v.profile_index),
        default=None,
    )


@dataclass(frozen=True)
class ProfileAudit:
    """Verdict and per-word evidence for one acceptable profile."""

    index: int
    profile: Mapping[str, ScriptSet]
    possible: bool
    choices: tuple[WordChoice, ...]
    violations: tuple[ScriptViolation, ...]

    def shortest_violation(self) -> Optional[ScriptViolation]:
        return _shortest_violation(self.violations)


@dataclass(frozen=True)
class ScriptAuditResult:
    """Result of auditing one submission against a set of profiles."""

    profiles: tuple[ProfileAudit, ...]
    words: tuple[WordAudit, ...]
    errors: tuple[ScriptError, ...]

    @property
    def possible_profiles(self) -> tuple[int, ...]:
        """Indices of profiles that can still describe the submission."""
        return tuple(p.index for p in self.profiles if p.possible)

    @property
    def is_consistent(self) -> bool:
        """True when at least one profile remains and there is no error."""
        return not self.errors and bool(self.possible_profiles)

    @property
    def violations(self) -> tuple[ScriptViolation, ...]:
        result: list[ScriptViolation] = []
        for profile in self.profiles:
            result.extend(profile.violations)
        return tuple(result)

    def shortest_violation(self) -> Optional[ScriptViolation]:
        """Return the shortest violation, breaking ties by field/offset."""
        return _shortest_violation(self.violations)


@dataclass(frozen=True)
class _Entry:
    index: int
    tags: ScriptSet


@dataclass(frozen=True)
class _Span:
    start: int
    end: int
    entries: tuple[_Entry, ...]


def _shortest_failure(
    entries: Sequence[_Entry],
    allowed: Optional[ScriptSet],
) -> Optional[_Span]:
    """Find the shortest contiguous codepoint range that cannot be solved.

    A range fails when, for every allowed script, it contains at least one
    script-bearing letter that does not belong to that script.  A single
    offending letter is therefore the shortest possible proof.  Ranges are
    compared by raw codepoint length (marks between letters count), then by
    their start offset, so ties go to the earliest text.
    """
    if not entries:
        return None

    if allowed is None:
        universe: ScriptSet = frozenset().union(*(entry.tags for entry in entries))
    else:
        universe = allowed
    if not universe:
        first = entries[0]
        return _Span(first.index, first.index + 1, (first,))

    if allowed is not None:
        for entry in entries:
            if not (entry.tags & universe):
                return _Span(entry.index, entry.index + 1, (entry,))

    best: Optional[_Span] = None
    count = len(entries)
    for left in range(count):
        seen: set[int] = set()
        for right in range(left, count):
            seen.update(universe - entries[right].tags)
            if len(seen) == len(universe):
                span = _Span(
                    entries[left].index,
                    entries[right].index + 1,
                    tuple(entries[left : right + 1]),
                )
                if best is None or (span.end - span.start, span.start) < (
                    best.end - best.start,
                    best.start,
                ):
                    best = span
                break
    return best


def _violation_reason(span: _Span) -> str:
    if len(span.entries) > 1:
        return "mixed_scripts"
    return "script_not_allowed"


@dataclass(frozen=True)
class _WordAnalysis:
    audit: WordAudit
    entries: tuple[_Entry, ...]


def _audit_word(
    field: str,
    field_index: int,
    word_index: int,
    start: int,
    text: str,
) -> _WordAnalysis:
    common: Optional[ScriptSet] = None
    entries: list[_Entry] = []
    errors: list[ScriptError] = []
    has_base = False

    for offset, char in enumerate(text):
        category = _category(char)
        if category.startswith("M"):
            if not has_base:
                index = start + offset
                errors.append(
                    ScriptError(
                        field=field,
                        field_index=field_index,
                        index=index,
                        end=index + 1,
                        text=char,
                        kind="orphan_combining_mark",
                        message="combining mark has no preceding letter",
                    )
                )
            # A run of marks stays attached to the preceding letter and never
            # contributes a script of its own.
            continue

        has_base = category.startswith("L")
        if not has_base:
            # Digits, hyphens, punctuation, symbols and whitespace are
            # script-neutral and remain in place.
            continue

        tags = _letter_scripts(char)
        if not tags:
            continue
        entries.append(_Entry(start + offset, tags))
        common = tags if common is None else common & tags

    constrained = common is not None
    scripts: ScriptSet = common if common is not None else frozenset()
    consistent = (not constrained) or bool(common)
    audit = WordAudit(
        field=field,
        field_index=field_index,
        word_index=word_index,
        start=start,
        end=start + len(text),
        text=text,
        scripts=scripts,
        constrained=constrained,
        consistent=consistent,
        errors=tuple(errors),
    )
    return _WordAnalysis(audit=audit, entries=tuple(entries))


def audit_scripts(
    fields: Union[str, Mapping[str, str], Sequence[tuple[str, str]]],
    profiles: Sequence[Profile],
    *,
    role: Optional[str] = None,
) -> ScriptAuditResult:
    """Check raw label text against acceptable script profiles.

    ``fields`` is either a single raw string (interpreted as one field whose
    role is inferred when the profiles only use one role), a mapping of field
    role to raw value, or a sequence of ``(role, value)`` pairs.  A
    submission may contain several fields, but all of them must be
    explainable by one and the same profile.

    Each profile maps a field role to one or more acceptable script tags.
    Tags may be the integer constants from :mod:`normality.scripts` or their
    names (``"latin"``, ``"cyrillic"``, ...).  A profile that does not name a
    field's role does not describe that submission at all.  An explicitly
    empty set means that no script-bearing character is acceptable for the
    role.

    The function never transliterates and never normalises the input.  The
    raw codepoints are audited, so a Cyrillic ``С`` cannot silently become a
    Latin ``C``.  Existing :func:`normality.normalize` search keys can be
    stored alongside the audit result unchanged.
    """
    normalised_profiles = tuple(_normalise_profile(p) for p in profiles)
    normalised_fields = _normalise_fields(fields, role, normalised_profiles)

    analyses: list[_WordAnalysis] = []
    for field_index, (field_role, value) in enumerate(normalised_fields):
        for word_index, match in enumerate(_WORD_RE.finditer(value)):
            analyses.append(
                _audit_word(
                    field_role,
                    field_index,
                    word_index,
                    match.start(),
                    match.group(0),
                )
            )

    words = tuple(analysis.audit for analysis in analyses)
    errors = tuple(error for word in words for error in word.errors)

    profile_audits: list[ProfileAudit] = []
    for profile_index, profile in enumerate(normalised_profiles):
        choices: list[WordChoice] = []
        violations: list[ScriptViolation] = []

        for analysis in analyses:
            word = analysis.audit
            allowed = profile.get(word.field)

            if allowed is None:
                violations.append(
                    ScriptViolation(
                        profile_index=profile_index,
                        field=word.field,
                        field_index=word.field_index,
                        word_index=word.word_index,
                        start=word.start,
                        end=word.end,
                        text=word.text,
                        reason="role_not_in_profile",
                    )
                )
                choices.append(
                    WordChoice(
                        field=word.field,
                        field_index=word.field_index,
                        word_index=word.word_index,
                        scripts=frozenset(),
                        constrained=word.constrained,
                        ok=False,
                    )
                )
                continue

            for error in word.errors:
                violations.append(
                    ScriptViolation(
                        profile_index=profile_index,
                        field=error.field,
                        field_index=error.field_index,
                        word_index=word.word_index,
                        start=error.index,
                        end=error.end,
                        text=error.text,
                        reason=error.kind,
                    )
                )

            if not word.constrained:
                scripts: ScriptSet = frozenset()
                ok = not word.errors
            elif not word.consistent:
                scripts = frozenset()
                ok = False
            else:
                scripts = word.scripts & allowed
                ok = bool(scripts)

            if word.constrained and not ok:
                span = _shortest_failure(analysis.entries, allowed)
                if span is None:
                    # Defensive fallback: an impossible word always has at
                    # least one script-bearing letter to point at.
                    span = _Span(word.start, word.end, ())
                offset = word.start
                violations.append(
                    ScriptViolation(
                        profile_index=profile_index,
                        field=word.field,
                        field_index=word.field_index,
                        word_index=word.word_index,
                        start=span.start,
                        end=span.end,
                        text=word.text[span.start - offset : span.end - offset],
                        reason=_violation_reason(span),
                    )
                )

            choices.append(
                WordChoice(
                    field=word.field,
                    field_index=word.field_index,
                    word_index=word.word_index,
                    scripts=scripts,
                    constrained=word.constrained,
                    ok=ok,
                )
            )

        possible = not violations and all(choice.ok for choice in choices)
        profile_audits.append(
            ProfileAudit(
                index=profile_index,
                profile=profile,
                possible=possible,
                choices=tuple(choices),
                violations=tuple(violations),
            )
        )

    return ScriptAuditResult(
        profiles=tuple(profile_audits),
        words=words,
        errors=errors,
    )
