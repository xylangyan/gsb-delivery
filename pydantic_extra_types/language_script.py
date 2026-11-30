"""Alignment of ISO 639 language labels with ISO 15924 script codes.

The module provides a small registration layer for subtitle manifests:

* :class:`LanguageScript` is a Pydantic friendly ``str`` type combining an
  ISO 639-3 language with an optional ISO 15924 script.  Legacy labels written
  as ISO 639-1/2/3 codes or as ISO 639-3 names are accepted and normalised.
* :class:`SubtitleTrack` represents one registered track.  A track is
  identified by its source and track number, never by the track number alone.
* :class:`AlignmentReceipt` carries a refinement supplied by the depository
  together with the proof that the refined track shares its original subtitle.
* :class:`SubtitleCatalog` groups registered tracks by the language and script
  that were actually adopted.  A broad label with an unknown script is never
  guessed into a more specific entry, but an explicit receipt can later align
  it while the original declaration remains queryable.

```py
from pydantic_extra_types.language_script import (
    AlignmentReceipt,
    SubtitleCatalog,
    SubtitleTrack,
)

catalog = SubtitleCatalog(refinements={'zho': ['cmn', 'yue']})
catalog.register(SubtitleTrack('A', 1, 'Mandarin Chinese', 'Hans'))
catalog.register(SubtitleTrack('B', 1, 'Mandarin Chinese', 'Hant'))
catalog.register(SubtitleTrack('C', 1, 'Chinese'))

catalog.apply_receipt(
    AlignmentReceipt(track=('C', 1), language='cmn', script='Hant', shares_with=('B', 1))
)

entry = catalog.entry(('C', 1))
assert entry.language == 'cmn'
assert entry.script == 'Hant'
assert catalog.declared_tag(('C', 1)) == 'zho'
```
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import Enum
from functools import lru_cache
from typing import Any, ClassVar

from pydantic import GetCoreSchemaHandler, GetJsonSchemaHandler
from pydantic_core import PydanticCustomError, core_schema

try:
    import pycountry
except ModuleNotFoundError as e:  # pragma: no cover
    raise RuntimeError(
        'The `language_script` module requires "pycountry" to be installed.'
        ' You can install it with "pip install pycountry".'
    ) from e

from pydantic_extra_types.language_code import LanguageInfo, _index_by_alpha2, _index_by_alpha3, _index_by_name
from pydantic_extra_types.script_code import ISO_15924


_UNKNOWN_SCRIPT_CODES = frozenset({'Zzzz', 'Zyyy', 'Zinh'})
_UNKNOWN_SCRIPT_INPUTS = frozenset({'unknown', 'undetermined', 'uncoded', 'und', 'none', 'null', 'n/a', '?', '???'})


@lru_cache
def _index_by_name_casefold() -> dict[str, LanguageInfo]:
    """Return a case-insensitive index of ISO 639-3 language names."""
    return {info.name.casefold(): info for info in _index_by_name().values()}


@lru_cache
def _index_by_bibliographic() -> dict[str, LanguageInfo]:
    """Return a mapping of ISO 639-2 bibliographic codes to language information."""
    index: dict[str, LanguageInfo] = {}
    for language in pycountry.languages:
        bibliographic = getattr(language, 'bibliographic', None)
        if bibliographic:
            info = _index_by_alpha3().get(language.alpha_3)
            if info is not None:
                index[bibliographic.casefold()] = info
    return index


def _split_alignment_tag(value: str) -> tuple[str, str | None]:
    """Split ``cmn-Hans`` style input into its language and script parts.

    Region subtags (``zh-CN``) are ignored.  A four-letter subtag is always
    treated as a script candidate so that an unknown one is reported as an
    invalid script rather than silently dropped.
    """
    text = value.strip()
    if not text:
        return text, None

    for separator in ('-', '_'):
        if separator not in text:
            continue
        parts = [part for part in text.split(separator) if part]
        if len(parts) < 2:
            continue
        language = parts[0]
        for part in parts[1:]:
            if len(part) == 4 and part.isalpha():
                return language, part
        return language, None
    return text, None


@lru_cache
def _language_scopes() -> dict[str, str]:
    """Return the ISO 639-3 scope for every language code."""
    return {
        language.alpha_3: getattr(language, 'scope', 'I')
        for language in pycountry.languages
    }


@lru_cache
def _language_family_names() -> dict[str, str]:
    """Return the ISO 639-5 language family codes and names."""
    return {family.alpha_3: family.name for family in pycountry.language_families}


def _resolve_language(value: Any) -> LanguageInfo:
    """Resolve a legacy ISO 639 label into a :class:`LanguageInfo` object."""
    if isinstance(value, LanguageInfo):
        return value
    if isinstance(value, LanguageScript):
        value = value.language

    if not isinstance(value, str):
        raise PydanticCustomError('language_script_language', 'Invalid language label')

    raw = value.strip()
    if not raw:
        raise PydanticCustomError('language_script_language', 'Invalid language label')

    language, embedded_script = _split_alignment_tag(raw)
    if embedded_script is None:
        language = raw

    info = _index_by_alpha3().get(language) or _index_by_alpha2().get(language.lower())
    if info is not None:
        return info

    info = _index_by_name().get(language) or _index_by_name_casefold().get(language.casefold())
    if info is not None:
        return info

    info = _index_by_bibliographic().get(language.casefold())
    if info is not None:
        return info

    # A macro language or a language family is a valid broad label.  Keep the
    # canonical alpha-3 code and name, but mark it as a family so that
    # :attr:`LanguageScript.broad` can report it without an ISO 639-3 record.
    if language.casefold() in _language_family_names():
        code = language.casefold()
        return _FamilyInfo(None, code, _language_family_names()[code])

    # ``pycountry`` also knows a few aliases that are not present in the
    # indexes above, most notably inverted names.
    try:
        found = pycountry.languages.get(alpha_3=language.lower())
        if found is None:
            found = pycountry.languages.get(bibliographic=language.lower())
    except (KeyError, LookupError):
        found = None
    if found is not None:
        info = _index_by_alpha3().get(found.alpha_3)
        if info is not None:
            return info

    raise PydanticCustomError('language_script_language', 'Invalid language label')


class _FamilyInfo(LanguageInfo):
    """A lightweight ``LanguageInfo`` for an ISO 639-5 language family."""


def _is_broad_language(code: str) -> bool:
    """Return whether ``code`` is a macrolanguage or a language family."""
    if code in _language_family_names():
        return True
    return _language_scopes().get(code, 'I') in {'M', 'S'}


def _resolve_script(value: Any) -> str | None:
    """Resolve an ISO 15924 script code, treating unknown-script sentinels as ``None``."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise PydanticCustomError('language_script_script', 'Invalid script code')

    raw = str(value).strip()
    if not raw or raw.casefold() in _UNKNOWN_SCRIPT_INPUTS:
        return None

    script = raw.capitalize()
    if script in _UNKNOWN_SCRIPT_CODES:
        return None
    if script not in ISO_15924.allowed_values:
        raise PydanticCustomError('language_script_script', 'Invalid ISO 15924 script code')
    return script


def _coerce_language_script_input(value: Any) -> Any:
    """Normalise the accepted Pydantic input forms to a string tag."""
    if isinstance(value, LanguageScript):
        return str(value)
    if isinstance(value, Mapping):
        if 'tag' in value:
            return value['tag']
        language = None
        for key in ('language', 'lang', 'language_code', 'alpha3', 'alpha2', 'name'):
            if key in value:
                language = value[key]
                break
        script = None
        for key in ('script', 'script_code', 'text'):
            if key in value:
                script = value[key]
                break
        if language is None:
            raise PydanticCustomError('language_script_language', 'Invalid language label')
        return str(LanguageScript(language, script))
    if isinstance(value, (tuple, list)):
        if len(value) == 1:
            return str(LanguageScript(value[0]))
        if len(value) == 2:
            return str(LanguageScript(value[0], value[1]))
        raise PydanticCustomError('language_script', 'A language/script value needs one or two items')
    return value


class LanguageScript(str):
    """A language and, optionally, the script used to render it.

    The value is a compact string such as ``cmn-Hans`` or, when the script is
    not known, simply ``cmn``.  Legacy labels are accepted in all the forms
    already supported by the language types: ISO 639-1 alpha-2, ISO 639-3
    alpha-3, ISO 639-2 bibliographic codes and ISO 639-3 names.

    ```py
    from pydantic import BaseModel

    from pydantic_extra_types.language_script import LanguageScript


    class Subtitle(BaseModel):
        tag: LanguageScript


    subtitle = Subtitle(tag='Chinese')
    print(subtitle.tag, subtitle.tag.broad, subtitle.tag.unknown_script)
    # > zho True True
    ```
    """

    _SEPARATOR: ClassVar[str] = '-'

    def __new__(
        cls,
        language: Any = None,
        script: Any = None,
        **kwargs: Any,
    ) -> LanguageScript:
        """Create a language/script tag from a label and an optional script."""
        if language is None and 'tag' in kwargs:
            language = kwargs.pop('tag')
        if script is None and 'script_code' in kwargs:
            script = kwargs.pop('script_code')
        if language is None and 'lang' in kwargs:
            language = kwargs.pop('lang')
        if language is None:
            raise PydanticCustomError('language_script_language', 'Invalid language label')

        if isinstance(language, LanguageScript):
            if script is None:
                return super().__new__(cls, str(language))
            language = str(language)
        elif isinstance(language, Mapping):
            language = _coerce_language_script_input(language)
        elif isinstance(language, (tuple, list)):
            language = _coerce_language_script_input(language)

        if not isinstance(language, str):
            raise PydanticCustomError('language_script_language', 'Invalid language label')

        embedded_script = None
        if script is None:
            language, embedded_script = _split_alignment_tag(language)
        else:
            language, _ = _split_alignment_tag(language)

        info = _resolve_language(language)
        resolved_script = _resolve_script(embedded_script if script is None else script)
        value = info.alpha3 if resolved_script is None else f'{info.alpha3}{cls._SEPARATOR}{resolved_script}'
        return super().__new__(cls, value)

    @classmethod
    def _validate(cls, __input_value: str, /, _: core_schema.ValidationInfo) -> LanguageScript:
        """Validate and normalise a language/script tag from a string."""
        if not isinstance(__input_value, str):
            raise PydanticCustomError('language_script', 'Invalid language/script value')
        return cls(__input_value)

    @classmethod
    def __get_pydantic_core_schema__(
        cls, _: type[Any], __: GetCoreSchemaHandler
    ) -> core_schema.AfterValidatorFunctionSchema:
        """Return a Pydantic CoreSchema for language/script tags."""
        return core_schema.with_info_after_validator_function(
            cls._validate,
            core_schema.no_info_before_validator_function(
                _coerce_language_script_input,
                core_schema.str_schema(strip_whitespace=True),
            ),
            serialization=core_schema.to_string_ser_schema(),
        )

    @classmethod
    def __get_pydantic_json_schema__(
        cls, schema: core_schema.CoreSchema, handler: GetJsonSchemaHandler
    ) -> dict[str, Any]:
        """Return a JSON Schema for language/script tags."""
        json_schema = handler(schema)
        json_schema.update(
            {
                'type': 'string',
                'pattern': r'^[a-z]{3}(-[A-Z][a-z]{3})?$',
                'examples': ['eng', 'cmn-Hans', 'cmn-Hant'],
            }
        )
        return json_schema

    @classmethod
    def align(cls, language: Any, script: Any = None) -> LanguageScript:
        """Alignment entry point for a legacy language label and a script."""
        return cls(language, script)

    @classmethod
    def from_parts(cls, language: Any, script: Any = None) -> LanguageScript:
        """Alias of :meth:`align`."""
        return cls(language, script)

    @property
    def language(self) -> str:
        """The canonical ISO 639-3 alpha-3 language code."""
        return str(self).split(self._SEPARATOR, 1)[0]

    @property
    def alpha3(self) -> str:
        """The canonical ISO 639-3 alpha-3 language code."""
        return self.language

    @property
    def alpha2(self) -> str | None:
        """The ISO 639-1 alpha-2 code, when one exists."""
        return _index_by_alpha3().get(self.language).alpha2 if self.language in _index_by_alpha3() else None

    @property
    def name(self) -> str:
        """The ISO 639-3 language name."""
        info = _index_by_alpha3().get(self.language) or _FamilyInfo(
            None, self.language, _language_family_names()[self.language]
        )
        return info.name

    @property
    def language_name(self) -> str:
        """The ISO 639-3 language name."""
        return self.name

    @property
    def script(self) -> str | None:
        """The ISO 15924 script code, or ``None`` when the script is unknown."""
        parts = str(self).split(self._SEPARATOR, 1)
        return parts[1] if len(parts) == 2 else None

    @property
    def script_code(self) -> str | None:
        """The ISO 15924 script code, or ``None`` when the script is unknown."""
        return self.script

    @property
    def script_name(self) -> str | None:
        """The ISO 15924 script name, or ``None`` when the script is unknown."""
        script = self.script
        if script is None:
            return None
        found = pycountry.scripts.get(alpha_4=script)
        return getattr(found, 'name', None)

    @property
    def broad(self) -> bool:
        """Whether the label is a broad ISO 639 macrolanguage or family."""
        return _is_broad_language(self.language)

    @property
    def is_broad(self) -> bool:
        """Whether the label is a broad ISO 639 macrolanguage or family."""
        return self.broad

    @property
    def unknown_script(self) -> bool:
        """Whether the script was not registered."""
        return self.script is None

    @property
    def has_unknown_script(self) -> bool:
        """Whether the script was not registered."""
        return self.unknown_script

    @property
    def has_script(self) -> bool:
        """Whether an explicit script was registered."""
        return self.script is not None

    @property
    def tag(self) -> str:
        """The compact language/script representation."""
        return str(self)

    @property
    def key(self) -> tuple[str, str | None]:
        """The ``(language, script)`` key used for catalog grouping."""
        return self.language, self.script

    def with_script(self, script: Any) -> LanguageScript:
        """Return a copy of the tag using ``script``."""
        return type(self)(self.language, script)

    def without_script(self) -> LanguageScript:
        """Return a copy of the tag with no script."""
        return type(self)(self.language)

    def matches(self, other: Any, *, ignore_script: bool = False) -> bool:
        """Return whether this tag matches ``other``.

        Args:
            other: Another language/script tag, label or ``(language, script)`` pair.
            ignore_script: Compare only the language part when ``True``.
        """
        try:
            other_tag = other if isinstance(other, LanguageScript) else LanguageScript(other)
        except (PydanticCustomError, ValueError):
            return False
        if ignore_script:
            return self.language == other_tag.language
        return self.key == other_tag.key

    def __repr__(self) -> str:
        return f'{type(self).__name__}({str(self)!r})'


def _as_track_ref(value: Any, source: str | None = None, track_number: int | str | None = None) -> TrackRef:
    """Coerce the accepted track reference forms into a :class:`TrackRef`."""
    if isinstance(value, TrackRef):
        return value
    if isinstance(value, SubtitleTrack):
        return value.track_ref
    if isinstance(value, Mapping):
        source = value.get('source', source)
        track_number = value.get('track_number', value.get('track_no', value.get('number', track_number)))
    elif isinstance(value, (tuple, list)):
        if len(value) != 2:
            raise ValueError('A track reference needs a source and a track number')
        source, track_number = value
    elif isinstance(value, str) and track_number is None:
        text = value.strip()
        if ':' in text:
            source_text, number_text = text.rsplit(':', 1)
            source, track_number = source_text, number_text
        elif '/' in text:
            source_text, number_text = text.rsplit('/', 1)
            source, track_number = source_text, number_text
        elif source is None:
            raise ValueError('A track reference needs a source and a track number')
    elif isinstance(value, int) and track_number is None:
        track_number = value

    if source is None or track_number is None:
        raise ValueError('A track reference needs a source and a track number')
    return TrackRef(str(source), int(track_number))


@dataclass(frozen=True, order=True)
class TrackRef:
    """The identity of a registered track: its source and track number."""

    source: str
    track_number: int

    @property
    def number(self) -> int:
        """The track number."""
        return self.track_number

    @property
    def id(self) -> tuple[str, int]:
        """The ``(source, track_number)`` pair."""
        return self.source, self.track_number

    def __iter__(self):
        return iter(self.id)


_UNSET = object()


@dataclass(frozen=True, init=False)
class SubtitleTrack:
    """A subtitle track registered from a manifest.

    A track is identified by ``(source, track_number)``.  Track numbers are
    intentionally not unique on their own: manifests from different sources
    can all use track number ``1``.
    """

    source: str
    track_number: int
    tag: LanguageScript
    has_source: bool

    def __init__(
        self,
        source: Any = None,
        track_number: int | str | None = None,
        language: Any = None,
        script: Any = None,
        *,
        tag: Any = None,
        has_source: Any = _UNSET,
        has_subtitle: Any = _UNSET,
        has_subtitle_source: Any = _UNSET,
        has_original: Any = _UNSET,
        subtitle_source: Any = _UNSET,
        original_subtitle: Any = _UNSET,
        present: Any = _UNSET,
        missing: Any = _UNSET,
        track_no: int | str | None = None,
        number: int | str | None = None,
        **kwargs: Any,
    ) -> None:
        if source is None and 'origin' in kwargs:
            source = kwargs['origin']
        if tag is not None and language is None:
            language = tag
        if language is None and 'language_label' in kwargs:
            language = kwargs['language_label']
        if language is None:
            raise ValueError('A subtitle track needs a language label')
        if track_number is None:
            track_number = track_no if track_no is not None else number
        if track_number is None:
            raise ValueError('A subtitle track needs a track number')

        source_present = _UNSET
        for candidate in (has_source, has_subtitle, has_subtitle_source, has_original, present):
            if candidate is not _UNSET:
                source_present = bool(candidate)
                break
        if missing is not _UNSET:
            source_present = not bool(missing)

        for candidate in (subtitle_source, original_subtitle):
            if candidate is not _UNSET:
                source_present = candidate is not None
                break
        if source_present is _UNSET:
            source_present = True

        if source is None:
            raise ValueError('A subtitle track needs a source')
        track_tag = (
            language if isinstance(language, LanguageScript) and script is None else LanguageScript(language, script)
        )

        object.__setattr__(self, 'source', str(source))
        object.__setattr__(self, 'track_number', int(track_number))
        object.__setattr__(self, 'tag', track_tag)
        object.__setattr__(self, 'has_source', bool(source_present))

    @property
    def language(self) -> str:
        """The adopted ISO 639-3 language code."""
        return self.tag.language

    @property
    def script(self) -> str | None:
        """The adopted ISO 15924 script code, or ``None``."""
        return self.tag.script

    @property
    def track_ref(self) -> TrackRef:
        """The identity of this track."""
        return TrackRef(self.source, self.track_number)

    @property
    def language_code(self) -> str:
        """The registered ISO 639-3 language code."""
        return self.language

    @property
    def script_code(self) -> str | None:
        """The registered ISO 15924 script code, or ``None``."""
        return self.script

    @property
    def declaration(self) -> LanguageScript:
        """The tag as it appeared in the original manifest."""
        return self.tag

    @property
    def has_original(self) -> bool:
        """Whether the original subtitle asset was preserved."""
        return self.has_source

    @property
    def has_subtitle_source(self) -> bool:
        """Whether the original subtitle asset was preserved."""
        return self.has_source

    @property
    def track_id(self) -> tuple[str, int]:
        """The ``(source, track_number)`` pair."""
        return self.source, self.track_number

    @property
    def id(self) -> tuple[str, int]:
        """The ``(source, track_number)`` pair."""
        return self.track_id

    @property
    def number(self) -> int:
        """The track number."""
        return self.track_number

    @property
    def broad(self) -> bool:
        """Whether the declared label is broad (for example a macrolanguage)."""
        return self.tag.broad

    @property
    def unknown_script(self) -> bool:
        """Whether the declared script is unknown."""
        return self.tag.unknown_script

    @property
    def missing_source(self) -> bool:
        """Whether the original subtitle asset was not preserved."""
        return not self.has_source

    @property
    def declared_tag(self) -> LanguageScript:
        """The tag as it appeared in the original manifest."""
        return self.tag

    def with_tag(self, tag: Any) -> SubtitleTrack:
        """Return a copy of this track carrying ``tag``."""
        return type(self)(
            self.source,
            self.track_number,
            tag,
            has_source=self.has_source,
        )

    @classmethod
    def missing(cls, source: Any, track_number: int | str, language: Any, script: Any = None) -> SubtitleTrack:
        """Create a track whose subtitle original was not preserved."""
        return cls(source, track_number, language, script, has_source=False)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SubtitleTrack):
            return NotImplemented
        return (
            self.source == other.source
            and self.track_number == other.track_number
            and self.tag == other.tag
            and self.has_source == other.has_source
        )

    def __hash__(self) -> int:
        return hash((self.source, self.track_number, self.tag, self.has_source))

    def __repr__(self) -> str:
        suffix = '' if self.has_source else ', has_source=False'
        return f'{type(self).__name__}({self.source!r}, {self.track_number}, {str(self.tag)!r}{suffix})'

    @classmethod
    def _parse_value(cls, value: Any) -> SubtitleTrack:
        """Build a track from the accepted Pydantic input forms."""
        if isinstance(value, SubtitleTrack):
            return value
        if isinstance(value, Mapping):
            return cls(**value)
        if isinstance(value, (tuple, list)):
            return cls(*value)
        raise PydanticCustomError('subtitle_track', 'Input should be a subtitle track')

    @classmethod
    def __get_pydantic_core_schema__(
        cls, _: type[Any], __: GetCoreSchemaHandler
    ) -> core_schema.PlainValidatorFunctionSchema:
        """Return a Pydantic CoreSchema for subtitle tracks."""
        return core_schema.no_info_plain_validator_function(
            cls._parse_value,
            serialization=core_schema.plain_serializer_function_ser_schema(
                lambda value: {
                    'source': value.source,
                    'track_number': value.track_number,
                    'tag': str(value.tag),
                    'has_source': value.has_source,
                },
                return_schema=core_schema.dict_schema(),
            ),
        )


@dataclass(frozen=True, init=False)
class AlignmentReceipt:
    """A depository receipt proving a track's actual language/script.

    ``language`` is a refinement code permitted for the track's original
    label.  ``shares_with`` optionally names the track whose original subtitle
    is shared; when omitted, the receipt itself is treated as the proof and
    the track is aligned by its resolved language and script.
    """

    track: TrackRef
    tag: LanguageScript
    shares_with: TrackRef | None

    def __init__(
        self,
        track: Any = None,
        language: Any = None,
        script: Any = None,
        *,
        shares_with: Any = None,
        source: Any = None,
        track_number: int | str | None = None,
        track_no: int | str | None = None,
        number: int | str | None = None,
        tag: Any = None,
        refines: Any = None,
        proves: Any = None,
        shared_with: Any = None,
        **kwargs: Any,
    ) -> None:
        if track is None and 'track_ref' in kwargs:
            track = kwargs['track_ref']
        if language is None and 'language_label' in kwargs:
            language = kwargs['language_label']
        if tag is not None and language is None:
            language = tag
        if language is None:
            raise ValueError('An alignment receipt needs a language')
        if track_number is None:
            track_number = track_no if track_no is not None else number
        track_ref = _as_track_ref(track, source, track_number)

        if shares_with is None:
            shares_with = proves if proves is not None else shared_with
        if shares_with is not None:
            shares_with = _as_track_ref(shares_with)
        if refines is not None and refines is not shares_with:
            # ``refines`` is accepted as a synonym for the proven target.
            shares_with = _as_track_ref(refines) if not isinstance(refines, TrackRef) else refines

        receipt_tag = (
            language if isinstance(language, LanguageScript) and script is None else LanguageScript(language, script)
        )
        object.__setattr__(self, 'track', track_ref)
        object.__setattr__(self, 'tag', receipt_tag)
        object.__setattr__(self, 'shares_with', shares_with)

    @property
    def language(self) -> str:
        """The refined ISO 639-3 language code."""
        return self.tag.language

    @property
    def script(self) -> str | None:
        """The refined ISO 15924 script code."""
        return self.tag.script

    @property
    def refinement(self) -> LanguageScript:
        """The refined language/script tag."""
        return self.tag

    @property
    def source(self) -> str:
        """The source of the receipt's track."""
        return self.track.source

    @property
    def track_number(self) -> int:
        """The number of the receipt's track."""
        return self.track.track_number

    @property
    def shares_with_ref(self) -> TrackRef | None:
        """Alias of :attr:`shares_with`."""
        return self.shares_with

    def __repr__(self) -> str:
        shared = '' if self.shares_with is None else f', shares_with={self.shares_with!r}'
        return f'{type(self).__name__}({self.track!r}, {str(self.tag)!r}{shared})'

    @classmethod
    def _parse_value(cls, value: Any) -> AlignmentReceipt:
        """Build a receipt from the accepted Pydantic input forms."""
        if isinstance(value, AlignmentReceipt):
            return value
        if isinstance(value, Mapping):
            return cls(**value)
        if isinstance(value, (tuple, list)):
            return cls(*value)
        raise PydanticCustomError('alignment_receipt', 'Input should be an alignment receipt')

    @classmethod
    def __get_pydantic_core_schema__(
        cls, _: type[Any], __: GetCoreSchemaHandler
    ) -> core_schema.PlainValidatorFunctionSchema:
        """Return a Pydantic CoreSchema for alignment receipts."""
        return core_schema.no_info_plain_validator_function(
            cls._parse_value,
            serialization=core_schema.plain_serializer_function_ser_schema(
                lambda value: {
                    'track': {'source': value.track.source, 'track_number': value.track.track_number},
                    'tag': str(value.tag),
                    'shares_with': None
                    if value.shares_with is None
                    else {'source': value.shares_with.source, 'track_number': value.shares_with.track_number},
                },
                return_schema=core_schema.dict_schema(),
            ),
        )


class SubtitleStatus(str, Enum):
    """The state of a catalog entry."""

    RESOLVED = 'resolved'
    BROAD_LABEL = 'broad_label'
    UNKNOWN_SCRIPT = 'unknown_script'
    MISSING_SOURCE = 'missing_source'

    # Convenient short aliases.
    BROAD = 'broad_label'
    UNKNOWN = 'unknown_script'
    MISSING = 'missing_source'


@dataclass(frozen=True)
class CatalogEntry:
    """One current subtitle entry in the exported catalog."""

    tracks: tuple[SubtitleTrack, ...]
    tag: LanguageScript

    @property
    def language(self) -> str:
        """The adopted ISO 639-3 language code."""
        return self.tag.language

    @property
    def script(self) -> str | None:
        """The adopted ISO 15924 script code, or ``None``."""
        return self.tag.script

    @property
    def track_refs(self) -> tuple[TrackRef, ...]:
        """The identities of all tracks represented by this entry."""
        return tuple(track.track_ref for track in self.tracks)

    @property
    def refs(self) -> tuple[TrackRef, ...]:
        """Alias of :attr:`track_refs`."""
        return self.track_refs

    @property
    def sources(self) -> tuple[str, ...]:
        """The sources of all tracks represented by this entry."""
        return tuple(track.source for track in self.tracks)

    @property
    def track_numbers(self) -> tuple[int, ...]:
        """The track numbers of all tracks represented by this entry."""
        return tuple(track.track_number for track in self.tracks)

    @property
    def declarations(self) -> dict[TrackRef, LanguageScript]:
        """The original, unrefined tags of the tracks in this entry."""
        return {track.track_ref: track.tag for track in self.tracks}

    @property
    def original_tags(self) -> tuple[LanguageScript, ...]:
        """The original, unrefined tags of the tracks in this entry."""
        return tuple(track.tag for track in self.tracks)

    @property
    def declared(self) -> dict[TrackRef, LanguageScript]:
        """Alias of :attr:`declarations`."""
        return self.declarations

    @property
    def adopted_tag(self) -> LanguageScript:
        """The language/script actually adopted by this entry."""
        return self.tag

    @property
    def adopted_language(self) -> str:
        """The language code actually adopted by this entry."""
        return self.language

    @property
    def adopted_script(self) -> str | None:
        """The script code actually adopted by this entry."""
        return self.script

    @property
    def refined(self) -> bool:
        """Whether any track was refined away from its original declaration."""
        return any(track.tag != self.tag for track in self.tracks)

    @property
    def broad_declarations(self) -> tuple[TrackRef, ...]:
        """The tracks whose original declaration was a broad label."""
        return tuple(track.track_ref for track in self.tracks if track.broad)

    @property
    def unknown_script_declarations(self) -> tuple[TrackRef, ...]:
        """The tracks whose original declaration had an unknown script."""
        return tuple(track.track_ref for track in self.tracks if track.unknown_script)

    @property
    def missing_source_declarations(self) -> tuple[TrackRef, ...]:
        """The tracks whose original subtitle asset was not preserved."""
        return tuple(track.track_ref for track in self.tracks if track.missing_source)

    @property
    def broad_label(self) -> bool:
        """Whether the adopted language is a broad label."""
        return self.tag.broad

    @property
    def is_broad(self) -> bool:
        """Whether the adopted language is a broad label."""
        return self.broad_label

    @property
    def unknown_script(self) -> bool:
        """Whether the adopted script is unknown."""
        return self.tag.unknown_script

    @property
    def missing_source(self) -> bool:
        """Whether this entry represents a subtitle item without an original."""
        return not self.tracks[0].has_source

    @property
    def has_source(self) -> bool:
        """Whether this entry represents a preserved subtitle original."""
        return not self.missing_source

    @property
    def status(self) -> SubtitleStatus:
        """The most salient state of this entry."""
        if self.missing_source:
            return SubtitleStatus.MISSING_SOURCE
        if self.broad_label:
            return SubtitleStatus.BROAD_LABEL
        if self.unknown_script:
            return SubtitleStatus.UNKNOWN_SCRIPT
        return SubtitleStatus.RESOLVED

    @property
    def state(self) -> SubtitleStatus:
        """Alias of :attr:`status`."""
        return self.status

    @property
    def kind(self) -> str:
        """The status as a plain string."""
        return self.status.value

    @property
    def flags(self) -> tuple[SubtitleStatus, ...]:
        """All applicable non-resolved states, in a stable order."""
        flags = []
        if self.broad_label:
            flags.append(SubtitleStatus.BROAD_LABEL)
        if self.unknown_script:
            flags.append(SubtitleStatus.UNKNOWN_SCRIPT)
        if self.missing_source:
            flags.append(SubtitleStatus.MISSING_SOURCE)
        return tuple(flags)

    @property
    def key(self) -> tuple[str, str | None, bool]:
        """The grouping key: language, script and missing-source state."""
        return self.language, self.script, self.missing_source

    def __contains__(self, track: object) -> bool:
        if isinstance(track, TrackRef):
            return track in self.track_refs
        if isinstance(track, SubtitleTrack):
            return track.track_ref in self.track_refs
        if isinstance(track, (tuple, list)) and len(track) == 2:
            return _as_track_ref(track) in self.track_refs
        return False

    def __len__(self) -> int:
        return len(self.tracks)

    def __iter__(self):
        return iter(self.tracks)

    def __repr__(self) -> str:
        return f'{type(self).__name__}({str(self.tag)!r}, tracks={len(self.tracks)}, status={self.status.value!r})'

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON friendly representation of the entry."""
        return {
            'language': self.language,
            'script': self.script,
            'tag': str(self.tag),
            'status': self.status.value,
            'flags': [flag.value for flag in self.flags],
            'broad_label': self.broad_label,
            'unknown_script': self.unknown_script,
            'missing_source': self.missing_source,
            'declarations': {str(ref): str(tag) for ref, tag in self.declarations.items()},
            'broad_declarations': [str(ref) for ref in self.broad_declarations],
            'unknown_script_declarations': [str(ref) for ref in self.unknown_script_declarations],
            'missing_source_declarations': [str(ref) for ref in self.missing_source_declarations],
            'tracks': [
                {
                    'source': track.source,
                    'track_number': track.track_number,
                    'tag': str(track.tag),
                    'has_source': track.has_source,
                }
                for track in self.tracks
            ],
        }

    to_dict = as_dict


def _normalise_refinement_values(values: Any) -> tuple[LanguageScript, ...]:
    """Normalise one refinement specification to a tuple of tags."""
    if values is None:
        return ()
    if isinstance(values, (str, LanguageScript, Mapping)):
        values = (values,)
    result = []
    for value in values:
        try:
            result.append(value if isinstance(value, LanguageScript) else LanguageScript(value))
        except (PydanticCustomError, ValueError) as e:
            raise ValueError(f'Invalid refinement {value!r}') from e
    return tuple(result)


class SubtitleCatalog:
    """A catalog of registered subtitle tracks aligned by language and script.

    Registration preserves each track's original declaration.  Entries are
    grouped by the language and script actually adopted, so ``cmn-Hans`` and
    ``cmn-Hant`` remain separate.  A broad label with an unknown script is not
    collapsed into a more specific entry; a receipt can refine it explicitly,
    after which the declaration is still available through
    :attr:`declarations` and :meth:`declared_tag`.
    """

    def __init__(
        self,
        refinements: Mapping[Any, Any] | None = None,
        tracks: Iterable[SubtitleTrack] = (),
        receipts: Iterable[AlignmentReceipt] = (),
    ) -> None:
        self._refinements: dict[tuple[str, str | None], tuple[LanguageScript, ...]] = {}
        self._tracks: dict[TrackRef, SubtitleTrack] = {}
        self._effective: dict[TrackRef, LanguageScript] = {}
        self._receipts: list[AlignmentReceipt] = []
        if refinements:
            for label, values in refinements.items():
                try:
                    tag = label if isinstance(label, LanguageScript) else LanguageScript(label)
                except (PydanticCustomError, ValueError) as e:
                    raise ValueError(f'Invalid refinement label {label!r}') from e
                self._refinements[tag.key] = _normalise_refinement_values(values)
        for track in tracks:
            self.register(track)
        for receipt in receipts:
            self.apply_receipt(receipt)

    @property
    def refinements(self) -> dict[tuple[str, str | None], tuple[LanguageScript, ...]]:
        """The allowed refinement codes, keyed by the original language/script tag."""
        return dict(self._refinements)

    @property
    def tracks(self) -> tuple[SubtitleTrack, ...]:
        """All registered tracks."""
        return tuple(self._tracks.values())

    @property
    def receipts(self) -> tuple[AlignmentReceipt, ...]:
        """All applied receipts."""
        return tuple(self._receipts)

    @property
    def declarations(self) -> dict[TrackRef, LanguageScript]:
        """All original declarations, keyed by track identity."""
        return {ref: track.tag for ref, track in self._tracks.items()}

    def register(
        self,
        track: Any = None,
        track_number: int | str | None = None,
        language: Any = None,
        script: Any = None,
        *,
        source: Any = None,
        has_source: Any = _UNSET,
        **kwargs: Any,
    ) -> SubtitleCatalog:
        """Register one track and return ``self``."""
        if track is None and 'track_ref' in kwargs:
            track = kwargs.pop('track_ref')
        if not isinstance(track, SubtitleTrack):
            if isinstance(track, Mapping):
                track = SubtitleTrack(**track)
            elif isinstance(track, (tuple, list)) and language is None:
                if len(track) < 3:
                    raise ValueError('A track needs a source, track number and language')
                track = SubtitleTrack(*track)
            elif isinstance(track, TrackRef) and language is not None:
                track = SubtitleTrack(
                    track.source, track.track_number, language, script, has_source=has_source, **kwargs
                )
            else:
                track = SubtitleTrack(
                    track if track is not None else source,
                    track_number,
                    language,
                    script,
                    has_source=has_source,
                    **kwargs,
                )
        ref = track.track_ref
        existing = self._tracks.get(ref)
        if existing is not None:
            if existing == track:
                return self
            raise ValueError(f'A track is already registered for {ref!r}')
        self._tracks[ref] = track
        self._effective[ref] = track.tag
        return self

    add = register
    add_track = register

    def register_many(self, tracks: Iterable[SubtitleTrack]) -> SubtitleCatalog:
        """Register several tracks and return ``self``."""
        for track in tracks:
            self.register(track)
        return self

    def track(self, ref: Any) -> SubtitleTrack:
        """Return the registered track for ``ref``."""
        return self._tracks[_as_track_ref(ref)]

    get_track = track

    def declared_tag(self, ref: Any) -> LanguageScript:
        """Return the original declaration for ``ref``."""
        return self.track(ref).tag

    original_tag = declared_tag
    declaration = declared_tag

    def tag(self, ref: Any) -> LanguageScript:
        """Return the currently adopted tag for ``ref``."""
        return self._effective[_as_track_ref(ref)]

    effective_tag = tag

    def apply_receipt(
        self,
        receipt: AlignmentReceipt | Any = None,
        language: Any = None,
        script: Any = None,
        *,
        track: Any = None,
        shares_with: Any = None,
        source: Any = None,
        track_number: int | str | None = None,
    ) -> CatalogEntry:
        """Apply an alignment receipt and return the resulting entry."""
        if not isinstance(receipt, AlignmentReceipt):
            if track is None and receipt is not None:
                track = receipt
            receipt = AlignmentReceipt(
                track,
                language,
                script,
                shares_with=shares_with,
                source=source,
                track_number=track_number,
            )
        current_track = self._tracks.get(receipt.track)
        if current_track is None:
            raise ValueError(f'No track is registered for {receipt.track!r}')

        original_tag = self._effective[receipt.track]
        refined_tag = receipt.tag
        if receipt.shares_with is not None:
            shared = self._tracks.get(receipt.shares_with)
            if shared is None:
                raise ValueError(f'No track is registered for {receipt.shares_with!r}')
            if receipt.shares_with == receipt.track:
                raise ValueError('A receipt cannot prove a track shares an original with itself')
            if shared.missing_source:
                raise ValueError('A missing subtitle cannot prove a shared original')
            shared_tag = self._effective[receipt.shares_with]
            if refined_tag.script is None and shared_tag.script is not None:
                refined_tag = LanguageScript(refined_tag.language, shared_tag.script)
            if shared_tag != refined_tag:
                raise ValueError(
                    f'The receipt resolves to {refined_tag!r} but {receipt.shares_with!r} '
                    f'is registered as {shared_tag!r}'
                )
        elif refined_tag.script is None and original_tag.script is not None:
            refined_tag = LanguageScript(refined_tag.language, original_tag.script)
        if refined_tag.language == original_tag.language and refined_tag.script is None:
            refined_tag = original_tag

        self._check_refinement(current_track.tag, refined_tag)

        previous = self._effective[receipt.track]
        if previous != current_track.tag and previous != refined_tag:
            raise ValueError(f'{receipt.track!r} has already been refined to {previous!r}')

        if current_track.missing_source and refined_tag != current_track.tag:
            raise ValueError('A subtitle item without an original cannot adopt a refined language or script')
        self._effective[receipt.track] = refined_tag
        self._receipts.append(receipt)
        return self.entry(receipt.track)

    add_receipt = apply_receipt
    align = apply_receipt

    def _check_refinement(self, original: LanguageScript, refined: LanguageScript) -> None:
        """Validate a refinement against the depository's allowed codes."""
        if original.key == refined.key:
            return
        allowed = self._refinements.get(original.key)
        if allowed is None:
            allowed = self._refinements.get((original.language, None))
        if allowed is None:
            if self._refinements and refined.language != original.language:
                raise ValueError(f'No refinement codes are allowed for {original!r}')
            return
        for candidate in allowed:
            if candidate.language == refined.language and (
                candidate.script is None or candidate.script == refined.script
            ):
                return
        raise ValueError(f'{refined!r} is not an allowed refinement of {original!r}')

    @property
    def entries(self) -> tuple[CatalogEntry, ...]:
        """The current catalog entries, grouped by adopted language and script."""
        groups: dict[tuple[str, str | None, bool], list[SubtitleTrack]] = {}
        for ref, track in self._tracks.items():
            tag = self._effective[ref]
            key = (tag.language, tag.script, not track.has_source)
            groups.setdefault(key, []).append(track)

        entries = []
        for (_, _, missing), group_tracks in groups.items():
            ordered = tuple(sorted(group_tracks, key=lambda item: (item.source, item.track_number)))
            tag = self._effective[ordered[0].track_ref]
            entries.append(CatalogEntry(ordered, tag))
        entries.sort(key=lambda entry: (entry.language, entry.script or '', entry.missing_source, entry.track_refs))
        return tuple(entries)

    def entry(self, ref: Any) -> CatalogEntry:
        """Return the current entry containing ``ref``."""
        track_ref = _as_track_ref(ref)
        if track_ref not in self._tracks:
            raise KeyError(track_ref)
        for entry in self.entries:
            if track_ref in entry:
                return entry
        raise KeyError(track_ref)  # pragma: no cover

    entry_for = entry

    def find(self, language: Any, script: Any = _UNSET) -> tuple[CatalogEntry, ...]:
        """Return entries matching a language and, optionally, a script."""
        wanted = LanguageScript(language, None if script is _UNSET else script)
        return tuple(entry for entry in self.entries if entry.tag == wanted)

    def entry_by_tag(self, tag: Any) -> CatalogEntry | None:
        """Return the first entry whose adopted tag is ``tag``."""
        wanted = tag if isinstance(tag, LanguageScript) else LanguageScript(tag)
        for entry in self.entries:
            if entry.tag == wanted:
                return entry
        return None

    @property
    def missing(self) -> tuple[CatalogEntry, ...]:
        """Entries whose subtitle original was not preserved."""
        return tuple(entry for entry in self.entries if entry.missing_source)

    @property
    def broad(self) -> tuple[CatalogEntry, ...]:
        """Entries still carrying a broad language label."""
        return tuple(entry for entry in self.entries if entry.broad_label)

    @property
    def unknown_script(self) -> tuple[CatalogEntry, ...]:
        """Entries whose adopted script is unknown."""
        return tuple(entry for entry in self.entries if entry.unknown_script)

    def export(self) -> list[dict[str, Any]]:
        """Return the current catalog as a list of dictionaries."""
        return [entry.as_dict() for entry in self.entries]

    as_dict = export
    to_dict = export

    @property
    def resolved(self) -> tuple[CatalogEntry, ...]:
        """Entries with an explicit non-broad language and a known script."""
        return tuple(entry for entry in self.entries if entry.status is SubtitleStatus.RESOLVED)

    def __iter__(self):
        return iter(self.entries)

    def __len__(self) -> int:
        return len(self.entries)

    def __getitem__(self, ref: Any) -> CatalogEntry:
        return self.entry(ref)

    def __contains__(self, ref: Any) -> bool:
        try:
            return _as_track_ref(ref) in self._tracks
        except (TypeError, ValueError):
            return False


def align_tracks(
    tracks: Iterable[SubtitleTrack],
    *,
    refinements: Mapping[Any, Any] | None = None,
    receipts: Iterable[AlignmentReceipt] = (),
) -> tuple[CatalogEntry, ...]:
    """Register tracks, apply receipts and return the aligned catalog entries."""
    catalog = SubtitleCatalog(refinements=refinements)
    catalog.register_many(tracks)
    for receipt in receipts:
        catalog.apply_receipt(receipt)
    return catalog.entries


align = align_tracks
align_subtitles = align_tracks


def align_language_script(language: Any, script: Any = None) -> LanguageScript:
    """Align a legacy language label with a script code."""
    return LanguageScript(language, script)


# The names below are deliberately kept as aliases: they make the intent of
# the alignment layer discoverable without duplicating the implementation.
LanguageTag = LanguageScript
LanguageScriptTag = LanguageScript
ScriptedLanguage = LanguageScript
ScriptTag = LanguageScript
RegisteredTrack = SubtitleTrack
Track = SubtitleTrack
SubtitleReceipt = AlignmentReceipt
Receipt = AlignmentReceipt
SubtitleEntry = CatalogEntry
Entry = CatalogEntry
SubtitleCatalogue = SubtitleCatalog
Catalogue = SubtitleCatalog
TrackCatalog = SubtitleCatalog
Catalog = SubtitleCatalog
TrackStatus = SubtitleStatus
AlignmentStatus = SubtitleStatus


__all__ = [
    'AlignmentReceipt',
    'AlignmentStatus',
    'CatalogEntry',
    'Catalog',
    'Catalogue',
    'Entry',
    'LanguageScript',
    'LanguageScriptTag',
    'LanguageTag',
    'Receipt',
    'RegisteredTrack',
    'ScriptedLanguage',
    'ScriptTag',
    'SubtitleCatalog',
    'SubtitleCatalogue',
    'SubtitleEntry',
    'SubtitleReceipt',
    'SubtitleStatus',
    'SubtitleTrack',
    'Track',
    'TrackCatalog',
    'TrackRef',
    'TrackStatus',
    'align',
    'align_language_script',
    'align_subtitles',
    'align_tracks',
]
