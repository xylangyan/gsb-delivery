"""Ingest native gprof2dot profiles into raw archive cells.

The current gprof2dot parsers do the heavy lifting for every supported input
format; only the integer self-time cells and per-pair call counts are kept.
The derived events produced by the parser are discarded and later rebuilt from
the archived raw data, which is what makes corrections and re-derivation
possible.

Two native cases are intentionally out of scope:

- profiles carrying precomputed cumulative times (notably pstats) never run
  gprof2dot's ``call_ratios``/``integrate`` pipeline and cannot be rebuilt from
  self-time cells plus per-pair counts, so they are rejected;
- some inputs (e.g. certain callgrind files) keep edges with a zero attributed
  weight.  Native gprof2dot retains them structurally, but the archive rule is
  that a zero-count edge does not exist and must never form a cycle; such
  edges are therefore dropped on ingest.
"""

import gprof2dot

from .model import RawProfile


def supported_formats():
    return sorted(gprof2dot.formats)


def parse_native(path, fmt):
    """Parse a native profile and return its raw integer measurements."""

    try:
        parser_cls = gprof2dot.formats[fmt]
    except KeyError:
        raise ValueError("unsupported format %r (known: %s)" % (fmt, ", ".join(supported_formats())))
    if getattr(parser_cls, "multipleInput", False):
        parser = parser_cls(path)
        profile = parser.parse()
    else:
        fp = gprof2dot.openInput(path)
        try:
            profile = parser_cls(fp).parse()
        finally:
            fp.close()
    return RawProfile.from_gprof2dot(profile)
