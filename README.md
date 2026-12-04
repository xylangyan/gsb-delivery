# gitignore_parser

![CI](https://github.com/mherrmann/gitignore_parser/workflows/CI/badge.svg)
[![PyPI version](https://badge.fury.io/py/gitignore-parser.svg)](https://badge.fury.io/py/gitignore-parser)

A spec-compliant gitignore parser for Python

## Installation

    pip install gitignore_parser

## Usage

Suppose `/home/michael/project/.gitignore` contains the following:

    __pycache__/
    *.py[cod]

Then:

    >>> from gitignore_parser import parse_gitignore
    >>> matches = parse_gitignore('/home/michael/project/.gitignore')
    >>> matches('/home/michael/project/main.py')
    False
    >>> matches('/home/michael/project/main.pyc')
    True
    >>> matches('/home/michael/project/dir/main.pyc')
    True
    >>> matches('/home/michael/project/__pycache__')
    True

Alternatively, you can use the `parse_gitignore_str` function:

    >>> from gitignore_parser import parse_gitignore_str
    >>> matches = parse_gitignore_str(
        '__pycache__/\n*.py[cod]', base_dir='/home/michael/project')
    >>> matches('/home/michael/project/main.py')
    False
    >>> matches('/home/michael/project/main.pyc')
    True

## Motivation

I couldn't find a good library for doing the above on PyPI. There are
several other libraries, but they don't seem to support all features,
be it the square brackets in `*.py[cod]` or top-level paths `/...`.

## Contributing

I'm very open to merging PRs. But before you start working on one, please
read through my
[guidelines for PRs](https://gist.github.com/mherrmann/5ce21814789152c17abd91c0b3eaadca).
It will save us both time and unnecessary effort.

## Attribution

The implementation is based on https://github.com/snark/ignorance/ by
Steve Cook.

## Read-only .gitignore diff book

`diff_book.py` compares two complete historical `.gitignore` texts and
replays query requests through this frozen parser, using each version's
own native dispatch (forward `any` when the file has no negation, reverse
last-match when it does). For every request it records the plain boolean
and the single original rule that actually decided it; a request with no
matching rule is marked `no_match` (default allow), distinct from an allow
produced by a negation rule.

Requests only accept relative names inside one explicitly given root
(absolute names and `..` are rejected). Nothing is scanned, resolved, or
symlink-followed, and both matcher forms are supported as separate
requests: `FORM_STR` keeps a trailing `/`, `FORM_PATH` builds a `Path`.

```python
from diff_book import QueryTemplate, FORM_STR, FORM_PATH, build_diff_book

book = build_diff_book(
    '*.tmp\na.tmp\n',
    '*.tmp\na.tmp\n!unrelated.txt\n',
    root='/proj',
    templates=[
        QueryTemplate('a.tmp', forms=(FORM_STR, FORM_PATH)),
        QueryTemplate('seg{n}/{c}.log', charset='ab', number_range=(0, 999)),
    ],
)
```

Templates stream lazily (`{n}` is an equal-width padded range, `{c}` a
finite charset), so no full path list is materialized. Results land in
three buckets: `decision_changed`, `basis_changed` (same boolean, another
original rule), and `unchanged`. Rules keep stable registration ids across
versions, so a line-number shift alone does not count as a new basis;
`book.replay(entry)` re-runs both native matchers, and `render_report(book)`
prints the book. Run `python diff_book.py` for the worked small samples.
