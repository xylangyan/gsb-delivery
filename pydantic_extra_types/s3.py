"""The `pydantic_extra_types.s3` module provides the
[`S3Path`][pydantic_extra_types.s3.S3Path] data type.

A simple AWS S3 URLs parser.
It also provides the `Bucket`, `Key` component.

The module also contains helpers for reconciling attachment receipts that arrive
through two different ingestion paths:

* a supplier manifest validated as an [`S3Path`][pydantic_extra_types.s3.S3Path],
  where keys are written verbatim by the supplier;
* an upload event, where keys are URL-form escaped as described by the event.

Use [`merge_receipts`][pydantic_extra_types.s3.merge_receipts] to decode every
receipt according to the encoding declared for its source, merge receipts that
resolve to the same `(bucket, key, version)` original, and leave an ambiguous
versionless receipt pending review instead of guessing a version.

Decoding is intentionally narrow: a form-encoded key is percent-decoded exactly
once, a literal `+` stays `+` (it never becomes a space), and a literal `%` in
the original key must arrive as `%25`. No object service is contacted by these
helpers.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Annotated, Any, ClassVar, Protocol, runtime_checkable

from pydantic import GetCoreSchemaHandler
from pydantic_core import core_schema

_HEX_DIGITS = frozenset('0123456789abcdefABCDEF')
_LOOKUP_MISS = object()


class S3KeyError(ValueError):
    """Base class for errors raised while decoding an S3 object key."""


class S3KeyEscapeError(S3KeyError):
    """Raised when a URL-form escaped S3 key contains an invalid percent escape."""


class S3KeyEncodingError(S3KeyError):
    """Raised when an unknown or undeclared S3 key encoding is used."""


class S3KeyEncoding(str, Enum):
    """How the key of an incoming S3 receipt is encoded.

    `RAW` keys are used exactly as written by the source. `FORM` keys are
    URL-form escaped and are decoded once; a literal `+` is preserved and never
    converted to a space.
    """

    RAW = 'raw'
    FORM = 'form'


_ENCODING_ALIASES: dict[str, S3KeyEncoding] = {
    'raw': S3KeyEncoding.RAW,
    'verbatim': S3KeyEncoding.RAW,
    'literal': S3KeyEncoding.RAW,
    'asis': S3KeyEncoding.RAW,
    'as-is': S3KeyEncoding.RAW,
    'as_is': S3KeyEncoding.RAW,
    'plain': S3KeyEncoding.RAW,
    'none': S3KeyEncoding.RAW,
    'form': S3KeyEncoding.FORM,
    'url': S3KeyEncoding.FORM,
    'url-form': S3KeyEncoding.FORM,
    'url_form': S3KeyEncoding.FORM,
    'urlencoded': S3KeyEncoding.FORM,
    'url-encoded': S3KeyEncoding.FORM,
    'url_encoded': S3KeyEncoding.FORM,
    'percent': S3KeyEncoding.FORM,
    'percent-encoded': S3KeyEncoding.FORM,
    'percent_encoded': S3KeyEncoding.FORM,
}


def coerce_key_encoding(encoding: S3KeyEncoding | str) -> S3KeyEncoding:
    """Return the [`S3KeyEncoding`][pydantic_extra_types.s3.S3KeyEncoding] for `encoding`.

    Both enum members and common string spellings such as `'raw'`, `'form'`,
    `'url-encoded'`, and `'verbatim'` are accepted.
    """
    if isinstance(encoding, S3KeyEncoding):
        return encoding
    if isinstance(encoding, str):
        normalized = encoding.strip().lower()
        if normalized in _ENCODING_ALIASES:
            return _ENCODING_ALIASES[normalized]
    raise S3KeyEncodingError(f'Unknown S3 key encoding: {encoding!r}')


def decode_s3_key(key: str, encoding: S3KeyEncoding | str = S3KeyEncoding.RAW) -> str:
    """Decode an S3 object key according to `encoding`.

    `RAW` keys are returned unchanged, including literal `%` and `+`
    characters. `FORM` keys are percent-decoded exactly once:

    * `%2B` becomes `+`, and a literal `+` stays `+`; it never becomes a space;
    * `%25` becomes `%`, so a supplied `%252B` becomes the literal `%2B`, not `+`;
    * encoded UTF-8 bytes such as `%E7%A5%A8` are decoded to text;
    * malformed escapes such as `%`, `%2`, `%ZZ`, or invalid UTF-8 raise
      [`S3KeyEscapeError`][pydantic_extra_types.s3.S3KeyEscapeError].

    Leading, trailing, and repeated slashes are preserved.
    """
    encoding = coerce_key_encoding(encoding)
    if not isinstance(key, str):
        raise S3KeyError(f'S3 key must be a string, got {type(key).__name__}')

    if encoding is S3KeyEncoding.RAW:
        return key

    decoded = bytearray()
    index = 0
    while index < len(key):
        character = key[index]
        if character == '%':
            escape = key[index + 1 : index + 3]
            if len(escape) != 2 or any(digit not in _HEX_DIGITS for digit in escape):
                raise S3KeyEscapeError(f'Invalid percent escape in S3 key: {key!r}')
            decoded.append(int(escape, 16))
            index += 3
            continue
        try:
            decoded.extend(character.encode('utf-8'))
        except UnicodeEncodeError as exc:  # pragma: no cover - lone surrogates are not valid S3 keys
            raise S3KeyEscapeError(f'Invalid S3 key text: {key!r}') from exc
        index += 1

    try:
        return decoded.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise S3KeyEscapeError(f'Invalid UTF-8 in escaped S3 key: {key!r}') from exc


class S3Path(str):
    """An object representing a valid S3 path.
    This type also allows you to access the `bucket` and `key` component of the S3 path.
    It also contains the `last_key` which represents the last part of the path (typically a file).

    By default keys are kept exactly as written, so existing `S3Path`, `key`, and
    `last_key` behavior is unchanged. Passing `key_encoding='form'` declares that
    the key portion is URL-form escaped and should be decoded once.

    ```python
    from pydantic import BaseModel
    from pydantic_extra_types.s3 import S3Path


    class TestModel(BaseModel):
        path: S3Path


    p = 's3://my-data-bucket/2023/08/29/sales-report.csv'
    model = TestModel(path=p)
    model

    # > TestModel(path=S3Path('s3://my-data-bucket/2023/08/29/sales-report.csv'))

    model.path.bucket

    # > 'my-data-bucket'
    ```

    For a declared ingestion mode, prefer
    [`S3PathValidator`][pydantic_extra_types.s3.S3PathValidator] so the encoding is
    attached to the type rather than repeated at every call site.
    """

    patt: ClassVar[re.Pattern[str]] = re.compile(r'^s3://([^/]+)/([\s\S]+)$')
    default_key_encoding: ClassVar[S3KeyEncoding | str | None] = None

    _key_encoding: S3KeyEncoding | str | None

    def __new__(
        cls,
        value: str,
        *,
        key_encoding: S3KeyEncoding | str | None = None,
    ) -> S3Path:
        instance = super().__new__(cls, value)
        instance._key_encoding = cls.default_key_encoding if key_encoding is None else key_encoding
        return instance

    def __init__(
        self,
        value: str,
        *,
        key_encoding: S3KeyEncoding | str | None = None,
    ) -> None:
        _, _ = value, key_encoding
        self.value = str.__str__(self)
        match = self.patt.fullmatch(self.value)
        if match is None:
            raise ValueError(f'Invalid S3 path: {self.value!r}')
        self.bucket: str = match.group(1)
        raw_key = match.group(2)
        self.key: str = decode_s3_key(raw_key, self._key_encoding) if self._key_encoding is not None else raw_key
        self.last_key: str = self.key.rstrip('/').rsplit('/', 1)[-1]

    def __getnewargs_ex__(self) -> tuple[tuple[str], dict[str, Any]]:
        return (self.value,), {'key_encoding': self._key_encoding}

    @classmethod
    def from_form(cls, value: str) -> S3Path:
        """Build a path whose key is URL-form escaped."""
        return cls(value, key_encoding=S3KeyEncoding.FORM)

    @classmethod
    def from_raw(cls, value: str) -> S3Path:
        """Build a path whose key is used verbatim."""
        return cls(value, key_encoding=S3KeyEncoding.RAW)

    @classmethod
    def parse(cls, value: str, *, key_encoding: S3KeyEncoding | str | None = None) -> S3Path:
        """Build a path with an explicit key encoding."""
        return cls(value, key_encoding=key_encoding)

    @classmethod
    def from_key(cls, bucket: str, key: str, *, key_encoding: S3KeyEncoding | str | None = None) -> S3Path:
        """Build a path from a bucket and a key, preserving the key exactly."""
        return cls(f's3://{bucket}/{key}', key_encoding=key_encoding)

    def __str__(self) -> str:  # pragma: no cover
        return self.value

    def __repr__(self) -> str:  # pragma: no cover
        return f'{self.__class__.__name__}({self.value!r})'

    @classmethod
    def _validate(cls, __input_value: str, /, _: core_schema.ValidationInfo) -> S3Path:
        return cls(__input_value)

    @classmethod
    def __get_pydantic_core_schema__(cls, source: type[Any], handler: GetCoreSchemaHandler) -> core_schema.CoreSchema:
        _, _ = source, handler
        return core_schema.with_info_after_validator_function(
            cls._validate,
            core_schema.str_schema(pattern=cls.patt),
        )


@dataclass(frozen=True)
class S3PathValidator:
    """Declare the key encoding used by a source when validating an `S3Path`.

    This is the explicit opt-in for the ingestion mode. Without it, `S3Path`
    keeps its existing verbatim-key behavior.

    ```python
    from typing import Annotated

    from pydantic import TypeAdapter
    from pydantic_extra_types.s3 import S3Path, S3PathValidator

    EventPath = Annotated[S3Path, S3PathValidator(key_encoding='form')]
    path = TypeAdapter(EventPath).validate_python('s3://bucket/%2F%E7%A5%A8%2Ba')
    assert path.key == '/票+a'
    ```
    """

    key_encoding: S3KeyEncoding | str = S3KeyEncoding.RAW
    """The encoding of the key portion of the S3 path."""

    def __get_pydantic_core_schema__(self, source: type[Any], handler: GetCoreSchemaHandler) -> core_schema.CoreSchema:
        _, _ = source, handler
        return core_schema.with_info_after_validator_function(
            self._validate,
            core_schema.str_schema(pattern=S3Path.patt),
        )

    def _validate(self, value: str, _: core_schema.ValidationInfo) -> S3Path:
        return S3Path(value, key_encoding=self.key_encoding)


S3FormPath = Annotated[S3Path, S3PathValidator(key_encoding=S3KeyEncoding.FORM)]
"""An `S3Path` whose key is declared URL-form escaped."""

S3RawPath = Annotated[S3Path, S3PathValidator(key_encoding=S3KeyEncoding.RAW)]
"""An `S3Path` whose key is declared verbatim."""


@dataclass(frozen=True)
class S3Receipt:
    """A record from a manifest or an upload event.

    `bucket` and `key` are the values supplied by the source. `encoding`
    declares how `key` must be decoded; when it is `None`, the encoding is
    resolved from the caller supplied `encodings` map (or defaults to raw).
    A `version` pins the original object; when it is `None`, the version must
    be resolved from a local lookup.

    `content_length` is retained as evidence but is never consulted when
    choosing between versions.
    """

    bucket: str
    key: str
    encoding: S3KeyEncoding | str | None = None
    version: str | None = None
    content_length: int | None = None
    source: str | None = None
    """A caller supplied label for the ingestion path, for example `'manifest'` or `'event'`."""

    @classmethod
    def from_uri(
        cls,
        uri: str,
        *,
        encoding: S3KeyEncoding | str | None = None,
        version: str | None = None,
        content_length: int | None = None,
        source: str | None = None,
    ) -> S3Receipt:
        """Build a receipt from an S3 URI, keeping the key exactly as supplied."""
        path = S3Path(uri)
        return cls(
            bucket=path.bucket,
            key=path.key,
            encoding=encoding,
            version=version,
            content_length=content_length,
            source=source,
        )

    @classmethod
    def from_manifest(
        cls,
        uri: str,
        *,
        version: str | None = None,
        content_length: int | None = None,
        source: str = 'manifest',
    ) -> S3Receipt:
        """Build a receipt from a supplier manifest, whose key is used verbatim."""
        return cls.from_uri(
            uri,
            encoding=S3KeyEncoding.RAW,
            version=version,
            content_length=content_length,
            source=source,
        )

    @classmethod
    def from_event(
        cls,
        uri: str,
        *,
        version: str | None = None,
        content_length: int | None = None,
        source: str = 'event',
    ) -> S3Receipt:
        """Build a receipt from an upload event, whose key is URL-form escaped."""
        return cls.from_uri(
            uri,
            encoding=S3KeyEncoding.FORM,
            version=version,
            content_length=content_length,
            source=source,
        )

    @classmethod
    def from_manifest_key(
        cls,
        bucket: str,
        key: str,
        *,
        version: str | None = None,
        content_length: int | None = None,
        source: str = 'manifest',
    ) -> S3Receipt:
        """Build a manifest receipt from a bucket and a verbatim key."""
        return cls(
            bucket=bucket,
            key=key,
            encoding=S3KeyEncoding.RAW,
            version=version,
            content_length=content_length,
            source=source,
        )

    @classmethod
    def from_event_key(
        cls,
        bucket: str,
        key: str,
        *,
        version: str | None = None,
        content_length: int | None = None,
        source: str = 'event',
    ) -> S3Receipt:
        """Build an upload-event receipt from a bucket and a form-escaped key."""
        return cls(
            bucket=bucket,
            key=key,
            encoding=S3KeyEncoding.FORM,
            version=version,
            content_length=content_length,
            source=source,
        )

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> S3Receipt:
        """Build a receipt from a mapping with `bucket`/`key` or `uri`/`path`."""
        source = value.get('source')
        version = value.get('version')
        content_length = value.get('content_length', value.get('length', value.get('size')))
        encoding = value.get('encoding', value.get('key_encoding'))
        uri = value.get('uri', value.get('path', value.get('s3_uri')))
        if uri is not None:
            return cls.from_uri(
                str(uri),
                encoding=encoding,
                version=version,
                content_length=content_length,
                source=source,
            )
        return cls(
            bucket=str(value.get('bucket', '')),
            key=str(value.get('key', '')),
            encoding=encoding,
            version=version,
            content_length=content_length,
            source=source,
        )

    @property
    def supplied_key(self) -> str:
        """The key exactly as supplied by the source."""
        return self.key

    @property
    def decoded_key(self) -> str:
        """Return the decoded original key for this receipt."""
        return decode_s3_key(self.key, self.encoding if self.encoding is not None else S3KeyEncoding.RAW)

    @property
    def original_key(self) -> str:
        """Alias for [`decoded_key`][pydantic_extra_types.s3.S3Receipt.decoded_key]."""
        return self.decoded_key


@dataclass(frozen=True)
class S3VersionWitness:
    """The local lookup result that can prove which object versions exist.

    `content_lengths` is optional evidence attached to versions. It is never
    consulted when deciding between multiple candidate versions.
    """

    versions: tuple[str, ...] = ()
    content_lengths: Mapping[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        versions = self.versions
        if isinstance(versions, str):
            versions = (versions,)
        cleaned = tuple(
            dict.fromkeys(version.strip() for version in versions if isinstance(version, str) and version.strip())
        )
        object.__setattr__(self, 'versions', cleaned)
        lengths = self.content_lengths or {}
        if not isinstance(lengths, Mapping):
            lengths = dict(zip(cleaned, lengths))
        object.__setattr__(self, 'content_lengths', {str(key): int(value) for key, value in lengths.items()})

    @property
    def version(self) -> str | None:
        """The single witnessed version, or `None` when blank or ambiguous."""
        return self.versions[0] if len(self.versions) == 1 else None

    @property
    def is_blank(self) -> bool:
        return not self.versions

    @property
    def is_ambiguous(self) -> bool:
        return len(self.versions) > 1

    def content_length(self, version: str) -> int | None:
        """Return the recorded content length for `version`, if any."""
        return self.content_lengths.get(version)


@dataclass(frozen=True)
class S3VersionEvidence:
    """A single version returned by a local lookup double."""

    version: str
    content_length: int | None = None
    witness: str | None = None


@runtime_checkable
class S3VersionLookup(Protocol):
    """Callable local lookup used to prove object versions.

    It receives the actual bucket and the decoded original key. Implementations
    in production should query the local index; tests should use stubs and must
    not contact the object service.
    """

    def __call__(self, bucket: str, key: str) -> Any: ...


@dataclass(frozen=True)
class S3ReceiptEvidence:
    """Evidence that a receipt contributed to a deduplicated original."""

    receipt: S3Receipt
    encoding: S3KeyEncoding
    decoded_key: str

    @property
    def source(self) -> str | None:
        return self.receipt.source

    @property
    def bucket(self) -> str:
        return self.receipt.bucket

    @property
    def supplied_key(self) -> str:
        """The key exactly as supplied by the source."""
        return self.receipt.key

    @property
    def original_key(self) -> str:
        """The decoded original key."""
        return self.decoded_key

    @property
    def version(self) -> str | None:
        return self.receipt.version

    @property
    def content_length(self) -> int | None:
        return self.receipt.content_length


@dataclass(frozen=True)
class S3ObjectDescription:
    """A verbatim, read-back-safe description of a confirmed original.

    `key` is the decoded original key. Parsing `uri` with
    [`S3Path`][pydantic_extra_types.s3.S3Path] returns the same key, so the
    description can be stored and later used to read the object without
    re-encoding surprises.
    """

    bucket: str
    key: str
    version: str

    def __post_init__(self) -> None:
        if not self.bucket:
            raise ValueError('S3 bucket is required')
        if self.key == '':
            raise ValueError('S3 key is required')
        if not self.version:
            raise ValueError('S3 version is required')

    @property
    def original_key(self) -> str:
        return self.key

    @property
    def uri(self) -> str:
        return f's3://{self.bucket}/{self.key}'

    @property
    def s3_uri(self) -> str:
        return self.uri

    @property
    def versioned_uri(self) -> str:
        """A URI carrying the confirmed version as a query parameter."""
        return f'{self.uri}?versionId={self.version}'

    @property
    def s3_path(self) -> S3Path:
        return self.to_s3_path()

    def to_s3_path(self) -> S3Path:
        """Parse the description back into a path with a verbatim key."""
        return S3Path(self.uri)

    def readback(self) -> S3Path:
        """Return a path whose `key` equals [`key`][pydantic_extra_types.s3.S3ObjectDescription.key]."""
        path = S3Path(self.uri)
        if path.key != self.key:  # pragma: no cover - guarded by construction
            raise ValueError(f'S3 key did not round-trip: {self.key!r} != {path.key!r}')
        return path

    read_back = readback

    def describe(self) -> dict[str, str]:
        return self.to_dict()

    def to_dict(self) -> dict[str, str]:
        return {'bucket': self.bucket, 'key': self.key, 'version': self.version, 'uri': self.uri}

    def as_tuple(self) -> tuple[str, str, str]:
        return (self.bucket, self.key, self.version)

    def __str__(self) -> str:  # pragma: no cover
        return self.uri


@dataclass(frozen=True)
class S3ObjectRef:
    """A confirmed original object, ready to be handed off and read back.

    `key` is the decoded original key and is retained verbatim. `uri` can be
    parsed back with `S3Path` without losing that key.
    """

    bucket: str
    key: str
    version: str
    evidence: tuple[S3ReceiptEvidence, ...] = ()

    @property
    def original_key(self) -> str:
        """The decoded original key."""
        return self.key

    @property
    def uri(self) -> str:
        return f's3://{self.bucket}/{self.key}'

    @property
    def s3_uri(self) -> str:
        return self.uri

    @property
    def versioned_uri(self) -> str:
        return f'{self.uri}?versionId={self.version}'

    @property
    def description(self) -> S3ObjectDescription:
        """A description that can be stored and read back verbatim."""
        return S3ObjectDescription(bucket=self.bucket, key=self.key, version=self.version)

    @property
    def sources(self) -> tuple[str | None, ...]:
        return tuple(item.source for item in self.evidence)

    def to_s3_path(self) -> S3Path:
        """Return a path that reads the original key back verbatim."""
        return S3Path(self.uri)

    def readback(self) -> S3Path:
        return self.to_s3_path()

    read_back = readback

    def describe(self) -> dict[str, str]:
        """Return the handoff fields: actual bucket, original key, and version."""
        return self.description.to_dict()

    def as_dict(self) -> dict[str, str]:
        """Alias for [`describe`][pydantic_extra_types.s3.S3ObjectRef.describe]."""
        return self.describe()

    def as_tuple(self) -> tuple[str, str, str]:
        return (self.bucket, self.key, self.version)

    def __str__(self) -> str:  # pragma: no cover
        return self.uri


@dataclass(frozen=True)
class S3PendingReview:
    """A versionless receipt that cannot be assigned to one version yet.

    The original is kept together with every candidate version and the
    contributing receipts. Equal content lengths do not resolve the ambiguity.
    """

    bucket: str
    key: str
    candidates: tuple[str, ...]
    evidence: tuple[S3ReceiptEvidence, ...] = ()
    reason: str = 'ambiguous_version'

    @property
    def original_key(self) -> str:
        return self.key

    @property
    def candidate_versions(self) -> tuple[str, ...]:
        return self.candidates

    @property
    def uri(self) -> str:
        return f's3://{self.bucket}/{self.key}'

    @property
    def version(self) -> None:
        """Always `None`: a pending review has no confirmed version."""
        return None

    @property
    def status(self) -> str:
        return 'pending_review'

    def describe(self) -> dict[str, Any]:
        return {
            'bucket': self.bucket,
            'key': self.key,
            'version': None,
            'candidates': self.candidates,
            'reason': self.reason,
        }


class S3IngestIssueKind(str, Enum):
    """Why a receipt could not be reconciled.

    Blank witnesses and invalid escapes are deliberately distinct kinds so
    callers can report them separately.
    """

    INVALID_ESCAPE = 'invalid_escape'
    BLANK_WITNESS = 'blank_witness'
    CONFLICTING_VERSION = 'conflicting_version'
    INVALID_ENCODING = 'invalid_encoding'
    INVALID_KEY = 'invalid_key'
    LOOKUP_ERROR = 'lookup_error'


@dataclass(frozen=True)
class S3IngestIssue:
    """A single rejected or incomplete receipt.

    Blank witnesses and invalid escapes use distinct `kind` values so callers
    can report them separately.
    """

    kind: S3IngestIssueKind
    message: str
    receipt: S3Receipt | None = None
    bucket: str | None = None
    key: str | None = None
    source: str | None = None

    @property
    def code(self) -> str:
        return self.kind.value

    @property
    def is_blank_witness(self) -> bool:
        return self.kind is S3IngestIssueKind.BLANK_WITNESS

    @property
    def is_invalid_escape(self) -> bool:
        return self.kind is S3IngestIssueKind.INVALID_ESCAPE


@dataclass(frozen=True)
class S3MergeResult:
    """The handoff produced by [`merge_receipts`][pydantic_extra_types.s3.merge_receipts]."""

    confirmed: tuple[S3ObjectRef, ...] = ()
    pending: tuple[S3PendingReview, ...] = ()
    issues: tuple[S3IngestIssue, ...] = ()

    @property
    def originals(self) -> tuple[S3ObjectRef, ...]:
        """Alias for `confirmed`."""
        return self.confirmed

    @property
    def handoff(self) -> tuple[S3ObjectRef, ...]:
        """Alias for `confirmed`."""
        return self.confirmed

    @property
    def needs_review(self) -> tuple[S3PendingReview, ...]:
        """Alias for `pending`."""
        return self.pending

    @property
    def pending_review(self) -> tuple[S3PendingReview, ...]:
        """Alias for `pending`."""
        return self.pending

    @property
    def errors(self) -> tuple[S3IngestIssue, ...]:
        """Alias for `issues`."""
        return self.issues

    @property
    def descriptions(self) -> tuple[S3ObjectDescription, ...]:
        return tuple(item.description for item in self.confirmed)

    @property
    def blank_witnesses(self) -> tuple[S3IngestIssue, ...]:
        return self.issues_of_kind(S3IngestIssueKind.BLANK_WITNESS)

    @property
    def invalid_escapes(self) -> tuple[S3IngestIssue, ...]:
        return self.issues_of_kind(S3IngestIssueKind.INVALID_ESCAPE)

    def issues_of_kind(self, kind: S3IngestIssueKind | str) -> tuple[S3IngestIssue, ...]:
        kind = kind if isinstance(kind, S3IngestIssueKind) else S3IngestIssueKind(kind)
        return tuple(issue for issue in self.issues if issue.kind is kind)


def _issue(
    kind: S3IngestIssueKind,
    message: str,
    receipt: S3Receipt | None = None,
    bucket: str | None = None,
    key: str | None = None,
    source: str | None = None,
) -> S3IngestIssue:
    return S3IngestIssue(
        kind=kind,
        message=message,
        receipt=receipt,
        bucket=bucket,
        key=key,
        source=source if source is not None else (receipt.source if receipt is not None else None),
    )


def _resolve_encoding(
    receipt: S3Receipt,
    encodings: Mapping[str, S3KeyEncoding | str] | S3KeyEncoding | str | None,
) -> S3KeyEncoding:
    if receipt.encoding is not None:
        return coerce_key_encoding(receipt.encoding)
    if encodings is None:
        return S3KeyEncoding.RAW
    if isinstance(encodings, (str, S3KeyEncoding)):
        return coerce_key_encoding(encodings)
    if not isinstance(encodings, Mapping):
        raise S3KeyEncodingError(f'Invalid encodings declaration: {encodings!r}')

    source = receipt.source
    if source is not None:
        if source in encodings:
            return coerce_key_encoding(encodings[source])
        if 'default' in encodings:
            return coerce_key_encoding(encodings['default'])
        if '*' in encodings:
            return coerce_key_encoding(encodings['*'])
        raise S3KeyEncodingError(f'No encoding declared for S3 receipt source {source!r}')
    if len(encodings) == 1:
        return coerce_key_encoding(next(iter(encodings.values())))
    if 'default' in encodings:
        return coerce_key_encoding(encodings['default'])
    if '*' in encodings:
        return coerce_key_encoding(encodings['*'])
    raise S3KeyEncodingError('No encoding declared for an S3 receipt without a source label')


def _coerce_receipt(value: S3Receipt | Mapping[str, Any] | str) -> S3Receipt:
    if isinstance(value, S3Receipt):
        return value
    if isinstance(value, Mapping):
        return S3Receipt.from_mapping(value)
    if isinstance(value, str):
        return S3Receipt.from_uri(value)
    raise TypeError(f'Expected S3Receipt, mapping, or S3 URI, got {type(value).__name__}')


def _lookup_witness(lookup: Any, bucket: str, key: str) -> Any:
    if isinstance(lookup, Mapping):
        if (bucket, key) in lookup:
            return lookup[(bucket, key)]
        uri = f's3://{bucket}/{key}'
        if uri in lookup:
            return lookup[uri]
        if key in lookup:
            return lookup[key]
        return _LOOKUP_MISS
    if callable(lookup):
        return lookup(bucket, key)
    raise TypeError('lookup must be a callable or a mapping')


def _witness_from_items(items: Iterable[Any]) -> S3VersionWitness:
    versions: list[str] = []
    lengths: dict[str, int] = {}
    for item in items:
        if isinstance(item, S3VersionEvidence):
            versions.append(item.version)
            if item.content_length is not None:
                lengths[item.version] = item.content_length
        elif isinstance(item, str):
            versions.append(item)
        elif hasattr(item, 'version'):
            version = str(item.version)
            versions.append(version)
            content_length = getattr(item, 'content_length', None)
            if content_length is not None:
                lengths[version] = int(content_length)
        elif isinstance(item, (tuple, list)) and len(item) == 2:
            version = str(item[0])
            versions.append(version)
            if item[1] is not None:
                lengths[version] = int(item[1])
        else:
            versions.append(str(item))
    return S3VersionWitness(tuple(versions), lengths)


def _coerce_witness(value: Any) -> S3VersionWitness:
    if value is _LOOKUP_MISS or value is None:
        return S3VersionWitness()
    if isinstance(value, S3VersionWitness):
        return value
    if isinstance(value, S3VersionEvidence):
        lengths = {value.version: value.content_length} if value.content_length is not None else {}
        return S3VersionWitness((value.version,), lengths)
    if isinstance(value, str):
        return S3VersionWitness((value,))
    if hasattr(value, 'versions'):
        lengths = getattr(value, 'content_lengths', None) or getattr(value, 'lengths', None) or {}
        return S3VersionWitness(tuple(getattr(value, 'versions') or ()), lengths)
    if hasattr(value, 'version'):
        version = str(value.version)
        content_length = getattr(value, 'content_length', None)
        lengths = {version: content_length} if content_length is not None else {}
        return S3VersionWitness((version,), lengths)
    if isinstance(value, Mapping):
        if 'versions' in value or 'version' in value:
            versions = value.get('versions', value.get('version'))
            lengths = value.get('content_lengths', value.get('lengths', {}))
            return S3VersionWitness(versions or (), lengths or {})
        return S3VersionWitness(tuple(str(version) for version in value), value)
    if isinstance(value, Iterable):
        return _witness_from_items(value)
    return S3VersionWitness((str(value),))


def _prepare_receipt(
    raw_receipt: S3Receipt | Mapping[str, Any] | str,
    encodings: Mapping[str, S3KeyEncoding | str] | S3KeyEncoding | str | None,
) -> tuple[S3ReceiptEvidence, str | None] | S3IngestIssue:
    try:
        receipt = _coerce_receipt(raw_receipt)
    except (TypeError, ValueError) as exc:
        return _issue(S3IngestIssueKind.INVALID_KEY, str(exc))

    bucket = receipt.bucket
    if not isinstance(bucket, str) or not bucket.strip():
        return _issue(S3IngestIssueKind.INVALID_KEY, 'S3 bucket is blank', receipt)
    if not isinstance(receipt.key, str) or receipt.key == '':
        return _issue(S3IngestIssueKind.INVALID_KEY, 'S3 key is blank', receipt, bucket)

    try:
        encoding = _resolve_encoding(receipt, encodings)
    except S3KeyEncodingError as exc:
        return _issue(S3IngestIssueKind.INVALID_ENCODING, str(exc), receipt, bucket)

    try:
        decoded_key = decode_s3_key(receipt.key, encoding)
    except S3KeyError as exc:
        return _issue(S3IngestIssueKind.INVALID_ESCAPE, str(exc), receipt, bucket)

    version: str | None = None
    if receipt.version is not None:
        if not isinstance(receipt.version, str) or not receipt.version.strip():
            return _issue(S3IngestIssueKind.BLANK_WITNESS, 'Receipt version is blank', receipt, bucket, decoded_key)
        version = receipt.version.strip()

    return S3ReceiptEvidence(receipt=receipt, encoding=encoding, decoded_key=decoded_key), version


def _witness_for(
    lookup: S3VersionLookup | Mapping[Any, Any],
    witnesses: dict[tuple[str, str], S3VersionWitness | Exception],
    bucket: str,
    key: str,
) -> S3VersionWitness | Exception:
    witness_key = (bucket, key)
    if witness_key not in witnesses:
        try:
            witnesses[witness_key] = _coerce_witness(_lookup_witness(lookup, bucket, key))
        except Exception as exc:  # pragma: no cover - defensive: a lookup double may fail
            witnesses[witness_key] = exc
    return witnesses[witness_key]


def _apply_receipt(
    evidence: S3ReceiptEvidence,
    version: str | None,
    *,
    lookup: S3VersionLookup | Mapping[Any, Any] | None,
    witnesses: dict[tuple[str, str], S3VersionWitness | Exception],
    confirmed: dict[tuple[str, str, str], list[S3ReceiptEvidence]],
    pending: dict[tuple[str, str], tuple[tuple[str, ...], list[S3ReceiptEvidence]]],
    issues: list[S3IngestIssue],
) -> None:
    bucket, decoded_key = evidence.bucket, evidence.decoded_key
    receipt = evidence.receipt

    if lookup is None:
        # Without a local lookup an explicit version is the receipt's own
        # proof; a versionless receipt has nothing to prove its version.
        if version is None:
            issues.append(
                _issue(
                    S3IngestIssueKind.BLANK_WITNESS,
                    'No local version witness was supplied',
                    receipt,
                    bucket,
                    decoded_key,
                )
            )
            return
        confirmed.setdefault((bucket, decoded_key, version), []).append(evidence)
        return

    witness = _witness_for(lookup, witnesses, bucket, decoded_key)
    if isinstance(witness, Exception):  # pragma: no cover - defensive
        issues.append(_issue(S3IngestIssueKind.LOOKUP_ERROR, str(witness), receipt, bucket, decoded_key))
        return

    candidates = witness.versions
    if not candidates:
        issues.append(
            _issue(
                S3IngestIssueKind.BLANK_WITNESS,
                'Local lookup returned no version witness',
                receipt,
                bucket,
                decoded_key,
            )
        )
        return

    if version is not None:
        if version not in candidates:
            issues.append(
                _issue(
                    S3IngestIssueKind.CONFLICTING_VERSION,
                    f'Version {version!r} is not in local witness {candidates!r}',
                    receipt,
                    bucket,
                    decoded_key,
                )
            )
            return
        confirmed.setdefault((bucket, decoded_key, version), []).append(evidence)
        return

    if len(candidates) == 1:
        confirmed.setdefault((bucket, decoded_key, candidates[0]), []).append(evidence)
        return

    existing_pending = pending.get((bucket, decoded_key))
    if existing_pending is None:
        pending[(bucket, decoded_key)] = (candidates, [evidence])
    else:
        existing_pending[1].append(evidence)


def merge_receipts(
    receipts: Iterable[S3Receipt | Mapping[str, Any] | str],
    *,
    encodings: Mapping[str, S3KeyEncoding | str] | S3KeyEncoding | str | None = None,
    lookup: S3VersionLookup | Mapping[Any, Any] | None = None,
) -> S3MergeResult:
    """Merge manifest and upload receipts that truly point to the same original.

    `encodings` declares the encoding used by each source, for example
    `{'manifest': 'raw', 'event': 'form'}`. A receipt may also carry its own
    `encoding`, which takes precedence over the per-source declaration.

    `lookup` supplies local version evidence. It may be a callable
    `lookup(bucket, key)` or a mapping keyed by `(bucket, key)`, the full S3 URI,
    or the decoded key. The decoded original key is passed to the lookup; the
    object service is never called.

    Resolution rules:

    * a receipt with an explicit version is confirmed only when that version is
      present in the local witness; a blank witness or a different witnessed
      version produces an issue instead of a guess;
    * a versionless receipt is confirmed when the witness names exactly one
      version;
    * a versionless receipt with multiple candidate versions is left in
      `pending`, even when the candidates have equal content lengths;
    * a blank witness produces a `blank_witness` issue and a malformed form
      escape produces a distinct `invalid_escape` issue.

    Confirmed objects are deduplicated by `(bucket, decoded key, version)` and
    retain every contributing receipt as evidence, including the key exactly as
    each source supplied it.
    """
    confirmed: dict[tuple[str, str, str], list[S3ReceiptEvidence]] = {}
    pending: dict[tuple[str, str], tuple[tuple[str, ...], list[S3ReceiptEvidence]]] = {}
    issues: list[S3IngestIssue] = []
    witnesses: dict[tuple[str, str], S3VersionWitness | Exception] = {}

    for raw_receipt in receipts:
        prepared = _prepare_receipt(raw_receipt, encodings)
        if isinstance(prepared, S3IngestIssue):
            issues.append(prepared)
            continue
        evidence, version = prepared
        _apply_receipt(
            evidence,
            version,
            lookup=lookup,
            witnesses=witnesses,
            confirmed=confirmed,
            pending=pending,
            issues=issues,
        )

    confirmed_objects = tuple(
        S3ObjectRef(bucket=bucket, key=key, version=version, evidence=tuple(evidence))
        for (bucket, key, version), evidence in confirmed.items()
    )
    pending_reviews = tuple(
        S3PendingReview(bucket=bucket, key=key, candidates=candidates, evidence=tuple(evidence))
        for (bucket, key), (candidates, evidence) in pending.items()
    )
    return S3MergeResult(confirmed=confirmed_objects, pending=pending_reviews, issues=tuple(issues))


merge_s3_receipts = merge_receipts
"""Alias for [`merge_receipts`][pydantic_extra_types.s3.merge_receipts]."""


__all__ = [
    'S3FormPath',
    'S3IngestIssue',
    'S3IngestIssueKind',
    'S3KeyEncoding',
    'S3KeyEncodingError',
    'S3KeyError',
    'S3KeyEscapeError',
    'S3MergeResult',
    'S3ObjectDescription',
    'S3ObjectRef',
    'S3Path',
    'S3PathValidator',
    'S3PendingReview',
    'S3RawPath',
    'S3Receipt',
    'S3ReceiptEvidence',
    'S3VersionEvidence',
    'S3VersionLookup',
    'S3VersionWitness',
    'coerce_key_encoding',
    'decode_s3_key',
    'merge_receipts',
    'merge_s3_receipts',
]
