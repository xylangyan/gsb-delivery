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

## Language and script alignment

`pydantic_extra_types.language_script` combines the existing ISO 639 language types with ISO 15924 script codes.
It is aimed at subtitle manifests where legacy orders use language names or codes and newer orders also provide a
script:

```py
from pydantic_extra_types.language_script import AlignmentReceipt, SubtitleCatalog, SubtitleTrack

catalog = SubtitleCatalog(refinements={'zho': ['cmn', 'yue']})
catalog.register(SubtitleTrack('A', 1, 'Mandarin Chinese', 'Hans'))
catalog.register(SubtitleTrack('B', 1, 'Mandarin Chinese', 'Hant'))
catalog.register(SubtitleTrack('C', 1, 'Chinese'))

catalog.apply_receipt(AlignmentReceipt(track=('C', 1), language='cmn', script='Hant', shares_with=('B', 1)))

assert catalog.entry(('C', 1)).tag == 'cmn-Hant'
assert catalog.declared_tag(('C', 1)) == 'zho'
```

Tracks are identified by source and track number; a track number on its own is never enough. A broad label with an
unknown script stays in its own entry until a receipt proves otherwise, and the original declaration remains
available. Entries expose `language`, `script`, `status`, `broad_label`, `unknown_script` and `missing_source`, so a
directory export can keep different scripts apart and still report a subtitle item whose original was not preserved.
