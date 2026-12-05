# Roo::Xls

[![Build Status](https://img.shields.io/travis/roo-rb/roo-xls.svg?style=flat-square)](https://travis-ci.org/roo-rb/roo-xls) [![Code Climate](https://img.shields.io/codeclimate/github/roo-rb/roo-xls.svg?style=flat-square)](https://codeclimate.com/github/roo-rb/roo-xls) [![Coverage Status](https://img.shields.io/coveralls/roo-rb/roo-xls.svg?style=flat-square)](https://coveralls.io/r/roo-rb/roo-xls) [![Gem Version](https://img.shields.io/gem/v/roo-xls.svg?style=flat-square)](https://rubygems.org/gems/roo-xls)

This library extends Roo to add support for handling class Excel files, including:

* .xls files
* .xml files in the SpreadsheetML format (circa 2003)

There is no support for formulas in Roo for .xls files - you can get the result
of a formula but not the formula itself.

## Limitations

Roo::Xls currently doesn't provide support for the following features in Roo:
* [Option `:expand_merged_ranged => true`](https://github.com/roo-rb/roo#expand_merged_ranges)

## License

While Roo and Roo::Xls are licensed under the MIT / Expat license, please note that the `spreadsheet` gem [is released under](https://github.com/zdavatz/spreadsheet/blob/master/LICENSE.txt) the GPLv3 license. Please be aware that the author of the `spreadsheet` gem [claims you need a commercial license](http://spreadsheet.ch/2014/10/24/using-ruby-spreadsheet-on-heroku-with-dynos/) to use it as part of a public-facing, closed-source service, an interpretation [at odds with the FSF's intent and interpretation of the license](http://www.gnu.org/licenses/gpl-faq.html#UnreleasedMods). 

## Installation

Add this line to your application's Gemfile:

```ruby
gem 'roo-xls'
```

And then execute:

    $ bundle

Or install it yourself as:

    $ gem install roo-xls

## Usage

### Excel 2003 XML style provenance

`Roo::Excel2003XML` resolves a cell's style from, in order, an explicit cell
style, the row style, the column style, and `Default`. The chosen style's
`Parent` chain supplies missing marks; an explicit `0` on a child wins over a
parent's `1`. Merged coordinates report only the anchor cell's declaration.

```ruby
book = Roo::Excel2003XML.new('recipients.xml')
book.default_sheet = book.sheets.first

book.style_audit(2, 3)
# => { style_id: "C", origin: :cell,
#      marks: { bold: { value: "0", source: "Explicit" },
#               italic: { value: "1", source: "Parent" }, ... } }

book.style_impact(2, 1, 3, 5,
                  [Roo::Excel2003XML::StyleProvenance.set_mark('P', 'Italic', '1')])
```

`style_delivery_plan` evaluates candidate change sets against named
confirmations and returns the first candidate that meets all of them:

```ruby
confirmations = {
  c2: { cells: [[2, 3]], mark: 'Italic', expect: true },
  b3: { cells: [[3, 2]], mark: 'Italic', expect: false }
}

book.style_delivery_plan(
  confirmations,
  [[only_change_p], [change_p_and_c, new_b3_style]]
)
```

Only styles or cells named by a change are patched; `style_patch` reports those
declarations. `style_apply` applies them in memory and records baseline and
resulting versions for `style_at_version` queries. Ranges are evaluated
directly, so row and column style registrations are never expanded into a
full-sheet rectangle.
## Contributing

1. Fork it ( https://github.com/roo-rb/roo-xls/fork )
2. Create your feature branch (`git checkout -b my-new-feature`)
3. Commit your changes (`git commit -am 'Add some feature'`)
4. Push to the branch (`git push origin my-new-feature`)
5. Create a new Pull Request
