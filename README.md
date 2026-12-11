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


Country index sign-offs
-----------------------

The countries index is generated from `zone1970.tab`. For each country the
country's own rows (the first code on the line) come first, followed by rows
shared with another country; both groups follow the file order.

A signed per-country ordering (`SIGNOFFS`) only reorders the original
`zone1970.tab` lines. It never changes the country column, zone identifier,
coordinates, descriptions or locked original line positions. Because a shared
row is one physical line, reordering it for one country also reorders it for
every other country that contains it. That coupling is why sign-offs are
checked against the actual compiled index.

Preview (writes nothing):

    SIGNOFFS=a.json,b.json rake order_preview

Apply to a real index:

    OUT=build SIGNOFFS=a.json rake order_apply

`rake order_apply` writes `build/PO.zone1970.tab` (the reordered original
source) and `build/countries.rb`, reopens the index in a fresh interpreter and
prints a per-country check. If no sign-off can be realised, nothing is written,
the old index stays openable, and the report names the sign-off and original
line responsible.

A sign-off file is JSON:

    {
      "name": "NZ reverse",
      "countries": {
        "NZ": ["Pacific/Chatham", "Pacific/Auckland"]
      },
      "locks": [1]
    }

`locks` are original `zone1970.tab` line numbers that must keep their exact
position. The number is that of the line in the file used for the run (the
example above is the first data line). An order that cannot be produced (for
example a shared row placed before an own row) is rejected with the line at
fault.
