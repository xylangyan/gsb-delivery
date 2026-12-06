TZInfo::Data - Timezone Data for TZInfo
=======================================

[![RubyGems](https://img.shields.io/gem/v/tzinfo-data)](https://rubygems.org/gems/tzinfo-data) [![Tests](https://github.com/tzinfo/tzinfo-data/actions/workflows/tests.yml/badge.svg?branch=master&event=push)](https://github.com/tzinfo/tzinfo-data/actions?query=workflow%3ATests+branch%3Amaster+event%3Apush)

TZInfo::Data is the public domain [IANA Time Zone Database](https://www.iana.org/time-zones)
packaged as a set of Ruby modules for use with [TZInfo](https://tzinfo.github.io).

If TZInfo::Data is installed, TZInfo will automatically use it as its source of
time zone data. If TZInfo::Data is not available, TZInfo will attempt to use the
system zoneinfo files instead. Please refer to the [TZInfo documentation](https://rubydoc.info/gems/tzinfo/frames)
for further details.


Installation
------------

The TZInfo::Data gem can be installed by running:

    gem install tzinfo-data


License
-------

TZInfo::Data is released under the MIT license, see LICENSE for details.

Timezone data is based on the public domain
[IANA Time Zone Database](https://www.iana.org/time-zones).


Source Code
-----------

Source code for TZInfo::Data is available on [GitHub](https://github.com/tzinfo/tzinfo-data).


Issue Tracker
-------------

Please post any bugs, issues, feature requests or questions to the
[GitHub issue tracker](https://github.com/tzinfo/tzinfo-data/issues).


Source Data Reconciliation
--------------------------

When a tzdata source revision changes the time reference (the `u`, `s` or `w`
suffix) of a Zone line's until time, two revisions can keep the same wall clock
and abbreviation while disagreeing about the standard offset and seasonal
adjustment underneath. `TZInfo::Data::TZDataReconciler` compiles two revisions
with the same `TZDataParser` used to build the data modules and reconciles them
over a half-open UTC window.

Each segment reports the base (standard) offset, seasonal adjustment, observed
offset and abbreviation on each side, together with the source Zone line (and
Rule line where a seasonal rule applies). Observance handoffs record the time
reference and the offsets used to convert the local until time to UTC, including
rules that never took effect because the handoff took precedence. Pass
`OUTPUT` to also write ordinary TZInfo data modules for both revisions:

    rake reconcile_tz LEFT=path/to/old RIGHT=path/to/new \
      ZONE=Example/Zone FROM="2023-12-31 22:00:00" TO="2024-01-01 01:00:00" \
      OUTPUT=path/to/modules

The window is half open (`[FROM, TO)`) and is split only at transition
boundaries, so no per-second records are generated. See
`test/tc_tzdata_reconcile.rb` for a worked example with synthetic Zone and Rule
sources.
