"""One-pass parsers for the offline registration archive and revisions.

The archive is a ledger of rows with three essential fields -- the printed
file URI wording, the original registration number and the physically
verified real file number.  The parser accepts:

* JSON Lines (``.jsonl`` / ``.ndjson``) and a whole JSON document that is
  either a list of records or an object with a ``records``/``rows``/
  ``items`` list;
* delimited ledgers (``.tsv`` / ``.csv`` / ``.txt``) with a header row
  using the documented field aliases (Chinese or English), or positional
  ``reg_id, uri_text, file_no`` rows;
* loose ledger lines carrying ``key: value`` / ``key=value`` fields and
  segment marker lines (``===== 段 S01 =====`` etc.).

The parse is a single streaming pass: rows with identical printed wording
are never collapsed -- each registration survives with its own number and
its segment/line provenance.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .model import Registration, Revision, Segment

REG_ID_ALIASES = (
    "reg_id",
    "regid",
    "registration_no",
    "registrationno",
    "reg_no",
    "regno",
    "register_no",
    "registerid",
    "id",
    "reg",
    "原登记号",
    "登记号",
    "原号",
    "原登记编号",
    "登记编号",
)
URI_ALIASES = (
    "uri_text",
    "uri text",
    "uritext",
    "uri",
    "url",
    "file_uri",
    "file uri",
    "fileuri",
    "file_url",
    "file url",
    "fileurl",
    "uri_wording",
    "uri wording",
    "uriwording",
    "wording",
    "printed_uri",
    "printed uri",
    "printeduri",
    "file_uri_text",
    "file uri text",
    "fileur itext",
    "原fileuri字样",
    "原file uri字样",
    "原fileuri",
    "fileuri字样",
    "原uri字样",
    "uri字样",
    "原file url字样",
    "原fileurl字样",
    "file字样",
)
FILE_NO_ALIASES = (
    "file_no",
    "fileno",
    "file_id",
    "fileid",
    "real_file_no",
    "realfileno",
    "confirmed_file_no",
    "confirmedfileno",
    "physical_file_no",
    "physicalfileno",
    "doc_no",
    "docno",
    "文件编号",
    "实际文件编号",
    "实际文件号",
    "文件号",
    "实物文件编号",
    "确认文件编号",
    "当时确认实际文件编号",
    "当时确认指向的实际文件编号",
)
SEGMENT_ALIASES = ("segment_id", "segmentid", "segment", "seg", "段", "段号", "登记段")
LINE_NO_ALIASES = ("line_no", "lineno", "line", "行号")

_SEGMENT_MARKER_RE = re.compile(
    r"(?:segment|seg|段|登记段)\s*[#:：\-]?\s*([A-Za-z0-9][A-Za-z0-9_\-]*)",
    re.IGNORECASE,
)
_KEY_VALUE_RE = re.compile(r"([^:：=|]+?)[:：=]\s*(.+)")
_DELIM_SPLIT_RE = re.compile(r"[\t,|]")


def _normalize(name: str) -> str:
    return re.sub(r"[\s_\-]+", "", name.strip().lower())


_ALIAS_TO_FIELD: dict[str, str] = {}
for _alias in REG_ID_ALIASES:
    _ALIAS_TO_FIELD[_normalize(_alias)] = "reg_id"
for _alias in URI_ALIASES:
    _ALIAS_TO_FIELD[_normalize(_alias)] = "uri_text"
for _alias in FILE_NO_ALIASES:
    _ALIAS_TO_FIELD[_normalize(_alias)] = "file_no"
for _alias in SEGMENT_ALIASES:
    _ALIAS_TO_FIELD[_normalize(_alias)] = "segment_id"
for _alias in LINE_NO_ALIASES:
    _ALIAS_TO_FIELD[_normalize(_alias)] = "line_no"


@dataclass(slots=True)
class Sheet:
    """Parsed archive: ordered records plus stable segment layout."""

    records: list[Registration] = field(default_factory=list)
    segments: list[Segment] = field(default_factory=list)
    source_path: str = ""
    raw_sha256: str = ""

    def segment_map(self) -> dict[str, Segment]:
        return {segment.segment_id: segment for segment in self.segments}

    def records_by_segment(self) -> dict[str, list[Registration]]:
        result: dict[str, list[Registration]] = {}
        for record in self.records:
            result.setdefault(record.segment_id, []).append(record)
        return result


def _coerce_record(
    data: dict[str, Any], *, line_no: int, ordinal: int, fallback_segment: str
) -> Registration | None:
    fields: dict[str, str] = {}
    for key, value in data.items():
        if value is None:
            continue
        canonical = _ALIAS_TO_FIELD.get(_normalize(str(key)))
        if canonical is None:
            continue
        text = str(value).strip()
        if text:
            fields.setdefault(canonical, text)
    reg_id = fields.get("reg_id")
    uri_text = fields.get("uri_text")
    file_no = fields.get("file_no")
    if not reg_id or not uri_text or not file_no:
        return None
    segment_id = fields.get("segment_id", fallback_segment) or fallback_segment
    try:
        parsed_line = int(fields["line_no"]) if "line_no" in fields else line_no
    except ValueError:
        parsed_line = line_no
    return Registration(
        reg_id=reg_id,
        uri_text=uri_text,
        file_no=file_no,
        segment_id=segment_id,
        line_no=parsed_line,
        ordinal=ordinal,
    )


def _parse_json_text(text: str, *, source: str) -> list[Registration]:
    document = json.loads(text)
    if isinstance(document, dict):
        for key in ("records", "rows", "items", "registrations", "data"):
            if isinstance(document.get(key), list):
                document = document[key]
                break
        else:
            raise ValueError(f"{source}: JSON object has no records/rows/items list")
    if not isinstance(document, list):
        raise ValueError(f"{source}: expected a JSON list of registration rows")
    records: list[Registration] = []
    for index, item in enumerate(document, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"{source}: row {index} is not a JSON object")
        record = _coerce_record(
            item, line_no=index, ordinal=len(records) + 1, fallback_segment="main"
        )
        if record is None:
            raise ValueError(
                f"{source}: row {index} missing reg id / URI wording / file number"
            )
        records.append(record)
    return records


def _split_ledger_line(line: str) -> list[str]:
    if "\t" in line:
        return [part.strip() for part in line.split("\t")]
    if "," in line:
        return [part.strip() for part in line.split(",")]
    if "|" in line:
        return [part.strip() for part in line.split("|")]
    spaced = [
        part.strip() for part in re.split(r"\s{2,}", line.strip()) if part.strip()
    ]
    if len(spaced) > 1:
        return spaced
    return [part.strip() for part in line.split() if part.strip()]


def _parse_key_value_line(line: str) -> dict[str, str] | None:
    matches = list(_KEY_VALUE_RE.finditer(line))
    if len(matches) < 2:
        return None
    data: dict[str, str] = {}
    for match in matches:
        key = _normalize(match.group(1))
        value = match.group(2).strip()
        canonical = _ALIAS_TO_FIELD.get(key)
        if canonical:
            data[canonical] = value
    if {"reg_id", "uri_text", "file_no"} <= data.keys():
        return data
    return None


def _parse_ledger_text(text: str, *, source: str) -> list[Registration]:
    lines = text.splitlines()
    header_map: dict[int, str] = {}
    records: list[Registration] = []
    current_segment = "main"
    segment_order: list[str] = []
    seen_segments: set[str] = set()

    def remember_segment(segment_id: str) -> None:
        nonlocal current_segment
        current_segment = segment_id
        if segment_id not in seen_segments:
            seen_segments.add(segment_id)
            segment_order.append(segment_id)

    for line_number, raw_line in enumerate(lines, start=1):
        line = raw_line.strip()
        if not line:
            continue
        marker = _SEGMENT_MARKER_RE.search(line)
        looks_like_marker = (
            marker is not None
            and (
                line.startswith(("#", "=", "-", "【", "["))
                or any(
                    token in line for token in ("段", "segment", "Segment", "SEGMENT")
                )
            )
            and not _DELIM_SPLIT_RE.search(line)
        )
        if looks_like_marker and marker:
            remember_segment(marker.group(1))
            continue
        kv_data = _parse_key_value_line(line)
        if kv_data is not None:
            record = _coerce_record(
                kv_data,
                line_no=line_number,
                ordinal=len(records) + 1,
                fallback_segment=current_segment,
            )
            if record is not None:
                records.append(record)
            continue
        fields = _split_ledger_line(line)
        fields = [field for field in fields if field != ""]
        if not fields:
            continue
        normalized_headers = [_normalize(field) for field in fields]
        if not header_map and any(
            name in _ALIAS_TO_FIELD for name in normalized_headers
        ):
            for index, name in enumerate(normalized_headers):
                canonical = _ALIAS_TO_FIELD.get(name)
                if canonical and canonical not in header_map.values():
                    header_map[index] = canonical
            continue
        if header_map:
            data: dict[str, Any] = {}
            for index, canonical in header_map.items():
                if index < len(fields):
                    data[canonical] = fields[index]
            data.setdefault("line_no", line_number)
            record = _coerce_record(
                data,
                line_no=line_number,
                ordinal=len(records) + 1,
                fallback_segment=current_segment,
            )
        elif len(fields) >= 3:
            record = _coerce_record(
                {
                    "reg_id": fields[0],
                    "uri_text": fields[1],
                    "file_no": fields[2],
                    **({"segment_id": fields[3]} if len(fields) > 3 else {}),
                },
                line_no=line_number,
                ordinal=len(records) + 1,
                fallback_segment=current_segment,
            )
        else:
            continue
        if record is None:
            raise ValueError(
                f"{source}: line {line_number} is not a valid registration row: {raw_line!r}"
            )
        records.append(record)

    if not records:
        raise ValueError(f"{source}: no registration rows parsed")
    return records


def _build_sheet(records: list[Registration], *, source: str, raw_sha: str) -> Sheet:
    sheet = Sheet(records=records, source_path=source, raw_sha256=raw_sha)
    order: list[str] = []
    members: dict[str, list[str]] = {}
    for record in records:
        if record.segment_id not in members:
            members[record.segment_id] = []
            order.append(record.segment_id)
        members[record.segment_id].append(record.reg_id)
    sheet.segments = [
        Segment(segment_id=seg_id, reg_ids=members[seg_id]) for seg_id in order
    ]
    return sheet


def parse_archive(path: str | Path) -> Sheet:
    """Parse an archive file in one pass and return the ordered sheet."""

    source = str(path)
    raw = Path(path).read_bytes()
    raw_sha = hashlib.sha256(raw).hexdigest()
    text = raw.decode("utf-8-sig")
    suffix = Path(path).suffix.lower()
    if suffix in (".jsonl", ".ndjson"):
        records: list[Registration] = []
        for line_number, line in enumerate(text.splitlines(), start=1):
            line = line.strip()
            if not line:
                continue
            item = json.loads(line)
            record = (
                _coerce_record(
                    item,
                    line_no=line_number,
                    ordinal=len(records) + 1,
                    fallback_segment=str(
                        item.get("segment_id") or item.get("segment") or "main"
                    ),
                )
                if isinstance(item, dict)
                else None
            )
            if record is None:
                raise ValueError(
                    f"{source}: JSONL line {line_number} is not a registration row"
                )
            records.append(record)
    elif suffix == ".json":
        records = _parse_json_text(text, source=source)
    else:
        stripped = text.lstrip()
        if stripped.startswith(("[", "{")):
            try:
                records = _parse_json_text(text, source=source)
            except (json.JSONDecodeError, ValueError):
                records = _parse_ledger_text(text, source=source)
        else:
            records = _parse_ledger_text(text, source=source)
    return _build_sheet(records, source=source, raw_sha=raw_sha)


def parse_revision(path: str | Path) -> Revision:
    """Parse a version revision patch (delete / replace named registrations)."""

    source = str(path)
    document = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(document, dict):
        raise ValueError(f"{source}: revision must be a JSON object")
    version_id = str(
        document.get("version_id") or document.get("version") or ""
    ).strip()
    if not version_id:
        raise ValueError(f"{source}: revision requires version_id")
    label = str(document.get("label") or document.get("title") or version_id)
    note = str(document.get("note") or document.get("description") or "")
    delete_raw = (
        document.get("delete")
        or document.get("withdraw")
        or document.get("remove")
        or []
    )
    if isinstance(delete_raw, str):
        delete_raw = [delete_raw]
    delete = tuple(str(item).strip() for item in delete_raw if str(item).strip())
    replace_raw = document.get("replace") or document.get("replacements") or []
    if isinstance(replace_raw, dict):
        replace_raw = [replace_raw]
    replacements: list[Registration] = []
    for index, item in enumerate(replace_raw, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"{source}: replacement {index} is not an object")
        record = _coerce_record(
            item, line_no=index, ordinal=index, fallback_segment="main"
        )
        if record is None:
            raise ValueError(
                f"{source}: replacement {index} needs reg_id / uri_text / file_no"
            )
        replacements.append(record)
    if not delete and not replacements:
        raise ValueError(f"{source}: revision names no deletion or replacement")
    return Revision(
        version_id=version_id,
        label=label,
        note=note,
        delete=delete,
        replace=tuple(replacements),
    )
