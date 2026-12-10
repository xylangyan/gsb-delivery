# Logger

Logger is a simple but powerful logging utility to output messages in your Ruby program.

Logger has the following features:

 * Print messages to different levels such as `info` and `error`
 * Auto-rolling of log files
 * Setting the format of log messages
 * Specifying a program name in conjunction with the message

## Installation

Add this line to your application's Gemfile:

```ruby
gem 'logger'
```

And then execute:

    $ bundle

Or install it yourself as:

    $ gem install logger

## Usage

### Simple Example

```ruby
require 'logger'

# Create a Logger that prints to STDOUT
log = Logger.new(STDOUT)
log.debug("Created Logger")

log.info("Program finished")

# Create a Logger that prints to STDERR
error_log = Logger.new(STDERR)
error_log = error_log.error("fatal error")
```

## Durable Receipts and Recovery

When several receiving endpoints write to the same path (for example after a
restart that reopens a log while the previous endpoint may still have bytes on
disk), pass `receipt_dir` and a stable `writer_code`:

```ruby
logger = Logger.new('t.log', receipt_dir: 'receipts', writer_code: 'endpoint-a')
```

Every accepted fragment is registered in an append-only ledger under
`receipt_dir` *before* it reaches the log file, and acknowledged only after it
has been flushed. This guarantees:

 * Each received line can be read back complete, including a multibyte
   character that arrived split across writes.
 * Every byte is attributed to the endpoint code that received it, with the
   file inode and generation it was written to.
 * An endpoint that inherits unacknowledged (or unverifiable) bytes on a path
   holds its own records in a queue instead of overwriting a possible tail;
   entries filtered out by log level leave no record at all.

After an incident, fold the ledger and verify it against the bytes actually on
disk. Proven bytes are never rewritten; anything that cannot be confirmed is
reported, not overwritten:

```ruby
store  = Logger::ReceiptStore.new('receipts', writer: 'recovery')
report = store.recover!
report.new_bytes_per_writer      # bytes each endpoint actually added
report.line_write_counts         # how many writes each logical line took
report.earliest_error_position   # first byte that could not be proven
report.intake_order              # order in which fragments were received
report.suspects                  # tails that must not be overwritten
report.missing                   # receipts whose file inode is gone
report.unexported                # why each endpoint still has open bytes
store.join_line(0)               # reassemble one complete line, in order
```

## Development

After checking out the repo, run the following to install dependencies.

```
$ bin/setup
```

Then, run the tests as:

```
$ rake test
```

To install this gem onto your local machine, run

```
$ rake install
```

To release a new version, update the version number in `lib/logger/version.rb`, and then run

```
$ rake release
```

which will create a git tag for the version, push git commits and tags, and push the `.gem` file to [rubygems.org](https://rubygems.org).

## Advanced Development

### Run tests of a specific file

```
$ ruby test/logger/test_logger.rb
```

### Run tests filtering test methods by a name

`--name` option is available as:

```
$ ruby test/logger/test_logger.rb --name test_lshift
```

### Publish documents to GitHub Pages

```
$ rake gh-pages
```

Then, git commit and push the generated HTMLs onto `gh-pages` branch.

## Contributing

Bug reports and pull requests are welcome on GitHub at https://github.com/ruby/logger.

## License

The gem is available as open source under the terms of the [BSD-2-Clause](BSDL).
