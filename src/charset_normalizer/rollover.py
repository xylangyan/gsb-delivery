"""Optional encoding rollover entry point for local HTML batches.

This module implements the "换卷" (volume rollover) workflow described by the
local HTML handover procedure:

* The originating encoding is supplied by the delivery note
  (``source_encoding``). It is never guessed by this entry point.
* Every body character is carried over one by one: candidates are produced
  with strict codecs only. Encoding failures are reported with the exact
  character / original byte; ``"?`` substitution and entity rewriting are
  never used to work around an encoding limit.
* Only the declaration sites explicitly selected as modifiable are relabelled
  (by default the first real ``<meta charset>`` inside ``<head>``; HTML
  comments are never treated as a formal declaration).
* Regions listed as protected are spliced back as their original bytes and
  independently verified in the finished product.
* Every candidate is re-read from the produced bytes by both reading
  stations:

  1. :func:`read_with_normalizer_station` -- the stock Charset Normalizer
     declaration lookup (:func:`charset_normalizer.utils.any_specified_encoding`,
     which also sees declarations left inside leading comments);
  2. :func:`read_with_head_meta_station` -- the strict reader that only
     considers the first actual ``<meta charset>`` in ``<head>`` and ignores
     HTML comments.

  A candidate is accepted only when each station finds a declaration that is
  equivalent (same Python codec) to the candidate target and recovers the
  exact original body. Candidates are tried in the caller's order; the first
  accepted one is the only volume that gets published. When every allowed
  target is incompatible, :class:`RolloverResult` carries a per-candidate
  report pointing at the offending original byte, declaration or body.

The ordinary :func:`charset_normalizer.detect` legacy entry point and the
``normalizer`` CLI detect/normalize behaviour are intentionally untouched.

Basic usage::

    from charset_normalizer.rollover import rollover

    result = rollover(
        page_bytes,
        source_encoding="windows-1252",
        target_encodings=["utf-8", "iso-8859-1", "windows-1252"],
        protected_regions=[b"<!-- charset=windows-1252 -->"],
    )
    if result.ok:
        published = result.data
    else:
        raise result.error
"""

from __future__ import annotations

import codecs
import hashlib
import os
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .utils import any_specified_encoding, iana_name

__all__ = (
    "Region",
    "DeclarationSite",
    "StationReading",
    "CandidateAttempt",
    "RolloverResult",
    "RolloverError",
    "RolloverConfigError",
    "canonical_codec",
    "find_html_comments",
    "find_head_meta_charset",
    "list_head_meta_charsets",
    "read_with_normalizer_station",
    "read_with_meta_station",
    "read_with_head_meta_station",
    "read_two_stations",
    "extract_body",
    "rollover",
    "rollover_bytes",
    "rollover_file",
    "rollover_path",
    "rollover_or_raise",
    "rollover_html",
    "rollover_charset",
    "transcode_html",
    "transcode",
    "convert_html_encoding",
    "convert_encoding",
    "reencode",
    "change_encoding",
)

_TOKEN_RE = re.compile(rb"[A-Za-z0-9_\-]+")
_COMMENT_RE = re.compile(rb"<!--.*?-->", re.DOTALL)
_HEAD_OPEN_RE = re.compile(rb"<head(?:\s[^<>]*)?>", re.IGNORECASE)
_HEAD_CLOSE_RE = re.compile(rb"</head\s*>", re.IGNORECASE)
_BODY_OPEN_RE = re.compile(rb"<body(?:\s[^<>]*)?>", re.IGNORECASE)
_META_START_RE = re.compile(rb"<meta(?=[\s/>])", re.IGNORECASE)
_CHARSET_VALUE_RE = re.compile(
    rb"""charset\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'<>`/]+))""",
    re.IGNORECASE,
)
_BODY_RE = re.compile(r"<body(?:\s[^<>]*)?>(.*)</body\s*>", re.IGNORECASE | re.DOTALL)

_STATION_NORMALIZER = "charset_normalizer.any_specified_encoding"
_STATION_HEAD_META = "head_meta_first_charset_ignoring_comments"


class RolloverConfigError(ValueError):
    """Raised when a rollover entry is misconfigured (bad specs, unknown codec)."""


class RolloverError(RuntimeError):
    """Raised by :func:`rollover_or_raise` when no candidate is acceptable."""

    def __init__(self, result: "RolloverResult"):
        self.result = result
        super().__init__(result.message)


@dataclass(frozen=True)
class Region:
    """A byte interval that must be copied into the product verbatim."""

    start: int
    end: int
    label: str = ""

    @property
    def span(self) -> tuple[int, int]:
        return (self.start, self.end)

    def slice(self, data: bytes | bytearray) -> bytes:
        return bytes(data[self.start : self.end])

    def sha256(self, data: bytes | bytearray) -> str:
        return hashlib.sha256(self.slice(data)).hexdigest()

    def to_dict(self, data: bytes | bytearray | None = None) -> dict[str, Any]:
        item: dict[str, Any] = {
            "start": self.start,
            "end": self.end,
            "length": self.end - self.start,
            "label": self.label,
        }
        if data is not None:
            item["sha256"] = self.sha256(data)
            item["bytes_hex"] = self.slice(data).hex()
        return item


@dataclass(frozen=True)
class DeclarationSite:
    """A charset value span found on a real ``<meta>`` tag in ``<head>``."""

    value_start: int
    value_end: int
    raw_value: str
    canonical: str | None
    tag_start: int
    tag_end: int
    attribute: str

    @property
    def span(self) -> tuple[int, int]:
        return (self.value_start, self.value_end)

    def to_dict(self) -> dict[str, Any]:
        return {
            "value_start": self.value_start,
            "value_end": self.value_end,
            "raw_declaration": self.raw_value,
            "canonical_encoding": self.canonical,
            "meta_tag_start": self.tag_start,
            "meta_tag_end": self.tag_end,
            "located_in": self.attribute,
        }


@dataclass
class StationReading:
    """What one reading station actually found in a finished page."""

    station: str
    declaration_raw: str | None
    encoding: str | None
    text: str | None = None
    decode_error: str | None = None
    decode_error_position: int | None = None

    @property
    def decoded_ok(self) -> bool:
        return self.text is not None and self.decode_error is None

    def body(self) -> str | None:
        if self.text is None:
            return None
        return extract_body(self.text)

    def to_dict(self, include_text: bool = False) -> dict[str, Any]:
        item: dict[str, Any] = {
            "station": self.station,
            "declaration_found": self.declaration_raw,
            "encoding_used": self.encoding,
            "decoded": self.decoded_ok,
            "decode_error": self.decode_error,
            "decode_error_position": self.decode_error_position,
            "body": self.body(),
        }
        if include_text:
            item["full_text"] = self.text
        return item


@dataclass
class CandidateAttempt:
    """One ordered target-encoding trial."""

    index: int
    target: str
    target_canonical: str
    accepted: bool = False
    stage: str | None = None
    message: str = ""
    detail: dict[str, Any] = field(default_factory=dict)
    product: bytes | None = None
    product_sha256: str | None = None
    protected_verified: bool = False
    station_a: StationReading | None = None
    station_b: StationReading | None = None

    def to_dict(self, include_product_text: bool = False) -> dict[str, Any]:
        return {
            "index": self.index,
            "target_encoding": self.target,
            "target_canonical": self.target_canonical,
            "accepted": self.accepted,
            "rejected_at": self.stage,
            "message": self.message,
            "detail": self.detail,
            "product_length": len(self.product) if self.product is not None else None,
            "product_sha256": self.product_sha256,
            "protected_regions_verified": self.protected_verified,
            "station_normalizer": (
                self.station_a.to_dict(include_text=include_product_text)
                if self.station_a is not None
                else None
            ),
            "station_head_meta": (
                self.station_b.to_dict(include_text=include_product_text)
                if self.station_b is not None
                else None
            ),
        }


@dataclass
class RolloverResult:
    """Outcome of an ordered rollover trial."""

    ok: bool
    message: str
    source_encoding: str
    source_canonical: str
    targets: list[str]
    attempts: list[CandidateAttempt]
    regions: list[Region]
    sites: list[DeclarationSite]
    selected_index: int | None = None
    selected_target: str | None = None
    selected_canonical: str | None = None
    declaration_label: str | None = None
    data: bytes | None = None
    output_path: str | None = None
    error: RolloverError | None = None

    def __bool__(self) -> bool:
        return self.ok

    @property
    def selected(self) -> CandidateAttempt | None:
        if self.selected_index is None:
            return None
        return self.attempts[self.selected_index]

    def raise_for_failure(self) -> "RolloverResult":
        if not self.ok:
            if self.error is None:
                self.error = RolloverError(self)
            raise self.error
        return self

    def write(self, path: str | os.PathLike[str]) -> str:
        if self.data is None:
            raise RolloverConfigError("No published volume bytes to write.")
        destination = Path(path)
        if destination.parent and not destination.parent.exists():
            destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(self.data)
        self.output_path = str(destination)
        return self.output_path

    def to_report(self, include_station_text: bool = False) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "message": self.message,
            "source_encoding": self.source_encoding,
            "source_canonical": self.source_canonical,
            "target_encodings": list(self.targets),
            "selected": (
                {
                    "index": self.selected_index,
                    "target_encoding": self.selected_target,
                    "canonical_encoding": self.selected_canonical,
                    "declaration_label_written": self.declaration_label,
                    "output_path": self.output_path,
                    "bytes_length": len(self.data) if self.data is not None else None,
                    "bytes_sha256": (
                        hashlib.sha256(self.data).hexdigest()
                        if self.data is not None
                        else None
                    ),
                }
                if self.ok
                else None
            ),
            "protected_regions": [region.to_dict() for region in self.regions],
            "head_meta_declarations": [site.to_dict() for site in self.sites],
            "attempts": [
                attempt.to_dict(include_product_text=include_station_text)
                for attempt in self.attempts
            ],
        }


def canonical_codec(name: str | None) -> str | None:
    """Return the stable Python codec key for an encoding label.

    Equivalent labels (``windows-1252`` / ``cp1252``, ``UTF-8`` / ``utf8``,
    ``ISO-8859-1`` / ``latin-1``) resolve to the same :mod:`codecs` name.
    """
    if name is None:
        return None
    try:
        return codecs.lookup(name).name
    except LookupError:
        try:
            return iana_name(name, strict=False)
        except Exception:  # pragma: no cover - defensive
            return name.lower().replace("-", "_")


def _resolve_codec(name: str) -> str:
    if not isinstance(name, str) or not name.strip():
        raise RolloverConfigError("An encoding name is required.")
    try:
        return codecs.lookup(name).name
    except LookupError as exc:
        raise RolloverConfigError(f"Unknown encoding {name!r}: {exc}") from exc


def find_html_comments(data: bytes | bytearray) -> list[Region]:
    """Enumerate every HTML comment byte span (well-formed ``<!-- ... -->``)."""
    raw = bytes(data)
    regions: list[Region] = []
    for match in _COMMENT_RE.finditer(raw):
        regions.append(Region(match.start(), match.end(), label="html-comment"))
    return regions


def _head_zone(data: bytes) -> tuple[int, int, bool]:
    """Return the byte range of ``<head>...</head>`` (or the prologue fallback)."""
    head_open = _HEAD_OPEN_RE.search(data)
    if head_open is None:
        return 0, min(len(data), 8192), False
    zone_start = head_open.end()
    head_close = _HEAD_CLOSE_RE.search(data, zone_start)
    if head_close is not None:
        return zone_start, head_close.start(), True
    body_open = _BODY_OPEN_RE.search(data, zone_start)
    if body_open is not None:
        return zone_start, body_open.start(), True
    return zone_start, len(data), True


def _mask_comments(data: bytes) -> bytes:
    """Length-preserving blanking of HTML comments so scanners ignore them."""
    masked = bytearray(data)
    for match in _COMMENT_RE.finditer(data):
        for index in range(match.start(), match.end()):
            if masked[index] not in b"\r\n":
                masked[index] = ord(" ")
    return bytes(masked)


def _iter_meta_tags(
    masked: bytes, zone_start: int, zone_end: int
) -> Iterator[tuple[int, int]]:
    """Yield ``(tag_start, tag_end)`` for each ``<meta ...>`` in the zone."""
    for start_match in _META_START_RE.finditer(masked, zone_start, zone_end):
        tag_start = start_match.start()
        cursor = start_match.end()
        quote: int | None = None
        tag_end: int | None = None
        while cursor < zone_end:
            byte = masked[cursor]
            if quote is not None:
                if byte == quote:
                    quote = None
            elif byte in (ord('"'), ord("'")):
                quote = byte
            elif byte == ord(">"):
                tag_end = cursor + 1
                break
            cursor += 1
        if tag_end is not None:
            yield tag_start, tag_end


def list_head_meta_charsets(data: bytes | bytearray) -> list[DeclarationSite]:
    """List every real ``<meta charset>`` value in ``<head>``.

    HTML comments are masked before scanning, so a charset declaration left
    inside a comment is never returned here.
    """
    raw = bytes(data)
    zone_start, zone_end, _in_head = _head_zone(raw)
    masked = _mask_comments(raw)
    sites: list[DeclarationSite] = []
    for tag_start, tag_end in _iter_meta_tags(masked, zone_start, zone_end):
        tag_slice = masked[tag_start:tag_end]
        charset_match = _CHARSET_VALUE_RE.search(tag_slice)
        if charset_match is None:
            continue
        group_index = 1
        if charset_match.group(1) is None:
            group_index = 2 if charset_match.group(2) is not None else 3
        value_start = tag_start + charset_match.start(group_index)
        value_end = tag_start + charset_match.end(group_index)
        raw_value = raw[value_start:value_end].decode("ascii", errors="strict")
        attribute = (
            "content-type-http-equiv"
            if _inside_quoted_attribute(tag_slice, charset_match.start())
            else "meta-charset-attribute"
        )
        sites.append(
            DeclarationSite(
                value_start=value_start,
                value_end=value_end,
                raw_value=raw_value,
                canonical=canonical_codec(raw_value),
                tag_start=tag_start,
                tag_end=tag_end,
                attribute=attribute,
            )
        )
    return sites


def _inside_quoted_attribute(tag_slice: bytes, position: int) -> bool:
    """Return whether ``position`` lies inside a quoted attribute value."""
    quote: int | None = None
    for index in range(position):
        byte = tag_slice[index]
        if quote is not None:
            if byte == quote:
                quote = None
        elif byte in (ord('"'), ord("'")):
            quote = byte
    return quote is not None


def find_head_meta_charset(data: bytes | bytearray) -> DeclarationSite | None:
    """Return the first actual meta charset declaration in ``<head>``."""
    sites = list_head_meta_charsets(data)
    return sites[0] if sites else None


def read_with_normalizer_station(data: bytes | bytearray) -> StationReading:
    """Reading station 1: use Charset Normalizer's existing declaration lookup.

    This calls :func:`charset_normalizer.utils.any_specified_encoding` exactly
    as the stock detector's preemptive hint does, so the leading legacy
    comment is visible to this station. The produced bytes are then decoded
    strictly with the encoding the lookup returned.
    """
    raw = bytes(data)
    declared = any_specified_encoding(raw)
    reading = StationReading(
        station=_STATION_NORMALIZER,
        declaration_raw=declared,
        encoding=declared,
    )
    if declared is None:
        reading.decode_error = (
            "Charset Normalizer found no encoding indication in the first zone."
        )
        return reading
    try:
        reading.text = raw.decode(declared, errors="strict")
    except UnicodeDecodeError as exc:
        reading.decode_error = str(exc)
        reading.decode_error_position = exc.start
    except LookupError as exc:  # pragma: no cover - any_specified maps known names
        reading.decode_error = str(exc)
    return reading


def read_with_meta_station(data: bytes | bytearray) -> StationReading:
    """Reading station 2: the first real ``<meta charset>`` in ``<head>``.

    Comments are ignored. The product is decoded strictly with the encoding
    equivalent to the declared label.
    """
    raw = bytes(data)
    site = find_head_meta_charset(raw)
    if site is None:
        return StationReading(
            station=_STATION_HEAD_META,
            declaration_raw=None,
            encoding=None,
            decode_error="No actual <meta charset> declaration found in <head> (comments ignored).",
        )
    encoding = site.canonical or site.raw_value
    reading = StationReading(
        station=_STATION_HEAD_META,
        declaration_raw=site.raw_value,
        encoding=encoding,
    )
    try:
        reading.text = raw.decode(encoding, errors="strict")
    except UnicodeDecodeError as exc:
        reading.decode_error = str(exc)
        reading.decode_error_position = exc.start
    except LookupError as exc:
        reading.decode_error = str(exc)
    return reading


def read_two_stations(
    data: bytes | bytearray,
) -> tuple[StationReading, StationReading]:
    """Return both station readings of a finished page."""
    return read_with_normalizer_station(data), read_with_meta_station(data)


read_with_head_meta_station = read_with_meta_station


def extract_body(text: str) -> str:
    """Return the inner ``<body>`` content, or the whole text when absent."""
    match = _BODY_RE.search(text)
    if match is not None:
        return match.group(1)
    return text


def _first_text_diff(expected: str, actual: str, radius: int = 48) -> dict[str, Any]:
    common = 0
    limit = min(len(expected), len(actual))
    while common < limit and expected[common] == actual[common]:
        common += 1
    if common == len(expected) == len(actual):
        return {"equal": True}
    start = max(0, common - radius)
    return {
        "equal": False,
        "first_difference_position": common,
        "expected_length": len(expected),
        "actual_length": len(actual),
        "expected_snippet": expected[start : common + radius],
        "actual_snippet": actual[start : common + radius],
    }


def _normalize_protected_regions(spec: Any, data: bytes) -> list[Region]:
    if spec is None:
        return []
    if spec == "comments":
        return find_html_comments(data)
    if isinstance(spec, Region):
        items: list[Any] = [spec]
    elif isinstance(spec, (bytes, bytearray)):
        items = [spec]
    elif isinstance(spec, str):
        items = [spec]
    elif (
        isinstance(spec, (tuple, list))
        and len(spec) == 2
        and all(isinstance(part, int) for part in spec)
    ):
        items = [spec]
    else:
        try:
            items = list(spec)
        except TypeError as exc:
            raise RolloverConfigError(
                "protected_regions must be Region, (start, end), bytes literal or an iterable of those."
            ) from exc

    regions: list[Region] = []
    for item in items:
        if item == "comments":
            regions.extend(find_html_comments(data))
            continue
        if isinstance(item, Region):
            region = item
            if not (0 <= region.start <= region.end <= len(data)):
                raise RolloverConfigError(
                    f"Protected span {region.span} is outside the input ({len(data)} bytes)."
                )
            regions.append(region)
        elif (
            isinstance(item, (tuple, list))
            and len(item) == 2
            and all(isinstance(part, int) for part in item)
        ):
            start, end = item
            if not (0 <= start <= end <= len(data)):
                raise RolloverConfigError(
                    f"Protected span ({start}, {end}) is outside the input ({len(data)} bytes)."
                )
            regions.append(Region(start, end, label=f"span:{start}:{end}"))
        elif isinstance(item, (bytes, bytearray)):
            needle = bytes(item)
            if not needle:
                raise RolloverConfigError("A protected byte literal must not be empty.")
            found_any = False
            position = 0
            while True:
                index = data.find(needle, position)
                if index < 0:
                    break
                found_any = True
                regions.append(
                    Region(index, index + len(needle), label="protected-literal")
                )
                position = index + len(needle)
            if not found_any:
                preview = needle[:48].decode("ascii", errors="replace")
                raise RolloverConfigError(
                    f"Protected byte region not found verbatim in input: {preview!r}"
                )
        elif isinstance(item, str):
            try:
                needle = item.encode("utf-8")
            except (
                UnicodeEncodeError
            ) as exc:  # pragma: no cover - utf-8 encodes everything
                raise RolloverConfigError(str(exc)) from exc
            found_any = False
            position = 0
            while True:
                index = data.find(needle, position)
                if index < 0:
                    break
                found_any = True
                regions.append(
                    Region(index, index + len(needle), label="protected-text")
                )
                position = index + len(needle)
            if not found_any:
                raise RolloverConfigError(
                    f"Protected text region not found verbatim in input: {item!r}"
                )
        else:
            raise RolloverConfigError(
                f"Unsupported protected region specification: {item!r}"
            )

    regions.sort(key=lambda region: (region.start, region.end))
    for previous, current in zip(regions, regions[1:]):
        if current.start < previous.end:
            raise RolloverConfigError(
                f"Protected regions overlap: {previous.span} and {current.span}."
            )
    return regions


def _select_modifiable_sites(
    spec: Any, sites: Sequence[DeclarationSite]
) -> list[DeclarationSite]:
    if spec is None or spec == "first-head-meta" or spec == "first":
        return list(sites[:1])
    if spec == "all-head-meta" or spec == "all":
        return list(sites)
    if spec == "none" or spec is False:
        return []
    if spec is True:
        return list(sites)
    if callable(spec):
        chosen = spec(list(sites))
        return list(chosen)
    if isinstance(spec, DeclarationSite):
        return [spec]
    if isinstance(spec, int):
        try:
            return [sites[spec]]
        except IndexError as exc:
            raise RolloverConfigError(
                f"Modifiable declaration index {spec} out of range (0..{len(sites) - 1})."
            ) from exc
    if isinstance(spec, (tuple, list)):
        selected: list[DeclarationSite] = []
        for item in spec:
            if isinstance(item, DeclarationSite):
                selected.append(item)
            elif isinstance(item, int):
                try:
                    selected.append(sites[item])
                except IndexError as exc:
                    raise RolloverConfigError(
                        f"Modifiable declaration index {item} out of range (0..{len(sites) - 1})."
                    ) from exc
            elif isinstance(item, str):
                matches = [
                    site
                    for site in sites
                    if canonical_codec(site.raw_value) == canonical_codec(item)
                ]
                if not matches:
                    raise RolloverConfigError(
                        f"No head meta charset declares {item!r}."
                    )
                selected.append(matches[0])
            elif isinstance(item, (tuple, list)) and len(item) == 2:
                start, end = item
                matches = [
                    site
                    for site in sites
                    if site.value_start == start and site.value_end == end
                ]
                if not matches:
                    raise RolloverConfigError(
                        f"No modifiable declaration value span at {tuple(item)}."
                    )
                selected.append(matches[0])
            else:
                raise RolloverConfigError(
                    f"Unsupported modifiable declaration selector: {item!r}"
                )
        return selected
    raise RolloverConfigError(
        f"Unsupported modifiable_declarations specification: {spec!r}"
    )


def _label_for_target(
    target: str,
    index: int,
    label_spec: str | Callable[[str, int], str] | Mapping[str, str] | None,
) -> str:
    if label_spec is None:
        return target
    if callable(label_spec):
        return str(label_spec(target, index))
    if isinstance(label_spec, Mapping):
        if target in label_spec:
            return str(label_spec[target])
        canonical = canonical_codec(target)
        for key, value in label_spec.items():
            if canonical_codec(key) == canonical:
                return str(value)
        raise RolloverConfigError(
            f"No declaration label mapping for target {target!r}."
        )
    return str(label_spec)


def _transcode_gap(gap: bytes, source_codec: str, target_codec: str) -> bytes:
    return gap.decode(source_codec, errors="strict").encode(
        target_codec, errors="strict"
    )


def _build_candidate(
    data: bytes,
    source_codec: str,
    target_codec: str,
    replacements: Sequence[tuple[int, int, bytes]],
    regions: Sequence[Region],
) -> bytes:
    intervals: list[tuple[int, int, str, bytes]] = [
        (start, end, "replace", payload) for start, end, payload in replacements
    ]
    intervals.extend((region.start, region.end, "keep", b"") for region in regions)
    intervals.sort(key=lambda interval: (interval[0], interval[1]))

    cursor = 0
    output = bytearray()
    for start, end, mode, payload in intervals:
        if start < cursor:
            raise RolloverConfigError(
                f"Edit intervals overlap at byte {start} (cursor={cursor}). "
                "A modifiable declaration cannot lie inside a protected region."
            )
        output.extend(_transcode_gap(data[cursor:start], source_codec, target_codec))
        if mode == "keep":
            output.extend(data[start:end])
        else:
            output.extend(payload)
        cursor = end
    output.extend(_transcode_gap(data[cursor:], source_codec, target_codec))
    return bytes(output)


def _encode_capability_error(
    original_text: str, target: str, target_codec: str, source_codec: str
) -> dict[str, Any] | None:
    try:
        original_text.encode(target_codec, errors="strict")
    except UnicodeEncodeError as exc:
        offending = exc.object[exc.start : exc.end] if exc.object else ""
        source_bytes_hex: str | None = None
        if offending:
            try:
                source_bytes_hex = offending.encode(source_codec).hex()
            except (UnicodeEncodeError, LookupError):
                source_bytes_hex = None
        return {
            "character": offending,
            "codepoint": f"U+{ord(offending[0]):04X}" if offending else None,
            "text_offset": exc.start,
            "source_encoding": source_codec,
            "source_byte_hex": source_bytes_hex,
            "target_encoding": target,
            "target_canonical": target_codec,
            "encoder_error": str(exc),
        }
    return None


def _verify_candidate(
    product: bytes,
    original_body: str,
    target: str,
    target_codec: str,
    regions: Sequence[Region],
) -> tuple[bool, str | None, dict[str, Any], StationReading, StationReading, bool]:
    failures: list[dict[str, Any]] = []

    protected_verified = all(region.slice(product) in product for region in regions)
    if regions and not protected_verified:
        missing = [
            region.label or region.span
            for region in regions
            if region.slice(product) not in product
        ]
        failures.append(
            {
                "stage": "protected",
                "message": "A protected region is not present verbatim in the product.",
                "detail": {"missing_regions": missing},
            }
        )

    reading_a = read_with_normalizer_station(product)
    reading_b = read_with_meta_station(product)
    target_key = canonical_codec(target_codec)

    for station_name, reading in (
        ("station_normalizer", reading_a),
        ("station_head_meta", reading_b),
    ):
        if reading.encoding is None:
            failures.append(
                {
                    "stage": station_name,
                    "message": f"{station_name} could not find any usable charset declaration in the product.",
                    "detail": reading.to_dict(),
                }
            )
            continue
        found_key = canonical_codec(reading.encoding)
        if found_key != target_key:
            failures.append(
                {
                    "stage": "declaration_equivalence",
                    "station": station_name,
                    "message": (
                        f"{station_name} found declaration {reading.declaration_raw!r} "
                        f"({found_key}) which is not equivalent to target {target!r} ({target_key})."
                    ),
                    "detail": {
                        "station": station_name,
                        "found_declaration": reading.declaration_raw,
                        "found_canonical": found_key,
                        "target_encoding": target,
                        "target_canonical": target_key,
                    },
                }
            )
            continue
        if not reading.decoded_ok:
            failures.append(
                {
                    "stage": station_name,
                    "message": f"{station_name} could not strictly decode the product as {reading.encoding!r}.",
                    "detail": reading.to_dict(),
                }
            )
            continue
        station_body = reading.body() or ""
        if station_body != original_body:
            failures.append(
                {
                    "stage": "body_identity",
                    "station": station_name,
                    "message": f"{station_name} reading does not recover the original body character for character.",
                    "detail": {
                        "station": station_name,
                        "declaration_used": reading.declaration_raw,
                        "difference": _first_text_diff(original_body, station_body),
                    },
                }
            )

    if failures:
        primary = failures[0]
        return (
            False,
            primary["stage"],
            {
                "failures": failures,
                **{k: v for k, v in primary.items() if k != "detail"},
            },
            reading_a,
            reading_b,
            protected_verified,
        )
    return True, None, {}, reading_a, reading_b, protected_verified


def rollover(
    data: bytes | bytearray,
    source_encoding: str | None = None,
    target_encodings: Sequence[str] | None = None,
    *,
    modifiable_declarations: Any = "first-head-meta",
    protected_regions: Any = None,
    declaration_label: str
    | Callable[[str, int], str]
    | Mapping[str, str]
    | None = None,
    protect_comments: bool = False,
    output_path: str | os.PathLike[str] | None = None,
    verify_readers: bool = True,
    **aliases: Any,
) -> RolloverResult:
    """Try the allowed target encodings in order and publish the first valid volume.

    :param data: Original HTML bytes, stored in the delivery-note encoding.
    :param source_encoding: The authoritative original encoding from the
        delivery note. This conversion never guesses it.
    :param target_encodings: Allowed target encodings in attempt order.
    :param modifiable_declarations: Which declaration sites may be relabelled.
        ``"first-head-meta"`` (default) rewrites only the first real meta
        charset in ``<head>``; ``"all-head-meta"`` rewrites every head meta
        charset; ``"none"`` rewrites nothing; an index / ``DeclarationSite`` /
        span tuple / label string / callable selecting sites is also accepted.
    :param protected_regions: Regions copied byte-for-byte into every product.
        Accepts :class:`Region`, ``(start, end)`` spans, raw ``bytes``/``str``
        literals (all occurrences are protected), or an iterable of these.
    :param declaration_label: Optional per-target label override: a callable
        ``(target, index) -> label`` or a mapping keyed by target/alias.
        Defaults to the target spelling as listed.
    :param protect_comments: When true, every HTML comment span is added to the
        protected regions (the legacy page-top comment is therefore frozen).
    :param output_path: When given and a candidate is accepted, write the
        published bytes to this exact path. Failed trials never write files.
    :param verify_readers: Run both station readings before accepting
        (default true; disabling is only for low-level callers).
    :return: A :class:`RolloverResult`; inspect ``ok`` and ``attempts``.
    """
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError("rollover expects bytes or bytearray input.")
    raw_data = bytes(data)

    source_encoding = (
        source_encoding
        or aliases.get("source_encoding")
        or aliases.get("source_charset")
        or aliases.get("original_encoding")
        or aliases.get("original_charset")
        or aliases.get("input_encoding")
        or aliases.get("input_charset")
        or aliases.get("source")
    )
    if source_encoding is None:
        raise RolloverConfigError(
            "source_encoding is required: the correct originating encoding is attached by the delivery note and must not be guessed."
        )
    source_codec = _resolve_codec(str(source_encoding))

    if target_encodings is None:
        target_encodings = (
            aliases.get("target_encodings")
            or aliases.get("targets")
            or aliases.get("target_encoding")
            or aliases.get("target_charsets")
            or aliases.get("target_charset")
            or aliases.get("candidate_encodings")
            or aliases.get("candidates")
            or aliases.get("candidate_targets")
            or aliases.get("allowed_encodings")
            or aliases.get("allowed_targets")
            or aliases.get("encodings")
            or aliases.get("target_list")
        )
    if (
        target_encodings is None
        or isinstance(target_encodings, (str, bytes))
        or not isinstance(target_encodings, Sequence)
    ):
        raise RolloverConfigError(
            "target_encodings must be a non-empty ordered sequence of encoding names, e.g. "
            '["utf-8", "iso-8859-1", "windows-1252"].'
        )
    targets = [str(target) for target in target_encodings]
    if not targets:
        raise RolloverConfigError(
            "At least one allowed target encoding must be provided."
        )
    target_codecs = [_resolve_codec(target) for target in targets]

    if protected_regions is None:
        protected_regions = (
            aliases.get("protected_regions")
            or aliases.get("protected_region")
            or aliases.get("protected")
            or aliases.get("protected_spans")
            or aliases.get("protected_bytes")
            or aliases.get("preserved_regions")
            or aliases.get("preserve_regions")
            or aliases.get("verbatim_regions")
            or aliases.get("frozen_regions")
            or aliases.get("keep_regions")
        )
    if modifiable_declarations == "first-head-meta" and any(
        key in aliases
        for key in (
            "modifiable",
            "modifiable_declarations",
            "writable_declarations",
            "writable",
            "editable_declarations",
            "editable",
            "mutable_declarations",
            "declarations",
            "rewrite_declarations",
        )
    ):
        modifiable_declarations = (
            aliases.get("modifiable_declarations")
            or aliases.get("modifiable")
            or aliases.get("writable_declarations")
            or aliases.get("writable")
            or aliases.get("editable_declarations")
            or aliases.get("editable")
            or aliases.get("mutable_declarations")
            or aliases.get("declarations")
            or aliases.get("rewrite_declarations")
        )

    regions = _normalize_protected_regions(protected_regions, raw_data)
    if protect_comments:
        existing = {(region.start, region.end) for region in regions}
        for comment_region in find_html_comments(raw_data):
            if comment_region.span not in existing:
                regions.append(comment_region)
        regions.sort(key=lambda region: (region.start, region.end))

    sites = list_head_meta_charsets(raw_data)
    modifiable_sites = _select_modifiable_sites(modifiable_declarations, sites)

    try:
        original_text = raw_data.decode(source_codec, errors="strict")
    except UnicodeDecodeError as exc:
        result = RolloverResult(
            ok=False,
            message=(
                f"Original bytes are not decodable as the delivery-note encoding "
                f"{source_encoding!r} ({source_codec}): {exc}."
            ),
            source_encoding=str(source_encoding),
            source_canonical=source_codec,
            targets=targets,
            attempts=[],
            regions=regions,
            sites=sites,
        )
        result.error = RolloverError(result)
        return result

    original_body = extract_body(original_text)

    attempts: list[CandidateAttempt] = []
    selected: CandidateAttempt | None = None
    selected_label: str | None = None

    for index, (target, target_codec) in enumerate(zip(targets, target_codecs)):
        attempt = CandidateAttempt(
            index=index, target=target, target_canonical=target_codec
        )
        attempts.append(attempt)

        capability_failure = _encode_capability_error(
            original_text, target, target_codec, source_codec
        )
        if capability_failure is not None:
            attempt.stage = "encode"
            attempt.message = (
                f"Target {target!r} cannot represent character "
                f"{capability_failure['character']!r} ({capability_failure['codepoint']}) "
                f"whose original {source_codec} byte is 0x{capability_failure['source_byte_hex']}; "
                "strict encoding refused (no '?' fallback, no entity rewriting)."
            )
            attempt.detail = capability_failure
            continue

        label = _label_for_target(target, index, declaration_label)
        if not _TOKEN_RE.fullmatch(label.encode("ascii", errors="strict")):
            attempt.stage = "declaration"
            attempt.message = (
                f"Declaration label {label!r} is not a single encoding token."
            )
            attempt.detail = {"label": label}
            continue

        replacements = [
            (site.value_start, site.value_end, label.encode("ascii"))
            for site in modifiable_sites
        ]
        try:
            product = _build_candidate(
                raw_data, source_codec, target_codec, replacements, regions
            )
        except (UnicodeDecodeError, UnicodeEncodeError, RolloverConfigError) as exc:
            attempt.stage = "transcode"
            attempt.message = f"Byte-level transcode to {target!r} failed: {exc}"
            attempt.detail = {"error": str(exc)}
            continue

        attempt.product = product
        attempt.product_sha256 = hashlib.sha256(product).hexdigest()

        if verify_readers:
            accepted, stage, detail, reading_a, reading_b, protected_ok = (
                _verify_candidate(product, original_body, target, target_codec, regions)
            )
            attempt.station_a = reading_a
            attempt.station_b = reading_b
            attempt.protected_verified = protected_ok
            if not accepted:
                attempt.stage = stage
                attempt.message = detail.get("message") or (
                    f"Candidate {target!r} failed the two-station acceptance checks."
                )
                attempt.detail = detail
                continue
        else:
            attempt.protected_verified = all(
                region.slice(product) in product for region in regions
            )

        attempt.accepted = True
        attempt.stage = None
        attempt.message = (
            f"Target {target!r} ({target_codec}) is the first acceptable volume: both stations "
            "find equivalent declarations and recover the original body; protected regions are intact."
        )
        selected = attempt
        selected_label = label
        break

    if selected is not None and selected.product is not None:
        result = RolloverResult(
            ok=True,
            message=selected.message,
            source_encoding=str(source_encoding),
            source_canonical=source_codec,
            targets=targets,
            attempts=attempts,
            regions=regions,
            sites=sites,
            selected_index=selected.index,
            selected_target=selected.target,
            selected_canonical=selected.target_canonical,
            declaration_label=selected_label,
            data=selected.product,
        )
        if output_path is not None:
            result.write(output_path)
        return result

    report_lines = [
        f"No allowed target encoding produced an acceptable volume for {len(raw_data)} input bytes "
        f"(source {source_encoding!r})."
    ]
    for attempt in attempts:
        report_lines.append(
            f"  - [{attempt.index}] {attempt.target!r} ({attempt.target_canonical}): "
            f"incompatible at {attempt.stage} -- {attempt.message}"
        )
    result = RolloverResult(
        ok=False,
        message="\n".join(report_lines),
        source_encoding=str(source_encoding),
        source_canonical=source_codec,
        targets=targets,
        attempts=attempts,
        regions=regions,
        sites=sites,
    )
    result.error = RolloverError(result)
    return result


def rollover_bytes(*args: Any, **kwargs: Any) -> RolloverResult:
    """Alias of :func:`rollover` for byte inputs."""
    return rollover(*args, **kwargs)


def rollover_or_raise(*args: Any, **kwargs: Any) -> RolloverResult:
    """Run :func:`rollover` and raise :class:`RolloverError` when nothing qualifies."""
    return rollover(*args, **kwargs).raise_for_failure()


def rollover_file(
    path: str | os.PathLike[str],
    source_encoding: str,
    target_encodings: Sequence[str],
    *,
    output_path: str | os.PathLike[str] | None = None,
    output_dir: str | os.PathLike[str] | None = None,
    output_suffix: str = "",
    **kwargs: Any,
) -> RolloverResult:
    """Rollover an HTML file read from disk.

    When the result is accepted and neither ``output_path`` nor ``output_dir``
    is given, the published volume is written next to the source as
    ``<stem>.<selected-target><suffix><ext>`` (mirroring the stock normalize
    naming). Pass ``output_path`` for an exact destination or ``output_dir``
    to place the derived name inside a directory.
    """
    source = Path(path)
    data = source.read_bytes()
    result = rollover(
        data,
        source_encoding=source_encoding,
        target_encodings=target_encodings,
        **kwargs,
    )
    if not result.ok or result.data is None:
        return result

    destination: Path | None = None
    if output_path is not None:
        destination = Path(output_path)
    elif output_dir is not None:
        label = result.declaration_label or result.selected_target or "unknown"
        safe_label = re.sub(r"[^A-Za-z0-9_.\-]+", "_", label)
        destination = (
            Path(output_dir)
            / f"{source.stem}.{safe_label}{output_suffix}{source.suffix}"
        )
    else:
        label = result.declaration_label or result.selected_target or "unknown"
        safe_label = re.sub(r"[^A-Za-z0-9_.\-]+", "_", label)
        destination = source.with_name(
            f"{source.stem}.{safe_label}{output_suffix}{source.suffix}"
        )

    result.write(destination)
    return result


rollover_path = rollover_file
rollover_html = rollover
rollover_charset = rollover
transcode_html = rollover
transcode = rollover
convert_html_encoding = rollover
convert_encoding = rollover
reencode = rollover
change_encoding = rollover
