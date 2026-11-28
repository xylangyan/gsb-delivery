"""
ICS encoding and decoding for hall-change documents and arbitration rulings.

Registrations are ordinary ICS calendars and are loaded with
:meth:`ics.venue.VenueLedger.import_ics`.  Swap documents and rulings are
submitted as separate ICS calendars carrying ``X-VENUE-*`` properties:

* a calendar-level ``X-VENUE-DOCUMENT;DOCUMENT=...;VERSION=...;KIND=DIRECT``
  (or the same property on each ``VEVENT``) opens a swap document;
* every following ``VEVENT`` is one move: ``UID`` names the appointment,
  ``DTSTART``/``DTEND`` the window it covers and ``LOCATION`` the target hall;
* takeover documents add ``X-VENUE-PREDECESSOR;DOCUMENT=...;VERSION=...``
  (omit ``DOCUMENT`` to point at the original registration);
* rulings are ``VEVENT``s without ``DTSTART`` carrying one
  ``X-VENUE-ITEM`` line per exact group version and one
  ``X-VENUE-APPROVE`` line per document approved as a whole.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from dateutil.parser import isoparse
from dateutil.tz import UTC, gettz

from ics.contentline import ContentLine
from ics.venue import (
    DIRECT,
    TAKEOVER,
    Move,
    Predecessor,
    Ruling,
    SwitchLine,
)

DOCUMENT_PROPERTY = "X-VENUE-DOCUMENT"
PREDECESSOR_PROPERTY = "X-VENUE-PREDECESSOR"
ITEM_PROPERTY = "X-VENUE-ITEM"
APPROVE_PROPERTY = "X-VENUE-APPROVE"
SOURCE_PROPERTY = "X-VENUE-SOURCE"


def parse_datetime(value: str, tzid: Optional[str] = None) -> datetime:
    """Parse an iCalendar date-time (basic or UTC) into an aware datetime."""
    text = value.strip()
    if "T" not in text:
        raise ValueError(f"unsupported date value {value!r}")
    if text.endswith("Z"):
        if tzid is not None:
            raise ValueError("TZID must not be combined with a UTC value")
        return isoparse(text[:-1] + "+00:00")
    if len(text) == 15 and text[8] == "T":
        # insert the separators expected by the ISO-8601 parser
        text = (f"{text[0:4]}-{text[4:6]}-{text[6:8]}T"
                f"{text[9:11]}:{text[11:13]}:{text[13:15]}")
    instant = isoparse(text)
    if tzid is not None:
        if instant.tzinfo is not None:
            raise ValueError("TZID must not be combined with a UTC-offset value")
        timezone = gettz(tzid)
        if timezone is None:
            raise ValueError(f"unknown timezone {tzid!r}")
        instant = instant.replace(tzinfo=timezone)
    if instant.tzinfo is None:
        raise ValueError(f"date-time {value!r} carries no timezone information")
    return instant


def format_datetime(instant: datetime) -> Tuple[str, Dict[str, List[str]]]:
    """Render an aware datetime as an iCalendar value plus TZID params."""
    if instant.tzinfo is None or instant.utcoffset() is None:
        raise ValueError("only timezone-aware date-times are supported")
    if instant.utcoffset() == UTC.utcoffset(instant):
        return instant.strftime("%Y%m%dT%H%M%SZ"), {}
    tzname = instant.tzname()
    stamp = instant.strftime("%Y%m%dT%H%M%S")
    if not tzname:
        return instant.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ"), {}
    return stamp, {"TZID": [tzname]}


def _param(line: ContentLine, name: str, default: Optional[str] = None
           ) -> Optional[str]:
    values = line.params.get(name)
    if not values:
        return default
    return values[0]


def _as_calendar(data: Any):
    if isinstance(data, str):
        from ics.icalendar import Calendar

        return Calendar(imports=data)
    return data


def _document_headers(calendar) -> Dict[str, Dict[str, str]]:
    headers: Dict[str, Dict[str, str]] = {}
    for line in getattr(calendar, "extra", []):
        if line.name != DOCUMENT_PROPERTY:
            continue
        document = _param(line, "DOCUMENT")
        if not document:
            raise ValueError(f"{DOCUMENT_PROPERTY} needs a DOCUMENT parameter")
        headers[document] = {
            "version": _param(line, "VERSION", ""),
            "kind": _param(line, "KIND", DIRECT),
        }
    return headers


def parse_documents(data: Any,
                    default_source: Optional[str] = None
                    ) -> Tuple[Tuple[SwitchLine, ...], Tuple[Ruling, ...]]:
    """Parse a submitted ICS calendar into swap documents and rulings."""
    calendar = _as_calendar(data)
    headers = _document_headers(calendar)
    grouped: Dict[str, Dict[str, Any]] = {}
    rulings: List[Ruling] = []

    def bucket(document: str, version: str, kind: str) -> Dict[str, Any]:
        entry = grouped.setdefault(document, {
            "version": version, "kind": kind, "moves": [],
            "predecessors": [], "begin": None, "end": None,
            "source": default_source,
        })
        if version:
            entry["version"] = version
        if kind:
            entry["kind"] = kind
        return entry

    for event in calendar.events:
        document_header = next(
            (line for line in event.extra
             if line.name == DOCUMENT_PROPERTY), None)
        if document_header is not None:
            document = _param(document_header, "DOCUMENT")
            version = _param(document_header, "VERSION", "")
            kind = _param(document_header, "KIND", DIRECT)
        elif len(headers) == 1:
            document, header = next(iter(headers.items()))
            version, kind = header["version"], header["kind"]
        else:
            document = None

        item_lines = [line for line in event.extra
                      if line.name == ITEM_PROPERTY]
        if item_lines:
            if document is not None:
                raise ValueError(
                    f"ruling {event.uid} can't be combined with a swap document")
            items = tuple(
                (_param(line, "DOCUMENT"), _param(line, "VERSION"))
                for line in item_lines
            )
            approved = [line.value for line in event.extra
                        if line.name == APPROVE_PROPERTY]
            rulings.append(Ruling.create(event.uid, items, approved))
            continue

        if not document:
            raise ValueError(
                f"move event {event.uid} is not attached to any swap document")
        header = headers.get(document, {})
        entry = bucket(document,
                       version or header.get("version", ""),
                       kind or header.get("kind", DIRECT))
        source = default_source
        source_line = next(
            (line for line in event.extra if line.name == SOURCE_PROPERTY), None)
        if source_line is not None:
            source = source_line.value or None
        entry["source"] = source
        entry["moves"].append(Move(event.uid, event.location or "", source))
        for line in event.extra:
            if line.name != PREDECESSOR_PROPERTY:
                continue
            entry["predecessors"].append(Predecessor(
                event.uid,
                _param(line, "DOCUMENT"),
                _param(line, "VERSION"),
                source,
            ))
        if event.begin is not None and event.end is not None:
            if entry["begin"] is None or event.begin < entry["begin"]:
                entry["begin"] = event.begin
            if entry["end"] is None or event.end > entry["end"]:
                entry["end"] = event.end

    lines: List[SwitchLine] = []
    for document in sorted(grouped):
        entry = grouped[document]
        kind = entry["kind"] if entry["kind"] in (DIRECT, TAKEOVER) else DIRECT
        if kind == TAKEOVER:
            line = SwitchLine.takeover(
                document, entry["version"] or "1",
                entry["begin"], entry["end"],
                entry["moves"], entry["predecessors"])
        else:
            line = SwitchLine.direct(
                document, entry["version"] or "1",
                entry["begin"], entry["end"], entry["moves"])
        lines.append(line)
    return tuple(lines), tuple(rulings)


def _content_line(name: str, value: str = "",
                  params: Optional[Dict[str, List[str]]] = None
                  ) -> ContentLine:
    return ContentLine(name, dict(params or {}), value)


def render_document(line: SwitchLine) -> str:
    """Serialize one swap document back into an ICS calendar string."""
    from ics import Calendar

    calendar = Calendar()
    calendar.extra.append(_content_line(
        DOCUMENT_PROPERTY, params={
            "DOCUMENT": [line.document],
            "VERSION": [line.version],
            "KIND": [line.kind],
        }))
    for move in line.moves:
        from ics.event import Event

        event = Event(uid=move.uid, begin=line.begin, end=line.end,
                      location=move.hall)
        if move.source is not None:
            event.extra.append(
                _content_line(SOURCE_PROPERTY, move.source))
        if line.kind == TAKEOVER:
            for pred in line.predecessors:
                if pred.key != move.key:
                    continue
                pred_params: Dict[str, List[str]] = {}
                if pred.document is not None:
                    pred_params["DOCUMENT"] = [pred.document]
                if pred.version is not None:
                    pred_params["VERSION"] = [pred.version]
                event.extra.append(
                    _content_line(PREDECESSOR_PROPERTY, params=pred_params))
        calendar.events.append(event)
    return calendar.serialize()


def render_ruling(ruling: Ruling) -> str:
    """Serialize one arbitration ruling back into an ICS calendar string."""
    from ics.event import Event
    from ics.icalendar import Calendar

    calendar = Calendar()
    event = Event(uid=ruling.name)
    for ref in ruling.items:
        params: Dict[str, List[str]] = {}
        if ref.document is not None:
            params["DOCUMENT"] = [ref.document]
        if ref.version is not None:
            params["VERSION"] = [ref.version]
        event.extra.append(_content_line(ITEM_PROPERTY, params=params))
    for document in sorted(ruling.approved):
        event.extra.append(_content_line(APPROVE_PROPERTY, document))
    calendar.events.append(event)
    return calendar.serialize()
