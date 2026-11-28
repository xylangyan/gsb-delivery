# frozen_string_literal: false
require_relative "rss-testcase"

require "rss"
require "stringio"

module RSS
  class TestArchive < TestCase
    class ForwardOnlyIO
      def initialize(content)
        @io = StringIO.new(content)
      end

      def read(length=nil, outbuf=nil)
        raise "forward-only input must not be slurped" if length.nil?
        @io.read(length, outbuf)
      end

      def readline(separator)
        @io.readline(separator)
      end

      def eof?
        @io.eof?
      end
    end

    def test_rejects_invalid_entry_in_place_and_keeps_valid_ones
      result = Parser.parse(scenario_feed(feed_author: true), archive: true)

      assert_equal(["urn:example:a", "urn:example:b"],
                   result.entries.collect {|entry| entry.id.content})
      assert_equal(2, result.size)
      assert_equal(1, result.rejections.size)
      rejection = result.rejections.first
      assert_equal(2, rejection.position)
      assert_equal("urn:example:c", rejection.id)
      assert_kind_of(TooMuchTagError, rejection.reason)
      assert_equal("link", rejection.reason.tag)
      assert_equal("entry", rejection.reason.parent)
    end

    def test_entries_without_any_author_source_are_rejected
      result = Parser.parse(scenario_feed(feed_author: false), archive: true)

      assert_equal([], result.entries)
      assert_predicate(result, :empty?)
      assert_equal([0, 1, 2], result.rejections.collect(&:position))
      assert_equal(["urn:example:a", "urn:example:b", "urn:example:c"],
                   result.rejections.collect(&:id))
      reasons = result.rejections.collect(&:reason)
      assert_kind_of(MissingTagError, reasons[0])
      assert_equal("author", reasons[0].tag)
      assert_kind_of(MissingTagError, reasons[1])
      assert_kind_of(TooMuchTagError, reasons[2])
    end

    def test_source_author_of_a_valid_entry_covers_other_entries
      result = Parser.parse(scenario_feed(feed_author: false,
                                          extra_entries: source_author_entry),
                            archive: true)

      assert_equal(["urn:example:a", "urn:example:b", "urn:example:d"],
                   result.entries.collect {|entry| entry.id.content})
      assert_equal([2], result.rejections.collect(&:position))
      assert_kind_of(TooMuchTagError, result.rejections.first.reason)
    end

    def test_rejected_entry_does_not_provide_author
      # C has its own author but is rejected for its duplicate
      # links, so A and B are left without any usable author.
      result = Parser.parse(scenario_feed(feed_author: false), archive: true)
      assert_equal([], result.entries)
      assert_equal(3, result.rejections.size)
    end

    def test_duplicate_entry_ids_are_distinguished_by_position
      duplicated = <<-EOE
  <entry>
    <id>urn:example:dup</id>
    <title>first</title>
    <updated>#{ENTRY_UPDATED}</updated>
  </entry>
  <entry>
    <id>urn:example:dup</id>
    <title>second</title>
    <updated>#{ENTRY_UPDATED}</updated>
    <link rel="alternate" type="text/html" hreflang="en"
          href="http://example.com/dup"/>
    <link rel="alternate" type="text/html" hreflang="en"
          href="http://example.com/dup-again"/>
  </entry>
EOE
      result = Parser.parse(make_archive_feed(duplicated + feed_author),
                            archive: true)

      assert_equal([0], result.acceptances.collect(&:position))
      assert_equal(["urn:example:dup"], result.acceptances.collect(&:id))
      assert_equal([1], result.rejections.collect(&:position))
      assert_equal(["urn:example:dup"], result.rejections.collect(&:id))
      assert_equal("first", result.entries.first.title.content)
    end

    def test_kept_entries_keep_enclosure_and_inherited_xml_attributes
      entry = <<-EOE
  <entry>
    <id>urn:example:enclosure</id>
    <title>with enclosure</title>
    <updated>#{ENTRY_UPDATED}</updated>
    <link rel="enclosure" type="audio/mpeg" href="media/ep1.mp3"/>
  </entry>
EOE
      feed_attrs = " xml:base=\"http://example.com/base/\" xml:lang=\"ja\""
      result = Parser.parse(make_archive_feed(entry + feed_author,
                                              feed_attrs: feed_attrs),
                            archive: true)

      entry = result.entries.first
      enclosure = entry.links.find {|link| link.rel == "enclosure"}
      assert_equal("http://example.com/base/media/ep1.mp3", enclosure.href)
      assert_equal("ja", entry.lang)
      assert_equal("http://example.com/base/", entry.base)
    end

    def test_truncated_document_fails_whole_archive
      xml = make_archive_feed(valid_entry("urn:example:a"))
      xml = xml[0, xml.bytesize - 20]
      assert_raise(NotWellFormedError) do
        Parser.parse(xml, archive: true)
      end
    end

    def test_missing_feed_id_fails_whole_archive
      xml = make_archive_feed(valid_entry("urn:example:a") + feed_author,
                              feed_id: nil)
      error = assert_raise(MissingTagError) do
        Parser.parse(xml, archive: true)
      end
      assert_equal("id", error.tag)
      assert_equal("feed", error.parent)
    end

    def test_reads_from_forward_only_io
      io = ForwardOnlyIO.new(scenario_feed(feed_author: true))
      result = Parser.parse(io, archive: true)
      assert_equal(["urn:example:a", "urn:example:b"],
                   result.entries.collect {|entry| entry.id.content})
      assert_equal([2], result.rejections.collect(&:position))
    end

    def test_kept_entries_keep_their_own_xml_attributes
      entry = <<-EOE
  <entry xml:lang="ja" xml:base="sub/">
    <id>urn:example:own</id>
    <title>own xml attributes</title>
    <updated>#{ENTRY_UPDATED}</updated>
    <link href="page.html"/>
  </entry>
EOE
      feed_attrs = " xml:base=\"http://example.com/base/\" xml:lang=\"en\""
      xml = make_archive_feed(feed_author + entry, feed_attrs: feed_attrs)
      strict_entry = Parser.parse(xml).entries.first
      archived_entry = Parser.parse(xml, archive: true).entries.first

      assert_equal(strict_entry.lang, archived_entry.lang)
      assert_equal("ja", archived_entry.lang)
      assert_equal(strict_entry.base, archived_entry.base)
      assert_equal("sub/", archived_entry.base)
      assert_equal(strict_entry.links.first.href,
                   archived_entry.links.first.href)
    end

    def test_prefixed_atom_namespace_feed
      xml = <<-EOA
<a:feed xmlns:a="#{Atom::URI}">
  <a:id>#{FEED_ID}</a:id>
  <a:title>#{FEED_TITLE}</a:title>
  <a:updated>#{FEED_UPDATED}</a:updated>
  <a:author><a:name>#{FEED_AUTHOR_NAME}</a:name></a:author>
  <a:entry>
    <a:id>urn:example:prefixed</a:id>
    <a:title>prefixed</a:title>
    <a:updated>#{ENTRY_UPDATED}</a:updated>
    <a:summary><![CDATA[<p>raw & juicy</p>]]></a:summary>
  </a:entry>
</a:feed>
EOA
      result = Parser.parse(xml, archive: true)
      entry = result.entries.first
      assert_equal("urn:example:prefixed", entry.id.content)
      assert_equal("<p>raw & juicy</p>", entry.summary.content)
    end

    def test_feed_metadata_is_available
      result = Parser.parse(scenario_feed(feed_author: true), archive: true)
      assert_kind_of(Atom::Feed, result.feed)
      assert_equal(FEED_ID, result.feed.id.content)
      assert_equal([], result.feed.entries)
    end

    def test_each_is_lazy_and_repeatable
      result = Parser.parse(scenario_feed(feed_author: true), archive: true)
      assert_kind_of(Enumerator, result.each)
      2.times do
        assert_equal(["urn:example:a", "urn:example:b"],
                     result.each.collect {|entry| entry.id.content})
      end
    end

    def test_many_entries_keep_order_and_positions
      count = 1_000
      entries = (0...count).collect do |i|
        if i % 10 == 9
          duplicate_links_entry("urn:example:#{i}")
        else
          valid_entry("urn:example:#{i}")
        end
      end
      xml = make_archive_feed(entries.join("\n") + feed_author)
      result = Parser.parse(ForwardOnlyIO.new(xml), archive: true)

      assert_equal(900, result.size)
      expected_rejected = (9...count).step(10).to_a
      assert_equal(expected_rejected, result.rejections.collect(&:position))
      expected_kept = (0...count).reject {|i| i % 10 == 9}
      assert_equal(expected_kept, result.acceptances.collect(&:position))
      assert_equal(expected_kept.collect {|i| "urn:example:#{i}"},
                   result.entries.collect {|entry| entry.id.content})
    end

    def test_strict_parse_is_unchanged
      feed = Parser.parse(make_archive_feed(feed_author +
                                            valid_entry("urn:example:a")))
      assert_kind_of(Atom::Feed, feed)
      assert_equal(1, feed.entries.size)

      assert_raise(TooMuchTagError) do
        Parser.parse(make_archive_feed(feed_author +
                                       duplicate_links_entry("urn:example:c")))
      end
    end

    def test_non_atom_feed_document_is_rejected
      assert_raise(InvalidRSSError) do
        Parser.parse(make_sample_rss20, archive: true)
      end
    end

    private
    def make_archive_feed(content, feed_attrs: "", feed_id: FEED_ID)
      id_element = feed_id ? "  <id>#{feed_id}</id>\n" : ""
      <<-EOA
<feed xmlns="#{Atom::URI}"#{feed_attrs}>
#{id_element}  <title>#{FEED_TITLE}</title>
  <updated>#{FEED_UPDATED}</updated>
#{content}
</feed>
EOA
    end

    def valid_entry(id)
      <<-EOE
  <entry>
    <id>#{id}</id>
    <title>title of #{id}</title>
    <updated>#{ENTRY_UPDATED}</updated>
  </entry>
EOE
    end

    def duplicate_links_entry(id)
      <<-EOE
  <entry>
    <id>#{id}</id>
    <title>title of #{id}</title>
    <updated>#{ENTRY_UPDATED}</updated>
    <author>
      <name>Entry Author</name>
    </author>
    <link rel="alternate" type="text/html" hreflang="en"
          href="http://example.com/#{id}/1"/>
    <link rel="alternate" type="text/html" hreflang="en"
          href="http://example.com/#{id}/2"/>
  </entry>
EOE
    end

    def source_author_entry
      <<-EOE
  <entry>
    <id>urn:example:d</id>
    <title>title of d</title>
    <updated>#{ENTRY_UPDATED}</updated>
    <source>
      <author>
        <name>Source Author</name>
      </author>
    </source>
  </entry>
EOE
    end

    def feed_author
      <<-EOA
  <author>
    <name>#{FEED_AUTHOR_NAME}</name>
  </author>
EOA
    end

    def scenario_feed(feed_author:, extra_entries: "")
      entries = valid_entry("urn:example:a")
      entries += valid_entry("urn:example:b")
      entries += duplicate_links_entry("urn:example:c")
      entries += extra_entries
      entries += feed_author ? self.feed_author : ""
      make_archive_feed(entries)
    end
  end
end
