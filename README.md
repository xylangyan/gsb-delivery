# RSS

Really Simple Syndication (RSS) is a family of formats that describe _feeds_, specially constructed XML documents that allow an interested person to subscribe and receive updates from a particular web service. This portion of the standard library provides tooling to read and create these feeds.

The standard library supports RSS 0.91, 1.0, 2.0, and Atom, a related format. Here are some links to the standards documents for these formats:

* RSS
  * [0.9.1](http://www.rssboard.org/rss-0-9-1-netscape)
  * [1.0](http://web.resource.org/rss/1.0/)
  * [2.0](http://www.rssboard.org/rss-specification)
* [Atom](https://tools.ietf.org/html/rfc4287)

## Installation

Add this line to your application's Gemfile:

```ruby
gem 'rss'
```

And then execute:

    $ bundle

Or install it yourself as:

    $ gem install rss

## Usage

### Consuming RSS

If you'd like to read someone's RSS feed with your Ruby code, you've come to the right place. It's really easy to do this:

```ruby
require 'rss'

feed = RSS::Parser.parse('https://www.ruby-lang.org/en/feeds/news.rss')
puts "Title: #{feed.channel.title}"
feed.items.each do |item|
  puts "Item: #{item.title}"
end
```

As you can see, the workhorse is RSS::Parser#parse, which takes the source of the feed and a parameter that performs validation on the feed. We get back an object that has all of the data from our feed, accessible through methods. This example shows getting the title out of the channel element, and looping through the list of items.

### Producing RSS

Producing our own RSS feeds is easy as well. Let's make a very basic feed:

```ruby
  require "rss"

  rss = RSS::Maker.make("atom") do |maker|
    maker.channel.author = "matz"
    maker.channel.updated = Time.now.to_s
    maker.channel.about = "https://www.ruby-lang.org/en/feeds/news.rss"
    maker.channel.title = "Example Feed"

    maker.items.new_item do |item|
      item.link = "https://www.ruby-lang.org/en/news/2010/12/25/ruby-1-9-2-p136-is-released/"
      item.title = "Ruby 1.9.2-p136 is released"
      item.updated = Time.now.to_s
    end
  end

  puts rss
```

As you can see, this is a very Builder-like DSL. This code will spit out an Atom feed with one item. If we needed a second item, we'd make another block with maker.items.new_item and build a second one.

### Producing an iTunes podcast feed

The iTunes podcast namespace is supported for RSS 2.0 feeds. Set iTunes channel and item elements with the corresponding `itunes_` accessors:

```ruby
require "rss"

rss = RSS::Maker.make("2.0") do |maker|
  maker.channel.title = "Example Podcast"
  maker.channel.link = "https://example.com/podcast"
  maker.channel.description = "An example podcast feed"
  maker.channel.itunes_author = "Example Author"
  maker.channel.itunes_summary = "A podcast created with RSS::Maker"
  maker.channel.itunes_image = "https://example.com/podcast.png"
  maker.channel.itunes_explicit = false
  maker.channel.itunes_type = "serial"
  maker.channel.itunes_owner.itunes_name = "Example Author"
  maker.channel.itunes_owner.itunes_email = "author@example.com"
  maker.channel.itunes_categories.new_category.text = "Technology"

  maker.items.new_item do |item|
    item.title = "Episode 1"
    item.link = "https://example.com/podcast/1"
    item.itunes_title = "Getting started"
    item.itunes_author = "Example Author"
    item.itunes_summary = "The first episode"
    item.itunes_duration = "12:34"
    item.itunes_season = 1
    item.itunes_episode = 1
    item.itunes_episodeType = "full"

    item.enclosure.url = "https://example.com/podcast/1.mp3"
    item.enclosure.length = 12_345_678
    item.enclosure.type = "audio/mpeg"
  end
end

puts rss
```

### Running an intake desk

`RSS::Intake::Desk` receives several RSS 2.0 feeds per shift, tracks every
item by its source and guid, and publishes at most one volume per batch.  A
volume is a single RSS 2.0 file encoded as Windows-31J; characters the old
reader machine cannot represent (emoji, some punctuation) are emitted as
numeric character references, so a reader that honors the declared encoding
still decodes the exact signed text.

```ruby
require "rss/intake"

desk = RSS::Intake::Desk.new(item_byte_limit: 4_096,
                             file_byte_limit: 65_536,
                             max_columns: 3)

sign_off = {
  "wire-a" => {
    "guid-1" => {columns: ["国内", "速報"],
                 correction: "http://radio.example.com/corr/guid-1"},
  },
}

# A source mapped to nil is offline: its last published volume stays on
# record, but nothing from it counts as freshly received.
receipt = desk.receive({"wire-a" => feed_document, "wire-b" => nil}, sign_off)

receipt.items(:new)        # newly arrived items
receipt.items(:changed)    # same guid, edited content
receipt.items(:duplicate)  # already recorded, not counted again
receipt.source_status("wire-b") # => :offline
receipt.volume.data        # the Windows-31J encoded volume, if published

desk.receipts              # every confirmed batch, for auditing
desk.latest_receipt        # the most recent intake result
desk.volume(id)            # reopens a previously published volume
desk.item_state("wire-a", "guid-1") # tracked intake state
```

Each published volume announces its enabled columns as channel categories,
registers one column per item as the item's category, and carries the
item's signed correction link as its comments link.  When the column rule
(at most three distinct columns) or the on-site byte limits cannot be
satisfied together, the batch is blocked and reported per source via
`receipt.blocked_sources`; previously published volumes remain reopenable.

## Development

After checking out the repo, run `rake test` to run the tests.

To install this gem onto your local machine, run `rake install`. To release a new version, update the version number in `lib/rss/version.rb`, and then run `rake release`, which will create a git tag for the version, push git commits and tags, and push the `.gem` file to [rubygems.org](https://rubygems.org).

## Contributing

Bug reports and pull requests are welcome on GitHub at https://github.com/ruby/rss.

## License

The gem is available as open source under the terms of the [BSD-2-Clause](LICENSE.txt).
