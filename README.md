# Base64

The Base64 module provides for the encoding (`#encode64`, `#strict_encode64`,
`#urlsafe_encode64`) and decoding (`#decode64`, `#strict_decode64`,
`#urlsafe_decode64`) of binary data using a Base64 representation.

## Installation

Add this line to your application's Gemfile:

```ruby
gem 'base64'
```

And then execute:

    $ bundle install

Or install it yourself as:

    $ gem install base64

## Usage

A simple encoding and decoding.

```ruby
require "base64"

enc   = Base64.encode64('Send reinforcements')
                    # -> "U2VuZCByZWluZm9yY2VtZW50cw==\n"
plain = Base64.decode64(enc)
                    # -> "Send reinforcements"
```

The purpose of using base64 to encode data is that it translates any
binary data into purely printable characters.

## Correction archives

`Base64::Archive` retains an original Base64 volume and tracks corrections
to it, for workflows that must audit how a scanned attachment changed over
time.

The archive reads the volume with two readers. The old reader
(`Base64.decode64`) opens the retained volume as laid out: spaces and
newlines follow the original layout, and an incomplete final group still
yields its formed bytes. The new reader (`Base64.strict_decode64`) receives
the whole item in transit, which never has line folds and must be standard
Base64 with complete tail padding.

Fragments of the volume can be signed; each signature records the original
physical character range, the reader (`:old` or `:new`) that interprets it,
and the confirmed bytes. A correction round pins the bytes to be corrected,
lists the original positions that may be changed, carries the line-fold
permission, and may revoke signatures. Every un-revoked signature must keep
its confirmed bytes, and among the legal outputs the correction changes as
few permitted positions as possible:

```ruby
require "base64"

archive = Base64::Archive.new("TWFu\nTWFu\n")
signature = archive.sign(5...9, reader: :new)  # confirms "Man"

receipt = archive.correct({1 => "e"}, permits: [0, 1, 2, 3])
receipt.changes.map(&:position)                # => [2]
receipt.affected_signatures                    # => []

archive.consistent?                            # both readers agree?
archive.publish                                # freeze a new version
archive.open(1).verify(signature.id)           # reopen an old version
```

When no common product exists, `correct` returns `nil` and
`archive.conflict` reports the valid signatures that caused the conflict
together with the exact read-back differences; the original volume stays
queryable. A version may be published only when both readers read the whole
item back identically, and published versions reopen independently of the
current volume.

## Development

After checking out the repo, run `bin/setup` to install dependencies. Then, run `rake test` to run the tests. You can also run `bin/console` for an interactive prompt that will allow you to experiment.

To install this gem onto your local machine, run `bundle exec rake install`. To release a new version, update the version number in `version.rb`, and then run `bundle exec rake release`, which will create a git tag for the version, push git commits and tags, and push the `.gem` file to [rubygems.org](https://rubygems.org).

## Contributing

Bug reports and pull requests are welcome on GitHub at https://github.com/ruby/base64.

