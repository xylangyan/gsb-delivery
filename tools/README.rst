Array-Struct compatibility checks
=================================

This tool checks whether release generations of *array-like* tagged Struct
declarations can still share one union and one set of stored bytes.  It exists
because declaration summaries are not sufficient: two subtypes can display the
same label, have the same field names, and the same structural length while
interpreting the same bytes as different real types or values.

What is checked
---------------

A *site* is one real declaration location.  Each site has one or more union
members (distinct real classes) and each member has one or more generations
(a release version plus the label that version approves).

For every whole candidate value the tool requires:

- the owning member's native decoder in every generation accepts the bytes;
- that generation's declared union accepts the bytes and selects the required
  real class;
- every generation reads back the same value at every position they both
  declare.  Positions added or removed by ordinary schema evolution are skipped;
  positions declared on both sides must agree.

Non-owning single-type decoders are not required to accept a label they do not
own; union selection covers that case.  A conflicting real class behind a
shared display label is still exposed, because selection is checked against the
actual returned class.

When everything reopens, the tool reports the shortest whole-value witness.
When something fails, it reports the failing subtype(s), generation(s), JSON
path, and the expected/actual canonical values from the native read-back.  It
never substitutes a per-declaration example for a whole nested value; nested
positions are converted to their required-only payloads as well, so a changed
nested default cannot hide behind an otherwise full parent.

Candidate shapes
----------------

Candidates are generated from live schemas and include:

- full values,
- the minimal required prefix,
- every trailing omission,
- an explicit ``null`` in each optional position that admits one,
- a nested Struct replaced by its required-only payload,
- an empty payload.

A candidate must first be legal for its own source generation; failures in other
generations are what constitute incompatibility.

Usage
-----

.. code-block:: bash

   # Check a module exposing SITES
   python -m tools.struct_compat check --sites tools.demo_sites

   # Check the built-in 1000-site matrix and print the memory growth
   python -m tools.struct_compat check --fixture

   # Record a release baseline
   python -m tools.struct_compat baseline --fixture --out /tmp/baseline.jsonl

   # Re-probe live types and diff every fresh read-back against the baseline
   python -m tools.struct_compat verify --fixture --baseline /tmp/baseline.jsonl

   # Reproduce an old rejection and print the new measured difference
   python -m tools.struct_compat check --fixture --fixture-count 3 --flip-default

   # Tests
   python -m pytest tests/tooling

Baselines are newline-delimited JSON with one record per site, streamed in both
directions.  ``verify`` reruns the live probes before diffing, so a flipped
trailing default invalidates the affected records instead of reusing an old
compatible verdict.  The terminal diff names the changed read-back and shows the
stored and measured values.

Memory
------

A full 1000-site run holds only verdicts, failures, and witnesses; raw read-backs
and baseline records are streamed to disk.  On CPython 3.12 the observed
resident growth is roughly 7 MiB, and ``--memory-limit`` (default 64) aborts the
run if it is exceeded.

Programmatic use
----------------

.. code-block:: python

   from tools.struct_compat import Member, Site, check_site, define, generation

   v1 = define("Item", [("id", int), ("note", str, "")], tag="item", module="v1")
   v2 = define("Item", [("id", int), ("note", str, "new")], tag="item", module="v2")
   site = Site("item", (Member("item", (generation("v1", v1), generation("v2", v2)),),))
   result = check_site(site)
   assert not result.compatible  # changed trailing default is caught
