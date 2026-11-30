# Pstore

PStore implements a file based persistence mechanism based on a Hash.  User
code can store hierarchies of Ruby objects (values) into the data store file
by name (keys).  An object hierarchy may be just a single object.  User code
may later read values back from the data store or even update data, as needed.

The transactional behavior ensures that any changes succeed or fail together.
This can be used to ensure that the data store is not left in a transitory
state, where some values were updated but others were not.

Behind the scenes, Ruby objects are stored to the data store file with
Marshal.  That carries the usual limitations.  Proc objects cannot be
marshalled, for example.

## Installation

Add this line to your application's Gemfile:

```ruby
gem 'pstore'
```

And then execute:

    $ bundle

Or install it yourself as:

    $ gem install pstore

## Usage

```ruby
require "pstore"

# a mock wiki object...
class WikiPage
  def initialize( page_name, author, contents )
    @page_name = page_name
    @revisions = Array.new

    add_revision(author, contents)
  end

  attr_reader :page_name

  def add_revision( author, contents )
    @revisions << { :created  => Time.now,
                    :author   => author,
                    :contents => contents }
  end

   def wiki_page_references
    [@page_name] + @revisions.last[:contents].scan(/\b(?:[A-Z]+[a-z]+){2,}/)
  end

   # ...
end

# create a new page...
home_page = WikiPage.new( "HomePage", "James Edward Gray II",
                          "A page about the JoysOfDocumentation..." )

 # then we want to update page data and the index together, or not at all...
wiki = PStore.new("wiki_pages.pstore")
wiki.transaction do  # begin transaction; do all of this or none of it
  # store page...
  wiki[home_page.page_name] = home_page
  # ensure that an index has been created...
  wiki[:wiki_index] ||= Array.new
  # update wiki index...
  wiki[:wiki_index].push(*home_page.wiki_page_references)
end                   # commit changes to wiki data store file

 ### Some time later... ###

 # read wiki data...
wiki.transaction(true) do  # begin read-only transaction, no changes allowed
  wiki.roots.each do |data_root_name|
    p data_root_name
    p wiki[data_root_name]
  end
end
```

## Lock-free previews with optimistic confirmation

A regular transaction holds the store lock for its whole duration. When a
human needs to review data before confirming it — and that review may take a
while — use `PStore#preview` instead. A preview opens the store, copies the
entries matching an optional filter, and releases the lock again immediately,
so the store stays writable while the preview is being inspected.

The preview is later handed to `PStore#transaction` for confirmation. Just
before the transaction block runs, the filter is re-applied to the current
data and compared with the preview:

- Entries outside the filter may change in the meantime and do not matter.
- If a reviewed entry changed, disappeared, or a new entry now matches the
  filter, `PStore::StalePreviewError` is raised and nothing is written. The
  error's `changes` lists every offending entry as
  `[key, preview_value, current_value]` (`nil` marks an absent side).
- A confirmed preview is consumed and cannot be submitted twice.

```ruby
require "pstore"

store = PStore.new("incoming.pstore")
filter = ->(_id, order) { order[:shelf] == "X" && order[:pending] }

# Review the pending orders for shelf X without holding the store lock.
preview = store.preview(&filter)
preview.data # => {A: ..., B: ...}

# ... time passes; other processes may update the store ...

begin
  store.transaction(preview: preview) do
    preview.data.each_key { |id| store[id][:pending] = false }
  end
rescue PStore::StalePreviewError => error
  # The reviewed set is no longer current; inspect error.changes and retry.
  error.changes.each { |key, old_value, new_value| ... }
end
```

## Development

After checking out the repo, run `bin/setup` to install dependencies. Then, run `rake test` to run the tests. You can also run `bin/console` for an interactive prompt that will allow you to experiment.

To install this gem onto your local machine, run `bundle exec rake install`. To release a new version, update the version number in `version.rb`, and then run `bundle exec rake release`, which will create a git tag for the version, push git commits and tags, and push the `.gem` file to [rubygems.org](https://rubygems.org).

## Contributing

Bug reports and pull requests are welcome on GitHub at https://github.com/ruby/pstore.
