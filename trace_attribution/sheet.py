"""Loading and validation of navigation station receipts (站点单).

A receipt is a JSON document::

    {
      "schema": "gsb-trace-attribution/receipt/v1",
      "volume": "task/data/small4.segy",
      "voyages": [
        {
          "voyage_id": "jia",
          "voyage_name": "甲",
          "stations": [
            {
              "station_id": "jia-s1",
              "name": "甲-先领10",
              "conditions": {"crossline_number": 10},
              "trace_ranges": [[0, 3]],
              "required": true
            }
          ]
        }
      ]
    }

Conventions
-----------
* Physical trace numbers are zero-based ordinals in the order traces are
  read from the SEG-Y volume (the same numbering used by the Segpy scan).
* ``trace_ranges`` is a list of inclusive ``[lo, hi]`` intervals.  The
  hand-over sheet may compress a long run of identical header keys into
  one such interval; the solver never expands intervals into per-candidate
  detail records.
* A condition value is either a scalar (equality) or a list of scalars
  (any-of / multiple acceptable candidates for the same header key).
* Conditions may be omitted entirely: a station with no conditions matches
  every trace inside its ranges.
* ``required`` defaults to true.  ``allow_missing: true`` is equivalent to
  ``required: false`` (允许缺交).
* Condition keys are names of frozen Segpy ``TraceHeaderRev1`` fields
  (``inline_number``, ``crossline_number``, ...) or raw byte slices of the
  240 byte trace header written as ``"bytes[188:192]"`` (zero-based
  half-open, big-endian signed integer).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from segpy.trace_header import TraceHeaderRev1

from .model import RECEIPT_SCHEMA, ConditionKey, Receipt, Station, Voyage


KNOWN_FIELD_NAMES = frozenset(TraceHeaderRev1.ordered_field_names())

_BYTE_SLICE_PREFIX = "bytes["
_BYTE_SLICE_SUFFIX = "]"


class ReceiptError(ValueError):
    """Raised when a station receipt is malformed."""


def parse_condition_key(key: str) -> ConditionKey:
    """Resolve a condition key string to a :class:`ConditionKey`."""
    if not isinstance(key, str) or not key:
        raise ReceiptError("condition keys must be non-empty strings")

    if key in KNOWN_FIELD_NAMES:
        return ConditionKey(label=key, field_name=key)

    if key.startswith(_BYTE_SLICE_PREFIX) and key.endswith(_BYTE_SLICE_SUFFIX):
        body = key[len(_BYTE_SLICE_PREFIX):-len(_BYTE_SLICE_SUFFIX)]
        parts = body.split(":")
        if len(parts) != 2:
            raise ReceiptError(
                "byte-slice key {!r} must look like 'bytes[start:end]'".format(key))
        try:
            start = int(parts[0])
            end = int(parts[1])
        except ValueError as exc:
            raise ReceiptError(
                "byte-slice key {!r} has non-integer bounds".format(key)) from exc
        if start < 0 or end <= start or (end - start) not in (1, 2, 4, 8):
            raise ReceiptError(
                "byte-slice key {!r}: require 0 <= start < end with width in "
                "(1, 2, 4, 8)".format(key))
        return ConditionKey(label=key, field_name=None,
                            byte_start=start, byte_end=end, endian=">")

    raise ReceiptError(
        "unknown trace-header key {!r}; use a Segpy TraceHeaderRev1 field name "
        "or a 'bytes[start:end]' slice".format(key))


def _normalise_values(value: Any, key_label: str) -> tuple[Any, ...]:
    if isinstance(value, (list, tuple)):
        if not value:
            raise ReceiptError("condition {!r} has an empty candidate list".format(key_label))
        values = tuple(value)
    else:
        values = (value,)
    for item in values:
        if isinstance(item, bool) or not isinstance(item, int):
            raise ReceiptError(
                "condition {!r} values must be integers, got {!r}".format(key_label, item))
    return values


def _parse_ranges(raw: Any, station_id: str) -> tuple[tuple[int, int], ...]:
    # No range constraint means the whole physical volume; represented by an
    # empty interval tuple and interpreted as "all ordinals" by the matcher.
    if raw is None:
        return ()
    if isinstance(raw, (list, tuple)) and len(raw) == 2 and isinstance(raw[0], int) \
            and not isinstance(raw[0], bool) and isinstance(raw[1], int) \
            and not isinstance(raw[1], bool):
        intervals = (raw,)
    elif isinstance(raw, (list, tuple)):
        intervals = tuple(raw)
    else:
        raise ReceiptError("station {!r}: trace_ranges must be [lo, hi] or [[lo, hi], ...]".format(
            station_id))

    parsed: list[tuple[int, int]] = []
    for interval in intervals:
        if not isinstance(interval, (list, tuple)) or len(interval) != 2:
            raise ReceiptError("station {!r}: each range must be [lo, hi]".format(station_id))
        lo, hi = interval
        if isinstance(lo, bool) or isinstance(hi, bool) or not isinstance(lo, int) \
                or not isinstance(hi, int):
            raise ReceiptError("station {!r}: range bounds must be integers".format(station_id))
        if lo < 0 or hi < lo:
            raise ReceiptError(
                "station {!r}: invalid inclusive range [{}, {}]".format(station_id, lo, hi))
        parsed.append((lo, hi))
    if not parsed:
        raise ReceiptError("station {!r}: trace_ranges is empty".format(station_id))
    return tuple(parsed)


def _station_required(raw_station: dict[str, Any], station_id: str) -> bool:
    if "required" in raw_station and "allow_missing" in raw_station:
        raise ReceiptError(
            "station {!r}: specify either 'required' or 'allow_missing', not both".format(
                station_id))
    if "allow_missing" in raw_station:
        value = raw_station["allow_missing"]
        if not isinstance(value, bool):
            raise ReceiptError("station {!r}: 'allow_missing' must be a boolean".format(station_id))
        return not value
    required = raw_station.get("required", True)
    if not isinstance(required, bool):
        raise ReceiptError("station {!r}: 'required' must be a boolean".format(station_id))
    return required


def parse_receipt_document(document: dict[str, Any], source: str = "<dict>") -> Receipt:
    """Parse a decoded receipt mapping into a :class:`Receipt`."""
    if not isinstance(document, dict):
        raise ReceiptError("receipt {!r} must be a JSON object".format(source))

    raw_voyages = document.get("voyages")
    if not isinstance(raw_voyages, list) or not raw_voyages:
        raise ReceiptError("receipt {!r}: 'voyages' must be a non-empty list".format(source))

    schema = document.get("schema", RECEIPT_SCHEMA)
    volume_hint = document.get("volume")
    if volume_hint is not None and not isinstance(volume_hint, str):
        raise ReceiptError("receipt {!r}: 'volume' must be a path string".format(source))

    voyages: list[Voyage] = []
    flat: list[Station] = []
    global_index = 0
    seen_station_ids: set[str] = set()

    for voyage_position, raw_voyage in enumerate(raw_voyages):
        if not isinstance(raw_voyage, dict):
            raise ReceiptError("voyage #{} must be an object".format(voyage_position))
        voyage_id = raw_voyage.get("voyage_id")
        if not isinstance(voyage_id, str) or not voyage_id:
            raise ReceiptError("voyage #{} is missing a string 'voyage_id'".format(voyage_position))
        voyage_name = raw_voyage.get("voyage_name", voyage_id)
        if not isinstance(voyage_name, str):
            raise ReceiptError("voyage {!r}: 'voyage_name' must be a string".format(voyage_id))

        raw_stations = raw_voyage.get("stations")
        if not isinstance(raw_stations, list) or not raw_stations:
            raise ReceiptError("voyage {!r}: 'stations' must be a non-empty list".format(voyage_id))

        stations: list[Station] = []
        for station_position, raw_station in enumerate(raw_stations):
            if not isinstance(raw_station, dict):
                raise ReceiptError(
                    "voyage {!r} station #{} must be an object".format(
                        voyage_id, station_position))
            station_id = raw_station.get("station_id")
            if not isinstance(station_id, str) or not station_id:
                station_id = "{}-s{}".format(voyage_id, station_position)
            if station_id in seen_station_ids:
                raise ReceiptError("duplicate station_id {!r}".format(station_id))
            seen_station_ids.add(station_id)

            station_name = raw_station.get("name", station_id)
            if not isinstance(station_name, str):
                raise ReceiptError("station {!r}: 'name' must be a string".format(station_id))

            raw_conditions = raw_station.get("conditions", {})
            if raw_conditions is None:
                raw_conditions = {}
            if not isinstance(raw_conditions, dict):
                raise ReceiptError(
                    "station {!r}: 'conditions' must be an object of header keys".format(
                        station_id))

            conditions: list[tuple[ConditionKey, tuple[Any, ...]]] = []
            for key_text, expected in raw_conditions.items():
                key = parse_condition_key(key_text)
                values = _normalise_values(expected, key.label)
                conditions.append((key, values))

            ranges = _parse_ranges(
                raw_station.get("trace_ranges", raw_station.get("trace_range")),
                station_id)
            required = _station_required(raw_station, station_id)

            station = Station(
                global_index=global_index,
                voyage_id=voyage_id,
                voyage_name=voyage_name,
                station_index=station_position,
                station_id=station_id,
                station_name=station_name,
                conditions=tuple(conditions),
                ranges=ranges,
                required=required,
            )
            global_index += 1
            stations.append(station)
            flat.append(station)

        voyages.append(Voyage(voyage_id=voyage_id, voyage_name=voyage_name,
                              stations=tuple(stations)))

    return Receipt(schema=schema, volume_hint=volume_hint,
                   voyages=tuple(voyages), stations_flat=tuple(flat))


def load_receipt(path: str | Path) -> Receipt:
    """Load and parse a receipt JSON file."""
    receipt_path = Path(path)
    try:
        text = receipt_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ReceiptError("cannot read receipt {!r}: {}".format(receipt_path, exc)) from exc
    try:
        document = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ReceiptError("receipt {!r} is not valid JSON: {}".format(receipt_path, exc)) from exc
    return parse_receipt_document(document, source=str(receipt_path))


def receipt_to_document(receipt: Receipt) -> dict[str, Any]:
    """Serialise a receipt back to a plain JSON-ready document (for helpers)."""
    voyages = []
    for voyage in receipt.voyages:
        stations = []
        for station in voyage.stations:
            conditions = {}
            for key, values in station.conditions:
                conditions[key.label] = list(values) if len(values) > 1 else values[0]
            ranges = [[lo, hi] for lo, hi in station.ranges]
            item: dict[str, Any] = {
                "station_id": station.station_id,
                "name": station.station_name,
                "conditions": conditions,
                "required": station.required,
            }
            if ranges:
                item["trace_ranges"] = ranges
            stations.append(item)
        voyages.append({
            "voyage_id": voyage.voyage_id,
            "voyage_name": voyage.voyage_name,
            "stations": stations,
        })
    return {"schema": receipt.schema, "volume": receipt.volume_hint, "voyages": voyages}
