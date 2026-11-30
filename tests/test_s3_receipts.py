from typing import Annotated

import pytest
from pydantic import TypeAdapter, ValidationError

from pydantic_extra_types.s3 import (
    S3FormPath,
    S3IngestIssueKind,
    S3KeyEncoding,
    S3KeyEscapeError,
    S3Path,
    S3PathValidator,
    S3Receipt,
    S3VersionWitness,
    decode_s3_key,
    merge_receipts,
)

BUCKET = 'attachment-bucket'
FIRST_KEY = '/票据+a'
SECOND_KEY = '/票据%2Ba'
FIRST_KEY_EVENT = '%2F%E7%A5%A8%E6%8D%AE%2Ba'
SECOND_KEY_EVENT = '%2F%E7%A5%A8%E6%8D%AE%252Ba'


class LookupStub:
    """Local version lookup double. It never contacts an object service."""

    def __init__(self, witnesses: dict[tuple[str, str], S3VersionWitness]):
        self._witnesses = witnesses
        self.calls: list[tuple[str, str]] = []

    def __call__(self, bucket: str, key: str) -> S3VersionWitness:
        self.calls.append((bucket, key))
        return self._witnesses.get((bucket, key), S3VersionWitness())


def test_form_escape_decodes_leading_slash_plus_and_non_ascii_once() -> None:
    assert decode_s3_key(FIRST_KEY_EVENT, 'form') == FIRST_KEY


def test_form_escape_preserves_literal_plus_instead_of_turning_it_into_a_space() -> None:
    assert decode_s3_key('%2B', 'form') == '+'
    assert decode_s3_key('+', 'form') == '+'
    assert ' ' not in decode_s3_key(FIRST_KEY_EVENT, 'form')


def test_literal_percent_is_encoded_as_percent25() -> None:
    assert decode_s3_key(SECOND_KEY_EVENT, 'form') == SECOND_KEY
    assert decode_s3_key('%25', 'form') == '%'


@pytest.mark.parametrize('escaped', ['%', '%2', '%ZZ', '%E7%A5'])
def test_invalid_escapes_raise_a_distinct_error(escaped: str) -> None:
    with pytest.raises(S3KeyEscapeError):
        decode_s3_key(escaped, 'form')


def test_manifest_and_event_records_for_the_first_key_merge_into_one_original() -> None:
    manifest = S3Receipt.from_manifest(f's3://{BUCKET}/{FIRST_KEY}', version='v1')
    event = S3Receipt.from_event(f's3://{BUCKET}/{FIRST_KEY_EVENT}', version='v1')
    lookup = LookupStub({(BUCKET, FIRST_KEY): S3VersionWitness(('v1',))})

    result = merge_receipts([manifest, event], lookup=lookup)

    assert len(result.confirmed) == 1
    original = result.confirmed[0]
    assert (original.bucket, original.key, original.version) == (BUCKET, FIRST_KEY, 'v1')
    assert {evidence.source for evidence in original.evidence} == {'manifest', 'event'}
    assert {evidence.supplied_key for evidence in original.evidence} == {FIRST_KEY, FIRST_KEY_EVENT}
    assert lookup.calls == [(BUCKET, FIRST_KEY)]


def test_the_two_real_keys_are_never_merged_into_the_same_original() -> None:
    first_manifest = S3Receipt.from_manifest(f's3://{BUCKET}/{FIRST_KEY}', version='v1')
    first_event = S3Receipt.from_event(f's3://{BUCKET}/{FIRST_KEY_EVENT}', version='v1')
    second_event = S3Receipt.from_event(f's3://{BUCKET}/{SECOND_KEY_EVENT}', version='v1')
    lookup = LookupStub(
        {
            (BUCKET, FIRST_KEY): S3VersionWitness(('v1',)),
            (BUCKET, SECOND_KEY): S3VersionWitness(('v1',)),
        }
    )

    result = merge_receipts([first_manifest, first_event, second_event], lookup=lookup)

    assert {(original.key, original.version) for original in result.confirmed} == {
        (FIRST_KEY, 'v1'),
        (SECOND_KEY, 'v1'),
    }
    assert [call[1] for call in lookup.calls] == [FIRST_KEY, SECOND_KEY]


def test_explicit_upload_version_and_versionless_legacy_manifest() -> None:
    upload = S3Receipt.from_event(f's3://{BUCKET}/{FIRST_KEY_EVENT}', version='v2', content_length=42, source='upload')
    legacy = S3Receipt.from_manifest(f's3://{BUCKET}/{FIRST_KEY}', content_length=42, source='legacy-manifest')
    lookup = LookupStub({(BUCKET, FIRST_KEY): S3VersionWitness(('v1', 'v2'), {'v1': 42, 'v2': 42})})

    result = merge_receipts([upload, legacy], lookup=lookup)

    assert [(original.key, original.version) for original in result.confirmed] == [(FIRST_KEY, 'v2')]
    assert len(result.pending) == 1
    pending = result.pending[0]
    assert (pending.bucket, pending.key) == (BUCKET, FIRST_KEY)
    assert pending.candidates == ('v1', 'v2')
    assert pending.version is None
    assert pending.reason == 'ambiguous_version'
    assert [evidence.source for evidence in pending.evidence] == ['legacy-manifest']


def test_equal_content_lengths_do_not_resolve_an_ambiguous_version() -> None:
    legacy = S3Receipt.from_manifest(f's3://{BUCKET}/{FIRST_KEY}', content_length=7)
    lookup = LookupStub({(BUCKET, FIRST_KEY): S3VersionWitness(('v1', 'v2'), {'v1': 7, 'v2': 7})})

    result = merge_receipts([legacy], lookup=lookup)

    assert result.confirmed == ()
    assert len(result.pending) == 1


def test_versionless_receipt_is_confirmed_when_the_witness_is_unambiguous() -> None:
    legacy = S3Receipt.from_manifest(f's3://{BUCKET}/{FIRST_KEY}')
    lookup = LookupStub({(BUCKET, FIRST_KEY): S3VersionWitness(('v3',))})

    result = merge_receipts([legacy], lookup=lookup)

    assert [(original.key, original.version) for original in result.confirmed] == [(FIRST_KEY, 'v3')]
    assert result.pending == ()


def test_a_version_outside_the_local_witness_is_not_guessed() -> None:
    upload = S3Receipt.from_event(f's3://{BUCKET}/{FIRST_KEY_EVENT}', version='v9')
    lookup = LookupStub({(BUCKET, FIRST_KEY): S3VersionWitness(('v1', 'v2'))})

    result = merge_receipts([upload], lookup=lookup)

    assert result.confirmed == ()
    assert [issue.kind for issue in result.issues] == [S3IngestIssueKind.CONFLICTING_VERSION]


def test_blank_witness_and_invalid_escape_are_reported_separately() -> None:
    blank = S3Receipt.from_manifest(f's3://{BUCKET}/plain', version='v1')
    malformed = S3Receipt.from_event(f's3://{BUCKET}/bad%ZZ')
    lookup = LookupStub({(BUCKET, 'plain'): S3VersionWitness()})

    result = merge_receipts([blank, malformed], lookup=lookup)

    assert [issue.kind for issue in result.issues] == [
        S3IngestIssueKind.BLANK_WITNESS,
        S3IngestIssueKind.INVALID_ESCAPE,
    ]
    assert len(result.blank_witnesses) == 1
    assert len(result.invalid_escapes) == 1


def test_confirmed_description_carries_bucket_key_version_and_reads_back_verbatim() -> None:
    manifest = S3Receipt.from_manifest(f's3://{BUCKET}/{FIRST_KEY}', version='v1')
    lookup = LookupStub({(BUCKET, FIRST_KEY): S3VersionWitness(('v1',))})

    result = merge_receipts([manifest], lookup=lookup)
    description = result.confirmed[0].description

    assert description.to_dict() == {
        'bucket': BUCKET,
        'key': FIRST_KEY,
        'version': 'v1',
        'uri': f's3://{BUCKET}/{FIRST_KEY}',
    }
    readback = description.readback()
    assert readback.bucket == BUCKET
    assert readback.key == FIRST_KEY
    assert readback.last_key == '票据+a'
    assert description.versioned_uri == f's3://{BUCKET}/{FIRST_KEY}?versionId=v1'


def test_encodings_can_be_declared_per_source() -> None:
    manifest = S3Receipt(bucket=BUCKET, key=FIRST_KEY, source='manifest', version='v1')
    event = S3Receipt(bucket=BUCKET, key=FIRST_KEY_EVENT, source='event', version='v1')
    lookup = LookupStub({(BUCKET, FIRST_KEY): S3VersionWitness(('v1',))})

    result = merge_receipts(
        [manifest, event],
        encodings={'manifest': 'raw', 'event': 'url-form'},
        lookup=lookup,
    )

    assert len(result.confirmed) == 1
    assert len(result.confirmed[0].evidence) == 2


def test_undeclared_missing_source_encoding_is_reported() -> None:
    receipt = S3Receipt(bucket=BUCKET, key=FIRST_KEY_EVENT, source='unknown')
    result = merge_receipts([receipt], encodings={'manifest': 'raw'}, lookup=LookupStub({}))

    assert [issue.kind for issue in result.issues] == [S3IngestIssueKind.INVALID_ENCODING]


def test_without_a_lookup_explicit_versions_are_order_independent_and_versionless_is_blank() -> None:
    manifest = S3Receipt.from_manifest(f's3://{BUCKET}/{FIRST_KEY}', version='v1')
    event = S3Receipt.from_event(f's3://{BUCKET}/{FIRST_KEY_EVENT}', version='v1')
    legacy = S3Receipt.from_manifest(f's3://{BUCKET}/{FIRST_KEY}')

    result = merge_receipts([legacy, event, manifest])

    assert [(original.key, original.version, len(original.evidence)) for original in result.confirmed] == [
        (FIRST_KEY, 'v1', 2)
    ]
    assert [issue.kind for issue in result.issues] == [S3IngestIssueKind.BLANK_WITNESS]


def test_the_declared_ingestion_mode_can_be_attached_to_the_pydantic_type() -> None:
    adapter = TypeAdapter(Annotated[S3Path, S3PathValidator(key_encoding=S3KeyEncoding.FORM)])

    path = adapter.validate_python(f's3://{BUCKET}/{FIRST_KEY_EVENT}')

    assert path.bucket == BUCKET
    assert path.key == FIRST_KEY
    assert path.last_key == '票据+a'

    raw = TypeAdapter(S3FormPath).validate_python(f's3://{BUCKET}/{SECOND_KEY_EVENT}')
    assert raw.key == SECOND_KEY


def test_an_invalid_form_escape_is_rejected_by_the_pydantic_type() -> None:
    adapter = TypeAdapter(S3FormPath)
    with pytest.raises(ValidationError):
        adapter.validate_python(f's3://{BUCKET}/bad%ZZ')


@pytest.mark.parametrize(
    'raw,bucket,key,last_key',
    [
        (f's3://{BUCKET}/{FIRST_KEY_EVENT}', BUCKET, FIRST_KEY_EVENT, FIRST_KEY_EVENT),
        (f's3://{BUCKET}/%2F%E7%A5%A8%2Ba/path%2Ffile', BUCKET, '%2F%E7%A5%A8%2Ba/path%2Ffile', 'path%2Ffile'),
        (f's3://{BUCKET}//票据+a', BUCKET, '/票据+a', '票据+a'),
    ],
)
def test_undeclared_mode_keeps_the_existing_verbatim_key_behavior(
    raw: str, bucket: str, key: str, last_key: str
) -> None:
    path = S3Path(raw)
    assert path.bucket == bucket
    assert path.key == key
    assert path.last_key == last_key
    assert str(path) == raw


def test_undeclared_mode_keeps_type_adapter_and_json_round_trip_behavior() -> None:
    raw = f's3://{BUCKET}/%2F%E7%A5%A8%2Ba'
    adapter = TypeAdapter(S3Path)
    path = adapter.validate_python(raw)

    assert path.key == '%2F%E7%A5%A8%2Ba'
    assert adapter.validate_json(adapter.dump_json(path)).key == '%2F%E7%A5%A8%2Ba'
