import datetime as dt
import struct

import pytest

from psycopg import errors as e
from psycopg.pq import Format
from psycopg.types.multirange import Multirange
from psycopg.types.range import Range, dump_range_binary
from psycopg.types.registration import (
    ArchiveConflict,
    Batch,
    BatchDecoder,
    Certificate,
    CertificateConflict,
    ColumnReference,
    RegistrationBook,
    TypeRegistration,
)

UTC = dt.timezone.utc


def ts(*args):
    return dt.datetime(*args, tzinfo=UTC)


def bin_range(r):
    return dump_range_binary(r, lambda value: value.encode())


def bin_array(elements, element_oid=90001):
    data = b""
    data += struct.pack("!III", 1, 0, element_oid)
    data += struct.pack("!II", len(elements), 1)
    for element in elements:
        if element is None:
            data += struct.pack("!i", -1)
        else:
            data += struct.pack("!i", len(element))
            data += element
    return data


def bin_multirange(elements):
    data = struct.pack("!i", len(elements))
    for element in elements:
        data += struct.pack("!i", len(element))
        data += element
    return data


def text_range_registration(database="db1", revision="r1", oid=90001):
    return TypeRegistration(
        database,
        "thingrange",
        oid,
        oid + 1,
        subtype_oid=25,
        revision=revision,
        valid_from=ts(2020, 1, 1),
    )


def multirange_registration(database="db1", revision="r1", oid=91001, range_oid=90001):
    return TypeRegistration(
        database,
        "thingmr",
        oid,
        oid + 1,
        range_oid=range_oid,
        subtype_oid=25,
        revision=revision,
        valid_from=ts(2020, 1, 1),
    )


def test_same_name_and_oid_from_two_databases_are_distinct():
    book = RegistrationBook(
        [
            text_range_registration("db1", "r1", 90001),
            text_range_registration("db2", "r2", 90001),
        ]
    )
    b1 = Batch("a", "db1", ts(2020, 6, 1))
    b2 = Batch("b", "db2", ts(2020, 6, 1))

    i1 = book.select("db1", b1.received, name="thingrange")
    i2 = book.select("db2", b2.received, name="thingrange")
    assert i1.database == "db1"
    assert i2.database == "db2"
    assert i1.identity != i2.identity

    d1 = BatchDecoder(book, b1, [ColumnReference("r", "text", oid=90001)])
    d2 = BatchDecoder(book, b2, [ColumnReference("r", "text", oid=90001)])
    assert d1.reference("r") != d2.reference("r")


def test_batch_uses_registration_valid_at_receipt_time():
    book = RegistrationBook(
        [
            TypeRegistration(
                "db1",
                "thingrange",
                90001,
                90002,
                subtype_oid=25,
                revision="old",
                valid_from=ts(2019, 1, 1),
                valid_to=ts(2021, 1, 1),
            ),
            TypeRegistration(
                "db1",
                "thingrange",
                90003,
                90004,
                subtype_oid=25,
                revision="new",
                valid_from=ts(2021, 1, 1),
            ),
        ]
    )
    old = Batch("a", "db1", ts(2020, 6, 1))
    new = Batch("b", "db1", ts(2021, 6, 1))
    assert book.for_batch(old, name="thingrange").revision == "old"
    assert book.for_batch(new, name="thingrange").revision == "new"


def test_no_valid_registration_at_receipt_time():
    book = RegistrationBook(
        [
            TypeRegistration(
                "db1",
                "thingrange",
                90001,
                90002,
                subtype_oid=25,
                revision="r1",
                valid_from=ts(2021, 1, 1),
            )
        ]
    )
    batch = Batch("a", "db1", ts(2020, 6, 1))
    with pytest.raises(ArchiveConflict):
        book.for_batch(batch, name="thingrange")


def test_selection_never_crosses_databases():
    book = RegistrationBook(
        [
            TypeRegistration(
                "db1",
                "thingrange",
                90001,
                90002,
                subtype_oid=25,
                revision="r1",
                valid_from=ts(2020, 1, 1),
            )
        ]
    )
    with pytest.raises(ArchiveConflict):
        book.select("db2", ts(2020, 6, 1), name="thingrange")


def test_certificate_requires_one_common_revision():
    book = RegistrationBook(
        [
            text_range_registration("db1", "r1", 90001),
            text_range_registration("db2", "r2", 90001),
        ]
    )
    batches = {
        "a": Batch("a", "db1", ts(2020, 6, 1)),
        "b": Batch("b", "db2", ts(2020, 6, 1)),
    }
    certificate = Certificate(["a", "b"], revision="r1")
    columns = [ColumnReference("r", "text", oid=90001)]

    with pytest.raises(CertificateConflict) as ex:
        book.certificate(certificate, batches, columns)
    assert ex.value.columns == ("r",)


def test_certificate_reports_conflicting_columns():
    book = RegistrationBook(
        [
            TypeRegistration(
                "db1",
                "thingrange",
                90001,
                90002,
                subtype_oid=25,
                revision="r1",
                valid_from=ts(2020, 1, 1),
            ),
            TypeRegistration(
                "db1",
                "thingarray",
                92002,
                92003,
                subtype_oid=701,
                revision="r2",
                valid_from=ts(2020, 1, 1),
            ),
            TypeRegistration(
                "db2",
                "thingrange",
                90001,
                90002,
                subtype_oid=25,
                revision="r1",
                valid_from=ts(2020, 1, 1),
            ),
            TypeRegistration(
                "db2",
                "thingarray",
                92002,
                92003,
                subtype_oid=25,
                revision="r2",
                valid_from=ts(2020, 1, 1),
            ),
        ]
    )
    batches = {
        "a": Batch("a", "db1", ts(2020, 6, 1)),
        "b": Batch("b", "db2", ts(2020, 6, 1)),
    }
    certificate = Certificate(["a", "b"], revision="r1")
    columns = [
        ColumnReference("r", "text", oid=90001),
        ColumnReference("arr", "array", oid=92002, array_oid=92003),
    ]
    with pytest.raises(CertificateConflict) as ex:
        book.certificate(certificate, batches, columns)
    assert ex.value.columns == ("arr",)


def test_decoding_text_binary_array_and_multirange():
    book = RegistrationBook(
        [
            text_range_registration(),
            multirange_registration(),
        ]
    )
    batch = Batch("a", "db1", ts(2020, 6, 1))
    columns = [
        ColumnReference("r", "text", oid=90001),
        ColumnReference("b", "binary", oid=90001),
        ColumnReference("a", "array", oid=90002, array_oid=90002),
        ColumnReference("ma", "array", oid=90002, array_oid=90002),
        ColumnReference("m", "multirange", oid=91001, element_oid=25),
    ]
    decoder = BatchDecoder(book, batch, columns)

    r1 = Range("a", "z", "[]")
    r2 = Range("b", "c", "[)")

    assert decoder.decode("r", b"[a,z]", Format.TEXT) == Range("a", "z", "[]")
    assert decoder.decode("b", bin_range(r1), Format.BINARY) == r1
    assert decoder.decode("a", b'{"[a,z]","(b,c)"}', Format.TEXT) == [
        Range("a", "z", "[]"),
        Range("b", "c", "()"),
    ]
    assert decoder.decode("a", bin_array([bin_range(r1)]), Format.BINARY) == [r1]
    assert decoder.decode("m", b"{}", Format.TEXT) == Multirange()
    assert decoder.decode(
        "m", bin_multirange([bin_range(r1), bin_range(r2)]), Format.BINARY
    ) == Multirange([r1, r2])


def test_empty_range_and_null_are_distinct():
    book = RegistrationBook([text_range_registration()])
    batch = Batch("a", "db1", ts(2020, 6, 1))
    decoder = BatchDecoder(
        book,
        batch,
        [
            ColumnReference("e", "text", oid=90001),
            ColumnReference("e2", "binary", oid=90001),
        ],
    )
    empty = decoder.decode("e", b"empty", Format.TEXT)
    empty_binary = decoder.decode("e2", b"\x01", Format.BINARY)
    assert empty.isempty
    assert empty_binary.isempty
    assert decoder.decode("e", None, Format.TEXT) is None
    assert decoder.decode("e2", None, Format.BINARY) is None


def test_two_feasible_readings_can_both_reopen():
    book = RegistrationBook(
        [
            text_range_registration("db1", "r1", 90001),
            text_range_registration("db2", "r2", 90001),
        ]
    )
    batches = {
        "a": Batch("a", "db1", ts(2020, 6, 1)),
        "b": Batch("b", "db2", ts(2020, 6, 1)),
    }
    columns = [ColumnReference("r", "text", oid=90001)]

    da = BatchDecoder(book, batches["a"], columns)
    db = BatchDecoder(book, batches["b"], columns)
    assert da.decode("r", b"[a,z]", Format.TEXT) == Range("a", "z", "[]")
    assert db.decode("r", b"[a,z]", Format.TEXT) == Range("a", "z", "[]")


def test_decoding_one_batch_does_not_affect_another():
    book = RegistrationBook(
        [
            text_range_registration("db1", "r1", 90001),
            TypeRegistration(
                "db2",
                "thingrange",
                90001,
                90002,
                subtype_oid=701,
                revision="r2",
                valid_from=ts(2020, 1, 1),
            ),
        ]
    )
    columns = [ColumnReference("r", "text", oid=90001)]
    d1 = BatchDecoder(book, Batch("a", "db1", ts(2020, 6, 1)), columns)
    d2 = BatchDecoder(book, Batch("b", "db2", ts(2020, 6, 1)), columns)

    # The two loaders are different and each result is decoded with its own
    # subtype, so assembling a result can't silently pick either one.
    assert d1._resolved["r"].subtype_oid == 25
    assert d2._resolved["r"].subtype_oid == 701
    assert d1.decode("r", b"[a,z]", Format.TEXT) == Range("a", "z", "[]")


def test_column_reference_reports_the_actual_registration():
    book = RegistrationBook([text_range_registration()])
    decoder = BatchDecoder(
        book,
        Batch("a", "db1", ts(2020, 6, 1)),
        [ColumnReference("r", "text", oid=90001)],
    )
    ref = decoder.reference("r")
    assert ref == "db1:90001:r1:r:text"


def test_unbounded_range_is_preserved():
    book = RegistrationBook([text_range_registration()])
    decoder = BatchDecoder(
        book,
        Batch("a", "db1", ts(2020, 6, 1)),
        [ColumnReference("r", "text", oid=90001)],
    )
    got = decoder.decode("r", b"(,)", Format.TEXT)
    assert got.lower_inf
    assert got.upper_inf
    assert not got.isempty


def test_closed_single_point_is_preserved():
    book = RegistrationBook([text_range_registration()])
    decoder = BatchDecoder(
        book,
        Batch("a", "db1", ts(2020, 6, 1)),
        [ColumnReference("r", "text", oid=90001)],
    )
    got = decoder.decode("r", b"[x,x]", Format.TEXT)
    assert got.lower == got.upper == "x"
    assert got.lower_inc and got.upper_inc


def test_wrong_value_count_raises_data_error():
    book = RegistrationBook([text_range_registration()])
    decoder = BatchDecoder(
        book,
        Batch("a", "db1", ts(2020, 6, 1)),
        [ColumnReference("r", "text", oid=90001)],
    )
    with pytest.raises(e.DataError):
        decoder.decode_row([b"[a,z]", b"[a,z]"], Format.TEXT)


def test_unknown_column_raises_key_error():
    book = RegistrationBook([text_range_registration()])
    decoder = BatchDecoder(
        book,
        Batch("a", "db1", ts(2020, 6, 1)),
        [ColumnReference("r", "text", oid=90001)],
    )
    with pytest.raises(KeyError):
        decoder.decode("nosuch", b"[a,z]", Format.TEXT)


def test_candidates_return_all_feasible_readings():
    book = RegistrationBook(
        [
            TypeRegistration(
                "db1",
                "thingrange",
                90001,
                90002,
                subtype_oid=25,
                revision="r1",
                valid_from=ts(2020, 1, 1),
            ),
            TypeRegistration(
                "db1",
                "thingrange",
                90003,
                90004,
                subtype_oid=25,
                revision="r2",
                valid_from=ts(2020, 1, 1),
            ),
        ]
    )
    batch = Batch("a", "db1", ts(2020, 6, 1))
    refs = [ColumnReference("r", "text", oid=90001)]
    got = book.candidates(
        "db1", batch.received, kind="text", oid=90001
    )
    assert {i.revision for i in got} == {"r1"}
    got = book.candidates(
        "db1", batch.received, kind="text", element_oid=25
    )
    assert {i.revision for i in got} == {"r1", "r2"}


def test_certificate_column_scope_avoids_unrelated_conflict():
    book = RegistrationBook(
        [
            text_range_registration("db1", "r1", 90001),
            text_range_registration("db2", "r1", 90001),
            TypeRegistration(
                "db1",
                "thingarray",
                92002,
                92003,
                subtype_oid=701,
                revision="r2",
                valid_from=ts(2020, 1, 1),
            ),
        ]
    )
    batches = {
        "a": Batch("a", "db1", ts(2020, 6, 1)),
        "b": Batch("b", "db2", ts(2020, 6, 1)),
    }
    # The certificate only covers the text column, so the array column,
    # whose registrations disagree, is not part of the certificate.
    certificate = Certificate(["a", "b"], revision="r1", columns=["r"])
    columns = [
        ColumnReference("r", "text", oid=90001),
        ColumnReference("arr", "array", oid=90002, array_oid=90003),
    ]
    readings = book.certificate(certificate, batches, columns)
    assert set(readings) == {"a", "b"}
    assert readings["a"]["r"].revision == "r1"
    assert readings["b"]["r"].revision == "r1"


def test_excerpt_is_scoped_to_the_involved_batches():
    book = RegistrationBook(
        [
            text_range_registration("db1", "r1", 90001),
            text_range_registration("db1", "r2", 90003),
            text_range_registration("db2", "r3", 90001),
        ]
    )
    batch = Batch("a", "db1", ts(2020, 6, 1))
    excerpt = book.excerpt(
        [batch], [ColumnReference("r", "text", oid=90001)]
    )
    assert len(excerpt) == 1
    assert excerpt.select("db1", batch.received, oid=90001).revision == "r1"
    with pytest.raises(ArchiveConflict):
        excerpt.select("db2", batch.received, oid=90001)


def test_signing_scope_access_does_not_grow_with_history():
    book = RegistrationBook([text_range_registration("db1", "r1", 90001)])
    batch = Batch("a", "db1", ts(2020, 6, 1))
    scope = book.signing_scope(
        [batch], [ColumnReference("r", "text", oid=90001)]
    )
    assert len(scope.excerpt) == 1

    # Adding unrelated historical registrations doesn't change the scope.
    for oid in range(91000, 91010):
        book.add(text_range_registration("db1", f"hist{oid}", oid))
    scope2 = book.signing_scope(
        [batch], [ColumnReference("r", "text", oid=90001)]
    )
    assert len(scope2.excerpt) == 1


def test_certificate_can_report_both_conflicting_certificates():
    book = RegistrationBook(
        [
            text_range_registration("db1", "r1", 90001),
            text_range_registration("db2", "r2", 90001),
        ]
    )
    batches = {
        "a": Batch("a", "db1", ts(2020, 6, 1)),
        "b": Batch("b", "db2", ts(2020, 6, 1)),
    }
    certificate = Certificate(["a", "b"], revision="r1")
    columns = [ColumnReference("r", "text", oid=90001)]
    with pytest.raises(CertificateConflict) as ex:
        book.certificate(certificate, batches, columns)
    assert ex.value.certificates == (certificate,)
    assert ex.value.columns == ("r",)


def test_conflicting_certificates_report_columns_and_both_certificates():
    book = RegistrationBook([text_range_registration("db1", "r1", 90001)])
    batches = {"a": Batch("a", "db1", ts(2020, 6, 1))}
    refs = [ColumnReference("r", "text", oid=90001)]
    c1 = Certificate(["a"], revision="r1")
    c2 = Certificate(["a"], revision="r2")
    with pytest.raises(CertificateConflict) as ex:
        book.validate_certificates([c1, c2], batches, refs)
    assert ex.value.columns == ("r",)
    assert set(ex.value.certificates) == {c1, c2}


def test_agreeing_certificates_return_the_common_revision():
    book = RegistrationBook([text_range_registration("db1", "r1", 90001)])
    batches = {"a": Batch("a", "db1", ts(2020, 6, 1))}
    refs = [ColumnReference("r", "text", oid=90001)]
    c1 = Certificate(["a"], revision="r1")
    c2 = Certificate(["a"], revision="r1")
    assert book.validate_certificates([c1, c2], batches, refs) == "r1"


def test_reference_uses_the_actual_array_and_multirange_oids():
    book = RegistrationBook(
        [
            text_range_registration("db1", "r1", 90001),
            multirange_registration("db1", "r1", 91001, 90001),
        ]
    )
    batch = Batch("a", "db1", ts(2020, 6, 1))
    columns = [
        ColumnReference("r", "text", oid=90001),
        ColumnReference("arr", "array", oid=90001, array_oid=90002),
        ColumnReference("mr", "multirange", oid=91001, element_oid=25),
    ]
    decoder = BatchDecoder(book, batch, columns)
    assert decoder.reference_oid("r") == 90001
    assert decoder.reference_oid("arr") == 90002
    assert decoder.reference_oid("mr") == 91001
    assert decoder.reference("arr") == "db1:90002:r1:arr:array"
    assert decoder.reference("mr") == "db1:91001:r1:mr:multirange"


def test_two_feasible_registrations_can_both_be_reopened():
    book = RegistrationBook(
        [
            TypeRegistration(
                "db1",
                "thingrange",
                90001,
                90002,
                subtype_oid=25,
                revision="r1",
                valid_from=ts(2020, 1, 1),
            ),
            TypeRegistration(
                "db1",
                "thingrange",
                90003,
                90004,
                subtype_oid=25,
                revision="r2",
                valid_from=ts(2020, 1, 1),
            ),
        ]
    )
    batch = Batch("a", "db1", ts(2020, 6, 1))
    refs = [ColumnReference("r", "text", element_oid=25)]
    readings = book.readings(batch, name="thingrange", refs=refs)
    assert len(readings) == 2
    assert {d.registration("r").revision for d in readings} == {"r1", "r2"}
    for decoder in readings:
        assert decoder.decode("r", b"[a,z]", Format.TEXT) == Range("a", "z", "[]")
