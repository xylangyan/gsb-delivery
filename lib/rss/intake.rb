# frozen_string_literal: false

require "rss"

module RSS
  ##
  # Intake desk for the station's readers.
  #
  # The desk receives several RSS 2.0 feeds (UTF-8) per shift, tracks the
  # intake state of every item by its source and guid, and publishes at
  # most one volume per batch.  A volume is a single RSS 2.0 document
  # encoded as Windows-31J so that the old reader machine accepts it;
  # characters the old machine cannot represent (emoji, some punctuation)
  # are emitted as numeric character references, so the new machine, which
  # reads the same file according to its declared encoding, decodes the
  # exact signed text as well.
  module Intake
    # Encoding accepted by the old reader machine.
    OUTPUT_ENCODING = "Windows-31J"

    # The old reader accepts at most this many distinct columns.
    DEFAULT_MAX_COLUMNS = 3

    # Characters that cannot be converted to the output encoding are
    # replaced by numeric character references instead of being dropped,
    # so no symbol of the signed copy is swallowed.
    NCR_FALLBACK = lambda do |char|
      char.each_codepoint.map {|codepoint| "&#x#{codepoint.to_s(16)};"}.join
    end

    class << self
      # Escapes markup and encodes +text+ into the reader machines'
      # encoding, preserving every character of the signed copy.
      def encode_text(text)
        escaped = text.to_s.
          gsub("&", "&amp;").
          gsub("<", "&lt;").
          gsub(">", "&gt;")
        escaped.encode(OUTPUT_ENCODING, fallback: NCR_FALLBACK)
      end
    end

    # One item line of a receipt: what the desk observed for a
    # (source, guid) pair during a batch.
    class ItemEntry
      attr_reader :source, :guid, :status, :correction
      # The column registered for this item in the published volume.
      attr_accessor :column

      def initialize(source:, guid:, status:, correction: nil)
        @source = source
        @guid = guid
        @status = status # :new, :changed, :duplicate or :unsigned
        @correction = correction
        @column = nil
      end

      def new?
        @status == :new
      end

      def changed?
        @status == :changed
      end

      def duplicate?
        @status == :duplicate
      end

      def unsigned?
        @status == :unsigned
      end
    end

    # Signed receipt of one intake batch.  New arrivals, changes and
    # duplicates are distinguishable, as are offline and blocked sources.
    class Receipt
      attr_reader :batch_id, :volume
      # {source => :columns or :capacity} for sources whose delivery
      # could not be published in this batch.
      attr_reader :blocked_sources

      def initialize(batch_id)
        @batch_id = batch_id
        @volume = nil
        @source_statuses = {}
        @item_entries = []
        @blocked_sources = {}
      end

      def source_statuses
        @source_statuses.dup
      end

      # :received, :offline or :blocked
      def source_status(source)
        @source_statuses[source]
      end

      def item_entries
        @item_entries.dup
      end

      def items(status = nil)
        return item_entries if status.nil?
        @item_entries.select {|entry| entry.status == status}
      end

      def blocked?
        !@blocked_sources.empty?
      end

      def published?
        !@volume.nil?
      end

      # @private
      def add_item(entry)
        @item_entries << entry
      end

      # @private
      def set_source_status(source, status)
        @source_statuses[source] = status
      end

      # @private
      def block_sources(sources, reason)
        sources.each do |source|
          @blocked_sources[source] = reason
          @source_statuses[source] = :blocked
        end
      end

      # @private
      def publish(volume)
        @volume = volume
      end
    end

    # A published volume: one encoded file plus the metadata needed to
    # audit it.  Published volumes stay reopenable regardless of what
    # happens in later batches.
    class Volume
      attr_reader :id, :columns

      def initialize(id, data, columns, items)
        @id = id
        @data = data
        @columns = columns
        @items = items
      end

      # The encoded file, ready to hand to either reader machine.
      def data
        @data.dup
      end
      alias_method :to_s, :data

      def bytesize
        @data.bytesize
      end

      # [{source:, guid:, column:, correction:, bytes:}, ...]
      def items
        @items.map {|item| item.dup}
      end

      # Reparses the volume the way the new reader machine does.
      def feed
        RSS::Parser.parse(@data, false)
      end
    end

    ##
    # The intake desk itself.
    #
    #   desk = RSS::Intake::Desk.new(item_byte_limit: 4_096,
    #                                file_byte_limit: 65_536)
    #   receipt = desk.receive({"wire-a" => feed_a, "wire-b" => nil},
    #                          sign_off)
    #
    # +deliveries+ maps a source id to the UTF-8 RSS 2.0 document it
    # filed this shift, or to nil when the source is offline.
    #
    # +sign_off+ is the sign-off sheet:
    #   {source => {guid => {columns: [...], correction: "http://..."}}}
    class Desk
      attr_reader :receipts, :volumes

      def initialize(channel: {},
                     item_byte_limit: nil,
                     file_byte_limit: nil,
                     max_columns: DEFAULT_MAX_COLUMNS)
        channel = {
          title: "Intake Desk",
          link: "http://example.com/intake",
          description: "Intake desk volume",
        }.merge(channel)
        @channel_title = channel[:title]
        @channel_link = channel[:link]
        @channel_description = channel[:description]
        @item_byte_limit = item_byte_limit
        @file_byte_limit = file_byte_limit
        @max_columns = max_columns
        @receipts = []
        @volumes = []
        @archive = {}
        @batch_counter = 0
      end

      # Processes one intake batch and returns its signed Receipt.
      # Publishes at most one Volume.
      def receive(deliveries, sign_off = {}, batch_id: nil)
        @batch_counter += 1
        batch_id ||= @batch_counter
        receipt = Receipt.new(batch_id)
        deliverable = []
        deliverable_index = {}
        seen = {}

        deliveries.each do |source, payload|
          if payload.nil?
            # Offline: the last published volume stays on record, but
            # nothing from this source counts as freshly received.
            receipt.set_source_status(source, :offline)
            next
          end
          receipt.set_source_status(source, :received)
          feed = RSS::Parser.parse(payload, false)
          feed.items.each do |item|
            guid = item.guid && item.guid.content
            fingerprint = [item.title, item.link, item.description]
            key = [source, guid]
            sheet = sign_off_entry(sign_off, source, guid)
            prior = seen.key?(key) ? seen[key] : archived_fingerprint(key)

            status =
              if guid.nil?
                :unsigned
              elsif prior.nil?
                :new
              elsif prior == fingerprint
                :duplicate
              else
                :changed
              end

            if status != :duplicate and sheet.nil?
              status = :unsigned
            end

            entry = ItemEntry.new(source: source,
                                  guid: guid,
                                  status: status,
                                  correction: sheet && sheet[:correction])
            receipt.add_item(entry)
            seen[key] = fingerprint unless guid.nil?

            case status
            when :duplicate
              touch(key, batch_id)
            when :new, :changed
              record = {
                source: source,
                guid: guid,
                title: item.title,
                link: item.link,
                description: item.description,
                columns: sheet[:columns],
                correction: sheet[:correction],
                entry: entry,
              }
              previous = deliverable_index[key]
              if previous
                deliverable[previous] = record
              else
                deliverable_index[key] = deliverable.size
                deliverable << record
              end
            end
          end
        end

        if deliverable.empty?
          @receipts << receipt
          return receipt
        end

        plan = plan_volume(deliverable)
        if plan.nil?
          reason = blockage_reason(deliverable)
          receipt.block_sources(deliverable.map {|r| r[:source]}.uniq, reason)
        else
          volume = build_volume(batch_id, deliverable, plan)
          receipt.publish(volume)
          @volumes << volume
          deliverable.each_with_index do |record, index|
            column = plan[:assignments][index]
            record[:entry].column = column
            archive_item(record, column, batch_id, volume.id)
          end
        end

        @receipts << receipt
        receipt
      end

      def receipt(batch_id)
        @receipts.find {|r| r.batch_id == batch_id}
      end

      def latest_receipt
        @receipts.last
      end

      # Reopens a previously published volume.
      def volume(id)
        @volumes.find {|v| v.id == id}
      end

      def latest_volume
        @volumes.last
      end

      # Actual intake state tracked per source and guid, or nil when the
      # pair has never been recorded.
      def item_state(source, guid)
        record = @archive[[source, guid]]
        return nil if record.nil?
        {
          source: source,
          guid: guid,
          batch_id: record[:batch_id],
          volume_id: record[:volume_id],
          column: record[:column],
          last_seen_batch_id: record[:last_seen_batch_id],
        }
      end

      private

      def sign_off_entry(sign_off, source, guid)
        return nil if guid.nil?
        per_source = sign_off[source]
        return nil if per_source.nil?
        sheet = per_source[guid]
        return nil if sheet.nil?
        columns = sheet[:columns] || sheet["columns"]
        correction = sheet[:correction] || sheet["correction"]
        return nil if columns.nil? or columns.empty? or correction.nil?
        {columns: columns, correction: correction}
      end

      def archived_fingerprint(key)
        record = @archive[key]
        record && record[:fingerprint]
      end

      def touch(key, batch_id)
        record = @archive[key]
        record[:last_seen_batch_id] = batch_id if record
      end

      def archive_item(record, column, batch_id, volume_id)
        @archive[[record[:source], record[:guid]]] = {
          fingerprint: [record[:title], record[:link], record[:description]],
          batch_id: batch_id,
          volume_id: volume_id,
          column: column,
          last_seen_batch_id: batch_id,
        }
      end

      def blockage_reason(deliverable)
        universe = deliverable.flat_map {|r| r[:columns]}.uniq
        return :columns if universe.empty?
        covered = (1..@max_columns).any? do |size|
          universe.combination(size).any? do |subset|
            deliverable.all? {|r| (r[:columns] & subset).any?}
          end
        end
        covered ? :capacity : :columns
      end

      # Chooses one column per deliverable item so that the whole volume
      # uses at most @max_columns distinct columns and the encoded file
      # is as small as possible.  Returns nil when the column rule or
      # the on-site byte limits cannot be satisfied together.
      def plan_volume(deliverable)
        universe = deliverable.flat_map {|r| r[:columns]}.uniq
        subsets = (1..@max_columns).flat_map do |size|
          universe.combination(size).to_a
        end

        best = nil
        subsets.each do |subset|
          next unless deliverable.all? {|r| (r[:columns] & subset).any?}
          assignments = {}
          used = []
          items_bytes = 0
          feasible = true
          deliverable.each_with_index do |record, index|
            column = (record[:columns] & subset).min_by {|c| column_bytes(c)}
            bytes = item_bytes(record, column)
            if @item_byte_limit and bytes > @item_byte_limit
              feasible = false
              break
            end
            assignments[index] = column
            used |= [column]
            items_bytes += bytes
          end
          next unless feasible
          total = fixed_bytes + items_bytes +
            used.sum {|c| channel_category_bytes(c)}
          next if @file_byte_limit and total > @file_byte_limit
          if best.nil? or total < best[:total]
            best = {assignments: assignments, columns: used, total: total}
          end
        end
        best
      end

      def column_bytes(column)
        @column_bytes_cache ||= {}
        @column_bytes_cache.fetch(column) do
          @column_bytes_cache[column] = Intake.encode_text(column).bytesize
        end
      end

      def item_fragments(record)
        record[:fragments] ||= {
          title: Intake.encode_text(record[:title]),
          link: record[:link] && Intake.encode_text(record[:link]),
          description: Intake.encode_text(record[:description]),
          guid: Intake.encode_text(record[:guid]),
          source: Intake.encode_text(record[:source]),
          correction: Intake.encode_text(record[:correction]),
        }
      end

      # Bytes of one item from "<item>" up to and including "</item>".
      def item_bytes(record, column)
        item_xml(record, column).bytesize
      end

      def item_xml(record, column)
        fragments = item_fragments(record)
        parts = []
        parts << "<item>\n"
        parts << "<title>" << fragments[:title] << "</title>\n"
        if fragments[:link]
          parts << "<link>" << fragments[:link] << "</link>\n"
        end
        parts << "<description>" << fragments[:description] << "</description>\n"
        parts << "<guid>" << fragments[:guid] << "</guid>\n"
        parts << "<source url=\"" << fragments[:source] << "\">" <<
          fragments[:source] << "</source>\n"
        parts << "<category>" << Intake.encode_text(column) << "</category>\n"
        parts << "<comments>" << fragments[:correction] << "</comments>\n"
        parts << "</item>"
        parts.join
      end

      def channel_category_bytes(column)
        "<category>".bytesize + column_bytes(column) + "</category>\n".bytesize
      end

      def fixed_bytes
        @fixed_bytes ||= volume_prefix.bytesize + volume_suffix.bytesize
      end

      def volume_prefix
        parts = []
        parts << "<?xml version=\"1.0\" encoding=\"#{OUTPUT_ENCODING}\"?>\n"
        parts << "<rss version=\"2.0\">\n"
        parts << "<channel>\n"
        parts << "<title>" << Intake.encode_text(@channel_title) << "</title>\n"
        parts << "<link>" << Intake.encode_text(@channel_link) << "</link>\n"
        parts << "<description>" << Intake.encode_text(@channel_description) <<
          "</description>\n"
        parts.join
      end

      def volume_suffix
        "</channel>\n</rss>\n"
      end

      def build_volume(batch_id, deliverable, plan)
        parts = [volume_prefix]
        plan[:columns].each do |column|
          parts << "<category>" << Intake.encode_text(column) << "</category>\n"
        end
        items_meta = []
        deliverable.each_with_index do |record, index|
          column = plan[:assignments][index]
          xml = item_xml(record, column)
          parts << xml << "\n"
          items_meta << {
            source: record[:source],
            guid: record[:guid],
            column: column,
            correction: record[:correction],
            bytes: xml.bytesize,
          }
        end
        parts << volume_suffix
        data = parts.join
        data.force_encoding(OUTPUT_ENCODING)
        Volume.new(batch_id, data, plan[:columns], items_meta)
      end
    end
  end
end
