<!--- This file is synced from hanakai-rb/repo-sync -->

[actions]: https://github.com/hanami/hanami-utils/actions
[chat]: https://discord.gg/naQApPAsZB
[forum]: https://discourse.hanakai.org
[rubygem]: https://rubygems.org/gems/hanami-utils

# Hanami Utils [![Gem Version](https://badge.fury.io/rb/hanami-utils.svg)][rubygem] [![CI Status](https://github.com/hanami/hanami-utils/workflows/CI/badge.svg)][actions]

[![Forum](https://img.shields.io/badge/Forum-dc360f?logo=discourse&logoColor=white)][forum]
[![Chat](https://img.shields.io/badge/Chat-717cf8?logo=discord&logoColor=white)][chat]

## Installation

Add this line to your application's Gemfile:

```ruby
gem 'hanami-utils'
```

And then execute:

    $ bundle

Or install it yourself as:

    $ gem install hanami-utils

## Usage

**Hanami::Utils** is designed to enhance Ruby's code and stdlib.
**By default this gem doesn't load any code, you must require what you need.**

## Features

### Hanami::Utils::Blank

Checks for blank. [[API doc](http://www.rubydoc.info/gems/hanami-utils/Hanami/Utils/Blank)]

### Hanami::Utils::Callbacks

Callbacks to decorate methods with `before` and `after` logic. It supports polymorphic callbacks (methods and procs). [[API doc](http://www.rubydoc.info/gems/hanami-utils/Hanami/Utils/Callbacks)]

### Hanami::Utils::Class

Load classes from strings. It also supports namespaces. [[API doc](http://www.rubydoc.info/gems/hanami-utils/Hanami/Utils/Class)]

### Hanami::Utils::ClassAttribute

Inheritable class attributes. [[API doc](http://www.rubydoc.info/gems/hanami-utils/Hanami/Utils/ClassAttribute)]

### Hanami::Utils::Deprecation

Deprecate Hanami features. [[API doc](http://www.rubydoc.info/gems/hanami-utils/Hanami/Utils/Deprecation)]

### Hanami::Utils::FileList

Recursive, cross-platform ordered list of files. [[API doc](http://www.rubydoc.info/gems/hanami-utils/Hanami/Utils/FileList)]

### Hanami::Utils::Files

File utilities to manipulate files and directories. [[API doc](http://www.rubydoc.info/gems/hanami-utils/Hanami/Utils/Files)]

### Hanami::Utils::Hash

`Hash` transformations. [[API doc](http://www.rubydoc.info/gems/hanami-utils/Hanami/Utils/Hash)]

### Hanami::Utils::IO

Silence Ruby warnings. [[API doc](http://www.rubydoc.info/gems/hanami-utils/Hanami/Utils/IO)]

### Hanami::Utils::Json

JSON engine with swappable backends (via optional `multi_json` gem) or powered by Ruby's `json` (default). [[API doc](http://www.rubydoc.info/gems/hanami-utils/Hanami/Utils/Json)]

### Hanami::Utils::Kernel

Type coercions for most common Ruby types. [[API doc](http://www.rubydoc.info/gems/hanami-utils/Hanami/Utils/Kernel)]

### Hanami::Utils::LoadPaths

Manage directories where to find Ruby source code or web static assets. [[API doc](http://www.rubydoc.info/gems/hanami-utils/Hanami/Utils/LoadPaths)]

### Hanami::Utils::PathPrefix

Safe logic to manage relative URLs. [[API doc](http://www.rubydoc.info/gems/hanami-utils/Hanami/Utils/PathPrefix)]

### Hanami::Utils::QueryString

URI query string transformation [[API doc](http://www.rubydoc.info/gems/hanami-utils/Hanami/Utils/QueryString)]

### Hanami::Utils::Receiving

Receipt-backed acceptance and on-site inspection. A receipt belongs to one physical item: accepting, querying, and resuming that item all address the same receipt.

```ruby
require "hanami/utils/receiving"

service = Hanami::Utils::Receiving.service

service.register_recipe(
  recipe_no: "R1", version: 1,
  checks: [
    {check_no: "1", original_no: "A1", name: "称量"},
    {check_no: "2", original_no: "A2", name: "外观"}
  ]
)

receipt = service.accept_item(item_id: "ITEM-1", recipe_no: "R1")
service.start_check(item_id: "ITEM-1", check: "称量")
service.complete_check(item_id: "ITEM-1", check: "称量", waiting_external: true)
service.pause_item(item_id: "ITEM-1")

response = service.response("ITEM-1")
response.receipt_id                     # => the receipt just accepted
response.executed_checks.map { |c| c[:name] }
response.started_checks.map { |c| c[:name] }
```

Combined inspections accept an array of recipes and run a same-named check once:

```ruby
service.accept_item(item_id: "ITEM-2", recipes: ["R1", "R2"])
```

A supervisor approval transfers only the genuinely unstarted tail of an old receipt:

```ruby
approval = service.register_approval(
  receipt_id: receipt.id,
  recipe_no: "R1", version: 2,
  source: "supervisor"
)
service.transfer_item(item_id: "ITEM-1", approval_id: approval.id)
```

A transfer is refused when the current recipe inserted a check before an already completed check, removed a completed check, moved a completed check under another original item number, or the approval attempted to cover a check that had already started. Refusal raises `Hanami::Utils::Receiving::TransferRejected`, records the reasons on the response without changing the receipt's checks, and leaves the original approval usable.

### Hanami::Utils::ShellColor

Shell colorizer [[API doc](http://www.rubydoc.info/gems/hanami-utils/Hanami/Utils/ShellColor)]

### Hanami::Utils::String

Enhanced version of Ruby's `String`. [[API doc](http://www.rubydoc.info/gems/hanami-utils/Hanami/Utils/String)]

## Contributing

1. Fork it ( https://github.com/hanami/utils/fork )
2. Create your feature branch (`git checkout -b my-new-feature`)
3. Commit your changes (`git commit -am 'Add some feature'`)
4. Push to the branch (`git push origin my-new-feature`)
5. Create new Pull Request

## Links

- [User documentation](https://hanamirb.org)
- [API documentation](http://rubydoc.info/gems/hanami-utils)


## License

See `LICENSE` file.

