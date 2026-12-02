# Rinda

A module to implement the Linda distributed computing paradigm in Ruby.

Rinda is part of DRb (dRuby).

## Installation

Add this line to your application's Gemfile:

```ruby
gem 'rinda'
```

And then execute:

    $ bundle install

Or install it yourself as:

    $ gem install rinda

## Detail subscription

`TupleSpace#notify` keeps its original concise `['write', tuple]` /
`['take', tuple]` / `['delete', tuple]` events.  When a caller needs to
distinguish two writes that carry identical tuple values, it can subscribe
to the per-write detail journal instead:

```ruby
ts = Rinda::TupleSpace.new

details = ts.subscribe_details
first = ts.write [:order, 7], 1
second = ts.write [:order, 7], 3

details.pop # => {event: "write", tuple: [:order, 7], write_id: first.write_id, reason: nil}
details.pop # => {event: "write", tuple: [:order, 7], write_id: second.write_id, reason: nil}
```

`write_id` identifies the physical write.  The `reason` field explains
why a record left the space (`"take"`, `"expired"`, `"canceled"`,
`"never_valid"`), or reports `"alive"` for a validity view.

- `subscribe_details` starts at the next journal record.  Pass an
  Integer position (or a marker from `detail_marker`, `detail_entry`,
  or a previously popped record) to replay from a known point.
- `detail_entry(position)` reads a journal position without consuming it.
- `detail_status` (alias `detail_writes`) returns one record per
  recorded write, with `reason` set to `"alive"` for writes that are
  still valid; it never reports a still-valid write as expired.
- `DetailEntry` supports `detail[:event]`, `detail[:tuple]`,
  `detail[:write_id]`, and `detail[:reason]`, as well as `to_h` and
  Array-style indexing.

## Development

After checking out the repo, run `bin/setup` to install dependencies. Then, run `rake test` to run the tests. You can also run `bin/console` for an interactive prompt that will allow you to experiment.

To install this gem onto your local machine, run `bundle exec rake install`. To release a new version, update the version number in `version.rb`, and then run `bundle exec rake release`, which will create a git tag for the version, push git commits and tags, and push the `.gem` file to [rubygems.org](https://rubygems.org).

## Contributing

Bug reports and pull requests are welcome on GitHub at https://github.com/ruby/rinda.

