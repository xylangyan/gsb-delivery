# frozen_string_literal: false

require_relative "rss-testcase"
require "rss/intake"

module RSS
  class TestIntake < TestCase
    def setup
      @desk = RSS::Intake::Desk.new(
        channel: {
          title: "駅前放送 收录台",
          link: "http://radio.example.com/intake",
          description: "收录台出刊件",
        },
        item_byte_limit: 4_096,
        file_byte_limit: 65_536,
      )
    end

    private
    def make_feed(*items)
      items_xml = items.collect do |item|
        <<-XML
  <item>
    <title>#{h item[:title]}</title>
    <link>#{h item[:link]}</link>
    <description>#{h item[:description]}</description>
    <guid>#{h item[:guid]}</guid>
  </item>
        XML
      end.join
      <<-XML
<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
<channel>
  <title>wire</title>
  <link>http://wire.example.com/</link>
  <description>wire feed</description>
#{items_xml}
</channel>
</rss>
      XML
    end

    def item(guid, title: "标题", link: "http://wire.example.com/1",
             description: "正文")
      {guid: guid, title: title, link: link, description: description}
    end

    def sheet(columns: ["国内"], correction: "http://radio.example.com/corr/1")
      {columns: columns, correction: correction}
    end

    def sign_off_for(entries)
      result = {}
      entries.each do |source, guid, sheet|
        result[source] ||= {}
        result[source][guid] = sheet
      end
      result
    end

    public
    def test_new_items_are_published_in_one_volume
      receipt = @desk.receive(
        {
          "wire-a" => make_feed(item("a-1"), item("a-2", title: "二条")),
          "wire-b" => make_feed(item("b-1", title: "三条")),
        },
        sign_off_for([
          ["wire-a", "a-1", sheet],
          ["wire-a", "a-2", sheet],
          ["wire-b", "b-1", sheet],
        ]))

      assert_equal(1, receipt.batch_id)
      assert_equal(:received, receipt.source_status("wire-a"))
      assert_equal(:received, receipt.source_status("wire-b"))
      assert_equal(3, receipt.items(:new).size)
      assert_predicate(receipt, :published?)
      assert_equal(1, @desk.volumes.size)
      assert_equal(receipt.volume, @desk.latest_volume)
    end

    def test_volume_is_windows_31j_with_matching_declaration
      receipt = @desk.receive(
        {"wire-a" => make_feed(item("a-1"))},
        sign_off_for([["wire-a", "a-1", sheet]]))

      data = receipt.volume.data
      assert_equal(Encoding::Windows_31J, data.encoding)
      assert_predicate(data, :valid_encoding?)
      assert_include(data, '<?xml version="1.0" encoding="Windows-31J"?>')
    end

    def test_emoji_punctuation_and_newlines_survive_both_readers
      title = "速報📰〜―‐€\n折り返し"
      description = "本文🎙一行目\n二行目―そのまま"
      receipt = @desk.receive(
        {"wire-a" => make_feed(item("a-1", title: title,
                                    description: description))},
        sign_off_for([["wire-a", "a-1", sheet]]))

      data = receipt.volume.data
      assert_include(data, "&#x1f4f0;")
      assert_include(data, "&#x1f399;")

      feed = RSS::Parser.parse(data, false)
      assert_equal(title, feed.items[0].title)
      assert_equal(description, feed.items[0].description)
    end

    def test_same_guid_from_different_sources_stays_distinct
      receipt = @desk.receive(
        {
          "wire-a" => make_feed(item("g-1", title: "甲稿")),
          "wire-b" => make_feed(item("g-1", title: "乙稿")),
        },
        sign_off_for([
          ["wire-a", "g-1", sheet],
          ["wire-b", "g-1", sheet],
        ]))

      assert_equal(2, receipt.items(:new).size)
      assert_equal(2, receipt.volume.items.size)
      assert_not_nil(@desk.item_state("wire-a", "g-1"))
      assert_not_nil(@desk.item_state("wire-b", "g-1"))
      titles = receipt.volume.feed.items.collect {|i| i.title}
      assert_equal(["甲稿", "乙稿"], titles)
    end

    def test_changed_item_with_recycled_guid_is_republished
      @desk.receive(
        {"wire-a" => make_feed(item("a-1", description: "旧稿"))},
        sign_off_for([["wire-a", "a-1", sheet]]))
      receipt = @desk.receive(
        {"wire-a" => make_feed(item("a-1", description: "改稿"))},
        sign_off_for([["wire-a", "a-1", sheet]]))

      assert_equal(1, receipt.items(:changed).size)
      assert_equal("改稿", receipt.volume.feed.items[0].description)
      assert_equal(2, @desk.item_state("wire-a", "a-1")[:volume_id])
      assert_equal("旧稿", @desk.volume(1).feed.items[0].description)
    end

    def test_recovered_source_duplicate_is_not_counted_twice
      first = @desk.receive(
        {"wire-a" => make_feed(item("a-1"))},
        sign_off_for([["wire-a", "a-1", sheet]]))
      offline = @desk.receive({"wire-a" => nil}, {})
      recovered = @desk.receive(
        {"wire-a" => make_feed(item("a-1"))},
        sign_off_for([["wire-a", "a-1", sheet]]))

      assert_equal(:offline, offline.source_status("wire-a"))
      assert_equal(1, recovered.items(:duplicate).size)
      assert_equal(0, recovered.items(:new).size)
      assert_equal(1, @desk.volumes.size)
      assert_equal(first.volume, @desk.latest_volume)
      assert_equal(3, @desk.item_state("wire-a", "a-1")[:last_seen_batch_id])
    end

    def test_offline_source_keeps_previous_volume_queryable
      @desk.receive(
        {"wire-a" => make_feed(item("a-1"))},
        sign_off_for([["wire-a", "a-1", sheet]]))
      receipt = @desk.receive({"wire-a" => nil}, {})

      assert_equal(:offline, receipt.source_status("wire-a"))
      assert_not_predicate(receipt, :published?)
      assert_equal(1, @desk.latest_volume.id)
      assert_equal(1, @desk.item_state("wire-a", "a-1")[:volume_id])
    end

    def test_channel_categories_announce_columns_and_item_registers_one
      receipt = @desk.receive(
        {
          "wire-a" => make_feed(item("a-1"), item("a-2")),
        },
        sign_off_for([
          ["wire-a", "a-1", sheet(columns: ["国内", "速報"])],
          ["wire-a", "a-2", sheet(columns: ["国際"])],
        ]))

      volume = receipt.volume
      feed = volume.feed
      assert_equal(volume.columns.sort,
                   feed.channel.categories.collect {|c| c.content}.sort)
      assert_operator(volume.columns.size, :<=, 3)
      feed.items.each do |item|
        assert_include(volume.columns, item.category.content)
      end
      entry_columns = receipt.items(:new).collect {|e| e.column}
      assert_equal(feed.items.collect {|i| i.category.content}.sort,
                   entry_columns.sort)
    end

    def test_comments_carry_the_signed_correction_link
      correction = "http://radio.example.com/corr/a-1"
      receipt = @desk.receive(
        {"wire-a" => make_feed(item("a-1"))},
        sign_off_for([["wire-a", "a-1", sheet(correction: correction)]]))

      assert_equal(correction, receipt.volume.feed.items[0].comments)
      assert_equal(correction, receipt.items(:new)[0].correction)
    end

    def test_column_assignment_minimizes_file_bytes
      receipt = @desk.receive(
        {
          "wire-a" => make_feed(item("a-1"), item("a-2")),
        },
        sign_off_for([
          ["wire-a", "a-1",
           sheet(columns: ["とても長い栏目名の栏目", "短"])],
          ["wire-a", "a-2", sheet(columns: ["短"])],
        ]))

      assert_equal(["短"], receipt.volume.columns)
      receipt.items(:new).each do |entry|
        assert_equal("短", entry.column)
      end
    end

    def test_more_than_three_columns_blocks_the_batch_by_source
      @desk.receive(
        {"wire-a" => make_feed(item("a-0"))},
        sign_off_for([["wire-a", "a-0", sheet]]))
      receipt = @desk.receive(
        {
          "wire-a" => make_feed(item("a-1"), item("a-2")),
          "wire-b" => make_feed(item("b-1"), item("b-2")),
        },
        sign_off_for([
          ["wire-a", "a-1", sheet(columns: ["一"])],
          ["wire-a", "a-2", sheet(columns: ["二"])],
          ["wire-b", "b-1", sheet(columns: ["三"])],
          ["wire-b", "b-2", sheet(columns: ["四"])],
        ]))

      assert_predicate(receipt, :blocked?)
      assert_not_predicate(receipt, :published?)
      assert_equal(:columns, receipt.blocked_sources["wire-a"])
      assert_equal(:columns, receipt.blocked_sources["wire-b"])
      assert_equal(:blocked, receipt.source_status("wire-a"))
      assert_equal(1, @desk.volumes.size)
      assert_nil(@desk.item_state("wire-a", "a-1"))
      assert_equal("标题", @desk.volume(1).feed.items[0].title)
    end

    def test_item_byte_limit_blocks_with_capacity_reason
      desk = RSS::Intake::Desk.new(item_byte_limit: 40)
      receipt = desk.receive(
        {"wire-a" => make_feed(item("a-1"))},
        sign_off_for([["wire-a", "a-1", sheet]]))

      assert_predicate(receipt, :blocked?)
      assert_equal(:capacity, receipt.blocked_sources["wire-a"])
      assert_equal(0, desk.volumes.size)
    end

    def test_file_byte_limit_blocks_with_capacity_reason
      desk = RSS::Intake::Desk.new(file_byte_limit: 120)
      receipt = desk.receive(
        {"wire-a" => make_feed(item("a-1"))},
        sign_off_for([["wire-a", "a-1", sheet]]))

      assert_predicate(receipt, :blocked?)
      assert_equal(:capacity, receipt.blocked_sources["wire-a"])
      assert_equal(0, desk.volumes.size)
    end

    def test_unsigned_item_is_not_delivered
      receipt = @desk.receive(
        {"wire-a" => make_feed(item("a-1"), item("a-2"))},
        sign_off_for([["wire-a", "a-1", sheet]]))

      assert_equal(1, receipt.items(:unsigned).size)
      assert_equal(1, receipt.volume.items.size)
      assert_nil(@desk.item_state("wire-a", "a-2"))
    end

    def test_item_bytes_span_item_start_to_end
      receipt = @desk.receive(
        {"wire-a" => make_feed(item("a-1"))},
        sign_off_for([["wire-a", "a-1", sheet]]))

      volume = receipt.volume
      data = volume.data
      start = data.byteindex("<item>")
      fin = data.byteindex("</item>") + "</item>".bytesize
      assert_equal(fin - start, volume.items[0][:bytes])
    end

    def test_confirmed_batches_and_latest_intake_are_auditable
      @desk.receive(
        {"wire-a" => make_feed(item("a-1"))},
        sign_off_for([["wire-a", "a-1", sheet]]),
        batch_id: "shift-1")
      @desk.receive({"wire-a" => nil}, {}, batch_id: "shift-2")
      latest = @desk.receive(
        {"wire-a" => make_feed(item("a-2"))},
        sign_off_for([["wire-a", "a-2", sheet]]),
        batch_id: "shift-3")

      assert_equal(3, @desk.receipts.size)
      assert_equal("shift-1", @desk.receipt("shift-1").batch_id)
      assert_equal(:offline, @desk.receipt("shift-2").source_status("wire-a"))
      assert_equal(latest, @desk.latest_receipt)
      assert_equal("shift-3", @desk.latest_volume.id)
      assert_equal("shift-1", @desk.volume("shift-1").id)
    end
  end
end
