"""Regression tests for BIT column metadata and NULL handling.

The tests build result-set packets directly so they exercise the real
``FieldDescriptorPacket``, row decoder and cursor implementations without a
MySQL server.  This keeps the regression focused on the driver's contract:
a BIT column's declared width comes from its field descriptor, never from the
number of bytes in a row value.
"""

import struct

import pymysql.cursors
from pymysql import converters
from pymysql.constants import FIELD_TYPE
from pymysql.connections import MySQLResult
from pymysql.protocol import MysqlPacket

__all__ = []


def _lenenc_integer(value):
    if value < 0xFB:
        return bytes([value])
    if value < 1 << 16:
        return b"\xfc" + struct.pack("<H", value)
    if value < 1 << 24:
        return b"\xfd" + struct.pack("<I", value)[:3]
    return b"\xfe" + struct.pack("<Q", value)


def _lenenc_bytes(value):
    return _lenenc_integer(len(value)) + value


_BINARY_CHARSET = 63
_CONNECTION_CHARSET = 33


def _field_packet(name, type_code, length, *, org_name=None, charsetnr=None):
    if charsetnr is None:
        charsetnr = (
            _BINARY_CHARSET if type_code == FIELD_TYPE.BIT else _CONNECTION_CHARSET
        )
    return b"".join(
        [
            _lenenc_bytes(b"def"),
            _lenenc_bytes(b"warehouse"),
            _lenenc_bytes(b"meter_report"),
            _lenenc_bytes(b"meter_report"),
            _lenenc_bytes(name.encode("utf8")),
            _lenenc_bytes((org_name or name).encode("utf8")),
            b"\x0c",
            struct.pack("<H", charsetnr),
            struct.pack("<I", length),
            bytes([type_code]),
            struct.pack("<H", 0),
            b"\x00\x00\x00",
        ]
    )


def _row_packet(values):
    result = b""
    for value in values:
        if value is None:
            result += b"\xfb"
        elif isinstance(value, str):
            result += _lenenc_bytes(value.encode("utf8"))
        else:
            result += _lenenc_bytes(bytes(value))
    return result


def _eof_packet():
    return b"\xfe\x00\x00\x00\x00"


def _result_packets(columns, rows):
    packets = [_lenenc_integer(len(columns))]
    packets.extend(
        _field_packet(
            column["name"],
            column["type"],
            column["length"],
            org_name=column.get("org_name"),
            charsetnr=column.get("charsetnr"),
        )
        for column in columns
    )
    packets.append(_eof_packet())
    packets.extend(_row_packet(row) for row in rows)
    packets.append(_eof_packet())
    return packets


class _FakeConnection:
    encoding = "utf8"
    use_unicode = True
    decoders = converters.decoders
    server_status = 0

    def __init__(self, results):
        self._results = {name: list(packets) for name, packets in results.items()}
        self._packets = []
        self._result = None

    def _read_packet(self, packet_type=MysqlPacket):
        return packet_type(self._packets.pop(0), self.encoding)

    def query(self, sql, unbuffered=False):
        self._packets = list(self._results[sql])
        result = MySQLResult(self)
        if unbuffered:
            result.init_unbuffered_query()
        else:
            result.read()
        self._result = result
        return result.affected_rows

    def next_result(self, unbuffered=False):
        result = MySQLResult(self)
        if unbuffered:
            result.init_unbuffered_query()
        else:
            result.read()
        self._result = result
        return result.affected_rows


DEVICE = {"name": "device_id", "type": FIELD_TYPE.VAR_STRING, "length": 64}
DONE = {"name": "done", "type": FIELD_TYPE.BIT, "length": 1}
MASK = {"name": "mask", "type": FIELD_TYPE.BIT, "length": 8}
SOURCE = {"name": "source_value", "type": FIELD_TYPE.VAR_STRING, "length": 64}
ASSOCIATION = {
    "name": "association_id",
    "type": FIELD_TYPE.VAR_STRING,
    "length": 64,
}

DEFAULT_COLUMNS = [DEVICE, DONE, MASK, SOURCE, ASSOCIATION]
REORDERED_COLUMNS = [ASSOCIATION, SOURCE, MASK, DONE, DEVICE]
ALIASED_COLUMNS = [
    DEVICE,
    DONE,
    MASK,
    SOURCE,
    {**ASSOCIATION, "name": "assoc_alias", "org_name": "association_id"},
]
HIDDEN_ASSOCIATION_COLUMNS = [DEVICE, DONE, MASK, SOURCE]

# One device is definitely complete.  The rest exercise each distinguishable
# reason: a zero completion bit, a NULL source, no associated device, and two
# wide masks whose byte values are 1 and 2.
DEFAULT_ROWS = [
    ["meter-0", b"\x00", b"\x01", "source-0", "association-0"],
    ["meter-1", b"\x01", b"\x02", "source-1", "association-1"],
    ["meter-null", b"\x01", b"\x01", None, "association-null"],
    ["meter-noassoc", b"\x01", b"\x01", "source-noassoc", None],
    ["meter-mask-1", b"\x00", b"\x01", "source-mask-1", "association-mask-1"],
    ["meter-mask-2", b"\x00", b"\x02", "source-mask-2", "association-mask-2"],
]

REORDERED_ROWS = [[row[4], row[3], row[2], row[1], row[0]] for row in DEFAULT_ROWS]
ALIASED_ROWS = [[row[0], row[1], row[2], row[3], row[4]] for row in DEFAULT_ROWS]
HIDDEN_ASSOCIATION_ROWS = [[row[0], row[1], row[2], row[3]] for row in DEFAULT_ROWS]

DEFAULT_QUERY = (
    "SELECT `device_id`, `done`, `mask`, `source_value`, `association_id` "
    "FROM `meter_report`"
)
REORDERED_QUERY = (
    "SELECT `association_id`, `source_value`, `mask`, `done`, `device_id` "
    "FROM `meter_report`"
)


def _description_by_name(cursor):
    return {description[0]: description for description in cursor.description}


def _canonical_names(cursor):
    """Map each descriptor's original name to the name used in this result."""
    names = {}
    for field in cursor._result.fields:
        canonical = field.org_name or field.name
        names[canonical] = field.name
    return names


def _column_declarations(descriptions):
    return {
        name: {
            "type_code": description[1],
            "display_size": description[2],
            "internal_size": description[3],
            "precision": description[4],
            "scale": description[5],
            "null_ok": description[6],
        }
        for name, description in descriptions.items()
    }


def _bit_payload(value):
    if isinstance(value, str):
        return value.encode("latin1")
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    return None


def _bit_is_one(value, declared_width):
    if declared_width != 1:
        return False
    return _bit_payload(value) == b"\x01"


def _bit_is_zero(value, declared_width):
    if declared_width != 1:
        return False
    return _bit_payload(value) == b"\x00"


def test_bit_payload_accepts_text_decoded_values():
    assert _bit_payload("\x01") == b"\x01"
    assert _bit_payload(b"\x01") == b"\x01"
    assert _bit_payload(None) is None


def _build_report(cursor):
    descriptions = _description_by_name(cursor)
    columns = _column_declarations(descriptions)
    canonical_names = _canonical_names(cursor)

    def field_name(canonical):
        return canonical_names.get(canonical, canonical)

    done_name = field_name("done")
    mask_name = field_name("mask")
    source_name = field_name("source_value")
    association_name = field_name("association_id")

    done_width = descriptions[done_name][3] if done_name in descriptions else None
    mask_width = descriptions[mask_name][3] if mask_name in descriptions else None

    meters = {}
    complete = 0
    one_bit_denominator = 0

    for row in cursor.fetchall():
        source_declared = source_name in row
        association_declared = association_name in row
        source_value = row.get(source_name)
        association_value = row.get(association_name)

        if done_width == 1:
            one_bit_denominator += 1

        if not association_declared or association_value is None:
            association_status = "pending_review"
        else:
            association_status = "associated"

        if done_width != 1:
            completion_status = "pending_review"
        elif _bit_is_zero(row.get(done_name), done_width):
            completion_status = "incomplete"
        elif not _bit_is_one(row.get(done_name), done_width):
            completion_status = "pending_review"
        elif not source_declared:
            completion_status = "pending_review"
        elif source_value is None:
            completion_status = "source_null"
        elif not association_declared:
            completion_status = "pending_review"
        elif association_value is None:
            completion_status = "no_association"
        else:
            completion_status = "complete"
            complete += 1

        meters[row[field_name("device_id")]] = {
            "status": completion_status,
            "association_status": association_status,
            "source_declared": source_declared,
            "source_value": source_value,
            "association_declared": association_declared,
            "association_value": association_value,
            "done": row.get(done_name),
            "done_width": done_width,
            "mask": row.get(mask_name),
            "mask_width": mask_width,
            "wide_done": row.get("wide_done"),
            "wide_done_width": (
                descriptions["wide_done"][3] if "wide_done" in descriptions else None
            ),
        }

    return {
        "complete": complete,
        "one_bit_denominator": one_bit_denominator,
        "meters": meters,
        "columns": columns,
    }


def _query(columns, rows, query=DEFAULT_QUERY, cursor_class=pymysql.cursors.DictCursor):
    connection = _FakeConnection({query: _result_packets(columns, rows)})
    cursor = cursor_class(connection)
    cursor.execute(query)
    return cursor, _build_report(cursor)


def test_description_preserves_declared_bit_widths():
    cursor, report = _query(DEFAULT_COLUMNS, DEFAULT_ROWS)
    descriptions = _description_by_name(cursor)

    assert descriptions["done"][1] == FIELD_TYPE.BIT
    assert descriptions["done"][3] == 1
    assert descriptions["done"][4] == 1

    assert descriptions["mask"][1] == FIELD_TYPE.BIT
    assert descriptions["mask"][3] == 8
    assert descriptions["mask"][4] == 8

    assert report["meters"]["meter-0"]["done"] == b"\x00"
    assert report["meters"]["meter-0"]["mask"] == b"\x01"


def test_original_report_keeps_reasons_and_real_bit_widths():
    cursor, report = _query(DEFAULT_COLUMNS, DEFAULT_ROWS)

    assert report["complete"] == 1
    assert report["one_bit_denominator"] == len(DEFAULT_ROWS)

    meters = report["meters"]
    assert meters["meter-0"]["status"] == "incomplete"
    assert meters["meter-1"]["status"] == "complete"
    assert meters["meter-null"]["status"] == "source_null"
    assert meters["meter-null"]["source_value"] is None
    assert meters["meter-noassoc"]["status"] == "no_association"
    assert meters["meter-noassoc"]["association_value"] is None
    assert meters["meter-null"]["status"] != meters["meter-noassoc"]["status"]

    for name in ("meter-mask-1", "meter-mask-2"):
        assert meters[name]["status"] == "incomplete"
        assert meters[name]["mask_width"] == 8
        assert isinstance(meters[name]["mask"], bytes)

    assert meters["meter-mask-1"]["mask"] == b"\x01"
    assert meters["meter-mask-2"]["mask"] == b"\x02"
    assert meters["meter-mask-1"]["done"] == b"\x00"
    assert meters["meter-mask-2"]["done"] == b"\x00"

    assert all(meter["status"] != "closed" for meter in meters.values())
    assert all(meter["association_status"] != "closed" for meter in meters.values())


def test_empty_source_is_observed_while_null_source_is_not():
    rows = [
        ["meter-empty", b"\x01", b"\x01", "", "association-empty"],
        ["meter-null", b"\x01", b"\x01", None, "association-null"],
    ]
    _, report = _query(DEFAULT_COLUMNS, rows)

    assert report["meters"]["meter-empty"]["source_value"] == ""
    assert report["meters"]["meter-empty"]["status"] == "complete"
    assert report["meters"]["meter-null"]["source_value"] is None
    assert report["meters"]["meter-null"]["status"] == "source_null"
    assert report["complete"] == 1


def test_reordered_columns_and_reopen_produce_the_same_report():
    _, report_a = _query(DEFAULT_COLUMNS, DEFAULT_ROWS)
    _, report_b = _query(REORDERED_COLUMNS, REORDERED_ROWS, query=REORDERED_QUERY)

    assert report_a["complete"] == report_b["complete"] == 1
    assert report_a["one_bit_denominator"] == report_b["one_bit_denominator"] == 6
    assert report_a["meters"] == report_b["meters"]
    assert report_a["columns"] == report_b["columns"]
    assert report_a["meters"]["meter-0"]["source_value"] == "source-0"
    assert report_b["meters"]["meter-0"]["source_value"] == "source-0"

    _, reopened_report = _query(
        REORDERED_COLUMNS, REORDERED_ROWS, query=REORDERED_QUERY
    )
    assert reopened_report == report_b

    # The previous declarations and subtotal remain readable after reopening.
    assert report_a["columns"]["done"]["internal_size"] == 1
    assert report_a["columns"]["mask"]["internal_size"] == 8
    assert report_a["complete"] == 1


def test_wide_bit_value_one_is_not_a_one_bit_completion():
    # Deliberately declare the completion field as BIT(8).  Its value has the
    # same one-byte payload as the completed BIT(1) row, but the declaration
    # says it is a wide value and it must not enter the one-bit denominator.
    wide_done = {"name": "wide_done", "type": FIELD_TYPE.BIT, "length": 8}
    columns = [DEVICE, DONE, wide_done, MASK, SOURCE, ASSOCIATION]
    rows = [
        ["meter-1", b"\x01", b"\x01", b"\x02", "source-1", "association-1"],
        ["meter-wide", b"\x00", b"\x01", b"\x01", "source-wide", "association-wide"],
    ]

    cursor, report = _query(columns, rows)
    descriptions = _description_by_name(cursor)
    meters = report["meters"]

    assert descriptions["done"][1] == FIELD_TYPE.BIT
    assert descriptions["done"][3] == 1
    assert descriptions["wide_done"][1] == FIELD_TYPE.BIT
    assert descriptions["wide_done"][3] == 8
    assert descriptions["wide_done"][4] == 8
    assert meters["meter-1"]["done"] == b"\x01"
    assert meters["meter-wide"]["done"] == b"\x00"
    assert meters["meter-1"]["wide_done"] == b"\x01"
    assert meters["meter-wide"]["wide_done"] == b"\x01"

    assert report["complete"] == 1
    assert report["one_bit_denominator"] == len(rows)
    assert meters["meter-1"]["status"] == "complete"
    assert meters["meter-wide"]["status"] == "incomplete"
    assert meters["meter-wide"]["mask_width"] == 8
    assert meters["meter-1"]["wide_done_width"] == 8
    assert meters["meter-wide"]["wide_done_width"] == 8


def test_wide_completion_column_is_not_counted_as_one_bit_completion():
    wide_done = {"name": "done", "type": FIELD_TYPE.BIT, "length": 8}
    columns = [DEVICE, wide_done, MASK, SOURCE, ASSOCIATION]
    rows = [["meter-wide", b"\x01", b"\x01", "source-wide", "association-wide"]]

    cursor, report = _query(columns, rows)
    descriptions = _description_by_name(cursor)
    meter = report["meters"]["meter-wide"]

    assert descriptions["done"][1] == FIELD_TYPE.BIT
    assert descriptions["done"][3] == 8
    assert descriptions["done"][4] == 8
    assert meter["done"] == b"\x01"
    assert meter["wide_done_width"] is None
    assert meter["status"] == "pending_review"
    assert report["complete"] == 0
    assert report["one_bit_denominator"] == 0


def test_declarations_survive_fetch_and_a_separate_report():
    cursor, report = _query(DEFAULT_COLUMNS, DEFAULT_ROWS)
    before = _column_declarations(_description_by_name(cursor))
    assert report["columns"] == before

    cursor.execute(DEFAULT_QUERY)
    first_row = cursor.fetchone()
    assert first_row["device_id"] == "meter-0"
    assert first_row["done"] == b"\x00"
    assert _column_declarations(_description_by_name(cursor)) == before
    assert before["done"]["internal_size"] == 1
    assert before["mask"]["internal_size"] == 8

    _, reopened = _query(REORDERED_COLUMNS, REORDERED_ROWS, query=REORDERED_QUERY)
    assert report["columns"] == before
    assert reopened["columns"]["done"]["internal_size"] == 1
    assert reopened["columns"]["mask"]["internal_size"] == 8


def test_versioned_report_keeps_previous_no_observation():
    previous_columns = DEFAULT_COLUMNS
    previous_rows = [
        ["meter-1", b"\x01", b"\x02", "source-1", "association-1"],
        ["meter-noassoc", b"\x01", b"\x01", "source-noassoc", None],
    ]
    next_rows = [
        ["meter-1", b"\x01", b"\x02", "source-1", "association-1"],
        ["meter-noassoc", b"\x01", b"\x01", "source-new", "association-new"],
    ]

    _, previous = _query(previous_columns, previous_rows)
    _, current = _query(previous_columns, next_rows)

    assert previous["complete"] == 1
    assert current["complete"] == 2
    assert previous["meters"]["meter-noassoc"]["status"] == "no_association"
    assert current["meters"]["meter-noassoc"]["status"] == "complete"

    # Re-reading the earlier report still shows the original reason.
    assert previous["meters"]["meter-noassoc"]["association_value"] is None
    assert previous["meters"]["meter-noassoc"]["status"] != "closed"
    assert previous["columns"]["done"]["internal_size"] == 1
    assert previous["columns"]["mask"]["internal_size"] == 8
    assert previous["one_bit_denominator"] == 2
    assert current["one_bit_denominator"] == 2


def test_streaming_and_hidden_association_never_close_ambiguous_rows():
    _, streamed = _query(
        DEFAULT_COLUMNS,
        DEFAULT_ROWS,
        cursor_class=pymysql.cursors.SSDictCursor,
    )
    _, buffered = _query(DEFAULT_COLUMNS, DEFAULT_ROWS)
    assert streamed == buffered

    _, aliased = _query(ALIASED_COLUMNS, ALIASED_ROWS)
    assert aliased["complete"] == 1
    assert aliased["meters"] == buffered["meters"]
    assert "assoc_alias" in aliased["columns"]
    assert "association_id" not in aliased["columns"]

    _, hidden = _query(HIDDEN_ASSOCIATION_COLUMNS, HIDDEN_ASSOCIATION_ROWS)
    assert hidden["complete"] == 0
    assert all(
        meter["association_status"] == "pending_review"
        for meter in hidden["meters"].values()
    )
    assert buffered["meters"]["meter-noassoc"]["association_status"] == "pending_review"
    assert buffered["meters"]["meter-noassoc"]["status"] == "no_association"
    assert hidden["meters"]["meter-noassoc"]["status"] == "pending_review"
    assert all(meter["status"] != "complete" for meter in hidden["meters"].values())
    assert all(meter["status"] != "closed" for meter in hidden["meters"].values())
    assert all(
        meter["association_status"] != "closed" for meter in hidden["meters"].values()
    )
    assert hidden["meters"]["meter-0"]["status"] == "incomplete"
    assert hidden["meters"]["meter-null"]["status"] == "source_null"
    assert hidden["meters"]["meter-1"]["status"] == "pending_review"
    assert "association_id" not in hidden["columns"]
