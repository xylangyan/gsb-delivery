# CSV

This library provides a complete interface to CSV files and data. It offers tools to enable you to read and write to and from Strings or IO objects, as needed.

## Installation

Add this line to your application's Gemfile:

```ruby
gem 'csv'
```

And then execute:

    $ bundle

Or install it yourself as:

    $ gem install csv

## Usage

```ruby
require "csv"

CSV.foreach("path/to/file.csv") do |row|
  # use row here...
end
```

## Catalog

`CSV::Catalog` provides versioned classification tables on top of ordinary
CSV parsing.  It preserves real `CSV::FieldInfo` semantics (empty fields,
quoting and logical line numbers), stores runs of identical records as
templates, and answers windowed queries without flattening the source.

```ruby
pipeline = CSV::Catalog::Pipeline.new([
  {condition: {index: 0, quoted: false, line: [2, 0]}, output: :integer},
  {condition: {index: 0, value_class: String}, output: "R007"},
])
catalog = CSV::Catalog.new(File.read("classification.csv"),
                           pipeline: pipeline)
catalog.table(1).count(index: 0, by_value: true)
```

See `doc/csv/catalog.rdoc` for versions, edits and queries.  Plain flat CSV
still uses `CSV.read`, `CSV.parse` and `CSV.foreach` as before.

## Documentation

- [API](https://ruby.github.io/csv/):  all classes, methods, and constants.
- [Recipes](https://ruby.github.io/csv/doc/csv/recipes/recipes_rdoc.html):  specific code for specific tasks.

## Development

After checking out the repo, run `ruby run-test.rb` to check if your changes can pass the test.

To install this gem onto your local machine, run `bundle exec rake install`. To release a new version, update the version number in `version.rb`, and then run `bundle exec rake release`, which will create a git tag for the version, push git commits and tags, and push the `.gem` file to [rubygems.org](https://rubygems.org).

## Contributing

Bug reports and pull requests are welcome on GitHub at https://github.com/ruby/csv.

### NOTE: About RuboCop

We don't use RuboCop because we can manage our coding style by ourselves. We want to accept small fluctuations in our coding style because we use Ruby.
Please do not submit issues and PRs that aim to introduce RuboCop in this repository.

## License

The gem is available as open source under the terms of [Ruby's license](COPYING) or the [2-Clause BSD License](LICENSE.txt).

See [COPYING](COPYING) and [LICENSE.txt](LICENSE.txt) for details.
