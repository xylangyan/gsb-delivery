# Pydantic Extra Types

[![CI](https://github.com/pydantic/pydantic-extra-types/actions/workflows/ci.yml/badge.svg)](https://github.com/pydantic/pydantic-extra-types/actions/workflows/ci.yml)
[![Coverage](https://codecov.io/gh/pydantic/pydantic-extra-types/branch/main/graph/badge.svg)](https://codecov.io/gh/pydantic/pydantic-extra-types)
[![pypi](https://img.shields.io/pypi/v/pydantic-extra-types.svg)](https://pypi.python.org/pypi/pydantic-extra-types)
[![license](https://img.shields.io/github/license/pydantic/pydantic-extra-types.svg)](https://github.com/pydantic/pydantic-extra-types/blob/main/LICENSE)

A place for pydantic types that probably shouldn't exist in the main pydantic lib.

See [pydantic/pydantic#5012](https://github.com/pydantic/pydantic/issues/5012) for more info.

## Installation

Install this library with the desired extras dependencies as listed in [project.optional-dependencies](./pyproject.toml).

For example, if pendulum support was desired:

```shell
# via uv
$ uv add "pydantic-extra-types[pendulum]"

# via pip
$ pip install -U "pydantic-extra-types[pendulum]"
```

For phone-number validation, install either the full `phonenumbers` distribution or the smaller
`phonenumberslite` distribution. The lite distribution omits the geocoder, carrier, and timezone data that are not
needed by `PhoneNumber` or `PhoneNumberValidator`:

```bash
pip install -U "pydantic-extra-types[phonenumberslite]"
```

## S3 receipt reconciliation

`S3Path` keeps keys exactly as written by default. For attachment ingestion where a
supplier manifest writes keys verbatim and upload events URL-form escape them, declare
the encoding per source:

```python
from pydantic_extra_types.s3 import S3Receipt, merge_receipts

receipts = [
    S3Receipt.from_manifest('s3://bucket//票据+a', version='v1'),
    S3Receipt.from_event('s3://bucket/%2F%E7%A5%A8%E6%8D%AE%2Ba', version='v1'),
]
result = merge_receipts(
    receipts,
    lookup=lambda bucket, key: {'versions': ['v1']},  # a local lookup, never the object service
)
assert result.confirmed[0].key == '/票据+a'
assert result.confirmed[0].description.readback().key == '/票据+a'
```

Form decoding happens exactly once: `+` stays `+` (never a space), and a literal `%`
arrives as `%25`. A versionless receipt with more than one witnessed version is left in
`result.pending`; blank witnesses and invalid escapes are reported under distinct issue
kinds.

To attach the mode to a Pydantic type, use `S3FormPath` or
`Annotated[S3Path, S3PathValidator(key_encoding='form')]`. Without such an
annotation, `S3Path`, `key`, and `last_key` keep their existing behavior.

