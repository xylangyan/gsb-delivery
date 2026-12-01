# FileUtils

Namespace for several file utility methods for copying, moving, removing, etc.

## Installation

Add this line to your application's Gemfile:

```ruby
gem 'fileutils'
```

And then execute:

    $ bundle

Or install it yourself as:

    $ gem install fileutils

## Usage

Just call `FileUtils` methods. For example:

```ruby
FileUtils.mkdir("somedir")
# => ["somedir"]

FileUtils.cd("/usr/bin")
FileUtils.pwd
# => "/usr/bin"
```

You can find a full method list in the [documentation](https://docs.ruby-lang.org/en/master/FileUtils.html).

## Batch install

`FileUtils.install_batch` installs a list of release items in one order. Each
item gives a source, a target, and the approved `mode` and/or source-time
preservation:

```ruby
receipts = FileUtils.install_batch([
  { src: "release/a", dest: "stage/a", mode: 0o640 },
  { src: "release/b", dest: "stage/b", mode: 0o600, preserve: true },
])

receipts.map(&:status)
# => [:attributes_updated, :content_updated]
```

Each `FileUtils::InstallReceipt#status` is one of `:content_updated`,
`:attributes_updated`, or `:unchanged`. Identical bytes are never rewritten,
so the target keeps its inode and an already open handle keeps referring to the
old file. For identical content, `mtime` changes only when source-time
preservation is explicitly approved; changed content follows the same copy
time convention as `FileUtils.install` (copy time unless `preserve` is set).

Before writing, the batch rejects conflicting approvals on target paths that
share one inode with `FileUtils::BatchInstallConflict` (the message names the
actual paths; nothing is changed). A target name rotated to another inode
after the old target was read also aborts with `FileUtils::BatchInstallConflict`
and the rotated paths in `changed_paths`; the same order can be re-submitted
once the paths are stable, and a completed order then reports `:unchanged`.

Aliases `FileUtils.batch_install` and `FileUtils.install_many`, and the
`FileUtils::BatchInstall.call` / `FileUtils::BatchInstaller` entry points,
delegate to the same implementation. The ordinary `FileUtils.install` call
is unchanged.

## Contributing

Bug reports and pull requests are welcome on GitHub at https://github.com/ruby/fileutils.

## License

The gem is available as open source under the terms of the [2-Clause BSD License](https://opensource.org/licenses/BSD-2-Clause).
