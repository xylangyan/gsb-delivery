"""GSB1109-PERSONAL-60168 adjudication package.

Synthetic scan-slip work orders plus a byte-provenance adjudicator built on
the installed ``usaddress`` parser.  The package is self-contained:

* ``gsb60168.fixtures`` authoring/reproducibility builder for the frozen
  work-order manifest and the exact UTF-8 raw byte files;
* ``gsb60168.engine`` byte-range deletion application, per-field source
  provenance, ``usaddress`` parse/tag reconciliation and the evidence
  rules that decide which finite candidates may be booked;
* ``gsb60168.report`` Markdown/JSON report rendering;
* ``gsb60168.cli`` command-line entry point.
"""

__all__ = ["engine", "fixtures", "report", "cli"]
