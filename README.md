# Resolv

Resolv is a thread-aware DNS resolver library written in Ruby.  Resolv can
handle multiple DNS requests concurrently without blocking the entire Ruby
interpreter.

## Installation

Add this line to your application's Gemfile:

```ruby
gem 'resolv'
```

And then execute:

```bash
bundle install
```

Or install it yourself as:

```bash
gem install resolv
```

## Usage

```ruby
p Resolv.getaddress "www.ruby-lang.org"
p Resolv.getname "210.251.121.214"

Resolv::DNS.open do |dns|
  ress = dns.getresources "www.ruby-lang.org", Resolv::DNS::Resource::IN::A
  p ress.map(&:address)
  ress = dns.getresources "ruby-lang.org", Resolv::DNS::Resource::IN::MX
  p ress.map { |r| [r.exchange.to_s, r.preference] }
end
```

## Asset inventory

`Resolv::DNS::Inventory` audits a fixed set of names against synthetic DNS
stand-ins. It never opens a socket: each configuration end is a `View` fed
prebuilt reply messages, so requests and responses are entirely synthetic.

The result of each (view, name, type) probe is one of `:found`, `:no_data`
(the name exists but lacks the type), `:name_error` (authoritative NXDOMAIN),
or `:timeout`. Every record keeps its own TTL and validity window, and answers
from different views stay separate instead of merging into one global fact.

```ruby
inventory = Resolv::DNS::Inventory.new(
  names: ["mail.example", "gone.example", "alias.example"],
  types: [Resolv::DNS::Resource::IN::A, Resolv::DNS::Resource::IN::MX],
)

view = inventory.view("primary")

# The name has an A record but no MX: NoError without an MX answer.
reply = Resolv::DNS::Message.new
reply.qr = 1
reply.add_answer("mail.example", 600, Resolv::DNS::Resource::IN::A.new("192.0.2.10"))
view.reply("mail.example", Resolv::DNS::Resource::IN::MX, reply)

# An authoritative NXDOMAIN means the name itself does not exist.
nxdomain = Resolv::DNS::Message.new
nxdomain.qr = 1
nxdomain.rcode = Resolv::DNS::RCode::NXDomain
view.reply("gone.example", Resolv::DNS::Resource::IN::A, nxdomain)

# A stand-in that never replies is archived as a timeout, not a deletion.
view.timeout("mail.example", Resolv::DNS::Resource::IN::A)

inventory.run.each do |result|
  p [result.view, result.name.to_s, result.status,
     result.records.map { |r| [r.name.to_s, r.ttl, r.valid_until] }]
end
```


## Development

After checking out the repo, run `bin/setup` to install dependencies. Then, run `rake test` to run the tests. You can also run `bin/console` for an interactive prompt that will allow you to experiment.

To install this gem onto your local machine, run `bundle exec rake install`. To release a new version, update the version number in `version.rb`, and then run `bundle exec rake release`, which will create a git tag for the version, push git commits and tags, and push the `.gem` file to [rubygems.org](https://rubygems.org).

## Contributing

Bug reports and pull requests are welcome on GitHub at https://github.com/ruby/resolv.
