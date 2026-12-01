# Tempfile

A utility class for managing temporary files. When you create a Tempfile
object, it will create a temporary file with a unique filename. A Tempfile
objects behaves just like a File object, and you can perform all the usual
file operations on it: reading data, writing data, changing its permissions,
etc. So although this class does not explicitly document all instance methods
supported by File, you can in fact call any File instance method on a
Tempfile object.

## Installation

Add this line to your application's Gemfile:

```ruby
gem 'tempfile'
```

And then execute:

    $ bundle install

Or install it yourself as:

    $ gem install tempfile

## Usage

```ruby
require 'tempfile'

file = Tempfile.new('foo')
file.path      # => A unique filename in the OS's temp directory,
               #    e.g.: "/tmp/foo.24722.0"
               #    This filename contains 'foo' in its basename.
file.write("hello world")
file.rewind
file.read      # => "hello world"
file.close
file.unlink    # deletes the temp file
```

## Read-only borrows

A `Tempfile` can lend any number of read-only readers that share the same
staged file while keeping independent read positions:

```ruby
staged = Tempfile.new('upload-queue')
staged.write('abcdef')
staged.flush

upload = staged.borrow   # own position, reads sequentially
review = staged.borrow   # own position, can seek back for a spot check

upload.read(2)            # => "ab"
review.seek(3)
review.read(2)           # => "de"
review.rewind
review.read(1)           # => "a"
upload.read              # => "cdef"
```

Return a borrow with `reader.close` (or `reader.return` / `reader.release`);
repeated returns are safe. The staged file is removed only after the owner has
finished (`close`, `close!`, `unlink`, or `finish`) and the last borrow has
been returned, so already-borrowed readers keep reading their content. Cleanup
is identity-safe: if the directory entry was renamed away and a new file was
created under the same path (for example by an archiver rotating the name),
the replacement file is never unlinked. Borrowing after the owner has finished
raises `Tempfile::BorrowError`. Callers that never use `borrow` keep the
classic `open` / `close` / `unlink` behavior.

## Documentation

[RDoc](https://docs.ruby-lang.org/en/master/Tempfile.html)

## Development

After checking out the repo, run `bin/setup` to install dependencies. Then, run `rake test` to run the tests. You can also run `bin/console` for an interactive prompt that will allow you to experiment.

To install this gem onto your local machine, run `bundle exec rake install`. To release a new version, update the version number in `version.rb`, and then run `bundle exec rake release`, which will create a git tag for the version, push git commits and tags, and push the `.gem` file to [rubygems.org](https://rubygems.org).

## Contributing

Bug reports and pull requests are welcome on GitHub at https://github.com/ruby/tempfile.
